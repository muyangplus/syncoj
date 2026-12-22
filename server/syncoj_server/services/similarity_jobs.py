"""代码相似度比对的取数与调度（§13.2）。算法在 ``code_similarity.py``。

* **单独一个子进程**算，不占服务端的 GIL：心跳、收代码与管理端查询都在这个进程里，
  纯 Python 的长计算放进线程会把它们一起拖慢（§4.3 量过）。子进程还把自己降到最低优先级。
* 整个服务端**同时只算一场**。
* 结果只在内存里，服务端重启就没了，再点一次即可：几百人的场次也只要几秒，
  不值得为它加表，也免得删了代码还留着一份谁像谁的名单。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select

from ..models import Player, SourceFile, utcnow
from . import builtin_judge, matching, problem_rules
from .code_similarity import LANGUAGE_OF, MAX_CODE_BYTES

__all__ = ["Source", "Report", "SimilarityJobs", "Workload", "collect"]

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 600.0
#: 内存里最多留几场的结果，最早的先丢
KEEP_REPORTS = 20

IDLE, RUNNING, DONE, FAILED = "idle", "running", "done", "failed"
#: 没有参加比对的原因
AMBIGUOUS, TOO_LARGE, TOO_SHORT, UNREADABLE = "ambiguous", "too_large", "too_short", "unreadable"


@dataclass(frozen=True)
class Source:
    path: str
    sha256: str

    @property
    def suffix(self) -> str:
        return PurePosixPath(self.path).suffix.lower()


@dataclass
class Workload:
    """一场要比的代码：每题每人一份。"""

    problems: List[Tuple[str, Optional[str]]]
    #: ident → player_id → 代码
    sources: Dict[str, Dict[int, Source]]
    #: ``(player_id, ident, 原因)``
    skipped: List[Tuple[int, str, str]]

    @property
    def files(self) -> int:
        return sum(len(rows) for rows in self.sources.values())


@dataclass
class Pair:
    id: int
    problem: str
    left: int
    right: int
    similarity: int
    left_covered: int
    right_covered: int


@dataclass
class Report:
    workload: Workload
    finished_at: datetime
    pairs: List[Pair]
    #: ident → 比了几份 / 达到下限的有几对（可能多于列出的）
    compared: Dict[str, int]
    found: Dict[str, int]
    skipped: List[Tuple[int, str, str]]
    common: Dict[str, List[int]]


@dataclass
class _Slot:
    #: 场次的创建时间。SQLite 会复用被删场次的 id，对不上就是另一场
    created_at: datetime
    state: str = IDLE
    started_at: Optional[datetime] = None
    error: Optional[str] = None
    report: Optional[Report] = None


def collect(session, contest_id: int, settings) -> Workload:
    """每题每人选出一份代码：还在机器上的、内容已存下的、归到这道题的源文件。

    多份候选时与自带评测同一条规矩：优先文件名与题目同名的，还分不出来就不比、如实列出。
    提交答案题没有代码，跳过。
    """
    rows = [
        row for row in problem_rules.problems_of(session, contest_id)
        if builtin_judge.problem_type_of(row) != "answer_only"
    ]
    # 归题要用全部题目的模式（先命中的胜出），否则答案文件会落到别的题上
    rules = problem_rules.rules_for(session, contest_id, settings)
    graders = {row.ident: builtin_judge.grader_names(row) for row in rows}

    candidates: Dict[Tuple[str, int], List[Any]] = defaultdict(list)
    for item in session.execute(
        select(SourceFile.player_id, SourceFile.rel_path, SourceFile.sha256, SourceFile.size)
        .join(Player, SourceFile.player_id == Player.id)
        .where(
            Player.contest_id == contest_id,
            SourceFile.deleted_at.is_(None),
            SourceFile.content_stored.is_(True),
        )
        .order_by(SourceFile.player_id, SourceFile.rel_path)
    ):
        path = PurePosixPath(item.rel_path)
        if path.suffix.lower() not in LANGUAGE_OF:
            continue
        ident = matching.match_problem(item.rel_path, rules)
        if ident in graders and path.name not in graders[ident]:
            candidates[(ident, item.player_id)].append(item)

    sources: Dict[str, Dict[int, Source]] = {row.ident: {} for row in rows}
    skipped: List[Tuple[int, str, str]] = []
    for (ident, player_id), items in candidates.items():
        if len(items) > 1:
            items = [i for i in items if PurePosixPath(i.rel_path).stem == ident] or items
        if len(items) > 1:
            skipped.append((player_id, ident, AMBIGUOUS))
        elif int(items[0].size or 0) > MAX_CODE_BYTES:
            skipped.append((player_id, ident, TOO_LARGE))
        else:
            sources[ident][player_id] = Source(items[0].rel_path, items[0].sha256)
    return Workload(problems=[(row.ident, row.title) for row in rows], sources=sources, skipped=skipped)


@dataclass
class SimilarityJobs:
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _slots: "OrderedDict[int, _Slot]" = field(default_factory=OrderedDict)
    _process: Optional["subprocess.Popen[bytes]"] = None
    _busy: Optional[int] = None
    _closed: bool = False
    _next_pair: int = 1

    def snapshot(self, contest_id: int, created_at: datetime) -> _Slot:
        """这一场现在的状态；没算过就是 ``idle``。返回副本，调用方随便读。"""
        with self._lock:
            slot = self._slots.get(contest_id)
            if slot is None or slot.created_at != created_at:
                return _Slot(created_at=created_at)
            return _Slot(slot.created_at, slot.state, slot.started_at, slot.error, slot.report)

    def start(self, contest_id: int, created_at: datetime, workload: Workload, blobs) -> bool:
        """开始算。已经有一场在算时返回 False。上一次的结果留到新结果出来为止。"""
        with self._lock:
            if self._busy is not None or self._closed:
                return False
            old = self._slots.pop(contest_id, None)
            slot = _Slot(created_at=created_at, state=RUNNING, started_at=utcnow())
            if old is not None and old.created_at == created_at:
                slot.report = old.report
            self._slots[contest_id] = slot
            while len(self._slots) > KEEP_REPORTS:
                self._slots.popitem(last=False)
            self._busy = contest_id
        threading.Thread(
            target=self._run, args=(slot, workload, blobs), name="similarity", daemon=True
        ).start()
        return True

    def shutdown(self) -> None:
        """服务端退出：不等结果，直接结束子进程。"""
        with self._lock:
            self._closed = True
            process = self._process
        if process is not None and process.poll() is None:
            process.kill()

    # ---- 后台线程 ----

    def _run(self, slot: _Slot, workload: Workload, blobs) -> None:
        report: Optional[Report] = None
        error: Optional[str] = None
        try:
            report = self._report(workload, self._compute(workload, blobs))
        except subprocess.TimeoutExpired:
            error = "超过 %d 分钟没有算完" % (TIMEOUT_SECONDS // 60)
        except Exception as exc:
            log.exception("代码相似度比对失败")
            error = str(exc) or type(exc).__name__
        with self._lock:
            slot.state = FAILED if report is None else DONE
            slot.error = error
            if report is not None:
                slot.report = report
            self._busy = None

    def _compute(self, workload: Workload, blobs) -> List[Dict[str, Any]]:
        job = {
            "problems": [
                {
                    "ident": ident,
                    "files": [
                        {"id": player_id, "path": str(blobs.path_for(source.sha256)), "suffix": source.suffix}
                        for player_id, source in workload.sources[ident].items()
                    ],
                }
                for ident, _title in workload.problems
            ]
        }
        env = dict(os.environ)
        # 子进程要 import 到同一份 syncoj_server（开发检出、可编辑安装都一样）
        package_parent = str(Path(__file__).resolve().parents[2])
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [package_parent, env.get("PYTHONPATH")]))
        with self._lock:
            if self._closed:
                raise RuntimeError("服务端正在停止")
            process = subprocess.Popen(
                [sys.executable, "-m", "syncoj_server.services.code_similarity"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                # Windows 没有 nice，优先级只能在启动时给
                creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0),
            )
            self._process = process
        try:
            out, err = process.communicate(json.dumps(job).encode("utf-8"), timeout=TIMEOUT_SECONDS)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
            with self._lock:
                self._process = None
        if process.returncode != 0:
            tail = err.decode("utf-8", "replace").strip().splitlines()[-1:]
            raise RuntimeError("比对进程异常退出（%d）%s" % (process.returncode, "".join("：" + t for t in tail)))
        return json.loads(out.decode("utf-8"))["problems"]

    def _report(self, workload: Workload, results: List[Dict[str, Any]]) -> Report:
        pairs: List[Pair] = []
        skipped = list(workload.skipped)
        with self._lock:
            for result in results:
                ident = result["ident"]
                skipped += [(player_id, ident, TOO_SHORT) for player_id in result["short"]]
                skipped += [(player_id, ident, UNREADABLE) for player_id in result["unreadable"]]
                for left, right, similarity, left_covered, right_covered in result["pairs"]:
                    # 编号一直往上加：重新比对之后，旧页面上的编号只会查不到，不会指到别人
                    pairs.append(Pair(
                        self._next_pair, ident, left, right, similarity, left_covered, right_covered,
                    ))
                    self._next_pair += 1
        pairs.sort(key=lambda pair: (-pair.similarity, pair.id))
        return Report(
            workload=workload,
            finished_at=utcnow(),
            pairs=pairs,
            compared={r["ident"]: r["compared"] for r in results},
            found={r["ident"]: r["found"] for r in results},
            skipped=skipped,
            common={r["ident"]: r["common"] for r in results},
        )
