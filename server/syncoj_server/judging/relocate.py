"""评测机找回换了地址的服务端（§12.24）。

服务端的 IP 是自动分配的，换了之后评测机手里的地址就失效了。连着几次连不上时：

1. 先看服务端是不是就在本机（``127.0.0.1``，同一个端口），再往局域网里广播探测（与考试机同一个
   UDP 端口、同一种报文，§7.3）。应答**只当线索**，不看它的签名：评测机手里没有发布公钥。
2. 逐个地址做**挑战应答** ``GET <地址>/api/v1/judge/whoami?nonce=…&worker=…``，**不带令牌**。
   对面用"这台评测机的令牌的哈希"算 HMAC —— 只有签发过这个令牌的服务端才算得出来，隔壁考场的
   服务端、冒充的程序都不行。
3. 改用**应答里**的地址，不是问的那个地址：有人把请求转给真服务端，拿到的也只会指回真服务端。

新地址只在本进程内生效，不改启动参数。只用标准库。
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import logging
import secrets
import socket
import time
import urllib.parse
import urllib.request
from typing import List, Optional

from . import lan

log = logging.getLogger("syncoj.judge")

DISCOVERY_PORT = 45871
#: 探测报文：字段与最小长度同 ``services/discovery.py``（太短的服务端不答），有测试对账
MAGIC = "syncoj"
PROTOCOL_VERSION = 1
MIN_PROBE_BYTES = 640
PROBE_SECONDS = 1.5
#: 一次最多核实几个地址：有人在局域网里乱答时，不能把评测机一直拖在这里
MAX_CANDIDATES = 8
CHALLENGE_TIMEOUT_SECONDS = 4.0
MAX_REPLY_BYTES = 8192

WHOAMI_PREFIX = "syncoj-judge-whoami-v1"
WORKER_KEY_PREFIX = "syncoj-judge-worker-v1"


def token_digest(token: str) -> str:
    """与服务端 ``security.hash_token`` 相同：库里存的就是它，双方拿它当 HMAC 密钥。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def worker_key(digest: str) -> str:
    """问的时候报的"我是哪台评测机"。由令牌哈希再哈希得来，推不回令牌，也推不回 HMAC 密钥。"""
    return hashlib.sha256(("%s\n%s" % (WORKER_KEY_PREFIX, digest)).encode("utf-8")).hexdigest()[:32]


def whoami_mac(digest: str, nonce: str, url: str) -> str:
    text = "%s\n%s\n%s" % (WHOAMI_PREFIX, nonce, url)
    return hmac.new(digest.encode("ascii"), text.encode("utf-8"), hashlib.sha256).hexdigest()


def is_loopback(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in ("localhost", "::1") or host.startswith("127.")


def _valid_url(value: object) -> bool:
    if not isinstance(value, str) or len(value) > 256 or any(ch.isspace() for ch in value):
        return False
    try:
        parts = urllib.parse.urlsplit(value)
        return parts.scheme in ("http", "https") and bool(parts.hostname) and (parts.port or 1) > 0
    except ValueError:
        return False


def build_probe(nonce: str) -> bytes:
    payload = {"syncoj": MAGIC, "v": PROTOCOL_VERSION, "nonce": nonce,
               "machine_id": socket.gethostname()[:64], "pad": ""}
    size = len(json.dumps(payload).encode("utf-8"))
    payload["pad"] = "0" * max(0, MIN_PROBE_BYTES - size)
    return json.dumps(payload).encode("utf-8")


def ask_lan(port: int = DISCOVERY_PORT, seconds: float = PROBE_SECONDS) -> List[str]:
    """广播一次，返回应答里的地址（没核实过）。"""
    nonce = secrets.token_hex(16)
    probe = build_probe(nonce)
    found = []  # type: List[str]
    socks = []
    try:
        for route in lan.routes():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            socks.append(sock)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind((route.address, 0))
                sock.settimeout(0.05)
            except OSError as exc:
                log.debug("从 %s 发不了探测：%s", route.address, exc)
                continue
            for target in route.targets:
                try:
                    sock.sendto(probe, (target, port))
                except OSError as exc:
                    log.debug("向 %s 发探测失败：%s", target, exc)
        deadline = time.monotonic() + seconds
        while socks and time.monotonic() < deadline and len(found) < MAX_CANDIDATES:
            for sock in socks:
                try:
                    raw = sock.recvfrom(4096)[0]
                    payload = json.loads(raw.decode("utf-8"))
                except (OSError, ValueError):  # 超时、网卡没了、不是 JSON
                    continue
                if not isinstance(payload, dict) or payload.get("nonce") != nonce:
                    continue
                url = payload.get("url")
                if _valid_url(url) and url.rstrip("/") not in found:
                    found.append(url.rstrip("/"))
    finally:
        for sock in socks:
            sock.close()
    return found[:MAX_CANDIDATES]


def verify(candidate: str, digest: str, timeout: float = CHALLENGE_TIMEOUT_SECONDS) -> Optional[str]:
    """到 ``candidate`` 上核实。是签发令牌的那台服务端就返回**它自己说的**地址，否则 None。"""
    nonce = secrets.token_hex(16)
    query = urllib.parse.urlencode({"nonce": nonce, "worker": worker_key(digest)})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open("%s/api/v1/judge/whoami?%s" % (candidate, query), timeout=timeout) as response:
            raw = response.read(MAX_REPLY_BYTES)
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, http.client.HTTPException) as exc:
        log.debug("核实 %s 失败：%s", candidate, exc)
        return None
    url = payload.get("url") if isinstance(payload, dict) else None
    mac = payload.get("mac") if isinstance(payload, dict) else None
    if not _valid_url(url) or not isinstance(mac, str):
        return None
    if not hmac.compare_digest(mac.encode("utf-8"), whoami_mac(digest, nonce, url).encode("utf-8")):
        log.warning("%s 不是签发本机令牌的服务端，不理它", candidate)
        return None
    if is_loopback(url) and not is_loopback(candidate):
        # 服务端把经本机反向代理来的请求当成了本机的：它的"本机"不是这一台
        return None
    return url.rstrip("/")


def find_server(current: str, token: str, port: int = DISCOVERY_PORT) -> Optional[str]:
    """服务端换到哪了；没找到、或者还是原来的地址，返回 None。"""
    current = current.rstrip("/")
    if is_loopback(current):
        return None  # 服务端就在本机，IP 变不变都不影响
    parts = urllib.parse.urlsplit(current)
    digest = token_digest(token)
    local = "%s://127.0.0.1:%d" % (parts.scheme, parts.port or (443 if parts.scheme == "https" else 80))
    url = verify(local, digest)
    for candidate in ask_lan(port) if url is None else ():
        url = verify(candidate, digest)
        if url is not None:
            break
    if url is None or url == current:
        return None
    if parts.scheme == "https" and not url.startswith("https://"):
        log.warning("服务端的新地址 %s 不加密，原来的 %s 是加密的：不自动切换", url, current)
        return None
    return url
