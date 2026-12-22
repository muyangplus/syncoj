"""安装包与版本目录：安全解包、版本号、内容指纹、当前激活版本。"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import List, Optional

from .constants import (
    BUNDLE_SHA_MARKER_FILENAME, CURRENT_LINK, EXPECTED_TOP_LEVEL, MAX_EXTRACTED_BYTES,
    MAX_MEMBERS,
)
from .filelist import directory_entries
from .report import InstallError
from .vendored_bundle import BundleError, extract_tar


def safe_extract(bundle: Path, dest: Path) -> List[str]:
    """安全解压，返回顶层条目名列表（逐条检查见 ``vendored_bundle.py``）。"""
    try:
        names = extract_tar(bundle, dest, MAX_EXTRACTED_BYTES, MAX_MEMBERS)
    except BundleError as exc:
        raise InstallError(str(exc))
    return list(dict.fromkeys(name.split("/", 1)[0] for name in names))


# --------------------------------------------------------------------------- #
# 版本识别
# --------------------------------------------------------------------------- #


def read_bundle_version(root: Path) -> str:
    """从解压出来的包里读出版本号。

    不依赖 ``import syncoj_agent`` —— 那是目标机上要装的代码，在安装器进程里
    导入等于让"要安装的东西"先在安装器里跑一遍，既没必要也不安全。
    """
    init_file = root / EXPECTED_TOP_LEVEL / "__init__.py"
    if not init_file.is_file():
        raise InstallError(
            "安装包里找不到 %s/__init__.py，可能不是 SyncOJ Agent 包" % EXPECTED_TOP_LEVEL
        )
    try:
        text = init_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InstallError("无法读取版本信息: %s" % exc)

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("__version__"):
            _, _, value = stripped.partition("=")
            return value.strip().strip("'\"")
    raise InstallError("安装包中找不到 __version__")


def current_version(prefix: Path) -> Optional[str]:
    link = prefix / CURRENT_LINK
    try:
        if not link.is_symlink():
            return None
        return Path(os.readlink(str(link))).name
    except OSError:
        return None


# --------------------------------------------------------------------------- #
# 计划
# --------------------------------------------------------------------------- #


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_tree(root: Path) -> str:
    """一个 Agent 目录的**确定性**摘要，用于 ``--from-dir`` 的内容指纹。

    ``--from-dir`` 没有 tar 包可算 sha256，但"同版本重建的目录"同样需要能触发
    覆盖安装，所以按"相对路径 + 文件内容"算，只算真正会装上去的那些文件
    （:func:`.filelist.directory_entries`，已排序，与遍历顺序无关）。
    """
    digest = hashlib.sha256()
    for name, path in directory_entries(root):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(_sha256_file(path).encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def copy_directory(root: Path, dest: Path) -> None:
    """把 Agent 目录里该装的文件复制到 ``dest``；源目录里的别的东西不带过去。"""
    for name, path in directory_entries(root):
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(path), str(target))


def _read_release_marker(release_dir: Path) -> Optional[str]:
    """读版本目录里记录的内容指纹。

    没有这个文件（历史安装）、或读不出来，都返回 ``None`` —— 调用方按"来源未知"
    处理，也就是**覆盖安装一次**，之后这个版本目录就有记录了。
    """
    marker = release_dir / BUNDLE_SHA_MARKER_FILENAME
    try:
        text = marker.read_text(encoding="utf-8").strip().lower()
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


def _write_release_marker(staging: Path, fingerprint: str) -> None:
    """把内容指纹写进**待替换的 staging**，随目录一起换上去。"""
    marker = staging / BUNDLE_SHA_MARKER_FILENAME
    # 3.8 上 write_text 没有 newline 参数，用 open
    with marker.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(fingerprint + "\n")
