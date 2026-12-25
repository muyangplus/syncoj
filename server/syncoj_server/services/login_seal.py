"""登录口令过网前的加密（§6.3）。

管理端通常走局域网 HTTP，浏览器在这种页面上不提供 WebCrypto，所以用双方都能直接算的东西：
2048 位 Diffie-Hellman（RFC 3526 第 14 组）协商一次性密钥，HMAC-SHA256 作密钥流与校验
（先加密后校验）。浏览器那一半在 ``web/src/api/seal.ts``，两边由 ``tests/test_login_seal.py`` 对账。

**只挡旁听**：抓包看不到口令与设备凭据，录下来的请求重放也没用。能改网页内容的人
（冒充服务端、ARP 欺骗后篡改）可以换掉页面脚本，那只有 HTTPS 挡得住。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Dict, Optional, Set

__all__ = ["GENERATOR", "KEY_LIFETIME", "LoginSealer", "PRIME", "SealError", "SealKeyExpired", "seal"]

#: RFC 3526 第 14 组（2048 位安全素数），生成元 2
PRIME = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74"
    "020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F1437"
    "4FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF05"
    "98DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB"
    "9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
    "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF695581718"
    "3995497CEA956AE515D2261898FA051015728E5A8AACAA68FFFFFFFFFFFFFFFF",
    16,
)
GENERATOR = 2
_PRIME_BYTES = 256
_MAC_BYTES = 32
_LABEL = b"syncoj-login-v1"
#: 一把服务端临时密钥用多久（秒）。换下来的再认同样久，正在输口令的人不会撞上
KEY_LIFETIME = 600.0


class SealError(ValueError):
    """密文不对：被改过、格式不对，或者是重放。"""


class SealKeyExpired(SealError):
    """用的那把临时密钥已经换掉了（页面开太久，或服务端重启过）：重取一把再来。"""


@dataclass
class _Key:
    key_id: str
    secret: int
    public: int
    created: float
    #: 已经用这把密钥成功解开过的客户端公钥：同一份密文只认一次
    used: Set[int] = field(default_factory=set)


def _prf(key: bytes, *parts: bytes) -> bytes:
    return hmac.new(key, b"".join(parts), hashlib.sha256).digest()


def _keys(shared: int, key_id: str, client_public: int):
    root = _prf(_LABEL, shared.to_bytes(_PRIME_BYTES, "big"))
    context = key_id.encode("ascii") + client_public.to_bytes(_PRIME_BYTES, "big")
    return _prf(root, b"enc", context), _prf(root, b"mac", context)


def _xor(key: bytes, data: bytes) -> bytes:
    stream = b"".join(
        _prf(key, block.to_bytes(4, "big")) for block in range((len(data) + 31) // 32)
    )
    return bytes(a ^ b for a, b in zip(data, stream))


class LoginSealer:
    """服务端这一半。密钥只在内存里，重启即作废。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self._current: Optional[_Key] = None
        self._previous: Optional[_Key] = None

    def _rotate(self, now: float) -> _Key:
        """返回当前密钥，到期就换一把。调用方必须持锁。"""
        current = self._current
        if current is not None and now - current.created < KEY_LIFETIME:
            return current
        self._previous = current
        secret = secrets.randbits(256) | (1 << 255)
        self._current = _Key(secrets.token_hex(8), secret, pow(GENERATOR, secret, PRIME), now)
        return self._current

    def offer(self, now: Optional[float] = None) -> Dict[str, str]:
        with self._lock:
            key = self._rotate(time.monotonic() if now is None else now)
        return {"key_id": key.key_id, "public": "%0*x" % (_PRIME_BYTES * 2, key.public)}

    def open(self, key_id: str, public: str, sealed: str, now: Optional[float] = None) -> Dict[str, Any]:
        """解开一份密文。同一份只能开一次。"""
        now = time.monotonic() if now is None else now
        with self._lock:
            key = next(
                (k for k in (self._current, self._previous)
                 if k is not None and k.key_id == key_id and now - k.created < 2 * KEY_LIFETIME),
                None,
            )
        if key is None:
            raise SealKeyExpired("登录密钥已更换")
        try:
            client_public, data = int(public, 16), bytes.fromhex(sealed)
        except ValueError:
            raise SealError("密文格式不对")
        # 0、1、p-1 这几个退化值会让协商结果变成人人算得出的常数
        if not 2 <= client_public <= PRIME - 2 or len(data) <= _MAC_BYTES:
            raise SealError("密文格式不对")
        enc, mac = _keys(pow(client_public, key.secret, PRIME), key_id, client_public)
        body, tag = data[:-_MAC_BYTES], data[-_MAC_BYTES:]
        if not hmac.compare_digest(_prf(mac, body), tag):
            raise SealError("密文校验不通过")
        with self._lock:
            if client_public in key.used:
                raise SealError("这份密文已经用过")
            key.used.add(client_public)
        try:
            payload = json.loads(_xor(enc, body).decode("utf-8"))
        except ValueError:
            raise SealError("密文内容不对")
        if not isinstance(payload, dict):
            raise SealError("密文内容不对")
        return payload


def seal(offer: Dict[str, str], payload: Dict[str, Any], secret: Optional[int] = None) -> Dict[str, str]:
    """浏览器那一半的 Python 写法：给脚本与测试用。"""
    secret = secret or (secrets.randbits(256) | (1 << 255))
    public = pow(GENERATOR, secret, PRIME)
    enc, mac = _keys(pow(int(offer["public"], 16), secret, PRIME), offer["key_id"], public)
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    # 补空格到 256 的倍数，密文长度不透露口令长度
    text += b" " * (-len(text) % 256)
    body = _xor(enc, text)
    return {
        "key_id": offer["key_id"],
        "public": "%0*x" % (_PRIME_BYTES * 2, public),
        "sealed": (body + _prf(mac, body)).hex(),
    }
