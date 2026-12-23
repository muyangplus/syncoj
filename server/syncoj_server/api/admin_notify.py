"""管理端：异常通知（§7.9）的设置与测试。"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends

from ..context import AppContext
from ..errors import ApiError
from ..models import EventLog, iso_utc
from ..schemas import NotifySettingsOut, NotifySettingsUpdate, NotifyTestItem, NotifyTestOut
from ..services import notify
from .admin import AdminIdentity, require_admin
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

_LABELS = {
    "wecom_url": "企业微信机器人", "dingtalk_url": "钉钉机器人", "dingtalk_secret": "钉钉加签密钥",
    "disk": "磁盘不足", "backup": "备份失败", "offline": "机器大量掉线", "offline_count": "掉线台数",
}
#: 只记「改了」，不记值
_SECRETS = ("wecom_url", "dingtalk_url", "dingtalk_secret")


def _hint(url: str) -> Optional[str]:
    return "…" + url[-4:] if url else None


def _out(ctx: AppContext, settings: Dict[str, Any]) -> NotifySettingsOut:
    return NotifySettingsOut(
        wecom=_hint(settings["wecom_url"]),
        dingtalk=_hint(settings["dingtalk_url"]),
        dingtalk_signed=bool(settings["dingtalk_secret"]),
        disk=settings["disk"],
        backup=settings["backup"],
        offline=settings["offline"],
        offline_count=settings["offline_count"],
        sent_at=iso_utc(ctx.notifier.sent_at),
        error=ctx.notifier.error,
    )


def _describe(key: str, before: Any, after: Any) -> str:
    if key in _SECRETS:
        return _LABELS[key] + ("已更换" if before and after else "已设置" if after else "已清除")
    if isinstance(after, bool):
        return _LABELS[key] + ("：开" if after else "：关")
    return "%s：%s → %s" % (_LABELS[key], before, after)


@router.get("/settings/notify", response_model=NotifySettingsOut)
def get_notify_settings(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> NotifySettingsOut:
    """异常通知的设置与最近一次发送的结果。机器人地址只回最后几位。"""
    with ctx.db.session() as session:
        return _out(ctx, notify.load_settings(session))


@router.put("/settings/notify", response_model=NotifySettingsOut)
def save_notify_settings(
    payload: NotifySettingsUpdate,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> NotifySettingsOut:
    """改异常通知设置，只改给出的项，立即生效。"""
    with ctx.db.session() as session:
        before = notify.load_settings(session)
        try:
            after = notify.save_settings(session, payload.model_dump())
        except notify.NotifyError as exc:
            raise ApiError(400, "bad_request", exc.detail)
        changed = [key for key in notify.DEFAULTS if before[key] != after[key]]
        if changed:
            session.add(EventLog(
                level="warning",
                category="notify_settings",
                message="修改通知设置（%s）：%s" % (
                    admin.username,
                    "；".join(_describe(key, before[key], after[key]) for key in changed),
                ),
                meta_json=json.dumps({"by": admin.username, "changed": changed}, ensure_ascii=False),
            ))
        return _out(ctx, after)


@router.post("/settings/notify/test", response_model=NotifyTestOut)
def test_notify(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> NotifyTestOut:
    """往每个已配置的机器人发一条测试消息，当场返回结果。"""
    with ctx.db.session() as session:
        settings = notify.load_settings(session)
    if not notify.channels_of(settings):
        raise ApiError(400, "bad_request", "还没有配置机器人")
    return NotifyTestOut(results=[NotifyTestItem(**item) for item in ctx.notifier.test(settings)])
