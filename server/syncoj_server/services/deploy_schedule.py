"""定时下发（§5.8）：到点才把 :class:`DeploySchedule` 变成真正的下发任务。

唯一要防的是**提前泄题**，所以每条判据都偏向"不发"：发晚了教师看得见、能立刻手动发；
发早了收不回来。时间由后台循环每轮现算（开考时间随时可能被改），不在创建时定死。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import List, Optional

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..context import AppContext
from ..models import Asset, Contest, ContestStatus, DeploySchedule, EventLog, local_clock, utcnow
from .deploy import create_task, resolve_target_players

__all__ = ["before_start_ok", "claim", "effective_release_at", "player_ids", "run_due"]

log = logging.getLogger(__name__)

#: 场次处于这些状态时，到点也先不发，等教师把它改成「进行中」
_HOLD_BY_STATUS = {
    ContestStatus.DRAFT: "场次还在筹备中",
    ContestStatus.FROZEN: "场次已封榜，停止下发",
}


def player_ids(schedule: DeploySchedule) -> List[int]:
    return [int(value) for value in json.loads(schedule.player_ids_json or "[]")]


def before_start_ok(schedule: DeploySchedule, contest: Contest) -> bool:
    """"可以早于开考发"的确认还作不作数。

    确认是对着**当时**那个开考时间给的。之后考试推迟，原定"提前十分钟"就成了
    "提前一整天"，这种确认不能沿用。
    """
    return (
        schedule.early_ok_start is not None
        and contest.starts_at is not None
        and contest.starts_at <= schedule.early_ok_start
    )


def effective_release_at(schedule: DeploySchedule, contest: Contest) -> Optional[datetime]:
    """实际会发出的时刻；``None`` = 现在算不出，先不发。

    算不出的两种情况都是场次没有开考时间：跟随开考的没有可跟随的；固定时间的则是
    排的时候有、后来被清掉 —— 多半是考试改期待定，原定时间不再可信。
    """
    starts_at = contest.starts_at
    if schedule.anchor == "start":
        if starts_at is None:
            return None
        return starts_at + timedelta(minutes=int(schedule.offset_minutes or 0))
    if starts_at is None and schedule.had_start:
        return None
    release_at = schedule.release_at
    if (
        release_at is not None
        and starts_at is not None
        and release_at < starts_at
        and not before_start_ok(schedule, contest)
    ):
        return starts_at
    return release_at


def claim(session: Session, schedule_id: int) -> bool:
    """删掉这一行，返回是不是**自己**删掉的。

    发出与撤销都先过这一步：两边同时动手时只有一边拿得到，不会出现
    "界面说已撤销、文件却发了出去"。
    """
    result = session.execute(
        delete(DeploySchedule)
        .where(DeploySchedule.id == schedule_id)
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount)


def run_due(ctx: AppContext, now: Optional[datetime] = None) -> List[int]:
    """处理一轮，返回新建的下发任务 id。每条各用一个事务，一条出错不挡别的。"""
    moment = now or utcnow()
    with ctx.db.session() as session:
        ids = list(session.execute(select(DeploySchedule.id).order_by(DeploySchedule.id)).scalars())
    created: List[int] = []
    for schedule_id in ids:
        try:
            with ctx.db.session() as session:
                task_id = _process(session, schedule_id, moment)
        except Exception:
            log.exception("定时下发 #%d 处理失败，下一轮重试", schedule_id)
            continue
        if task_id is not None:
            created.append(task_id)
    return created


def _process(session: Session, schedule_id: int, now: datetime) -> Optional[int]:
    schedule = session.get(DeploySchedule, schedule_id)
    if schedule is None:
        return None
    contest = session.get(Contest, schedule.contest_id)
    asset = session.get(Asset, schedule.asset_id)
    if contest is None or asset is None:  # pragma: no cover - 外键级联会先删掉这一行
        return None

    if contest.status in (ContestStatus.CLOSED, ContestStatus.ARCHIVED):
        # 不留着：场次日后重新打开时，一条早过了点的定时会立刻发出去
        if claim(session, schedule_id):
            _event(session, contest, "deploy_schedule_expired", "warning",
                   "场次已结束，定时下发「%s」没有发出，已撤下" % asset.filename)
        return None

    release_at = effective_release_at(schedule, contest)
    if release_at is not None and now < release_at:
        schedule.hold_reason = None
        return None

    players = []
    if release_at is None:
        reason = "场次没有开考时间"
    else:
        reason = _HOLD_BY_STATUS.get(contest.status, "")
        if not reason:
            players = resolve_target_players(
                session, contest.id, schedule.target_kind, player_ids(schedule),
                schedule.target_group,
            )
            if not players:
                reason = "没有匹配到任何选手"
    if reason:
        if schedule.hold_reason != reason:
            schedule.hold_reason = reason
            _event(session, contest, "deploy_schedule_held", "warning",
                   "定时下发「%s」暂未发出：%s" % (asset.filename, reason))
        return None

    if not claim(session, schedule_id):
        return None
    task = create_task(
        session, asset, players,
        target_kind=schedule.target_kind, target_group=schedule.target_group,
        dest_dir=schedule.dest_dir, mode=schedule.mode,
        prefix="定时（%s）" % local_clock(release_at),
    )
    return int(task.id)


def _event(session: Session, contest: Contest, category: str, level: str, message: str) -> None:
    session.add(EventLog(level=level, category=category, contest_id=contest.id, message=message))
