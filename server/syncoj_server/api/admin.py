"""管理端的公共部分：登录与鉴权、删除确认、时间解析、内容回收，以及登录 / 健康检查接口。

单管理员模型：登录换取不透明会话 token（服务端只存哈希，可按会话吊销）。
其余接口按功能分在同目录的 ``admin_*.py``，路径都在 ``/api/v1/admin`` 下；它们从这里取公共的东西，
**这里不反过来 import 它们**。
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import delete, func, select, update

from ..context import AppContext
from ..errors import ApiError
from ..models import (
    Admin,
    AdminDevice,
    AdminSession,
    AgentRelease,
    Asset,
    Problem,
    ProblemFile,
    SourceFile,
    SourceVersion,
    iso_utc,
    utcnow,
)
from ..schemas import AdminHealthOut, AdminInfo, DiskOut, LoginRequest, LoginResponse, SimpleAck
from ..security import hash_password, hash_token, new_token, verify_password
from ..services import access_tokens, disk
from ..services.confirmations import HEADER as CONFIRM_HEADER
from ..services.confirmations import MAX_LISTED, Confirmations, digest
from ..services.ratelimit import RateLimitExceeded
from .deps import get_ctx

__all__ = ["router", "require_admin", "AdminIdentity"]

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _iso(value) -> Optional[str]:
    """库里的 naive UTC → API 的 ISO-8601。

    实现只有一处：``models.iso_utc``（时间格式与存储约定都写在那个模块的
    docstring 里）。这里留一层薄封装只是因为本文件有几十处调用点。
    """
    return iso_utc(value)


def _parse_iso(value: Optional[str], label: str) -> Optional[datetime]:
    """请求里的 ISO-8601 字符串 → 库里的 naive UTC。

    三种写法都要认：

    * 带 ``Z``（``2026-06-01T01:00:00Z``）—— 我们自己回显用的就是这个形状，
      "把服务端给的值再喂回来"必须成立
    * 带偏移（``2026-06-01T09:00:00+08:00``）—— 浏览器 ``toISOString`` 之外的
      工具会这么发；按它自己声明的时区折算，绝不当地时间硬存
    * 不带时区（``2026-06-01T09:00:00``）—— **当成 UTC**。这是本系统对外的
      时间约定（见 ``docs/reference/api-conventions.md`` 的命名表），不是猜。

    空串与 ``None`` 都是"这一端不限制"。
    """
    raw = (value or "").strip()
    if not raw:
        return None
    text_value = raw[:-1] + "+00:00" if raw[-1] in ("Z", "z") else raw
    try:
        parsed = datetime.fromisoformat(text_value)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="%s 不是合法的时间（例：2026-06-01T09:00:00），请检查格式" % label,
        )
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _require_valid_window(starts_at: Optional[datetime], ends_at: Optional[datetime]) -> None:
    """开考时间必须早于结束时间。

    反过来的窗口**永远不会成立**：整场考试从头到尾都"还没开考"，而到点判定又
    说"已结束"。这种配置一旦存进去，现场只能用"把两个时间都删掉"来救，
    所以宁可在写入时挡下来，并说清楚该怎么改。
    """
    if starts_at is not None and ends_at is not None and starts_at > ends_at:
        raise ApiError(
            400,
            "bad_request",
            "开考时间不能晚于结束时间，否则这场考试永远不会开始。请把结束时间改到开考之后",
            {"starts_at": iso_utc(starts_at), "ends_at": iso_utc(ends_at)},
        )


def require_confirm(actual: Optional[str], given: Optional[str], label: str) -> None:
    """结构性数据（名单/场次/选手/机器/题目）删除前的**服务端**确认。

    为什么校验放在这里而不只是前端弹窗：前端弹窗是给人看的提示，服务端校验
    才是"没经过界面的调用也一样安全"的保证。删除是不可逆的（成绩矩阵连同代码
    一起消失），而"是否确定？"这种弹窗在连续操作里会被手指肌肉记忆点掉 ——
    所以确认内容不是"是否确定"，而是**把名字打一遍**。

    逐字比较（只容忍首尾空格）：差一个字就是差一个字，不做大小写/别名宽容，
    因为宽容的规则在紧张的操作现场只会让人搞不清到底输入什么才算对。
    """
    expected = (actual or "").strip()
    supplied = (given or "").strip()
    if expected and supplied == expected:
        return
    raise ApiError(
        400,
        "name_mismatch",
        "确认不通过：要删的是%s「%s」，请把它原样输一遍再提交。" % (label, actual or ""),
        {"expected": actual, "given": given, "label": label},
    )


@dataclass
class AdminIdentity:
    """谁在操作：登录的管理员，或者一枚访问令牌（docs/reference/integration-api.md）。"""

    id: int
    #: 写进审计日志和“创建人”的称呼。令牌写自己的名称，不冒用签发人
    username: str
    session_id: int = 0
    #: 怎么登录的（``AdminSession.via``）；从哪台记住的设备登录的
    via: Optional[str] = None
    device_id: Optional[int] = None
    #: 用访问令牌调用时的令牌；登录的管理员是 None
    token: Optional[access_tokens.TokenCaller] = None
    _confirmations: Optional[Confirmations] = None
    #: 请求的指纹与带来的确认码：只有要确认的接口才算
    _request: Optional[str] = None
    _confirm_code: Optional[str] = None

    @property
    def contest_ids(self) -> Optional[List[int]]:
        """能碰的场次；None = 全部（登录的管理员恒为 None）。"""
        return self.token.contest_ids if self.token is not None else None

    def require_contest(self, contest_id: int) -> None:
        """请求里另外提到的场次（复制来源、抄题来源）也要在令牌的范围内。"""
        if self.contest_ids is not None and contest_id not in self.contest_ids:
            raise ApiError(403, "access_token_scope", details={"contest_id": contest_id})

    def require_all_contests(self, what: str) -> None:
        if self.contest_ids is not None:
            raise ApiError(403, "access_token_scope", "%s，只有「全部场次」的访问令牌能用" % what)

    def confirm(
        self,
        title: str,
        *,
        contests: Iterable[str] = (),
        players: Iterable[str] = (),
        problems: Iterable[str] = (),
        machines: Iterable[str] = (),
        counts: Optional[Dict[str, int]] = None,
        changes: Iterable[str] = (),
        typed: Optional[str] = None,
        state: Any = None,
    ) -> None:
        """访问令牌的重要操作：没带有效的确认码就抛 409，附上影响范围。登录的管理员不受影响。

        **在提交之前调**，这样抛出去时会话整个回滚；写文件、发命令之类回滚不了的事放在它后面。

        ``players`` 给考号（不给姓名），``counts`` 是“什么 → 多少”，``typed`` 是请求里原样输入的名称。
        列表最多给 :data:`MAX_LISTED` 个，数量照实；``state`` 是会被改动的完整内容，只用来判断
        预演之后有没有变过，不返回。
        """
        if self.token is None:
            return
        if self._confirmations is None or self._request is None:
            raise RuntimeError("这个接口没有在 access_tokens.ACTIONS 里标明要确认")
        full = {
            "contests": list(contests), "players": list(players),
            "problems": list(problems), "machines": list(machines),
        }
        summary: Dict[str, Any] = {"title": title}
        for key, names in full.items():
            if names:
                summary[key] = {"total": len(names), "items": names[:MAX_LISTED]}
        if counts:
            summary["counts"] = counts
        listed = list(changes)
        if listed:
            summary["changes"] = listed[:MAX_LISTED]
            summary["changes_total"] = len(listed)
        if typed is not None:
            summary["confirm_text"] = typed
        self._confirmations.require(
            self.token.id, self._request, self._confirm_code, summary, [full, listed, state]
        )


def _unauthorized(detail: str, code: str = "unauthorized") -> ApiError:
    return ApiError(
        status.HTTP_401_UNAUTHORIZED,
        code,
        detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _token_identity(request: Request, ctx: AppContext, raw: str) -> AdminIdentity:
    """访问令牌：能不能调这个接口、这个场次由 ``access_tokens.authorize`` 判断。"""
    name = request.scope["endpoint"].__name__
    code = (request.headers.get(CONFIRM_HEADER) or "").strip() or None
    caller = access_tokens.authorize(
        ctx, raw, name, request.path_params, request.client.host if request.client else None,
        confirmed=code is not None,
    )
    # 失败时异常处理器据此把结果补进那一行日志（errors.py）
    request.state.token_event_id = caller.event_id
    return AdminIdentity(
        id=0, username="访问令牌「%s」" % caller.name, token=caller,
        _confirmations=ctx.confirmations if access_tokens.ACTIONS[name].confirm else None,
        _confirm_code=code,
    )


def _file_digest(handle) -> str:
    handle.seek(0)
    found = hashlib.sha256()
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        found.update(chunk)
    handle.seek(0)
    return found.hexdigest()


async def _request_digest(request: Request) -> str:
    """请求本身的指纹：方法、路径、查询参数、正文；上传的文件按内容算。"""
    body: Any
    kind = request.headers.get("content-type", "")
    if kind.startswith(("multipart/form-data", "application/x-www-form-urlencoded")):
        # 表单的分隔串每次都不同，不能直接算原始正文
        body = []
        for key, value in (await request.form()).multi_items():
            if isinstance(value, str):
                body.append([key, value])
            else:
                body.append([key, value.filename, await run_in_threadpool(_file_digest, value.file)])
        body.sort(key=str)
    else:
        body = hashlib.sha256(await request.body()).hexdigest()
    return digest([request.method, request.url.path, sorted(request.query_params.multi_items()), body])


def _identify(request: Request, ctx: AppContext = Depends(get_ctx)) -> AdminIdentity:
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith("bearer "):
        raise _unauthorized("缺少 Bearer 凭据")
    raw = header[7:].strip()
    if not raw:
        raise _unauthorized("凭据为空")
    if access_tokens.is_access_token(raw):
        return _token_identity(request, ctx, raw)

    now = utcnow()
    with ctx.db.session() as session:
        row = session.execute(
            select(AdminSession, Admin)
            .join(Admin, AdminSession.admin_id == Admin.id)
            .where(AdminSession.token_hash == hash_token(raw))
        ).first()
        if row is None:
            raise _unauthorized("会话无效")
        admin_session, admin = row
        if admin_session.revoked_at is not None:
            raise _unauthorized("会话已注销")
        if admin_session.expires_at < now:
            # 这一条单独给 ``token_expired`` 而不是笼统的 ``unauthorized``：
            # "过期了" 和 "这个凭据我根本不认识" 对人的含义不同 —— 前者是
            # 该重新登录，后者是有人的 token 被换了/拼错了。
            raise _unauthorized("登录已过期，请重新登录", code="token_expired")
        if not admin.is_active:
            raise _unauthorized("账号已停用")
    # 告诉"对外地址"学习中间件：这个请求是**登录了的教师**发的（见
    # main._remember_public_url —— 只从这种请求的 Host 头学）
    request.state.admin_authenticated = True
    return AdminIdentity(
        id=admin.id, username=admin.username, session_id=admin_session.id,
        via=admin_session.via, device_id=admin_session.device_id,
    )


async def require_admin(request: Request, admin: AdminIdentity = Depends(_identify)) -> AdminIdentity:
    """管理端接口的鉴权：登录的管理员，或者有这项权限的访问令牌（``access_tokens.ACTIONS``）。"""
    if admin._confirmations is not None:
        admin._request = await _request_digest(request)
    return admin


# --------------------------------------------------------------------------- #
# 登录
# --------------------------------------------------------------------------- #


def check_login_rate(ctx: AppContext, client_ip: Optional[str]) -> None:
    """按来源 IP 限速：scrypt 让单次尝试变慢，但不限次数的话局域网里可以一直试下去。"""
    try:
        ctx.login_limiter.check(client_ip or "unknown", time.monotonic())
    except RateLimitExceeded as exc:
        log.warning("管理员登录被限速：ip=%s", client_ip)
        raise ApiError(
            429, "rate_limited", "登录尝试太频繁，请一分钟后再试",
            {"retry_after": exc.retry_after},
        )


def check_password(session, username: str, password: str) -> Admin:
    """校验用户名与口令，不对就抛 401。"""
    admin = session.execute(select(Admin).where(Admin.username == username)).scalar_one_or_none()
    # 无论账号是否存在都跑一次口令校验，避免通过响应时间枚举用户名
    ok = verify_password(password, admin.password_hash if admin else _DUMMY_HASH)
    if admin is None or not ok or not admin.is_active:
        log.warning("管理员登录失败: %s", username)
        raise _unauthorized("用户名或密码错误", code="bad_credentials")
    return admin


def open_session(
    ctx: AppContext, session, admin: Admin, via: str, device_id: Optional[int] = None
) -> LoginResponse:
    """身份已经核实：发一个会话。``via`` 是怎么登录的（``AdminSession.via``）。"""
    now = utcnow()
    raw_token = new_token(ctx.settings.token_bytes)
    expires_at = now + timedelta(seconds=ctx.settings.admin_session_ttl_seconds)
    admin.last_login_at = now
    session.add(
        AdminSession(
            admin_id=admin.id,
            token_hash=hash_token(raw_token),
            created_at=now,
            expires_at=expires_at,
            via=via,
            device_id=device_id,
        )
    )
    return LoginResponse(token=raw_token, username=admin.username, expires_at=_iso(expires_at))


def forget_devices(session, *conditions) -> int:
    """移除设备，并注销从这些设备登录的会话。返回移除了几台。"""
    ids = list(session.execute(select(AdminDevice.id).where(*conditions)).scalars())
    if ids:
        session.execute(
            update(AdminSession)
            .where(AdminSession.device_id.in_(ids), AdminSession.revoked_at.is_(None))
            .values(revoked_at=utcnow(), device_id=None)
        )
        session.execute(delete(AdminDevice).where(AdminDevice.id.in_(ids)))
    return len(ids)


@router.post("/login", response_model=LoginResponse)
def login(
    payload: LoginRequest, request: Request, ctx: AppContext = Depends(get_ctx)
) -> LoginResponse:
    """明文口令登录，给脚本用。网页走 ``/login/sealed``（``admin_login.py``）。"""
    check_login_rate(ctx, request.client.host if request.client else None)
    with ctx.db.session() as session:
        admin = check_password(session, payload.username, payload.password)
        return open_session(ctx, session, admin, via="password")


#: 用户名不存在时用来消耗等量 CPU 的假哈希（口令为 "invalid"）
_DUMMY_HASH = hash_password("invalid")


@router.post("/logout", response_model=SimpleAck)
def logout(
    request: Request,
    ctx: AppContext = Depends(get_ctx),
) -> SimpleAck:
    header = request.headers.get("authorization") or ""
    raw = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if not raw:
        return SimpleAck(ok=True, detail="未提供凭据")
    with ctx.db.session() as session:
        row = session.execute(
            select(AdminSession).where(AdminSession.token_hash == hash_token(raw))
        ).scalar_one_or_none()
        if row is not None:
            row.revoked_at = utcnow()
            if row.device_id is not None:
                # 主动退出就是不想再自动登录：这台设备也不再记住
                forget_devices(session, AdminDevice.id == row.device_id)
    return SimpleAck(ok=True)


@router.get("/me", response_model=AdminInfo)
def me(admin: AdminIdentity = Depends(require_admin)) -> AdminInfo:
    return AdminInfo(
        username=admin.username, is_active=True, needs_current_password=admin.via != "local"
    )


def _first_overlong(*candidates) -> Optional[str]:
    """返回第一个超长的字段说明，都合规就返回 None。

    ``candidates`` 是 ``(值, 上限, 字段名)`` 三元组。抽成一个小函数是因为
    校验逻辑一旦散在三处，早晚会漏掉一处，而漏掉的表现是"数据静默超长"。
    """
    for value, limit, label in candidates:
        if value is not None and len(value) > limit:
            return "%s 超过 %d 字符" % (label, limit)
    return None

#: 内容寻址存储的全部消费者：回收上来的代码、下发的资产、发布的 Agent 包。
#: **只有这一份清单**（第一版按用途各写了一份同名函数，后定义的静默覆盖了先定义的）。
#: 以后再加消费者，改这一处。
_BLOB_REFERENCES = (
    (SourceFile, SourceFile.sha256),
    #: 代码的历史版本（§12.9）：被新内容替换掉的旧版本仍被它引用，不回收
    (SourceVersion, SourceVersion.sha256),
    (Asset, Asset.sha256),
    (AgentRelease, AgentRelease.sha256),
    #: 自带评测的数据包（§12）
    (Problem, Problem.testdata_sha256),
    #: 标程（§12.18）
    (Problem, Problem.std_sha256),
    #: 题面与附件（ADR-0021）
    (ProblemFile, ProblemFile.sha256),
)


def _player_code_hashes(session, player_ids) -> List[str]:
    """一批选手的代码内容指纹：台账当前版本 + 版本历史。删选手 / 删场次时拿去回收。"""
    hashes = set(session.execute(
        select(SourceFile.sha256).where(SourceFile.player_id.in_(player_ids)).distinct()
    ).scalars())
    hashes.update(session.execute(
        select(SourceVersion.sha256).where(SourceVersion.player_id.in_(player_ids)).distinct()
    ).scalars())
    return sorted(hashes)


def _problem_blob_hashes(session, problem_ids) -> List[str]:
    """一批题目引用的全部内容：数据包、标程、题面与附件。删题目 / 删场次时拿去回收。"""
    rows = session.execute(
        select(Problem.testdata_sha256, Problem.std_sha256).where(Problem.id.in_(problem_ids))
    ).all()
    return [sha for row in rows for sha in row if sha] + _problem_file_hashes(session, problem_ids)


def _problem_file_hashes(session, problem_ids) -> List[str]:
    """一批题目的题面与附件的内容指纹：覆盖导入时拿去回收。"""
    return list(session.execute(
        select(ProblemFile.sha256).where(ProblemFile.problem_id.in_(problem_ids)).distinct()
    ).scalars())


def _unreferenced(session, hashes) -> List[str]:
    """在**当前事务**里（删除已 flush）看哪些内容已经没人引用 —— 只用来算回执里的数字。

    真正删文件在提交之后（:func:`_reclaim_blobs`）：曾经在事务里就 unlink，提交一旦
    失败，行回来了、内容却没了，表现是"某个早就归档的文件突然取不到内容"。
    """
    candidates = sorted(set(h for h in hashes if h))
    used = set()
    # 成批查（每批 500，SQLite 参数上限之内）：曾经每个指纹三条 COUNT，一场上万份
    # 内容的清理在写事务里跑几万条查询，期间所有机器的心跳都在等写锁
    for start in range(0, len(candidates), 500):
        chunk = candidates[start:start + 500]
        for _model, column in _BLOB_REFERENCES:
            used.update(session.execute(select(column).where(column.in_(chunk)).distinct()).scalars())
    return [sha for sha in candidates if sha not in used]


def _reclaim_blobs(ctx: AppContext, hashes) -> int:
    """**提交之后**回收没人引用的内容：新开一个会话再查一遍引用，确实没人用才删。

    再查一遍是为了窄化"提交与删除之间有人刚好上传了同一份内容"的窗口（上传先写
    blob、后写台账）。返回实际删掉的份数。
    """
    candidates = sorted(set(h for h in hashes if h))
    if not candidates:
        return 0
    with ctx.db.session() as session:
        unused = _unreferenced(session, candidates)
    freed = 0
    for sha in unused:
        try:
            ctx.blobs.path_for(sha).unlink()
            freed += 1
        except FileNotFoundError:
            pass
        except OSError as exc:  # pragma: no cover
            log.warning("删除 blob %s 失败：%s", sha, exc)
    return freed


def _count(session, model, *conditions) -> int:
    return int(
        session.execute(select(func.count(model.id)).where(*conditions)).scalar_one() or 0
    )


def _bulk_delete(session, model, *conditions) -> int:
    """一条 ``DELETE ... WHERE``，返回删掉的行数。

    只用在**没有 ORM 级联**的表上（事件、台账、成绩、名单条目）：它绕过
    ``session.delete()``，ORM 层的 ``cascade=`` 不会触发；库里的外键级联照常生效。
    调用方在同一事务里没有载入过这些行，所以不同步会话（``synchronize_session=False``）。
    """
    result = session.execute(
        delete(model).where(*conditions).execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)


def _counts_by(session, key_col, id_col, keys: List[Any], *conditions) -> Dict[Any, int]:
    """``{key: 行数}``，只数 ``keys`` 里这几个（列表页的"这一页"）。

    列表接口的统计列一律这样算：先在 SQL 里切出一页，再对这一页的主键做一次
    ``GROUP BY``。对全表分组再在 Python 里挑，翻一页就要扫一遍整张表。
    """
    if not keys:
        return {}
    rows = session.execute(
        select(key_col, func.count(id_col))
        .where(key_col.in_(keys), *conditions)
        .group_by(key_col)
    ).all()
    return {key: int(count) for key, count in rows}


@router.get("/health", response_model=AdminHealthOut)
def health(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> AdminHealthOut:
    """管理端探活（要登录）。

    曾经不鉴权：匿名就能拿到 ``data_root`` 的绝对路径，而且它恒回 200，于是匿名
    请求能借它的 Host 头改写"对外地址"（见 main._remember_public_url）。
    """
    agents = ctx.registry.all()
    return AdminHealthOut(
        ok=ctx.db.healthcheck(),
        agents_total=len(agents),
        agents_online=sum(1 for a in agents if a.online),
        data_root=str(ctx.settings.data_root),
        disks=[
            DiskOut(label=label, free_bytes=usage.free, total_bytes=usage.total, level=usage.level)
            for label, usage in disk.watched(ctx.settings)
        ],
    )
