"""考生查成绩（§13.3）：什么时候能看、看到什么。

默认不公布。教师公布后，考生登录考生页能看到**自己**的各题得分与总分。两道闸都在读的时候判：

* 公布过（``Contest.scores_published_at``）；
* 这一场确实考完了（:func:`is_over`）。公布之后又重开的场次，考试中绝不能露出成绩，所以
  重开时除了读时挡住，还要把公布一并撤回（:func:`withdraw_if_reopened`）—— 否则第二次
  结束的那一刻，还没评完的成绩会自己放出去。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict

from ..models import Contest, ContestStatus
from . import contest_time, score_stats

__all__ = ["for_player", "is_over", "is_visible", "withdraw_if_reopened"]


def is_over(session, contest: Contest, now: datetime) -> bool:
    """全场都考完了：状态是已结束 / 已归档，而且最后一名延时的选手也到点了。"""
    if contest.status not in (ContestStatus.CLOSED, ContestStatus.ARCHIVED):
        return False
    ends_at = contest_time.last_ends_at(session, contest)
    return ends_at is None or now >= ends_at


def is_visible(session, contest: Contest, now: datetime) -> bool:
    """考生现在能不能看到成绩。归档的场次不再给看，取消归档后恢复。"""
    return (
        contest.scores_published_at is not None
        and not contest.is_archived
        and is_over(session, contest, now)
    )


def withdraw_if_reopened(session, contest: Contest, now: datetime) -> bool:
    """场次重开（状态、结束时间或延时改了）就撤回公布；返回有没有撤。"""
    if contest.scores_published_at is None or is_over(session, contest, now):
        return False
    contest.scores_published_at = None
    return True


def for_player(session, contest_id: int, player_id: int, settings) -> Dict[str, Any]:
    """一名选手自己的成绩（``PlayerScoresOut`` 的内容）。

    口径同统计与排名：没有分数的题不当成 0 分，一题都没有分数就没有总分。「未解析」是教师要
    处理的事，对考生说成未出分。
    """
    snapshot = score_stats.load(session, contest_id, settings, player_id=player_id)
    problems = []
    for column in snapshot.columns:
        cell = snapshot.cells.get((player_id, column.ident))
        state = cell.state if cell is not None else score_stats.MISSING
        problems.append({
            "problem": column.ident,
            "title": column.title,
            "state": score_stats.PENDING if state == score_stats.UNPARSED else state,
            "score": cell.score if cell is not None else None,
            "max_score": (cell.max_score if cell is not None else None) or column.full_score,
        })
    scored = [row["score"] for row in problems if row["state"] == score_stats.SCORED]
    full = [row["max_score"] for row in problems]
    return {
        "total": sum(scored) if scored else None,
        "full_score": sum(full) if full and all(full) else None,
        "problems": problems,
    }
