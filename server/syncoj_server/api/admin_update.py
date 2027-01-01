"""服务端更新：检查、设置、安装（§7.6）。"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends

from .. import __version__
from ..context import AppContext
from ..errors import ApiError
from ..models import EventLog, iso_utc
from ..schemas import (
    ChangelogEntryOut,
    ChangelogOut,
    SelfUpdateInstallIn,
    SelfUpdateOut,
    SelfUpdateSettings,
    SupportInfoOut,
    UpdateMirrorOut,
)
from ..services import self_update
from ..services.support_info import support_info
from .admin import AdminIdentity, require_admin
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _hide_userinfo(url: str) -> str:
    """代理地址里可能带账号密码：给访问令牌看的那份抹掉。"""
    head, at, host = url.rpartition("@")
    return "%s***@%s" % (head[:head.find("://") + 3] if "://" in head else "", host) if at else url


def _status(ctx: AppContext, admin: AdminIdentity) -> SelfUpdateOut:
    updater = ctx.updater
    with ctx.db.session() as session:
        settings = self_update.load_settings(session)
        busy = self_update.busy_reason(session)
        waiting = self_update.auto_blocker(session, settings) if settings["mode"] != "off" else None
    if admin.token is not None:
        settings = dict(settings, proxy_url=_hide_userinfo(settings["proxy_url"] or ""))
    latest = updater.available()
    return SelfUpdateOut(
        settings=SelfUpdateSettings(**settings),
        mirrors=[UpdateMirrorOut(**mirror) for mirror in updater.routes.mirrors()],
        current_version=__version__,
        latest_version=latest.version if latest else None,
        release_url=latest.page_url if latest else None,
        published_at=latest.published_at if latest else None,
        checked_at=iso_utc(updater.checked_at) if updater.checked_at else None,
        phase=updater.phase,
        downloaded=latest is not None and updater.ready == latest.version,
        download_host=updater.route,
        downloaded_bytes=updater.downloaded,
        total_bytes=updater.total,
        error=updater.error,
        install_blocker=updater.install_blocker(ctx),
        busy_reason=busy,
        auto_waiting=waiting,
        last_result=updater.last_result(),
    )


@router.get("/update", response_model=SelfUpdateOut)
def get_update(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SelfUpdateOut:
    """当前版本、上次检查的结果与更新设置。不联网。"""
    return _status(ctx, admin)


@router.get("/update/changelog", response_model=ChangelogOut)
def get_changelog(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ChangelogOut:
    """逐版本的更新内容（Markdown）。不联网：新版本的那部分是上次检查带回来的。"""
    latest = ctx.updater.available()
    return ChangelogOut(entries=[
        ChangelogEntryOut(
            version=entry.version, notes=entry.notes, published_at=entry.published_at, installed=installed
        )
        for installed, entries in (
            (False, latest.changelog if latest else ()),
            (True, self_update.bundled_changelog()),
        )
        for entry in entries
    ])


@router.get("/support-info", response_model=SupportInfoOut)
def get_support_info(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SupportInfoOut:
    """报问题用的诊断信息：版本、环境、设置与计数，不含人名、场次名与地址。"""
    return SupportInfoOut(text=support_info(ctx))


@router.put("/settings/update", response_model=SelfUpdateOut)
def save_update_settings(
    payload: SelfUpdateSettings,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SelfUpdateOut:
    """改更新设置（整份替换），立即生效。"""
    with ctx.db.session() as session:
        before = self_update.load_settings(session)
        try:
            after = self_update.save_settings(session, payload.model_dump())
        except self_update.UpdateError as exc:
            raise ApiError(400, "bad_request", exc.detail)
        changed = [key for key in self_update.DEFAULTS if before[key] != after[key]]
        if changed:
            # 代理地址里可能带账号密码，审计只记"改过"
            session.add(EventLog(
                level="warning",
                category="self_update_settings",
                message="修改更新设置（%s）：%s" % (
                    admin.username,
                    "；".join(
                        "proxy_url 已修改" if key == "proxy_url"
                        else "%s：%s → %s" % (key, before[key], after[key])
                        for key in changed
                    ),
                ),
                meta_json=json.dumps({"by": admin.username, "changed": changed}, ensure_ascii=False),
            ))
    if "source" in changed or "channel" in changed:
        ctx.updater.forget()
    return _status(ctx, admin)


@router.post("/update/check", response_model=SelfUpdateOut)
def check_update(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SelfUpdateOut:
    """立即问一次更新来源（自动检查关着时也可以）。失败原因在 ``error`` 里。"""
    with ctx.db.session() as session:
        settings = self_update.load_settings(session)
    ctx.updater.check(settings)
    return _status(ctx, admin)


@router.post("/update/install", response_model=SelfUpdateOut)
def install_update(
    payload: SelfUpdateInstallIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SelfUpdateOut:
    """下载并安装新版本，随后服务端重启。进度看 ``GET /update`` 的 ``phase``。"""
    latest = ctx.updater.available()
    if latest is not None and latest.version != payload.version:
        raise ApiError(409, "version_mismatch", "最新版本已经是 %s，请刷新后再装" % latest.version)
    with ctx.db.session() as session:
        settings = self_update.load_settings(session)
        busy = self_update.busy_reason(session)
    if busy and not payload.force:
        raise ApiError(409, "contest_in_progress", "%s，更新会重启服务端" % busy)
    try:
        started = ctx.updater.install(ctx, settings, admin.username)
    except self_update.UpdateError as exc:
        raise ApiError(409, "conflict", exc.detail)
    if not started:
        raise ApiError(409, "conflict", "正在检查或安装更新")
    return _status(ctx, admin)
