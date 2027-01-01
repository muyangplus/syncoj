"""谁的考试到几点结束：场次的结束时间 + 选手自己的延时。

场次只有一个 ``ends_at``，但个别选手（机器坏了、换了位子）可以单独加时
（``Player.extra_minutes``）。"到点没有"从此是两个不同的问题，各用各的函数：

* **这个人还能不能交** → :func:`player_ends_at`（上传门禁、tick、考生页倒计时）
* **这一场还有没有人在考** → :func:`last_ends_at`（自动结束场次、考后全员评测）

两者都不该直接读 ``contest.ends_at``。存分钟数而不是绝对时刻：教师之后整体改结束时间时，
延过时的人跟着一起顺延。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Dict, Iterable, Optional, Tuple

from sqlalchemy import func, select

from ..models import Contest, Player

#: 一次延时的上限（分钟）
MAX_EXTRA_MINUTES = 24 * 60


def player_ends_at(contest: Contest, player: Optional[Player]) -> Optional[datetime]:
    """这名选手自己的结束时间；场次没配结束时间就是 ``None``（不限，延时没有意义）。"""
    if contest.ends_at is None:
        return None
    minutes = int(player.extra_minutes or 0) if player is not None else 0
    return contest.ends_at + timedelta(minutes=minutes)


def extensions(session, contest_ids: Iterable[int]) -> Dict[int, Tuple[int, int]]:
    """场次 → (延时人数, 最长延时分钟数)；没有人延时的场次不在结果里。"""
    rows = session.execute(
        select(Player.contest_id, func.count(Player.id), func.max(Player.extra_minutes))
        .where(Player.contest_id.in_(list(contest_ids)), Player.extra_minutes > 0)
        .group_by(Player.contest_id)
    ).all()
    return {contest_id: (int(count), int(longest)) for contest_id, count, longest in rows}


def last_ends_at(session, contest: Contest) -> Optional[datetime]:
    """全场最晚的结束时间：最后一名延时的选手到点为止。"""
    if contest.ends_at is None:
        return None
    _, longest = extensions(session, [contest.id]).get(contest.id, (0, 0))
    return contest.ends_at + timedelta(minutes=longest)


def in_progress(contest: Contest, now: datetime) -> bool:
    """换题、换设置会不会影响正在考的人：状态是进行中 / 封榜，或者正处在考试时间窗里。

    比 ``builtin_judge.contest_in_progress`` 窄：那边"结束时间没到"就算，而考前把题导进一场
    定好了时间的草稿场次是正常备赛，不该拦。"""
    if contest.is_active:
        return True
    return (
        contest.starts_at is not None and contest.starts_at <= now
        and contest.ends_at is not None and now < contest.ends_at
    )
