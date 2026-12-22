"""发布包的版本号解析与安全解包 —— 自更新（``upgrade.py``）与安装器共用这一份源码。

安装器运行时目标机上还没有 Agent 代码，所以它带的是本文件与 ``rsa.py`` 的**逐字节拷贝**
（``agent/tools/vendor_installer.py`` 生成，``test_installer_pack.py`` 守着一致）。
因此这里只用标准库，不做包内导入。

``tarfile.extractall`` 在 Python 3.12 之前（3.8 上更没有 ``filter="data"``）对路径穿越与
链接逃逸没有任何防护，所以逐条检查每个成员。
"""

from __future__ import annotations

import os
import shutil
import tarfile
from pathlib import Path
from typing import List, Tuple

__all__ = ["BundleError", "MAX_EXTRACTED_BYTES", "MAX_MEMBERS", "extract_tar", "parse_version"]

#: 解压后总大小上限（防 zip bomb）
MAX_EXTRACTED_BYTES = 1024 * 1024 * 1024
#: 成员数量上限
MAX_MEMBERS = 20000


class BundleError(Exception):
    """版本号或安装包不合规矩。"""


def parse_version(text: str) -> Tuple[int, ...]:
    """把 ``"1.2.3"`` 解析成 ``(1, 2, 3)``。

    非数字部分（``1.2.3-rc1``）截断到最后一个纯数字段之前。解析不出来就抛出，
    让调用方拒绝这次升级 —— 不认识版本号时**宁可不动**。
    """
    if not isinstance(text, str):
        raise BundleError("版本号必须是字符串")
    cleaned = text.strip()
    if not cleaned:
        raise BundleError("版本号为空")

    parts: List[int] = []
    for chunk in cleaned.split("."):
        digits = ""
        for ch in chunk:
            if "0" <= ch <= "9":
                digits += ch
            else:
                break
        if not digits:
            break
        parts.append(int(digits))

    if not parts:
        raise BundleError("无法解析版本号: %r" % text)
    return tuple(parts)


def check_member(member: tarfile.TarInfo, dest: Path) -> Path:
    """校验单个 tar 成员，返回其目标路径。"""
    name = member.name
    if not name:
        raise BundleError("安装包中存在无名成员")

    # Windows 风格的反斜杠在 Linux 上会被当成普通字符，但换个平台就成路径分隔符
    if "\\" in name:
        raise BundleError("安装包成员名含反斜杠: %r" % name)

    if name.startswith("/") or (len(name) >= 2 and name[1] == ":"):
        raise BundleError("安装包成员使用绝对路径: %r" % name)

    if member.isdev() or member.isfifo() or member.ischr() or member.isblk():
        raise BundleError("安装包成员是设备/管道节点，已拒绝: %r" % name)

    if member.issym() or member.islnk():
        # 发布包不需要符号链接或硬链接。一律拒绝而不是去校验链接目标 ——
        # "校验链接目标"正是历史上反复出错的写法。
        raise BundleError("安装包成员是链接，已拒绝: %r" % name)

    target = (dest / name).resolve()
    dest_resolved = dest.resolve()
    try:
        common = os.path.commonpath([str(target), str(dest_resolved)])
    except ValueError:
        raise BundleError("安装包成员路径逃逸: %r" % name)
    if common != str(dest_resolved):
        raise BundleError("安装包成员路径逃逸出解压目录: %r" % name)

    return target


def extract_tar(
    bundle: Path,
    dest: Path,
    max_bytes: int = MAX_EXTRACTED_BYTES,
    max_members: int = MAX_MEMBERS,
) -> List[str]:
    """把 tar 包安全地解压到 ``dest``，返回解压出的文件名（包内路径）。"""
    dest.mkdir(parents=True, exist_ok=True)
    total = 0
    names: List[str] = []

    try:
        archive = tarfile.open(str(bundle), mode="r:*")
    except (tarfile.TarError, OSError) as exc:
        raise BundleError("无法打开安装包（不是有效的 tar 归档）: %s" % exc)

    with archive:
        members = archive.getmembers()
        if len(members) > max_members:
            raise BundleError("安装包成员数 %d 超过上限 %d" % (len(members), max_members))

        for member in members:
            target = check_member(member, dest)

            total += max(0, member.size)
            if total > max_bytes:
                raise BundleError("解压后总大小超过上限 %d 字节" % max_bytes)

            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            if not member.isfile():
                raise BundleError("不支持的安装包成员类型: %r" % member.name)

            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:  # pragma: no cover - 理论上不可达
                raise BundleError("无法读取安装包成员: %r" % member.name)
            with source, open(str(target), "wb") as out:
                shutil.copyfileobj(source, out, 1024 * 1024)

            # 保留可执行位。tarfile 的 mode 里高 3 位是 SUID/SGID/Sticky，
            # 一律剥掉 —— 安装包没有理由携带 SUID 程序
            try:
                os.chmod(str(target), (member.mode & 0o777) or 0o644)
            except OSError:
                pass
            names.append(member.name)

    return names
