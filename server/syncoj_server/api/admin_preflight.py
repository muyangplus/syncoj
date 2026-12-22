"""管理端：开考前检查（§4.11）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ..context import AppContext
from ..errors import ApiError
from ..models import Contest
from ..schemas import PreflightOut
from ..services import preflight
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
