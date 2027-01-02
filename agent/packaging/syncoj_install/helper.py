"""卸载令牌的独立验签脚本，以及旧版 sudoers 辅助件的模板与路径。"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from .system import _posix, _which, run


HELPER_DIR = Path("/usr/local/lib/syncoj")
SELF_UNINSTALL_PATH = HELPER_DIR / "self_uninstall.sh"
VERIFY_TOKEN_PATH = HELPER_DIR / "verify_uninstall_token.py"

#: sudoers 规则（0440 root:root）：只允许运行账号免密执行**那一个固定路径**。
SUDOERS_PATH = Path("/etc/sudoers.d/syncoj-uninstall")

#: 一次性令牌的长度上限（服务端签出来的只有几百字节）。
MAX_UNINSTALL_TOKEN_BYTES = 8 * 1024

#: 验卸载令牌的脚本内容。**独立、零依赖、Python 3.8 可跑**。
#:
#: 刻意不 import syncoj_agent：执行它的那一刻 Agent 包可能正在被删（卸载就在删
#: 它），而且"用要被删掉的东西验证自己能不能被删"是循环依赖。所以 RSA 验签
#: 在这里重写了一遍 —— 与安装器自包含同一个先例。
_VERIFY_TOKEN_SCRIPT = r'''#!/usr/bin/env python3
"""验一枚远程卸载授权令牌（令牌从 **stdin** 读）。

刻意不 import syncoj_agent：执行它的那一刻 Agent 包可能正在被删，而且"用要被
删掉的东西验证自己能不能被删"是循环依赖。RSA 验签在这里独立重写了一遍。

令牌只走 stdin（argv 会被 ps 看到）。通过 exit 0；任何不通过 exit 1，并往
stderr 写一句人话（**不含令牌**）。
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import sys
import time

KIND = "agent_uninstall"
VERSION = 1
MAX_TOKEN_BYTES = 8 * 1024
SHA256_DIGEST_INFO_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")
MIN_MODULUS_BITS = 2048


class VerificationError(Exception):
    pass


def _b64url(text):
    cleaned = text.strip().replace("+", "-").replace("/", "_")
    padding = "=" * (-len(cleaned) % 4)
    try:
        return base64.urlsafe_b64decode(cleaned + padding)
    except (binascii.Error, ValueError) as exc:
        raise VerificationError("base64 解码失败: %s" % exc)


