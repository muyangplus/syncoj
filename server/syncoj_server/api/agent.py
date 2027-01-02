"""Agent 面 API：注册、tick、上传、下载、事件上报。

这是系统唯一的常态化流量入口。设计要点：

* ``/tick`` 是**幂等**的。重复调用、补发、乱序都不会破坏状态 —— 它比对的是
  "目录里现在有什么" 这个状态，而不是 "刚刚发生了什么" 这个事件序列。
* 除 ``/enroll`` 外全部要求 Bearer 凭据，且凭据只能访问**本选手本人**的资源。
* 所有来自客户端的路径都经 ``validate_relpath`` 校验，落盘前再经 ``safe_join``
  做符号链接检查。服务端不信任 Agent 的任何输入。
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from sqlalchemy import select
from starlette.background import BackgroundTask

from ..context import AppContext
from ..errors import ApiError
from ..models import (
    Agent,
    AgentDiagnostic,
    AgentRelease,
    Asset,
    DeployStatus,
    DeployTarget,
    DeployTask,
    EventLog,
    iso_utc,
    unix_seconds,
    utcnow,
)
from ..schemas import (
    InstallLedgerOut,
    AgentEvent,
    DiagnosticsUploadOut,
    EnrollRequest,
    EnrollResponse,
    SimpleAck,
    TickRequest,
    WhoAmIOut,
    TickResponse,
    UploadResult,
)
from ..protocol import MIN_AGENT_PROTOCOL_VERSION, outdated_detail
from ..security import new_token
from ..services import (
    announce,
    code_restore,
    diagnostics,
    discovery,
    enrollment,
    install_policy,
    packaging,
    python_embed,
    uninstall,
    upload,
)
from ..services import tick as tick_service
from ..services.ratelimit import RateLimitExceeded
from ..services.self_update import contest_reason
from .deps import (
    AgentIdentity,
    MachineIdentity,
    Principal,
    get_ctx,
    require_agent,
    require_download_agent,
    require_principal,
    require_tick_principal,
    require_upload_agent,
    resolve_machine,
    run_on,
)

__all__ = ["router"]

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/agent", tags=["agent"])

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_RANGE_CHUNK = 256 * 1024


class _BlobResponse(FileResponse):
    """整份下载。框架默认 64 KB 一块，每块都要经线程池往返一次，全场同时下发时大半时间花在
    往返上；与续传用同样大的块，同样的 CPU 能多发约一倍。
    """

    chunk_size = _RANGE_CHUNK


def _require_protocol(reported: int) -> None:
    """协议太旧的 Agent 回 426 ``agent_outdated``（见 ``syncoj_server.protocol``）。"""
    if reported < MIN_AGENT_PROTOCOL_VERSION:
        raise ApiError(
            426, "agent_outdated", outdated_detail(reported), {"protocol_version": reported}
        )


# --------------------------------------------------------------------------- #
# 注册
# --------------------------------------------------------------------------- #


def rate_limit(ctx: AppContext, request: Request, payload: EnrollRequest) -> None:
    """注册限速。见 ``services/ratelimit.py`` 里为什么需要它。

    先查全局再查单 IP：全局超了就直接拒，不用再动每个 IP 的计数 ——
    攻击者伪造源 IP 时，"每个 IP 一个计数器"本身就是可以被撑爆的东西。
    """
    client_ip = request.client.host if request.client else "unknown"
    now = time.monotonic()
    try:
        ctx.enroll_global_limiter.check("global", now)
        ctx.enroll_limiter.check(client_ip, now)
    except RateLimitExceeded as exc:
        log.warning(
            "注册被限速：ip=%s machine_id=%s", client_ip, (payload.machine_id or "")[:16]
        )
        raise ApiError(
            429,
            "rate_limited",
            exc.detail,
            headers={"Retry-After": str(exc.retry_after)},
        )


@router.post("/enroll", response_model=EnrollResponse)
def enroll(
    payload: EnrollRequest,
    request: Request,
    ctx: AppContext = Depends(get_ctx),
) -> EnrollResponse:
    """用镜像里的统一密钥换回长期凭据。

    这是**唯一**的注册路径 —— 每选手注册码已经被"机器永久绑定名单条目"取代。
    逐台发码在"一份镜像装遍整间机房"的现实里根本不可行，而两种模式并存
    意味着每种都要维护、测试，并且迟早有人选错。

    注册出来的是三种状态之一（未配对 / 配好但没场次 / 能干活），
    Agent 必须按 `claimed` 与 `bound` 分开处理。
    """
    _require_protocol(payload.protocol_version)
    rate_limit(ctx, request, payload)

    raw_token = new_token(ctx.settings.token_bytes)

    with ctx.db.session() as session:
        # 与所有仍有效的码都不同（同码多台会让"按码绑定"绑错机器）
        raw_pair_code = enrollment.unique_pair_code(
            session, utcnow(), ctx.settings.pair_code_length
        )
        try:
            outcome = enrollment.enroll_machine(
                session,
                payload.bootstrap_key,
                machine_id=payload.machine_id,
                machine_uuid=payload.machine_uuid,
                machine_fingerprint=payload.machine_fingerprint,
                hostname=payload.hostname,
                os_info=payload.os_info,
                agent_version=payload.agent_version,
                raw_token=raw_token,
                raw_pair_code=raw_pair_code,
                # 注册冲突判定用的"还在线"阈值也走运行参数：它与离线扫描
                # 必须是同一个数，否则会出现"列表说它离线、注册说它还活着"
                offline_after_seconds=tick_service.current_settings(ctx).offline_after_seconds,
                pair_code_ttl_seconds=ctx.settings.pair_code_ttl_seconds,
                client_ip=request.client.host if request.client else None,
            )
        except enrollment.MachineOnline as exc:
            session.commit()  # 抛错会回滚整个会话，审计事件要先落库
            raise ApiError(
                409, "machine_online", exc.detail, {"retry_after": exc.retry_after},
                headers={"Retry-After": str(exc.retry_after)},
            )
        except enrollment.BootstrapRejected as exc:
            # 码原样透出去：Agent 只对 ``bootstrap_key_*`` 做分支，
            # 「密钥不对」要让它停下来等人来修，而不是无限重试
            raise ApiError(exc.status_code, exc.code, exc.detail)

        agent = outcome.agent
        # 用**同一个会话**解析身份：刚注册的机器可能已经配好（UUID 认回），
        # 也可能还没配对 —— 两种都要如实回报，客户端才知道该做什么
        resolved = resolve_machine(session, agent)
        _remember_pair_code(ctx, agent, outcome.new_pair_code)
        response = _enroll_response(ctx, agent, outcome, resolved, raw_token, raw_pair_code)

    return response


def _remember_pair_code(ctx: AppContext, agent: Agent, code: Optional[str]) -> None:
    """把本次下发的配对码明文记进内存缓存。

    协议要求未配对的机器**每一轮 tick** 都带上当前有效的码，而库里只有哈希、
    还原不出来 —— 所以明文必须留一份在某处。这里选内存：
    它 30 分钟后自然失效、进程重启就没了，而代价只是教师重看一眼屏幕。
    理由详见 ``services/paircodes.py``。
    """
    if code:
        ctx.pair_codes.put(agent.id, code, agent.pair_code_expires_at)


def _enroll_response(
    ctx: AppContext,
    agent: Agent,
    outcome: enrollment.EnrollOutcome,
    resolved,
    raw_token: str,
    raw_pair_code: str,
) -> EnrollResponse:
    """把注册结果翻译成客户端的三个状态。

    这里的每一档都对应客户端一个不同的动作，混在一起就会出现
    "未配对的机器去扫代码"或者"配好的机器还在显示配对码"这类怪事。
    """
    paired = agent.is_paired
    payload = dict(
        token=raw_token,
        agent_id=agent.id,
        claimed=paired,
        bound=resolved.ok,
        config=tick_service.agent_config(ctx),
    )
    if not paired:
        payload["pair_code"] = raw_pair_code
        payload["reason"] = "这台机器还没有配对到人，请把配对码告诉老师"
    elif not resolved.ok:
        payload["reason"] = resolved.reason
    else:
        payload.update(
            player_no=resolved.player.player_no,
            player_name=resolved.player.name,
            contest_id=resolved.contest.id,
            contest_slug=resolved.contest.slug,
            contest_name=resolved.contest.name,
        )
    return EnrollResponse(**payload)


# --------------------------------------------------------------------------- #
# tick
# --------------------------------------------------------------------------- #


@router.post("/tick", response_model=TickResponse)
async def tick(
    payload: TickRequest,
    request: Request,
    ctx: AppContext = Depends(get_ctx),
    identity: Principal = Depends(require_tick_principal),
) -> TickResponse:
    """一次心跳。已认领的机器收发文件，未认领的机器只在这里"排队等叫号"。"""
    _require_protocol(payload.protocol_version)
    if isinstance(identity, MachineIdentity):
        return _tick_response(
            ctx, await run_on(ctx.tick_executor, tick_service.run_pending, ctx, payload, identity)
        )

    if payload.machine_id and payload.machine_id != identity.machine_id:
        # 凭据与声明的机器不符：可能是凭据被复制到了别的机器
        log.warning("machine_id 不匹配 agent=%s 声明=%s 实际=%s",
                    identity.agent_id, payload.machine_id, identity.machine_id)
        # 409 = "内容已不是当前版本"这一类**静默丢弃**的信号，Agent 不会重试；
        # 这里塞的是凭据被复制这种硬故障，Agent 会记日志并等下一条 tick，
        # 正是我们要的：不要让它重新注册，那会把现场线索换成一个新配对码
        raise ApiError(409, "machine_mismatch", "machine_id 与凭据不匹配")

    client_ip = request.client.host if request.client else None
    return _tick_response(
        ctx, await run_on(ctx.tick_executor, tick_service.run, ctx, payload, identity, client_ip)
    )


def _tick_response(ctx: AppContext, outcome: tick_service.TickOutcome) -> TickResponse:
    fields = {item.name: getattr(outcome, item.name) for item in dataclasses.fields(outcome)}
    now = fields.pop("now")
    return TickResponse(server_time=unix_seconds(now), server_uuid=ctx.server_uuid or None, **fields)


# --------------------------------------------------------------------------- #
# 装机入口（**不鉴权**）
# --------------------------------------------------------------------------- #
#
# 这三个端点是"一台什么都没有的机器"唯一的起点：它上面没有 Agent、没有凭据、
# 什么都没有，只有一条 curl。所以它们**不能要求鉴权** —— 要求了就没有入口。
#
# 那"凭什么信"？分两段看：
#
# * **初次安装这一段不做鉴权**。这是有意选的：装机时服务端还不认识这台机器，
#   而包里装的只是一段"所有机器都要拿到的代码" —— 一场考试里没有秘密的另一半
#   是题面与测试点，那些走的是下发（有凭据、有进度、有审计）。
#   读者如果觉得这一步该验签，做法是**在镜像里预置发布公钥**，然后安装器就会
#   自己把它验上（``install.py --from-server`` 的行为：有公钥就验，没有就如实报
#   "未验签"并打印 sha256 供人核对）。
# * **装完之后靠配对建立信任**。机器注册上来是"待认领"状态，教师必须在管理界面
#   把它绑到名单里的某个人，它才开始收代码、收文件、收成绩 —— 这一步是有人看着的。
#
# 边界与别处一致：**只发已铺开、未撤回的版本**。"上传"和"铺开"的风险分界在这
# 里也成立 —— 一个刚构建出来、教师还没敢铺开的包，不该能被装机入口拿走。

#: 装机入口的路径。写成常量是为了让台账里的相对路径与真实路由**只有一处**，
#: 否则某天有人改了路径，台账会指到一个 404 上，而现象是"装机装不上"。
#:
#: 自举脚本那一条定义在 ``services/uninstall.py``：卸载授权发不出去时的替代命令
#: 也要用它，而那个提示是在管理端拼的 —— 两边共用一个常量才不会分叉。
INSTALL_LEDGER_PATH = "/api/v1/agent/install.json"
INSTALL_BUNDLE_PATH = "/api/v1/agent/install/bundle"
INSTALL_INSTALLER_PATH = "/api/v1/agent/install/installer"
INSTALL_BOOTSTRAP_PATH = uninstall.INSTALL_BOOTSTRAP_PATH
INSTALL_BOOTSTRAP_PS1_PATH = "/api/v1/agent/install/bootstrap.ps1"


def _installable_release(session) -> Optional[AgentRelease]:
    """当前可以被装机的版本：**已铺开且未撤回**，取最新的那个。

    与 :func:`services.tick._pending_upgrade` 的判据一致（那边还多一条"配置了签名私钥"，
    因为下发未签名的包等于下发一个 Agent 必然拒收的东西）。这里不查私钥：
    装机入口给的是包体与校验和，客户端能不能验签是客户端的事。
    """
    return session.execute(
        select(AgentRelease)
        .where(
            AgentRelease.published_at.isnot(None),
            AgentRelease.yanked_at.is_(None),
        )
        .order_by(AgentRelease.id.desc())
        .limit(1)
    ).scalar_one_or_none()


@router.get("/install.json", response_model=InstallLedgerOut)
def install_ledger(request: Request, ctx: AppContext = Depends(get_ctx)) -> InstallLedgerOut:
    """当前可装机版本的台账。**不鉴权。**

    没有铺开任何版本时给 404 加一句人话 —— 而不是一个空对象：装机的人需要知道
    "是没铺开"还是"我地址打错了"，这两件事的处理完全不同。
    """
    client_ip = request.client.host if request.client else ""
    with ctx.db.session() as session:
        row = _installable_release(session)
        contest_running = contest_reason(session) is not None
        if row is None:
            raise ApiError(
                404,
                "install_unavailable",
                "这台服务端还没有铺开任何 Agent 版本。装机入口只发已铺开的版本 ——"
                "在管理界面「Agent 发布」里选一个版本点「铺开」之后再来。",
                details={"contest_running": contest_running},  # 拿着离线包装机的也要知道
            )
        return InstallLedgerOut(
            version=row.version,
            sha256=row.sha256,
            size=int(row.size),
            signature=row.signature,
            key_id=ctx.signing_key.key_id if ctx.signing_key else None,
            notes=row.notes,
            bundle=INSTALL_BUNDLE_PATH,
            installer=INSTALL_INSTALLER_PATH,
            bootstrap=INSTALL_BOOTSTRAP_PATH,
            bootstrap_ps1=INSTALL_BOOTSTRAP_PS1_PATH,
            contest_running=contest_running,
            server=(discovery.describe_advertised_url(ctx, client_ip)
                    if client_ip == "::1" or client_ip.startswith("127.") else None),
            **install_policy.build_install_policy(
                bootstrap_key_policy=row.bootstrap_key_policy,
                upgrade_mode=row.upgrade_mode,
                # 迁移之前建的记录没有策略列，可它确实夹带过密钥 —— 判据用
                # bootstrap_key_id，否则那批记录会被当成"教师选了不覆盖"
                has_bundled_key=row.bootstrap_key_id is not None,
            )
        )


@router.get("/install/bundle")
def install_bundle(request: Request, ctx: AppContext = Depends(get_ctx)) -> Response:
    """当前可装机版本的包体。**不鉴权**，支持 Range。

    与"给 Agent 升级用的下载端点"取的是同一份 blob、同一套 Range 逻辑 ——
    两条路如果各写一遍，早晚会出现"升级能续传、装机不能"这种说不通的差别。
    """
    with ctx.db.session() as session:
        row = _installable_release(session)
        if row is None:
            raise ApiError(
                404,
                "install_unavailable",
                "这台服务端还没有铺开任何 Agent 版本。",
            )
        sha256 = row.sha256
        expected_size = int(row.size)

    blob_path = ctx.blobs.path_for(sha256)
    if not blob_path.is_file():
        raise HTTPException(status_code=410, detail="安装包内容缺失")
    if expected_size and blob_path.stat().st_size != expected_size:
        raise HTTPException(status_code=500, detail="安装包内容损坏，大小与台账不符")
    return _range_response(blob_path, request)


@router.get("/install/installer")
def install_installer(ctx: AppContext = Depends(get_ctx)) -> Response:
    """安装器本体（``install.py``）。**不鉴权**。

    它**不在离线包里** —— 离线包是给机器**运行**用的，安装器是装机那一次用的，
    所以空机器必须先从服务端拿到它。这也是最短的那条自举链：
    一条 curl 拿到它，之后就全是 Python 的事了（shell 写错难查，能少写就少写）。
    """
    try:
        content = packaging.installer_bytes()
    except packaging.BuildError as exc:
        # 生产上服务端可能是 pip 装出来的、根本不在仓库里。这时老实说清楚，
        # 而不是给一个 404 让人以为是路径写错了。
        raise ApiError(404, "installer_unavailable", "%s发不出去：%s" % ("安装器", exc.detail))
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="install.py"'},
    )


#: 能安全嵌进 shell 双引号字符串的 Host 头（主机名 / IPv4 / [IPv6] + 可选端口）
_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9.\-]+(?::[0-9]{1,5})?$|^\[[0-9A-Fa-f:.]+\](?::[0-9]{1,5})?$")


@router.get("/whoami", response_model=WhoAmIOut)
def whoami(
    request: Request,
    nonce: str = Query(..., min_length=32, max_length=32, pattern="^[0-9a-f]{32}$"),
    v: int = Query(1),
    ctx: AppContext = Depends(get_ctx),
) -> WhoAmIOut:
    """挑战应答（§11）：证明"此刻在这个地址上的，握着发布私钥"。

    机器听到服务端的通告之后先来这里问一句（**不带凭据**），验过签才把服务端地址
    切过去。通告本身不签名、挡不住重放；这一步让切换的前提变成"这里真的是那台服务端"。

    签的是服务端**自己认定的**对外地址（§7.3 的三条来源），机器切换到签名里的地址 ——
    有人把请求转给真服务端，拿到的签名也只会把机器指回真服务端。不鉴权、每次一个 RSA
    签名，所以按来源 IP 限速。
    """
    client_ip = request.client.host if request.client else "unknown"
    try:
        ctx.whoami_limiter.check(client_ip, time.monotonic())
    except RateLimitExceeded as exc:
        raise ApiError(429, "rate_limited", exc.detail, headers={"Retry-After": str(exc.retry_after)})
    if ctx.signing_key is None:
        raise ApiError(503, "no_signing_key", "这台服务端没有发布签名私钥，无法证明自己的身份")
    url = discovery.describe_advertised_url(ctx, None if client_ip == "unknown" else client_ip)
    if url is None:
        raise ApiError(503, "no_public_url", "这台服务端还不知道自己的对外地址")
    # v=2（新 Agent）且有实例 ID：签名连 server_uuid 一起签，机器只切到它记住的那台。
    # 老 Agent 不带 v，仍拿 v1 签名
    server_uuid = ctx.server_uuid if v >= 2 else ""
    if server_uuid:
        text = announce.challenge_text_v2(nonce, url, server_uuid)
    else:
        text = announce.challenge_text(nonce, url)
    signature = ctx.signing_key.sign(text.encode("utf-8"))
    return WhoAmIOut(
        url=url,
        nonce=nonce,
        key_id=getattr(ctx.signing_key, "key_id", "") or "",
        sig=base64.urlsafe_b64encode(signature).decode("ascii").rstrip("="),
        server_uuid=server_uuid or None,
    )


def _embedded_server(request: Request, ctx: AppContext) -> str:
    """嵌进自举脚本的服务端地址；没有形状安全的就给空串（脚本退回要求给出地址）。

    Host 头是请求方给的，而它要被嵌进一段以 root / 管理员执行的脚本。
    """
    host = (request.headers.get("host") or "").strip()
    if not host or not _SAFE_HOST_RE.match(host):
        return ""
    return "%s://%s" % (discovery.external_scheme(ctx, host, request.url.scheme), host)


@router.get("/install/bootstrap.sh")
def install_bootstrap(request: Request, ctx: AppContext = Depends(get_ctx)) -> Response:
    """自举脚本（``bootstrap.sh``）。**不鉴权。**

    给的是"**一条** curl 就能起头"的那条命令 —— 空机器上只有 shell，而教师不该
    需要先手工把 install.py 弄过去。脚本本身极短：抓 install.py、跑起来、参数原样
    传下去；真正的逻辑全在 Python 里。

    它与安装器一样**不在**离线包里（``packaging/`` 被排除），所以只能由服务端发。
    """
    try:
        path = packaging.bootstrap_path()
        installer = packaging.installer_bytes()
    except packaging.BuildError as exc:
        raise ApiError(404, "installer_unavailable", "%s发不出去：%s" % ("自举脚本", exc.detail))
    # 嵌进两样东西：**自己的地址**（就是 curl 用来下这个脚本的那个，脚本不必再
    # 从机器上的 agent.ini 里猜）与**安装器的 sha256**（下载后对一遍再执行）。
    server = _embedded_server(request, ctx)
    script = path.read_text(encoding="utf-8")
    script = script.replace('EMBEDDED_SERVER="__ALGOGAUGE_SERVER__"', 'EMBEDDED_SERVER="%s"' % server, 1)
    script = script.replace(
        'INSTALLER_SHA256="__ALGOGAUGE_INSTALLER_SHA256__"',
        'INSTALLER_SHA256="%s"' % hashlib.sha256(installer).hexdigest(),
        1,
    )
    return Response(
        content=script.encode("utf-8"),
        media_type="text/x-sh",
        headers={"Content-Disposition": 'attachment; filename="bootstrap.sh"'},
    )


@router.get("/install/bootstrap.ps1")
def install_bootstrap_ps1(request: Request, ctx: AppContext = Depends(get_ctx)) -> Response:
    """Windows 考试机的自举脚本（``bootstrap.ps1``）。**不鉴权。**

    比 ``bootstrap.sh`` 多做一件事：Windows 没有自带的 Python，它先放一份官方嵌入版。
    """
    try:
        path = packaging.bootstrap_ps1_path()
        installer = packaging.installer_bytes()
    except packaging.BuildError as exc:
        raise ApiError(404, "installer_unavailable", "自举脚本发不出去：%s" % exc.detail)
    script = path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n")
    script = script.replace("$EmbeddedServer = '__ALGOGAUGE_SERVER__'",
                            "$EmbeddedServer = '%s'" % _embedded_server(request, ctx), 1)
    script = script.replace("$InstallerSha256 = '__ALGOGAUGE_INSTALLER_SHA256__'",
                            "$InstallerSha256 = '%s'" % hashlib.sha256(installer).hexdigest(), 1)
    return Response(
        # PowerShell 5.1 没有 BOM 时按本地代码页读，中文会让整个脚本解析失败
        content=b"\xef\xbb\xbf" + script.replace("\n", "\r\n").encode("utf-8"),
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="bootstrap.ps1"'},
    )


@router.get("/install/python-embed.zip")
def install_python_embed(ctx: AppContext = Depends(get_ctx)) -> FileResponse:
    """Windows 考试机用的官方嵌入版 Python。**不鉴权。**

    考场常常不通外网，所以由服务端下载一次、缓存后转发。
    """
    try:
        path = python_embed.cached(ctx.settings.data_root)
    except python_embed.Unavailable as exc:
        raise ApiError(503, "python_unavailable", str(exc))
    return FileResponse(str(path), media_type="application/zip", filename=python_embed.FILENAME)


@router.post("/files", response_model=UploadResult)
async def upload_file(
    request: Request,
    path: str = Form(...),
    sha256: str = Form(...),
    file: UploadFile = File(...),
    ctx: AppContext = Depends(get_ctx),
    identity: AgentIdentity = Depends(require_upload_agent),
) -> UploadResult:
    """接收一个文件内容。

    **旧版本保护**：若客户端送来的 ``sha256`` 与服务端台账当前记录的版本不一致，
    说明这是迟到的旧内容（断网补传、乱序重传），直接以 409 拒绝，让客户端在下一
    轮 tick 里拿到真正需要的版本。绝不覆盖更新的版本。
    """
    try:
        stored = await run_on(
            ctx.upload_executor, upload.receive, ctx, identity, path, sha256, file.file
        )
    except upload.UploadRejected as exc:
        if exc.code is None:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)
        raise ApiError(exc.status_code, exc.code, exc.detail, exc.details)
    return UploadResult(path=stored.path, sha256=stored.sha256, revision=stored.revision, stored=True)


# --------------------------------------------------------------------------- #
# 下载（支持 Range 断点续传）
# --------------------------------------------------------------------------- #


@router.get("/assets/{asset_id}")
async def download_asset(
    asset_id: int,
    request: Request,
    ctx: AppContext = Depends(get_ctx),
    identity: AgentIdentity = Depends(require_download_agent),
) -> Response:
    response = _range_response(
        await run_on(ctx.tick_executor, _deployed_blob, ctx, identity, asset_id), request
    )
    if response.status_code < 400:
        # 下载期间 Agent 不发心跳：先记下"正忙"，发完再记一次，免得大文件下到一半被判离线
        ctx.registry.note_download(identity.agent_id)
        response.background = BackgroundTask(ctx.registry.note_download, identity.agent_id, done=True)
    return response


def _deployed_blob(ctx: AppContext, identity: AgentIdentity, asset_id: int) -> Path:
    """下发给这个选手的那份内容在磁盘上的位置；没下发给他、内容不在了就抛错。"""
    with ctx.db.session() as session:
        asset = session.get(Asset, asset_id)
        if asset is None or asset.contest_id != identity.contest_id:
            raise HTTPException(status_code=404, detail="资源不存在")

        # 授权：必须确实是"下发给这个选手"的资源。
        # 仅凭 token 有效是不够的 —— 否则任一选手可以拖走全场测试点。
        authorized = session.execute(
            select(DeployTarget.id)
            .join(DeployTask, DeployTarget.task_id == DeployTask.id)
            .where(
                DeployTask.asset_id == asset_id,
                DeployTarget.player_id == identity.player_id,
                # 取消了的不再给：曾经只看"有没有这条目标"，取消之后照样能拖走
                DeployTarget.status != DeployStatus.CANCELLED,
                DeployTask.cancelled_at.is_(None),
            )
        ).first()
        if authorized is None:
            raise HTTPException(status_code=403, detail="该资源未下发给本选手")

        blob_sha = asset.sha256
        expected_size = int(asset.size)

    blob_path = ctx.blobs.path_for(blob_sha)
    if not blob_path.is_file():
        raise HTTPException(status_code=410, detail="资源内容缺失")
    if expected_size and blob_path.stat().st_size != expected_size:
        raise HTTPException(status_code=500, detail="资源内容损坏，大小与台账不符")

    return blob_path


@router.get("/code/{sha256}")
def download_code(
    sha256: str,
    ctx: AppContext = Depends(get_ctx),
    identity: AgentIdentity = Depends(require_agent),
) -> Response:
    """换机恢复时取回自己的代码（§4.11）。只给**此刻正要发给这台机器**的那几份内容 ——
    否则知道一个 sha256 就能拖走别人的代码。
    """
    with ctx.db.session() as session:
        if not code_restore.allowed_sha(session, identity, sha256):
            raise HTTPException(status_code=403, detail="这份代码不在本机的恢复清单里")
    blob_path = ctx.blobs.path_for(sha256)
    if not blob_path.is_file():
        raise HTTPException(status_code=410, detail="代码内容缺失")
    return FileResponse(blob_path, media_type="application/octet-stream")


def _range_response(file_path: Path, request: Request) -> Response:
    """实现 HTTP Range，用于断点续传。

    不依赖框架的 Range 支持：这是断点续传的核心路径，行为必须明确可测。
    """
    file_size = file_path.stat().st_size
    range_header = request.headers.get("range")

    if not range_header:
        return _BlobResponse(
            file_path,
            media_type="application/octet-stream",
            headers={"Accept-Ranges": "bytes", "Content-Length": str(file_size)},
        )

    match = _RANGE_RE.match(range_header.strip())
    if not match:
        return Response(
            status_code=416,
            headers={"Content-Range": "bytes */%d" % file_size},
        )

    start_raw, end_raw = match.groups()
    if start_raw == "":
        # suffix range：最后 N 字节
        if end_raw == "":
            return Response(status_code=416, headers={"Content-Range": "bytes */%d" % file_size})
        start = max(0, file_size - int(end_raw))
        end = file_size - 1
    else:
        start = int(start_raw)
        end = int(end_raw) if end_raw else file_size - 1

    if start >= file_size or start > end:
        return Response(status_code=416, headers={"Content-Range": "bytes */%d" % file_size})
    end = min(end, file_size - 1)
    length = end - start + 1

    def iter_range() -> Iterator[bytes]:
        with file_path.open("rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(_RANGE_CHUNK, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(
        iter_range(),
        status_code=206,
        media_type="application/octet-stream",
        headers={
            "Content-Range": "bytes %d-%d/%d" % (start, end, file_size),
            "Accept-Ranges": "bytes",
            "Content-Length": str(length),
        },
    )


# --------------------------------------------------------------------------- #
# 自更新包下载
# --------------------------------------------------------------------------- #


@router.get("/releases/{release_id}")
def download_release(
    release_id: int,
    request: Request,
    ctx: AppContext = Depends(get_ctx),
    identity: Principal = Depends(require_principal),
) -> Response:
    """下载 Agent 升级包。**任意有效凭据都行**（未配对 / 无场次的机器也要能升级 ——
    待配对的心跳会给它升级清单；曾经这里要求能干活的身份，清单给了却下不动）。

    只提供**已铺开且未撤回**的版本 —— 上传但未 rollout 的包对 Agent 不可见，
    这样"上传"和"铺开"的风险边界在服务端也是硬的，而不是只靠 Agent 自觉。
    """
    with ctx.db.session() as session:
        row = session.get(AgentRelease, release_id)
        if row is None:
            raise HTTPException(status_code=404, detail="版本不存在")
        if row.published_at is None:
            raise HTTPException(status_code=404, detail="该版本尚未铺开")
        if row.yanked_at is not None:
            raise HTTPException(status_code=410, detail="该版本已撤回")
        sha256 = row.sha256
        expected_size = int(row.size)

    blob_path = ctx.blobs.path_for(sha256)
    if not blob_path.is_file():
        raise HTTPException(status_code=410, detail="发布包内容缺失")
    if expected_size and blob_path.stat().st_size != expected_size:
        raise HTTPException(status_code=500, detail="发布包内容损坏，大小与台账不符")

    return _range_response(blob_path, request)


# --------------------------------------------------------------------------- #
# 事件上报
# --------------------------------------------------------------------------- #


@router.post("/events", response_model=SimpleAck)
def report_events(
    payload: List[AgentEvent],
    ctx: AppContext = Depends(get_ctx),
    identity: Principal = Depends(require_principal),
) -> SimpleAck:
    """Agent 主动上报的审计事件（权限异常、磁盘满、批量重写等）。

    刻意用列表批量提交：断网期间事件会堆积，逐条上报会在重连瞬间产生请求风暴。

    **未配对的机器也收**（只记 agent_id，场次 / 选手留空）：它们同样会升级、会被远程
    卸载，"交给 root 管理单元失败"这类事件恰恰出在还没配对的那批机器上。以前这里要求
    选手身份，未配对的机器每轮心跳都吃一个 403、事件永远积压（systemd 245 冒烟实测）。
    """
    contest_id = player_id = None
    if not isinstance(identity, MachineIdentity):
        contest_id, player_id = identity.contest_id, identity.player_id
    if not payload:
        return SimpleAck(ok=True, detail="无事件")
    if len(payload) > 200:
        payload = payload[:200]

    with ctx.db.session() as session:
        for item in payload:
            session.add(
                EventLog(
                    level=item.level,
                    category=item.category[:32],
                    contest_id=contest_id,
                    player_id=player_id,
                    agent_id=identity.agent_id,
                    message=item.message[:2000],
                    meta_json=(
                        _dumps(item.meta) if item.meta else None
                    ),
                )
            )
    return SimpleAck(ok=True, detail="已记录 %d 条" % len(payload))


def _dumps(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False)[:8000]
    except (TypeError, ValueError):
        return "{}"


# --------------------------------------------------------------------------- #
# 诊断回传
# --------------------------------------------------------------------------- #


async def _read_diagnostics_body(request: Request) -> bytes:
    """把请求体读进内存，**一超上限就停**。

    不能简单 ``await request.body()``：那会把任意大的 body 整个读进来，而诊断
    端点的第一道防线就是"压缩后不超过 256 KB"。先看 ``Content-Length``（有的
    话）能省掉整次上传；没有（分块传输）就边读边数。
    """
    limit = diagnostics.MAX_COMPRESSED_BYTES
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            too_big = int(declared) > limit
        except ValueError:
            too_big = False
        if too_big:
            raise ApiError(
                413, "payload_too_large", "诊断包压缩后超过 %d 字节" % limit
            )

    chunks = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise ApiError(
                413, "payload_too_large", "诊断包压缩后超过 %d 字节" % limit
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/diagnostics", response_model=DiagnosticsUploadOut)
async def upload_diagnostics(
    request: Request,
    ctx: AppContext = Depends(get_ctx),
    identity: Principal = Depends(require_principal),
) -> DiagnosticsUploadOut:
    """接收一份 gzip 压缩的诊断包（Agent 定期 / 出错 / 被点名时回传的现场）。

    * **鉴权与 tick 同一套**（``require_principal``）：**已配对与未配对都收** ——
      一台卡在配对阶段的机器，它的现场恰恰最有用。
    * body 是**原始 gzip 字节**，不是 multipart、也不是 JSON。两道上限都要有
      （压缩后 256 KB、解压后 1 MB），理由见 ``services/diagnostics.py``。
    * 解压出来必须是合法 JSON **且是对象**；**不逐字段校验** —— Agent 将来加
      字段不该被服务端拒绝。
    * **按机器限速 60 秒**：超了回 429 + ``Retry-After``。对 Agent 来说 429 就是
      "这次没传成、不重试"，下一轮自然再来 —— 所以这里不能用 400。
    * 存储**每台机器只留最新一份**（同一个 ``agent_id`` 覆盖写入），存解压后的
      JSON 文本。
    * 审计**只在"第一次收到这台机器的诊断包"时记一条 info**：10 分钟一份的例行
      上报不该刷满审计表，而"一台机器开始回传现场"是一次值得留痕的状态变化。
    """
    blob = await _read_diagnostics_body(request)

    try:
        bundle = diagnostics.decode_bundle(blob)
    except diagnostics.BundleRejected as exc:
        raise ApiError(exc.status_code, exc.code, exc.detail)

    # 限速放在"包合法"之后：坏包不占用窗口 —— 429 表达的是"刚收过一份"，
    # 不是"你发来的东西不对"，两者混在一起会让 Agent 的日志指错方向。
    try:
        ctx.diagnostics_limiter.check(identity.agent_id)
    except RateLimitExceeded as exc:
        raise ApiError(
            429,
            "rate_limited",
            exc.detail,
            headers={"Retry-After": str(exc.retry_after)},
        )

    now = utcnow()
    reason = diagnostics.extract_reason(bundle.data)
    with ctx.db.session() as session:
        row = session.get(AgentDiagnostic, identity.agent_id)
        first = row is None
        if first:
            row = AgentDiagnostic(agent_id=identity.agent_id)
            session.add(row)
        row.received_at = now
        row.reason = reason
        row.bytes = bundle.size
        row.content = bundle.content

        if first:
            session.add(
                EventLog(
                    level="info",
                    category="diagnostics_received",
                    agent_id=identity.agent_id,
                    message="首次收到诊断包：%s（%d 字节）"
                    % (reason or "未说明原因", bundle.size),
                )
            )

    return DiagnosticsUploadOut(received_at=iso_utc(now), bytes=bundle.size)


# --------------------------------------------------------------------------- #
# 自检
# --------------------------------------------------------------------------- #


@router.get("/me")
def agent_me(
    identity: AgentIdentity = Depends(require_agent),
    ctx: AppContext = Depends(get_ctx),
) -> Dict[str, Any]:
    runtime = ctx.registry.get(identity.agent_id)
    return {
        "agent_id": identity.agent_id,
        "player_no": identity.player_no,
        "player_name": identity.player_name,
        "contest_id": identity.contest_id,
        "contest_slug": identity.contest_slug,
        "contest_name": identity.contest_name,
        "contest_status": identity.contest_status,
        "machine_id": identity.machine_id,
        "online": bool(runtime and runtime.online),
        "config": tick_service.agent_config(ctx),
    }
