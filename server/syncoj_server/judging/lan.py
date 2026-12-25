"""本机在局域网里有哪些 IPv4 地址，以及怎么从每块网卡各广播一次。

服务端的主动通告（§11）与评测机找回服务端（§12.24）共用。放在 ``judging/`` 里是因为评测机的
pyz 只带这个目录；只用标准库，兼容 Python 3.8。
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
from typing import List, NamedTuple, Optional

log = logging.getLogger(__name__)

LIMITED_BROADCAST = "255.255.255.255"
#: 用来问"默认路由走哪个地址"的目的地（RFC 5737 文档专用段；UDP connect 不发包）
_ANY_REMOTE = "192.0.2.1"


class Route(NamedTuple):
    """从本机的哪个地址、往哪些广播地址发。"""

    address: str
    targets: List[str]


def source_address(remote: str) -> Optional[str]:
    """到 ``remote`` 会用本机的哪个地址；没有路由返回 None。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((remote, 9))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def _usable(address: Optional[str]) -> bool:
    """能告诉别的机器的地址：不是回环、不是 0.0.0.0，也不是没拿到 DHCP 时的 169.254.x.x。"""
    if not address:
        return False
    try:
        parsed = ipaddress.IPv4Address(address)
    except ValueError:
        return False
    return not (parsed.is_loopback or parsed.is_unspecified or parsed.is_link_local or parsed.is_multicast)


def default_address() -> Optional[str]:
    """默认出口那块网卡的地址；没有默认路由（内网没设网关）时，只有一个局域网地址就用它。"""
    address = source_address(_ANY_REMOTE)
    if _usable(address):
        return address
    found = [route.address for route in routes()]
    return found[0] if len(found) == 1 else None


def is_own_address(host: str) -> bool:
    """``host`` 是不是本机此刻某块网卡的 IPv4 地址。绑得上就是，不必枚举网卡。"""
    if not _usable(host):
        return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind((host, 0))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _linux_routes(route_path: str) -> List[Route]:
    routes = {}  # type: dict
    default = source_address(_ANY_REMOTE)
    if _usable(default):
        # 受限广播只从默认路由那块网卡出去，所以只配那块网卡的地址
        routes[default] = [LIMITED_BROADCAST]
    try:
        with open(route_path, "r", encoding="ascii") as handle:
            lines = handle.read().splitlines()[1:]
    except OSError:
        lines = []
    for line in lines:
        fields = line.split()
        if len(fields) < 8:
            continue
        try:
            network, gateway, mask = int(fields[1], 16), int(fields[2], 16), int(fields[7], 16)
        except ValueError:
            continue
        if gateway or mask in (0, 0xFFFFFFFF):
            continue  # 只要直连的网段
        # /proc/net/route 是小端
        first = socket.inet_ntoa(network.to_bytes(4, "little"))
        address = source_address(str(ipaddress.IPv4Address(first) + 1))
        if not _usable(address):
            continue
        broadcast = socket.inet_ntoa(((network & mask) | (~mask & 0xFFFFFFFF)).to_bytes(4, "little"))
        targets = routes.setdefault(address, [])
        if broadcast not in targets:
            targets.append(broadcast)
    return [Route(address, targets) for address, targets in routes.items()]


def routes(route_path: str = "/proc/net/route") -> List[Route]:
    """本机每个局域网地址各配上能发到的广播地址。一个都没有（没插网线）返回空表。"""
    if os.name != "nt":
        return _linux_routes(route_path)
    # Windows 上受限广播只从首选网卡出去；把 socket 绑到某块网卡的地址上，才从那块网卡发
    found = []  # type: List[str]
    try:
        found = [item[4][0] for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError as exc:
        log.debug("枚举本机地址失败：%s", exc)
    default = source_address(_ANY_REMOTE)
    if default:
        found.insert(0, default)
    return [Route(address, [LIMITED_BROADCAST]) for address in dict.fromkeys(found) if _usable(address)]
