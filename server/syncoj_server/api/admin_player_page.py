"""管理端：考生页显示什么、能用什么（§5.6）。"""

from __future__ import annotations

import json
from typing import List

from fastapi import APIRouter, Depends

from ..context import AppContext
from ..errors import ApiError
from ..models import EventLog
from ..schemas import PlayerPageSettings
from ..services import player_page
from .admin import AdminIdentity, require_admin
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

_SWITCHES = {"enabled": "考生页", "login": "准考证号登录", "download": "网页下载"}


def _changes(before: player_page.PlayerPage, after: player_page.PlayerPage) -> List[str]:
    lines = [
        "%s：%s" % (label, "开" if getattr(after, key) else "关")
        for key, label in _SWITCHES.items()
        if getattr(before, key) != getattr(after, key)
    ]
    shown = dict(before.sections)
    lines += [
        "%s：%s" % (player_page.SECTION_LABELS[key], "显示" if visible else "不显示")
        for key, visible in after.sections
        if shown[key] != visible
    ]
    order = [key for key, _ in after.sections]
    if order != [key for key, _ in before.sections]:
        lines.append("顺序：" + "、".join(player_page.SECTION_LABELS[key] for key in order))
    return lines


@router.get("/settings/player-page", response_model=PlayerPageSettings)
def get_player_page(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> PlayerPageSettings:
    """考生页的开关、显示哪些内容、按什么顺序。所有场次共用。"""
    with ctx.db.session() as session:
        return PlayerPageSettings(**player_page.load(session).as_dict())


@router.put("/settings/player-page", response_model=PlayerPageSettings)
def save_player_page(
    payload: PlayerPageSettings,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> PlayerPageSettings:
    """整份替换，立即生效；已经打开的考生页刷新后才变。"""
    with ctx.db.session() as session:
        before = player_page.load(session)
        try:
            after = player_page.save(session, payload.model_dump())
        except player_page.PlayerPageError as exc:
            raise ApiError(400, "bad_request", exc.detail)
        changes = _changes(before, after)
        if changes:
            admin.confirm("修改考生页设置", changes=changes, state=before.as_dict())
            session.add(EventLog(
                level="info",
                category="player_page",
                message="修改考生页设置（%s）：%s" % (admin.username, "；".join(changes)),
                meta_json=json.dumps({"by": admin.username, **after.as_dict()}, ensure_ascii=False),
            ))
        return PlayerPageSettings(**after.as_dict())
