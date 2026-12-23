"""成绩统计与排名（§13.1）：平均分、得分分布、分组对比、名次。

口径只有一条要紧的：**没有分数的格子不进均值**。未交、待评测、未解析各自计数，
绝不当成 0 分 —— 评测刚跑到一半时把"还没评"算成 0，平均分会低得离谱，而教师看不出来。

:func:`load` 从库里取数，其余是纯函数。
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from statistics import mean, median, pstdev
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select

from ..models import JudgeRun, Player, Problem, SourceFile
from . import matching, problem_rules

__all__ = ["BUCKETS", "Cell", "Column", "Person", "Snapshot", "bucket_of", "compute", "load", "ranks"]

#: 得分率分段：0 分与满分单列，中间按 20% 一段。OI 成绩两头多，混进区间里就看不出来了
BUCKETS = ("0", "1–19", "20–39", "40–59", "60–79", "80–99", "满分")

SCORED, PENDING, MISSING, UNPARSED = "scored", "pending", "missing", "unparsed"


@dataclass(frozen=True)
class Column:
    ident: str
    title: Optional[str]
    declared: bool
    #: 还没有任何成绩时的满分（自带评测的数据包总分）；不知道就是 None
    full_score: Optional[int] = None


@dataclass(frozen=True)
class Person:
    id: int
    no: str
    name: Optional[str]
    group: str


@dataclass(frozen=True)
class Cell:
    state: str
    score: Optional[int] = None
    max_score: Optional[int] = None


@dataclass
class Snapshot:
    columns: List[Column]
    people: List[Person]
    #: (player_id, ident) → 格子；不在里面 = 未交
    cells: Dict[Tuple[int, str], Cell]


_MISSING = Cell(MISSING)


def load(session, contest_id: int, settings, player_id: Optional[int] = None) -> Snapshot:
    """取一场的成绩。列与「交没交」的判断和成绩矩阵一致。只取要用的列，不碰 ``raw_json``。

    ``player_id`` 只取这一个人的（考生页用）：没登记的题只有他自己有记录时才成列。
    """
    only = () if player_id is None else (Player.id == player_id,)
    problems = problem_rules.problems_of(session, contest_id)
    rules = problem_rules.rules_of(problems, settings)
    people = [
        Person(id=row.id, no=row.player_no, name=row.name, group=(row.group_name or "").strip())
        for row in session.execute(
            select(Player.id, Player.player_no, Player.name, Player.group_name)
            .where(Player.contest_id == contest_id, *only)
            .order_by(Player.player_no)
        )
    ]

    cells: Dict[Tuple[int, str], Cell] = {}
    for player_id, rel_path in session.execute(
        select(SourceFile.player_id, SourceFile.rel_path)
        .join(Player, SourceFile.player_id == Player.id)
        .where(Player.contest_id == contest_id, SourceFile.deleted_at.is_(None), *only)
    ):
        ident = matching.match_problem(rel_path, rules)
        if ident is not None:
            cells[(player_id, ident)] = Cell(PENDING)

    seen = set()
    for row in session.execute(
        select(JudgeRun.player_id, JudgeRun.problem, JudgeRun.score, JudgeRun.max_score)
        .join(Player, JudgeRun.player_id == Player.id)
        .where(JudgeRun.contest_id == contest_id, *only)
    ):
        seen.add(row.problem)
        # 有记录但没有分数（看不懂的文件、没写分数的结果）一律算未解析，不猜
        cells[(row.player_id, row.problem)] = (
            Cell(UNPARSED) if row.score is None else Cell(SCORED, row.score, row.max_score)
        )

    declared = {row.ident for row in problems}
    columns = [Column(row.ident, row.title, True, _package_score(row)) for row in problems]
    columns += [Column(name, None, False) for name in sorted(seen - declared)]
    return Snapshot(columns=columns, people=people, cells=cells)


def _package_score(row: Problem) -> Optional[int]:
    try:
        value = int(json.loads(row.testdata_info or "{}").get("total_score") or 0)
    except (AttributeError, TypeError, ValueError):
        return None
    return value or None


def bucket_of(score: int, full: Optional[int]) -> Optional[int]:
    """落在 :data:`BUCKETS` 的第几段；不知道满分时没法分段。"""
    if not full or full <= 0:
        return None
    if score <= 0:
        return 0
    if score >= full:
        return len(BUCKETS) - 1
    return min(5, 1 + score * 5 // full)


def _summary(values: Sequence[int]) -> Dict[str, Any]:
    if not values:
        return {"count": 0, "mean": None, "median": None, "highest": None, "lowest": None, "stdev": None}
    return {
        "count": len(values),
        "mean": round(mean(values), 2),
        "median": round(float(median(values)), 2),
        "highest": max(values),
        "lowest": min(values),
        "stdev": round(pstdev(values), 2),
    }


def ranks(totals: Dict[int, int]) -> Dict[int, int]:
    """同分同名次，后面的名次跳过（1、1、3）。"""
    out: Dict[int, int] = {}
    previous, rank = None, 0
    for index, (player_id, total) in enumerate(sorted(totals.items(), key=lambda kv: -kv[1]), 1):
        if total != previous:
            previous, rank = total, index
        out[player_id] = rank
    return out


def compute(snapshot: Snapshot, group: Optional[str] = None) -> Dict[str, Any]:
    """算出 ``ScoreStatsOut`` 的内容。

    ``group`` 只收窄总分、各题与名次表；分组对比永远是全部分组，名次永远是全场名次
    （另给组内名次）。空串 = 没填分组的人，None = 不筛。
    """
    columns, cells = snapshot.columns, snapshot.cells

    full_by_problem = {
        column.ident: max(
            (cells[(p.id, column.ident)].max_score or 0 for p in snapshot.people
             if (p.id, column.ident) in cells),
            default=0,
        ) or column.full_score
        for column in columns
    }
    known = [value for value in full_by_problem.values() if value]
    full_total = sum(known) if known and len(known) == len(columns) else None

    totals: Dict[int, int] = {}
    counts: Dict[int, Dict[str, int]] = {}
    for person in snapshot.people:
        states = defaultdict(int)  # type: Dict[str, int]
        total = 0
        for column in columns:
            cell = cells.get((person.id, column.ident), _MISSING)
            states[cell.state] += 1
            total += cell.score or 0
        counts[person.id] = states
        if states[SCORED]:
            totals[person.id] = total

    by_group: Dict[str, List[Person]] = defaultdict(list)
    for person in snapshot.people:
        by_group[person.group].append(person)
    rank = ranks(totals)
    group_rank: Dict[int, int] = {}
    for members in by_group.values():
        group_rank.update(ranks({p.id: totals[p.id] for p in members if p.id in totals}))

    people = snapshot.people if group is None else by_group.get(group, [])
    total_values = [totals[p.id] for p in people if p.id in totals]

    return {
        "bucket_labels": list(BUCKETS),
        "players": len(people),
        "full_score": full_total,
        "incomplete": sum(1 for p in people if counts[p.id][PENDING] or counts[p.id][UNPARSED]),
        "total": _summary(total_values),
        "total_buckets": _histogram([(value, full_total) for value in total_values]),
        "problems": [
            _problem(column, people, cells, full_by_problem[column.ident]) for column in columns
        ],
        "groups": [
            _group(name, members, columns, cells, totals)
            for name, members in sorted(by_group.items(), key=lambda kv: (kv[0] == "", kv[0]))
        ],
        "ranking": sorted(
            (
                {
                    "player_id": p.id,
                    "player_no": p.no,
                    "player_name": p.name,
                    "group": p.group,
                    "total": totals.get(p.id),
                    "rank": rank.get(p.id),
                    "group_rank": group_rank.get(p.id),
                    "scored": counts[p.id][SCORED],
                    "pending": counts[p.id][PENDING],
                    "unparsed": counts[p.id][UNPARSED],
                    "missing": counts[p.id][MISSING],
                }
                for p in people
            ),
            key=lambda row: (row["rank"] is None, row["rank"] or 0, row["player_no"]),
        ),
    }


def _histogram(pairs: Sequence[Tuple[int, Optional[int]]]) -> List[int]:
    counts = [0] * len(BUCKETS)
    for score, full in pairs:
        index = bucket_of(score, full)
        if index is not None:
            counts[index] += 1
    return counts


def _problem(
    column: Column, people: Sequence[Person], cells: Dict[Tuple[int, str], Cell], full: Optional[int],
) -> Dict[str, Any]:
    mine = [cells.get((p.id, column.ident), _MISSING) for p in people]
    scored = [cell for cell in mine if cell.state == SCORED]
    out = _summary([int(cell.score or 0) for cell in scored])
    out.update(
        ident=column.ident,
        title=column.title,
        declared=column.declared,
        full_score=full,
        # 每格按自己的满分分段：中途改过满分时旧成绩不会被算成"没满"
        buckets=_histogram([(int(cell.score or 0), cell.max_score or full) for cell in scored]),
        pending=sum(1 for cell in mine if cell.state == PENDING),
        unparsed=sum(1 for cell in mine if cell.state == UNPARSED),
        missing=sum(1 for cell in mine if cell.state == MISSING),
    )
    return out


def _group(
    name: str, members: Sequence[Person], columns: Sequence[Column],
    cells: Dict[Tuple[int, str], Cell], totals: Dict[int, int],
) -> Dict[str, Any]:
    out = _summary([totals[p.id] for p in members if p.id in totals])
    means = []
    for column in columns:
        scores = [
            cells[(p.id, column.ident)].score or 0 for p in members
            if cells.get((p.id, column.ident), _MISSING).state == SCORED
        ]
        means.append({"ident": column.ident, "mean": round(mean(scores), 2) if scores else None})
    out.update(name=name, players=len(members), problems=means)
    return out
