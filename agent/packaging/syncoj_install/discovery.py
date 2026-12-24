"""局域网发现服务端（UDP 广播 + 验签），装机时没给地址就靠它。"""

from __future__ import annotations

import json
import logging
import secrets
import socket
import time
from typing import List, NamedTuple, Optional

from .rsa import RSAPublicKey, _decode_signature, verify_pkcs1v15_sha256


# --------------------------------------------------------------------------- #
# 局域网发现（客户端，同样刻意自包含）
# --------------------------------------------------------------------------- #
#
# 安装器只在两处用得上它：``--from-server`` 没给地址时，以及写配置时包里没内嵌
# 地址。原来的实现 import 了 ``syncoj_agent.discovery``，同样会在"单文件安装器"
# 这个真实上下文里直接炸掉。
#
# 这里只重写**客户端**那一半：探测、验签、不猜歧义。协议常量必须与服务端
# ``syncoj_server/services/discovery.py`` 保持一致（互通性由两边各自的测试盯着）。

#: 探测报文的魔数与版本。
DISCOVERY_MAGIC = "syncoj"
DISCOVERY_PROTOCOL_VERSION = 1
DISCOVERY_MIN_PROBE_BYTES = 640
DISCOVERY_PORT = 45871
#: 探测文本前缀（与服务端共用一个字面量，跨协议隔离）。
DISCOVERY_SIGNATURE_PREFIX = "syncoj-discovery-v1"
#: 等应答的默认秒数。局域网往返是个位数毫秒。
DISCOVERY_TIMEOUT_SECONDS = 1.5
#: 一次最多看几个应答（防"被应答淹没"的上界，不是答案数量）。
DISCOVERY_MAX_REPLIES = 16

#: 与原 ``syncoj_agent.discovery`` 保持同样的诊断输出（没配 handler 时走
#: logging 的 lastResort，直接进 stderr）。现场排查靠它区分"没人应答"与
#: "有人应答但验签没过"。
log = logging.getLogger(__name__)


class DiscoveryOutcome(NamedTuple):
    """一次探测的结果。

    ``url`` 只有**恰好一个**验过签的答案时才非空。``candidates`` 用来解释为什么
    没定下来（两个服务端 = 歧义；空 = 没人应答）。
    """

    url: Optional[str]
    candidates: List[str]

    @property
    def ambiguous(self) -> bool:
        return len(self.candidates) > 1

    def explain(self) -> str:
        if self.url:
            return "找到服务端：%s" % self.url
        if self.ambiguous:
            return "局域网里有多个服务端都回了应答（%s）—— 需要显式指定地址" % (
                "、".join(self.candidates)
            )
        return "局域网里没有服务端应答"


def canonical_text(nonce: str, url: str) -> str:
    """要被签名的那段文本。**与服务端逐字节一致**。"""
    return "%s\n%s\n%s" % (DISCOVERY_SIGNATURE_PREFIX, nonce, url)


