"""root 管理单元的交接目录、启动守卫与回滚的状态文件。"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import List, Optional

from .constants import HANDOFF_DIRNAME, HANDOFF_RESULT
from .report import InstallError


def _open_handoff_dir(state_dir: Path) -> int:
    """以 ``O_NOFOLLOW | O_DIRECTORY`` 打开 ``<状态目录>/handoff``，返回目录 fd。

    状态目录本身在 root 拥有的父目录下（选手换不掉它），但它**里面**的条目归运行
    账号：``handoff`` 可能被换成指向 ``/etc`` 的符号链接。之后的读、删、写回执
    一律经这个 fd（``dir_fd=``），不再按路径名解析。
    """
    parent = os.open(str(state_dir), os.O_RDONLY | os.O_DIRECTORY)
    try:
        return os.open(
            HANDOFF_DIRNAME, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
        )
    finally:
        os.close(parent)


def _read_untrusted(name: str, dir_fd: int, limit: int) -> Optional[bytes]:
    """经目录 fd、``O_NOFOLLOW`` 读一个普通文件，超过 ``limit`` 字节就拒绝。不存在返回 None。"""
    import stat

    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise InstallError("打不开 %s（不是普通文件？）：%s" % (name, exc))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise InstallError("%s 不是普通文件" % name)
        if info.st_size > limit:
            raise InstallError("%s 太大（%d 字节）" % (name, info.st_size))
        data = os.read(fd, limit + 1)
        if len(data) > limit:
            raise InstallError("%s 太大" % name)
        return data
    finally:
        os.close(fd)


def _copy_untrusted_bundle(state_dir: Path, version: str, target: Path, size: int) -> str:
    """把 ``<状态目录>/upgrade/<版本>.tar.gz`` 按声明大小拷到 ``target``，返回 sha256。

    同 :func:`_open_handoff_dir` 的理由：``upgrade`` 与包文件都经 ``O_NOFOLLOW``。
    """
    import stat

    parent = os.open(str(state_dir), os.O_RDONLY | os.O_DIRECTORY)
    try:
        upgrade_fd = os.open(
            "upgrade", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
        )
    except OSError as exc:
        raise InstallError("找不到暂存目录：%s" % exc)
    finally:
        os.close(parent)
    try:
        try:
            fd = os.open("%s.tar.gz" % version, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=upgrade_fd)
        except OSError as exc:
            raise InstallError("找不到暂存的包 %s：%s" % (version, exc))
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise InstallError(
                    "暂存的包不是普通文件或大小不符（%d ≠ %d）" % (info.st_size, size)
                )
            digest = hashlib.sha256()
            out = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                remaining = size
                while remaining > 0:
                    chunk = os.read(fd, min(1024 * 1024, remaining))
                    if not chunk:
                        raise InstallError("暂存的包读不全")
                    digest.update(chunk)
                    os.write(out, chunk)
                    remaining -= len(chunk)
            finally:
                os.close(out)
            return digest.hexdigest()
        finally:
            os.close(fd)
    finally:
        os.close(upgrade_fd)


def _write_handoff_result(dir_fd: int, kind: str, ok: bool, message: str) -> None:
    """写回执（Agent 下一轮读走、上报）。临时名 ``O_EXCL|O_NOFOLLOW`` 写、再 rename：
    rename 替换的是目录项本身，不会顺着运行账号预先放好的符号链接写到别处。"""
    payload = json.dumps(
        {"kind": kind, "ok": bool(ok), "message": str(message)[:500], "at": int(time.time())},
        ensure_ascii=False,
    ).encode("utf-8")
    tmp = ".result-%s.tmp" % secrets.token_hex(8)
    try:
        fd = os.open(
            tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dir_fd
        )
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        os.replace(tmp, HANDOFF_RESULT, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError:  # pragma: no cover - 回执写不进去不影响主流程
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except OSError:
            pass

#: 升级回滚状态（安装根下，与 ``syncoj_agent/upgrade.py`` 的 ``STATE_FILE`` 同名同格式）
UPGRADE_STATE_FILE = "upgrade-state.json"
#: 同一版本连续启动多少次仍未报平稳就回滚（与 ``upgrade.MAX_BOOT_ATTEMPTS`` 同值，测试对账）
MAX_BOOT_ATTEMPTS = 2


def _load_upgrade_state(prefix: Path) -> Optional[dict]:
    path = Path(prefix) / UPGRADE_STATE_FILE
    if path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("version") else None


def _save_upgrade_state(prefix: Path, state: dict) -> None:
    path = Path(prefix) / UPGRADE_STATE_FILE
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2)
    os.replace(str(tmp), str(path))

#: 被启动守卫回滚过的版本（安装根下，root 写、所有人可读）。root 管理单元拒绝再切到
#: 这些版本，Agent 读它跳过下载。与 ``syncoj_agent/upgrade.py`` 的同名常量一致。
ROLLED_BACK_FILE = "rolled-back.json"
MAX_ROLLED_BACK = 20


def _rolled_back_versions(prefix: Path) -> List[str]:
    path = Path(prefix) / ROLLED_BACK_FILE
    if path.is_symlink():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    versions = data.get("versions") if isinstance(data, dict) else None
    return [str(v) for v in versions] if isinstance(versions, list) else []


def _note_rolled_back(prefix: Path, version: str) -> None:
    versions = [v for v in _rolled_back_versions(prefix) if v != version] + [version]
    path = Path(prefix) / ROLLED_BACK_FILE
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"versions": versions[-MAX_ROLLED_BACK:]}, handle)
    os.replace(str(tmp), str(path))


def _clear_upgrade_state(prefix: Path) -> None:
    try:
        (Path(prefix) / UPGRADE_STATE_FILE).unlink()
    except OSError:
        pass
