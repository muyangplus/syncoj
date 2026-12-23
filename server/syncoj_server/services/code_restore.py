"""换机恢复代码（§4.11）：把一名选手已回收的最新代码发回他现在用的机器。

``code_restore`` 每名选手一行，记两件事：**现在是哪台机器在交代码**，以及最近一次恢复逐个
文件的进展。心跳对账**之前**先过 :func:`observe`：

* 交代码的机器变了（换了一台，或同一台重装后 UUID 变了）→ 自动开始恢复；
* 恢复没完成的文件不参与对账（``held``）：新机器目录还是空的，照常判删除就会把选手的代码
  全标成"已消失"，评测与导出都跟着认为他没交；
* 是否到位以**扫描结果**为准，机器的回执只补充扫描看不出来的情况（写完立刻又改了、写不进去）。

绝不覆盖选手在新机器上写的内容：目标位置只有两种情况会写 —— 没有文件，或者那里正是服务端
收到过的某个旧版本（换回原来那台机器时）。其余一律保留本机的，照常回收。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Agent, CodeRestore, EventLog, SourceFile, SourceVersion
from ..schemas import CodeRestoreOut, RestoreFile
from . import cleanup

if TYPE_CHECKING:  # pragma: no cover - 只给类型标注用，services 不在运行时依赖 api
    from ..api.deps import AgentIdentity

__all__ = ["RestoreView", "allowed_sha", "observe", "request", "summaries", "summary"]

log = logging.getLogger(__name__)

PENDING = "pending"
RESTORED = "restored"
KEPT = "kept"
FAILED = "failed"
DONE = "done"

#: 同一个文件连续失败这么多次就不再派发（教师可以再点一次恢复）
MAX_FAILURES = 5
#: 一轮心跳最多派发多少个文件
MAX_PER_TICK = 200
#: 派发这么多轮毫无进展就改回空闲节奏并在管理端提示：多半是不认识这个字段的旧 Agent
STALL_DISPATCHES = 20
STALL_MESSAGE = "机器没有响应恢复请求，Agent 可能需要升级"


@dataclass
class RestoreView:
    """这一轮心跳里与恢复有关的结论。"""

    jobs: List[RestoreFile] = field(default_factory=list)
    #: 不参与对账的路径：既不按扫描改写台账，也不因为没扫到而判成删除
    held: Set[str] = field(default_factory=set)
    #: 要不要用"有活"的心跳节奏
    active: bool = False


def _load(row: CodeRestore) -> List[Dict[str, Any]]:
    try:
        items = json.loads(row.files_json or "[]")
    except ValueError:
        return []
    return items if isinstance(items, list) else []


def _store(row: CodeRestore, items: Sequence[Dict[str, Any]], now: datetime) -> None:
    """写回逐文件进展，并据此重算整体状态。"""
    row.files_json = json.dumps(list(items), ensure_ascii=False)
    states = {item["state"] for item in items}
    if PENDING in states:
        row.status = PENDING
        return
    row.status = FAILED if FAILED in states else DONE
    row.last_error = next((i.get("reason") for i in items if i["state"] == FAILED), None)
    if row.finished_at is None:
        row.finished_at = now


def _stored_files(session: Session, player_id: int) -> List[SourceFile]:
    return list(
        session.execute(
            select(SourceFile)
            .where(SourceFile.player_id == player_id, SourceFile.content_stored.is_(True))
            .order_by(SourceFile.rel_path)
        ).scalars()
    )


def _begin(
    session: Session, row: CodeRestore, now: datetime, *, trigger: str, include_deleted: bool = False
) -> int:
    """按台账里**现在存着的**版本重新列一份恢复清单，返回文件数（0 = 没有可恢复的）。"""
    # 上一次恢复还没到位的文件继续算进来：它们可能是教师要求带上的"已消失"的文件
    unfinished = {i["path"] for i in _load(row) if i["state"] in (PENDING, FAILED)}
    items = [
        {"path": f.rel_path, "sha256": f.sha256, "size": int(f.size or 0), "state": PENDING, "failures": 0}
        for f in _stored_files(session, row.player_id)
        if f.deleted_at is None or include_deleted or f.rel_path in unfinished
    ]
    row.trigger = trigger
    row.dispatches = 0
    row.last_error = None
    row.created_at = now
    row.finished_at = None
    if items:
        _store(row, items, now)
    else:
        row.files_json = None
        row.status = None
    return len(items)


def _event(
    session: Session, identity: "AgentIdentity", level: str, message: str, meta: Optional[dict] = None
) -> None:
    session.add(
        EventLog(
            level=level,
            category="code_restore",
            contest_id=identity.contest_id,
            player_id=identity.player_id,
            agent_id=identity.agent_id,
            message=message,
            meta_json=json.dumps(meta, ensure_ascii=False) if meta else None,
        )
    )


def _machine_label(agent: Agent) -> str:
    return agent.hostname or (agent.machine_id or "")[:16] or "未知主机"


def _adopt(session: Session, row: CodeRestore, identity: "AgentIdentity", agent: Agent, now: datetime) -> None:
    """认下现在这台机器；与上次记的不是同一台就开始恢复。"""
    if row.agent_id == agent.id and row.machine_uuid == agent.machine_uuid:
        return
    # 换下来的旧机器上也留着这名选手的代码，考后清理要找得到它（§4.17）
    cleanup.remember(session, row.player_id, agent.id)
    same_machine = row.agent_id == agent.id
    first_time = row.agent_id is None and row.machine_uuid is None and row.hostname is None
    previous = row.hostname or "原机器"
    row.agent_id = agent.id
    row.machine_uuid = agent.machine_uuid
    row.hostname = _machine_label(agent)
    if first_time:
        return  # 第一次见到这名选手的机器（含从旧版本升级上来）：不是换机
    count = _begin(session, row, now, trigger="auto")
    if count:
        _event(
            session, identity, "warning",
            "%s 的本地代码没了（重装或考后清理过），开始恢复 %d 个代码文件" % (row.hostname, count)
            if same_machine
            else "换机：%s → %s，开始恢复 %d 个代码文件" % (previous, row.hostname, count),
        )


def _known_versions(session: Session, player_id: int, paths: Iterable[str]) -> Set[Tuple[str, str]]:
    """这名选手这些路径上，服务端收到过的全部 ``(路径, sha256)``。"""
    wanted = set(paths)
    if not wanted:
        return set()
    return {
        (path, sha)
        for path, sha in session.execute(
            select(SourceVersion.rel_path, SourceVersion.sha256)
            .where(SourceVersion.player_id == player_id)
            .distinct()
        )
        if path in wanted
    }


def observe(
    session: Session,
    identity: "AgentIdentity",
    scan: Sequence[Any],
    reports: Sequence[Any],
    now: datetime,
    oversize: Sequence[str] = (),
) -> RestoreView:
    """一轮心跳：认机器 → 按扫描与回执结算 → 算出还要发什么。必须在对账之前调用。

    ``oversize`` 是机器上有、但超过大小上限没收的文件：同名的已经在了，算"保留本机内容"。
    """
    view = RestoreView()
    agent = session.get(Agent, identity.agent_id)
    if agent is None:
        return view
    row = session.get(CodeRestore, identity.player_id)
    if row is None:
        row = CodeRestore(player_id=identity.player_id)
        session.add(row)
    _adopt(session, row, identity, agent, now)
    if row.status not in (PENDING, FAILED):
        return view

    items = _load(row)
    # 台账里已经没有的（教师删了记录）不再恢复，否则等于把删掉的又发回去
    ledger = {f.rel_path for f in _stored_files(session, identity.player_id)}
    open_items = [i for i in items if i["state"] in (PENDING, FAILED)]
    dropped = [i for i in open_items if i["path"] not in ledger]
    if dropped:
        items = [i for i in items if i not in dropped]
        open_items = [i for i in open_items if i not in dropped]

    paths = {i["path"] for i in open_items}
    scanned = {e.path: e.sha256 for e in scan if e.path in paths}
    too_big = set(oversize)
    reported = {(r.path, r.sha256): r for r in reports}
    known = _known_versions(
        session, identity.player_id,
        (i["path"] for i in open_items if scanned.get(i["path"]) not in (None, i["sha256"])),
    )

    changed = bool(dropped)
    jobs: List[RestoreFile] = []
    for item in open_items:
        path, sha = item["path"], item["sha256"]
        local = scanned.get(path)
        report = reported.get((path, sha))
        before = (item["state"], item["failures"])
        if local == sha or (report is not None and report.ok):
            item["state"] = RESTORED
        elif path in too_big or (local is not None and (path, local) not in known):
            item["state"] = KEPT
        else:
            view.held.add(path)
            if item["state"] == PENDING and report is not None:
                item["failures"] += 1
                item["reason"] = (report.reason or "写入失败")[:300]
                if item["failures"] >= MAX_FAILURES:
                    item["state"] = FAILED
            if item["state"] == PENDING and len(jobs) < MAX_PER_TICK:
                jobs.append(RestoreFile(path=path, sha256=sha, size=item["size"], replaces=local))
        changed = changed or (item["state"], item["failures"]) != before

    if changed:
        was = row.status
        row.dispatches = 0
        row.last_error = None
        _store(row, items, now)
        if row.status != PENDING and row.status != was:
            _note_finished(session, identity, items)
    if jobs:
        if row.dispatches < STALL_DISPATCHES:
            row.dispatches += 1
            view.active = True
        elif row.last_error is None:
            row.last_error = STALL_MESSAGE
    view.jobs = jobs
    return view


def _note_finished(session: Session, identity: "AgentIdentity", items: Sequence[Dict[str, Any]]) -> None:
    kept = [i["path"] for i in items if i["state"] == KEPT]
    failed = [i for i in items if i["state"] == FAILED]
    text = "代码恢复结束：%d 个到位" % sum(1 for i in items if i["state"] == RESTORED)
    if kept:
        text += "，%d 个保留本机内容" % len(kept)
    if failed:
        text += "，%d 个失败（%s）" % (len(failed), failed[0].get("reason") or "")
    _event(
        session, identity, "warning" if kept or failed else "info", text,
        {"kept": kept[:50], "failed": [{"path": i["path"], "reason": i.get("reason")} for i in failed[:50]]}
        if kept or failed else None,
    )


def request(session: Session, player_id: int, now: datetime, include_deleted: bool = False) -> int:
    """教师手动恢复：重新列清单，等机器下一次心跳来取。返回文件数。"""
    row = session.get(CodeRestore, player_id)
    if row is None:
        row = CodeRestore(player_id=player_id)
        session.add(row)
    return _begin(session, row, now, trigger="manual", include_deleted=include_deleted)


def allowed_sha(session: Session, identity: "AgentIdentity", sha256: str) -> bool:
    """这份内容此刻是不是正要发给**这台机器上的这名选手**。"""
    row = session.get(CodeRestore, identity.player_id)
    if row is None or row.status != PENDING or row.agent_id != identity.agent_id:
        return False
    return any(i["state"] == PENDING and i["sha256"] == sha256 for i in _load(row))


def summary(row: Optional[CodeRestore]) -> Optional[CodeRestoreOut]:
    """给管理端看的摘要；从没恢复过就是 ``None``。"""
    if row is None or not row.status:
        return None
    items = _load(row)

    def count(state: str) -> int:
        return sum(1 for i in items if i["state"] == state)

    return CodeRestoreOut(
        status=row.status, trigger=row.trigger or "auto", total=len(items),
        restored=count(RESTORED), kept=count(KEPT), failed=count(FAILED), error=row.last_error,
    )


def summaries(session: Session, player_ids: Sequence[int]) -> Dict[int, CodeRestoreOut]:
    if not player_ids:
        return {}
    result: Dict[int, CodeRestoreOut] = {}
    for row in session.execute(
        select(CodeRestore).where(CodeRestore.player_id.in_(player_ids), CodeRestore.status.isnot(None))
    ).scalars():
        out = summary(row)
        if out is not None:
            result[row.player_id] = out
    return result
