"""命令行入口。

    algogauge-server init          建库 + 建管理员（口令未给则随机生成并打印）
    algogauge-server serve         启动服务
    algogauge-server info          打印当前配置与统计
"""

from __future__ import annotations

import argparse
import csv
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import webbrowser
from datetime import timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from sqlalchemy import delete, func, select
from sqlalchemy.exc import OperationalError

from . import __version__, commands as command_names
from . import keys as keypaths
from .config import Settings
from .context import AppContext
from .judging import envnames, lan
from .models import (
    Admin,
    Agent,
    BootstrapKey,
    Contest,
    ContestStatus,
    EventLog,
    LoginTicket,
    Player,
    utcnow,
)
from .paths import slugify
from .services import backup, self_update
from .services.disk import format_bytes
from .services.player_no import player_no_problem
from .security import (
    hash_bootstrap_key,
    hash_password,
    hash_token,
    new_bootstrap_key,
    new_token,
)

__all__ = ["main"]

log = logging.getLogger("syncoj")


def _build_settings(args: argparse.Namespace) -> Settings:
    settings = Settings()
    if getattr(args, "data_root", None):
        from pathlib import Path

        settings.data_root = Path(args.data_root).expanduser().resolve()
    return settings


def _cmd_init(args: argparse.Namespace) -> int:
    settings = _build_settings(args)
    ctx = AppContext.create(settings)
    ctx.db.create_all()

    with ctx.db.session() as session:
        existing = session.query(Admin).filter(Admin.username == args.admin_user).one_or_none()
        if existing is not None:
            print("[=] 管理员 %s 已存在，未做改动" % args.admin_user)
        else:
            password = args.admin_password
            generated = False
            if not password:
                password = secrets.token_urlsafe(12)
                generated = True
            session.add(Admin(username=args.admin_user, password_hash=hash_password(password)))
            print("[+] 已创建管理员: %s" % args.admin_user)
            if generated:
                print()
                print("    初始口令: %s" % password)
                print("    （只显示这一次，请立即记录并自行修改）")
            print()

    print("[+] 数据目录: %s" % settings.data_root)
    print("[+] 数据库:   %s" % settings.db_path)
    print()
    release_state, bootstrap_state = _ensure_local_keys(ctx)
    print()
    print("下一步:")
    print("  1. algogauge-server serve --host 0.0.0.0 --port 8000")
    print("  2. 用 /api/v1/admin/login 登录，创建场次并导入名单（名单可复用）")
    if bootstrap_state == "no-dir":
        print("  3. 签发统一密钥: algogauge-server bootstrap-key issue --out /etc/algogauge/bootstrap.key")
    else:
        print("  3. 装机时让 Agent 读统一密钥（默认 /etc/algogauge/bootstrap.key，属主 root 0600）")
        print("     它就在 %s，装镜像时把这个文件放进去" % _bootstrap_key_display())
    print("  4. 机器装完 Agent 后会自动出现「配对码」，在管理界面「机器配对」页绑定选手")
    if release_state in ("created", "exists"):
        print("  5. 服务端已自动加载发布私钥，打包时公钥会随包带走:")
        print("     python agent/packaging/build_bundle.py")
    print("  6. 装机地址不用手填：界面「发布当前版本」会把本机看到的地址写进包；")
    print("     包是别处打的时候，机器会在局域网里广播着找一次（应答要验签）。")
    print("     考试机要经域名、端口映射访问时，才需要 serve --public-url 写明地址。")
    # 命令到这里就结束了，但连接池还攥着 syncoj.db。进程退出时操作系统会收拾，
    # 所以从前没人注意 —— 直到同一个进程里连着跑 init 和 db reset：Windows 上
    # 删不掉一个被打开的文件，于是 db reset 报"另一个程序正在使用此文件"。
    # 短命令显式归还句柄，读起来也更清楚。
    ctx.db.dispose()
    return 0


def _bootstrap_key_display() -> str:
    where = keypaths.key_dir_for_write()
    if where is None:  # pragma: no cover - 上面已经判过
        return "（未知）"
    return str(where / keypaths.BOOTSTRAP_KEY_NAME)


def _ensure_local_keys(ctx) -> "Tuple[str, str]":
    """补齐 ``.key/`` 下的两把密钥，返回 ``(发布密钥状态, 统一密钥状态)``。

    状态取值：``created`` / ``exists`` / ``no-dir`` / ``failed`` / ``skipped``，
    上层据此决定打印哪些"下一步" —— 已经有的东西不该再叫用户去创建一次。

    **只补缺，从不覆盖。** 轮换签名私钥会让所有已发布的签名失效，换统一密钥会
    让已经装好的镜像整批作废 —— 这两件事都必须是有人明确按键的，不能由一个
    初始化命令顺手做掉。
    """
    where = keypaths.key_dir_for_write()
    if where is None:
        print("[ ] 没有可用的密钥目录，跳过密钥生成")
        print("    原因：既没有设 %s，当前布局也不是源码仓库。" % keypaths.KEY_DIR_ENV)
        print("    影响：服务端不提供任何升级；装机需要手工指定统一密钥。")
        print("    要启用：set %s=<目录> 后重跑 init" % keypaths.KEY_DIR_ENV)
        return "no-dir", "no-dir"

    keypaths.ensure_key_dir(where)
    print("[+] 密钥目录: %s （0700）" % where)
    return _ensure_release_key(where), _ensure_bootstrap_key(ctx, where)


def _ensure_release_key(where: Path) -> str:
    """发布签名密钥对：缺私钥就生成，缺公钥就从私钥重导（不重签任何东西）。"""
    from .services.signing import DerError, generate_keypair, load_signing_key, openssl_available

    private = where / keypaths.RELEASE_SIGNING_KEY_NAME
    public = where / keypaths.RELEASE_PUBLIC_KEY_NAME

    if private.is_file():
        print("[=] 发布签名私钥已存在，未做改动: %s" % private)
        if not public.is_file():
            # 公钥丢了可以从私钥重新导出来 —— 它是派生品，不需要重签任何东西，
            # 所以这一步是安全的；私钥本身一个字节都不动。
            try:
                _write_public_key(public, load_signing_key(private))
            except Exception as exc:
                print("[!] 私钥在，但从它导出公钥失败：%s" % exc, file=sys.stderr)
                print("    自更新会保持关闭，直到公钥可读。", file=sys.stderr)
                return "failed"
            print("[+] 公钥缺失，已从私钥重新导出: %s" % public)
        return "exists"

    if not openssl_available():
        print("[!] 跳过发布签名密钥：找不到 openssl")
        print("    Debian/Ubuntu: apt install openssl，然后重跑 init")
        print("    影响：服务端不提供升级（这是安全的默认值，不是故障）。")
        return "skipped"

    try:
        key = generate_keypair(private)
    except (DerError, RuntimeError, OSError, FileExistsError) as exc:
        print("[!] 生成发布签名密钥失败：%s" % exc, file=sys.stderr)
        print("    自更新会保持关闭。", file=sys.stderr)
        return "failed"

    _write_public_key(public, key)
    print("[+] 已生成发布签名密钥: %s （0600）" % private)
    print("    公钥: %s" % public)
    return "created"