def build_probe(nonce: str, machine_id: str = "", min_bytes: int = DISCOVERY_MIN_PROBE_BYTES) -> bytes:
    """造探测报文，**带填充**凑到 ``min_bytes``。

    填充是协议的一部分：服务端立了一条"应答不得大于探测"的规矩来避免自己变成
    放大器，太短的探测它直接不理。
    """
    payload = {
        "syncoj": DISCOVERY_MAGIC,
        "v": DISCOVERY_PROTOCOL_VERSION,
        "nonce": nonce,
        "machine_id": machine_id,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(raw) < min_bytes:
        payload["pad"] = "0" * max(0, min_bytes - len(raw) - 12)
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    while len(raw) < min_bytes:
        payload["pad"] = str(payload.get("pad", "")) + "0" * (min_bytes - len(raw))
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return raw


def broadcast_targets(route_path: str = "/proc/net/route") -> List[str]:
    """往哪些地址喊。

    永远包含受限广播 ``255.255.255.255``。此外**在 Linux 上**从 ``/proc/net/route``
    读出各接口的子网广播地址 —— 有些考场的内网没有默认路由，受限广播不一定出得去。
    读不到（Windows、或被限制）时静默跳过：那不是错误。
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
            # 这两列是**小端**十六进制（内核按内存里的字节序直接打印）
            destination = int(fields[1], 16)
            mask = int(fields[7], 16)
        except ValueError:
            continue
        if mask == 0:
            continue  # 默认路由：它的"广播地址"没有意义
        network = destination & mask
        broadcast = network | (~mask & 0xFFFFFFFF)
        # 小端解析出来的整数要按小端还原成字节
        target = socket.inet_ntoa(broadcast.to_bytes(4, "little"))
        if target not in targets:
            targets.append(target)
    return targets


def machine_id_hint() -> str:
    """探测里带的主机名，纯为服务端日志好读。读不到就空着。"""
    try:
        return socket.gethostname()[:64]
    except OSError:  # pragma: no cover
        return ""


def parse_discovery_reply(raw: bytes, nonce: str, public_key: "RSAPublicKey") -> Optional[str]:
    """验一个应答；通过就返回它宣称的地址，否则 ``None``。

    四道都要过：能解析、随机数对得上、地址像样、**签名验得过**。少任何一道，
    这个应答都不能用来决定"把注册密钥发给谁"。
    """
    if len(raw) > 4096:  # pragma: no cover - 防御性
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("syncoj") != DISCOVERY_MAGIC:
        return None
    if payload.get("v") != DISCOVERY_PROTOCOL_VERSION:
        return None
    if payload.get("nonce") != nonce:
        # 重放：别人录下上一次的应答原样发过来，随机数就对不上了
        log.debug("发现应答的随机数对不上，忽略（可能是重放）")
        return None
    url = payload.get("url")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return None
    signature = _decode_signature(str(payload.get("sig") or ""))
    if signature is None:
        return None
    if not verify_pkcs1v15_sha256(
        public_key, canonical_text(nonce, url).encode("utf-8"), signature
    ):
        # 这是整套东西存在的理由：局域网里任何人想冒充服务端，都签不出这一段
        log.warning("发现应答的签名验不过，忽略：%s", url)
        return None
    return url.rstrip("/")


def discover(
    public_key: Optional["RSAPublicKey"],
    *,
    port: int = DISCOVERY_PORT,
    timeout: float = DISCOVERY_TIMEOUT_SECONDS,
    machine_id: str = "",
    targets: Optional[List[str]] = None,
) -> DiscoveryOutcome:
    """在局域网里找服务端。**不抛异常**，找不到就返回空结果。

    ``public_key`` 为 ``None``（机器上没装发布公钥）时直接返回空 —— 没有公钥就
    无法分辨"服务端"和"局域网里随便一个应答者"，那就不猜。
    """
    if public_key is None:
        log.info("没有发布公钥，跳过局域网发现（无法验证应答来源）")
        return DiscoveryOutcome(None, [])

    nonce = secrets.token_hex(16)
    probe = build_probe(nonce, machine_id=machine_id)
    destinations = list(targets) if targets else broadcast_targets()
    seen = {}  # type: dict
    deadline = time.monotonic() + max(0.05, timeout)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", 0))
        sent = 0
        for target in destinations:
            try:
                sock.sendto(probe, (target, port))
                sent += 1
            except OSError as exc:
                # 某个网段的广播发不出去很正常（没有到那个网段的路由），
                # 继续试下一个；全都发不出去才需要报出来。
                log.debug("向 %s 发探测失败：%s", target, exc)
        if not sent:
            log.warning(
                "局域网发现：没有一个地址能发出去（试过 %s）", ", ".join(destinations)
            )
            return DiscoveryOutcome(None, [])

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or len(seen) >= DISCOVERY_MAX_REPLIES:
                break
            sock.settimeout(remaining)
            try:
                raw, _peer = sock.recvfrom(4096)
            except socket.timeout:
                break
            except OSError as exc:  # pragma: no cover - 网卡没了之类
                log.warning("局域网发现：收应答失败：%s", exc)
                break
            url = parse_discovery_reply(raw, nonce, public_key)
            if url:
                seen[url] = seen.get(url, 0) + 1
    finally:
        sock.close()

    candidates = sorted(seen)
    if len(candidates) == 1:
        return DiscoveryOutcome(candidates[0], candidates)
    return DiscoveryOutcome(None, candidates)
