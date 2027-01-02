"""管理端：代码相似度比对（§13.2）。

列出相似的代码供教师对照查看：只报数字，不下结论，不写进成绩、评测记录或审计日志。
"""

from __future__ import annotations

from typing import Dict, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from ..context import AppContext
from ..errors import ApiError
from ..models import Contest, Player, iso_utc, utcnow
from ..schemas import (
    Page,
    SimilarityFileOut,
    SimilarityIn,
    SimilarityOut,
    SimilarityPairDetailOut,
    SimilarityPairOut,
    SimilarityPlayerOut,
    SimilarityProblemOut,
    SimilaritySkippedOut,
    slice_page,
)
from ..services import contest_time, similarity_jobs
from ..services.code_similarity import matching_lines
from ..services.code_text import decode_or_fail
from .admin import AdminIdentity, require_admin
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _load_contest(session, contest_id: int) -> Contest:
    contest = session.get(Contest, contest_id)
    if contest is None:
        raise ApiError(404, "not_found", "场次不存在")
    return contest


def _players(session, contest_id: int) -> Dict[int, SimilarityPlayerOut]:
    """现在还在名单里的人。比对之后被删掉的选手，连同他的结果一起不再显示。"""
    return {
        row.id: SimilarityPlayerOut(
            player_id=row.id, player_no=row.player_no, player_name=row.name,
            seat=row.seat, group=(row.group_name or "").strip(),
        )
        for row in session.execute(
            select(Player.id, Player.player_no, Player.name, Player.seat, Player.group_name)
            .where(Player.contest_id == contest_id)
        )
    }


def _status(slot, players: Dict[int, SimilarityPlayerOut]) -> SimilarityOut:
    out = SimilarityOut(state=slot.state, started_at=iso_utc(slot.started_at), error=slot.error)
    report = slot.report
    if report is None:
        return out
    out.finished_at = iso_utc(report.finished_at)
    out.problems = [
        SimilarityProblemOut(
            ident=ident, title=title, compared=report.compared.get(ident, 0),
            found=report.found.get(ident, 0),
            listed=sum(1 for pair in report.pairs if pair.problem == ident),
        )
        for ident, title in report.workload.problems
    ]
    out.skipped = [
        SimilaritySkippedOut(player_no=players[player_id].player_no, problem=ident, reason=reason)
        for player_id, ident, reason in report.skipped if player_id in players
    ]
    out.skipped.sort(key=lambda row: (row.reason, row.problem, row.player_no))
    return out


