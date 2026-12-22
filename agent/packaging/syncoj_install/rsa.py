"""发布签名的验签（PKCS#1 v1.5 + SHA-256），只用标准库。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from pathlib import Path
from typing import Optional


def release_signing_message(version: str, sha256: str, size: int) -> bytes:
    """发布签名覆盖的文本（与服务端、Agent 各自独立实现，见服务端 test_signing）。"""
    if not version or int(size) <= 0:
        raise ValueError("版本号或大小缺失")
    return ("syncoj-release-v1\n%s\n%s\n%d\n" % (version, sha256.lower(), int(size))).encode("ascii")


def _decode_signature(text: str) -> Optional[bytes]:
    """base64url 解码，容忍缺填充。解不出来就是 None（调用方按验签失败处理）。"""
    import base64
    import binascii

    cleaned = (text or "").strip().replace("+", "-").replace("/", "_")
    if not cleaned:
        return None
    try:
        return base64.urlsafe_b64decode(cleaned + "=" * (-len(cleaned) % 4))
    except (binascii.Error, ValueError):
        return None

# --------------------------------------------------------------------------- #
# 发布公钥解析与 RSA 验签（刻意自包含，与"安全解包"同一个理由）
# --------------------------------------------------------------------------- #
#
# ``bootstrap.sh`` 下发给目标机的**只有 install.py 一个文件**（落点形如
# ``/tmp/syncoj-bootstrap.XXXX/``）。那一刻机器上既没有 ``syncoj_agent`` 包、
# 也没解包过任何东西 —— 所以安装器里**任何** ``from syncoj_agent import ...``
# 都必然 ModuleNotFoundError，而现场表现是"装到一半就炸"。
#
# 还有一条更硬的安全底线：**绝不能先把包解开、把解出来的目录加进 sys.path，
# 再 import 来验签**。那等于拿一份尚未验证的包里的代码去验证它自己，验签白做。
# 验签实现只能来自安装器自身（或机器上已经装好的旧版本）—— 这里选前者。
#
# 下面是对 ``syncoj_agent/rsa.py`` 与 ``syncoj_agent/discovery.py`` 相关部分的
# **独立重写**，行为保持一致：两份实现互为交叉验证，任何一份被改坏，另一份仍然
# 拦得住。

#: RFC 8017 §9.2 的 SHA-256 DigestInfo 前缀（含外层 SEQUENCE）。
#: 结构：SEQUENCE(30 31) SEQUENCE(30 0d) OID(06 09 60 86 48 01 65 03 04 02 01)
#:       NULL(05 00) OCTET STRING(04 20)
PKCS1_SHA256_DIGEST_INFO_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")

#: RSA 模数的最小位数，低于它直接拒绝。与 syncoj_agent/rsa.py 一致。
MIN_MODULUS_BITS = 2048


class SignatureError(Exception):
    """公钥格式不合法。签名不匹配属于正常结果，用返回值 False 表达。"""


def _unb64(text: str) -> bytes:
    """解码 base64url（容忍缺少的填充与标准 base64 的 +/）。"""
    cleaned = str(text).strip().replace("+", "-").replace("/", "_")
    padding = "=" * (-len(cleaned) % 4)
    try:
        return base64.urlsafe_b64decode(cleaned + padding)
    except (binascii.Error, ValueError) as exc:
        raise SignatureError("base64 解码失败: %s" % exc)


class RSAPublicKey:
    """只够验签用的 RSA 公钥（验证只需要 n、e）。"""

    __slots__ = ("n", "e", "key_id")

    def __init__(self, n: int, e: int, key_id: str = "") -> None:
        if n <= 0:
            raise SignatureError("模数必须为正整数")
        if e < 3 or e % 2 == 0:
            raise SignatureError("公钥指数必须是大于等于 3 的奇数")
        if n.bit_length() < MIN_MODULUS_BITS:
            raise SignatureError(
                "模数只有 %d 位，低于安全下限 %d 位" % (n.bit_length(), MIN_MODULUS_BITS)
            )
        self.n = n
        self.e = e
        self.key_id = key_id

    @property
    def byte_length(self) -> int:
        """模数的字节长度，即合法签名的长度。"""
        return (self.n.bit_length() + 7) // 8

    @classmethod
    def from_dict(cls, data) -> "RSAPublicKey":
        if not isinstance(data, dict):
            raise SignatureError("公钥必须是 JSON 对象")
        alg = data.get("alg")
        if alg not in (None, "RS256"):
            raise SignatureError("不支持的算法: %r" % alg)
        try:
            n = int.from_bytes(_unb64(data["n"]), "big")
            e = int.from_bytes(_unb64(data["e"]), "big")
        except KeyError as exc:
            raise SignatureError("公钥缺少字段: %s" % exc)
        return cls(n=n, e=e, key_id=str(data.get("key_id", "")))


def load_public_key(path) -> Optional["RSAPublicKey"]:
    """读发布公钥；读不出来返回 ``None``（调用方按"不能验"处理）。

    与 ``syncoj_agent.discovery.load_public_key`` 行为一致：刻意不区分"文件不存在"
    和"内容不合法" —— 两种情况的调用方动作一样（不发现 / 跳过验签）。
    """
    if path is None:
        return None
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        return RSAPublicKey.from_dict(json.loads(text))
    except (ValueError, SignatureError):
        return None


def expected_encoded_message(byte_length: int, message: bytes) -> bytes:
    """按 RFC 8017 §9.2 构造 EMSA-PKCS1-v1_5 编码。"""
    digest_info = PKCS1_SHA256_DIGEST_INFO_PREFIX + hashlib.sha256(message).digest()
    padding_length = byte_length - len(digest_info) - 3
    if padding_length < 8:
        raise SignatureError("模数太短，容不下 PKCS#1 v1.5 填充")
    return b"\x00\x01" + b"\xff" * padding_length + b"\x00" + digest_info


def verify_pkcs1v15_sha256(
    public_key: "RSAPublicKey",
    message: bytes,
    signature: bytes,
) -> bool:
    """验证签名。任何异常情况都返回 ``False``，不抛异常。

    严格按 RFC 8017 §8.2.2 **逐字节重建再整体比对** —— 不解析、不容忍、不留余量。
    宽松校验正是 PKCS#1 v1.5 历史上多次被伪造打穿的入口。
    """
    if not isinstance(message, (bytes, bytearray)):
        return False
    if not isinstance(signature, (bytes, bytearray)):
        return False

    length = public_key.byte_length
    # 长度必须精确匹配。容忍短签名（左填充 0）是经典的历史漏洞
    if len(signature) != length:
        return False

    s = int.from_bytes(signature, "big")
    # s 必须落在 [0, n)。s >= n 会让模幂结果产生歧义
    if s >= public_key.n:
        return False

    try:
        recovered = pow(s, public_key.e, public_key.n)
        encoded = recovered.to_bytes(length, "big")
        expected = expected_encoded_message(length, bytes(message))
    except (ValueError, OverflowError, SignatureError):
        return False

    return hmac.compare_digest(encoded, expected)
