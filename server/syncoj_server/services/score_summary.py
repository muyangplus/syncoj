"""跨场次成绩汇总（§13.4）：按一份名单把多场的总分、名次和变化放在一起。

名单与场次的选手是复制关系（见 ``rosters.py``），之间没有外键，只能按考号对应。考号由每份名单
各自编（ADR-0018），所以**只对应用这份名单的场次**：默认名单是别的名单的场次不收
（:func:`from_other_roster`），没指定默认名单的由教师显式选才算。即便如此，姓名对不上的成绩也
不计入，单独标出来 —— 把别人的分数加进来，教师从总分上看不出来。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import select

from ..models import Contest, ContestStatus, Roster, RosterEntry
from . import score_stats
from .name_match import normalize_name

__all__ = ["MAX_CONTESTS", "default_contests", "from_other_roster", "summarize"]

#: 一次最多汇总几场：每场都要现算一遍
MAX_CONTESTS = 30

SCORED, UNSCORED, ABSENT, MISMATCH = "scored", "unscored", "absent", "name_mismatch"


def default_contests(session, roster_id: int) -> List[Contest]:
    """没指定场次时：默认名单是这一份、已经开过的场次里最近的几场。"""
    rows = session.execute(
        select(Contest).where(
            Contest.default_roster_id == roster_id, Contest.status != ContestStatus.DRAFT
        )
    ).scalars()
    return in_order(rows)[-MAX_CONTESTS:]


def from_other_roster(contest: Contest, roster_id: int) -> bool:
    """这一场明确用的是另一份名单：两边的考号不是一套，对应起来就是猜。"""
    return contest.default_roster_id is not None and contest.default_roster_id != roster_id


def in_order(contests) -> List[Contest]:
    """按开考时间从早到晚；没配开考时间的用建场时间。「变化」按这个顺序比。"""
    return sorted(contests, key=lambda row: (row.starts_at or row.created_at, row.id))


def summarize(session, roster: Roster, contests: Sequence[Contest], settings) -> Dict[str, Any]:
    """算出 ``RosterScoresOut`` 的内容。名次都是**名单内**名次，场次之间才可比。"""
    entries = list(
        session.execute(
            select(RosterEntry).where(RosterEntry.roster_id == roster.id).order_by(RosterEntry.player_no)
        ).scalars()
    )
    cells: Dict[int, List[Dict[str, Any]]] = {entry.id: [] for entry in entries}
    last_rank: Dict[int, int] = {}
    columns = []

    for contest in in_order(contests):
        stats = score_stats.compute(score_stats.load(session, contest.id, settings))
        by_no = {row["player_no"]: row for row in stats["ranking"]}
        mine: Dict[int, Dict[str, Any]] = {}
        for entry in entries:
            row = by_no.get(entry.player_no)
            if row is None:
                state = ABSENT
            elif not _same_name(entry.name, row["player_name"]):
                state = MISMATCH
            else:
                state = UNSCORED if row["total"] is None else SCORED
            mine[entry.id] = {
                "contest_id": contest.id,
                "state": state,
                "total": row["total"] if state == SCORED else None,
                "incomplete": state in (SCORED, UNSCORED) and bool(row["pending"] or row["unparsed"]),
                "other_name": row["player_name"] if state == MISMATCH else None,
                "rank": None,
                "change": None,
            }
        ranks = score_stats.ranks({k: v["total"] for k, v in mine.items() if v["state"] == SCORED})
        for entry_id, cell in mine.items():
            rank = ranks.get(entry_id)
            if rank is not None:
                cell["rank"] = rank
                if entry_id in last_rank:
                    cell["change"] = last_rank[entry_id] - rank
                last_rank[entry_id] = rank
            cells[entry_id].append(cell)
        states = [cell["state"] for cell in mine.values()]
        columns.append({
            "id": contest.id,
            "slug": contest.slug,
            "name": contest.name,
            "starts_at": contest.starts_at,
            "full_score": stats["full_score"],
            "scored": states.count(SCORED),
            "incomplete": sum(1 for cell in mine.values() if cell["incomplete"]),
            "name_mismatch": states.count(MISMATCH),
            "outside": len(set(by_no) - {entry.player_no for entry in entries}),
        })

    totals = {}
    for entry in entries:
        values = [cell["total"] for cell in cells[entry.id] if cell["state"] == SCORED]
        if values:
            totals[entry.id] = sum(values)
    rank = score_stats.ranks(totals)
    rows = [
        {
            "entry_id": entry.id,
            "player_no": entry.player_no,
            "player_name": entry.name,
            "group": (entry.group_name or "").strip(),
            "total": totals.get(entry.id),
            "rank": rank.get(entry.id),
            "scored": sum(1 for cell in cells[entry.id] if cell["state"] == SCORED),
            "cells": cells[entry.id],
        }
        for entry in entries
    ]
    rows.sort(key=lambda row: (row["rank"] is None, row["rank"] or 0, row["player_no"]))
    return {"contests": columns, "rows": rows}


def _same_name(left: Optional[str], right: Optional[str]) -> bool:
    """有一边没填姓名就只看考号。"""
    a, b = normalize_name(left), normalize_name(right)
    return a is None or b is None or a == b
