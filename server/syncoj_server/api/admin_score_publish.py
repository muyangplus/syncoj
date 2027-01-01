"""管理端：公布 / 撤回考生可查的成绩（§13.3），跨场次成绩汇总（§13.4）。"""

from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends, Query

from ..context import AppContext
from ..errors import ApiError
from ..models import Contest, EventLog, Roster, utcnow
from ..schemas import RosterScoresOut, ScorePublicationOut
from ..services import player_page, score_publish, score_stats, score_summary
from .admin import AdminIdentity, _iso, require_admin
from .admin_scores import scores_state
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _load(session, contest_id: int) -> Contest:
    contest = session.get(Contest, contest_id)
    if contest is None:
        raise ApiError(404, "not_found", "场次不存在")
    return contest


def _out(session, ctx: AppContext, contest: Contest) -> ScorePublicationOut:
    now = utcnow()
    stats = score_stats.compute(score_stats.load(session, contest.id, ctx.settings))
    return ScorePublicationOut(
        contest_id=contest.id,
        published_at=_iso(contest.scores_published_at),
        over=score_publish.is_over(session, contest, now),
        has_player_password=bool(contest.player_password_hash),
        player_page_hidden=not player_page.load(session).can_check_scores,
        players=stats["players"],
        scored=stats["total"]["count"],
        incomplete=stats["incomplete"],
    )


@router.get("/contests/{contest_id}/scores/publication", response_model=ScorePublicationOut)
def score_publication(
    contest_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ScorePublicationOut:
    """成绩有没有公布给考生，以及公布前该看一眼的几个数。"""
    with ctx.db.session() as session:
        return _out(session, ctx, _load(session, contest_id))


@router.put("/contests/{contest_id}/scores/publication", response_model=ScorePublicationOut)
def publish_scores(
    contest_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ScorePublicationOut:
    """公布成绩：考生登录考生页后能看到自己的得分。已公布时重复调用不改公布时间。

    还没考完回 409 ``contest_in_progress``（含还有选手在延时），没有强行公布的办法；没设考生页
    密码回 409 ``player_password_required`` —— 考完之后考生只能靠准考证号 + 密码登录。
    """
    with ctx.db.session() as session:
        contest = _load(session, contest_id)
        if contest.is_archived:
            raise ApiError(409, "contest_archived", "场次已归档，取消归档后再公布")
        if not score_publish.is_over(session, contest, utcnow()):
            raise ApiError(409, "contest_in_progress", "场次还没结束，不能公布成绩")
        if not contest.player_password_hash:
            raise ApiError(409, "player_password_required", "先设考生页密码，考生才能登录查看成绩")
        if contest.scores_published_at is None:
            stats = score_stats.compute(score_stats.load(session, contest.id, ctx.settings))
            admin.confirm(
                "向考生公布成绩", contests=[contest.slug],
                counts={"选手": stats["players"], "有成绩": stats["total"]["count"], "成绩不全": stats["incomplete"]},
                state=list(scores_state(session, contest.id).items()),
            )
            contest.scores_published_at = utcnow()
            session.add(EventLog(
                level="info", category="score_publish", contest_id=contest.id, message="向考生公布成绩",
            ))
            session.flush()
        return _out(session, ctx, contest)


@router.delete("/contests/{contest_id}/scores/publication", response_model=ScorePublicationOut)
def withdraw_scores(
    contest_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ScorePublicationOut:
    """撤回公布：考生页立刻不再显示成绩。没公布过时什么也不做。"""
    with ctx.db.session() as session:
        contest = _load(session, contest_id)
        if contest.scores_published_at is not None:
            admin.confirm("撤回公布的成绩", contests=[contest.slug], state=_iso(contest.scores_published_at))
            contest.scores_published_at = None
            session.add(EventLog(
                level="info", category="score_publish", contest_id=contest.id, message="撤回公布的成绩",
            ))
            session.flush()
        return _out(session, ctx, contest)


@router.get("/rosters/{roster_id}/scores", response_model=RosterScoresOut)
def roster_scores(
    roster_id: int,
    contest_id: List[int] = Query(
        default=[], max_length=score_summary.MAX_CONTESTS,
        description="要汇总的场次，可重复；不给 = 默认名单是这一份、已经开过的场次",
    ),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> RosterScoresOut:
    """按名单汇总多场的总分、名次和变化。

    只收用这份名单的场次（或没指定默认名单的）；姓名对不上的不计入。"""
    with ctx.db.session() as session:
        roster = session.get(Roster, roster_id)
        if roster is None:
            raise ApiError(404, "not_found", "名单不存在")
        if contest_id:
            contests = [_load(session, value) for value in dict.fromkeys(contest_id)]
            foreign = [row.name for row in contests if score_summary.from_other_roster(row, roster_id)]
            if foreign:
                raise ApiError(
                    400, "validation_error", "这些场次用的是别的名单，考号对不上：%s" % "、".join(foreign[:5])
                )
        else:
            contests = score_summary.default_contests(session, roster_id)
        body = score_summary.summarize(session, roster, contests, ctx.settings)
        for column in body["contests"]:
            column["starts_at"] = _iso(column["starts_at"])
        return RosterScoresOut(roster_id=roster.id, roster_name=roster.name, **body)
