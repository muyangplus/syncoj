"""管理端：成绩统计与排名（§13.1）。只读，现算现给，不落库。"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query

from ..context import AppContext
from ..errors import ApiError
from ..models import Contest
from ..schemas import ScoreStatsOut
from ..services import score_stats
from .admin import AdminIdentity, require_admin
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.get("/contests/{contest_id}/scores/stats", response_model=ScoreStatsOut)
def contest_score_stats(
    contest_id: int,
    group: Optional[str] = Query(default=None, max_length=64, description="只看这一组；空串 = 没填分组的选手"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ScoreStatsOut:
    """平均分、得分分布、分组对比与名次。

    没有分数的格子（未交 / 待评测 / 未解析）分别计数，**不当成 0 分**算进均值；一题都没有分数的
    选手没有总分、不排名。
    """
    with ctx.db.session() as session:
        if session.get(Contest, contest_id) is None:
            raise ApiError(404, "not_found", "场次不存在")
        snapshot = score_stats.load(session, contest_id, ctx.settings)
    return ScoreStatsOut(contest_id=contest_id, **score_stats.compute(snapshot, group))
