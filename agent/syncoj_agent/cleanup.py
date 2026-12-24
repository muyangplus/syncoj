"""考后清理：删掉一名选手留在本机的代码目录和下发过的文件（服务端设计 §4.17）。

删除无法撤销，所以规矩是**先把全部要删的核对一遍，再动手**：只要有一份服务端没有的代码，
就一个文件都不删，把清单报回去等教师决定。

只删两类东西：

* 扫描目录。模板里带 ``{player_no}`` / ``{contest_slug}`` 的是这名选手专用的，整个删；不带的
  （比如直接把 ``~/code`` 配成扫描目录）是公用目录，只删核对过的那几个代码文件；
* 服务端下发过的文件，以及因此空掉的子目录。

符号链接（与 Windows 的目录联接）一律不跟随：链接本身会随选手目录删掉，它指向的东西不动。
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .download import PARTS_DIRNAME, part_path_for
from .safepath import PathError, resolve_within, validate_relpath
from .scan import ScanPolicy, scan_directory
from .state import sha256_file
from .winplat import IS_WINDOWS, is_link

__all__ = ["CleanupError", "CleanupRoot", "clean", "is_dedicated"]

log = logging.getLogger(__name__)

_HEX = frozenset("0123456789abcdef")
#: 核对时不设大小上限：超过回收上限的代码同样没有回收，必须报出来
_NO_LIMIT = 1 << 62
_MAX_FILES = 100000
#: 核对时只跳过工具自己生成的目录。平时回收还跳过 ``build`` / ``dist`` / ``target`` 这些，
#: 但选手把代码写在里面时它从来没收上来过，正是要报出来的
_GENERATED_DIRS = ("__pycache__", "node_modules", "cmake-build-debug", "cmake-build-release")
#: 报文里最多列多少个未回收的文件（服务端的形状上限）
MAX_UNSAVED = 200

#: ``(上报前缀, 目录, 是不是这名选手专用的)``
CleanupRoot = Tuple[str, Path, bool]


class CleanupError(Exception):
    """没法清理，``str()`` 是给教师看的原因。"""


def is_dedicated(template: str) -> bool:
    return "{player_no}" in template or "{contest_slug}" in template


def check_segment(value: object, label: str) -> str:
    """考号 / 场次标识会被拼进要删的目录名：必须是单独一段合法的路径。"""
    try:
        text = validate_relpath(value)  # type: ignore[arg-type]
    except PathError as exc:
        raise CleanupError("%s不合法: %s" % (label, exc))
    if "/" in text:
        raise CleanupError("%s不合法: 含路径分隔符" % label)
    return text


def clean(
    job: Dict[str, object], roots: Iterable[CleanupRoot], deploy_root: Path,
    protected: Iterable[Path], policy: Dict[str, object],
) -> Dict[str, object]:
    """执行一个清理作业，返回给服务端的回执（不含 ``id``）。不抛异常。

    ``protected`` 里的目录以及它们的上级绝不整个删掉（家目录、桌面、状态目录）。
    """
    try:
        return _clean(job, list(roots), Path(deploy_root), list(protected), policy)
    except (CleanupError, PathError, OSError) as exc:
        return {"state": "failed", "reason": str(exc)[:300]}


def _clean(job, roots, deploy_root, protected, policy) -> Dict[str, object]:
    deployed = _deployed_of(job)
    known = {sha for sha in _strings(job.get("saved")) if _is_sha(sha)} | {sha for _, sha in deployed}
    keep = [_resolved(path) for path in protected]

    # ---- 第一步：核对，不删任何东西 ----
    unsaved: List[Dict[str, object]] = []
    whole: List[Path] = []
    files: List[Path] = []
    seen: Set[Path] = set()
    scan_policy = ScanPolicy.from_mapping(
        {
            **policy, "extensions": _strings(job.get("extensions")), "max_file_size": _NO_LIMIT,
            "exclude_dirs": _GENERATED_DIRS,
        }
    )
    if not scan_policy.extensions:
        raise CleanupError("清理作业没有说明哪些文件算代码")
    for prefix, root, dedicated in roots:
        if is_link(root):
            raise CleanupError("选手目录是符号链接，没有清理: %s" % root)
        if not root.is_dir():
            continue
        outcome = scan_directory(root, scan_policy, max_files=_MAX_FILES)
        if not outcome.complete or outcome.errors:
            raise CleanupError("选手目录没有查全，没有清理: %s" % (outcome.errors or ["原因不明"])[0])
        base = _resolved(root)
        if dedicated and not any(base == path or base in path.parents for path in keep):
            whole.append(base)
        for entry in outcome.entries:
            local = _resolved(entry.local or root / entry.path)
            if local in seen:
                continue
            seen.add(local)
            files.append(local)
            # 空文件没有内容可丢
            if entry.size and entry.sha256 not in known:
                unsaved.append({
                    "path": "%s/%s" % (prefix, entry.path) if prefix else entry.path,
                    "sha256": entry.sha256, "size": entry.size, "kind": "code",
                })
    deploy_base = _resolved(deploy_root)
    for dest, sha in deployed:
        if not deploy_root.is_dir():
            break
        if any(base in (deploy_base / dest).parents for base in whole):
            continue  # 随选手目录一起核对、一起删
        path = resolve_within(deploy_root, dest)
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        files.append(path)
        actual, size = sha256_file(path), path.stat().st_size
        if actual not in known and size:
            unsaved.append({"path": dest, "sha256": actual, "size": size, "kind": "deploy"})
    if unsaved:
        return {"state": "blocked", "unsaved": unsaved[:MAX_UNSAVED], "unsaved_total": len(unsaved)}

    # ---- 第二步：删 ----
    sweep = _Sweep()
    for path in files:
        if not any(base in path.parents for base in whole):
            sweep.unlink(path)
    for base in whole:
        sweep.tree(base)
    for dest, sha in deployed:
        sweep.discard(part_path_for(deploy_root, sha))
        _prune_empty((deploy_base / dest).parent, deploy_base)
    _rmdir(deploy_root / PARTS_DIRNAME)
    report: Dict[str, object] = {
        "state": "failed" if sweep.errors else "done",
        "removed_files": sweep.files, "removed_bytes": sweep.bytes,
    }
    if sweep.errors:
        report["reason"] = ("有 %d 处没删掉：%s" % (len(sweep.errors), sweep.errors[0]))[:300]
    return report


class _Sweep:
    """逐个删并计数；一处删不掉不影响其余的。"""

    def __init__(self) -> None:
        self.files = 0
        self.bytes = 0
        self.errors: List[str] = []

    def unlink(self, path: Path) -> None:
        try:
            size = os.lstat(str(path)).st_size
            _unlink(path)
        except FileNotFoundError:
            return
        except OSError as exc:
            self.errors.append("%s: %s" % (path, exc.strerror or exc))
            return
        self.files += 1
        self.bytes += int(size)

    def discard(self, path: Path) -> None:
        """没下完的分片：删掉，不计数。"""
        try:
            os.unlink(str(path))
        except OSError:
            pass

    def tree(self, base: Path) -> None:
        def unreadable(exc: OSError) -> None:
            self.errors.append("%s: %s" % (exc.filename, exc.strerror or exc))

        # followlinks=False：指向目录的符号链接出现在 dirnames 里，删链接本身
        # 先自顶向下走完再倒着删：Python 3.12 之前的 os.walk 会跟进 Windows 的目录联接，
        # 要在进去之前把它从 dirs 里拿掉
        visited = []
        for current, dirs, names in os.walk(str(base), onerror=unreadable):
            links = [name for name in dirs if is_link(Path(current) / name)]
            dirs[:] = [name for name in dirs if name not in links]
            visited.append((current, names + links))
        for current, names in reversed(visited):
            for name in names:
                self.unlink(Path(current) / name)
            self._rmdir(Path(current))

    def _rmdir(self, path: Path) -> None:
        try:
            os.rmdir(str(path))
        except OSError as exc:
            # 里面有东西没删掉时，原因已经记过了
            if not self.errors:
                self.errors.append("%s: %s" % (path, exc.strerror or exc))


def _unlink(path: Path) -> None:
    """删一个文件或链接本身。Windows 上只读文件与目录联接都不能直接 ``unlink``。"""
    if IS_WINDOWS:
        info = os.lstat(str(path))
        if stat.S_ISDIR(info.st_mode):
            os.rmdir(str(path))  # 目录联接：删的是联接，不碰它指向的目录
            return
        if not info.st_mode & stat.S_IWRITE:
            os.chmod(str(path), stat.S_IREAD | stat.S_IWRITE)
    os.unlink(str(path))


def _deployed_of(job: Dict[str, object]) -> List[Tuple[str, str]]:
    result: List[Tuple[str, str]] = []
    raw = job.get("deployed")
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not _is_sha(item.get("sha256")):
            raise CleanupError("清理作业字段不合法")
        result.append((validate_relpath(item.get("dest")), str(item["sha256"])))  # type: ignore[arg-type]
    return result


def _strings(value: object) -> List[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _is_sha(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX


def _resolved(path: Path) -> Path:
    return Path(path).resolve()


def _prune_empty(directory: Path, stop: Path) -> None:
    """下发时建的子目录空了就收掉，到下发根为止（下发根本身不动）。"""
    while stop in directory.parents:
        if is_link(directory) or not _rmdir(directory):
            return
        directory = directory.parent


def _rmdir(directory: Path) -> Optional[bool]:
    try:
        os.rmdir(str(directory))
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False
