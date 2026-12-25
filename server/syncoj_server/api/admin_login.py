"""管理端登录的另外几种方式与设备管理（§6.3）。

* 加密后的登录：口令、记住的设备、本机登录链接共用一个入口，密文见 ``services/login_seal.py``
* 记住的设备：列出、移除
* 改密码：从服务端电脑上登录进来的不用输旧密码，忘了也能改

明文口令的 ``POST /login`` 在 ``admin.py``，留给脚本用；网页只走这里。
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import ValidationError
from sqlalchemy import delete, func, select, update

from ..context import AppContext
from ..errors import ApiError
from ..models import Admin, AdminDevice, AdminSession, EventLog, LoginTicket, iso_utc, utcnow
from ..schemas import (
    DeviceOut,
    LoginKeyOut,
    LoginResponse,
    Page,
    PasswordChange,
    SealedLogin,
    SealedRequest,
    SimpleAck,
)
from ..security import hash_password, hash_token, verify_password
from ..services.login_seal import SealError, SealKeyExpired
from ..services.ratelimit import RateLimitExceeded
from .admin import (
    AdminIdentity,
    check_login_rate,
    check_password,
    forget_devices,
    open_session,
    require_admin,
)
from .deps import PageParams, get_ctx

__all__ = ["router"]

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

_BROWSERS = (("Edg", "Edge"), ("OPR/", "Opera"), ("Firefox", "Firefox"), ("Chrome", "Chrome"), ("Safari", "Safari"))
_SYSTEMS = (("Windows", "Windows"), ("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"),
            ("Mac OS", "macOS"), ("Linux", "Linux"))


def _device_label(user_agent: Optional[str]) -> str:
    """``Chrome · Windows``：给人认设备用，认不出就写「浏览器」。"""
    text = user_agent or ""
    names = [next((name for mark, name in table if mark in text), "") for table in (_BROWSERS, _SYSTEMS)]
    return " · ".join(name for name in names if name) or "浏览器"


def _client_ip(request: Request) -> Optional[str]:
    return request.client.host if request.client else None


def _open(ctx: AppContext, request: Request, payload: SealedRequest, model):
    """解密并按 ``model`` 校验。"""
    try:
        # 解一次要做一个 2048 位大数乘方（约 3 ms），不登录就能触发：与 whoami 一样按 IP 限速
        ctx.whoami_limiter.check("login:%s" % _client_ip(request), time.monotonic())
    except RateLimitExceeded as exc:
        raise ApiError(429, "rate_limited", details={"retry_after": exc.retry_after})
    try:
        return model(**ctx.login_sealer.open(payload.key_id, payload.public, payload.sealed))
    except SealKeyExpired:
        raise ApiError(409, "login_key_expired")
    except ValidationError as exc:
        # 只回字段名：pydantic 的原文里带着输入值，也就是口令
        fields = sorted({str(error["loc"][0]) for error in exc.errors() if error["loc"]})
        raise ApiError(422, "validation_error", details={"fields": fields})
    except (SealError, TypeError):
        raise ApiError(400, "bad_request", "登录请求没有通过校验，请刷新页面重试")


@router.get("/login/key", response_model=LoginKeyOut)
def login_key(ctx: AppContext = Depends(get_ctx)) -> LoginKeyOut:
    """加密登录用的服务端临时公钥。"""
    return LoginKeyOut(**ctx.login_sealer.offer())


@router.post("/login/sealed", response_model=LoginResponse)
def sealed_login(
    payload: SealedRequest, request: Request, ctx: AppContext = Depends(get_ctx)
) -> LoginResponse:
    """加密后的登录：用户名 + 口令、记住的设备，或服务端电脑上生成的一次性链接。"""
    body = _open(ctx, request, payload, SealedLogin)
    now = utcnow()
    ip = _client_ip(request)
    if body.ticket is None and body.device_token is None:
        # 只有口令猜得出来，另两种是 256 位随机串
        check_login_rate(ctx, ip)

    with ctx.db.session() as session:
        device = None
        if body.ticket is not None:
            via = "local"
            # 先删再用：DELETE 的行数决定谁用掉了它，两个请求同时来也只有一个成
            ticket_hash = hash_token(body.ticket)
            ticket = session.execute(
                select(LoginTicket.admin_id, LoginTicket.expires_at)
                .where(LoginTicket.token_hash == ticket_hash)
            ).first()
            spent = session.execute(
                delete(LoginTicket).where(LoginTicket.token_hash == ticket_hash)
            ).rowcount
            admin = session.get(Admin, ticket.admin_id) if ticket and spent else None
            if admin is None or not admin.is_active or ticket.expires_at < now:
                raise ApiError(401, "login_ticket_invalid")
            session.add(EventLog(
                level="info", category="admin_login_local",
                message="用服务端本机生成的链接登录了 %s（来自 %s）" % (admin.username, ip or "未知地址"),
            ))
        elif body.device_token is not None:
            via = "device"
            device = session.execute(
                select(AdminDevice).where(AdminDevice.token_hash == hash_token(body.device_token))
            ).scalar_one_or_none()
            admin = session.get(Admin, device.admin_id) if device else None
            if admin is None or not admin.is_active or device.expires_at < now:
                raise ApiError(401, "device_login_expired")
            device.last_used_at = now
            device.last_ip = ip
            device.expires_at = now + timedelta(seconds=ctx.settings.admin_device_ttl_seconds)
        else:
            via = "password"
            admin = check_password(session, body.username or "", body.password or "")
            if body.remember_token is not None:
                session.execute(delete(AdminDevice).where(AdminDevice.expires_at < now))
                device = AdminDevice(
                    admin_id=admin.id,
                    token_hash=hash_token(body.remember_token),
                    label=_device_label(request.headers.get("user-agent")),
                    created_at=now,
                    last_used_at=now,
                    last_ip=ip,
                    expires_at=now + timedelta(seconds=ctx.settings.admin_device_ttl_seconds),
                )
                session.add(device)
                session.flush()
                session.add(EventLog(
                    level="info", category="admin_device",
                    message="%s 记住了一台设备：%s（%s）" % (admin.username, device.label, ip or "未知地址"),
                ))
        return open_session(ctx, session, admin, via=via, device_id=device.id if device else None)


@router.get("/devices", response_model=Page[DeviceOut])
def list_devices(
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[DeviceOut]:
    """记住的设备，最近用过的在前。"""
    mine = (AdminDevice.admin_id == admin.id, AdminDevice.expires_at >= utcnow())
    with ctx.db.session() as session:
        total = session.execute(select(func.count(AdminDevice.id)).where(*mine)).scalar_one()
        rows = session.execute(
            select(AdminDevice).where(*mine)
            .order_by(AdminDevice.last_used_at.desc(), AdminDevice.id.desc())
            .limit(page.limit).offset(page.offset)
        ).scalars()
        items = [
            DeviceOut(
                id=row.id,
                label=row.label,
                last_ip=row.last_ip,
                last_used_at=iso_utc(row.last_used_at),
                expires_at=iso_utc(row.expires_at),
                current=row.id == admin.device_id,
            )
            for row in rows
        ]
    return Page[DeviceOut](items=items, total=total, limit=page.limit, offset=page.offset)


@router.delete("/devices/{device_id}", response_model=SimpleAck)
def remove_device(
    device_id: int, ctx: AppContext = Depends(get_ctx), admin: AdminIdentity = Depends(require_admin)
) -> SimpleAck:
    """移除一台记住的设备：它立即退出登录，下次要输密码。"""
    with ctx.db.session() as session:
        device = session.get(AdminDevice, device_id)
        if device is None or device.admin_id != admin.id:
            raise ApiError(404, "not_found", "这台设备已经移除")
        label = device.label
        forget_devices(session, AdminDevice.id == device_id)
        session.add(EventLog(
            level="info", category="admin_device",
            message="%s 移除了记住的设备：%s" % (admin.username, label),
        ))
    return SimpleAck(ok=True, detail="已移除 %s" % label)


@router.post("/password", response_model=SimpleAck)
def change_password(
    payload: SealedRequest,
    request: Request,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """改自己的密码。从服务端电脑上登录进来的不用旧密码。"""
    body = _open(ctx, request, payload, PasswordChange)
    needs_current = admin.via != "local"
    if needs_current:
        check_login_rate(ctx, _client_ip(request))
    with ctx.db.session() as session:
        row = session.get(Admin, admin.id)
        if needs_current and not verify_password(body.current_password or "", row.password_hash):
            # 刻意不用 401：前端把 401 当成会话失效
            raise ApiError(400, "current_password_wrong")
        row.password_hash = hash_password(body.new_password)
        if body.sign_out_others:
            forget_devices(session, AdminDevice.admin_id == admin.id, AdminDevice.id != (admin.device_id or 0))
            session.execute(
                update(AdminSession)
                .where(
                    AdminSession.admin_id == admin.id,
                    AdminSession.id != admin.session_id,
                    AdminSession.revoked_at.is_(None),
                )
                .values(revoked_at=utcnow())
            )
        session.add(EventLog(
            level="warning", category="admin_password_change",
            message="%s 修改了登录密码%s" % (
                admin.username, "，并退出了其他设备" if body.sign_out_others else ""),
        ))
    return SimpleAck(ok=True, detail="密码已修改")
