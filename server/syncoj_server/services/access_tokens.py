"""对外访问令牌：给出题工作台这类外部程序用（docs/reference/integration-api.md）。

与管理员会话是两种凭据：令牌只认下面 :data:`ACTIONS` 里的几个接口，管理端其余接口一律 403。
放行靠接口自己声明（``api/admin.py`` 的 ``integration_access``），新加的管理接口默认不认令牌。
库里只存 SHA-256；每次使用（含被拒的）都写审计日志。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from sqlalchemy import select

from ..errors import ApiError
from ..models import AccessToken, AccessTokenContest, Admin, EventLog, utcnow
from ..security import hash_token, new_token

__all__ = [
    "ACTIONS", "CATEGORY", "INTEGRATION_API_VERSION", "PREFIX", "TokenCaller", "authorize", "contest_ids_of",
    "is_access_token", "new_raw",
]

#: 令牌前缀：一眼认得出是什么（泄漏扫描、日志排查），服务端也据此把它和管理员会话分开
PREFIX = "syncoj_"
#: 对外稳定接口的版本，``/healthz`` 里报
INTEGRATION_API_VERSION = 1
CATEGORY = "access_token"
#: 令牌能做的事 → 审计日志里的说法
ACTIONS = {"list_contests": "列出场次", "import_preview": "预览导入", "import_apply": "确认导入"}


@dataclass(frozen=True)
class TokenCaller:
    id: int
    name: str
    #: 限定的场次；None = 全部
    contest_ids: Optional[List[int]]


def new_raw(nbytes: int = 32) -> str:
    return PREFIX + new_token(nbytes)


def is_access_token(raw: str) -> bool:
    return raw.startswith(PREFIX)


def contest_ids_of(session, token: AccessToken) -> Optional[List[int]]:
    """限定的场次 id；None = 全部。限定的场次都删掉之后是空列表（什么都不能碰），不会变成全部。"""
    if token.all_contests:
        return None
    return sorted(session.execute(
        select(AccessTokenContest.contest_id).where(AccessTokenContest.token_id == token.id)
    ).scalars())


def authorize(ctx, raw: str, action: str, contest_id: Optional[int], client_ip: Optional[str]) -> TokenCaller:
    """验令牌、验场次范围、记一笔使用。不通过抛 :class:`ApiError`。"""
    now = utcnow()
    denied: Optional[ApiError] = None
    with ctx.db.session() as session:
        token = session.execute(
            select(AccessToken).where(AccessToken.token_hash == hash_token(raw))
        ).scalar_one_or_none()
        if token is None:
            # 不认识的串不写审计：谁都能发，会把日志刷满
            raise ApiError(401, "access_token_invalid", headers={"WWW-Authenticate": "Bearer"})
        issuer = session.execute(select(Admin).where(Admin.username == token.created_by)).scalar_one_or_none()
        allowed = contest_ids_of(session, token)
        if token.revoked_at is not None or issuer is None or not issuer.is_active:
            denied = ApiError(401, "access_token_invalid", headers={"WWW-Authenticate": "Bearer"})
        elif token.expires_at is not None and token.expires_at <= now:
            denied = ApiError(401, "access_token_expired", headers={"WWW-Authenticate": "Bearer"})
        elif contest_id is not None and allowed is not None and contest_id not in allowed:
            denied = ApiError(403, "access_token_scope", details={"contest_id": contest_id})
        else:
            token.last_used_at = now
            token.last_used_ip = client_ip
            token.use_count = int(token.use_count or 0) + 1
        session.add(EventLog(
            level="warning" if denied else "info", category=CATEGORY, contest_id=contest_id,
            message="访问令牌 #%d「%s」%s%s（来自 %s）" % (
                token.id, token.name, ACTIONS[action],
                "被拒：%s" % denied.detail if denied else "", client_ip or "未知地址"),
        ))
        caller = TokenCaller(id=token.id, name=token.name, contest_ids=allowed)
    if denied is not None:  # 出了会话再抛：在里面抛会回滚，被拒的那条日志就没了
        raise denied
    return caller