def _write_public_key(public: Path, key) -> None:
    """转交给 :func:`services.signing.write_public_key_json`。

    文件格式的定义在那边（Agent 读的是同一个文件），这里只留一个名字，好让
    下面那些调用点读起来仍然是"写公钥"而不是"写 JSON"，也免得这个格式将来
    只在某一处被改对。
    """
    from .services.signing import write_public_key_json

    write_public_key_json(public, key)
    try:
        os.chmod(str(public), 0o644)
    except OSError:
        pass


def _ensure_bootstrap_key(ctx, where: Path) -> str:
    """统一注册密钥：文件与库里的哈希**两边都要在**才算好。

    这里有个不显眼但会真出事的交叉点：密钥的明文在 ``.key/`` 里，而它的哈希在
    数据库里。``db reset`` 只删库、不碰 ``.key/``（这是对的，密钥不是数据），
    于是"文件还在、哈希没了"是个必然会出现的状态 —— 那时这把密钥在界面上
    看起来好好的，实际注册会被判成"密钥无效"。所以判据不是"文件在不在"，
    而是"文件里的这一把，库里登记了没有"。
    """
    from .models import BootstrapKey

    path = where / keypaths.BOOTSTRAP_KEY_NAME

    if not path.is_file():
        raw = new_bootstrap_key()
        keypaths.write_secret_text(path, raw + "\n")
        with ctx.db.session() as session:
            session.add(
                BootstrapKey(
                    key_hash=hash_bootstrap_key(raw),
                    label="init 自动签发",
                    note="由 algogauge-server init 生成在 %s" % where,
                )
            )
        print("[+] 已生成统一注册密钥: %s （0600）" % path)
        print("    明文只在这个文件里，库里只存哈希 —— 装镜像时带上它")
        return "created"

    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        print("[!] %s 是空的，未做改动" % path)
        print("    删掉它再跑一次 init 会重新生成一把。")
        return "failed"

    digest = hash_bootstrap_key(raw)
    with ctx.db.session() as session:
        rows = list(
            session.execute(select(BootstrapKey).where(BootstrapKey.key_hash == digest)).scalars()
        )

    if rows:
        state = "已吊销" if rows[0].revoked_at else "有效"
        print("[=] 统一注册密钥已登记（%s），未做改动: %s" % (state, path))
        if rows[0].revoked_at:
            # 明说一句：revoke 是有意的动作，init 不该把它悄悄撤销回来
            print("    这把密钥已被吊销，init 不会替你恢复它。要换一把就删掉文件再跑 init。")
            return "exists"
        return "exists"

    # 文件在、库里完全没有这个哈希：最可能是 db reset 之后。补登记，
    # 但要让人看见 —— 如果那把密钥是刚刚被有意吊销的，这条日志就是线索。
    with ctx.db.session() as session:
        session.add(
            BootstrapKey(
                key_hash=digest,
                label="init 补登记",
                note="文件已存在但库里没有这个哈希（多半是 db reset 之后）",
            )
        )
    print("[+] 统一注册密钥的哈希不在库里，已补登记: %s" % path)
    print("    若这把密钥是你刚有意吊销的，请到管理界面重新吊销一次。")
    return "created"


def _configure_logging(level: str) -> None:
    """让 ``syncoj`` 自己的日志出得来。

    **不配这一下的话，服务端所有 INFO 都不会显示。** uvicorn 的 ``log_config``
    只配置它自己的 logger（``uvicorn``、``uvicorn.error``…），而 Python 在
    "没有任何处理器"时用的最后那道兜底只放行 WARNING 以上 —— 于是
    "已载入发布签名私钥"、"局域网发现已启用"、"算衡启动，数据目录 …"
    这些**全是 INFO**，一条都看不见。

    这个坑是在端到端验证局域网发现时撞见的：机器那边收得到应答，服务端日志里
    却连一句"发现已启用"都没有 —— 而排查"机器找不到服务端"时，最该看的就是那句。

    ``disable_existing_loggers`` 在 uvicorn 的默认配置里就是 False，所以我们先挂
    的处理器不会被它去掉；这里仍只在**根上没有任何处理器**时动手，免得把调用方
    （比如 pytest）已经配好的日志盖掉。
    """
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=level.upper(),
            stream=sys.stderr,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
    logging.getLogger("syncoj").setLevel(level.upper())


