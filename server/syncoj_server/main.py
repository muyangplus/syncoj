"""FastAPI 应用装配。

刻意**不在模块级创建 app**：``create_app()`` 会创建数据目录，若在 import 时执行，
测试与 CLI 子命令都会在磁盘上留下意料之外的目录。uvicorn 用工厂模式启动：

    uvicorn syncoj_server.main:create_app --factory
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import os
from typing import Any, Optional

from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__, errors
from .api import admin as admin_api
from .api import admin_agents as admin_agents_api
from .api import admin_archive as admin_archive_api
from .api import admin_assets as admin_assets_api
from .api import admin_backup as admin_backup_api
from .api import admin_bindings as admin_bindings_api
from .api import admin_cleanup as admin_cleanup_api
from .api import admin_clone as admin_clone_api
from .api import admin_contests as admin_contests_api
from .api import admin_deploys as admin_deploys_api
from .api import admin_events as admin_events_api
from .api import admin_files as admin_files_api
from .api import admin_judge as admin_judge_api
from .api import admin_login as admin_login_api
from .api import admin_players as admin_players_api
from .api import admin_notify as admin_notify_api
from .api import admin_player_page as admin_player_page_api
from .api import admin_preflight as admin_preflight_api
from .api import admin_problem_files as admin_problem_files_api
from .api import admin_problem_copy as admin_problem_copy_api
from .api import admin_problem_io as admin_problem_io_api
from .api import admin_problems as admin_problems_api
from .api import admin_releases as admin_releases_api
from .api import admin_machine_actions as admin_machine_actions_api
from .api import admin_manual_submit as admin_manual_submit_api
from .api import admin_restore as admin_restore_api
from .api import admin_versions as admin_versions_api
from .api import admin_rosters as admin_rosters_api
from .api import admin_schedule as admin_schedule_api
from .api import admin_score_publish as admin_score_publish_api
from .api import admin_score_stats as admin_score_stats_api
from .api import admin_score_import as admin_score_import_api
from .api import admin_scores as admin_scores_api
from .api import admin_settings as admin_settings_api
from .api import admin_similarity as admin_similarity_api
from .api import admin_std as admin_std_api
from .api import admin_tokens as admin_tokens_api
from .api import admin_update as admin_update_api
from .api import judge as judge_api
from .api import judge_dist as judge_dist_api
from .api import agent as agent_api
from .api import meta as meta_api
from .api import player as player_api
from .config import Settings, default_settings
from .context import AppContext
from .judging import envnames, lan
from .paths import PathValidationError
from .services import discovery
from .services.access_tokens import INTEGRATION_API_VERSION
from .services.announce import run_announcer
from .services.backup import serve_lock
from .services.discovery import run_discovery_responder
from .tasks.flush import run_maintenance_loop
from .tasks.judge import run_judge_scan_loop
from .tasks.self_update import run_self_update_loop
from .tasks.smart_judge import run_smart_judge_loop
from .tasks.storage import run_storage_loop

__all__ = ["create_app"]

log = logging.getLogger(__name__)


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    adopted = envnames.adopt_legacy()  # 不经命令行启动（直接用 uvicorn）时在这里补
    if adopted:
        log.warning("%s", envnames.notice(adopted))
    settings = settings or default_settings()
    ctx = AppContext.create(settings)
    ctx.db.create_all()
    _resign_releases(ctx)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        log.info("算衡启动，数据目录 %s", settings.data_root)
        lock = serve_lock(settings)
        if not lock.acquire():
            log.warning("另一个进程正在用数据目录 %s", settings.data_root)
        background = [
            asyncio.ensure_future(run_maintenance_loop(ctx)),
            asyncio.ensure_future(run_judge_scan_loop(ctx)),
            asyncio.ensure_future(run_smart_judge_loop(ctx)),
            asyncio.ensure_future(run_discovery_responder(ctx)),
            asyncio.ensure_future(run_announcer(ctx)),
            asyncio.ensure_future(run_self_update_loop(ctx)),
            asyncio.ensure_future(run_storage_loop(ctx)),
        ]
        try:
            yield
        finally:
            for task in background:
                task.cancel()
            for task in background:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await asyncio.get_running_loop().run_in_executor(None, ctx.backup.stop)
            # 本机评测机（§12.10）随服务端一起停
            await asyncio.get_running_loop().run_in_executor(None, ctx.local_judge.shutdown)
            await asyncio.get_running_loop().run_in_executor(None, ctx.notifier.stop)
            ctx.similarity.shutdown()
            ctx.tick_executor.shutdown()
            ctx.upload_executor.shutdown()
            ctx.db.dispose()
            lock.release()
            log.info("算衡已停止")

    app = FastAPI(
        title="算衡 AlgoGauge",
        description="通用编程考试与竞赛模拟的在线同步评测系统",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.ctx = ctx

    # 必须在注册路由**之前**装：异常处理器是查表用的，晚装不影响已注册的路由，
    # 但早装能让 /docs 与 OpenAPI 也带上统一的错误响应文档
    errors.install_error_handlers(app)

    app.include_router(agent_api.router)
    # 选手页是**免登录**的第三个命名空间（见 api/player.py 的说明）。
    # 它不放进 /agent：Agent 那侧每个端点都要求 Bearer 凭据，混在一起
    # 迟早有人顺手给这一页也挂上 require_agent —— 那就等于把入口关掉了。
    app.include_router(player_api.router)
    # 全站元信息（显示时区…）。同样免登录：选手页与装机页都不登录，
    # 而它们都要按同一个钟点显示时间。
    app.include_router(meta_api.router)
    app.include_router(admin_api.router)
    app.include_router(admin_login_api.router)
    app.include_router(admin_contests_api.router)
    app.include_router(admin_rosters_api.router)
    app.include_router(admin_agents_api.router)
    app.include_router(admin_settings_api.router)
    app.include_router(admin_players_api.router)
    app.include_router(admin_files_api.router)
    app.include_router(admin_events_api.router)
    app.include_router(admin_assets_api.router)
    app.include_router(admin_deploys_api.router)
    app.include_router(admin_problems_api.router)
    app.include_router(admin_scores_api.router)
    app.include_router(admin_score_import_api.router)
    app.include_router(admin_releases_api.router)
    app.include_router(admin_archive_api.router)
    app.include_router(admin_backup_api.router)
    app.include_router(admin_bindings_api.router)
    app.include_router(admin_clone_api.router)
    app.include_router(admin_judge_api.router)
    app.include_router(admin_notify_api.router)
    app.include_router(admin_player_page_api.router)
    app.include_router(admin_preflight_api.router)
    app.include_router(admin_cleanup_api.router)
    app.include_router(admin_problem_files_api.router)
    app.include_router(admin_problem_copy_api.router)
    app.include_router(admin_problem_io_api.router)
    app.include_router(admin_machine_actions_api.router)
    app.include_router(admin_manual_submit_api.router)
    app.include_router(admin_restore_api.router)
    app.include_router(admin_versions_api.router)
    app.include_router(admin_schedule_api.router)
    app.include_router(admin_score_publish_api.router)
    app.include_router(admin_score_stats_api.router)
    app.include_router(admin_similarity_api.router)
    app.include_router(admin_std_api.router)
    app.include_router(admin_tokens_api.router)
    app.include_router(admin_update_api.router)
    app.include_router(judge_api.router)
    app.include_router(judge_dist_api.router)

    # 下面三个中间件都写成纯 ASGI，不用 @app.middleware("http")：后者给**每个请求**
    # 各套一层任务组与内存流，而心跳本来就只有几毫秒
    _install_public_port_gate(app)
    _install_agent_body_limits(app)
    _remember_public_url(app, ctx)
    _forbid_framing(app)

    @app.exception_handler(PathValidationError)
    async def _path_error(request: Request, exc: PathValidationError) -> JSONResponse:
        await errors.note_token_outcome(request, 400, "path_invalid")
        return errors.error_response(400, "path_invalid", "路径不合法：%s" % exc)

    @app.get("/healthz", tags=["meta"])
    async def healthz(request: Request) -> dict:
        """探活。``ok`` / ``version`` / ``integration_api`` 是对外稳定字段（docs/reference/integration-api.md）。"""
        live_ctx: AppContext = request.app.state.ctx
        agents = live_ctx.registry.all()
        return {
            "ok": live_ctx.db.healthcheck(),
            "version": __version__,
            # 对外接口的版本：外部程序据此判断这台服务端认不认访问令牌。不兼容的改动才加 1
            "integration_api": INTEGRATION_API_VERSION,
            "agents_total": len(agents),
            "agents_online": sum(1 for a in agents if a.online),
            "web_ui": _frontend_enabled(settings),
            # 这台服务端认为自己对考试机是什么地址。装机现场第一件要确认的事，
            # 而它取决于"有没有人从局域网打开过界面"，只有服务端自己知道。
            "public_url": discovery.describe_advertised_url(ctx),
        }

    _mount_frontend(app, settings)
    return app


def _remember_public_url(app: FastAPI, ctx: AppContext) -> None:
    """把"教师是从哪个地址打开界面的"记下来，当作这台服务端对外地址的**次选**。

    为什么从请求里学：服务端**没有办法可靠地知道自己的对外地址**。枚举网卡会
    在多网卡机器上挑错那一块；而反过来看，教师既然能用一个地址打开界面，那个
    地址就是**从局域网真的可达**的。

    但它只是次选，因为它来自 ``Host`` 头 —— **客户端可以随便写**。所以：

    * **回环**（``127.0.0.1`` / ``localhost``）永远不记。把它当成对外地址是这里
      最坏的一种错：50 台机器会各自连自己，现场只有"注册不上"，没有任何线索。
    * **只记登录了的教师发来的请求**（``require_admin`` 通过时会在
      ``request.state`` 上留标记）。曾经的判据是"成功的管理端或探活请求"，而
      ``/healthz`` 与 ``/admin/health`` 都不鉴权、恒回 200 —— 局域网里任何一个
      学生发一个 ``Host: 6.6.6.6:9`` 的匿名请求就能把这里污染掉，之后打的离线包
      会内嵌那个地址、发现应答也会报它，等于让学生替全机房挑服务器。
      （更可信的那一路是"从来源 IP 反推本机地址"，它由内核给出，伪造不了，
      在 :func:`discovery.describe_advertised_url` 里排在前面。）
    * 协议不直接读 ``X-Forwarded-Proto``：只有可信反向代理转来的才算数
      （见 :func:`discovery.external_scheme`），客户端自己写的不算。

    只记最后一个，不做多数投票：教师在考场上换一次网线（比如从 Wi-Fi 换到
    有线）之后，**新的那个**才是对的。
    """

    def learn(request: Request) -> None:
        host = (request.headers.get("host") or "").strip()
        if not host or _is_loopback_host(host):
            return
        new_hint = "%s://%s" % (discovery.external_scheme(ctx, host, request.url.scheme), host)
        if new_hint == ctx.public_url_hint:
            return
        ctx.public_url_hint = new_hint
        ctx.public_url_hint_own = lan.is_own_address(request.url.hostname or "")
        # **把算出来的地址直接打出来**：现场第一个问题永远是"这台服务端
        # 认为自己是哪个地址"，而它只在第一次从局域网打开界面之后才有值。
        # 顺带印出来源 —— 来源决定了这个地址有多可信，也决定了要不要改用
        # ALGOGAUGE_PUBLIC_URL 固定下来。变了才打，避免每翻一页刷一行。
        url, source = discovery.advertised_url_with_source(
            ctx, request.client.host if request.client else None
        )
        log.info("对外地址: %s（来源：%s）", url or "还没有", source)

    def capture_host(app: ASGIApp) -> ASGIApp:
        async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                await app(scope, receive, send)
                return
            # require_admin 往 request.state 上打的标记落在这同一个 dict 里
            state = scope.setdefault("state", {})

            async def watch(message: Message) -> None:
                if (
                    message["type"] == "http.response.start"
                    and message["status"] < 400
                    and state.get("admin_authenticated")
                ):
                    learn(Request(scope))
                await send(message)

            await app(scope, receive, watch)

        return middleware

    app.add_middleware(capture_host)


def _forbid_framing(app: FastAPI) -> None:
    """所有响应都不许别的网页放进框架里（§6.5）：管理端被套在别人的页面里，点的是什么自己看不出来。

    两个头都发：``frame-ancestors`` 是现行标准，考试机上的旧浏览器认 ``X-Frame-Options``。
    """
    extra = [(b"content-security-policy", b"frame-ancestors 'none'"), (b"x-frame-options", b"DENY")]

    def add_headers(inner: ASGIApp) -> ASGIApp:
        async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                await inner(scope, receive, send)
                return

            async def with_headers(message: Message) -> None:
                if message["type"] == "http.response.start":
                    message = dict(message, headers=list(message.get("headers") or []) + extra)
                await send(message)

            await inner(scope, receive, with_headers)

        return middleware

    app.add_middleware(add_headers)


def _is_loopback_host(host: str) -> bool:
    """``host`` 是不是本机自环（含端口）。"""
    name = host.rsplit(":", 1)[0].strip("[]").lower()
    return name in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or name.startswith("127.")


# --------------------------------------------------------------------------- #
# 公开端口（默认 80）
# --------------------------------------------------------------------------- #

#: 公开端口上**不该存在**的命名空间。
#:
#: 这里刻意用"挡住管理端"的黑名单，而不是"只放行考生页与装机页"的白名单：
#: 白名单漏一条的后果是**免登录的那两页悄悄坏掉** —— 现场看到的是一段 HTML、
#: 一个 404 或者一个转不完的圈，而没人会想到是端口门禁干的；黑名单漏一条的
#: 后果则只是多暴露一个接口，而那些接口自己都还有 ``require_admin`` 兜着。
#: 两侧都失败时，宁可失败在"多一道鉴权门"那一侧。
#:
#: ``/docs`` 与 ``/openapi.json`` 一起挡住：它们**不需要登录**就能列出全部管理
#: 接口，放在考生随手就能打开的地址上没有意义，只是白送一张接口地图。
_PUBLIC_PORT_HIDDEN = (
    "/api/v1/admin",
    # 评测机只连管理端口（§12）；公开端口是考生网段随手能打开的地址
    "/api/v1/judge",
    # 评测机程序与一键安装脚本（§12.10）
    "/judge/",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/healthz",
)

def _public_mode_script(app: FastAPI) -> str:
    """注入给前端的那一句：这一份 index.html 只提供考生页与装机页。

    为什么由**服务端**注入、而不是让前端自己数端口：前端只能从 ``location.port``
    猜，而那个数字要跟服务端实际绑上的端口对得上，等于把同一个事实定义两遍。
    端口 80 在浏览器里是省略的（``location.port === ""``），这个坑更是躲不掉。

    ``adminPort`` 是给装机命令用的：命令里那个地址会被写进那台机器、从此长期
    使用，所以它必须指向 **API 端口**，而不是教师恰好打开的这一页所在的端口
    （公开端口是个"方便用的"端口，可以关掉）。见 ``web/src/publicMode.ts``。
    """
    payload: dict = {"publicOnly": True}
    admin_port = getattr(app.state, "admin_port", None)
    if admin_port:
        payload["adminPort"] = admin_port
    payload.update(_server_url_flag(app))
    return _flag_script(payload)


def _server_url_flag(app: FastAPI) -> dict:
    """显式配置的对外地址，给装机命令与考生页网址用（§7.11）。

    反向代理后面，浏览器地址栏里的端口与服务端监听的端口没有关系，前端拼不出对的地址。
    """
    url = (app.state.ctx.settings.public_url or "").strip().rstrip("/")
    return {"serverUrl": url} if url else {}


def _flag_script(payload: dict) -> str:
    # separators 去掉空格：这句话在 HTML 里越短越好，也便于人肉核对。
    # "<" 转义：地址是操作员写的，但它进的是一段 <script>
    text = json.dumps(payload, separators=(",", ":")).replace("<", "\\u003c")
    return "<script>window.__SYNCOJ__=%s</script>" % text


def _public_port_of(request: Request) -> Optional[int]:
    """这个请求进的是公开端口吗？是的话返回那个端口号，否则 ``None``。

    **判据是"真的在这个端口上听着"，不是配置里写着的数字。** 两件事必须分开：
    :data:`Settings.public_port` 说的是"想开在哪"，而 ``serve`` 在绑不上 80 时会
    降级（见 ``cli._cmd_serve``）。降级之后 80 上没有任何监听，也就不该有任何
    请求被当成公开端口 —— 否则一台绑不上特权端口的服务端会把自己的管理界面
    一起挡掉，而现场只会看到"管理界面 404"。

    于是这个值由 ``serve`` 在启动时写进 ``app.state.public_port``，没写过就是
    ``None``（测试、``--factory`` 直接起、都不是公开端口）。
    """
    active = getattr(request.app.state, "public_port", None)
    if not active:
        return None
    return active if request.scope.get("server", ("", 0))[1] == active else None


def _install_public_port_gate(app: FastAPI) -> None:
    """在公开端口上挡掉管理端。

    用中间件而不是给每条路由加依赖：需要挡的是一个**前缀**（现在和以后所有
    管理接口），逐条挂依赖迟早会漏掉新加的那条 —— 而漏掉的那条正是没人记得
    去挂的那条。
    """

    def hide_admin(app: ASGIApp) -> ASGIApp:
        async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
            if (
                scope["type"] == "http"
                and _public_port_of(Request(scope))
                and scope["path"].startswith(_PUBLIC_PORT_HIDDEN)
            ):
                # 回 404 而不是 403：这个端口上**没有**这个接口，不是"你不配"。
                # 后者等于告诉你"管理接口在别处，去另一个端口试试"。
                await errors.error_response(404, "not_found", "Not Found")(scope, receive, send)
                return
            await app(scope, receive, send)

        return middleware

    app.add_middleware(hide_admin)


def _resign_releases(ctx: AppContext) -> None:
    """按当前签名格式重签库里已有的发布记录（启动时跑一次，幂等）。

    发布签名的对象从"只签 sha256"换成了 ``release_signing_message``（含版本号与
    大小）。库里旧格式签名的记录在新 Agent 上一律验不过 —— 教师看到的是"铺开了
    却没有一台升级"。PKCS#1 v1.5 签名是确定性的，所以每次启动都算一遍、只有不同
    才写回，不需要额外的"已迁移"标记。没配签名私钥就什么都不做（也签不了）。
    """
    if ctx.signing_key is None:
        return
    from sqlalchemy import select

    from .models import AgentRelease
    from .services.signing import b64url_encode, release_signing_message

    with ctx.db.session() as session:
        for row in session.execute(select(AgentRelease)).scalars():
            try:
                message = release_signing_message(row.version, row.sha256, int(row.size))
            except ValueError as exc:
                log.warning("发布记录 %s 无法按新格式重签（%s），保持原样", row.version, exc)
                continue
            signature = b64url_encode(ctx.signing_key.sign(message))
            if signature != row.signature:
                row.signature = signature
                log.info("发布记录 %s 已按新签名格式重签", row.version)


def _install_agent_body_limits(app: FastAPI) -> None:
    """Agent 的两个"大请求体"端点：按 ``Content-Length`` 在**读请求体之前**挡掉。

    FastAPI 解析 multipart / JSON 时会先把整个请求体收下来，处理函数里的大小检查
    来得太晚 —— 那时内存与临时文件已经被占满了。Agent 的凭据属于选手账号，选手
    读得到 token，所以这里按"对端不可信"设防：

    * 没有 ``Content-Length``（分块传输）一律拒收：Agent 从来都带长度，
      不带长度的只可能是别的东西；
    * 超过上限回 413（``payload_too_large``）。

    上限：上传 = ``max_upload_request_bytes``（曾经只是配置里的一个数，没有任何
    代码读它）；tick = ``max_tick_request_bytes``。
    """
    #: 路径 -> 配置项名。**每个请求现读**，不在装配时把数值抄下来。
    limits = {
        "/api/v1/agent/files": "max_upload_request_bytes",
        "/api/v1/agent/tick": "max_tick_request_bytes",
    }

    def limit_bodies(app: ASGIApp) -> ASGIApp:
        async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
            key = (
                limits.get(scope["path"])
                if scope["type"] == "http" and scope["method"] == "POST"
                else None
            )
            if key is not None:
                request = Request(scope)
                limit = int(getattr(request.app.state.ctx.settings, key))
                raw = request.headers.get("content-length")
                if raw is None or not raw.isdecimal():
                    refused = errors.error_response(411, "bad_request", "请求必须带 Content-Length")
                    await refused(scope, receive, send)
                    return
                if int(raw) > limit:
                    refused = errors.error_response(
                        413, "payload_too_large", "请求体 %s 字节，超过上限 %d" % (raw, limit)
                    )
                    await refused(scope, receive, send)
                    return
            await app(scope, receive, send)

        return middleware

    app.add_middleware(limit_bodies)


# --------------------------------------------------------------------------- #
# 管理界面
# --------------------------------------------------------------------------- #

#: 这些前缀下的路径由 API 自己处理，绝不能被 SPA 兜底吞掉。
#: 不加这道排除的话，打错一个接口路径会返回一段 HTML，排查起来很费劲。
_API_PREFIXES = ("api/", "docs", "redoc", "openapi.json", "healthz")


class _HashedAssets(StaticFiles):
    """构建产物目录：文件名带内容哈希，内容变了名字就变，浏览器可以一直用缓存。

    不带这个头时，每次打开页面都要为每个 JS / CSS 各回源问一次 304。

    构建时已经给较大的文本产物各压好一份 ``.gz``（``web/scripts/gzip-plugin.mjs``），
    浏览器收 gzip 就发它：体积约为原来的三分之一，运行时不花 CPU 去压。
    """

    def file_response(self, full_path: Any, stat_result: Any, scope: Any,
                      status_code: int = 200) -> Response:
        headers = Headers(scope=scope)
        packed = str(full_path) + ".gz"
        # 断点续传的区间是按原文件算的，不能拿压缩后的字节去切
        use_gzip = (
            _accepts_gzip(headers.get("accept-encoding", ""))
            and "range" not in headers
            and os.path.isfile(packed)
        )
        if use_gzip:
            response = super().file_response(packed, os.stat(packed), scope, status_code)
            response.headers["Content-Encoding"] = "gzip"
            media_type = mimetypes.guess_type(str(full_path))[0] or "application/octet-stream"
            if media_type.startswith("text/"):
                media_type += "; charset=utf-8"
            response.headers["Content-Type"] = media_type
        else:
            response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Vary"] = "Accept-Encoding"
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def _accepts_gzip(header: str) -> bool:
    """``Accept-Encoding`` 里有没有 gzip（``gzip;q=0`` 是明确不要）。"""
    for item in header.lower().split(","):
        name, _, params = item.partition(";")
        if name.strip() == "gzip":
            return params.replace(" ", "") not in ("q=0", "q=0.0", "q=0.00", "q=0.000")
    return False


def _frontend_enabled(settings: Settings) -> bool:
    dist = settings.web_dist
    return bool(dist and (dist / "index.html").is_file())


def _mount_frontend(app: FastAPI, settings: Settings) -> None:
    """托管前端产物并做 SPA 兜底。

    顺序很重要：**必须先注册 API 路由再挂兜底路由**。FastAPI 按注册顺序匹配，
    所以 /api/* 永远轮不到兜底处理。

    产物不存在时什么都不做 —— 前端没构建不该让服务端起不来，此时 /docs
    仍然可以交互。
    """
    dist = settings.web_dist
    if not _frontend_enabled(settings) or dist is None:
        log.info("未找到前端产物，仅提供 API（/docs 可交互）")
        return

    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", _HashedAssets(directory=str(assets)), name="assets")

    index_file = dist / "index.html"

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str, request: Request) -> Response:
        if full_path.startswith(_API_PREFIXES):
            # 是 API 路径却没被任何路由处理 = 真的不存在，别拿 HTML 糊弄调用方
            raise HTTPException(status_code=404, detail="Not Found")
        if _public_port_of(request):
            return Response(
                content=_public_index_html(index_file, _public_mode_script(request.app)),
                media_type="text/html",
                # 页面本身可以缓存，但**必须每次回源校验**：这个 HTML 里写着
                # 构建产物的 asset 文件名，前端一旦重新构建，缓存里的旧名字
                # 会指向一个不存在的文件 —— 表现是白屏。
                headers={"Cache-Control": "no-cache"},
            )
        flag = _server_url_flag(request.app)
        if flag:
            return Response(
                content=_public_index_html(index_file, _flag_script(flag)),
                media_type="text/html",
                headers={"Cache-Control": "no-cache"},
            )
        # 其余一律交给前端路由（history 模式需要这样兜底）。
        #
        # 这份 HTML 也要**每次回源校验**，理由与公开端口那份一样：它里面写着构建产物
        # 的 asset 文件名（`index-<hash>.js`），前端重新构建之后，浏览器缓存里的旧
        # HTML 会指向一个**已经不存在的**旧 chunk。真机上的表现不是白屏，而是"界面
        # 看着正常、但新加的功能一个都没有" —— 因为那一对 HTML/JS 是自洽的旧版本，
        # 于是人会以为是功能没做，而不是缓存没刷新。
        return FileResponse(index_file, headers={"Cache-Control": "no-cache"})

    log.info("管理界面已挂载: %s", dist)


def _public_index_html(index_file: Path, flag: str) -> str:
    """读 ``index.html``，在 ``</head>`` 前注入 ``flag``（见 :func:`_public_mode_script`）。

    每次请求都读盘：这个文件只有一两 KB，而缓存下来会在"前端重新构建之后
    服务端还端着旧 HTML"这件事上咬人 —— 那时页面会去加载一个已经不存在的
    asset 文件名，表现是白屏，而且重启服务端就好了，最难查的那一类。
    """
    html = index_file.read_text(encoding="utf-8")
    for marker in ("</head>", "</body>"):
        if marker in html:
            return html.replace(marker, flag + marker, 1)
    # 兜底：**追加到末尾，绝不前插**。任何内容出现在 <!doctype html> 之前都会让
    # 浏览器进 quirks 模式（页面布局莫名其妙地变），而插在末尾一样够用 ——
    # 这句是内联脚本、立刻执行，而应用自己的 <script type="module"> 是延迟执行的。
    return html + flag
