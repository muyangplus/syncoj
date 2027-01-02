"""评测机（§12）：向服务端领任务 → 取代码与数据包 → 在沙箱里评 → 交结果。

    algogauge-judge --server http://10.0.0.5:8000 --token-file /etc/algogauge-judge/token \\
                 --backend isolate

以**专用账号**运行，可以在服务端那台机器上，也可以在另一台（评测时 CPU 跑满，不该和收代码的
服务端抢）。只用标准库：另一台机器上直接下载服务端打好的 ``/judge/worker.pyz``（或
``pip install`` 服务端包）即可运行，用不到服务端的第三方依赖。

和服务端的往来只有一个循环（§12.10）：每个轮询间隔 ``POST /judge/poll`` 一次 —— 自报状态
（版本、后端、主机、并发数），有空位就顺带领一个任务，响应里带管理端下的命令
（``stop``：评完手上的退出；``restart``：评完手上的、以同样的参数重启自己；``uninstall``：评完
手上的、告别服务端、按安装方式清理自己，见 ``uninstall.py``），以及管理端设定的
并发数（与当前 ``--slots`` 不同时评完手上的、换成新的 ``--slots`` 重启自己）。评测中也照常
poll（``want`` = 0），服务端据此判断在线。``--slots N`` 时 N 个任务并发评（各用一个线程，
isolate 的 box 编号依次 +1）。

数据包按 sha256 缓存在 ``--cache-dir``（同一道题的几十个选手只下载一次）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from . import envnames, relocate, runner
from . import sandbox as sb
from . import toolchain
from . import uninstall
from .buildcache import BUILDS_DIR, BuildCache
from .languages import FEATURE_PREFIX, OPTIONAL_LANGUAGES

log = logging.getLogger("syncoj.judge")

DEFAULT_POLL_SECONDS = 5.0
#: poll 等多久（秒）：它本来几十毫秒就回，服务端的 IP 没了时不能等满 60 秒才发现
POLL_TIMEOUT_SECONDS = 15.0
#: 连不上服务端时最多隔多久再试（秒）
MAX_RETRY_SECONDS = 30.0
#: 连着几次连不上就去找服务端是不是换了地址（§12.24）
RELOCATE_AFTER_FAILURES = 2
MAX_BLOB_BYTES = 1024 * 1024 * 1024
#: 数据包缓存的总量上限；超过时先删最久没用的（正在用的不删）
MAX_CACHE_BYTES = 5 * 1024 * 1024 * 1024
#: 交结果 / 报出错时网络断了或服务端 5xx：依次等这么多秒再试，合计约 5 分钟（够服务端重启一次）
SUBMIT_RETRY_SECONDS = (1, 2, 5, 10, 20, 30, 60, 60, 120)

#: 各后端是否隔离（报给服务端，界面据此标"不隔离"）。不在表里的后端先报未知，
#: 评完第一个任务后按结果里的 ``isolated`` 更正。
BACKEND_ISOLATED = {"isolate": True, "rlimit": False, "winjob": False}

#: 报给服务端的能力：``slots`` = 认 poll 响应里的并发数（服务端据此决定能不能远程改并发）；
#: ``uninstall`` = 认卸载命令（告别并清理自己）
#: ``subtask_rules`` = 认子任务的依赖与计分方式（服务端不把用到它们的题派给没报的评测机）
#: ``stack_limit`` = 认题目单独的栈限制
#: 另有 ``setup``：能按管理端的要求安装、更新、卸载环境（§12.22）
#: 另有 ``lang:<语言>``：启动时自检通过的 Python / Java / Kotlin（:func:`usable_languages`）
FEATURES = ["slots", "uninstall", "subtask_rules", "stack_limit"]
#: 能评的题型（§12.13），以 ``type:<题型>`` 报给服务端；服务端只派报了的题型，传统题人人能评。
#: 交互题要两个程序同时跑、用管道连起来，而且运行期间评测侧目录（interactor、输入、答案）就在旁边：
#: 只有 isolate（评测侧另一个 box、另一个账号）报这项。rlimit 的评测侧目录与选手同一账号，交互时
#: 选手能读到答案；winjob 没有双进程管道。安装脚本在没有 isolate 时会退到 rlimit，所以不能只靠文档
TYPE_FEATURES = ["type:grader", "type:answer_only"]
PIPE_BACKENDS = ("isolate",)
MAX_SLOTS = 64


def features_for(backend: Optional[str], languages: Sequence[str] = ()) -> List[str]:
    types = list(TYPE_FEATURES)
    if backend in PIPE_BACKENDS:
        types.append("type:interactive")
    return list(FEATURES) + types + [FEATURE_PREFIX + name for name in languages]


def usable_languages(sandbox_factory: Callable[[], sb.Sandbox]) -> List[str]:
    """自检 Python / Java / Kotlin，返回能评的（以 ``lang:<语言>`` 报给服务端），不能评的写进日志。"""
    usable = []
    for name, problem in runner.detect_languages(sandbox_factory).items():
        if problem:
            log.info("不评 %s：%s", OPTIONAL_LANGUAGES[name], problem)
        else:
            usable.append(name)
    log.info("能评的语言：%s", "、".join(["C", "C++"] + [OPTIONAL_LANGUAGES[name] for name in usable]))
    return usable


def _version() -> str:
    try:
        from .. import __version__
    except Exception:  # noqa: BLE001 - 单独拷出 judging/ 时没有包根
        return "unknown"
    return str(__version__)


class Transport:
    """最小的 HTTP 接口：``request(method, path, body) -> (status, bytes)``。测试里换成 TestClient。"""

    def __init__(self, base_url: str, token: str, timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def relocate(self) -> bool:
        """服务端换了地址就改用新的（§12.24），返回换没换。各线程的下一次请求就用新地址，重试中的交结果也是。"""
        url = relocate.find_server(self.base_url, self.token)
        if url is None:
            return False
        log.warning("服务端换地址了：%s → %s（本次运行内生效，启动参数不变）", self.base_url, url)
        self.base_url = url
        return True

    def request(self, method: str, path: str, body: Optional[dict] = None) -> Tuple[int, bytes]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self.token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        timeout = min(self.timeout, POLL_TIMEOUT_SECONDS) if path.endswith("/judge/poll") else self.timeout
        try:
            with self._opener.open(req, timeout=timeout) as response:
                return response.status, response.read(MAX_BLOB_BYTES + 1)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(64 * 1024)

    def download(self, path: str, target: Path) -> int:
        """把响应体边下边写进 ``target``，返回 HTTP 状态（非 200 时不写）。数据包可达 1 GB，不能整个读进内存。"""
        req = urllib.request.Request(self.base_url + path, method="GET")
        req.add_header("Authorization", "Bearer " + self.token)
        try:
            with self._opener.open(req, timeout=self.timeout) as response, target.open("wb") as out:
                left = MAX_BLOB_BYTES + 1
                while left > 0:
                    chunk = response.read(min(1 << 20, left))
                    if not chunk:
                        break
                    out.write(chunk)
                    left -= len(chunk)
                return response.status
        except urllib.error.HTTPError as exc:
            return exc.code


class Worker:
    def __init__(
        self,
        transport: Transport,
        sandbox_factory: Callable[..., sb.Sandbox],
        cache_dir: Path,
        *,
        slots: int = 1,
        backend: Optional[str] = None,
        poll_seconds: float = DEFAULT_POLL_SECONDS,
        languages: Sequence[str] = (),
        setup: Optional[Callable[[str, List[str]], toolchain.Request]] = None,
        environment: Optional[Dict[str, Any]] = None,
    ) -> None:
        """``sandbox_factory``：无参调用给第 0 个并发位；``slots`` > 1 时其余位以 ``factory(slot)`` 调用。
        ``setup``：能远程装环境时给，以操作与组件名调用，返回一次请求。"""
        self.transport = transport
        self.sandbox_factory = sandbox_factory
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.slots = max(1, int(slots))
        self.poll_seconds = float(poll_seconds)
        self.status: Dict[str, Any] = {
            "version": _version(),
            "backend": backend,
            "isolated": BACKEND_ISOLATED.get(backend or ""),
            "hostname": socket.gethostname()[:128],
            "platform": sys.platform[:32],
            # 每个进程一个：服务端据此知道命令是否已经生效（换了进程才复位）
            "boot_id": uuid.uuid4().hex,
            "features": features_for(backend, languages) + (["setup"] if setup else []),
        }
        if environment is not None:
            self.status["environment"] = environment
        self._setup_factory = setup
        #: 要做的环境操作（等手上的评完才开始）与正在进行的那次（§12.22）
        self._setup_wanted: Optional[Tuple[str, List[str]]] = None
        self._setup: Optional[toolchain.Request] = None
        self.backend = backend
        self._stop = False
        #: 服务端下的命令（``stop`` / ``restart`` / ``uninstall``）；``main`` 据此决定退出后重启自己
        #: 还是告别并清理自己
        self.command = "run"
        #: 服务端要求的新并发数；与 ``slots`` 不同时 ``main`` 以它重启
        self.restart_slots: Optional[int] = None
        #: 并发位 → 正在评的任务 id，随 poll 报给服务端续租（只由主循环改）
        self._active: Dict[int, int] = {}
        #: 服务端认不认 ``running``（旧服务端 422 后不再报）
        self._report_running = True
        #: 这次环境操作失败的原因，重启后的新进程要接着报（None = 这个进程没做过）
        self.setup_failure: Optional[str] = None
        self._wake = threading.Event()
        self._fetch_lock = threading.Lock()
        #: 并发位 → 正在用的数据包，清理缓存时不碰
        self._in_use: Dict[int, Path] = {}
        #: 数据包 → 校验过时的 (inode, 大小, 修改时刻)：没变过就不再整个读一遍
        self._verified: Dict[Path, Optional[Tuple[int, int, int]]] = {}
        #: checker、预编译头等可以重复用的编译产物（§12.20）
        self.builds = BuildCache(self.cache_dir / BUILDS_DIR)
        #: 评完了、线程还没退干净的并发位
        self._finished: Set[int] = set()

    def stop(self, *_args) -> None:
        self._stop = True
        self._wake.set()

    @property
    def restart_requested(self) -> bool:
        return self.command == "restart"

    def _fetch(self, task_id: int, sha256: str, target: Path) -> Path:
        with self._fetch_lock:  # 并发位同时取同一份数据包时只下载一次
            if target.is_file() and _sha256_of(target) == sha256:
                return target
            tmp = target.with_name(target.name + ".part")
            try:
                status = self.transport.download("/api/v1/judge/tasks/%d/blobs/%s" % (task_id, sha256), tmp)
                if status != 200:
                    raise RuntimeError("取内容 %s 失败：HTTP %d" % (sha256[:12], status))
                if _sha256_of(tmp) != sha256:
                    raise RuntimeError("取到的内容与 sha256 不符：%s" % sha256[:12])
                os.replace(str(tmp), str(target))
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass  # 正常路径上已经改名走了
            return target

    def _testdata(self, task_id: int, sha256: str, slot: int) -> Path:
        """取数据包（按 sha256 缓存），并把缓存总量压回上限。"""
        target = self.cache_dir / ("%s.zip" % sha256)
        self._in_use[slot] = target
        stamp = _stamp(target)
        if stamp is None or self._verified.get(target) != stamp:
            self._fetch(task_id, sha256, target)
        with self._fetch_lock:
            os.utime(str(target), None)  # 记下"刚用过"，清理时先删最久没用的
            self._verified[target] = _stamp(target)
            self._prune_cache()
        return target

    def _prune_cache(self) -> None:
        packs = []
        for path in self.cache_dir.glob("*.zip"):
            try:
                info = path.stat()
            except OSError:
                continue
            packs.append((info.st_mtime, info.st_size, path))
        total = sum(size for _, size, _ in packs)
        keep = set(self._in_use.values())
        for _, size, path in sorted(packs, key=lambda item: item[0]):
            if total <= MAX_CACHE_BYTES:
                return
            if path in keep:
                continue
            try:
                path.unlink()
            except OSError as exc:
                log.warning("清理数据包缓存 %s 失败：%s", path.name, exc)
                continue
            self._verified.pop(path, None)
            total -= size

    def poll(self, want: int) -> Optional[Dict[str, Any]]:
        """报状态，``want`` = 1 时顺带领任务。返回领到的任务（没有为 None），命令记进 ``self.command``。

        服务端太旧（没有 ``/poll``，404）时退回旧的 ``/lease``：照样能评，只是收不到命令。
        """
        body = dict(self.status, slots=self.slots, poll_seconds=self.poll_seconds, want=1 if want else 0)
        if self._report_running:
            # 手上没有也报空表：服务端据此发现"派了、但响应丢在路上"的任务，尽快退回队列
            body["running"] = sorted(self._active.values())
        status, raw = self.transport.request("POST", "/api/v1/judge/poll", body)
        # 服务端比评测机旧，不认 ``features`` / ``running`` / ``environment``（请求体多一个键就 422，错误里点名这个
        # 字段）：去掉它点名的，照常 poll。别的 422 不是这个原因，不能因此丢掉能力
        unknown = [key for key in ("features", "running", "environment")
                   if status == 422 and key in body and b'"%s"' % key.encode() in raw]
        if unknown:
            for key in unknown:
                body.pop(key)
                self.status.pop(key, None)
            if "running" in unknown:
                self._report_running = False
            status, raw = self.transport.request("POST", "/api/v1/judge/poll", body)
        if status == 404:
            if not want:
                return None
            status, raw = self.transport.request("POST", "/api/v1/judge/lease")
            if status == 204:
                return None
            if status != 200:
                raise RuntimeError("领任务失败：HTTP %d %s" % (status, raw[:200].decode("utf-8", "replace")))
            return json.loads(raw.decode("utf-8"))
        if status != 200:
            raise RuntimeError("和服务端通信失败：HTTP %d %s" % (status, raw[:200].decode("utf-8", "replace")))
        reply = json.loads(raw.decode("utf-8"))
        command = reply.get("command") or "run"
        if command == "uninstall" and self.command != "uninstall":
            # 比停止 / 重启优先：手上有重启在等也改成卸载
            log.info("服务端要求卸载：不再领新任务，评完手上的任务后告别并清理")
            self.command = command
            self.restart_slots = None
            self.stop()
        elif command in ("stop", "restart") and self.command == "run":
            log.info("服务端要求%s：评完手上的任务后%s", "停止" if command == "stop" else "重启",
                     "退出" if command == "stop" else "重启")
            self.command = command
            self.stop()
        elif command == "setup" and self.command == "run" and self._setup_factory and not self._setup_wanted:
            wanted = reply.get("setup") or {}
            self._setup_wanted = (str(wanted.get("action")), [str(name) for name in wanted.get("components") or []])
            log.info("服务端要求管理环境（%s %s）：评完手上的任务后开始", self._setup_wanted[0], " ".join(self._setup_wanted[1]))
        self._apply_slots(reply.get("slots"))
        return reply.get("task")

    def _apply_slots(self, wanted: Any) -> None:
        """管理端改了并发数：评完手上的任务后以新的 ``--slots`` 重启（只 isolate 能大于 1）。"""
        if isinstance(wanted, bool) or not isinstance(wanted, int) or self.command != "run":
            return
        if wanted == self.slots or not 1 <= wanted <= MAX_SLOTS:
            return
        if wanted > 1 and self.backend != "isolate":
            return
        log.info("服务端把并发数改为 %d：评完手上的任务后重启", wanted)
        self.restart_slots = wanted
        self.command = "restart"
        self.stop()

    def _advance_setup(self, idle: bool) -> None:
        """环境操作走一步：手上的评完就开始，进行时照常 poll 报进度，做完（或失败）重启，重新自检。"""
        if self._setup is None:
            if not idle or self._stop:
                return
            assert self._setup_factory is not None and self._setup_wanted is not None
            try:
                self._setup = self._setup_factory(*self._setup_wanted)
                self._setup.start()
            except OSError as exc:
                log.error("没法开始管理环境：%s", exc)
                self._setup_done("failed", str(exc))
                return
        state, message = self._setup.poll()
        if state != "running":
            self._setup_done(state, message)
            return
        self._report_setup(state, message)

    def _report_setup(self, state: str, message: str) -> None:
        if "environment" in self.status:
            self.status["environment"] = dict(self.status["environment"], setup=state, message=message[:300])

    def _setup_done(self, state: str, message: str) -> None:
        log.info("环境操作%s %s", "完成，重启自检" if state == "done" else "失败，重启：", message)
        self._report_setup(state, message)
        self.setup_failure = message if state == "failed" else ""
        self.command = "restart"
        self.stop()

    def _ready(self) -> bool:
        """能不能领新任务。没有 g++ 时不领：选手的 C++ 代码与 checker 都编译不了，领了只会记系统错误。"""
        components = (self.status.get("environment") or {}).get("components")
        return not self._stop and not self._setup_wanted and (components is None or "gxx" in components)

    def run_once(self) -> bool:
        """领一个任务并评完。没有任务返回 False。"""
        task = self.poll(want=1)
        if task is None:
            return False
        self._run_task(task, 0)
        return True

    def _run_task(self, task: Dict[str, Any], slot: int) -> None:
        task_id = int(task["id"])
        log.info("评测 #%d：%s / %s", task_id, task["player_no"], task["problem"]["ident"])
        try:
            outcome = self._judge(task, slot)
        except Exception as exc:  # noqa: BLE001 - 评测系统自己的问题一律 SE、退回队列
            log.exception("评测 #%d 出错", task_id)
            self._submit("/api/v1/judge/tasks/%d/fail" % task_id, {"message": str(exc)[:2000]})
            return
        self.status["isolated"] = bool(outcome.isolated)
        document = outcome.to_result_json()
        body = {
            "score": document.pop("score"), "max_score": document.pop("max_score"),
            "status": document.pop("status"), "detail": document,
        }
        status = self._submit("/api/v1/judge/tasks/%d/result" % task_id, body)
        if status is not None and status != 200:
            log.warning("交结果 #%d 失败：HTTP %d（任务可能已被重测替换）", task_id, status)

    def _submit(self, path: str, body: Dict[str, Any]) -> Optional[int]:
        """交结果 / 报出错。连不上或 5xx 时退避重试：评了几分钟的结果不能因为网络抖一下就白评。

        返回最后的 HTTP 状态；始终连不上返回 None（任务等租约到期回队列）。4xx 不重试。
        """
        for wait in SUBMIT_RETRY_SECONDS + (None,):
            try:
                status = self.transport.request("POST", path, body)[0]  # type: Optional[int]
                problem = "HTTP %d" % status
            except Exception as exc:  # noqa: BLE001 - 网络错误的类型很杂，一律当成连不上
                status, problem = None, str(exc)
            if status is not None and status < 500:
                return status
            if wait is None:
                log.error("%s 交不上去（%s），放弃：任务等租约到期回队列", path, problem)
                return status
            log.warning("%s 交不上去（%s），%d 秒后重试", path, problem, wait)
            time.sleep(wait)
        return None  # pragma: no cover - 上面的循环必然返回

    def _factory_for(self, slot: int) -> Callable[[], sb.Sandbox]:
        if slot == 0:
            return self.sandbox_factory
        return lambda: self.sandbox_factory(slot)

    def _phase(self, task_id: int, phase: str) -> None:
        """报告阶段（编译中 / 评测中）；服务端太旧（404）或网络抖动都不影响评测。"""
        try:
            self.transport.request("POST", "/api/v1/judge/tasks/%d/phase" % task_id, {"phase": phase})
        except Exception:  # noqa: BLE001
            log.debug("报告阶段失败", exc_info=True)

    def _judge(self, task: Dict[str, Any], slot: int = 0) -> runner.JudgeOutcome:
        task_id = int(task["id"])
        testdata_sha = task["testdata"]["sha256"]
        testdata = self._testdata(task_id, testdata_sha, slot)
        # 放在缓存目录下：Windows 上缓存目录禁止低完整性进程读，别的选手程序读不到这份代码
        work = Path(tempfile.mkdtemp(prefix="syncoj-judge-src-", dir=str(self.cache_dir)))
        on_phase = lambda phase: self._phase(task_id, phase)  # noqa: E731
        try:
            problem = task["problem"]
            config = runner.ProblemConfig(
                ident=problem["ident"],
                time_limit_ms=int(problem["time_limit_ms"]),
                memory_limit_mb=int(problem["memory_limit_mb"]),
                io_mode=problem.get("io_mode") or "stdio",
                input_file=problem.get("input_file") or None,
                output_file=problem.get("output_file") or None,
                compile_flags=problem.get("compile_flags"),
                problem_type=problem.get("problem_type") or "traditional",
                compare_mode=problem.get("compare_mode") or "both",
                stack_limit_mb=problem.get("stack_limit_mb") or None,
                retest_percent=int(problem.get("retest_percent") or 0),
            )
            if config.problem_type == "answer_only":
                answers: Dict[str, Optional[Path]] = {}
                names: Dict[str, str] = {}
                for index, item in enumerate(task.get("sources") or []):
                    case = str(item["case"])
                    names[case] = str(item.get("name") or "")
                    answers[case] = None
                    if item.get("sha256"):
                        answers[case] = self._fetch(task_id, item["sha256"], work / ("answer-%d" % index))
                return runner.judge_answers(answers, names, testdata, config, self._factory_for(slot),
                                            on_phase=on_phase, builds=self.builds)
            source_name = Path(task["source"]["path"] or "main.cpp").name
            source = self._fetch(task_id, task["source"]["sha256"], work / source_name)
            return runner.judge(source, source_name, testdata, config, self._factory_for(slot), on_phase=on_phase,
                                builds=self.builds)
        finally:
            import shutil

            shutil.rmtree(str(work), ignore_errors=True)

    def _slot_main(self, task: Dict[str, Any], slot: int) -> None:
        try:
            self._run_task(task, slot)
        finally:
            self._finished.add(slot)
            self._wake.set()

    def _relocate(self) -> bool:
        find = getattr(self.transport, "relocate", None)
        if find is None or self._stop:
            return False
        try:
            return bool(find())
        except Exception as exc:  # noqa: BLE001 - 找不回来就照旧重试原地址
            log.warning("找服务端的新地址时出错：%s", exc)
            return False

    def run_forever(self, poll_seconds: Optional[float] = None) -> int:
        """主循环：有空位就领任务（每个任务一个线程），没空位也每个轮询间隔 poll 一次报平安。

        停止（信号或服务端命令）后不再领新任务，等手上的评完再返回。
        """
        if poll_seconds is not None:
            self.poll_seconds = float(poll_seconds)
        running: Dict[int, threading.Thread] = {}
        failures = 0
        while True:
            for slot, thread in list(running.items()):
                # 只看 is_alive 会漏：主循环被叫醒时线程可能还差最后一步没退，那就要白等一个轮询间隔
                if slot in self._finished or not thread.is_alive():
                    thread.join()
                    self._finished.discard(slot)
                    del running[slot]
                    self._active.pop(slot, None)
            if self._setup_wanted and self.command == "run":
                self._advance_setup(idle=not running)
            if self._stop and not running:
                break
            free = [slot for slot in range(self.slots) if slot not in running]
            self._wake.clear()
            task = None
            try:
                task = self.poll(want=1 if free and self._ready() else 0)
                failures = 0
            except Exception as exc:  # noqa: BLE001 - 服务端暂时连不上之类：退避后重试
                failures += 1
                log.warning("和服务端通信失败（第 %d 次）：%s", failures, exc)
                if failures >= RELOCATE_AFTER_FAILURES and self._relocate():
                    failures = 0
                    continue
            if task is not None:
                slot = free[0]
                thread = threading.Thread(target=self._slot_main, args=(task, slot),
                                          name="judge-slot-%d" % slot, daemon=True)
                running[slot] = thread
                self._active[slot] = int(task["id"])
                thread.start()
                if len(free) > 1:
                    continue  # 还有空位：马上再领
            wait = min(self.poll_seconds * (2 ** min(failures, 4)), max(MAX_RETRY_SECONDS, self.poll_seconds))
            if self._stop and running:
                wait = min(wait, 1.0)
            self._wake.wait(wait)
        return 0


def with_slots(args: List[str], slots: Optional[int]) -> List[str]:
    """命令行参数里的 ``--slots`` 换成 ``slots``（``--slots N`` 与 ``--slots=N`` 两种写法都认；
    没有就追加）。``slots`` 为 None 时原样返回。"""
    if slots is None:
        return list(args)
    out: List[str] = []
    skip = False
    for item in args:
        if skip:
            skip = False
            continue
        if item == "--slots":
            skip = True
            continue
        if item.startswith("--slots="):
            continue
        out.append(item)
    return out + ["--slots", str(int(slots))]


def restart_argv(slots: Optional[int] = None) -> List[str]:
    """以同样的参数（``slots`` 给了就换掉 ``--slots``）重启自己的命令行。

    从 zipapp（``python algogauge-judge.pyz …``）启动时原样重跑那个 pyz；``-m`` / 安装后的
    ``algogauge-judge`` 入口（Windows 上是 .exe，不能交给 python）一律换成 ``-m``。
    """
    argv0 = sys.argv[0] if sys.argv else ""
    args = with_slots(sys.argv[1:], slots)
    if argv0 and os.path.isfile(argv0) and _is_zip(argv0):
        return [sys.executable, argv0] + args
    return [sys.executable, "-m", "syncoj_server.judging.worker"] + args


def _is_zip(path: str) -> bool:
    import zipfile

    try:
        return zipfile.is_zipfile(path)
    except OSError:
        return False


def restart_self(slots: Optional[int] = None) -> None:
    """Linux 上原地 exec（同一个进程号，systemd 看来服务没断）；Windows 上 exec 会换进程号、
    父进程（计划任务）以为它已退出，所以改为起一个新进程再退出。"""
    argv = restart_argv(slots)
    log.info("重启：%s", " ".join(argv))
    logging.shutdown()
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(argv, close_fds=True, creationflags=flags)
        return
    os.execv(sys.executable, argv)


def _stamp(path: Path) -> Optional[Tuple[int, int, int]]:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def harden_windows_paths(paths: List[Path]) -> None:
    """Windows：令牌文件与数据包缓存设 NO_READ_UP 标签，低完整性的选手程序读不到（§12）。
    install.ps1 已经设过时这里只是确认；设不上只告警（评测照常）。"""
    from .sandbox_win import ensure_no_read_up

    for path in paths:
        try:
            problem = ensure_no_read_up(path)
        except Exception as exc:  # noqa: BLE001 - 加固失败不该让评测机起不来
            problem = str(exc)
        if problem:
            log.warning("没能禁止低完整性进程读 %s：%s", path, problem)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="algogauge-judge", description="算衡评测机（自带沙箱评测）")
    parser.add_argument("--server", required=True, help="服务端管理端口地址，如 http://10.0.0.5:8000")
    parser.add_argument("--token-file", required=True, help="管理端「评测机」签发的令牌（文件里只有这一行）")
    parser.add_argument("--backend", choices=list(sb.BACKENDS), default=None,
                        help="沙箱：isolate（Linux 默认、推荐）/ rlimit（只给开发自测，不隔离网络与文件系统）"
                             " / winjob（Windows 默认，Job Object 限资源 + 低完整性级别，不隔离网络）")
    parser.add_argument("--run-as", default=None, help="rlimit 后端以 root 运行时，选手程序换成这个账号跑")
    parser.add_argument("--box-id", type=int, default=0, help="isolate 的 box 编号（同机多个 worker 要各不相同）")
    parser.add_argument("--trusted-box-id", type=int, default=None,
                        help="isolate 评测侧 box（checker / interactor / grader）的起始编号；默认 --box-id + 500，"
                             "并发位依次 +1。同机各 worker 的号段不能重叠")
    parser.add_argument("--isolate", default="isolate", help="isolate 可执行文件路径")
    parser.add_argument("--cgroups", action="store_true", help="isolate 用 cgroup 记内存（需要 isolate 配好 cgroup）")
    parser.add_argument("--cache-dir", default=None, help="数据包缓存目录（默认 ~/.cache/algogauge-judge）")
    parser.add_argument("--box-dir", default=None,
                        help="rlimit / winjob 的工作目录放在这里（默认系统临时目录；winjob 遇到非 ASCII 路径自动换）")
    parser.add_argument("--poll", type=float, default=DEFAULT_POLL_SECONDS, help="没有任务时多久问一次（秒）")
    parser.add_argument("--slots", type=int, default=1,
                        help="同时评几个任务（isolate 的 box 编号从 --box-id 起依次占用；管理端改了会以新值重启）")
    parser.add_argument("--log-file", default=None, help="日志写到这个文件（默认 stderr）")
    parser.add_argument("--install-manifest", default=None,
                        help="安装脚本写的 install.json（记安装方式，远程卸载时据此清理；默认在 pyz 同目录找）")
    parser.add_argument("--once", action="store_true", help="只评一个任务就退出（调试）")
    parser.add_argument("--verbose", "-v", action="store_true")
    return parser


def setup_factory(manifest: uninstall.Manifest, cache: Path
                  ) -> Tuple[Path, Optional[Callable[[str, List[str]], toolchain.Request]]]:
    """``(状态与安装记录所在的目录, 怎么请求环境操作)``；这台机器上做不了时后者为 None。

    安装脚本装的：写标记，由 root / SYSTEM 去做。本机评测机与手动运行：自己是 root 才行。"""
    if manifest.setup_marker is not None and manifest.source is not None:
        state_dir, marker = manifest.source.parent, manifest.setup_marker  # type: Path, Optional[Path]
    elif manifest.kind in ("local", "manual") and hasattr(os, "geteuid") and os.geteuid() == 0:
        state_dir, marker = cache, None
    else:
        return (manifest.source.parent if manifest.source is not None else cache), None
    return state_dir, lambda action, names: toolchain.Request(action, names, state_dir, marker)


def default_cache_dir(parent: Path) -> Path:
    """手动运行时的缓存目录；0.17.0 之前叫 ``syncoj-judge``，改个名接着用（ADR-0027）。"""
    current, legacy = parent / "algogauge-judge", parent / "syncoj-judge"
    if legacy.is_dir() and not current.exists():
        try:
            legacy.rename(current)
        except OSError:
            return legacy
    return current


FAILURE_NAME = ".setup-failed"


def describe_environment(state_dir: Path, cache: Path) -> Dict[str, Any]:
    """报给服务端的环境现状；上一次操作失败过就带上原因，直到下一次操作。"""
    root = toolchain.program_dir()
    path = os.environ.get("PATH", "") if sys.platform == "win32" else toolchain.search_path(root)
    failure = ""
    try:
        failure = (cache / FAILURE_NAME).read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return {"components": toolchain.inventory(path, state_dir),
            "setup": "failed" if failure else "idle", "message": failure[:300]}


def remember_failure(cache: Path, message: Optional[str]) -> None:
    """重启后的新进程据此接着报失败原因。"""
    target = cache / FAILURE_NAME
    try:
        if message:
            target.write_text(message, encoding="utf-8")
        elif message is not None and target.exists():
            target.unlink()
    except OSError as exc:
        log.warning("记不下环境操作的结果：%s", exc)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    adopted = envnames.adopt_legacy()
    if adopted:
        print("[!] " + envnames.notice(adopted), file=sys.stderr)
    if argv[:1] == ["setup-env"]:
        return toolchain.main(argv[1:])
    args = build_parser().parse_args(argv)
    backend = args.backend or sb.default_backend(sys.platform)
    problem = sb.backend_problem(backend, sys.platform, run_as=args.run_as)
    if problem:
        print("错误：" + problem, file=sys.stderr)
        return 2
    if not 1 <= args.slots <= MAX_SLOTS:
        print("--slots 要是 1 到 %d 的整数" % MAX_SLOTS, file=sys.stderr)
        return 2
    if args.slots > 1 and backend != "isolate":
        # rlimit / winjob 的并发任务以同一个账号运行，能互相读写工作目录（看到别人的答案、改别人的输出）
        print("--slots 大于 1 只能用 isolate 后端（每个 box 一个账号）", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        filename=args.log_file,
    )
    cache = Path(args.cache_dir) if args.cache_dir else default_cache_dir(Path.home() / ".cache")
    manifest = uninstall.load_manifest(
        Path(args.install_manifest) if args.install_manifest else uninstall.default_manifest_path()
    )
    if uninstall.already_requested(manifest, cache):
        # 告别过、等 root / SYSTEM 来清理（令牌可能已经删了）：别起来，更别反复重启
        log.info("已告别服务端、等待清理（%s）：不再启动", manifest.marker_path(cache))
        return 0
    token = Path(args.token_file).read_text(encoding="utf-8").strip()
    toolchain.activate(toolchain.program_dir())
    state_dir, setup = setup_factory(manifest, cache)

    trusted_base = args.box_id + sb.TRUSTED_BOX_OFFSET if args.trusted_box_id is None else args.trusted_box_id
    if backend == "isolate":
        users = set(range(args.box_id, args.box_id + args.slots))
        trusted = set(range(trusted_base, trusted_base + args.slots))
        if users & trusted or not 0 <= min(trusted) or max(trusted) >= 1000:
            print("--trusted-box-id 的号段（%d 起 %d 个）要在 0..999 内、且不能与 --box-id 的号段重叠"
                  % (trusted_base, args.slots), file=sys.stderr)
            return 2

    def factory(slot: int = 0) -> sb.Sandbox:
        return sb.make_sandbox(
            backend, run_as=args.run_as, box_id=args.box_id + slot,
            isolate_binary=args.isolate, cgroups=args.cgroups,
            base=Path(args.box_dir) if args.box_dir else None,
            trusted_box_id=trusted_base + slot,
        )

    if backend == "winjob":
        log.warning("winjob 后端不隔离网络：选手程序以低完整性级别运行，仍能联网")
        cache.mkdir(parents=True, exist_ok=True)
        harden_windows_paths([Path(args.token_file), cache])
    if backend == "rlimit":
        log.warning("rlimit 后端不隔离网络与文件系统：只用于开发自测，正式考试请用 isolate")
        if hasattr(os, "geteuid") and os.geteuid() == 0 and not args.run_as:
            print("rlimit 后端以 root 运行时必须给 --run-as <普通账号>", file=sys.stderr)
            return 2
    worker = Worker(Transport(args.server, token), factory, cache,
                    slots=args.slots, backend=backend, poll_seconds=args.poll,
                    languages=usable_languages(factory), setup=setup,
                    environment=describe_environment(state_dir, cache))
    signal.signal(signal.SIGTERM, worker.stop)
    signal.signal(signal.SIGINT, worker.stop)
    if args.once:
        return 0 if worker.run_once() else 1
    code = worker.run_forever()
    remember_failure(cache, worker.setup_failure)
    if worker.command == "uninstall":
        return uninstall.finish(worker.transport, manifest, Path(args.token_file), cache,
                                program=sys.argv[0] if sys.argv else None)
    if worker.restart_requested:
        restart_self(worker.restart_slots)
    return code


if __name__ == "__main__":
    sys.exit(main())
