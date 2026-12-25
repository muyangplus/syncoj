"""在选手的桌面里打开考生页、启动程序（§7.12）：派作业、收回执、给「远程操作」页取数。

服务端能表达的只有"哪种动作 + 应用菜单里的哪一项"，没有命令、路径、参数、网址 ——
那是边界所在：服务端被盗时，对方能弹窗口，不能执行代码。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional, Tuple

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..models import (
    Agent, AgentDiagnostic, Contest, ContestStatus, EventLog, MachineAction, Player, iso_utc,
)
from ..schemas import (
    ActionReport, MachineActionJob, MachineActionRowOut, MachineAppOut, MachineLastActionOut,
)
from . import bindings

OPEN_PLAYER = "open_player"
LAUNCH_APP = "launch_app"
LABELS = {OPEN_PLAYER: "打开考生页", LAUNCH_APP: "启动程序"}

#: 多久没做成就作废（秒）。空闲心跳默认 30 秒，调慢了的按 3 轮算
EXPIRE_SECONDS = 120
#: 一轮心跳最多派几个（Agent 一轮也只做这么多）
MAX_JOBS = 3

_PENDING = (
    select(MachineAction)
    .where(MachineAction.finished_at.is_(None))
    .order_by(MachineAction.id)
)


# --------------------------------------------------------------------------- #
# 心跳
# --------------------------------------------------------------------------- #


def exchange(
    session: Session, agent: Agent, reports: Iterable[ActionReport], now: datetime
) -> List[MachineActionJob]:
    """先收回执，再给出这一轮要派的。没回执的下一轮原样再派，直到过期。"""
    rows = list(session.execute(_PENDING.where(MachineAction.agent_id == agent.id)).scalars())
    by_id = {row.id: row for row in rows}
    for report in reports:
        row = by_id.pop(report.id, None)
        if row is None:
            continue  # 别的机器的，或者已经收过
        row.finished_at, row.ok, row.detail = now, report.ok, report.detail or None
        if not report.ok:
            session.add(EventLog(
                level="warning", category="machine_action", agent_id=agent.id,
                message="%s没有成功：%s，%s" % (describe(row), name_of(agent), report.detail or "没有说明原因"),
            ))
    jobs = []
    for row in rows:
        if row.id not in by_id or row.expires_at < now:
            continue
        row.sent_at = row.sent_at or now
        jobs.append(MachineActionJob(
            id=row.id, kind=row.kind, app=row.app_id, player_port=row.player_port,
        ))
        if len(jobs) == MAX_JOBS:
            break
    return jobs


# --------------------------------------------------------------------------- #
# 管理端
# --------------------------------------------------------------------------- #


def name_of(agent: Agent) -> str:
    return agent.hostname or agent.machine_id[:16]


def describe(row: MachineAction) -> str:
    return "%s「%s」" % (LABELS[row.kind], row.app_name) if row.app_name else LABELS[row.kind]


def running_seats(session: Session) -> Dict[int, Tuple[Contest, Player]]:
    """正在比赛的机器：``agent_id -> (场次, 选手)``。"""
    found: Dict[int, Tuple[Contest, Player]] = {}
    contests = session.execute(
        select(Contest).where(Contest.status.in_((ContestStatus.RUNNING, ContestStatus.FROZEN)))
    ).scalars()
    for contest in contests:
        for agent, _person, player in bindings.agents_in_contest(session, contest):
            found.setdefault(agent.id, (contest, player))
    return found


def request(
    session: Session, agents: List[Agent], kind: str, now: datetime, *, idle_seconds: int,
    app_id: Optional[str] = None, app_name: Optional[str] = None, player_port: Optional[int] = None,
) -> None:
    session.execute(
        delete(MachineAction)
        .where(MachineAction.agent_id.in_([agent.id for agent in agents]))
        .where(MachineAction.finished_at.isnot(None) | (MachineAction.expires_at < now))
    )
    expires = now + timedelta(seconds=max(EXPIRE_SECONDS, 3 * idle_seconds))
    for agent in agents:
        session.add(MachineAction(
            agent_id=agent.id, kind=kind, app_id=app_id, app_name=app_name,
            player_port=player_port, created_at=now, expires_at=expires,
        ))


def apps(session: Session) -> List[MachineAppOut]:
    """各台机器最近一份诊断包里报的程序，合并成一份清单。"""
    found: Dict[str, MachineAppOut] = {}
    rows = session.execute(
        select(AgentDiagnostic.agent_id, AgentDiagnostic.content)
        .join(Agent, Agent.id == AgentDiagnostic.agent_id)
        .where(Agent.revoked_at.is_(None))
        .order_by(AgentDiagnostic.agent_id)
    )
    for agent_id, content in rows:
        for app_id, name in _reported_apps(content):
            item = found.setdefault(app_id, MachineAppOut(id=app_id, name=name))
            if agent_id not in item.agent_ids:
                item.agent_ids.append(agent_id)
    return sorted(found.values(), key=lambda item: (item.name.lower(), item.id))


def _reported_apps(content: str) -> List[Tuple[str, str]]:
    """报文来自选手的机器，形状不对的一律跳过。"""
    try:
        raw = json.loads(content).get("apps")
    except (ValueError, AttributeError):
        return []
    return [
        (item["id"], (item["name"].strip() or item["id"])[:100])
        for item in (raw if isinstance(raw, list) else [])
        if isinstance(item, dict) and isinstance(item.get("name"), str)
        and isinstance(item.get("id"), str) and 0 < len(item["id"]) <= 200
    ]


def overview(session: Session, now: datetime, offline_after: int) -> List[MachineActionRowOut]:
    """全部没作废的机器，按座位、主机名排。"""
    agents = list(session.execute(select(Agent).where(Agent.revoked_at.is_(None))).scalars())
    people = bindings.load_bindings(session)
    seats = running_seats(session)
    received = {
        agent_id: at
        for agent_id, at in session.execute(
            select(AgentDiagnostic.agent_id, AgentDiagnostic.received_at)
        )
    }
    latest: Dict[int, MachineAction] = {}
    for row in session.execute(select(MachineAction).order_by(MachineAction.id)).scalars():
        latest[row.agent_id] = row

    items = []
    for agent in agents:
        bound = people.get(agent.id, [])
        contest, player = seats.get(agent.id, (None, None))
        person = player or (bound[0] if bound else None)
        items.append(MachineActionRowOut(
            agent_id=agent.id, machine_id=agent.machine_id, hostname=agent.hostname,
            agent_version=agent.agent_version,
            online=agent.last_seen_at is not None
            and (now - agent.last_seen_at).total_seconds() < offline_after,
            last_seen_at=iso_utc(agent.last_seen_at),
            player_no=person.player_no if person else None,
            player_name=person.name if person else None,
            seat=person.seat if person else None,
            running_contest=contest.name if contest else None,
            last_action=_last_action(latest.get(agent.id), now),
            diagnostics_at=iso_utc(received.get(agent.id)),
            diagnostics_pending=agent.diagnostics_requested_at is not None,
        ))
    return sorted(items, key=lambda item: (
        item.seat is None, item.seat or "", item.hostname or "", item.agent_id
    ))


def _last_action(row: Optional[MachineAction], now: datetime) -> Optional[MachineLastActionOut]:
    if row is None:
        return None
    detail = row.detail
    if row.finished_at is not None:
        state = "done" if row.ok else "failed"
    elif row.expires_at >= now:
        state = "pending"
    else:
        state = "expired"
        detail = (
            "机器收到了但没有回音，Agent 可能太旧" if row.sent_at is not None else "机器一直没有上线"
        )
    return MachineLastActionOut(
        kind=row.kind, app_name=row.app_name, state=state, detail=detail,
        created_at=iso_utc(row.created_at),
    )

