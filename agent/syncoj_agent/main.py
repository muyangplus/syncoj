"""Agent 主循环。

一轮 ``cycle()`` 的顺序是固定的：

    扫描 -> tick -> 上传 -> 下载 -> （升级） -> 按服务端指定周期休眠

**为什么扫描放在最前**：tick 请求体里带的就是这一轮扫描结果，扫描必须是最新的。
**为什么上传在 tick 之后**：服务端用它自己的台账决定"要什么"，Agent 不自行判断
该传什么 —— 判断权在服务端，Agent 只执行。这让"谁传过什么"只有一个权威来源。

未配对 / 没有场次的机器走的是**另一条路**：只心跳、不扫描（见 ``_pending_tick``）。
它没有准考证号，扫描目录里的 ``{player_no}`` 展开不出来，扫出来的相对路径也没法
归属到任何人。这两种状态看起来都像"注册成功了"，但该做的事完全不同。

各步骤分在同目录的 ``identity`` / ``transfer`` / ``selfupdate`` / ``reporting`` / ``relocate``，
这里只留生命周期、扫描、一轮的编排与命令行。
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import random
import signal
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import __version__, announce
from .client import (
    AgentClient,
    AgentError,
    AuthError,
    BootstrapKeyError,
    NetworkError,
    RateLimited,
    UnboundError,
)
from .cloudconfig import CloudConfig
from .config import PREFIX_AUTO, PREFIX_NONE, AgentConfig, ConfigError, expand_placeholders
from .constants import (
    DIAGNOSTICS_ERROR_CONSECUTIVE_FAILURES,
    ENROLL_AGAIN_HINT,
    ENROLL_UNIT_NAME,  # noqa: F401 - 测试从这里取
    enroll_unit_name,
    EXIT_RESTART,
    MAX_BACKOFF,
    NETWORK_RETRY_JITTER,
    NETWORK_WARN_EVERY,
    REDISCOVER_AFTER_FAILURES,
    REGISTRATION_POLL_SECONDS,
    WATCHDOG_MIN_SECONDS,
)
from .desktop import DesktopSteps, run_session
from .download import sweep_stale_parts
from .identity import IdentitySteps
from .payload import (
    _as_int_or_none,
    build_tick_payload,
    _disk_free,
    join_report_path,
    state_from_payload,
)
from .policy import DEFAULT_POLICY, merge_policy
from .relocate import RelocateSteps
from .reporting import ReportingSteps
from .scan import ScanOutcome, ScanPolicy, scan_directory
from .selfupdate import SelfUpdateSteps
from .state import (
    STATE_READY,
    STATE_UNCLAIMED,
    STATE_WAITING,
    Credential,
    HashCache,
    declared_xdg_desktop,
    load_credential,
    load_server_uuid,
    resolve_machine_fingerprint,
    resolve_machine_id,
    resolve_machine_uuid,
)
from .transfer import TransferSteps
from .watchdog import RoundTimeout, arm_watchdog, disarm_watchdog, watchdog_supported

__all__ = [
    "Agent",
    "main",
    "build_tick_payload",
    "join_report_path",
    "state_from_payload",
]

log = logging.getLogger("syncoj.agent")


class Agent(IdentitySteps, TransferSteps, SelfUpdateSteps, ReportingSteps, RelocateSteps, DesktopSteps):
    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        #: 是否往选手桌面写 / 删提示文件。``--provision``（root 跑的注册单元）关掉它：
        #: 桌面属选手，root 在那里按路径写文件，一个符号链接就能让 root 改写任意文件。
        #: 提示文件交给以选手身份运行的 Agent 服务，它下一轮就会写上。
        self.touch_desktop = True

        self.machine_id = resolve_machine_id(config.machine_id, config.state_dir)
        #: 本机身份：**优先读安装器写的权威那份**（<config-dir>/machine_uuid），
        #: 读不到才退回状态目录里那份。远程卸载令牌绑的就是这个值。
        self.machine_uuid = resolve_machine_uuid(
            config.state_dir, config.machine_uuid_file
        )
        #: 硬件指纹：快照还原后仍然不变，服务端靠它认回"原来那台机器"
        self.machine_fingerprint = resolve_machine_fingerprint()
        self.client = AgentClient(
            base_url=config.base_url,
            verify_tls=config.verify_tls,
            ca_file=config.ca_file,
            timeout=config.request_timeout,
            download_timeout=config.download_timeout,
        )
        self.cache = HashCache.load(config.hash_cache_path)
        self.policy: Dict[str, object] = dict(DEFAULT_POLICY)
        self.cloud = CloudConfig(config)
        for problem in self.cloud.load_saved():
            log.warning("上次的云控配置有一项不能用：%s", problem)

        self._stop = False
        self._backoff = 0.0
        self._pending_events: List[dict] = []
        #: 已确认完整、待上报给服务端的下发资源
        #: 待下一轮 tick 回报的下发结果（tick 成功后清空）
        self._deploy_done: List[dict] = []
        self._deploy_failed: Dict[int, str] = {}
        #: 换机恢复代码的回执，同样由下一轮 tick 带走
        self._restore_report: List[dict] = []
        #: 考后清理的回执，同上
        self._cleanup_report: List[dict] = []
        #: 桌面动作（打开考生页、启动程序）的回执，同上
        self._action_report: List[dict] = []
        #: 上一轮服务端派下来的作业：进度就按它们去分片目录里看，不再遍历整个桌面
        self._deploy_jobs: List[dict] = []
        #: 每个目标最近一次失败的原因：只在原因变化时发审计事件（否则每轮一条）
        self._deploy_fail_reason: Dict[int, str] = {}
        #: 边沿触发的事件：类别 → 上一次上报时的特征（见 _emit_on_change）
        self._edge_state: Dict[str, str] = {}
        self._credential: Optional[Credential] = None
        #: 收到"激活新版本"后置位，主循环据此退出让 systemd 重启
        self._restart_requested = False
        #: 本进程内已经**处理完**（失败、或 stage 模式下已暂存）的发布
        #: ``(version, sha256)``。同一份清单不再每轮重下（50 台 × 每 30 秒一次几十
        #: MB 的下载 + 一条事件）；换了版本或内容、或者进程重启之后才会再处理一次。
        self._handled_release: Optional[Tuple[str, str]] = None
        #: 升级包下载被打断后的退避：哪一份、断了几次、几时（monotonic）之后再试
        self._upgrade_retry: Optional[Tuple[Tuple[str, str], int, float]] = None
        #: 连续成功周期计数，用于确认新版本可用后清掉回滚状态
        self._healthy_cycles = 0
        self._reported_healthy = False
        #: 服务端主动通告（§11）：监听线程放候选、主循环核实
        self._announce_slot: Optional[announce.CandidateSlot] = None
        self._announce_listener: Optional[announce.AnnounceListener] = None
        self._public_key = self._load_release_public_key()
        #: 连续多少轮连不上服务端。攒够了才去局域网里问一次地址 ——
        #: 服务端重启一下、网线抖一下都会连不上，而那些情况下地址并没有变，
        #: 每轮都广播只会打扰整个局域网（见 REDISCOVER_AFTER_FAILURES）
        self._network_failures = 0
        #: 连续连不上的总轮数（只用来决定日志级别；成功一轮清零）
        self._offline_rounds = 0
        #: 上一次局域网发现没结果的说法：同样的结论只在变化时记 WARNING
        self._last_rediscover_note: Optional[str] = None
        #: 上一次 tick 成功的那台服务端的实例 ID（``<state_dir>/server_uuid``）。
        #: 失联时的局域网发现 / 主动通告只切到同一个 ID 的服务端；空 = 老状态，只验签
        self.server_uuid = load_server_uuid(config.state_dir)
        #: 扫描根与上报前缀。注册拿到准考证号之后才能确定，见 _resolve_roots()
        self._roots: List[Tuple[str, Path]] = []
        self._roots_ready = False
        #: 当前扫描根是按哪个身份 ``(player_no, contest_slug)`` 展开的。tick 回来的
        #: 身份与它不同 = 机器被改派 / 换了场次，扫描根必须重算（见 cycle）。
        self._roots_identity: Optional[Tuple[str, str]] = None
        #: 服务端可见路径 -> 本地绝对路径。每轮扫描后重建
        self._local_paths: Dict[str, Path] = {}
        #: 上一轮结束时机器处于哪一态。**状态变化**时才报审计事件 ——
        #: 每轮都报会把事件通道刷满，而它本来是用来查异常的
        self._last_state: Optional[str] = None

        #: 远程卸载：上一次失败的退避截止时刻（monotonic 秒）。**绝不每轮都去撞
        #: sudo** —— 失败可能是 sudoers 没装好、令牌过期、脚本缺失，连着撞只会刷日志。
        self._uninstall_blocked_until = 0.0
        #: 上一次失败的摘要（进 tick 的 stats.last_error；**绝不含令牌**）。
        self._last_error: Optional[str] = None
        #: 执行卸载命令的 runner：``(argv, stdin_bytes) -> (returncode, stderr)``。
        #: 默认真的跑 `sudo -n`；测试里换成假的，不碰 sudo 与 systemd。
        #: "还没注册凭据、在等注册单元"这条日志只说一次（别的每轮轮询不刷屏）
        self._registration_logged = False
        #: 上一轮"用不了的扫描根"（路径 -> 原因）。日志只在状态变化时说一次 ——
        #: 开考前那个目录**本来就不该存在**，每轮刷一条会把真正的问题埋掉。
        self._scan_missing_prev: Dict[str, str] = {}
        #: 已经记过"碰目录 mtime 失败"的目录（每个目录只说一次，debug 级）
        self._refresh_nudge_failed: set = set()
        #: 桌面一致性核对只说一次
        self._desktop_checked = False
        #: 整轮看门狗：秒数（见 WATCHDOG_MIN_SECONDS）与"这一轮有没有装着"
        self.watchdog_seconds = max(
            WATCHDOG_MIN_SECONDS, float(config.request_timeout) * 3
        )
        self._watchdog_active = False
        # ---- 诊断回传 ----
        #: 上一次**尝试**上传的时刻（成功、被限速、失败都算）。周期与最小间隔
        #: 都看它，所以"发失败"不会变成每轮都撞。
        self._diag_last_attempt = 0.0
        #: 攒着的"立即补一份"请求：``"manual"`` 或 ``"error"``（manual 优先）
        self._diag_pending: Optional[str] = None
        #: 连续上传失败次数（成功或 429 清零）
        self._diag_failures = 0
        #: 给诊断包用的几个计数（tick 次数、最近一次错误、服务端给的下一轮间隔）
        self._diag_tick_count = 0
        self._diag_last_error: Optional[str] = None
        self._diag_next_tick: Optional[int] = None
        #: 连续失败的轮数（诊断包的 tick.consecutive_failures，也是"出错补一份"的判据）
        self._consecutive_failures = 0
        #: 时钟可注入（测试推进时间，不用真等 10 分钟）
        self._monotonic = time.monotonic

    # ---------------------------------------------------------------- #
    # 生命周期
    # ---------------------------------------------------------------- #

    def request_stop(self, *_args) -> None:
        if not self._stop:
            log.info("收到停止信号，将在当前轮结束后退出")
        self._stop = True

    def _resolve_roots(self, player_no: str, contest_slug: str = "") -> List[Tuple[str, Path]]:
        """确定扫描根与上报前缀。

        前缀策略：
          ``none``  不加前缀 —— 本机只有一个选手时路径最干净
          ``auto``  取根目录名 —— 配了多个扫描目录时用它区分同名文件
          其他      字面量（支持 ``{player_no}`` / ``{contest_slug}``）

        **必须在拿到凭据后调用**：默认的扫描目录是 ``桌面/<准考证号>``，
        准考证号是注册的产物。注册之前那个目录叫什么名字根本无从得知。

        **刻意不创建缺失的根**：选手的考号目录由他自己保存文件时产生，我们不代他
        建 —— 现场表现是"老师打开桌面就多出一堆空文件夹"，而且那还掩盖了"这台机器
        根本没在收文件"这件事。缺失的根由 :meth:`_missing_scan_roots` 逐轮识别、
        上报到 ``stats.scan_missing``，扫描时跳过它（当作"这个根现在没有文件"）。
        """
        roots = self.config.resolved_roots(player_no, contest_slug)
        if not roots:
            raise ConfigError("scan.roots 至少要配置一个目录")

        policy = (self.config.scan_prefix or PREFIX_NONE).strip()
        named: List[Tuple[str, Path]] = []
        used: Dict[str, Path] = {}

        for root in roots:
            if policy == PREFIX_NONE:
                name = ""
            elif policy == PREFIX_AUTO:
                name = root.name or "root"
            else:
                name = expand_placeholders(
                    policy, player_no=player_no, contest_slug=contest_slug
                )

            if name:
                if name in used:
                    raise ConfigError(
                        "扫描目录的上报前缀重复：%s（%s 与 %s）。"
                        "请改 scan.prefix，或给其中一个目录换个名字。"
                        % (name, used[name], root)
                    )
                used[name] = root
            named.append((name, root))

        return named

    def _root_problem(self, root: Path) -> Optional[str]:
        """这个扫描根为什么用不了；能用就返回 ``None``。

        "不存在"与"被一个同名文件占着"都给一句人话 —— 后者尤其要说清：
        教师看着配置没错，而现场表现是"一个文件都收不上来"。
        """
        if root.is_dir():
            return None
        if root.exists():
            return "不是一个目录（被同名文件占着）"
        return "目录不存在"

    def _missing_scan_roots(self) -> Dict[str, str]:
        """当前用不了的扫描根：``绝对路径 -> 原因``。

        **每轮重算**，不吃 ``_roots_ready`` 缓存 —— 根会出现（选手开始保存文件）
        也可能消失，缓存了就等于永远不更新。顺便按"状态变化"记一次日志：
        缺失时记一次，后来出现了再记一次"已出现"，中间不刷。
        """
        missing: Dict[str, str] = {}
        for _name, root in self._roots:
            problem = self._root_problem(root)
            if problem is not None:
                missing[str(root)] = problem

        appeared = [path for path in self._scan_missing_prev if path not in missing]
        newly_missing = [path for path in missing if path not in self._scan_missing_prev]
        for path in sorted(newly_missing):
            log.warning(
                "扫描根不可用（%s），本轮跳过它（选手保存文件后会自动出现）：%s",
                missing[path],
                path,
            )
        for path in sorted(appeared):
            log.info("扫描根已出现，开始扫描：%s", path)
        self._scan_missing_prev = dict(missing)
        return missing

    def _ensure_roots(self, player_no: str, contest_slug: str = "") -> None:
        if self._roots_ready:
            return
        self._roots = self._resolve_roots(player_no, contest_slug)
        self._roots_identity = (player_no, contest_slug)
        self._roots_ready = True
        log.info(
            "扫描目录: %s",
            ", ".join(
                "%s%s" % (name + "/" if name else "", root) for name, root in self._roots
            ),
        )

    # ---------------------------------------------------------------- #
    # 扫描
    # ---------------------------------------------------------------- #

    def _scan(self):
        """扫描全部根目录，返回 ``(扫描结果列表, 本地路径索引, 有没有根没扫成)``。

        **用不了的根直接跳过**（不创建、不报错、不进 ``last_error``）：它现在就是
        "没有文件"，不是故障。哪几个根用不了由 :meth:`_missing_scan_roots` 单独
        识别并上报，扫描这里只负责别去碰它。
        """
        scan_policy = ScanPolicy.from_mapping(self.policy)
        max_files = int(self.policy.get("max_files", 5000))  # type: ignore[arg-type]
        results = []
        local_paths: Dict[str, Path] = {}
        skipped = 0

        cache_keys: set = set()
        budget = max_files
        for name, root in self._roots:
            if self._root_problem(root) is not None:
                skipped += 1
                continue
            if budget <= 0:
                # max_files 是**整台机器**的上限，不是每个根各一份（服务端按总数截断，
                # 多根时按根计会让总数超过服务端的上限，被截掉的文件又被判成删除）
                outcome = ScanOutcome(root=root.as_posix(), complete=False, truncated=True)
                outcome.errors.append("文件数已达上限 %d，此目录未扫描" % max_files)
                results.append((name, outcome))
                continue
            outcome = scan_directory(
                root, scan_policy, self.cache, max_files=budget,
                # 命名空间用根的绝对路径：前缀可以为空（scan_prefix=none）
                cache_namespace=str(root),
            )
            budget -= len(outcome.entries)
            results.append((name, outcome))
            cache_keys |= outcome.cache_keys
            for entry in outcome.entries:
                local_paths[join_report_path(name, entry.path)] = (
                    entry.local if entry.local is not None else root / entry.path
                )

        # 整轮扫完只 prune 一次：逐根 prune 会把别的根的条目清掉，每轮全量重算
        self.cache.prune_to(cache_keys)
        return results, local_paths, skipped

    def _build_tick_payload(self, results, local_paths, scan_complete: bool = True):
        return build_tick_payload(
            machine_id=self.machine_id,
            agent_version=__version__,
            scan_root=", ".join(str(r) for _n, r in self._roots)[:512],
            results=results,
            # 未完成下载的偏移量从磁盘实况收集，不依赖上一轮作业列表 ——
            # Agent 重启后照样能续上
            stats={
                "disk_free": _disk_free(self.config.state_dir),
                "queue": len(self._pending_events),
                # 上一次失败的摘要（比如按管理端授权卸载失败的原因）。**绝不含
                # 令牌** —— 令牌是一次 root 删除的凭据，不进任何上报字段。
                "last_error": self._last_error,
                # 哪几个扫描根现在用不了（绝对路径）。**每轮都报** —— 服务端拿它
                # 做后台提示，而"根出现了"这件事只有每轮报文里才看得出来。
                "scan_missing": sorted(self._missing_scan_roots()),
            },
            # 上一轮下载完成的结果在这里回报。差一轮无所谓 —— 而且服务端在收到
            # 回报前会继续下发该作业，Agent 会走 "内容已一致" 的跳过分支并再次
            # 上报，这恰好让"回报丢失"能自愈。
            deploy_progress=self._deploy_progress(),
            deploy_done=self._deploy_done,
            deploy_failed=[
                {"target_id": target_id, "reason": reason[:300]}
                for target_id, reason in self._deploy_failed.items()
            ],
            restore_report=self._restore_report[:1000],
            cleanup_report=self._cleanup_report[:100],
            action_report=self._action_report[:100],
            scan_complete=scan_complete,
            # 服务端据此决定"能不能发远程卸载授权"：没有信任锚的机器一定验不了签
            release_public_key=self._has_release_public_key(),
            scanned_for=(
                {"player_no": self._roots_identity[0], "contest_slug": self._roots_identity[1]}
                if self._roots_identity is not None else None
            ),
        )

    @contextmanager
    def _watchdog_paused(self):
        """临时**放宽**看门狗：升级那一段本来就该花很久。

        ``_handle_upgrade`` 里要下载（可能上百 MB）、验签、写回滚状态、切软链，
        最后还要交回给 systemd 重启 —— 拿"单轮 120 秒"去掐它是误伤，而且掐在
        切软链的中间会把机器留在最难查的状态里。所以这一段关掉闹钟，出去时按
        **完整的** ``watchdog_seconds`` 重新上（不是"剩下的零头"）。
        """
        active = self._watchdog_active
        if active:
            disarm_watchdog()
        try:
            yield
        finally:
            if active and self._watchdog_active:
                arm_watchdog(self.watchdog_seconds)

    def _pending_tick(self) -> Tuple[str, float]:
        """还没法干活的一轮：只心跳，不扫描。返回 ``(轮末状态, 等待秒数)``。

        覆盖两种状态 —— 未配对到人、以及配对好了但当前没有含本人的场次。
        轮末状态变成 ``STATE_READY`` 时，调用方接着在**同一次 cycle** 里走正常
        路径：教师刚配对完还要再等一个整周期才开始收代码，在开考前那几分钟很刺眼。

        扫描是**故意**跳过的：没有准考证号，``scan.roots`` 里的 ``{player_no}``
        展开不出来，扫出来的相对路径也没法归属到任何人。收上去只会污染台账，
        而服务端也会（正确地）把它丢掉 —— 与其传一堆没人要的数据，不如安静等着。
        """
        payload, _oversize, _errors = self._build_tick_payload([], {}, scan_complete=False)
        try:
            tick = self.client.tick(payload)
            self._note_server_uuid(tick)
        except UnboundError as exc:
            # 403：凭据**有效**，但服务端说这台机器还没配对到人（可能是刚刚被
            # 解绑，也可能是配对还没生效）。这里最要紧的是**不要重新注册** ——
            # 那样每轮都会换一个新配对码，教师手上那个永远对不上。
            log.info("服务端认为这台机器还没有配对（%s），继续等待", exc.code or exc.status)
            # 兜底用的是服务端真正会发的那个码（``pairing_required``），
            # 而不是另编一个服务端从来不发的名字 —— 两边的码表要能对上，
            # 否则日志里出现的码在服务端代码里 grep 不到。
            self._mark_unbound(exc.code or "pairing_required")
            return STATE_UNCLAIMED, self._clamp_wait(None)
        del self._cleanup_report[:]
        del self._action_report[:]

        remote_config = tick.get("config")
        if isinstance(remote_config, dict):
            self.policy = merge_policy(remote_config)
            self._apply_cloud_config(remote_config)

        # 管理端授权的卸载：**未配对的机器也要接** —— 装错了、不该装的那台恰恰多半
        # 还没配对。以前只有正常路径读这个字段，未配对的机器收到令牌也一直不动
        # （systemd 245 冒烟实测）。
        token = tick.get("uninstall_token")
        if isinstance(token, str) and token.strip():
            self._handle_uninstall_token(token.strip())

        if tick.get("diagnostics_request"):
            # 管理端按了"抓一份现场"：**待配对的机器也要能补发** —— 它卡在配对
            # 阶段的现场恰恰最有用。这条路径不会走到正常 tick 里读这个字段的那
            # 一段（那一段在扫描之后），所以在这里单独接一次。
            log.info("服务端要求回传一份诊断包（manual）")
            self.request_diagnostics("manual")
        self._run_actions(tick.get("machine_actions"))

        upgrade = tick.get("upgrade")
        if upgrade:
            # 未配对的机器也升级：装好后迟迟没配对的那批正需要先换上修好的版本。
            # 激活成功会置 _restart_requested，主循环下一圈以 EXIT_RESTART 退出。
            with self._watchdog_paused():
                self._handle_upgrade(upgrade)

        self._flush_events()

        credential = self._adopt_identity(tick)
        cleanup_jobs = tick.get("cleanup_jobs")
        if (
            isinstance(cleanup_jobs, list) and cleanup_jobs
            and credential.state != STATE_READY and not self._restart_requested
        ):
            # 只在没有场次的这条路上清理：能干活的机器，选手目录里是正在写的代码
            self._clean_up(cleanup_jobs)
        wait = self._clamp_wait(tick.get("next_tick_seconds"))
        return credential.state, wait

    def _network_retry_delay(self) -> float:
        """连不上服务端时下一轮等多久：**默认间隔**（``scan.interval``）加一点抖动。

        曾经是指数退避到 300 秒 —— 服务端恢复后机器要再过最多 5 分钟才回来，考场里
        这 5 分钟就是"交了代码没收上来"。按默认间隔重试的代价只是每台机器每 30 秒
        一次连不上的 TCP 握手。
        """
        base = self._clamp_wait(None)
        return base + random.uniform(0.0, min(NETWORK_RETRY_JITTER, base * 0.1))

    def _clamp_wait(self, seconds: object) -> float:
        """把服务端给的间隔收进 [5, 3600]。

        下界 5 秒是为了不让一个有 bug 的服务端把 Agent 变成压测工具；上界
        3600 秒是为了让"服务端其实已经好了但还在按老节奏睡"不至于拖一小时。
        """
        try:
            value = int(seconds)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            value = self.config.scan_interval
        return float(max(5, min(value, 3600)))

    # ---------------------------------------------------------------- #
    # 一轮
    # ---------------------------------------------------------------- #

    def cycle(self) -> float:
        """执行一轮，返回下次执行前的等待秒数。"""
        self._collect_handoff_result()
        credential = self._ensure_credential()
        if credential is None:
            # 还没注册：**等 root 的注册单元**，不退出、不联网、不刷日志。
            return self._wait_for_credential()
        self._registration_logged = False

        # 未配对 / 没有场次：这台机器没有准考证号，算不出扫描目录，扫出来的东西
        # 也没法归属到任何人。它这一轮唯一该做的就是心跳一下、顺便问一句状态变了没有。
        if credential.state != STATE_READY:
            state, wait = self._pending_tick()
            if state != STATE_READY:
                # 待配对/无场次的机器也要能把现场交出去：这条**提前返回**的路径
                # 从前不会走到下面那次 `_maybe_send_diagnostics`，于是服务端点
                # 的「要一份」在一台卡在配对阶段的机器上永远没反应，周期性的
                # 那份也从来没发过 —— 而"卡在配对"正是最需要现场的一类故障。
                self._maybe_send_diagnostics()
                return wait
            # 刚能干活了 —— **同一次 cycle 就接着往下走**
            credential = self._credential or credential

        # 从磁盘上的凭据直接起来（没走注册）时，也要在这里把桌面上的提示文件
        # 清一次 —— 上一轮留下的「配对码.txt」不清掉，下一个人看见会以为
        # 这台机器还没配对。
        self._sync_notice_files(credential)

        # 扫描目录里可能含 {player_no} / {contest_slug}，必须等拿到凭据之后才能确定
        self._ensure_roots(credential.player_no, credential.contest_slug)

        results, self._local_paths, skipped_roots = self._scan()
        payload, oversize, errors = self._build_tick_payload(
            results,
            self._local_paths,
            # 有根没扫成（不存在/不是目录）时**不能说"扫完了"**：服务端拿
            # scan_complete 决定要不要做删除判定，而"这个根现在没有"与"这些文件
            # 被删了"在报文里长得一模一样。缺失的根另有 stats.scan_missing 明说，
            # 所以这里保守一点只是少一次删除判定，不会丢信息。
            scan_complete=(skipped_roots == 0),
        )

        self._emit_on_change(
            "warning", "oversize_skipped",
            "\n".join(sorted(oversize)) if oversize else None,
            "有 %d 个文件超过大小上限，未回收" % len(oversize),
            {"paths": oversize[:20]},
        )
        self._emit_on_change(
            "warning", "scan_error",
            "\n".join(sorted(errors)) if errors else None,
            "扫描过程中出现 %d 个错误" % len(errors),
            {"errors": errors[:10]},
        )

        # 未完成下载的偏移量已在 _build_tick_payload 里从磁盘实况收集，
        # 不依赖上一轮的作业列表 —— Agent 重启后照样能续传。
        try:
            tick = self.client.tick(payload)
            self._note_server_uuid(tick)
        except UnboundError as exc:
            # 中途被解绑了（比如教师在场次里把这个人删了）。这不是故障，
            # 是状态变化 —— 所以不进指数退避，退回"安静等待"那条路。
            log.warning("tick 被拒（%s），退回等待配对", exc.code or exc.status)
            self._mark_unbound(exc.code or "pairing_required")
            return self._clamp_wait(None)

        # tick 成功 = 本轮携带的下发回报已被服务端接收，可以清空。
        # 必须在 tick 之后、下载之前清 —— 下载新产生的回报属于下一轮。
        del self._deploy_done[:]
        self._deploy_failed.clear()
        del self._restore_report[:]
        del self._cleanup_report[:]
        del self._action_report[:]

        # 诊断包需要的几个计数：tick 成功一轮、服务端给的下一轮间隔、最近一次错误
        self._diag_tick_count += 1
        self._diag_last_error = self._last_error
        self._diag_next_tick = _as_int_or_none(tick.get("next_tick_seconds"))
        if tick.get("diagnostics_request"):
            # 管理端按了"抓一份现场"：下一轮循环里就发（受 60 秒最小间隔约束，
            # 到点了立刻发 —— 请求会一直留着，不会被丢掉）
            log.info("服务端要求回传一份诊断包（manual）")
            self.request_diagnostics("manual")
        # 放在判断身份变化之前：下面几处会提前返回，动作不该跟着丢
        self._run_actions(tick.get("machine_actions"))

        remote_state = state_from_payload(tick)
        if remote_state != STATE_READY:
            # 服务端说我们已经不能干活了（被解绑 / 场次里没有这个人 / 场次结束了）。
            # 同步状态并退回等待路径 —— 继续扫下去只会每轮都失败。
            log.warning("服务端报告状态为 %s，退回等待", remote_state)
            self._adopt_identity(tick)
            return self._clamp_wait(tick.get("next_tick_seconds"))

        if self._identity_changed(tick):
            return self._clamp_wait(tick.get("next_tick_seconds"))

        remote_config = tick.get("config")
        if isinstance(remote_config, dict):
            self.policy = merge_policy(remote_config)
            if self._apply_cloud_config(remote_config):
                # 这一轮是按旧目录扫的，need_upload 对不上新目录；下一轮重新扫
                return self._clamp_wait(tick.get("next_tick_seconds"))

        # 管理端授权的一次性卸载：本地验签 + 执行成功就直接退出（exit 0，
        # 单元是 Restart=on-failure 所以不会被再拉起来）。放在下载/上传之前 ——
        # 都要卸载了，没必要再搬文件。令牌只活在本地变量里，不进 argv/日志/上报。
        token = tick.get("uninstall_token")
        if isinstance(token, str) and token.strip():
            if self._handle_uninstall_token(token.strip()):
                return 0.0

        jobs = tick.get("deploy_jobs") or []
        need_upload = tick.get("need_upload") or []
        self._deploy_jobs = [job for job in jobs if isinstance(job, dict)]

        restore = tick.get("code_restore")
        if isinstance(restore, list) and restore:
            # 先还代码再收下发：换了机器的选手正等着接着写
            self._restore_code(restore)
        if jobs:
            self._download(jobs)
        if need_upload:
            self._upload(list(need_upload))

        upgrade = tick.get("upgrade")
        if upgrade:
            # 升级这一段关掉看门狗（理由见 _watchdog_paused）
            with self._watchdog_paused():
                self._handle_upgrade(upgrade)

        self._flush_events()
        self.cache.save(self.config.hash_cache_path)


        next_tick = int(tick.get("next_tick_seconds") or self.config.scan_interval)
        return float(max(5, min(next_tick, 3600)))

    def _wait_for_credential(self) -> float:
        """还没注册：等 root 的注册单元把凭据放进来。**这是正常状态，不是错误。**

        **设计如此**：统一注册密钥是 root 只读的，注册由 ``algogauge-agent-enroll.service``
        （root 身份跑一次）完成；Agent 以选手身份运行，读不到密钥，也不该自己注册。
        真机事故就是这里搞反了：服务去撞密钥 → PermissionError → 抛 ConfigError →
        exit 1 → 被 systemd 反复重启，5 次后撞上 StartLimit 罢手，而**注册单元从来
        没被跑过**，于是机器永远不出现。

        所以这里：不退出、不联网、不刷日志（只第一次说清下一步），每
        :data:`REGISTRATION_POLL_SECONDS` 秒看一眼凭据是否出现 —— 出现了下一轮
        就照常同步。
        """
        if not self._registration_logged:
            self._registration_logged = True
            log.warning(
                "这台机器还没有注册凭据，等待 %s 完成注册（每 %.0f 秒检查一次）。\n"
                "  **这是设计如此**：统一注册密钥是 root 只读的，注册由 root 的 %s\n"
                "  完成一次；Agent 以选手身份运行，读不到密钥，也不该自己注册。\n"
                "  若一直等不到，看注册单元的输出，必要时手工再来一次：%s",
                enroll_unit_name(),
                REGISTRATION_POLL_SECONDS,
                enroll_unit_name(),
                ENROLL_AGAIN_HINT,
            )
        return REGISTRATION_POLL_SECONDS

    # ---------------------------------------------------------------- #
    # 常驻
    # ---------------------------------------------------------------- #

    def _check_desktop_consistency(self) -> None:
        """核一遍"配置里的下发落点"与 XDG 声明的桌面是不是同一个目录（只说一次）。

        现场第二种"看不到文件"的原因：落点没错、文件也在，只是**不在 GNOME 显示的
        那个桌面上**（桌面被挪到别处了，或者配置写的是 ``{home}/Desktop`` 而实际是
        「桌面」）。:func:`detect_desktop` 已经优先读 ``XDG_DESKTOP_DIR``，但
        ``agent.ini`` 里的 ``deploy_root`` 是教师/安装器写死的值，两者可能不一致。

        这里**只警告、不改配置**：那份文件是教师的，Agent 悄悄改它会让"配置文件里
        写的是什么"失去意义。警告里要给出"去哪儿看"，否则教师只会以为下发坏了。
        """
        if self._desktop_checked:
            return
        self._desktop_checked = True
        try:
            declared = declared_xdg_desktop()
        except Exception:  # pragma: no cover - 解析不该抛，真抛了也不值当影响启动
            return
        if declared is None:
            return
        configured = Path(self.config.deploy_root)
        if configured == declared:
            return
        log.warning(
            "下发落点（%s）与系统声明的桌面（%s，来自 ~/.config/user-dirs.dirs）"
            "不一致 —— 文件可能不会出现在桌面上，去 %s 看。"
            "要改落点请改 agent.ini 的 deploy_root 后重启服务。",
            configured,
            declared,
            configured,
        )

    def run_forever(self) -> int:
        log.info(
            "算衡 Agent %s 启动（machine_id=%s，自更新 %s）",
            __version__,
            self.machine_id,
            self.config.upgrade_mode,
        )

        # 启动守卫要在做任何网络操作之前跑：如果上一版本留下的状态表明新版本
        # 反复起不来，应当立刻回滚退出，而不是先联网折腾一圈
        try:
            if self._guard_boot():
                # 已回滚到上一版本：同样要让 systemd 把（回滚后的）版本拉起来
                self.client.close()
                return EXIT_RESTART
        except Exception:
            log.exception("启动守卫执行失败，继续正常运行")

        sweep_stale_parts(self.config.deploy_root)
        # 桌面刷新问题的第二个成因（落点不在真正的桌面上）在这里核一遍 ——
        # 启动时说一次就够，不占每轮的报文，也不改任何配置
        self._check_desktop_consistency()

        if not watchdog_supported():
            log.debug("这个平台没有 SIGALRM/setitimer，整轮看门狗不可用（不影响功能）")

        self._start_announce_listener()

        exit_code = 0
        while not self._stop:
            if self._restart_requested:
                log.info("为应用新版本而退出（退出码 %d），systemd 将以新版本重新拉起", EXIT_RESTART)
                exit_code = EXIT_RESTART
                break
            # **整轮看门狗**：每轮开始上闹钟、结束撤掉（finally）。任何一次阻塞
            # 调用都不能让心跳停摆超过 watchdog_seconds —— 现场那次卡在一次 socket
            # 读上 34 分钟，就是没有被兜住。
            self._watchdog_active = arm_watchdog(self.watchdog_seconds)
            round_ok = False
            #: 这一轮失败的原因在外面（连不上、被限速、凭据被拒）—— 不是这一版代码的错
            external_failure = False
            try:
                self._consider_announcement()
                delay = self.cycle()
                self._backoff = 0.0
                self._network_failures = 0
                self._offline_rounds = 0
                round_ok = True
            except RoundTimeout as exc:
                # 看门狗掐掉这一轮：**不退出进程**，把话说清楚后照常进入下一轮。
                # 下一次心跳用短一点的间隔，别让教师等满一个周期才知道出过事。
                log.warning(
                    "这一轮超过 %.0f 秒没有结束（%s），已中止；下次心跳继续",
                    self.watchdog_seconds,
                    exc,
                )
                delay = max(5.0, min(float(self.config.scan_interval), 3600.0))
            except AuthError as exc:
                external_failure = True
                # 只有这一种错误该清掉凭据重新注册（401）。403 走的是
                # UnboundError，它在上面的循环里就被消化掉了 —— 见 client.py 的注释。
                self._forget_credential(str(exc))
                delay = 30.0
            except BootstrapKeyError as exc:
                external_failure = True
                # 密钥不对是**部署问题**，重试解决不了。这里刻意不进指数退避循环
                # 快速刷屏，而是用最长间隔慢慢重试 —— 万一运维正好在换密钥，
                # 一个长周期后自己就好了，不需要重启 50 台机器。
                log.error("统一密钥不可用，请更换密钥后重启：%s", exc)
                self._emit("error", "bootstrap_key_rejected", str(exc))
                delay = MAX_BACKOFF
            except RateLimited as exc:
                external_failure = True
                # 退避节奏由服务端决定：它才知道限速窗口有多长。
                # 按自己的节奏硬撞只会把窗口一直顶开。
                # 上界仍由本地的 MAX_BACKOFF 兜住 —— 服务端写错一个数量级
                # （比如 86400）不该让整间机房停摆一整天。
                if exc.retry_after > 0:
                    delay = min(float(exc.retry_after), MAX_BACKOFF)
                else:
                    delay = MAX_BACKOFF
                log.warning("被服务端限速，%.0f 秒后重试：%s", delay, exc)
            except ConfigError:
                raise
            except NetworkError as exc:
                external_failure = True
                # 不退避：按默认间隔接着试（见 _network_retry_delay）
                delay = self._network_retry_delay()
                self._offline_rounds += 1
                level = (
                    logging.WARNING
                    if self._offline_rounds == 1 or self._offline_rounds % NETWORK_WARN_EVERY == 0
                    else logging.DEBUG
                )
                log.log(
                    level,
                    "网络不可用（连续第 %d 轮），%.0f 秒后重试：%s",
                    self._offline_rounds, delay, exc,
                )
                self._network_failures += 1
                if self._network_failures >= REDISCOVER_AFTER_FAILURES:
                    # 计数在**尝试之后**清零：发现失败也要再等 N 轮才重试 ——
                    # 每 N 轮一次、一直问下去，但不每轮都往局域网里广播。
                    self._network_failures = 0
                    self._try_rediscover()
            except AgentError as exc:
                self._backoff = min(MAX_BACKOFF, max(10.0, self._backoff * 2 or 10.0))
                log.warning("本轮失败，%.0f 秒后重试：%s", self._backoff, exc)
                delay = self._backoff
            except Exception:
                self._backoff = min(MAX_BACKOFF, max(10.0, self._backoff * 2 or 10.0))
                log.exception("未预期的错误，%.0f 秒后重试", self._backoff)
                delay = self._backoff
            finally:
                # 必须撤掉：闹钟漂到下一轮里，就会在"下一轮明明很正常"的时候
                # 把它掐掉，而且报出来的是一条看不懂的超时。
                if self._watchdog_active:
                    disarm_watchdog()
                    self._watchdog_active = False
                # 连续失败计数（诊断包的 tick.consecutive_failures，也是"出错补
                # 一份现场"的判据）。成功一轮就清零。
                self._consecutive_failures = 0 if round_ok else self._consecutive_failures + 1

            # 跑够几轮说明这一版确实能用，清掉回滚状态。"一轮"包括**因为外部原因失败**
            # 的那些：只数成功的心跳的话，服务端没开的那两次开机就会让启动守卫把一个好好
            # 的版本回滚掉、并记进 rolled-back.json 永不再装。未预期的异常不算 ——
            # 起得来但一跑就崩的版本仍然要回滚。
            if round_ok or external_failure:
                self._note_healthy_cycle()

            # 连续失败攒到阈值 → 攒一份"出错包"（不是立刻发：60 秒最小间隔由
            # `_maybe_send_diagnostics` 守）。这里只记"该发"，发不发得出去不影响
            # 下面这一轮的等待。
            if self._consecutive_failures >= DIAGNOSTICS_ERROR_CONSECUTIVE_FAILURES:
                self.request_diagnostics("error")

            # 诊断回传是**旁路**：该发就发一份，失败只记 DEBUG。
            # 放在 `_sleep` 之前：它成功与否都不影响这一轮的节奏。
            self._maybe_send_diagnostics()

            self._sleep(delay)

        if self._announce_listener is not None:
            self._announce_listener.stop()
        log.info("Agent 已停止")
        self.client.close()
        return exit_code

    def _sleep(self, seconds: float) -> None:
        """可被停止信号打断的休眠。

        用切片轮询而不是一次 ``time.sleep(60)``：否则 systemd 发来 SIGTERM 后
        最多要等一整轮才退出，systemctl restart 会明显卡顿。
        """
        deadline = time.monotonic() + seconds
        while not self._stop and time.monotonic() < deadline:
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))


# --------------------------------------------------------------------------- #
# 日志
# --------------------------------------------------------------------------- #


class _SkipFileLog(Exception):
    """``setup_logging(to_file=False)`` 的内部跳转。"""


def setup_logging(config: AgentConfig, verbose: bool = False, to_file: bool = True) -> None:
    """配置日志。

    默认写**文件**而不是 stdout：systemd 单元里 ``StandardOutput=null``，
    任何写 stdout 的行为都是无意义的噪音。同时保留 ``to_stderr`` 选项，
    方便前台调试。
    """
    level = logging.DEBUG if verbose else getattr(logging, config.log_level, logging.INFO)
    root = logging.getLogger("syncoj")
    root.setLevel(level)
    root.handlers = []

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"
    )

    log_file = config.resolved_log_file
    try:
        if not to_file:
            raise _SkipFileLog()
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            str(log_file), maxBytes=4 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(fmt)
        root.addHandler(handler)
    except _SkipFileLog:
        pass
    except OSError as exc:
        # 日志文件写不了不能导致 Agent 起不来。flush：3.8 上不接终端的 stderr 是块缓冲，
        # 不 flush 的话这一行要等进程退出才进 journal —— 等于没说
        print("警告：无法写入日志文件 %s: %s" % (log_file, exc), file=sys.stderr, flush=True)

    if config.log_to_stderr or verbose or not to_file:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(fmt)
        root.addHandler(stream)

    if not root.handlers:
        root.addHandler(logging.NullHandler())


# --------------------------------------------------------------------------- #
# 命令行
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="algogauge-agent",
        description="算衡选手端 Agent（无界面，静默运行）",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", "-c", default=None, help="配置文件路径（INI）")
    parser.add_argument("--verbose", "-v", action="store_true", help="输出调试日志到 stderr")
    parser.add_argument(
        "--check", action="store_true", help="只校验配置，不联网、不运行"
    )
    parser.add_argument(
        "--once", action="store_true", help="只跑一轮就退出（用于联调与排障）"
    )
    parser.add_argument(
        "--dump-config", action="store_true", help="打印解析后的配置（JSON）后退出"
    )
    parser.add_argument(
        "--provision",
        action="store_true",
        help="只注册、拿到凭据就退出（供装机时的 root 一次性单元调用）",
    )
    parser.add_argument(
        "--chown-to",
        default=None,
        help="配合 --provision：把写出来的凭据/身份文件交给这个用户（root 运行时装机用）",
    )
    parser.add_argument(
        "--pair-code", action="store_true", help="打印本机的配对短码（未配对时才有）"
    )
    parser.add_argument(
        "--desktop-session", action="store_true",
        help="（由选手登录时自动启动）桌面助手：在桌面里打开考生页、启动程序",
    )
    return parser


def _provision_hint(config: Optional[AgentConfig] = None) -> str:
    """``--provision`` 失败时统一给的"下一步"。

    现场最贵的成本不是失败本身，而是**失败了却一个字都没有**（退出 2、journal
    空白，只能靠猜）。所以这条提示宁可啰嗦：说清去看哪个文件、怎么手工重试。
    """
    key = "/etc/algogauge/bootstrap.key"
    if config is not None and config.bootstrap_key_file is not None:
        key = str(config.bootstrap_key_file)
    return (
        "下一步：检查 agent.ini 的 run_user 与 server.url，确认 %s 存在且 root 可读；"
        "改完手工重试：%s" % (key, ENROLL_AGAIN_HINT)
    )


def _print_provision_hint(config: Optional[AgentConfig] = None) -> None:
    print(_provision_hint(config), file=sys.stderr)


def _run_provision(args, config: AgentConfig, agent: "Agent") -> int:
    """只注册、拿凭据就退出。供装机时的 root 一次性单元调用。

    为什么要单独一个模式：统一密钥是 **root 只读** 的，而 Agent 服务以选手身份
    运行、根本读不到它。所以注册这件事必须由 root 做一次，做完把凭据交给选手
    账号，之后 Agent 只读凭据。

    ``--chown-to`` 只在以 root 运行时有意义：写出来的文件属主是 root，
    而读它们的是选手 —— 不交出去的话，服务起来了但读不到凭据，
    表现是"一直重新注册"，很难联想到是属主问题。这两件事我们已经在安装器的
    配置文件上踩过一次。

    这条路上**任何**失败都带 "下一步"（见 :func:`_provision_hint`）：
    它以 root 一次性单元的身份在 journal 里留痕，是排障时唯一能看到的线索。
    """
    try:
        agent.ensure_credential(allow_enroll=True)
    except RateLimited as exc:
        # 限速不是失败 —— 凭据没拿到，但再等一会儿就行。装机时同时开机的机器
        # 可能正好把注册限速顶满，报"失败"会让教师以为装机装坏了。
        # 报出来的等待时间与 run_forever 用**同一个上界**（MAX_BACKOFF）：
        # 服务端写错一个数量级（比如 86400）不该让运维按它的数字去等。
        wait = min(float(exc.retry_after), MAX_BACKOFF) if exc.retry_after > 0 else MAX_BACKOFF
        print(
            "注册被限速（%.0f 秒后可重试）：%s" % (wait, exc),
            file=sys.stderr,
        )
        _print_provision_hint(config)
        return 1
    except (AgentError, ConfigError) as exc:
        log.error("注册失败：%s", exc)
        print("注册失败：%s" % exc, file=sys.stderr)
        if getattr(exc, "code", "") == "machine_online":
            # 配置没问题，别把人引去查 agent.ini
            print(
                "下一步：原机重装的话等它离线（默认 90 秒）会自动重试；这台是克隆机的话，"
                "删掉 %s 与 %s 后重跑安装器。"
                % (config.machine_uuid_file, config.state_dir / "machine_uuid"),
                file=sys.stderr,
            )
        else:
            _print_provision_hint(config)
        return 1
    finally:
        agent.client.close()

    if args.chown_to:
        _chown_state_files(config, args.chown_to)

    credential = load_credential(config.credential_path)
    if credential is None:
        print("注册似乎成功了，但没有读回凭据 —— 请检查状态目录权限。", file=sys.stderr)
        _print_provision_hint(config)
        return 1
    if credential.state == STATE_UNCLAIMED:
        print("已注册，等待配对。配对码：%s" % credential.pair_code)
    elif credential.state == STATE_WAITING:
        # 这是**正常的中间状态**，不是失败：配对好了，但这个场次里还没有这个人。
        # 报成"失败"会让教师去重装 Agent，而真正该做的是把名单应用到场次里。
        print(
            "已配对给 %s，但当前场次里没有这个人 —— 请把名单应用到场次里。"
            % (credential.player_no or "?")
        )
    else:
        print("已注册：选手 %s @ %s" % (credential.player_no, credential.contest_slug))
        # 注册完就把配对码文件清掉 —— 它可能来自上一次未配对的尝试
        agent.clear_pair_code_file()
    return 0


def _chown_state_files(config: AgentConfig, user: str) -> None:
    """把状态目录里 Agent 要读写的文件交给运行用户。"""
    try:
        import pwd
    except ImportError:  # pragma: no cover - Windows 上没有属主可改
        return

    targets = [
        config.state_dir,
        config.credential_path,
        config.state_dir / "machine_uuid",
        config.state_dir / "machine_id",
        config.state_dir / "server_uuid",
        config.hash_cache_path,
    ]
    # 日志文件：注册单元以 root 跑、先建出了 agent.log（属主 root）。不交出去的话
    # Agent 服务以选手身份起来后打不开它，整台机器**一行日志都没有**（systemd 245
    # 容器冒烟里实测）。只管状态目录里的那份 —— 教师在 agent.ini 里另指的路径不碰。
    log_file = config.resolved_log_file
    if log_file.parent == config.state_dir:
        targets.append(log_file)
        targets.extend(
            log_file.with_name("%s.%d" % (log_file.name, index)) for index in range(1, 4)
        )
    try:
        uid = pwd.getpwnam(user).pw_uid
    except KeyError as exc:
        log.warning("无法把状态文件交给 %s：%s", user, exc)
        return
    for target in targets:
        try:
            # 不顺着符号链接：状态目录属选手，这里以 root 运行，换成链接的
            # credential.json 会让 root 把任意文件（/etc/shadow）交给选手
            if target.is_symlink() or not target.exists():
                continue
            os.chown(str(target), uid, -1, follow_symlinks=False)
        except OSError as exc:
            log.warning("无法把 %s 的属主改为 %s：%s", target, user, exc)


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        config = AgentConfig.load(
            Path(args.config) if args.config else None,
            # 注册以 **root** 跑，而 {home}/{desktop} 得按"要交给的那个账号"展开
            # —— 否则会展开成 /root/桌面/...，那台机器上不存在。没给
            # --chown-to 时退回 agent.ini 里记的 run_user（见 AgentConfig.load）。
            expand_for_user=args.chown_to,
        )
    except ConfigError as exc:
        print("配置错误：%s" % exc, file=sys.stderr)
        if args.provision:
            _print_provision_hint()
        return 2

    if args.desktop_session:
        return run_session(config)

    # --provision 以 root 跑：日志只进 journal（stderr），不碰状态目录里的 agent.log ——
    # 那个目录属选手，root 按路径打开它会顺着选手放的符号链接追加写任意文件；
    # 而且 root 先建出 agent.log 之后，以选手身份运行的服务就打不开它了。
    setup_logging(config, verbose=args.verbose, to_file=not args.provision)

    try:
        config.validate(for_provision=args.provision)
    except ConfigError as exc:
        log.error("%s", exc)
        # **无条件**打到 stderr，而且**只打一遍**（异常里已经带了"配置有误"，
        # 再包一层前缀会变成"配置校验失败：配置有误：……"）。
        #
        # 为什么不加条件：日志文件以运行账号的身份写，而注册单元以 root 跑
        # —— 不出现在 stderr 就等于 journal 里一个字都没有。现场就是
        # "退出码 2、systemctl status 只有 systemd 自己那几行"，比错误本身贵得多。
        print(str(exc), file=sys.stderr)
        if args.provision:
            _print_provision_hint(config)
        return 2

    if args.dump_config:
        print(json.dumps(
            {
                "server_url": config.base_url,
                "verify_tls": config.verify_tls,
                "state_dir": str(config.state_dir),
                "deploy_root": str(config.deploy_root),
                "scan_roots": [str(p) for p in config.scan_roots],
                "max_file_size": config.max_file_size,
                "log_file": str(config.resolved_log_file),
            },
            indent=2,
            ensure_ascii=False,
        ))
        return 0

    if args.check:
        print("配置校验通过")
        return 0

    try:
        agent = Agent(config)
    except ConfigError as exc:
        log.error("%s", exc)
        print("启动失败：%s" % exc, file=sys.stderr)
        if args.provision:
            _print_provision_hint(config)
        return 2

    if args.pair_code:
        credential = load_credential(config.credential_path)
        if credential is None:
            # 名字从常量来：这一行是印给现场照着敲的，手打错了就是 "Unit not found"
            print("还没有凭据 —— 先让 %s 注册一次。" % enroll_unit_name())
            return 1
        if credential.state != STATE_UNCLAIMED:
            print("这台机器已经配对过了（或不需要配对）。")
            return 1
        if not credential.pair_code:
            # 未配对但手上没有码：服务端下一轮 tick 会再发一个过来。
            # 这里如实说出来，比打印一个空行强。
            print("还没有拿到配对码 —— 等下一轮 tick（服务端会带过来）。")
            return 1
        print(credential.pair_code)
        return 0

    if args.provision:
        agent.touch_desktop = False
        return _run_provision(args, config, agent)

    if args.once:
        try:
            delay = agent.cycle()
        except (AgentError, ConfigError) as exc:
            log.error("单轮执行失败：%s", exc)
            return 1
        finally:
            agent.client.close()
        print("单轮执行完成，服务端建议下次间隔 %.0f 秒" % delay)
        return 0

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, agent.request_stop)
        except (ValueError, OSError):  # pragma: no cover - 非主线程
            pass

    return agent.run_forever()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
