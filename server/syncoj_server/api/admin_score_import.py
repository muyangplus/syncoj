"""管理端：导入其他评测系统的成绩表（§4.19）。读表与认列在 ``services/score_import.py``。"""

from __future__ import annotations

import logging
from typing import Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, File, Form, UploadFile
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select

from ..context import AppContext
from ..errors import ApiError
from ..models import Contest, EventLog, JudgeRun, Player, Problem, utcnow
from ..schemas import (
    ScoreImportColumn,
    ScoreImportMapping,
    ScoreImportOut,
    ScoreImportPreviewOut,
    ScoreImportProblem,
    ScoreImportUnreadable,
)
from ..services import score_import
from ..services.builtin_judge import result_path, write_result
from ..services.judge import SCAN_LOCK, scan_contest_results
from .admin import AdminIdentity, _iso, require_admin
from .admin_scores import scores_state
from .deps import get_ctx

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

_MAPPINGS = TypeAdapter(List[ScoreImportMapping])
#: 回执里最多列多少个读不出的格子
MAX_LISTED = 200


def _load(session, contest_id: int) -> Tuple[Contest, List[Player], List[Problem]]:
    contest = session.get(Contest, contest_id)
    if contest is None:
        raise ApiError(404, "not_found", "场次不存在")
    if contest.is_archived:
        raise ApiError(409, "contest_archived", "场次已归档，取消归档后再导入成绩")
    players = list(session.execute(select(Player).where(Player.contest_id == contest_id)).scalars())
    problems = list(session.execute(
        select(Problem).where(Problem.contest_id == contest_id).order_by(Problem.order_index, Problem.ident)
    ).scalars())
    return contest, players, problems


