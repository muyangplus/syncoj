"""发布签名：签名文本、发布公钥的读取。验签本身在 ``vendored_rsa.py``。

验签代码只能来自安装器自身：``bootstrap.sh`` 下发时机器上还没有 ``syncoj_agent``；
而先解包再 import 包里的代码来验签，等于让一份尚未验证的包验证它自己。
"""

from __future__ import annotations

import base64
import binascii
import json
from pathlib import Path
from typing import Optional

from .vendored_rsa import RSAPublicKey, SignatureError, verify_pkcs1v15_sha256

__all__ = [
    "RSAPublicKey", "SignatureError", "_decode_signature", "load_public_key",
    "release_signing_message", "verify_pkcs1v15_sha256",
]


def release_signing_message(version: str, sha256: str, size: int) -> bytes:
    """发布签名覆盖的文本（与服务端、Agent 各自独立实现，见服务端 test_signing）。"""
    if not version or int(size) <= 0:
        raise ValueError("版本号或大小缺失")
    return ("syncoj-release-v1\n%s\n%s\n%d\n" % (version, sha256.lower(), int(size))).encode("ascii")


def _decode_signature(text: str) -> Optional[bytes]:
    """base64url 解码，容忍缺填充。解不出来就是 None（调用方按验签失败处理）。"""
    cleaned = (text or "").strip().replace("+", "-").replace("/", "_")
    if not cleaned:
        return None
    try:
        return base64.urlsafe_b64decode(cleaned + "=" * (-len(cleaned) % 4))
    except (binascii.Error, ValueError):
        return None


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
