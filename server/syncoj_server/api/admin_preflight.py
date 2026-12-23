"""管理端：开考前检查（§4.13）与座位图（§4.15）。两者都只读、现算。"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ..context import AppContext
from ..errors import ApiError
from ..models import Contest
from ..schemas import PreflightOut, SeatMapOut
from ..services import preflight, seat_map
from .admin import AdminIdentity, require_admin
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.get("/contests/{contest_id}/preflight", response_model=PreflightOut)
def contest_preflight(
    contest_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> PreflightOut:
    """开考前检查：只列有问题的机器、没有机器的选手和缺数据包的题。只读。"""
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise ApiError(404, "not_found", "场次不存在")
        return preflight.report(ctx, session, contest)


@router.get("/contests/{contest_id}/seats", response_model=SeatMapOut)
def contest_seats(
    contest_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SeatMapOut:
    """座位图：全场选手的座位（拆成考场 / 排 / 座）与机器状态。只读。"""
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise ApiError(404, "not_found", "场次不存在")
        return seat_map.report(ctx, session, contest)