def _analyze(file: UploadFile, players, problems, key_column: Optional[int]):
    payload = file.file.read(score_import.MAX_TABLE_BYTES + 1)
    if len(payload) > score_import.MAX_TABLE_BYTES:
        raise ApiError(413, "payload_too_large",
                       "成绩表超过 %d MiB" % (score_import.MAX_TABLE_BYTES // 1024 // 1024))
    try:
        kind, tables = score_import.read_tables(payload)
        return kind, score_import.analyze(
            tables,
            [(player.id, player.player_no, player.name) for player in players],
            [(problem.ident, problem.title) for problem in problems],
            key_column,
        )
    except score_import.ScoreTableError as exc:
        raise ApiError(400, "score_table_invalid", str(exc))


@router.post("/contests/{contest_id}/scores/import/preview", response_model=ScoreImportPreviewOut)
def preview_score_import(
    contest_id: int,
    file: UploadFile = File(...),
    key_column: Optional[int] = Form(None, description="哪一列是考号；不传 = 自动认"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ScoreImportPreviewOut:
    """读一份成绩表：认出考号列、每列像哪道题、哪些人和哪些格子对不上。只读，不写成绩。"""
    with ctx.db.session() as session:
        _, players, problems = _load(session, contest_id)
        kind, found = _analyze(file, players, problems, key_column)
        counts: Dict[str, Dict[str, int]] = {}
        for problem, status, count in session.execute(
            select(JudgeRun.problem, JudgeRun.parse_status, func.count())
            .where(JudgeRun.contest_id == contest_id)
            .group_by(JudgeRun.problem, JudgeRun.parse_status)
        ):
            counts.setdefault(problem, {})[status] = count
        return ScoreImportPreviewOut(
            format=kind,
            key_column=found.key_column,
            key_kind=found.key_kind,
            matched=len(found.rows),
            players=len(players),
            unmatched=found.unmatched[:MAX_LISTED],
            duplicated=found.duplicated[:MAX_LISTED],
            columns=[
                ScoreImportColumn(
                    index=column.index, header=column.header, matched=column.matched,
                    readable=column.readable, unreadable=len(column.unreadable),
                    unreadable_samples=column.unreadable[:3], samples=column.samples,
                    highest=column.highest, max_score=column.max_score, problem=column.problem,
                )
                for column in found.columns
            ],
            problems=[
                ScoreImportProblem(
                    ident=row.ident, title=row.title, builtin=row.judge_mode == "builtin",
                    existing=sum(counts.get(row.ident, {}).values()),
                    manual=counts.get(row.ident, {}).get("manual", 0),
                )
                for row in problems
            ],
        )


def _check_mapping(raw: str, found, problems: List[Problem]) -> List[ScoreImportMapping]:
    try:
        mappings = _MAPPINGS.validate_json(raw)
    except ValidationError:
        raise ApiError(400, "score_table_mapping", "列与题目的对应关系格式不对")
    if not mappings:
        raise ApiError(400, "score_table_mapping", "至少选一列对应到题目")
    known = {row.ident: row for row in problems}
    columns = set()
    idents = set()
    for item in mappings:
        if item.column >= len(found.columns) or item.column == found.key_column:
            raise ApiError(400, "score_table_mapping", "表里没有可以当成绩的第 %d 列" % (item.column + 1))
        if item.problem not in known:
            raise ApiError(400, "score_table_mapping", "本场次没有题目 %s" % item.problem)
        if known[item.problem].judge_mode == "builtin":
            raise ApiError(400, "score_table_mapping", "%s 用自带评测出成绩，先在「评测」里改成外部评测器" % item.problem)
        if item.column in columns or item.problem in idents:
            raise ApiError(400, "score_table_mapping", "一列只能对应一道题，一道题也只能选一列")
        columns.add(item.column)
        idents.add(item.problem)
    return mappings


@router.post("/contests/{contest_id}/scores/import", response_model=ScoreImportOut)
def import_scores(
    contest_id: int,
    file: UploadFile = File(...),
    mapping: str = Form(..., description="JSON 数组：[{column, problem, max_score}]"),
    key_column: int = Form(..., description="预览返回的考号列"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ScoreImportOut:
    """按核对过的对应关系把成绩写进 ``judge_result/``，并立即扫描一次。

    已有的成绩被这份表覆盖，手工录入的不会。空格子不写；读不出的格子列在回执里。有分数高于满分时
    400 ``score_table_mapping``，一条都不写。
    """
    with ctx.db.session() as session:
        contest, players, problems = _load(session, contest_id)
        kind, found = _analyze(file, players, problems, key_column)
        mappings = _check_mapping(mapping, found, problems)
        numbers = {player.id: player.player_no for player in players}
        manual = {
            (player_id, problem) for player_id, problem in session.execute(
                select(JudgeRun.player_id, JudgeRun.problem)
                .where(JudgeRun.contest_id == contest_id, JudgeRun.parse_status == "manual")
            )
        }
        slug = contest.slug
        before = scores_state(session, contest_id) if admin.token is not None else {}

    report = ScoreImportOut()
    name = (file.filename or "")[:200]
    now = _iso(utcnow())
    writes = []
    changes = []
    for player_id, row in found.rows:
        for item in mappings:
            text = row[item.column]
            if score_import.is_empty(text):
                report.empty += 1
                continue
            cell = score_import.parse_cell(text)
            if cell is None:
                report.unreadable.append(ScoreImportUnreadable(
                    player_no=numbers[player_id], problem=item.problem, value=text))
                continue
            full = cell.max_score or item.max_score
            if cell.score > full:
                raise ApiError(400, "score_table_mapping", "%s 的 %s 是 %d 分，高于满分 %d" % (
                    numbers[player_id], item.problem, cell.score, full))
            if (player_id, item.problem) in manual:
                report.manual += 1
                continue
            old = before.get((player_id, item.problem))
            changes.append("%s %s：%s → %d" % (
                numbers[player_id], item.problem, "无" if old is None else old, cell.score))
            writes.append((numbers[player_id], item.problem, {
                "judge": "导入：%s" % kind, "score": cell.score, "max_score": full,
                "imported_from": name, "judged_at": now,
            }))

    admin.confirm(
        "导入成绩", contests=[slug], players=sorted({row[0] for row in writes}),
        problems=[item.problem for item in mappings],
        counts={"写入成绩": len(writes), "保留手工录入": report.manual, "读不出": len(report.unreadable)},
        changes=changes,
    )
    try:
        for player_no, problem, document in writes:
            write_result(result_path(ctx, slug, player_no, problem), document)
            report.imported += 1
    finally:
        # 中途写不下去（磁盘满）时，已经写进去的也要收进矩阵
        ctx.judge_dirty_contests.add(contest_id)
    with SCAN_LOCK, ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is not None:
            if scan_contest_results(session, ctx.settings, contest).unsettled:
                # 刚写的文件下一轮再读一遍；已结束的场次平时不扫
                ctx.judge_dirty_contests.add(contest_id)
            session.add(EventLog(
                level="info", category="score_import", contest_id=contest_id,
                message="导入成绩：%s（%s），%s，写入 %d 条" % (
                    name or "未命名", kind, "、".join(item.problem for item in mappings), report.imported),
            ))
    report.unreadable = report.unreadable[:MAX_LISTED]
    return report
