"""交题进度：每位选手交了几道、待评测几道、没交几道。选手状态页与座位图（§4.14）共用。"""

from __future__ import annotations

from typing import List, Sequence

from sqlalchemy import select

from ..models import JudgeRun, Player, Problem, SourceFile
from ..schemas import PlayerProgressOut
from . import matching, problem_rules

__all__ = ["progress"]


def progress(ctx, session, contest_id: int, players: Sequence[Player]) -> List[PlayerProgressOut]:
    """只数登记过的题目；与 ``players`` 同序。"""
    declared = list(
        session.execute(
            select(Problem)
            .where(Problem.contest_id == contest_id)
            .order_by(Problem.order_index, Problem.ident)
        ).scalars()
    )
    idents = [row.ident for row in declared]
    player_ids = [player.id for player in players]

    judged = set()
    submitted_pairs = set()
    if player_ids and idents:
        judged = set(
            session.execute(
                select(JudgeRun.player_id, JudgeRun.problem).where(
                    JudgeRun.contest_id == contest_id,
                    JudgeRun.player_id.in_(player_ids),
                    JudgeRun.problem.in_(idents),
                )
            ).all()
        )
        rules = [
            matching.ProblemRule(
                ident=row.ident,
                title=row.title,
                patterns=problem_rules.patterns_for(row, ctx.settings),
            )
            for row in declared
        ]
        # 与成绩矩阵同一口径：只看活着的文件
        for player_id, rel_path in session.execute(
            select(SourceFile.player_id, SourceFile.rel_path).where(
                SourceFile.player_id.in_(player_ids), SourceFile.deleted_at.is_(None)
            )
        ):
            ident = matching.match_problem(rel_path, rules)
            if ident is not None:
                submitted_pairs.add((player_id, ident))

    items: List[PlayerProgressOut] = []
    for player in players:
        done = sum(1 for ident in idents if (player.id, ident) in judged)
        waiting = sum(
            1
            for ident in idents
            if (player.id, ident) not in judged and (player.id, ident) in submitted_pairs
        )
        items.append(
            PlayerProgressOut(
                player_id=player.id,
                player_no=player.player_no,
                submitted=done,
                pending=waiting,
                missing=len(idents) - done - waiting,
                total=len(idents),
            )
        )
    return items
