"""管理端：对外访问令牌的签发、列出、吊销（docs/reference/integration-api.md），以及工作台启动命令。

令牌自己不能签发、列出或吊销令牌，只能查自己。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends
from sqlalchemy import func, select

from ..context import AppContext
from ..errors import ApiError
from ..models import AccessToken, AccessTokenContest, Contest, EventLog, utcnow
from ..schemas import AccessTokenIn, AccessTokenIssuedOut, AccessTokenOut, AccessTokenSelfOut, Page, WorkbenchSettings
from ..security import hash_token
from ..services import access_tokens, workbench
from ..schemas import page_of
from .admin import AdminIdentity, _iso, require_admin
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _out(token: AccessToken, contest_ids: Optional[List[int]]) -> AccessTokenOut:
    status = "active"
    if token.revoked_at is not None:
        status = "revoked"
    elif token.expires_at is not None and token.expires_at <= utcnow():
        status = "expired"
    return AccessTokenOut(
        id=token.id, name=token.name, status=status, contest_ids=contest_ids,
        permissions=access_tokens.permissions_of(token),
        created_by=token.created_by, created_at=_iso(token.created_at) or "",
        expires_at=_iso(token.expires_at), revoked_at=_iso(token.revoked_at),
        last_used_at=_iso(token.last_used_at), last_used_ip=token.last_used_ip,
        use_count=int(token.use_count or 0),
    )


@router.get("/access-tokens", response_model=Page[AccessTokenOut])
def list_access_tokens(
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[AccessTokenOut]:
    """列出访问令牌，新的在前。令牌明文不在这里（库里没有）。"""
    with ctx.db.session() as session:
        total = session.execute(select(func.count(AccessToken.id))).scalar_one()
        rows = list(session.execute(
            select(AccessToken).order_by(AccessToken.id.desc()).limit(page.limit).offset(page.offset)
        ).scalars())
        scopes: Dict[int, List[int]] = {}
        for token_id, contest_id in session.execute(
            select(AccessTokenContest.token_id, AccessTokenContest.contest_id)
            .where(AccessTokenContest.token_id.in_([row.id for row in rows]))
            .order_by(AccessTokenContest.contest_id)
        ):
            scopes.setdefault(token_id, []).append(contest_id)
        return page_of([_out(row, None if row.all_contests else scopes.get(row.id, [])) for row in rows], total, page)


@router.get("/access-tokens/self", response_model=AccessTokenSelfOut)
def get_own_token(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> AccessTokenSelfOut:
    """令牌查自己的权限、场次范围和到期时间。只给访问令牌用。"""
    if admin.token is None:
        raise ApiError(400, "bad_request", "这个接口要用访问令牌调用")
    with ctx.db.session() as session:
        token = session.get(AccessToken, admin.token.id)
        return AccessTokenSelfOut(
            name=token.name, permissions=access_tokens.permissions_of(token),
            contest_ids=admin.contest_ids, expires_at=_iso(token.expires_at),
        )


@router.post("/access-tokens", response_model=AccessTokenIssuedOut)
def issue_access_token(
    payload: AccessTokenIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> AccessTokenIssuedOut:
    """签发访问令牌。**明文只返回这一次**，库里只有哈希。"""
    name = payload.name.strip()
    if not name:
        raise ApiError(400, "validation_error", "名称不能为空")
    if payload.contest_ids is not None:
        whole = [item for item in payload.permissions if item in access_tokens.ALL_CONTESTS_ONLY]
        if whole:
            raise ApiError(
                400, "validation_error", "「%s」不分场次，只能签发给全部场次" % "」「".join(
                    access_tokens.PERMISSIONS[item] for item in whole),
                {"permissions": whole},
            )
    wanted = None if payload.contest_ids is None else sorted(set(payload.contest_ids))
    raw = access_tokens.new_raw(ctx.settings.token_bytes)
    with ctx.db.session() as session:
        if wanted is not None:
            found = set(session.execute(select(Contest.id).where(Contest.id.in_(wanted))).scalars())
            missing = [item for item in wanted if item not in found]
            if missing:
                raise ApiError(404, "not_found", "场次不存在", details={"contest_ids": missing})
        token = AccessToken(
            name=name, token_hash=hash_token(raw), created_by=admin.username, all_contests=wanted is None,
            permissions=access_tokens.join_permissions(payload.permissions),
            expires_at=utcnow() + timedelta(days=payload.expires_days) if payload.expires_days else None,
        )
        session.add(token)
        session.flush()
        for contest_id in wanted or []:
            session.add(AccessTokenContest(token_id=token.id, contest_id=contest_id))
        session.add(EventLog(
            level="info", category=access_tokens.CATEGORY,
            message="%s 签发访问令牌 #%d「%s」（权限：%s；场次：%s；有效期：%s）" % (
                admin.username, token.id, name,
                "、".join(access_tokens.PERMISSIONS[item] for item in access_tokens.permissions_of(token)),
                "全部" if wanted is None else "、".join("#%d" % item for item in wanted),
                "%d 天" % payload.expires_days if payload.expires_days else "不限"),
        ))
        return AccessTokenIssuedOut(**_out(token, wanted).model_dump(), token=raw)


@router.post("/access-tokens/{token_id}/revoke", response_model=AccessTokenOut)
def revoke_access_token(
    token_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> AccessTokenOut:
    """吊销访问令牌：立即失效，记录留着。重复吊销不报错。"""
    with ctx.db.session() as session:
        token = session.get(AccessToken, token_id)
        if token is None:
            raise ApiError(404, "not_found", "访问令牌不存在")
        if token.revoked_at is None:
            token.revoked_at = utcnow()
            session.add(EventLog(
                level="warning", category=access_tokens.CATEGORY,
                message="%s 吊销访问令牌 #%d「%s」" % (admin.username, token.id, token.name),
            ))
        session.flush()
        return _out(token, access_tokens.contest_ids_of(session, token))


@router.get("/settings/workbench", response_model=WorkbenchSettings)
def get_workbench_settings(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> WorkbenchSettings:
    """「用 OI 工作台出题」里显示的启动命令。"""
    with ctx.db.session() as session:
        return WorkbenchSettings(command=workbench.load(session))


@router.put("/settings/workbench", response_model=WorkbenchSettings)
def update_workbench_settings(
    payload: WorkbenchSettings,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> WorkbenchSettings:
    """改启动命令；留空恢复默认。服务端只显示它，从不执行。"""
    with ctx.db.session() as session:
        before = workbench.load(session)
        try:
            after = workbench.save(session, payload.command)
        except workbench.WorkbenchError as exc:
            raise ApiError(400, "validation_error", str(exc))
        if after != before:
            # 出题人会照着这条命令在自己电脑上运行，改动要查得到是谁
            session.add(EventLog(
                level="warning", category="workbench",
                message="%s 修改 OI 工作台启动命令：%s → %s" % (admin.username, before, after),
            ))
        return WorkbenchSettings(command=after)
