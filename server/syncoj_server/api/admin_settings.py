"""整间机房的设置：运行参数、云控配置、统一注册密钥。"""

from __future__ import annotations

import json
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from ..context import AppContext
from ..errors import ApiError
from ..models import BootstrapKey, EventLog, utcnow
from ..schemas import (
    BootstrapKeyIssuedOut,
    BootstrapKeyIssueIn,
    BootstrapKeyOut,
    MachineConfig,
    Page,
    RuntimeSettingsOut,
    RuntimeSettingsUpdate,
    SimpleAck,
    page_of,
)
from ..security import hash_bootstrap_key, new_bootstrap_key
from ..services import machine_config, runtime_settings
from .admin import AdminIdentity, _count, _iso, require_admin
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


# --------------------------------------------------------------------------- #
# 运行参数（心跳节奏与离线判定）
# --------------------------------------------------------------------------- #


@router.get("/settings/runtime", response_model=RuntimeSettingsOut)
def get_runtime_settings(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> RuntimeSettingsOut:
    """当前生效的运行参数。

    这三项决定"机器多久心跳一次"与"多久没心跳算离线"，都是**整间机房**的节奏，
    所以界面要能一眼看到当前值 —— 否则教师只能靠列表上的刷新间隔去猜。
    """
    with ctx.db.session() as session:
        return RuntimeSettingsOut(**runtime_settings.load(session).as_dict())


@router.put("/settings/runtime", response_model=RuntimeSettingsOut)
def update_runtime_settings(
    payload: RuntimeSettingsUpdate,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> RuntimeSettingsOut:
    """改运行参数。**改完立即生效，不用重启。**

    心跳处理与离线判定每次都现读这三项（``services/runtime_settings.py`` 的
    ``load``），所以下一轮心跳就按新节奏走；下发给 Agent 的策略本来每轮都带，
    机器那边也跟着换。

    改一行配置会改变整间机房的节奏，所以**记一条审计**（谁、把哪一项从多少改成
    多少）—— 事后看到"心跳突然变密了"时，这是唯一能回答"谁动的"的东西。
    """
    changes = payload.model_dump(exclude_none=True)
    with ctx.db.session() as session:
        before = runtime_settings.load(session)
        try:
            after = runtime_settings.save(session, changes)
        except runtime_settings.RuntimeSettingError as exc:
            # 400 而不是 422：请求体本身合法（类型、范围都对），不合格的是
            # **改完之后这一组值**之间的关系 —— 那要看库里当前的另外两项
            raise ApiError(400, "bad_request", exc.detail)

        changed = [
            "%s：%d → %d" % (name, before.as_dict()[name], value)
            for name, value in after.as_dict().items()
            if before.as_dict()[name] != value
        ]
        if changed:
            session.add(
                EventLog(
                    level="warning",
                    category="runtime_settings",
                    message="修改运行参数（%s）：%s" % (admin.username, "；".join(changed)),
                    meta_json=json.dumps(
                        {
                            "by": admin.username,
                            "before": before.as_dict(),
                            "after": after.as_dict(),
                        },
                        ensure_ascii=False,
                    ),
                )
            )
        return RuntimeSettingsOut(**after.as_dict())


@router.get("/settings/machine", response_model=MachineConfig)
def get_machine_config(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> MachineConfig:
    """云控配置的当前值；``null`` 的项由每台机器自己的 ``agent.ini`` 决定。"""
    with ctx.db.session() as session:
        return MachineConfig(**machine_config.load(session))


@router.put("/settings/machine", response_model=MachineConfig)
def update_machine_config(
    payload: MachineConfig,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> MachineConfig:
    """改云控配置（整份替换）。机器下一次心跳时生效，不用发版、重装或重启。"""
    with ctx.db.session() as session:
        before = machine_config.load(session)
        try:
            after = machine_config.save(session, payload.model_dump())
        except machine_config.MachineConfigError as exc:
            raise ApiError(400, "bad_request", exc.detail)
        changed = [key for key in machine_config.KEYS if before.get(key) != after.get(key)]
        if changed:
            admin.confirm("修改云控配置", changes=[
                "%s：%s → %s" % (key, *(
                    "机器自己的" if values.get(key) is None else json.dumps(values[key], ensure_ascii=False)
                    for values in (before, after)
                )) for key in changed
            ])
            session.add(
                EventLog(
                    level="warning",
                    category="machine_config",
                    message="修改云控配置（%s）：%s" % (
                        admin.username,
                        "；".join(
                            "%s：%s → %s" % (
                                key,
                                *(
                                    "（机器自己的）" if values.get(key) is None
                                    else json.dumps(values[key], ensure_ascii=False)
                                    for values in (before, after)
                                ),
                            )
                            for key in changed
                        ),
                    ),
                    meta_json=json.dumps(
                        {"by": admin.username, "before": before, "after": after}, ensure_ascii=False
                    ),
                )
            )
        return MachineConfig(**after)


# --------------------------------------------------------------------------- #
# 统一注册密钥
# --------------------------------------------------------------------------- #


def _bootstrap_key_out(key: BootstrapKey) -> BootstrapKeyOut:
    return BootstrapKeyOut(
        id=key.id,
        label=key.label,
        note=key.note,
        created_at=_iso(key.created_at) or "",
        expires_at=_iso(key.expires_at),
        revoked_at=_iso(key.revoked_at),
        last_used_at=_iso(key.last_used_at),
        use_count=int(key.use_count or 0),
    )


@router.get("/bootstrap-keys", response_model=Page[BootstrapKeyOut])
def list_bootstrap_keys(
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[BootstrapKeyOut]:
    with ctx.db.session() as session:
        total = _count(session, BootstrapKey)
        rows = list(
            session.execute(
                select(BootstrapKey)
                .order_by(BootstrapKey.id)
                .limit(page.limit)
                .offset(page.offset)
            ).scalars()
        )
        return page_of([_bootstrap_key_out(row) for row in rows], total, page)


@router.post("/bootstrap-keys", response_model=BootstrapKeyIssuedOut)
def issue_bootstrap_key(
    payload: BootstrapKeyIssueIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> BootstrapKeyIssuedOut:
    """签发一把统一密钥。**明文只返回这一次**，库里只有哈希。"""
    raw = new_bootstrap_key(ctx.settings.bootstrap_key_bytes)
    expires_at = (
        utcnow() + timedelta(days=payload.expires_days) if payload.expires_days else None
    )
    with ctx.db.session() as session:
        key = BootstrapKey(
            key_hash=hash_bootstrap_key(raw),
            label=payload.label or "",
            note=payload.note,
            expires_at=expires_at,
        )
        session.add(key)
        session.flush()
        session.add(
            EventLog(
                level="info",
                category="bootstrap_key",
                message="签发统一注册密钥 #%d（%s）" % (key.id, key.label or "无用途备注"),
            )
        )
        return BootstrapKeyIssuedOut(**_bootstrap_key_out(key).model_dump(), key=raw)


@router.post("/bootstrap-keys/{key_id}/revoke", response_model=BootstrapKeyOut)
def revoke_bootstrap_key(
    key_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> BootstrapKeyOut:
    """吊销一把统一密钥。

    **已经注册好的机器不受影响** —— 它们手里是各自的 token，不是这把密钥。
    吊销只挡住"以后还想拿它注册"的机器。
    """
    with ctx.db.session() as session:
        key = session.get(BootstrapKey, key_id)
        if key is None:
            raise HTTPException(status_code=404, detail="密钥不存在")
        if key.revoked_at is None:
            key.revoked_at = utcnow()
            session.add(
                EventLog(
                    level="warning",
                    category="bootstrap_key",
                    message="吊销统一注册密钥 #%d（%s）" % (key.id, key.label or "无用途备注"),
                )
            )
        session.flush()
        return _bootstrap_key_out(key)


@router.delete("/bootstrap-keys/{key_id}", response_model=SimpleAck)
def delete_bootstrap_key(
    key_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """彻底删掉一把统一密钥（不是吊销）。

    「吊销」和「删除」的区别值得说清楚，否则教师只会看到两个长得很像的按钮：

    * **吊销**：留痕。``use_count`` / ``last_used_at`` 还在，能回答"这把钥匙
      到底被用过多少次"。密钥泄漏时的第一反应应该是吊销。
    * **删除**：抹掉记录。只在"签错了、一次都没用过"时才合适。

    没被用过、也没被吊销的密钥才允许删除 —— 一把用过的钥匙不能因为记录被删
    就当它没存在过。
    """
    with ctx.db.session() as session:
        key = session.get(BootstrapKey, key_id)
        if key is None:
            return SimpleAck(ok=True, detail="密钥不存在")
        if int(key.use_count or 0) > 0:
            raise HTTPException(
                status_code=409,
                detail="这把密钥已经被用过 %d 次，不能删除 —— 请改用「吊销」以保留记录"
                % int(key.use_count or 0),
            )
        label = key.label or "#%d" % key.id
        session.delete(key)
        session.add(
            EventLog(
                level="info",
                category="bootstrap_key",
                message="删除未使用的统一注册密钥 %s" % label,
            )
        )
    return SimpleAck(ok=True, detail="已删除统一密钥 %s" % label)