@router.get("/contests/{contest_id}/similarity", response_model=SimilarityOut)
def similarity_status(
    contest_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimilarityOut:
    """比对的进度与概况。结果只在内存里，服务端重启后回到 ``idle``。"""
    with ctx.db.session() as session:
        contest = _load_contest(session, contest_id)
        players = _players(session, contest_id)
        return _status(ctx.similarity.snapshot(contest_id, contest.created_at), players)


@router.post("/contests/{contest_id}/similarity", response_model=SimilarityOut)
def start_similarity(
    contest_id: int,
    payload: SimilarityIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimilarityOut:
    """开始比对本场现在收到的代码，立即返回，在后台的低优先级子进程里算。

    服务端上有**任何**场次正在考时回 409 ``contest_in_progress``，确认后带 ``force`` 再来；
    已经有一场在算时回 409 ``similarity_running``。
    """
    now = utcnow()
    with ctx.db.session() as session:
        contest = _load_contest(session, contest_id)
        if not payload.force:
            busy = [
                # 限定场次的访问令牌看不到别的场次叫什么
                row.name if admin.contest_ids is None or row.id in admin.contest_ids else "其他场次"
                for row in session.execute(select(Contest)).scalars() if contest_time.in_progress(row, now)
            ]
            if busy:
                raise ApiError(
                    409, "contest_in_progress", "有场次正在进行：%s" % "、".join(busy[:3]),
                    details={"contests": busy[:20]},
                )
        workload = similarity_jobs.collect(session, contest_id, ctx.settings)
        created_at = contest.created_at
        players = _players(session, contest_id)
    if not workload.files:
        raise ApiError(400, "validation_error", "没有可以比对的代码")
    if not ctx.similarity.start(contest_id, created_at, workload, ctx.blobs):
        raise ApiError(409, "similarity_running", "另一次比对还没算完，稍后再试")
    return _status(ctx.similarity.snapshot(contest_id, created_at), players)


def _pair_out(pair, players: Dict[int, SimilarityPlayerOut], report) -> SimilarityPairOut:
    sources = report.workload.sources[pair.problem]
    return SimilarityPairOut(
        id=pair.id, problem=pair.problem, similarity=pair.similarity,
        identical=sources[pair.left].sha256 == sources[pair.right].sha256,
        left=players[pair.left], right=players[pair.right],
        left_covered=pair.left_covered, right_covered=pair.right_covered,
    )


@router.get("/contests/{contest_id}/similarity/pairs", response_model=Page[SimilarityPairOut])
def list_similarity_pairs(
    contest_id: int,
    page: PageParams = Depends(),
    problem: Optional[str] = Query(default=None, max_length=64),
    min_similarity: int = Query(default=0, ge=0, le=100, description="相似度下限（百分数）"),
    q: Optional[str] = Query(default=None, max_length=64, description="考号或姓名包含"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[SimilarityPairOut]:
    """相似的代码对，从高到低。还没比对过时是空列表。"""
    with ctx.db.session() as session:
        contest = _load_contest(session, contest_id)
        players = _players(session, contest_id)
        report = ctx.similarity.snapshot(contest_id, contest.created_at).report
    if report is None:
        return slice_page([], page)
    needle = (q or "").strip().lower()

    def wanted(pair) -> bool:
        if pair.left not in players or pair.right not in players:
            return False
        if pair.similarity < min_similarity or (problem and pair.problem != problem):
            return False
        return not needle or any(
            needle in who.player_no.lower() or needle in (who.player_name or "").lower()
            for who in (players[pair.left], players[pair.right])
        )

    found = slice_page([pair for pair in report.pairs if wanted(pair)], page)
    return Page(
        items=[_pair_out(pair, players, report) for pair in found.items],
        total=found.total, limit=found.limit, offset=found.offset,
    )


@router.get("/contests/{contest_id}/similarity/pairs/{pair_id}", response_model=SimilarityPairDetailOut)
def get_similarity_pair(
    contest_id: int,
    pair_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimilarityPairDetailOut:
    """一对代码的全文与相同片段所在的行。给的是**比对时**的那一版，之后选手再改也不变。"""
    with ctx.db.session() as session:
        contest = _load_contest(session, contest_id)
        players = _players(session, contest_id)
        report = ctx.similarity.snapshot(contest_id, contest.created_at).report
    pair = next((p for p in report.pairs if p.id == pair_id), None) if report else None
    if report is None or pair is None or pair.left not in players or pair.right not in players:
        raise ApiError(404, "not_found", "这一对不在最近一次的比对结果里")
    sources = [report.workload.sources[pair.problem][who] for who in (pair.left, pair.right)]
    texts = []
    for source in sources:
        try:
            data = ctx.blobs.path_for(source.sha256).read_bytes()
        except OSError:
            raise ApiError(404, "not_found", "代码已被删除：%s" % source.path)
        texts.append(decode_or_fail(data, source.path))
    lines = matching_lines(
        texts[0], sources[0].suffix, texts[1], sources[1].suffix, set(report.common[pair.problem]),
    )
    left, right = (
        SimilarityFileOut(path=source.path, content=text, lines=marked)
        for source, text, marked in zip(sources, texts, lines)
    )
    return SimilarityPairDetailOut(
        pair=_pair_out(pair, players, report), left_file=left, right_file=right,
    )