def _listen_socket(host: str, port: int) -> socket.socket:
    """开一个监听用的 socket：**只绑定，不 listen**。

    为什么要自己绑：这台服务端要同时听两个端口（管理端口 + 公开端口），而
    ``uvicorn.run`` 只肯绑一个 —— 而且一旦传了 ``sockets=``，它连那一个都不绑了。
    所以两个都得在这里绑好，再整批交给 ``uvicorn.Server.run(sockets=...)``。

    只绑不 ``listen()``、也不设非阻塞：拿到已绑定的 socket 之后是 asyncio 在
    ``loop.create_server(sock=…)`` 里负责 ``listen()`` 与设非阻塞。这里多做一步
    反而会和它打架（那正是 uvicorn 自己 ``Config.bind_socket`` 的做法）。
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    return sock


def _warn_public_port_unavailable(port: int, admin_port: int) -> None:
    """绑不上公开端口时把两条修法说清楚。

    必须说：现场看到的只是"考生页打不开"，而根因是权限 —— 不提示的话没人会
    往这个方向想，只会去查网络和防火墙。而且这时**管理界面是完全正常的**，
    更容易让人以为前端出了问题。
    """
    print(
        "[!] 公开端口 %d 绑不上（当前身份没有绑定特权端口的权限）。" % port,
        file=sys.stderr,
    )
    print(
        "    管理界面照常，考生页与装机页要从 http://<本机地址>:%d/ 打开。" % admin_port,
        file=sys.stderr,
    )
    print("    两种修法，任选其一：", file=sys.stderr)
    print(
        "      1) 给服务进程绑定能力：systemd 里 AmbientCapabilities=CAP_NET_BIND_SERVICE"
        "（或 setcap 'cap_net_bind_service=+ep' <解释器>）；",
        file=sys.stderr,
    )
    print(
        "      2) 换一个非特权端口：ALGOGAUGE_PUBLIC_PORT=8080 algogauge-server serve …",
        file=sys.stderr,
    )


def _check_web_dist(settings: Settings, rebuild: bool = False) -> int:
    """前端构建过期时提示（``rebuild`` 时就地重建）。返回非 0 表示重建失败、应中止启动。"""
    from . import __version__, webdist

    status = webdist.check(settings.web_dist, __version__)
    if not status.stale:
        return 0
    if rebuild and status.web_root is not None:
        print("[!] 前端构建已过期（%s），开始重新构建 …" % status.reason, flush=True)
        code = webdist.build(status.web_root)
        if code != 0:
            print("错误：前端重新构建失败，未启动服务", file=sys.stderr)
        return code
    print("[!] 前端构建已过期（%s），管理界面仍是旧版本。" % status.reason, file=sys.stderr)
    if status.web_root is not None:
        print(
            "    重新构建：algogauge-server build-web，或启动时加 --rebuild-web"
            "（等价于在 %s 运行 npm ci 与 npm run build）" % status.web_root,
            file=sys.stderr,
        )
    else:
        print("    产物目录 %s：换用同版本的发布包，或改 ALGOGAUGE_WEB_DIST 指向新构建" % status.dist, file=sys.stderr)
    return 0


def _cmd_build_web(args: argparse.Namespace) -> int:
    from . import webdist

    dist = Settings().web_dist
    web_root = dist.parent if dist is not None and (dist.parent / "src").is_dir() else None
    if web_root is None:
        guess = Path(__file__).resolve().parents[2] / "web"
        web_root = guess if (guess / "src").is_dir() else None
    if web_root is None:
        print("错误：找不到前端源码目录（web/src）。发布包自带构建好的前端，不需要构建", file=sys.stderr)
        return 2
    install = True if args.install else None
    code = webdist.build(web_root, install=install)
    if code == 0:
        print("[+] 前端已构建：%s" % (web_root / "dist"))
    return code


def _online_warnings(public_url: str, host: str, port: int) -> List[str]:
    """部署到公网时两种会把口令与代码明文暴露出去的配法（§7.11）。"""
    parts = urllib.parse.urlsplit(public_url)
    if parts.scheme == "https":
        if host in ("127.0.0.1", "localhost", "::1"):
            return []
        return ["[!] 对外地址是 https，但 %d 端口仍在 %s 上明文监听。反向代理在本机时加 --host 127.0.0.1"
                % (port, host)]
    try:
        exposed = ipaddress.ip_address(parts.hostname or "").is_global
    except ValueError:
        return []
    if not exposed:
        return []
    return ["[!] 对外地址是公网 IP 且没有 HTTPS：登录口令、机器凭据与选手代码会明文经过公网 "
            "→ 见 docs/operate.md「部署到公网」"]


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    _configure_logging(args.log_level)
    command_names.migrate(self_updated=command_names.updated_from_old_name(self_update.Updater()))
    settings = _build_settings(args)
    # 让后台的发现应答器知道 HTTP 监听在哪个端口：它跑在任务里，拿不到命令行参数。
    # 而它要广播的地址必须带上这个端口，否则机器找得到服务端却连不上。
    settings.http_port = args.port
    settings.http_host = args.host
    if args.public_url:
        settings.public_url = args.public_url
    if settings.public_url:
        print("[i] 对外地址: %s（显式配置）" % settings.public_url)
        host = urllib.parse.urlsplit(settings.public_url).hostname or ""
        if re.match(r"^[0-9.]+$", host) and not lan.is_own_address(host):
            print("[!] %s 不是本机现在的地址。换了 IP 的话去掉 --public-url / ALGOGAUGE_PUBLIC_URL 再启动，"
                  "否则考试机与评测机会一直去连它；端口映射、反向代理不用管" % host, file=sys.stderr)
        for line in _online_warnings(settings.public_url, args.host, args.port):
            print(line, file=sys.stderr)
    elif args.host not in ("127.0.0.1", "localhost", "::1"):
        # 没显式配、又确实在对外监听：地址将从"教师浏览器用过的那个 Host"或
        # "请求来源反推"里学出来。这件事必须说出来 —— 否则"包里的地址是从哪来的"
        # 在现场是个谜。而且要说清**此刻还没有**：启动时确实不知道，第一次从局域网
        # 打开管理界面时才会打出一行"对外地址: …（来源：…）"。
        print(
            "[i] 对外地址: 还没有 —— 第一次从局域网打开管理界面时会算出并打印出来；"
            "在那之前向局域网通告本机各网卡的地址"
        )

    if _check_web_dist(settings, rebuild=args.rebuild_web) != 0:
        return 2

    # 用工厂模式，避免 import 时产生磁盘副作用
    from . import main as app_module

    app = app_module.create_app(settings)
    # 前端要用它把装机命令里的地址指向**API 端口**（而不是它恰好在的那个端口）：
    # 那个地址会被写进机器、从此长期使用，见 main._public_mode_script。
    app.state.admin_port = args.port

    try:
        listeners = [_listen_socket(args.host, args.port)]
    except OSError as exc:
        print("错误：%s:%d 起不来 —— %s" % (args.host, args.port, exc), file=sys.stderr)
        return 2

    public_bound: Optional[int] = None
    public_port = settings.public_port
    if public_port and public_port != args.port:
        try:
            listeners.append(_listen_socket(args.host, public_port))
            public_bound = public_port
        except PermissionError:
            _warn_public_port_unavailable(public_port, args.port)
        except OSError as exc:
            print(
                "[!] 公开端口 %d 起不来（%s）—— 考生页与装机页仍可从 %d 打开。"
                % (public_port, exc, args.port),
                file=sys.stderr,
            )
    elif public_port == args.port:
        print("[i] 公开端口与管理端口相同（%d）：不隔离端口，管理界面也从这里进。" % args.port)

    # 门禁的总开关就是这一个值：**真的在听着**才挡管理端（见 main._public_port_of）。
    # 绑不上、或公开端口就是管理端口时**不写它**，于是管理界面永远进得去 ——
    # 一个绑不上特权端口的服务端，不该顺带把自己的管理界面也关掉。
    if public_bound:
        app.state.public_port = public_bound
        print("[i] 考试机页面: http://%s/   （公开端口 %d；管理界面在 %d）" % (args.host, public_bound, args.port))

    config = uvicorn.Config(
        app,
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        access_log=not args.quiet_access,
        # **显式**设定空闲连接多久被服务端关掉。uvicorn 的默认是 5 秒，而 Agent 侧
        # 有一条配套规则：连接空闲超过 `IDLE_RECYCLE_SECONDS`（4 秒）就主动丢掉重开，
        # 免得请求正好撞上服务端关连接（真机上撞出过一条静默挂死 34 分钟的心跳）。
        # 两个数字是一个**契约**：这里必须**大于**Agent 那个阈值。
        # 65 秒的另一个好处：Agent 空闲心跳 30 秒一轮，连接能跨轮复用，
        # 不必每轮都做一次 TCP 握手。
        timeout_keep_alive=65,
    )
    server = uvicorn.Server(config)
    updater = app.state.ctx.updater

    def _exit_for_update() -> None:
        config.timeout_graceful_shutdown = self_update.GRACEFUL_SECONDS
        server.should_exit = True

    updater.request_exit = _exit_for_update
    try:
        server.run(sockets=listeners)
    finally:
        for sock in listeners:
            sock.close()
    if updater.pending is None:
        return 0
    # 服务已经停干净，这时换文件不会让新旧代码混在一个进程里（§7.6）
    self_update.apply_update(updater.pending)
    return _restart(args.raw_argv)


def _restart(raw_argv: List[str]) -> int:
    """用同样的参数重新启动自己（更新成功与否都要起来）。"""
    argv = self_update.restart_argv(raw_argv)
    sys.stdout.flush()
    sys.stderr.flush()
    if os.name == "nt":
        # Windows 的 exec 会另起进程并让控制台以为命令已结束：留在这里等它
        try:
            return subprocess.call(argv)
        except KeyboardInterrupt:
            return 0
    os.execv(argv[0], argv)
    return 1  # pragma: no cover - execv 不返回


def _cmd_info(args: argparse.Namespace) -> int:
    settings = _build_settings(args)
    ctx = AppContext.create(settings)
    ctx.db.create_all()
    agents = ctx.registry.all()
    with ctx.db.session() as session:
        contests = session.query(Contest).count()
        players = session.query(Player).count()
        admins = session.query(Admin).count()
    print("版本:       %s" % __version__)
    print("数据目录:   %s" % settings.data_root)
    print("数据库:     %s" % settings.db_path)
    print("场次/选手:  %d / %d" % (contests, players))
    print("管理员:     %d" % admins)
    print("在线 Agent: %d / %d" % (sum(1 for a in agents if a.online), len(agents)))
    return 0


def _cmd_genkey(args: argparse.Namespace) -> int:
    """生成发布签名密钥对。

    私钥留在服务端（用于签发升级包），公钥要分发到每台考试机的
    ``/etc/algogauge/release-key.pub.json`` —— 它就是 Agent 的信任锚。
    """
    from .services.signing import DerError, generate_keypair, openssl_available

    if not openssl_available():
        print(
            "错误：找不到 openssl。密钥生成依赖它（Miller-Rabin 与随机素数搜索是\n"
            "      极易写错的密码学代码，不适合自己实现）。\n"
            "      Debian/Ubuntu: apt install openssl",
            file=sys.stderr,
        )
        return 2

    out = Path(args.out).expanduser()
    if out.exists() and not args.force:
        print("错误：私钥已存在，拒绝覆盖: %s" % out, file=sys.stderr)
        print("      覆盖它会让所有已发布的签名失效。要强制覆盖请加 --force。", file=sys.stderr)
        return 2

    # 先生成到旁边再替换：生成失败（长度太短、磁盘满）时旧私钥原样还在
    fresh = out.with_name(".%s.%d.new" % (out.name, os.getpid()))
    try:
        key = generate_keypair(fresh, bits=args.bits)
        os.replace(str(fresh), str(out))
    except (DerError, RuntimeError, ValueError, OSError) as exc:
        print("生成失败：%s" % exc, file=sys.stderr)
        try:
            fresh.unlink()
        except OSError:
            pass
        return 1

    pub_path = Path(args.public_out) if args.public_out else out.with_suffix(".pub.json")
    _write_public_key(pub_path, key)

    print("[+] 私钥: %s  (权限 0600，绝不外传)" % out)
    print("[+] 公钥: %s" % pub_path)
    print("    密钥长度: %d 位    key_id: %s" % (key.bits, key.key_id))
    print()
    print("下一步:")
    print("  1. 服务端启动时带上私钥: ALGOGAUGE_RELEASE_KEY=%s algogauge-server serve" % out)
    print("  2. 把公钥分发到每台考试机: /etc/algogauge/release-key.pub.json")
    print("     并在 agent.ini 的 [upgrade] 段写 public_key = <该路径>")
    print("  3. 未配置这两项时自更新整体关闭 —— 这是安全的默认状态")
    return 0


def _cmd_contest(args: argparse.Namespace) -> int:
    """场次与选手的命令行管理。

    界面已经能做这些事，但脚本化部署（比如按名单批量建场次、从教务系统导出的
    CSV 直接灌进来）在命令行里更顺手，也不需要先起浏览器。
    """
    from .models import Contest, Player

    settings = _build_settings(args)
    ctx = AppContext.create(settings)
    ctx.db.create_all()
    action = args.contest_action

    if action == "list":
        with ctx.db.session() as session:
            contests = list(session.execute(select(Contest).order_by(Contest.id)).scalars())
            counts = dict(
                session.execute(
                    select(Player.contest_id, func.count(Player.id)).group_by(Player.contest_id)
                ).all()
            )
        if not contests:
            print("还没有任何场次。用 algogauge-server contest create --name <名称> 创建。")
            return 0
        print("%-4s %-20s %-24s %-10s %s" % ("ID", "标识", "名称", "状态", "选手数"))
        for contest in contests:
            print(
                "%-4d %-20s %-24s %-10s %d"
                % (
                    contest.id,
                    contest.slug,
                    contest.name[:24],
                    contest.status,
                    counts.get(contest.id, 0),
                )
            )
        return 0

    if action == "create":
        slug = slugify(args.slug or args.name, fallback="contest")
        status_value = args.status if args.status in ContestStatus.ALL else ContestStatus.DRAFT
        with ctx.db.session() as session:
            if session.execute(select(Contest).where(Contest.slug == slug)).scalar_one_or_none():
                print("错误：场次标识 %s 已存在" % slug, file=sys.stderr)
                return 1
            contest = Contest(slug=slug, name=args.name, status=status_value, note=args.note)
            session.add(contest)
            session.flush()
            print("[+] 已创建场次 #%d %s（标识 %s，状态 %s）"
                  % (contest.id, contest.name, contest.slug, contest.status))
        print()
        print("下一步:")
        print("  algogauge-server contest import-players --contest %s --file roster.csv" % slug)
        return 0

    if action == "import-players":
        with ctx.db.session() as session:
            contest = session.execute(
                select(Contest).where(Contest.slug == args.contest)
            ).scalar_one_or_none()
            if contest is None:
                print("错误：找不到场次 %s" % args.contest, file=sys.stderr)
                return 1

            try:
                rows = _read_roster(args.file)
            except (OSError, UnicodeDecodeError, csv.Error) as exc:
                reason = "不是 UTF-8 编码，另存为 UTF-8 的 CSV 再导入" if isinstance(exc, UnicodeDecodeError) else exc
                print("错误：读不了名单 %s：%s" % (args.file, reason), file=sys.stderr)
                return 1
            # 考号会拼进代码与成绩的目录名，和界面导入同一套规则；有一行不合格就整份不导
            problems = [text for text in (player_no_problem(row[0]) for row in rows) if text]
            if problems:
                for text in problems[:10]:
                    print("错误：%s" % text, file=sys.stderr)
                if len(problems) > 10:
                    print("错误：还有 %d 行编号不合格" % (len(problems) - 10), file=sys.stderr)
                return 1
            if not rows:
                print("错误：名单里没有可导入的选手（文件：%s）" % args.file, file=sys.stderr)
                return 1

            existing = {
                row.player_no: row
                for row in session.execute(
                    select(Player).where(Player.contest_id == contest.id)
                ).scalars()
            }
            added, updated = set(), set()  # 同一编号写了两行：后一行补充前一行，只算一人
            for player_no, name, seat, group in rows:
                row = existing.get(player_no)
                if row is None:
                    row = Player(contest_id=contest.id, player_no=player_no)
                    session.add(row)
                    existing[player_no] = row
                    added.add(player_no)
                elif player_no not in added:
                    updated.add(player_no)
                row.name = name or row.name
                row.seat = seat or row.seat
                row.group_name = group or row.group_name
            session.flush()
            print("[+] 场次 %s：新增 %d 名，更新 %d 名（共 %d）"
                  % (contest.slug, len(added), len(updated), len(added) + len(updated)))
        return 0

    print("未知子命令: %s" % action, file=sys.stderr)
    return 2


def _read_roster(path: str) -> List[tuple]:
    """读选手名单 CSV。

    列顺序：``选手编号,姓名,座位,分组``，只有编号必填。
    允许 ``#`` 开头的注释行与空行 —— 现场手写的名单经常带这些。
    """
    rows: List[tuple] = []
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        first_line = _first_data_line(handle)
        # 显式判定分隔符，不用 csv.Sniffer —— 它是启发式的，在两三行的小样本上
        # 会猜错（实测会把制表符分隔的名单猜成逗号，整行被当成一个编号）。
        # 名单通常只有几十行，猜错一次就得人工排查，不值得冒这个险。
        delimiter = "\t" if "\t" in first_line else ("," if "," in first_line else ";")

        handle.seek(0)
        for raw in csv.reader(handle, delimiter=delimiter):
            if not raw:
                continue
            first = (raw[0] or "").strip()
            if not first or first.startswith("#"):
                continue
            # 跳过表头（第一行写"选手编号/player_no"之类）
            if first.lower() in ("选手编号", "编号", "player_no", "playerno", "id"):
                continue
            cells = [(cell or "").strip() for cell in raw] + [""] * 4
            rows.append((cells[0], cells[1], cells[2], cells[3]))
    return rows


def _first_data_line(handle) -> str:
    """取第一行非空、非注释的内容，用于判定分隔符。"""
    for line in handle:
        text = line.strip()
        if text and not text.startswith("#"):
            return text
    return ""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="algogauge-server",
        description="算衡服务端",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--data-root", default=None, help="数据目录（默认 runtime/server）")
    parser.add_argument("--verbose", "-v", action="store_true", help="输出调试日志")

    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="初始化数据库与管理员")
    p_init.add_argument("--admin-user", default="admin")
    p_init.add_argument("--admin-password", default=None, help="留空则随机生成并打印")
    p_init.set_defaults(func=_cmd_init)

    p_serve = sub.add_parser("serve", help="启动服务")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument(
        "--public-url",
        default=None,
        help="一般不用填。考试机要经域名、端口映射或反向代理访问时，填那个地址，"
        "如 http://oj.example.com:8000；不要填会变的 IP。",
    )
    p_serve.add_argument(
        "--log-level",
        default="info",
        choices=["critical", "error", "warning", "info", "debug", "trace"],
    )
    p_serve.add_argument("--quiet-access", action="store_true", help="关闭访问日志")
    p_serve.add_argument(
        "--rebuild-web",
        action="store_true",
        help="前端构建过期（源码改过 / 版本不符）时先重新构建再启动（需要 npm）",
    )
    p_serve.set_defaults(func=_cmd_serve)

    p_web = sub.add_parser("build-web", help="构建前端（需要时先 npm ci，再 npm run build）")
    p_web.add_argument("--install", action="store_true", help="无论如何先 npm ci 重装依赖")
    p_web.set_defaults(func=_cmd_build_web)

    p_info = sub.add_parser("info", help="打印配置与统计")
    p_info.set_defaults(func=_cmd_info)

    p_admin = sub.add_parser("admin", help="管理员账号（列出、重置密码）")
    admin_sub = p_admin.add_subparsers(dest="admin_action", required=True)
    a_list = admin_sub.add_parser("list", help="列出管理员账号")
    a_list.set_defaults(func=_cmd_admin)
    a_reset = admin_sub.add_parser(
        "reset-password",
        help="重置密码：不给 --password 时在终端输入，非终端则随机生成并打印",
    )
    a_reset.add_argument("--user", default="admin", help="账号（默认 admin）")
    a_reset.add_argument("--password", default=None,
                         help="新密码（至少 8 个字符；会留在 shell 历史里，优先用交互输入）")
    a_reset.add_argument("--generate", action="store_true", help="随机生成新密码并打印")
    a_reset.set_defaults(func=_cmd_admin)

    p_login = sub.add_parser("login", help="在这台电脑上不输密码登录管理端（服务端要在运行）")
    p_login.add_argument("--user", default="admin", help="账号（默认 admin）")
    p_login.add_argument("--port", type=int, default=8000, help="serve 用的端口（默认 8000）")
    p_login.add_argument("--url", default=None,
                         help="链接里的地址，要在别的电脑上打开时填，如 http://10.0.0.5:8000")
    p_login.add_argument("--no-browser", action="store_true", help="只打印链接，不打开浏览器")
    p_login.add_argument("--wait", type=float, default=0, metavar="秒",
                         help="服务端还没起来时最多等多久（默认不等）")
    p_login.set_defaults(func=_cmd_login)

    p_db = sub.add_parser("db", help="数据库维护")
    db_sub = p_db.add_subparsers(dest="db_action", required=True)

    d_reset = db_sub.add_parser(
        "reset", help="删库重建（开发期用；会丢掉全部数据）"
    )
    d_reset.add_argument(
        "--yes", action="store_true", help="确认执行（不给就只打印会做什么）"
    )
    d_reset.add_argument(
        "--keep-admin", action="store_true", help="重建后保留原有管理员账号与口令"
    )
    d_reset.set_defaults(func=_cmd_db)

    p_backup = sub.add_parser("backup", help="整站备份与恢复（数据库、代码、下发文件、成绩、密钥）")
    backup_sub = p_backup.add_subparsers(dest="backup_action", required=True)
    k_create = backup_sub.add_parser("create", help="立即备份一次（服务端不必停）")
    k_list = backup_sub.add_parser("list", help="列出备份")
    k_restore = backup_sub.add_parser(
        "restore", help="校验一份备份并恢复（先停服务端；不加 --yes 只校验、不改动）"
    )
    k_restore.add_argument("name", nargs="?", default="latest", help="备份名，默认最近一份")
    k_restore.add_argument("--yes", action="store_true", help="确认恢复")
    k_restore.add_argument(
        "--skip-damaged", action="store_true", help="跳过备份里已损坏的内容，恢复其余的"
    )
    for command in (k_list, k_restore):
        command.add_argument(
            "--from", dest="source", default=None,
            help="备份目录（里面有 objects/ 的那一层），默认用这台服务端自己的",
        )
    for command in (k_create, k_list, k_restore):
        command.set_defaults(func=_cmd_backup)

    p_key = sub.add_parser("genkey", help="生成发布签名密钥对（自更新用）")
    p_key.add_argument(
        "--out",
        default="/etc/algogauge/release-key.pem",
        help="私钥输出路径（默认 /etc/algogauge/release-key.pem）",
    )
    p_key.add_argument("--public-out", default=None, help="公钥输出路径（默认同目录 .pub.json）")
    p_key.add_argument("--bits", type=int, default=2048, help="密钥长度，不得低于 2048")
    p_key.add_argument("--force", action="store_true", help="覆盖已存在的私钥")
    p_key.set_defaults(func=_cmd_genkey)

    p_contest = sub.add_parser("contest", help="场次与选手管理（脚本化部署用）")
    contest_sub = p_contest.add_subparsers(dest="contest_action", required=True)

    c_list = contest_sub.add_parser("list", help="列出全部场次")
    c_list.set_defaults(func=_cmd_contest)

    c_create = contest_sub.add_parser("create", help="创建场次")
    c_create.add_argument("--name", required=True, help="场次名称")
    c_create.add_argument("--slug", default=None, help="场次标识（默认从名称生成）")
    c_create.add_argument(
        "--status", default="running", choices=["draft", "running", "frozen", "closed"]
    )
    c_create.add_argument("--note", default=None)
    c_create.set_defaults(func=_cmd_contest)

    c_import = contest_sub.add_parser("import-players", help="从 CSV 导入/更新选手")
    c_import.add_argument("--contest", required=True, help="场次标识（slug）")
    c_import.add_argument(
        "--file", required=True, help="CSV 路径，列顺序：编号,姓名,座位,分组"
    )
    c_import.set_defaults(func=_cmd_contest)


    p_boot = sub.add_parser(
        "bootstrap-key",
        help="镜像内置的统一注册密钥（整间机房一份，配合短码配对使用）",
    )
    boot_sub = p_boot.add_subparsers(dest="bootstrap_action", required=True)

    b_issue = boot_sub.add_parser("issue", help="签发一把新密钥并打印（只显示一次）")
    b_issue.add_argument("--label", default=None, help="用途备注，例如「2025 机房镜像」")
    b_issue.add_argument("--note", default=None)
    b_issue.add_argument(
        "--expires-days", type=int, default=None, help="多少天后过期（默认不过期）"
    )
    b_issue.add_argument(
        "--out",
        default=None,
        help="同时写入这个文件（root 只读 0600），供装机脚本直接拷进镜像",
    )
    b_issue.set_defaults(func=_cmd_bootstrap_key)

    b_list = boot_sub.add_parser("list", help="列出全部密钥（只显示指纹，不显示明文）")
    b_list.set_defaults(func=_cmd_bootstrap_key)

    b_revoke = boot_sub.add_parser("revoke", help="吊销一把密钥（已注册的机器不受影响）")
    b_revoke.add_argument("--id", type=int, required=True, dest="key_id")
    b_revoke.set_defaults(func=_cmd_bootstrap_key)

    b_pending = boot_sub.add_parser("pending", help="列出还没配对的机器")
    b_pending.set_defaults(func=_cmd_bootstrap_key)

    return parser


def _cmd_bootstrap_key(args: argparse.Namespace) -> int:
    """统一注册密钥的签发、查看与吊销。

    **明文只在签发时打印一次**，之后库里只有哈希 —— 和注册码同一个规矩。
    丢了就再签一把，吊销旧的即可；已经注册好的机器不受影响（它们手里是
    各自的 token，不是这把密钥）。
    """
    from datetime import timedelta

    from .services.enrollment import fingerprint_duplicates

    settings = _build_settings(args)
    ctx = AppContext.create(settings)
    ctx.db.create_all()
    action = args.bootstrap_action

    if action == "issue":
        raw = new_bootstrap_key()
        expires_at = (
            utcnow() + timedelta(days=args.expires_days) if args.expires_days else None
        )
        with ctx.db.session() as session:
            key = BootstrapKey(
                key_hash=hash_bootstrap_key(raw),
                label=args.label or "",
                note=args.note,
                expires_at=expires_at,
            )
            session.add(key)
            session.flush()
            key_id = key.id

        if args.out:
            target = Path(args.out).expanduser()
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                # 只给 root 读：这把钥匙能注册整间机房，不该躺在选手读得到的地方。
                # 先建成 0600 再写内容，避免有一瞬间是宽权限。
                target.touch(mode=0o600, exist_ok=True)
                target.chmod(0o600)
                with target.open("w", encoding="utf-8", newline="\n") as _handle:
                    _handle.write(raw + "\n")
            except OSError as exc:
                print("错误：写入 %s 失败：%s" % (target, exc), file=sys.stderr)
                return 1
            print("[+] 已签发统一密钥 #%d，并写入 %s（0600）" % (key_id, target))
        else:
            print("[+] 已签发统一密钥 #%d" % key_id)
        print()
        print("  %s" % raw)
        print()
        print("  明文只显示这一次，库里只存哈希。装机时把它放进镜像：")
        print("    /etc/algogauge/bootstrap.key   （0600，属主 root）")
        print("  然后装 Agent 时带上 --bootstrap-key-file /etc/algogauge/bootstrap.key")
        return 0

    if action == "list":
        with ctx.db.session() as session:
            keys = list(
                session.execute(select(BootstrapKey).order_by(BootstrapKey.id)).scalars()
            )
        if not keys:
            print("还没有统一密钥。用 algogauge-server bootstrap-key issue 签发一把。")
            return 0
        print("%-4s %-24s %-8s %-20s %s" % ("ID", "用途", "用过", "最后使用", "状态"))
        for key in keys:
            state = "已吊销" if key.revoked_at else ("已过期" if _expired(key) else "有效")
            print(
                "%-4d %-24s %-8d %-20s %s"
                % (
                    key.id,
                    (key.label or "—")[:24],
                    key.use_count or 0,
                    _fmt(key.last_used_at),
                    state,
                )
            )
        return 0

    if action == "revoke":
        with ctx.db.session() as session:
            key = session.get(BootstrapKey, args.key_id)
            if key is None:
                print("错误：没有 #%d 这把密钥" % args.key_id, file=sys.stderr)
                return 1
            if key.revoked_at is not None:
                print("这把密钥已经是吊销状态。")
                return 0
            key.revoked_at = utcnow()
        print("[+] 已吊销统一密钥 #%d。已注册的机器不受影响。" % args.key_id)
        return 0

    if action == "pending":
        now = utcnow()
        with ctx.db.session() as session:
            agents = list(
                session.execute(
                    select(Agent)
                    .where(~Agent.bindings.any(), Agent.revoked_at.is_(None))
                    .order_by(Agent.last_seen_at.desc().nullslast(), Agent.id)
                ).scalars()
            )
            peers = fingerprint_duplicates(session)

        if peers:
            print("⚠ 克隆镜像告警：有机器共用同一个硬件指纹")
            for fingerprint, count in peers:
                print("    %s… 被 %d 台机器共用" % (fingerprint[:16], count))
            print()

        if not agents:
            print("没有待配对的机器。")
            return 0
        print("%-4s %-18s %-12s %-8s %s" % ("ID", "主机名", "机器编号", "配对码", "最后心跳"))
        for agent in agents:
            if agent.pair_code_expires_at is None:
                code_state = "—"
            else:
                left = int((agent.pair_code_expires_at - now).total_seconds())
                # 负数是"码过期了但机器还没被配对走"，直接显示过期，别印出 -320 秒。
                code_state = "已过期" if left <= 0 else "%d 秒" % left
            print(
                "%-4d %-18s %-12s %-8s %s"
                % (
                    agent.id,
                    (agent.hostname or "—")[:18],
                    (agent.machine_id or "—")[:12],
                    code_state,
                    _fmt(agent.last_seen_at),
                )
            )
        print()
        print("配对请到管理界面「机器配对」页：读机器桌面上的配对码，选中选手即可。")
        return 0

    print("错误：未知操作 %s" % action, file=sys.stderr)  # pragma: no cover
    return 2


def _expired(key) -> bool:
    return key.expires_at is not None and key.expires_at < utcnow()


def _fmt(value) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value else "—"


#: 交互输入 / --password 给的新密码至少这么长（随机生成的固定 16 个字符）
MIN_ADMIN_PASSWORD_LENGTH = 8


def _read_new_password(args: argparse.Namespace) -> Tuple[Optional[str], bool]:
    """新密码：``--password`` > 终端交互输入两次 > 随机生成。返回 ``(密码, 是否随机生成)``。

    密码不合要求时打印原因并返回 ``(None, False)``。
    """
    if args.password is not None:
        password = args.password
    elif sys.stdin.isatty() and not args.generate:
        import getpass

        password = getpass.getpass("新密码：")
        if password != getpass.getpass("再输一次："):
            print("错误：两次输入不一致", file=sys.stderr)
            return None, False
    else:
        return secrets.token_urlsafe(12), True
    if len(password) < MIN_ADMIN_PASSWORD_LENGTH:
        print("错误：密码至少 %d 个字符" % MIN_ADMIN_PASSWORD_LENGTH, file=sys.stderr)
        return None, False
    return password, False


def _cmd_admin(args: argparse.Namespace) -> int:
    """管理员账号：``list`` 列出账号；``reset-password`` 重置密码。

    重置密码只改口令（并重新启用被停用的账号），已登录的会话照常有效：能用控制台的人本身就可信。
    """
    settings = _build_settings(args)
    if not settings.db_path.is_file():
        print("错误：数据库不存在（%s），先运行 init" % settings.db_path, file=sys.stderr)
        return 1
    ctx = AppContext.create(settings)
    try:
        with ctx.db.session() as session:
            if args.admin_action == "list":
                rows = list(session.execute(select(Admin).order_by(Admin.id)).scalars())
                print("%-20s %-6s %s" % ("账号", "启用", "最近登录"))
                for row in rows:
                    print("%-20s %-6s %s" % (
                        row.username, "是" if row.is_active else "否",
                        row.last_login_at.strftime("%Y-%m-%d %H:%M") if row.last_login_at else "—",
                    ))
                return 0

            admin = session.execute(
                select(Admin).where(Admin.username == args.user)
            ).scalar_one_or_none()
            if admin is None:
                names = ", ".join(session.execute(select(Admin.username)).scalars()) or "（无）"
                print("错误：没有管理员 %s（现有：%s）" % (args.user, names), file=sys.stderr)
                return 1
            password, generated = _read_new_password(args)
            if password is None:
                return 1
            admin.password_hash = hash_password(password)
            admin.is_active = True
            session.add(EventLog(
                level="warning", category="admin_password_reset",
                message="控制台重置了管理员 %s 的密码" % admin.username,
            ))
    finally:
        ctx.db.dispose()
    print("[+] 已重置管理员 %s 的密码" % args.user)
    if generated:
        print()
        print("    新密码: %s" % password)
        print("    （只显示这一次）")
    return 0


#: ``login`` 生成的链接多久内有效（秒）
LOGIN_TICKET_SECONDS = 300


def _server_running(url: str) -> bool:
    """``url`` 上是不是有一台算衡服务端在应答。"""
    # 不走系统代理：要连的是本机
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url + "/healthz", timeout=3) as response:
            return "integration_api" in json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError):
        return False


def _can_open_browser() -> bool:
    """有没有图形界面。没有时 ``webbrowser`` 会在终端里起文字浏览器，或者什么都不做。"""
    if os.name == "nt" or sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _cmd_login(args: argparse.Namespace) -> int:
    """在服务端电脑上不输密码登录管理端：生成一次性链接并用浏览器打开（§6.3）。

    凭的是能写数据目录：做得到这一点的人本来就能重置密码。
    """
    settings = _build_settings(args)
    if not settings.db_path.is_file():
        print("错误：数据库不存在（%s），先运行 init" % settings.db_path, file=sys.stderr)
        return 1
    url = (args.url or "http://127.0.0.1:%d" % args.port).rstrip("/")
    deadline = time.monotonic() + args.wait
    while not _server_running(url):
        if time.monotonic() >= deadline:
            print("错误：%s 上没有运行中的服务端。先启动 serve；端口不是 %d 时加 --port"
                  % (url, args.port), file=sys.stderr)
            return 1
        time.sleep(0.5)

    raw = new_token()
    now = utcnow()
    ctx = AppContext.create(settings)
    try:
        with ctx.db.session() as session:
            admin = session.execute(
                select(Admin).where(Admin.username == args.user)
            ).scalar_one_or_none()
            if admin is None or not admin.is_active:
                print("错误：没有启用的管理员 %s（用 admin list 查看）" % args.user, file=sys.stderr)
                return 1
            session.execute(delete(LoginTicket).where(LoginTicket.expires_at < now))
            session.add(LoginTicket(
                admin_id=admin.id, token_hash=hash_token(raw),
                expires_at=now + timedelta(seconds=LOGIN_TICKET_SECONDS),
            ))
    except OperationalError as exc:
        print("错误：数据库写不进去或还没升级（%s）。先用现在这个版本启动一次服务端" % exc.orig, file=sys.stderr)
        return 1
    finally:
        ctx.db.dispose()

    # 放在 # 后面：这一段浏览器不会发给服务端，不进访问日志
    link = "%s/login#ticket=%s" % (url, raw)
    if not args.no_browser and _can_open_browser() and webbrowser.open(link):
        print("[+] 已在浏览器里打开管理端")
        return 0
    print("[+] 在浏览器里打开（%d 分钟内有效，只能用一次）:" % (LOGIN_TICKET_SECONDS // 60))
    print("    %s" % link)
    return 0


def _cmd_db(args: argparse.Namespace) -> int:
    """数据库维护。

    ``db reset`` 是**开发期**的逃生口：结构改动做一次性迁移太麻烦时，
    直接删库重建。它明确会丢数据 —— 所以默认只打印计划，要真跑得加 ``--yes``。

    为什么不做成"自动检测结构不一致就重建"：那会在生产环境里因为一次手误
    把整场比赛的数据抹掉，而**删库这件事必须是有人明确按下去的**。
    """
    settings = _build_settings(args)
    db_path = settings.db_path

    if args.db_action != "reset":  # pragma: no cover - argparse 已限定
        print("错误：未知的数据库操作 %s" % args.db_action, file=sys.stderr)
        return 2

    stash: List[Dict[str, object]] = []
    if args.keep_admin and db_path.is_file():
        # 趁库还在，把管理员账号捞出来 —— 重建之后不用再跑 init 设口令
        try:
            ctx = AppContext.create(settings)
            with ctx.db.session() as session:
                for admin in session.execute(select(Admin)).scalars():
                    stash.append(
                        {"username": admin.username, "password_hash": admin.password_hash}
                    )
            ctx.db.dispose()
        except Exception as exc:
            print("读取原管理员账号失败（将不会保留）：%s" % exc, file=sys.stderr)

    print("将要删除：%s" % db_path)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            print("           %s" % sidecar)
    if stash:
        print("将保留管理员账号：%s" % "、".join(str(item["username"]) for item in stash))

    if not args.yes:
        print()
        print("这是**只打印计划**。确认要丢数据就加 --yes：")
        print("    algogauge-server db reset --yes")
        return 0

    lock = backup.serve_lock(settings)
    if not lock.acquire():
        print("错误：服务端还在运行（或正在恢复备份）。先停掉它再重建数据库", file=sys.stderr)
        return 1
    try:
        return _reset_db(settings, stash)
    finally:
        lock.release()


def _reset_db(settings: Settings, stash: List[Dict[str, object]]) -> int:
    db_path = settings.db_path
    removed = 0
    for target in [db_path] + [Path(str(db_path) + s) for s in ("-wal", "-shm")]:
        if target.exists():
            try:
                target.unlink()
                removed += 1
            except OSError as exc:
                print("删除 %s 失败：%s" % (target, exc), file=sys.stderr)
                return 1

    ctx = AppContext.create(settings)
    ctx.db.create_all()
    if stash:
        with ctx.db.session() as session:
            for item in stash:
                session.add(
                    Admin(username=item["username"], password_hash=item["password_hash"])
                )
    ctx.db.dispose()

    print("[+] 已重建数据库（删除 %d 个文件）" % removed)
    if not stash:
        print("下一步：algogauge-server init --admin-user admin")
    return 0


def _cmd_backup(args: argparse.Namespace) -> int:
    """整站备份（§7.7）。恢复不加 ``--yes`` 时只校验并打印计划，与 ``db reset`` 一个约定。"""
    settings = _build_settings(args)
    owner_problem = _wrong_account(settings)
    if owner_problem and args.backup_action != "list":
        print("错误：%s" % owner_problem, file=sys.stderr)
        return 2
    try:
        if args.backup_action == "create":
            return _backup_create(settings)
        root = Path(args.source).expanduser() if args.source else settings.backup_root
        if args.backup_action == "list":
            return _backup_list(root)
        return _backup_restore(settings, root, args)
    except backup.BackupError as exc:
        print("错误：%s" % exc.detail, file=sys.stderr)
        return 1


def _wrong_account(settings: Settings) -> Optional[str]:
    """root 写出来的文件，用专用账号跑的服务端打不开；宁可先拦下来。"""
    if os.name == "nt" or os.geteuid() != 0 or not settings.data_root.is_dir():
        return None
    uid = settings.data_root.stat().st_uid
    if uid == 0:
        return None
    return "数据目录属于另一个账号（uid %d），请用它运行：sudo -u '#%d' …" % (uid, uid)


def _backup_create(settings: Settings) -> int:
    values = dict(backup.DEFAULTS)
    if settings.db_path.is_file():
        ctx = AppContext.create(settings)
        try:
            with ctx.db.session() as session:
                values = backup.load_settings(session)
        finally:
            ctx.db.dispose()
    summary = backup.create_backup(settings, "manual", values["keep"], values["include_keys"])
    print("[+] 已备份: %s" % (settings.backup_root / summary["name"]))
    print("    %d 个文件，共 %s，新增 %s" % (
        summary["files"], format_bytes(summary["bytes"] + summary["db_bytes"]), format_bytes(summary["added_bytes"]),
    ))
    print("    密钥: %s" % ("、".join(summary["keys"]) or "没有放进去"))
    for problem in summary["problems"]:
        print("[!] %s" % problem, file=sys.stderr)
    if backup.same_disk(settings):
        print("[!] 备份与数据在同一块磁盘上，用 ALGOGAUGE_BACKUP_DIR 换到另一块盘", file=sys.stderr)
    return 0


def _backup_list(root: Path) -> int:
    items = backup.list_backups(root)
    print("备份目录: %s" % root)
    if not items:
        print("还没有备份。")
        return 0
    print("%-26s %-8s %10s %8s  %s" % ("名称", "版本", "大小", "文件数", "密钥"))
    for item in items:
        print("%-26s %-8s %10s %8d  %s" % (
            item["name"], item["version"], format_bytes(item["bytes"] + item["db_bytes"]), item["files"],
            "有" if item["keys"] else "无",
        ))
    return 0


def _backup_restore(settings: Settings, root: Path, args: argparse.Namespace) -> int:
    snapshot = backup.find(root, args.name)
    print("正在校验 %s …" % snapshot, flush=True)
    manifest, damaged = backup.verify(snapshot)
    print("备份:     %s（算衡 %s，%s）" % (snapshot.name, manifest["version"], manifest["created_at"]))
    print("内容:     %d 个文件，%s" % (
        manifest["files"], format_bytes(manifest["bytes"] + manifest["db_bytes"])
    ))
    print("密钥:     %s" % ("、".join(manifest["keys"]) or "这份备份里没有"))
    print("恢复到:   %s" % settings.data_root)
    if damaged:
        print("[!] 有 %d 份内容已损坏或缺失，例如 %s" % (len(damaged), damaged[0]), file=sys.stderr)
        if not args.skip_damaged:
            print("    跳过它们恢复其余的：加 --skip-damaged", file=sys.stderr)
            return 1
    if not args.yes:
        print()
        print("校验通过，还没有改动任何文件。停掉服务端后加 --yes 恢复；现有数据会挪到 before-restore-<时间>/。")
        return 0
    result = backup.restore(settings, snapshot, manifest, skip=damaged)
    print("[+] 已恢复。原来的数据在 %s，确认无误后可以删掉" % result["previous"])
    if result["key_dir"] is not None:
        print("[+] 密钥目录: %s" % result["key_dir"])
    elif manifest["keys"]:
        print(
            "[!] 不知道密钥该放哪，没有恢复：设 ALGOGAUGE_KEY_DIR，再从 %s 里拷过去" % (snapshot / "keys"),
            file=sys.stderr,
        )
    print("下一步：启动服务端；数据库结构较旧时会自动升级")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    adopted = envnames.adopt_legacy()  # 在读任何设置之前
    if adopted:
        print("[!] " + envnames.notice(adopted), file=sys.stderr)
    parser = build_parser()
    args = parser.parse_args(argv)
    args.raw_argv = list(sys.argv[1:] if argv is None else argv)
    logging.basicConfig(
        # 默认 WARNING：CLI 的输出是给人看的（表格、注册码），不该被
        # "未配置签名私钥"这类例行 INFO 淹掉。要看细节加 -v。
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
