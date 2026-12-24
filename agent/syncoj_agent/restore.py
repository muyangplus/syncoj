"""换机恢复代码：把服务端回收过的代码写回本机的选手目录。

与文件下发（``download.py``）分开，因为规矩相反：下发可以覆盖，这里**绝不能**盖掉选手正在
写的东西。只在两种情况下写：目标不存在；或者目标内容正是服务端点名的那个旧版本
（``replaces``）。文件都很小（受单文件上限约束），不做断点续传。
"""

from __future__ import annotations

import errno
import http.client
import logging
import os
import socket
from pathlib import Path
from typing import List, Optional, Tuple

from .client import AgentClient, NetworkError
from .safepath import PathError, resolve_within
from .state import sha256_file
from .winplat import is_link

__all__ = ["RestoreError", "locate", "restore_file"]

log = logging.getLogger(__name__)

_HEX = frozenset("0123456789abcdef")


class RestoreError(Exception):
    """这个文件没恢复成，``str()`` 是给教师看的原因。"""


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX


def locate(roots: List[Tuple[str, Path]], path: str) -> Path:
    """把上报路径（可能带扫描根前缀）还原成本机位置。"""
    for name, root in roots:
        if not name:
            rel = path
        elif path.startswith(name + "/"):
            rel = path[len(name) + 1:]
        else:
            continue
        try:
            return resolve_within(root, rel)
        except PathError as exc:
            raise RestoreError("目标路径不合法: %s" % exc)
        except OSError as exc:
            raise RestoreError("无法创建选手目录: %s" % exc)
    raise RestoreError("本机没有与 %s 对应的扫描目录" % path)


def restore_file(client: AgentClient, item: dict, dest: Path, max_bytes: int) -> Optional[bool]:
    """恢复一个文件。

    返回 ``True`` = 已到位；``None`` = 本机已有别的内容，没动它（下一轮扫描会如实报上去，
    由服务端决定）。写不成抛 :class:`RestoreError`；网络与凭据错误原样往外抛。
    """
    expected = item.get("sha256")
    replaces = item.get("replaces")
    if not _is_sha256(expected) or (replaces is not None and not _is_sha256(replaces)):
        raise RestoreError("恢复作业字段不合法")

    current = _current_sha(dest)
    if current == expected:
        return True
    if current is not None and current != replaces:
        return None

    # 隐藏文件：扫描会跳过它。与目标同目录，改名才是原子的
    tmp = dest.parent / (".syncoj-restore-%s.tmp" % str(expected)[:16])
    try:
        try:
            client.download_to_file("/api/v1/agent/code/%s" % expected, tmp, max_bytes)
        except (ConnectionError, socket.timeout, http.client.HTTPException) as exc:
            # 读到一半断了：不是写盘的错，也不算这个文件失败
            raise NetworkError("下载代码中断: %s" % exc)
        if sha256_file(tmp) != expected:
            raise RestoreError("内容校验不符，下一轮重试")
        try:
            os.chmod(str(tmp), 0o644)
        except OSError:
            pass
        return _place(tmp, dest, replaces)
    except OSError as exc:
        raise RestoreError("写盘失败: %s" % exc)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _current_sha(dest: Path) -> Optional[str]:
    """目标现在的内容；不存在为 ``None``。不是普通文件就没法恢复。"""
    if not os.path.lexists(str(dest)):
        return None
    if is_link(dest) or not dest.is_file():
        raise RestoreError("目标位置被同名目录或链接占着")
    try:
        return sha256_file(dest)
    except OSError as exc:
        raise RestoreError("读取本机文件失败: %s" % exc)


def _place(tmp: Path, dest: Path, replaces: Optional[str]) -> Optional[bool]:
    """放到位。下载期间选手可能刚好保存了同名文件，所以落地前再确认一次。"""
    if replaces is not None:
        if _current_sha(dest) != replaces:
            return None
        os.replace(str(tmp), str(dest))
        return True
    try:
        # 硬链接在目标已存在时必定失败，"没有才写"因此是原子的
        os.link(str(tmp), str(dest))
        return True
    except FileExistsError:
        return None
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV, errno.EMLINK):
            raise
    # 文件系统不支持硬链接（FAT 之类）：退回"看一眼再改名"
    if os.path.lexists(str(dest)):
        return None
    os.replace(str(tmp), str(dest))
    return True
