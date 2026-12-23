"""开考前检查（§4.13）：离线、未配对、磁盘不足、版本落后的机器，以及缺数据包、标程没通过的题。

只读、现算，不落库。在线按库里的 ``agent.last_seen_at`` 判，不看内存注册表：开考前场次
多半还是草稿，机器解析不出场次，心跳走 ``tick.run_pending``，注册表里没有它们。
磁盘余量同理，由注册表单独记一份（``AgentRegistry.disk_free``），不随 ``forget`` 清掉。
"""

from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Optional

from sqlalchemy import select

from ..context import AppContext
from ..models import Agent, Contest, Player, Problem, iso_utc, utcnow
from ..schemas import PreflightMachineOut, PreflightOut, PreflightPlayerOut, PreflightProblemOut, PreflightStdOut
from . import bindings, builtin_judge, runtime_settings, signing, std_verify
from .tick import rolled_out_release

#: 考试机状态目录所在分区低于它就算磁盘不足
DISK_MIN_BYTES = 1024 ** 3


def is_outdated(version: Optional[str], latest: Optional[str]) -> bool:
    """比已铺开的版本旧。没铺开过、机器没报过版本都不算；比它新的（现场试装）也不算。"""
    if not latest or not version:
        return False
    try:
        return signing.parse_version(version) < signing.parse_version(latest)
    except ValueError:
        return version != latest


def is_online(ctx: AppContext, agent: Agent, now: datetime, offline_after: int) -> bool:
    """按库里的最近心跳判。下载大文件期间没有心跳，但机器在线（见 ``AgentRuntime.busy_until``）。"""
    runtime = ctx.registry.get(agent.id)
    contacts = [agent.last_seen_at, runtime.busy_until if runtime else None]
    last = max((moment for moment in contacts if moment is not None), default=None)
    return last is not None and (now - last).total_seconds() < offline_after


def report(ctx: AppContext, session, contest: Contest, now: Optional[datetime] = None) -> PreflightOut:
    now = now or utcnow()
    offline_after = runtime_settings.load_offline_after_seconds(session)
    release = rolled_out_release(session)
    latest = release.version if release is not None else None

    def machine(agent: Agent, player: Optional[Player]) -> PreflightMachineOut:
        online = is_online(ctx, agent, now, offline_after)
        disk = ctx.registry.disk_free(agent.id)
        issues: List[str] = []
        if not online:
            issues.append("offline")
        if player is None:
            issues.append("unpaired")
        if disk is not None and disk < DISK_MIN_BYTES:
            issues.append("low_disk")
        if is_outdated(agent.agent_version, latest):
            issues.append("outdated")
        return PreflightMachineOut(
            agent_id=agent.id,
            machine_id=agent.machine_id,
            hostname=agent.hostname,
            player_no=player.player_no if player else None,
            player_name=player.name if player else None,
            seat=player.seat if player else None,
            online=online,
            last_seen_at=iso_utc(agent.last_seen_at),
            agent_version=agent.agent_version,
            disk_free=disk,
            issues=issues,
        )

    paired = bindings.agents_in_contest(session, contest)
    machines = [machine(agent, player) for agent, _, player in paired]
    # 没配对又不在线的多半是早就撤走的机器，不列；真缺机器会体现在「没有机器的选手」里
    unpaired = [
        row
        for row in (
            machine(agent, None)
            for agent in session.execute(
                select(Agent)
                .where(Agent.revoked_at.is_(None), bindings.unpaired_clause())
                .order_by(Agent.hostname, Agent.id)
            ).scalars()
        )
        if row.online
    ]
    machines.sort(key=lambda row: row.player_no or "")

    covered = {player.id for _, _, player in paired}
    players = list(
        session.execute(
            select(Player).where(Player.contest_id == contest.id).order_by(Player.player_no)
        ).scalars()
    )

    problems = list(
        session.execute(
            select(Problem)
            .where(Problem.contest_id == contest.id)
            .order_by(Problem.order_index, Problem.id)
        ).scalars()
    )
    lacking: List[PreflightProblemOut] = []
    for problem in problems:
        if not builtin_judge.is_builtin(problem):
            continue  # 外部评测器自己管数据
        if not problem.testdata_sha256:
            issue = "missing"
        elif not ctx.blobs.has(problem.testdata_sha256):
            issue = "lost"
        else:
            continue
        lacking.append(
            PreflightProblemOut(id=problem.id, ident=problem.ident, title=problem.title, issue=issue)
        )

    everyone = machines + unpaired
    counts: Dict[str, int] = {
        key: sum(1 for row in everyone if key in row.issues)
        for key in ("offline", "unpaired", "low_disk", "outdated")
    }
    return PreflightOut(
        contest_id=contest.id,
        checked_at=iso_utc(now) or "",
        latest_agent_version=latest,
        disk_min_bytes=DISK_MIN_BYTES,
        player_count=len(players),
        machine_count=len(machines),
        problem_count=len(problems),
        offline_count=counts["offline"],
        unpaired_count=counts["unpaired"],
        low_disk_count=counts["low_disk"],
        outdated_count=counts["outdated"],
        machines=[row for row in everyone if row.issues],
        players_without_machine=[
            PreflightPlayerOut(id=row.id, player_no=row.player_no, name=row.name, seat=row.seat)
            for row in players
            if row.id not in covered
        ],
        problems=lacking,
        stds=[
            PreflightStdOut(id=row.id, ident=row.ident, title=row.title, state=result.state)
            for row, result in std_verify.results(session, contest.id, problems, now)
            # 没有标程不提醒：验题是可选的；缺数据包的已经列在上面
            if row.testdata_sha256 and result.state not in ("none", "passed")
        ],
    )