def _load_public_key(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        raise VerificationError("读不到发布公钥 %s: %s" % (path, exc))
    if not isinstance(data, dict):
        raise VerificationError("发布公钥不是 JSON 对象: %s" % path)
    if data.get("alg") not in (None, "RS256"):
        raise VerificationError("不支持的算法: %r" % data.get("alg"))
    try:
        n = int.from_bytes(_b64url(str(data["n"])), "big")
        e = int.from_bytes(_b64url(str(data["e"])), "big")
    except KeyError as exc:
        raise VerificationError("发布公钥缺少字段: %s" % exc)
    if n.bit_length() < MIN_MODULUS_BITS:
        raise VerificationError("发布公钥太短（%d 位）" % n.bit_length())
    return n, e


def _verify_signature(n, e, message, signature):
    length = (n.bit_length() + 7) // 8
    if len(signature) != length:
        return False
    value = int.from_bytes(signature, "big")
    if value >= n:
        return False
    try:
        recovered = pow(value, e, n)
        encoded = recovered.to_bytes(length, "big")
    except (ValueError, OverflowError):
        return False
    digest_info = SHA256_DIGEST_INFO_PREFIX + hashlib.sha256(message).digest()
    padding_length = length - len(digest_info) - 3
    if padding_length < 8:
        return False
    expected = b"\x00\x01" + b"\xff" * padding_length + b"\x00" + digest_info
    return hmac.compare_digest(encoded, expected)


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def check(token, public_key_path, machine_uuid_path, now=None):
    signed, dot, signature_text = token.partition(".")
    if not dot or not signed or not signature_text:
        raise VerificationError("格式不是 payload.签名 两段")
    signature = _b64url(signature_text)
    n, e = _load_public_key(public_key_path)
    if not _verify_signature(n, e, signed.encode("ascii"), signature):
        raise VerificationError("签名验不过（不是这台服务端的发布私钥签的）")
    try:
        payload = json.loads(_b64url(signed).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise VerificationError("payload 不是合法 JSON: %s" % exc)
    if not isinstance(payload, dict):
        raise VerificationError("payload 不是对象")
    if payload.get("v") != VERSION:
        raise VerificationError("不支持的令牌版本: %r" % payload.get("v"))
    if payload.get("kind") != KIND:
        raise VerificationError("令牌种类不是 %s" % KIND)
    local = _read_text(machine_uuid_path)
    if not local:
        raise VerificationError("读不到本机权威机器身份: %s" % machine_uuid_path)
    if str(payload.get("machine_uuid") or "") != local:
        raise VerificationError("令牌不是发给这台机器的")
    expires_at = payload.get("expires_at")
    if not isinstance(expires_at, int):
        raise VerificationError("令牌缺少 expires_at")
    current = time.time() if now is None else float(now)
    if current >= expires_at:
        raise VerificationError("令牌已过期")
    return payload


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="验一枚远程卸载授权令牌（令牌从 stdin 读）"
    )
    parser.add_argument("--public-key", default="/etc/algogauge/release-key.pub.json")
    parser.add_argument("--machine-uuid-file", default="/etc/algogauge/machine_uuid")
    parser.add_argument("--now", type=float, default=None, help="当前 Unix 秒（测试用）")
    args = parser.parse_args(argv)

    raw = sys.stdin.buffer.read(MAX_TOKEN_BYTES + 1)
    if len(raw) > MAX_TOKEN_BYTES:
        print("卸载令牌过长，拒绝", file=sys.stderr)
        return 1
    token = raw.decode("ascii", "replace").strip()
    if not token:
        print("没有从 stdin 读到卸载令牌", file=sys.stderr)
        return 1

    try:
        payload = check(token, args.public_key, args.machine_uuid_file, args.now)
    except VerificationError as exc:
        print("卸载令牌不通过：%s" % exc, file=sys.stderr)
        return 1
    print("卸载令牌通过（机器 %s）" % payload.get("machine_uuid"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

#: 自卸载脚本内容。``@@大写占位@@`` 在安装时按实际布局替换（刻意不用 % 格式化：
#: 脚本里到处是 shell 的 ``${}`` 与 python 的 ``%s``，用字符串替换最不容易伤到它们）。
_SELF_UNINSTALL_SCRIPT = r'''#!/bin/sh
# 算衡 Agent 自卸载 —— **以 root 执行**，由管理端签署的一次性令牌授权。
#
# 为什么固定在 @@HELPER_DIR@@/ 而不是 current/ 下面：sudo 的 NOPASSWD 白名单
# 按**字面路径**匹配、不解析符号链接；放在 current 软链下面白名单永远匹配不上。
#
# 令牌只走 stdin：不进 argv（ps 能看到）、不写文件、不进日志。
#
# 顺序有讲究：先 disable（**不要 --now**：脚本自己就跑在这个单元的 cgroup 里，
# stop 会把自己杀掉），最后才删目录与辅助脚本。
set -u

VERIFY=@@HELPER_DIR@@/verify_uninstall_token.py
PUBLIC_KEY=@@PUBLIC_KEY@@
MACHINE_UUID=@@MACHINE_UUID_FILE@@
UNIT_DIR=@@UNIT_DIR@@
SERVICE=@@UNIT_FILENAME@@
ENROLL_UNIT=@@ENROLL_UNIT_FILENAME@@
PREFIX=@@PREFIX@@
CONFIG_DIR=@@CONFIG_DIR@@
STATE_DIR=@@STATE_DIR@@
HELPER_DIR=@@HELPER_DIR@@
SUDOERS=@@SUDOERS_PATH@@

fail() { echo "$1" >&2; exit 1; }

# 1) 从 stdin 读令牌，上限 8 KB
TOKEN=$(head -c 8192 2>/dev/null) || TOKEN=""
[ -n "$TOKEN" ] || fail "没有从 stdin 读到卸载令牌"

# 2) 验签：签名 / kind / v / expires_at / machine_uuid 都过才继续
printf '%s' "$TOKEN" | python3 -E -s "$VERIFY" \
    --public-key "$PUBLIC_KEY" --machine-uuid-file "$MACHINE_UUID" \
    || fail "卸载令牌校验失败，拒绝执行"
TOKEN=""

echo "==> 已获授权，开始卸载"

# 3) 停用单元（best-effort：沙箱里 systemctl 可能连不上 D-Bus，真正保证
#    "重启后不回来"的是下面删单元文件那一步）
if command -v systemctl >/dev/null 2>&1; then
    systemctl disable "$SERVICE" >/dev/null 2>&1 || true
    systemctl disable "$ENROLL_UNIT" >/dev/null 2>&1 || true
fi

failed=0
remove_path() {
    if [ -e "$1" ] || [ -L "$1" ]; then
        if rm -rf "$1" 2>/dev/null; then
            echo "  已删除 $1"
        else
            echo "  !! 删除失败 $1" >&2
            failed=1
        fi
    else
        echo "  = 不存在，跳过 $1"
    fi
}

# 4) 单元文件与开机自启链接（直接删，不依赖 systemctl）
#
# **`*.wants/` 下的软链才是"重启之后不会再回来"的保证。**
# 上面那两个 `systemctl disable` 只是 best-effort：脚本跑在 Agent 自己的
# cgroup / mount namespace 里，systemctl 很可能连不上 D-Bus（D-Bus 走 AF_UNIX，
# 而单元里 RestrictAddressFamilies=AF_INET AF_INET6 —— 这是刻意的，不放开），
# 它失败是静默的。删掉软链之后，即使单元文件一时没删掉，开机也不会被拉起。
#
# 用 glob 是因为链接可能落在 multi-user.target.wants/ **之外**（比如装了图形化
# 目标之后 systemd 会往 graphical.target.wants/ 里也放一份），而两个单元都要清。
# 但**只按单元名匹配**：绝不整目录 rm（那会删掉别的服务）。
remove_path "$UNIT_DIR/$SERVICE"
remove_path "$UNIT_DIR/$ENROLL_UNIT"
for link in "$UNIT_DIR"/*.wants/"$SERVICE" "$UNIT_DIR"/*.wants/"$ENROLL_UNIT"; do
    remove_path "$link"
done
if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload >/dev/null 2>&1 || true
fi

# 5) 安装目录 / 配置目录 / 状态目录
remove_path "$PREFIX"
remove_path "$CONFIG_DIR"
remove_path "$STATE_DIR"

# 6) sudoers 规则与辅助脚本目录
remove_path "$SUDOERS"
remove_path "$HELPER_DIR"

if [ "$failed" -ne 0 ]; then
    fail "有项目删除失败。若失败的是 /etc 或 /opt 下的东西，多半是主单元的
ProtectSystem=strict 只读挂载挡住了删除 —— 见 agent/packaging/install.py
render_unit 的说明。"
fi

echo "==> 卸载完成"
exit 0
'''

def render_uninstall_sudoers(run_user: str, script: Optional[Path] = None) -> str:
    """sudoers 规则：**只**允许运行账号免密执行那一个固定路径的自卸载脚本。

    一行、没有通配符 —— 通配符会让"白名单"变成"任何东西"。写入前必须过
    :func:`visudo_lint`：半个 sudoers 文件会让 sudo 整体不可用。
    """
    return "%s ALL=(root) NOPASSWD: %s\n" % (run_user, _posix(script or SELF_UNINSTALL_PATH))

def visudo_lint(path: Path) -> Optional[bool]:
    """用 ``visudo -c -f`` 校验一份 sudoers 文件。

    返回 ``True`` 通过、``False`` 不通过、``None`` 表示**没有 visudo 可校验**
    （测试/构建机上常见）。``None`` 不是"通过"—— 调用方必须如实说"没校验"，
    不能假装验过。
    """
    visudo = _which("visudo")
    if not visudo:
        return None
    return run([visudo, "-c", "-f", str(path)], check=False) == 0
