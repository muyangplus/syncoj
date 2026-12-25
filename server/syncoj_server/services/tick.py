"""一轮心跳的业务逻辑（``POST /api/v1/agent/tick``）：对账、收回执、派作业、定节奏。

路由（``api/agent.py``）只管鉴权、协议版本与报文形状；这里返回 :class:`TickOutcome`，
由它翻成 ``TickResponse``。已解析到选手的机器走 :func:`run`，还干不了活的（未配对、没有场次）
走 :func:`run_pending`。整个过程**幂等**：比对的是"目录里现在有什么"，重复、补发都不坏状态。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy import bindparam, select
from sqlalchemy.orm import Session

from ..context import AppContext
from ..models import Agent, AgentRelease, Contest, EventLog, Player, Problem, utcnow
from ..policy import build_policy
from ..schemas import CleanupJob, DeployJob, MachineActionJob, RestoreFile, TickRequest, UpgradeInfo
from . import (
    cleanup,
    code_restore,
    enrollment,
    machine_actions,
    machine_config,
    manual_submit,
    problem_rules,
    runtime_settings,
    scan_missing,
    source_tree,
    uninstall,
    upload,
)
from .collect import CollectResult, reconcile_scan, record_events
from .contest_time import player_ends_at
from .deploy import apply_deploy_reports, collect_deploy_jobs, machine_key, reissue_after_swap

if TYPE_CHECKING:  # pragma: no cover - 只给类型标注用，services 不在运行时依赖 api
    from ..api.deps import AgentIdentity, MachineIdentity

#: 响应中最多回传多少条待上传路径，避免超大目录一次性撑爆响应体
MAX_NEED_UPLOAD = 500

#: 状态类审计事件：**只在状态变化时**记一条（边沿触发）。曾经每轮都写库 ——
#: 一个缺失的扫描根让 scan_incomplete 每 30 秒一条，一个上午上千条一模一样的
#: 事件，那条审计就再也读不得了。值是"特征"怎么取：
#:   None   —— 只看有没有（数量变化不算新状态）
#:   "paths" —— 看被拒的是哪几条
_EDGE_CATEGORIES = {"scan_incomplete": None, "scan_rejected": "paths"}

#: 结束前最后一段的心跳间隔（秒）。Agent 自己把等待夹到 ≥ 5 秒，更小没有意义。
FINAL_TICK_SECONDS = 5
#: 最后一段从结束前多少秒开始。各台机器按 id 错开 ``FINAL_LEAD_SPREAD`` 秒，
#: 免得整间机房在同一秒一起心跳、一起上传。
FINAL_LEAD_SECONDS = 6
FINAL_LEAD_SPREAD = 10


@dataclass
class TickOutcome:
    """这一轮心跳的结论。字段含义同 ``schemas.TickResponse``（``now`` 对应 ``server_time``）。"""

    now: datetime
    next_tick_seconds: int
    config: Dict[str, Any]
    #: 三态：未配对（``claimed=False``）/ 配好但没场次（``bound=False``）/ 能干活
    claimed: bool
    bound: bool
    need_upload: List[str] = field(default_factory=list)
    deploy_jobs: List[DeployJob] = field(default_factory=list)
    code_restore: List[RestoreFile] = field(default_factory=list)
    cleanup_jobs: List[CleanupJob] = field(default_factory=list)
    machine_actions: List[MachineActionJob] = field(default_factory=list)
    upgrade: Optional[UpgradeInfo] = None
    uninstall_token: Optional[str] = None
    diagnostics_request: bool = False
    pair_code: Optional[str] = None
    reason: Optional[str] = None
    player_no: Optional[str] = None
    contest_slug: Optional[str] = None


def tick_before_end(base: int, ends_at: Optional[datetime], now: datetime, agent_id: int) -> int:
    """临近结束时把下一次心跳提前，让最后几次扫描落在结束**之前**。

    结束之后不收代码，而空闲心跳默认 30 秒一次：不提前的话，最后一次心跳之后保存的
    代码（最多几十秒的改动）永远收不上来。拒收的规则不动，只把心跳排得更准。

    ``ends_at`` 由调用方给，是**这名选手**适用的结束时间；没设结束时间或已经结束时原样
    返回 ``base``。结果不会比 ``base`` 更慢。
    """
    if ends_at is None:
        return base
    remaining = (ends_at - now).total_seconds()
    if remaining <= 0:
        return base
    lead = FINAL_LEAD_SECONDS + agent_id % FINAL_LEAD_SPREAD
    return min(base, max(FINAL_TICK_SECONDS, int(remaining - lead)))


#: 心跳每轮都要跑的语句只构造一次：SQLAlchemy 拼一条语句比 SQLite 跑它还贵
_SUBJECTS = (
    select(Agent, Contest, Player)
    .select_from(Player)
    .join(Contest, Contest.id == Player.contest_id)
    .join(Agent, Agent.id == bindparam("agent_id"))
    .where(Player.id == bindparam("player_id"))
)


def _load_subjects(
    session: Session, identity: "AgentIdentity"
) -> Tuple[Optional[Agent], Optional[Contest], Optional[Player]]:
    """这一轮的机器、场次、选手，一条查询取回；后面各步按主键取它们时不再查库。"""
    row = session.execute(
        _SUBJECTS, {"agent_id": identity.agent_id, "player_id": identity.player_id}
    ).one_or_none()
    if row is not None:
        return row[0], row[1], row[2]
    # 鉴权之后其中一个刚好被删了：分开取，剩下的照常处理
    return (
        session.get(Agent, identity.agent_id),
        session.get(Contest, identity.contest_id),
        session.get(Player, identity.player_id),
    )


def run(
    ctx: AppContext, payload: TickRequest, identity: "AgentIdentity", client_ip: Optional[str] = None
) -> TickOutcome:
    """能干活的机器的一轮：对账 → 收回执 → 派作业。"""
    now = utcnow()
    # 只有"教师点过卸载"且"最近一次心跳报过公钥"时才有值，见 _pending_uninstall_token
    uninstall_token: Optional[str] = None
    #: 教师点过「要一份诊断」且这一轮把它取走了。一次性：取走即清（见
    #: _take_diagnostics_request），所以 run 与 run_pending 各取一次。
    diagnostics_request = False
    actions: List[MachineActionJob] = []

    # 扫描根是按别人的身份展开的（机器刚被改派 / 换了场次）：这份扫描是上一个人的
    # 目录，**整份不对账** —— 记进来就是把 S001 的代码写进 S002 的台账、再要求上传。
    # 响应照常带上新身份，Agent 收到后重算扫描根，下一轮再扫。
    scanned_for = payload.scanned_for
    foreign_scan = scanned_for is not None and (
        scanned_for.player_no != identity.player_no
        or scanned_for.contest_slug != identity.contest_slug
    )

    with ctx.db.session() as session:
        # 运行参数**这一轮只读一次**、就在这个会话里：节奏（next_tick_seconds）与
        # 下发给 Agent 的策略（config）用同一份。曾经两处各开一个会话各读一次，
        # 教师恰好在中间改了参数时，同一个响应里两个数对不上。
        stored = runtime_settings.stored_values(session)
        live = runtime_settings.load(session, stored)
        # 题目这一轮也只查一次：回收过滤与下发策略（答案文件的扩展名）用同一份
        problems = problem_rules.problems_of(session, identity.contest_id)
        config = agent_config(ctx, live, session=session, problems=problems, stored=stored)
        # 时间窗之外不对账：不改写台账、不要求上传、走空闲节奏。曾经这里照常对账，
        # 只在上传端点 409 —— 于是开考前每台机器每 2 秒把全部文件整包传一遍再被
        # 拒（multipart 在进入处理函数前已经整包收下），结束之后的修改还会改写
        # 台账上的"最近一次扫描"。
        restore = code_restore.RestoreView()
        agent, contest, player = _load_subjects(session, identity)
        outside_window = upload.window_violation(contest, now, player)
        ends_at = player_ends_at(contest, player) if contest is not None else None
        if foreign_scan or outside_window is not None:
            collect = CollectResult()
        if foreign_scan:
            collect.events.append((
                "info",
                "scan_identity_mismatch",
                "本轮扫描按 %s/%s 展开，当前身份是 %s/%s：已拒收，等机器重算扫描目录" % (
                    scanned_for.contest_slug or "-", scanned_for.player_no,
                    identity.contest_slug, identity.player_no,
                ),
                {
                    "scanned_for": {
                        "player_no": scanned_for.player_no,
                        "contest_slug": scanned_for.contest_slug,
                    },
                },
            ))
        elif outside_window is None:
            # 「严格按题目预设回收」：只有**这一场配了题目**时才拿模式去过滤，
            # 一场都没配就照旧全收（理由见 services/collect.reconcile_scan 的 docstring）
            # 先看是不是换了机器：要恢复的文件这一轮不参与对账（§4.11）
            restore = code_restore.observe(
                session, identity, payload.scan, payload.restore_report, now,
                oversize=payload.stats.scan_oversize,
            )
            # 教师补交的代码不被机器上的旧内容或空目录抹掉（§4.14）
            manual = manual_submit.observe(session, identity.player_id, payload.scan, now)
            rules = problem_rules.rules_of(problems, ctx.settings)
            collect = reconcile_scan(
                session,
                identity.player_id,
                payload.scan,
                ctx.settings,
                scan_complete=payload.scan_complete,
                rules=rules,
                held=restore.held | manual.held,
                oversize=payload.stats.scan_oversize,
            )
            # 先挪走消失的、再落新的：只改了大小写的文件名在 Windows 上是同一个文件
            again = source_tree.sync(
                ctx, session, identity.player_id, identity.contest_slug, identity.player_no,
                deleted=collect.deleted, restored=collect.restored,
            )
            collect.need_upload.extend(path for path in again if path not in collect.need_upload)
            collect.need_upload = upload.reuse_stored(ctx, session, identity, collect.need_upload, now)
            collect.events.extend(manual.events)
        runtime = ctx.registry.get(identity.agent_id)
        events, edge_state = _edge_triggered(runtime, collect.events)
        record_events(
            session,
            player_id=identity.player_id,
            contest_id=identity.contest_id,
            agent_id=identity.agent_id,
            events=events,
        )

        if agent is not None:
            # 考后清理（§4.17）：先收上一轮的回执，再作废没执行的 —— 选手目录又有人用了
            cleanup.apply_reports(ctx, session, agent, payload.cleanup_report, now)
            cleanup.void_pending(session, agent.id, identity.contest_name)
        # 先收回执、再派作业：本轮刚报完成的不该再出现在作业里。
        # 任务状态不用跟着改：它是管理端读的时候从目标聚合出来的，库里不存。
        apply_deploy_reports(
            session,
            identity.player_id,
            payload.deploy_progress,
            payload.deploy_done,
            payload.deploy_failed,
            now,
            machine=machine_key(agent) if agent is not None else None,
        )
        session.flush()
        if agent is not None and player is not None and not foreign_scan:
            # 上一个人的扫描说明不了这台机器上有什么，等下一轮再判
            reissue_after_swap(
                session, agent, player,
                [entry.path for entry in payload.scan] + list(payload.stats.scan_oversize), now,
            )
            session.flush()
        jobs = collect_deploy_jobs(session, identity.player_id, identity.player_no)

        upgrade = _pending_upgrade(session, ctx)

        if agent is not None:
            agent.last_seen_at = now
            if payload.agent_version:
                agent.agent_version = payload.agent_version
            _note_release_public_key(agent, payload.release_public_key, now)
            if not foreign_scan:
                # 缺失的扫描根、被题目预设挡掉的文件都是"上一个人的目录"的事实，
                # 拒收的那一轮不拿它们改写这台机器的状态。（时间窗外照记缺失的根：
                # 开考前"目录还没建"正是教师要看见的。）
                _note_scan_missing(
                    session,
                    agent,
                    payload.stats.scan_missing,
                    player_id=identity.player_id,
                    contest_id=identity.contest_id,
                    now=now,
                )
            if not foreign_scan and outside_window is None:
                # 只有真的对过账，"被题目预设挡掉几个"才有意义
                _note_scan_skipped(
                    session,
                    agent,
                    collect,
                    player_id=identity.player_id,
                    contest_id=identity.contest_id,
                )
            uninstall_token = _pending_uninstall_token(ctx, agent, now)
            # 一次性标记在这里取走：本轮响应会带 true，库里同步清空
            diagnostics_request = _take_diagnostics_request(agent)
            actions = machine_actions.exchange(session, agent, payload.action_report, now)

    if runtime is not None and edge_state is not None:
        runtime.edge_state = edge_state  # 提交之后才写回（见 _edge_triggered）

    ctx.registry.note_tick(
        identity.agent_id,
        ip=client_ip,
        agent_version=payload.agent_version,
        scan_root=payload.scan_root,
        file_count=collect.seen_files + collect.new_files,
        disk_free=payload.stats.disk_free,
        last_error=payload.stats.last_error,
        client_ts=payload.ts,
        scan_missing=payload.stats.scan_missing,
        scan_skipped=collect.skipped_unmatched,
    )

    # 自适应周期：有活干就收紧，没活干就放宽。两个值都是**运行参数**（上面会话里
    # 现读的那一份）—— 教师改完下一轮就按新节奏走，不用重启服务端
    active = bool(collect.need_upload or jobs or collect.deleted or restore.active or actions)
    next_tick = live.tick_active_seconds if active else live.tick_idle_seconds
    next_tick = tick_before_end(next_tick, ends_at, now, identity.agent_id)

    return TickOutcome(
        now=now,
        next_tick_seconds=next_tick,
        need_upload=collect.need_upload[:MAX_NEED_UPLOAD],
        deploy_jobs=jobs,
        code_restore=restore.jobs,
        machine_actions=actions,
        upgrade=upgrade,
        uninstall_token=uninstall_token,
        diagnostics_request=diagnostics_request,
        config=config,
        claimed=True,
        # 走到这一支就说明场次与选手都解析出来了 —— 这正是三态里的"能干活"那一档。
        # 漏掉它会让 Agent 自己都以为"还没轮到"，于是永远不去扫代码。
        bound=True,
        # 身份随每次 tick 一起回去：快照还原后 Agent 手上只剩 token，
        # 准考证号和场次都是在这一刻重新知道的。让它为此专门再 enroll 一次
        # 没必要 —— 那会多一次限速、多一条审计，还多一个可能失败的网络往返。
        player_no=identity.player_no,
        contest_slug=identity.contest_slug,
    )


def run_pending(
    ctx: AppContext, payload: TickRequest, identity: "MachineIdentity"
) -> TickOutcome:
    """还干不了活的机器的心跳。

    把 last_seen 更新一下、然后如实告诉它卡在哪：

    * 还没配对 → ``claimed=false`` + **一个当前有效的配对码**，客户端把它
      显示给人看
    * 配好了但解析不出场次 → ``claimed=true, bound=false`` + 原因；
      **不要**再给配对码 —— 那会让教师以为配对没生效，跑去重配一遍，
      把好好的绑定搞乱

    它上报的扫描结果一律丢弃：没有准考证号，那些相对路径没法归属到任何人，
    收下来只会污染台账。

    周期固定用空闲值：它本来就没事可做。

    "发配对码"这件事必须在**每一次** tick 上做，而不是只在注册那一刻：
    机器可能被解绑、配对码可能过期、教师也可能过半小时才走到跟前。
    只在注册时发的话，解绑之后那台机器就永远拿不到新码了 ——
    它既没有 root 只读的统一密钥、又没有任何别的渠道能拿到码，
    只能靠重启碰运气。心跳是它唯一稳定的上行通道。

    还有一条同样重要：**同一个码在有效期内必须原样回同一串**。
    每轮换一个新的会让教师刚在屏幕上读到的数字当场作废，而现场看起来
    只是"配对码一直在跳"，没人会往心跳上想。

    "扫描根不存在"与配不配对无关，这里也照记：目录还没建这件事在**未配对**的
    机器上同样值得教师看见（它正是"机器在跑、但扫出来零个文件"的一半原因）。
    """
    now = utcnow()
    pair_code = None
    uninstall_token: Optional[str] = None
    #: 一次性诊断请求标记：与正常 tick 那条路同一个语义（取走即清）。待配对的
    #: 机器同样可能被教师点「诊断」—— 它的现场恰恰最有用。
    diagnostics_request = False
    upgrade: Optional[UpgradeInfo] = None
    cleanup_jobs: List[CleanupJob] = []
    cleaning = False
    actions: List[MachineActionJob] = []
    with ctx.db.session() as session:
        stored = runtime_settings.stored_values(session)  # 这一轮只读一次（同正常路径）
        live = runtime_settings.load(session, stored)
        config = agent_config(ctx, live, session=session, stored=stored)
        # 还没配对的机器也要能升级：装机后迟迟没配对的那批，正是最需要"先换上
        # 修好的版本再说"的（曾经只有配好的机器拿得到升级）
        upgrade = _pending_upgrade(session, ctx)
        agent = session.get(Agent, identity.agent_id)
        if agent is not None:
            agent.last_seen_at = now
            if payload.agent_version:
                agent.agent_version = payload.agent_version
            # 每次 tick 都更新主机名：教师常常一边装一边按座位改机器名，
            # 列表里显示旧名字会让人对着两台机器猜哪台是哪台
            if payload.hostname:
                agent.hostname = payload.hostname

            # 卸载授权与"配没配对"无关：要卸的可能是台配错人的机器、甚至是台
            # 还没认领的测试机。「机器」列表里有这一行的入口，这里就得能回话。
            _note_release_public_key(agent, payload.release_public_key, now)
            _note_scan_missing(
                session,
                agent,
                payload.stats.scan_missing,
                player_id=None,
                contest_id=None,
                now=now,
            )
            uninstall_token = _pending_uninstall_token(ctx, agent, now)
            diagnostics_request = _take_diagnostics_request(agent)
            actions = machine_actions.exchange(session, agent, payload.action_report, now)
            # 考后清理只在这条路上派：机器此刻没有场次，选手目录没人在用（§4.17）
            cleanup.apply_reports(ctx, session, agent, payload.cleanup_report, now)
            session.flush()
            cleanup_jobs, cleaning = cleanup.jobs_for(ctx, session, agent)

            if not identity.paired:
                # **有效性以库里的哈希与过期时刻为准**，缓存只负责提供明文。
                # 反过来（信缓存）的话，任何让库里那条码失效的动作 ——
                # 手工改过期时间、以后可能加的"立即作废配对码"按钮 ——
                # 都会被缓存里的旧值盖住，服务端继续回一个已经不该再用的数字。
                still_valid = (
                    agent.pair_code_hash is not None
                    and agent.pair_code_expires_at is not None
                    and agent.pair_code_expires_at >= now
                )
                if still_valid:
                    # 同一个码在有效期内**原样回同一串**：每轮换新的会让教师
                    # 刚读到的数字当场作废，而现场看起来只是"配对码一直在跳"
                    pair_code = ctx.pair_codes.get(agent.id, now)

                if pair_code is None:
                    # 第一次（缓存没了）、过期了、或者刚被解绑 —— 发一个新的
                    pair_code = enrollment.unique_pair_code(
                        session, now, ctx.settings.pair_code_length
                    )
                    enrollment.issue_pair_code(
                        agent, now, pair_code, ctx.settings.pair_code_ttl_seconds
                    )
                    ctx.pair_codes.put(agent.id, pair_code, agent.pair_code_expires_at)

    # 这台机器现在解析不出"能干活的身份"（场次结束、选手被删、被解绑）：把它从在线
    # 注册表里**拿掉**。曾经什么都不做，offline_after 秒后整间机房 50 条"离线"告警
    # （机器明明都在线）；也不能照记心跳 —— 那会让它挂着旧的选手 / 场次一直显示在线。
    # 重新能干活时，下一次带凭据的请求会按新身份把它放回来（deps.upsert_identity）。
    ctx.registry.forget(identity.agent_id)
    ctx.registry.note_disk(identity.agent_id, payload.stats.disk_free)

    return TickOutcome(
        now=now,
        # 除了清理，它本来就没事可做，用空闲周期（运行参数，现读）
        next_tick_seconds=live.tick_active_seconds if cleaning or actions else live.tick_idle_seconds,
        cleanup_jobs=cleanup_jobs,
        machine_actions=actions,
        claimed=identity.paired,
        pair_code=pair_code,
        bound=False,
        reason=identity.reason,
        upgrade=upgrade,
        uninstall_token=uninstall_token,
        diagnostics_request=diagnostics_request,
        config=config,
    )


def agent_config(
    ctx: AppContext,
    settings: Optional[runtime_settings.RuntimeSettings] = None,
    *,
    session: Optional[Session] = None,
    problems: Iterable[Problem] = (),
    stored: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """下发给 Agent 的运行时策略。服务端是权威，客户端不得自行决定。

    ``scan_interval`` 与 ``tick_idle_seconds`` 同值：扫描发生在心跳里，两者在
    Agent 那边本来就是一回事（用户明确要求保持绑定）。心跳节奏是**运行参数**，
    改完下一轮心跳就生效，所以这里每次都现读。

    已经开着会话的调用方把 ``session`` 传进来，不再另开一个。``problems`` 是这一场的
    题目：里面有提交答案题时，答案文件（.out 之类）也要扫描（§12.13）。``stored`` 是
    同一轮里刚取回的 ``runtime_settings.stored_values``。
    """
    if session is None:
        with ctx.db.session() as own:
            return agent_config(ctx, settings, session=own, problems=problems)
    if settings is None:
        settings = runtime_settings.load(session)
    machine = machine_config.load(session, stored)
    extra = problem_rules.answer_extensions(problems)
    cfg = build_policy(
        max_file_size=ctx.settings.max_file_size,
        scan_interval=settings.tick_idle_seconds,
        max_files=ctx.settings.max_files_per_scan,
        extra_extensions=extra,
    )
    cfg["tick_idle_seconds"] = settings.tick_idle_seconds
    cfg["tick_active_seconds"] = settings.tick_active_seconds
    # 云控配置：只含设过的键，没设的机器用自己 agent.ini 里的
    cfg["machine"] = machine
    return cfg


def current_settings(ctx: AppContext) -> runtime_settings.RuntimeSettings:
    """现读运行参数。

    心跳端点每轮都要问一次（而不是启动时缓存一份）：改完**一轮心跳内**生效、
    不用重启，是这三个参数存在的全部意义。读的是一次主键查询 + 一次会话，
    相对于这一轮里已经做的那些写操作可以忽略。
    """
    with ctx.db.session() as session:
        return runtime_settings.load(session)


def _edge_triggered(runtime, events):
    """按注册表里这台机器上一轮的状态过滤掉"状态没变"的那几类事件。

    返回 ``(要写的事件, 新状态)``。**新状态由调用方在提交之后再写回**：先写的话，
    这一轮的事务一旦失败，事件没落库、状态却已经记成"报过了"，重试时就被滤掉，
    这条事件永远丢了。
    """
    if runtime is None:
        return events, None
    state = dict(runtime.edge_state)
    present = set()
    kept = []
    for event in events:
        category = event[1]
        if category not in _EDGE_CATEGORIES:
            kept.append(event)
            continue
        present.add(category)
        if _EDGE_CATEGORIES[category] == "paths":
            items = (event[3] or {}).get("items") or []
            signature = json.dumps(sorted(str(i.get("path")) for i in items), ensure_ascii=False)
        else:
            signature = "on"
        if state.get(category) != signature:
            state[category] = signature
            kept.append(event)
    for category in list(state):
        if category in _EDGE_CATEGORIES and category not in present:
            # 状态消失：清掉，下次再出现时重新记一条
            del state[category]
    return kept, state


def _note_release_public_key(agent: Agent, reported: bool, now) -> None:
    """记下这次心跳有没有报告发布公钥（升级信任锚）。

    报告"没有"时必须**清掉**旧值：信任锚是会被卸载脚本删掉的东西，只增不减的
    状态位会让服务端一直以为那台机器验得了签名 —— 而实际后果是签出去的授权
    到了那边一定被拒收，教师看到的却是"操作成功"。
    """
    agent.release_public_key_at = now if reported else None


def _note_scan_missing(
    session,
    agent: Agent,
    reported: List[str],
    *,
    now,
    player_id: Optional[int] = None,
    contest_id: Optional[int] = None,
) -> None:
    """记下本轮"不存在的扫描根"，**只在状态变化时**留一条审计。

    为什么按变化记而不是每轮记：心跳是 20 秒一次，一台机器一个上午能刷出上千条
    一模一样的事件 —— 那条审计就再也读不得了（真正要找的是"目录什么时候没的、
    什么时候回来的"）。

    判据是**集合**而不是列表：顺序变了不算变化。Agent 那边为了对账做了排序，
    但排序是它的实现细节，服务端不该因为对方换了排序方式就记一堆假事件。
    """
    current = scan_missing.normalize(reported)
    previous = scan_missing.load_scan_missing(agent.scan_missing_json)
    agent.scan_missing_json = scan_missing.dump_scan_missing(current)
    if current == previous:
        return

    if current:
        session.add(
            EventLog(
                level="warning",
                category="scan_missing",
                contest_id=contest_id,
                player_id=player_id,
                agent_id=agent.id,
                # 路径原样写进去：教师要去那台机器上建目录，需要的就是那几个字面路径
                message="扫描根不存在：%s" % "、".join(current),
            )
        )
    else:
        session.add(
            EventLog(
                level="info",
                category="scan_missing",
                contest_id=contest_id,
                player_id=player_id,
                agent_id=agent.id,
                message="扫描根已就位：%s" % "、".join(previous),
            )
        )


def _note_scan_skipped(
    session,
    agent: Agent,
    collect,
    *,
    player_id: Optional[int] = None,
    contest_id: Optional[int] = None,
) -> None:
    """记下本轮"被题目预设挡掉的文件数"，**只在状态变化时**留一条审计。

    与"扫描根不存在"同一个理由：心跳 30 秒一次，一台机器一上午能刷出上千条一样
    的事件，那条审计就再也读不得了。教师真正要找的是两个转折点 ——
    「从什么时候开始有文件被挡在外面」与「什么时候恢复正常」。

    判据是**有没有**而不是具体数量：9 个变 10 个不是状态变化，不值得再记一条
    （数量每轮都不同，按数量判等于每轮都记）。
    """
    current = int(collect.skipped_unmatched or 0)
    previous = int(agent.scan_skipped or 0)
    agent.scan_skipped = current or None
    if (previous > 0) == (current > 0):
        return

    if current > 0:
        session.add(
            EventLog(
                level="warning",
                category="scan_no_match",
                contest_id=contest_id,
                player_id=player_id,
                agent_id=agent.id,
                message="本轮有 %d 个文件不符合题目预设的位置或文件名，已跳过：%s"
                % (current, "、".join(collect.skipped_sample)),
                meta_json=json.dumps(
                    {
                        "count": current,
                        "sample": list(collect.skipped_sample),
                        "truncated": current > len(collect.skipped_sample),
                    },
                    ensure_ascii=False,
                ),
            )
        )
    else:
        session.add(
            EventLog(
                level="info",
                category="scan_no_match",
                contest_id=contest_id,
                player_id=player_id,
                agent_id=agent.id,
                message="不再有文件被挡在题目预设之外（上一次 %d 个）" % previous,
            )
        )


def _pending_uninstall_token(ctx: AppContext, agent: Agent, now) -> Optional[str]:
    """这台机器这一轮该拿到的卸载授权令牌；没有就是 ``None``。

    两个条件同时成立才签：**教师点过卸载**（内存里的登记表里有这台机器）且
    **最近一次心跳报过公钥**。第二个条件是"宁可不下发"的那一半：没有信任锚的
    机器验不了签名，发过去只会让它拒收，而教师那边显示的是操作成功 ——
    那条路必须在点按钮的时候就挡住（见 ``api/admin_agents.py`` 的 uninstall_agent），
    这里再判一次是因为机器可能在这两次心跳之间把公钥弄丢了。

    同一枚令牌在多轮心跳里原样重发：机器可能一次没收到、也可能写盘失败重来。
    教师再点一次会换掉登记表里的那条记录，令牌随之变成新的一枚。
    """
    if agent.machine_uuid is None or not agent.release_public_key_at:
        return None
    if ctx.signing_key is None:
        # 运行时私钥被撤掉了（或者加载失败）：签不出来就老实不发，
        # 而不是发一个半成品让机器在那儿反复失败
        return None

    pending = ctx.pending_uninstalls.peek(agent.machine_uuid, now)
    if pending is None:
        return None
    return uninstall.mint_token(
        ctx.signing_key,
        machine_uuid=agent.machine_uuid,
        agent_id=agent.id,
        nonce=pending.nonce,
        issued_at=pending.issued_at,
    )


_ROLLED_OUT = (
    select(AgentRelease)
    .where(AgentRelease.published_at.isnot(None), AgentRelease.yanked_at.is_(None))
    .order_by(AgentRelease.id.desc())
    .limit(1)
)


def rolled_out_release(session) -> Optional[AgentRelease]:
    """当前铺开的 Agent 版本（最近发布且未撤回）；没有则 ``None``。"""
    return session.execute(_ROLLED_OUT).scalar_one_or_none()


def _pending_upgrade(session, ctx: AppContext) -> Optional[UpgradeInfo]:
    """当前是否有向 Agent 铺开的升级版本。

    三个条件同时满足才下发：配置了签名私钥、有已铺开的版本、该版本未被撤回。
    缺任何一个都返回 None —— 宁可不下发，也不下发一个 Agent 必然拒收的包。

    安装策略不在这里：升级时生效的是包内 ``install_policy.json``。
    """
    if ctx.signing_key is None:
        return None
    row = rolled_out_release(session)
    if row is None:
        return None
    return UpgradeInfo(
        version=row.version,
        url="/api/v1/agent/releases/%d" % row.id,
        sha256=row.sha256,
        signature=row.signature,
        size=int(row.size),
        notes=row.notes,
    )


def _take_diagnostics_request(agent: Agent) -> bool:
    """取走这台机器的「要一份诊断」标记；有则返回 ``True`` 并**立刻清掉**。

    语义与 ``uninstall_token`` 刻意不同：卸载令牌会在多轮心跳里原样重发（机器
    可能一次没收到、也可能写盘失败），而这里的标记取走就没了 —— 教师看到"还是
    没有回传"就再点一次，服务端不去猜它到底收没收到。这一点写进了协议文档
    （``docs/reference/protocol.md`` §3），别处没有再补一份。
    """
    if agent.diagnostics_requested_at is None:
        return False
    agent.diagnostics_requested_at = None
    return True
