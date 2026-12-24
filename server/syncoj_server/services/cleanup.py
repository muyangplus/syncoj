"""考后清理考试机（§4.17）：删掉选手留在机器上的代码和下发文件，免得下一场的人看到。

删除无法撤销，所以"代码收齐了没有"不由服务端猜，而由**机器在动手之前核对**：作业里带着
服务端确实存着的内容指纹，机器把选手目录现扫一遍，有一份对不上就一个文件都不删、把清单报
回来（``blocked``），等教师决定。教师放行的也只是清单上那几份内容，不是整台机器。

``machine_cleanup`` 每对（选手, 机器）一行。作业只派给**此刻没有场次**的机器：选手目录默认
只按考号命名，下一场用的是同一个目录；机器一旦进入某个场次，没执行的清理就作废。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import bindparam, select
from sqlalchemy.orm import Session

from ..context import AppContext
from ..models import (
    Agent,
    Asset,
    CodeRestore,
    Contest,
    ContestStatus,
    DeployTarget,
    DeployTask,
    EventLog,
    MachineCleanup,
    Player,
    SourceFile,
    SourceVersion,
    iso_utc,
)
from ..paths import PathValidationError, validate_relpath
from ..policy import build_policy
from ..schemas import (
    CleanupDeployed,
    CleanupJob,
    CleanupMachineOut,
    CleanupOut,
    CleanupReport,
    CleanupUnsavedOut,
)
from . import bindings, matching, problem_rules, runtime_settings
from .deploy import deploy_dest, machine_key

__all__ = ["allow", "apply_reports", "cancel", "jobs_for", "overview", "remember", "start", "void_pending"]

log = logging.getLogger(__name__)

PENDING = "pending"
BLOCKED = "blocked"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"

#: 这些状态的场次才能清理
FINISHED = (ContestStatus.CLOSED, ContestStatus.ARCHIVED)
#: 派发这么多轮没有回音就改回空闲节奏并提示：多半是不认识这个作业的旧 Agent
STALL_DISPATCHES = 10
STALL_MESSAGE = "机器没有响应清理请求，Agent 可能需要升级"


def _loads(text: Optional[str]) -> List[Any]:
    try:
        value = json.loads(text or "[]")
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def _label(agent: Optional[Agent]) -> str:
    if agent is None:
        return "未知主机"
    return agent.hostname or (agent.machine_id or "")[:16] or "未知主机"


def _event(session: Session, level: str, message: str, *, contest_id: int,
           player_id: Optional[int] = None, agent_id: Optional[int] = None,
           meta: Optional[dict] = None) -> None:
    session.add(EventLog(
        level=level, category="machine_cleanup", contest_id=contest_id, player_id=player_id,
        agent_id=agent_id, message=message,
        meta_json=json.dumps(meta, ensure_ascii=False) if meta else None,
    ))


def remember(session: Session, player_id: int, agent_id: int) -> MachineCleanup:
    """登记"这名选手的文件在这台机器上"，已有就原样返回。"""
    row = session.execute(
        select(MachineCleanup).where(
            MachineCleanup.player_id == player_id, MachineCleanup.agent_id == agent_id
        )
    ).scalar_one_or_none()
    if row is None:
        row = MachineCleanup(player_id=player_id, agent_id=agent_id)
        session.add(row)
        session.flush()
    return row


# --------------------------------------------------------------------------- #
# 心跳
# --------------------------------------------------------------------------- #


#: 心跳每轮都要跑的语句只构造一次：SQLAlchemy 拼一条语句比 SQLite 跑它还贵
_PENDING_ROWS = (
    select(MachineCleanup, Player, Contest)
    .join(Player, MachineCleanup.player_id == Player.id)
    .join(Contest, Player.contest_id == Contest.id)
    .where(MachineCleanup.agent_id == bindparam("agent_id"), MachineCleanup.state == PENDING)
    .order_by(MachineCleanup.id)
)


def _pending_rows(session: Session, agent_id: int) -> List[Tuple[MachineCleanup, Player, Contest]]:
    return [
        (row, player, contest)
        for row, player, contest in session.execute(_PENDING_ROWS, {"agent_id": agent_id})
    ]


def _void(session: Session, row: MachineCleanup, player: Player, reason: str) -> None:
    row.state = CANCELLED
    row.last_error = reason
    _event(session, "warning", "清理已取消（%s）：%s" % (player.player_no, reason),
           contest_id=player.contest_id, player_id=player.id, agent_id=row.agent_id)


def void_pending(session: Session, agent_id: int, contest_name: str) -> None:
    """机器进入了某个场次：选手目录又有人在用，没执行的清理作废。"""
    for row, player, _ in _pending_rows(session, agent_id):
        _void(session, row, player, "机器已进入场次「%s」" % contest_name)


def jobs_for(ctx: AppContext, session: Session, agent: Agent) -> Tuple[List[CleanupJob], bool]:
    """没有场次的机器这一轮该清理什么。返回 ``(作业, 要不要用"有活"的节奏)``。"""
    jobs: List[CleanupJob] = []
    active = False
    for row, player, contest in _pending_rows(session, agent.id):
        if contest.status not in FINISHED:
            _void(session, row, player, "场次「%s」已重新打开" % contest.name)
            continue
        busy = _same_folder_in_use(session, agent, player)
        if busy is not None:
            row.last_error = "考号 %s 在进行中的场次「%s」里，等它结束再清理" % (player.player_no, busy)
            continue
        jobs.append(_job(ctx, session, row, player, contest))
        if row.dispatches < STALL_DISPATCHES:
            row.dispatches += 1
            row.last_error = None
            active = True
        else:
            row.last_error = STALL_MESSAGE
    return jobs, active


def _same_folder_in_use(session: Session, agent: Agent, player: Player) -> Optional[str]:
    """这台机器绑着同一个考号、而那个考号正在另一场里考：目录是同一个，不能动。

    机器此刻没有场次也可能遇到（同时在两场里、需要指定场次），那时目录里是正在写的代码。
    """
    people = bindings.load_bindings(session, [agent.id]).get(agent.id, [])
    if player.player_no not in {person.player_no for person in people}:
        return None
    return session.execute(
        select(Contest.name)
        .join(Player, Player.contest_id == Contest.id)
        .where(
            Player.player_no == player.player_no,
            Contest.status.in_((ContestStatus.RUNNING, ContestStatus.FROZEN)),
        )
        .limit(1)
    ).scalar_one_or_none()


def _job(ctx: AppContext, session: Session, row: MachineCleanup, player: Player, contest: Contest) -> CleanupJob:
    problems = problem_rules.problems_of(session, contest.id)
    policy = build_policy(
        max_file_size=ctx.settings.max_file_size, scan_interval=1,
        max_files=ctx.settings.max_files_per_scan,
        extra_extensions=problem_rules.answer_extensions(problems),
    )
    stored: Set[str] = set(session.execute(
        select(SourceVersion.sha256).where(SourceVersion.player_id == player.id).distinct()
    ).scalars())
    stored.update(session.execute(
        select(SourceFile.sha256).where(
            SourceFile.player_id == player.id, SourceFile.content_stored.is_(True)
        )
    ).scalars())
    # 台账说存了不算数，文件真在才算：删掉的是最后一份
    saved = {sha for sha in stored if ctx.blobs.has(sha)}
    saved.update(str(sha) for sha in _loads(row.allowed_json))
    return CleanupJob(
        id=row.id, player_no=player.player_no, contest_slug=contest.slug,
        extensions=policy["extensions"], saved=sorted(saved), deployed=_deployed(session, player),
    )


def _deployed(session: Session, player: Player) -> List[CleanupDeployed]:
    """发给这名选手的全部文件落在哪。不看状态：落地了但回执丢了的也要清。"""
    result: List[CleanupDeployed] = []
    for task, asset in session.execute(
        select(DeployTask, Asset)
        .join(DeployTarget, DeployTarget.task_id == DeployTask.id)
        .join(Asset, DeployTask.asset_id == Asset.id)
        .where(DeployTarget.player_id == player.id)
        .order_by(DeployTarget.id)
    ).all():
        try:
            dest = validate_relpath(deploy_dest(task, asset, player.player_no), max_length=512)
        except PathValidationError:
            continue  # 这种路径当初也发不下去
        result.append(CleanupDeployed(dest=dest, sha256=asset.sha256))
    return result


def _is_extra(item: Dict[str, Any], rules: Sequence[matching.ProblemRule]) -> bool:
    """本来就不回收的：改过的下发文件，或场次配了题目而它不符合任何一题。"""
    if item.get("kind") == "deploy":
        return True
    return bool(rules) and matching.match_problem(str(item.get("path") or ""), rules) is None


def apply_reports(
    ctx: AppContext, session: Session, agent: Agent, reports: Iterable[CleanupReport], now: datetime
) -> None:
    """收清理回执。作业编号是机器给的，只认它自己名下的。"""
    for report in reports:
        row = session.get(MachineCleanup, report.id)
        if row is None or row.agent_id != agent.id or row.state is None:
            continue
        player = session.get(Player, row.player_id)
        if player is None:  # pragma: no cover - 外键级联保证不会发生
            continue
        if report.state == DONE:
            # 已经取消了也照记：文件确实没了，不能让界面说"没清理"
            _finish(session, row, player, agent, report, now)
        elif row.state != PENDING:
            continue
        elif report.state == FAILED:
            row.state = FAILED
            row.last_error = report.reason or "清理失败"
            row.removed_files = report.removed_files
            row.removed_bytes = report.removed_bytes
            row.finished_at = now
            if report.removed_files:
                _forget_machine(session, player, agent)
            _event(session, "warning", "清理 %s 上 %s 的文件失败：%s"
                   % (_label(agent), player.player_no, row.last_error),
                   contest_id=player.contest_id, player_id=player.id, agent_id=agent.id)
        else:
            _block(ctx, session, row, player, agent, report)


def _block(
    ctx: AppContext, session: Session, row: MachineCleanup, player: Player, agent: Agent,
    report: CleanupReport,
) -> None:
    items = [item.model_dump() for item in report.unsaved]
    row.dispatches = 0
    if row.discard_extras:
        rules = problem_rules.rules_for(session, player.contest_id, ctx.settings)
        extras = {item["sha256"] for item in items if _is_extra(item, rules)}
        # 同一份内容也出现在要紧的位置时不能放行
        extras -= {item["sha256"] for item in items if not _is_extra(item, rules)}
        fresh = extras - set(_loads(row.allowed_json))
        if fresh:
            row.allowed_json = json.dumps(sorted(set(_loads(row.allowed_json)) | fresh))
            items = [item for item in items if item["sha256"] not in extras]
            if not items:
                return  # 剩下的都放行了，下一轮重新核对后再删
    row.state = BLOCKED
    row.unsaved_json = json.dumps(items, ensure_ascii=False)
    row.unsaved_total = max(report.unsaved_total - (len(report.unsaved) - len(items)), len(items))
    row.last_error = None
    _event(session, "warning", "%s 上 %s 有 %d 个文件没有回收，没有清理"
           % (_label(agent), player.player_no, row.unsaved_total),
           contest_id=player.contest_id, player_id=player.id, agent_id=agent.id,
           meta={"paths": [item["path"] for item in items[:50]]})


def _finish(
    session: Session, row: MachineCleanup, player: Player, agent: Agent, report: CleanupReport, now: datetime
) -> None:
    row.state = DONE
    row.unsaved_json = None
    row.unsaved_total = 0
    row.last_error = None
    row.removed_files = report.removed_files
    row.removed_bytes = report.removed_bytes
    row.finished_at = now
    _event(session, "info", "已清理 %s 上 %s 的 %d 个文件"
           % (_label(agent), player.player_no, report.removed_files),
           contest_id=player.contest_id, player_id=player.id, agent_id=agent.id)
    _forget_machine(session, player, agent)


def _forget_machine(session: Session, player: Player, agent: Agent) -> None:
    """场次要是重新打开，这台机器上已经没有（或不全有）代码和题面了：按换过机器处理，心跳时
    自动恢复与补发（§4.11），否则少掉的代码会变成"选手删除"。删了一半失败的也算。

    选手目录默认只按考号命名，同一考号在别的场次里的代码也在里面，一并处理。
    """
    for restore in session.execute(
        select(CodeRestore)
        .join(Player, CodeRestore.player_id == Player.id)
        .where(CodeRestore.agent_id == agent.id, Player.player_no == player.player_no)
    ).scalars():
        restore.machine_uuid = None
    key = machine_key(agent)
    for target in session.execute(
        select(DeployTarget).where(DeployTarget.player_id == player.id, DeployTarget.machine_key == key)
    ).scalars():
        target.machine_key = "cleaned"


# --------------------------------------------------------------------------- #
# 管理端
# --------------------------------------------------------------------------- #


def _pairs(session: Session, contest: Contest) -> List[Tuple[Player, Agent, Optional[MachineCleanup]]]:
    """这一场的（选手, 机器）：交过代码的（含换下来的旧机器）、收过下发的、现在配着的。"""
    players = {
        row.id: row
        for row in session.execute(select(Player).where(Player.contest_id == contest.id)).scalars()
    }
    rows: Dict[Tuple[int, int], Optional[MachineCleanup]] = {}
    mine = select(Player.id).where(Player.contest_id == contest.id)
    for player_id, agent_id in session.execute(
        select(CodeRestore.player_id, CodeRestore.agent_id).where(
            CodeRestore.player_id.in_(mine), CodeRestore.agent_id.isnot(None)
        )
    ):
        rows[(player_id, agent_id)] = None
    for player_id, key in session.execute(
        select(DeployTarget.player_id, DeployTarget.machine_key)
        .where(DeployTarget.player_id.in_(mine), DeployTarget.machine_key.isnot(None))
        .distinct()
    ):
        head = str(key).split(":", 1)[0]
        if head.isdigit():
            rows[(player_id, int(head))] = None
    for agent, _, player in bindings.agents_in_contest(session, contest):
        rows[(player.id, agent.id)] = None
    for row in session.execute(
        select(MachineCleanup).where(MachineCleanup.player_id.in_(mine))
    ).scalars():
        rows[(row.player_id, row.agent_id)] = row

    agents = {
        agent.id: agent
        for agent in session.execute(select(Agent).where(Agent.revoked_at.is_(None))).scalars()
    }
    result = [
        (players[player_id], agents[agent_id], row)
        for (player_id, agent_id), row in rows.items()
        if agent_id in agents and player_id in players
    ]
    result.sort(key=lambda item: (item[0].player_no, item[1].id))
    return result


def _code_counts(session: Session, contest_id: int) -> Dict[int, Tuple[int, int]]:
    """每名选手 ``(存着几个, 扫到过但没收上来几个)``。已消失的不算。"""
    counts: Dict[int, Tuple[int, int]] = {}
    for player_id, sha, scanned, stored in session.execute(
        select(SourceFile.player_id, SourceFile.sha256, SourceFile.scanned_sha256, SourceFile.content_stored)
        .join(Player, SourceFile.player_id == Player.id)
        .where(Player.contest_id == contest_id, SourceFile.deleted_at.is_(None))
    ):
        have, missing = counts.get(player_id, (0, 0))
        complete = bool(stored) and (scanned is None or scanned == sha)
        counts[player_id] = (have + bool(stored), missing + (not complete))
    return counts


def overview(ctx: AppContext, session: Session, contest: Contest, now: datetime) -> CleanupOut:
    offline_after = runtime_settings.load_offline_after_seconds(session)
    counts = _code_counts(session, contest.id)
    rules = problem_rules.rules_for(session, contest.id, ctx.settings)
    machines: List[CleanupMachineOut] = []
    for player, agent, row in _pairs(session, contest):
        # 没有场次的机器不在内存注册表里，按库里的心跳时间判（同开考前检查）
        seen = agent.last_seen_at
        have, missing = counts.get(player.id, (0, 0))
        out = CleanupMachineOut(
            agent_id=agent.id, machine_id=agent.machine_id, hostname=agent.hostname,
            player_id=player.id, player_no=player.player_no, player_name=player.name, seat=player.seat,
            online=seen is not None and (now - seen).total_seconds() < offline_after,
            last_seen_at=iso_utc(seen), stored_files=have, missing_files=missing,
            state="none",
        )
        if row is not None:
            out.id = row.id
            out.state = row.state or "none"
            out.unsaved = [
                CleanupUnsavedOut(
                    path=item["path"], size=item["size"], kind=item["kind"], extra=_is_extra(item, rules)
                )
                for item in _loads(row.unsaved_json)
            ] if row.state == BLOCKED else []
            out.unsaved_total = row.unsaved_total if row.state == BLOCKED else 0
            out.removed_files = row.removed_files
            out.removed_bytes = row.removed_bytes
            out.error = row.last_error
            out.finished_at = iso_utc(row.finished_at)
        machines.append(out)
    return CleanupOut(
        contest_id=contest.id, can_start=contest.status in FINISHED, machines=machines
    )


def start(
    session: Session, contest: Contest, now: datetime, *, discard_extras: bool,
    agent_ids: Optional[Sequence[int]], operator: str,
) -> int:
    """要求清理，返回台数。等机器下一次心跳来取；关着的机器下次开机时执行。"""
    wanted = set(agent_ids) if agent_ids is not None else None
    count = 0
    for player, agent, row in _pairs(session, contest):
        if wanted is not None and agent.id not in wanted:
            continue
        if row is None:
            row = remember(session, player.id, agent.id)
        if row.state == PENDING or (row.state == DONE and wanted is None):
            continue
        row.state = PENDING
        row.discard_extras = discard_extras
        row.unsaved_json = None
        row.unsaved_total = 0
        row.removed_files = 0
        row.removed_bytes = 0
        row.dispatches = 0
        row.last_error = None
        row.requested_at = now
        row.finished_at = None
        count += 1
    if count:
        _event(session, "warning", "%s 要求清理「%s」的 %d 台考试机%s"
               % (operator, contest.name, count, "，其他文件一并删除" if discard_extras else ""),
               contest_id=contest.id)
    return count


def allow(session: Session, row: MachineCleanup, player: Player, now: datetime, operator: str) -> int:
    """教师看过清单，同意丢弃：只放行清单上那几份内容，重新排上。返回放行的份数。"""
    items = _loads(row.unsaved_json)
    row.allowed_json = json.dumps(sorted(
        {str(sha) for sha in _loads(row.allowed_json)} | {item["sha256"] for item in items}
    ))
    row.state = PENDING
    row.unsaved_json = None
    row.unsaved_total = 0
    row.dispatches = 0
    row.requested_at = now
    _event(session, "warning", "%s 同意丢弃 %s 在 %s 上没有回收的 %d 个文件"
           % (operator, player.player_no, _label(session.get(Agent, row.agent_id)), len(items)),
           contest_id=player.contest_id, player_id=player.id, agent_id=row.agent_id,
           meta={"paths": [item["path"] for item in items[:50]]})
    return len(items)


def cancel(session: Session, contest: Contest, operator: str) -> int:
    """撤下还没执行的清理。"""
    rows = list(session.execute(
        select(MachineCleanup)
        .join(Player, MachineCleanup.player_id == Player.id)
        .where(Player.contest_id == contest.id, MachineCleanup.state == PENDING)
    ).scalars())
    for row in rows:
        row.state = CANCELLED
        row.last_error = None
    if rows:
        _event(session, "info", "%s 取消了 %d 台机器的清理" % (operator, len(rows)), contest_id=contest.id)
    return len(rows)
