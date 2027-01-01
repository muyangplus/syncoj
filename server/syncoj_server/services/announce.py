"""服务端主动通告（§11）：服务端在局域网里喊"我在这儿"，机器听到后自己来核实。

与 :mod:`.discovery` 方向相反：那边是**机器问、服务端答**（机器给随机数，应答签名）；
这边是**服务端单方面喊**。单方面发出的东西没有机会带上对方的随机数，签名再强也挡不住
**重放** —— 有人录下一条真通告，等那个 IP 被 DHCP 分给自己的机器后再放出来。所以：

* 通告**不签名**，只是一条线索：``{"syncoj", "v", "kind": "announce", "url", "key_id", "boot_id"}``；
* 机器听到后到通告里的地址上做**挑战应答**：``GET <url>/api/v1/agent/whoami?nonce=<机器现生成>``，
  服务端用发布私钥签 ``syncoj-announce-v1\\n<nonce>\\n<url>``，验过才切换（见 ``api/agent.py``）；
  请求带 ``v=2`` 时签 ``syncoj-announce-v2\\n<nonce>\\n<url>\\n<server_uuid>``，机器只切到
  它记住的那个实例 ID。

通告本身被伪造、被重放，都只会让机器多发一次 HTTP 请求。

**什么时候喊**：启动后前 10 分钟每 30 秒一次（考场里服务端通常先开、考试机陆续开机），
之后每 5 分钟一次；本机多了新地址（换了 IP）时立即喊、并重新算这 10 分钟；管理端
「召集机器」随时立即喊一次。报文 < 200 字节、不需要应答，
没有放大面（机器的回应是一次 HTTP 请求，不是 UDP 回包）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import socket
import threading
import time
from typing import List, Optional

from typing import TYPE_CHECKING

from ..judging import lan
from .discovery import MAGIC, PROTOCOL_VERSION, describe_advertised_url

if TYPE_CHECKING:  # pragma: no cover
    from ..context import AppContext

log = logging.getLogger(__name__)

#: 挑战应答签名对象的版本前缀：与发现（``syncoj-discovery-v1``）、发布签名都不同，
#: 一个场景的签名搬不到另一个场景里用。
ANNOUNCE_SIGNATURE_PREFIX = "syncoj-announce-v1"
#: v2 带上服务端实例 ID（``server_uuid``）：机器只切到它记住的那一台
ANNOUNCE_SIGNATURE_PREFIX_V2 = "syncoj-announce-v2"

#: 通告端口。与发现端口分开：发现端口是服务端在听，这个端口是**机器**在听。
DEFAULT_ANNOUNCE_PORT = 45872

#: 前 10 分钟每 30 秒一次，之后每 5 分钟一次
FAST_INTERVAL_SECONDS = 30.0
FAST_PERIOD_SECONDS = 600.0
SLOW_INTERVAL_SECONDS = 300.0

#: 多久看一次本机的地址变没变
ADDRESS_CHECK_SECONDS = 5.0

#: 机器那边收的上限（与 Agent 一致）；超过它的通告不发
MAX_ANNOUNCE_BYTES = 512


def challenge_text(nonce: str, url: str) -> str:
    """挑战应答要签的那段文本。**两边必须逐字节一致**。"""
    return "%s\n%s\n%s" % (ANNOUNCE_SIGNATURE_PREFIX, nonce, url)


def challenge_text_v2(nonce: str, url: str, server_uuid: str) -> str:
    """v2：连服务端实例 ID 一起签（请求带 ``v=2`` 时）。前缀不同，与 v1 签名互不可搬。"""
    return "%s\n%s\n%s\n%s" % (ANNOUNCE_SIGNATURE_PREFIX_V2, nonce, url, server_uuid)


def build_announcement(url: str, key_id: str, boot_id: str) -> Optional[bytes]:
    payload = {
        "syncoj": MAGIC,
        "v": PROTOCOL_VERSION,
        "kind": "announce",
        "url": url,
        "key_id": key_id,
        "boot_id": boot_id,
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return raw if len(raw) <= MAX_ANNOUNCE_BYTES else None


def broadcast_targets(route_path: str = "/proc/net/route") -> List[str]:
    """受限广播 + Linux 上各接口的子网广播（读 ``/proc/net/route``）。

    与 Agent 的 ``discovery.broadcast_targets`` 同一个判据，但**各写一份**：服务端不 import
    Agent 的代码（见 ``services/packaging.py`` 的说明）。
    """
    targets = ["255.255.255.255"]
    try:
        with open(route_path, "r", encoding="ascii") as handle:
            lines = handle.read().splitlines()[1:]
    except OSError:
        return targets
    for line in lines:
        fields = line.split()
        if len(fields) < 8:
            continue
        try:
            destination = int(fields[1], 16)
            mask = int(fields[7], 16)
        except ValueError:
            continue
        if mask == 0:
            continue
        broadcast = (destination & mask) | (~mask & 0xFFFFFFFF)
        # /proc/net/route 是小端
        target = socket.inet_ntoa(broadcast.to_bytes(4, "little"))
        if target not in targets and not target.startswith("127."):
            targets.append(target)
    return targets


class Announcer:
    """通告的状态：本次启动的 ``boot_id``、"立即喊一次"的请求、上一次喊的结果。

    管理端接口跑在线程池里，后台任务跑在事件循环里，所以"立即喊一次"用
    :class:`threading.Event` 传过去。
    """

    def __init__(self) -> None:
        self.boot_id = secrets.token_hex(8)
        self.started_at = time.monotonic()
        self._now = threading.Event()
        self.last_sent_at: Optional[float] = None
        self.last_url: Optional[str] = None
        self.last_error: Optional[str] = None

    def renew(self) -> None:
        """换了地址：换新 ``boot_id``（机器对同一个 ``boot_id`` 只理一次），重新进入前 10 分钟的节奏。"""
        self.boot_id = secrets.token_hex(8)
        self.started_at = time.monotonic()

    def boot_id_for(self, url: str) -> str:
        """多网卡时每个地址一个 ``boot_id``：机器先听到一个够不着的地址，也不妨碍它再理下一个。"""
        return hashlib.sha256(("%s\n%s" % (self.boot_id, url)).encode("utf-8")).hexdigest()[:16]

    def request_now(self) -> None:
        self._now.set()

    def take_request(self) -> bool:
        if self._now.is_set():
            self._now.clear()
            return True
        return False

    def interval(self, now: Optional[float] = None) -> float:
        elapsed = (now if now is not None else time.monotonic()) - self.started_at
        return FAST_INTERVAL_SECONDS if elapsed < FAST_PERIOD_SECONDS else SLOW_INTERVAL_SECONDS


def announce_once(ctx: "AppContext", announcer: Announcer, sock: socket.socket) -> bool:
    """喊一次。有明确的对外地址（§7.3）就喊它；没有就从每块网卡喊那块网卡自己的地址。

    后一种是服务端刚重启、或者刚换了 IP 的时候：还没有人用新地址打开过管理界面。机器会到那个
    地址上核实，所以喊错一个（虚拟网卡之类）只浪费一次请求。
    """
    url = describe_advertised_url(ctx)
    if url is None:
        urls = _announce_own_addresses(ctx, announcer)
        if urls:
            announcer.last_sent_at = time.time()
            announcer.last_url = "、".join(urls)
            announcer.last_error = None
            return True
        announcer.last_error = "不知道自己的对外地址（设 ALGOGAUGE_PUBLIC_URL，或先用浏览器打开一次管理界面）"
        return False
    key_id = getattr(ctx.signing_key, "key_id", "") or ""
    raw = build_announcement(url, key_id, announcer.boot_id)
    if raw is None:
        announcer.last_error = "通告超长（地址太长）"
        return False
    sent = 0
    for target in broadcast_targets():
        try:
            sock.sendto(raw, (target, ctx.settings.announce_port))
            sent += 1
        except OSError as exc:
            log.debug("通告发往 %s 失败：%s", target, exc)
    if not sent:
        announcer.last_error = "所有广播地址都发送失败"
        return False
    announcer.last_sent_at = time.time()
    announcer.last_url = url
    announcer.last_error = None
    return True


def _own_routes(ctx: "AppContext") -> List[lan.Route]:
    """服务端在听的那些局域网地址；只听本机时没有。"""
    host = ctx.settings.http_host
    found = lan.routes()
    return found if host in ("0.0.0.0", "::", "") else [route for route in found if route.address == host]


def _announce_own_addresses(ctx: "AppContext", announcer: Announcer) -> List[str]:
    key_id = getattr(ctx.signing_key, "key_id", "") or ""
    sent = []
    for route in _own_routes(ctx):
        url = "http://%s:%d" % (route.address, ctx.settings.http_port)
        raw = build_announcement(url, key_id, announcer.boot_id_for(url))
        if raw is None:  # pragma: no cover - IP 地址不会超长
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind((route.address, 0))
                for target in route.targets:
                    sock.sendto(raw, (target, ctx.settings.announce_port))
            except OSError as exc:
                log.debug("从 %s 通告失败：%s", route.address, exc)
                continue
        sent.append(url)
    return sent


async def run_announcer(ctx: "AppContext") -> None:
    """后台任务：按节奏喊，或者被「召集机器」叫醒立即喊。"""
    settings = ctx.settings
    announcer = ctx.announcer
    if not settings.announce_enabled:
        announcer.last_error = "已关闭（ALGOGAUGE_ANNOUNCE=0）"
        log.info("服务端主动通告已关闭（ALGOGAUGE_ANNOUNCE=0）")
        return
    if ctx.signing_key is None:
        # 机器那边要用发布公钥验挑战应答；没有私钥就签不出来，喊了也没人会信
        announcer.last_error = "没有发布签名私钥"
        log.info("服务端主动通告未启用：没有发布签名私钥")
        return

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    log.info("服务端主动通告已启用：UDP %d（boot_id=%s）", settings.announce_port, announcer.boot_id)
    try:
        loop = asyncio.get_running_loop()
        next_at = check_at = time.monotonic()
        known = None
        while True:
            now = time.monotonic()
            if now >= check_at:
                # 查主机名可能慢，放线程池里，别卡住事件循环
                current = {route.address for route in await loop.run_in_executor(None, _own_routes, ctx)}
                if known is not None and current - known:
                    log.warning("本机地址变了：%s → %s，重新通告",
                                "、".join(sorted(known)) or "（没有）", "、".join(sorted(current)))
                    announcer.renew()
                    next_at = now
                known = current
                check_at = time.monotonic() + ADDRESS_CHECK_SECONDS
            if announcer.take_request() or now >= next_at:
                if announce_once(ctx, announcer, sock):
                    log.debug("已通告 %s", announcer.last_url)
                else:
                    log.debug("这一轮没有通告：%s", announcer.last_error)
                next_at = time.monotonic() + announcer.interval()
            await asyncio.sleep(1.0)
    finally:
        sock.close()
