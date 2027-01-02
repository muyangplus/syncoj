"""整站备份与恢复（§7.7）：数据库、代码、下发文件、成绩与密钥。

目录
----
::

    <备份目录>/                     0700：里面有密钥
    ├── objects/ab/<sha256>         文件内容，所有备份共用一份
    └── 20261222-030000-auto/       一次备份
        ├── summary.json            给列表看的几个数
        ├── manifest.json           每个文件在哪、内容是哪个 sha256
        ├── syncoj.db               数据库快照（SQLite 在线备份，可以直接打开）
        ├── server-id
        └── keys/                   发布签名密钥、统一注册密钥、考生页令牌密钥

内容共用一份，所以每天一次只多出当天新增的文件。备份目录与数据在同一块盘上时，``blobs/`` 里的
内容直接硬链接，不占额外空间：blob 按内容寻址、从不原地改写，删掉的只是那边的名字。
``source/``、``source_removed/`` 与 ``judge_result/`` 可能被评测器或教师就地改，一律拷贝；0.6.0 及以前的 blob 还与
``source/`` 硬链接着（链接数大于 1），也拷贝。

恢复只在命令行做，而且服务端必须停着（``algogauge-server backup restore``）。先把整份备份校验完、
在数据目录里拼好，再改名换入；原来的数据挪进 ``before-restore-<时间>/``，一个文件都不删。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, Iterator, List, Optional, Tuple

from sqlalchemy.orm import Session

from .. import __version__, keys
from ..config import BACKUP_DIRNAME, LEGACY_BACKUP_DIRNAME, Settings
from ..migrations import LATEST_VERSION
from ..models import EventLog, RuntimeSetting, iso_utc, utcnow
from ..timeutil import display_offset_minutes
from . import disk
from .filelock import FileLock
from .player_tokens import SECRET_NAME as PLAYER_TOKEN_KEY_NAME
from .self_update import contest_reason
from .server_id import SERVER_ID_FILE

__all__ = [
    "BackupError",
    "BackupRunner",
    "DEFAULTS",
    "create_backup",
    "list_backups",
    "load_settings",
    "restore",
    "save_settings",
    "serve_lock",
    "verify",
]

log = logging.getLogger(__name__)

SETTING_KEY = "backup"
DEFAULTS: Dict[str, Any] = {"enabled": True, "hour": 3, "keep": 7, "include_keys": True}

FORMAT = 1
DB_NAME = "syncoj.db"
OBJECTS = "objects"
PARTIAL = ".partial"
KEYS_DIR = "keys"
#: 按文件清单备份的目录。``blobs/`` 另算：文件名就是 sha256
TREES = ("source", "source_removed", "judge_result")

#: 场次进行中最多推迟这么久：忘了结束的场次不能让备份永远停着
MAX_POSTPONE = timedelta(hours=24)
#: 数据目录里的标记：见过进行中的场次，它结束后还欠一份备份。落在盘上而不是记在内存里 ——
#: 场次一结束，自动更新或关机往往紧跟着就来，重启后也得把这一份补上
OWED_NAME = ".backup-owed"
RETRY_INTERVAL = timedelta(hours=1)

_CHUNK = 1024 * 1024
_NAME = re.compile(r"^\d{8}-\d{6}-(auto|manual)(-\d+)?$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class BackupError(RuntimeError):
    """``detail`` 是一句能直接显示给管理员的中文。"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


# --------------------------------------------------------------------------- #
# 设置
# --------------------------------------------------------------------------- #


def _validate(values: Dict[str, Any]) -> Dict[str, Any]:
    hour, keep = int(values["hour"]), int(values["keep"])
    if not 0 <= hour <= 23:
        raise BackupError("备份时间必须在 0 到 23 点之间")
    if not 1 <= keep <= 90:
        raise BackupError("保留份数必须在 1 到 90 之间")
    return {
        "enabled": bool(values["enabled"]), "hour": hour, "keep": keep,
        "include_keys": bool(values["include_keys"]),
    }


def load_settings(session: Session) -> Dict[str, Any]:
    row = session.get(RuntimeSetting, SETTING_KEY)
    if row is None:
        return dict(DEFAULTS)
    try:
        return _validate({**DEFAULTS, **json.loads(row.value)})
    except (BackupError, ValueError, TypeError):
        log.warning("库里的备份设置读不出来，按默认值处理")
        return dict(DEFAULTS)


def save_settings(session: Session, values: Dict[str, Any]) -> Dict[str, Any]:
    """整份替换；不合法抛 :class:`BackupError`。"""
    resolved = _validate({**DEFAULTS, **values})
    text = json.dumps(resolved, sort_keys=True)
    row = session.get(RuntimeSetting, SETTING_KEY)
    if row is None:
        session.add(RuntimeSetting(key=SETTING_KEY, value=text))
    else:
        row.value = text
    session.flush()
    return resolved


# --------------------------------------------------------------------------- #
# 目录与锁
# --------------------------------------------------------------------------- #


def serve_lock(settings: Settings) -> FileLock:
    """服务端运行期间一直拿着；恢复要先拿到它，才能确定没有人在写数据。"""
    return FileLock(settings.data_root / ".serve.lock")


def _backup_lock(settings: Settings) -> FileLock:
    # 放数据目录：备份目录可能是网络盘，那上面的锁不一定可靠
    return FileLock(settings.data_root / ".backup.lock")


def _prepare_root(settings: Settings) -> Path:
    root = settings.backup_root
    for label, path in (("代码目录", settings.source_root), ("内容目录", settings.blob_root),
                        ("成绩目录", settings.judge_result_root), ("前端产物目录", settings.web_dist)):
        if path is not None and _inside(root, path):
            raise BackupError("备份目录不能放在%s（%s）里" % (label, path))
    if settings.backup_dir is not None and not settings.backup_dir.is_dir():
        # 不替人建：多半是那块盘没挂上，建出来就悄悄写进系统盘了
        raise BackupError("备份目录 %s 不存在，检查磁盘有没有挂上" % settings.backup_dir)
    try:
        root = _adopt_legacy_root(root)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(str(root), 0o700)
        except OSError:
            pass  # exFAT 等没有权限位：由 _is_private 如实判断
        (root / OBJECTS).mkdir(exist_ok=True)
    except OSError as exc:
        raise BackupError("备份目录 %s 不能写：%s" % (root, exc))
    return root


def _adopt_legacy_root(root: Path) -> Path:
    """``syncoj-backups/`` 改名成 ``algogauge-backups/``（ADR-0027）。拿着备份锁时调用。

    退回旧版本备份过的话两个都在：内容文件先并过来、快照后并，断在中间时每份快照都还完整，
    下次接着并。改不了名就照旧用旧的。"""
    if root.name not in (BACKUP_DIRNAME, LEGACY_BACKUP_DIRNAME):
        return root
    current, legacy = root.with_name(BACKUP_DIRNAME), root.with_name(LEGACY_BACKUP_DIRNAME)
    if not legacy.is_dir():
        return current
    try:
        if not current.exists():
            legacy.rename(current)
            return current
        for path in list(_walk(legacy / OBJECTS)):
            target = current / path.relative_to(legacy)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(path), str(target) + PARTIAL)
                os.replace(str(target) + PARTIAL, str(target))
        for path in _snapshots(legacy):
            if not (current / path.name).exists():
                path.rename(current / path.name)
        if not _snapshots(legacy):
            shutil.rmtree(str(legacy))
    except OSError as exc:
        log.warning("备份目录 %s 没能并进 %s：%s", legacy, current, exc)
        return current if current.exists() else legacy
    return current


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _is_private(root: Path) -> bool:
    """别的系统账号进不来。Windows 没有这组权限位，按数据目录的 ACL 继承，不判。"""
    return os.name == "nt" or not root.stat().st_mode & 0o077


def same_disk(settings: Settings) -> bool:
    try:
        return settings.data_root.stat().st_dev == settings.backup_root.stat().st_dev
    except OSError:
        return settings.backup_dir is None


# --------------------------------------------------------------------------- #
# 备份
# --------------------------------------------------------------------------- #


class _Pool:
    """``objects/``：按内容存一份。写之前看余量，写满了连选手代码都收不了。"""

    def __init__(self, root: Path, cancelled: Callable[[], bool]) -> None:
        self.root = root
        self.cancelled = cancelled
        self.added = 0

    def path_for(self, sha256: str) -> Path:
        return self.root / sha256[:2] / sha256

    def has(self, sha256: str, size: int) -> bool:
        try:
            return self.path_for(sha256).stat().st_size == size
        except OSError:
            return False

    def link(self, source: Path, sha256: str) -> bool:
        target = self.path_for(sha256)
        target.parent.mkdir(exist_ok=True)
        try:
            os.link(str(source), str(target))
        except FileNotFoundError:
            raise
        except OSError:
            return False
        return True

    def copy(self, source: Path) -> Tuple[str, int]:
        """拷进来并按**实际读到的内容**命名（评测器可能正在改这个文件）。"""
        self.check(source.stat().st_size)
        temporary = self.root / ".incoming"
        sha256, size = _copy(source, temporary)
        target = self.path_for(sha256)
        target.parent.mkdir(exist_ok=True)
        os.replace(str(temporary), str(target))
        self.added += size
        return sha256, size

    def check(self, incoming: int) -> None:
        if self.cancelled():
            raise BackupError("服务端正在停止，备份中断")
        current = disk.usage(self.root)
        if current is not None and current.room() < incoming:
            raise BackupError("备份目录所在的磁盘只剩 %s，放不下" % disk.format_bytes(current.free))


def _copy(source: Path, target: Path) -> Tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as reader, target.open("wb") as writer:
        for chunk in iter(lambda: reader.read(_CHUNK), b""):
            digest.update(chunk)
            size += len(chunk)
            writer.write(chunk)
        writer.flush()
        os.fsync(writer.fileno())
    return digest.hexdigest(), size


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as reader:
        for chunk in iter(lambda: reader.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _walk(root: Path) -> Iterator[Path]:
    """``root`` 下的普通文件；不跟符号链接。"""
    for folder, folders, names in os.walk(str(root)):
        folders.sort()
        for name in sorted(names):
            path = Path(folder) / name
            if path.is_file() and not path.is_symlink():
                yield path


def _snapshot_db(source: Path, target: Path) -> int:
    """在线备份；返回库结构版本。坏库不留：留下来会把好的那几份挤掉。"""
    os.close(os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    reader = sqlite3.connect(str(source), timeout=30)
    try:
        writer = sqlite3.connect(str(target))
        try:
            reader.backup(writer)
            # 快照要能单独拷走，不能带着 -wal
            writer.execute("PRAGMA journal_mode=DELETE")
            return _check_db(writer)
        finally:
            writer.close()
    except sqlite3.Error as exc:
        raise BackupError("备份数据库失败：%s" % exc)
    finally:
        reader.close()


def _check_db(connection: sqlite3.Connection) -> int:
    result = connection.execute("PRAGMA quick_check(1)").fetchone()[0]
    if result != "ok":
        raise BackupError("数据库文件已损坏：%s" % result)
    return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _write_secret(path: Path, data: bytes) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        os.chmod(str(path), 0o600)
    except OSError:
        pass


def _key_files(settings: Settings) -> Dict[str, Path]:
    found: Dict[str, Path] = {}
    if settings.key_dir is not None:
        for name in (keys.RELEASE_SIGNING_KEY_NAME, keys.RELEASE_PUBLIC_KEY_NAME, keys.BOOTSTRAP_KEY_NAME):
            found[name] = settings.key_dir / name
    if settings.release_signing_key is not None:
        found[keys.RELEASE_SIGNING_KEY_NAME] = settings.release_signing_key
    found[PLAYER_TOKEN_KEY_NAME] = settings.data_root / PLAYER_TOKEN_KEY_NAME
    return {name: path for name, path in found.items() if path.is_file()}


def create_backup(
    settings: Settings,
    trigger: str,
    keep: int,
    include_keys: bool,
    cancelled: Callable[[], bool] = lambda: False,
) -> Dict[str, Any]:
    """做一份备份并清掉多余的旧备份；返回它的摘要。失败抛 :class:`BackupError`。"""
    if not settings.db_path.is_file():
        raise BackupError("数据库不存在：%s" % settings.db_path)
    lock = _backup_lock(settings)
    if not lock.acquire():
        raise BackupError("另一个进程正在备份或恢复")
    try:
        root = _prepare_root(settings)
        try:
            summary = _create(settings, root, trigger, include_keys, cancelled)
            _prune(root, trigger, keep)
            return summary
        except OSError as exc:
            raise BackupError("备份失败：%s" % exc)
        finally:
            _collect_garbage(root)
    finally:
        lock.release()


def _create(
    settings: Settings, root: Path, trigger: str, include_keys: bool, cancelled: Callable[[], bool]
) -> Dict[str, Any]:
    now = utcnow()
    partial = root / PARTIAL
    if partial.exists():
        shutil.rmtree(str(partial))
    partial.mkdir(mode=0o700)
    pool = _Pool(root / OBJECTS, cancelled)
    problems: List[str] = []

    # 先库后文件：内容总是先落盘、再记进库，所以快照里引用的内容此刻都已经在盘上
    pool.check(settings.db_path.stat().st_size)
    schema = _snapshot_db(settings.db_path, partial / DB_NAME)

    blobs: Dict[str, int] = {}
    for path in _walk(settings.blob_root):
        sha256 = path.name
        if not _SHA256.match(sha256):
            continue  # .tmp/ 里没写完的
        try:
            info = path.stat()
            pool.check(0)
            if not pool.has(sha256, info.st_size) and not (info.st_nlink == 1 and pool.link(path, sha256)):
                actual, _size = pool.copy(path)
                if actual != sha256:
                    problems.append("blobs/%s/%s 内容已损坏" % (sha256[:2], sha256))
                    continue
        except FileNotFoundError:
            continue  # 备份途中被删掉的
        blobs[sha256] = info.st_size

    files: Dict[str, List[List[Any]]] = {}
    for tree in TREES:
        base = settings.data_root / tree
        entries = files[tree] = []
        for path in _walk(base):
            try:
                info = path.stat()
                pool.check(0)
                sha256, size = _hash(path), info.st_size
                if not pool.has(sha256, size):
                    sha256, size = pool.copy(path)
            except FileNotFoundError:
                continue
            entries.append([path.relative_to(base).as_posix(), sha256, size, int(info.st_mtime)])

    server_id = settings.data_root / SERVER_ID_FILE
    if server_id.is_file():
        _write_secret(partial / SERVER_ID_FILE, server_id.read_bytes())

    saved_keys: List[str] = []
    if include_keys and not _is_private(root):
        problems.append("备份目录收不紧权限（其他系统账号读得到），这一份没有放密钥")
    elif include_keys:
        (partial / KEYS_DIR).mkdir(mode=0o700)
        for name, path in sorted(_key_files(settings).items()):
            _write_secret(partial / KEYS_DIR / name, path.read_bytes())
            saved_keys.append(name)

    summary = {
        "format": FORMAT,
        "created_at": iso_utc(now),
        "trigger": trigger,
        "version": __version__,
        "schema": schema,
        "db_bytes": (partial / DB_NAME).stat().st_size,
        "files": len(blobs) + sum(len(entries) for entries in files.values()),
        "bytes": sum(blobs.values()) + sum(
            entry[2] for entries in files.values() for entry in entries if entry[1] not in blobs
        ),
        "added_bytes": pool.added,
        "keys": saved_keys,
        "problems": problems[:20],
    }
    manifest = {
        **summary, "db_sha256": _hash(partial / DB_NAME), "blobs": sorted(blobs.items()), "trees": files,
    }
    _write_secret(partial / "manifest.json", json.dumps(manifest).encode("ascii"))
    _write_secret(partial / "summary.json", json.dumps(summary).encode("ascii"))

    stamp = "%s-%s" % ((now + timedelta(minutes=display_offset_minutes())).strftime("%Y%m%d-%H%M%S"), trigger)
    target, index = root / stamp, 1
    while target.exists():
        index += 1
        target = root / ("%s-%d" % (stamp, index))
    os.rename(str(partial), str(target))
    log.info("已备份到 %s（%d 个文件，新增 %s）", target, summary["files"], disk.format_bytes(pool.added))
    return {**summary, "name": target.name}


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _snapshots(root: Path) -> List[Path]:
    """新的在前。"""
    try:
        found = [path for path in root.iterdir() if _NAME.match(path.name) and path.is_dir()]
    except OSError:
        return []
    return sorted(found, key=lambda path: (path.name[:15], len(path.name), path.name), reverse=True)


def list_backups(root: Path) -> List[Dict[str, Any]]:
    """新的在前。摘要读不出来的不列。"""
    found = []
    for path in _snapshots(root):
        summary = _read_json(path / "summary.json")
        if summary is not None:
            found.append({**summary, "name": path.name})
    return found


def _prune(root: Path, trigger: str, keep: int) -> None:
    """定时与手动各留 ``keep`` 份：手动多点几次，不该把前几天的都挤掉。"""
    same = [path for path in _snapshots(root) if path.name.split("-")[2] == trigger]
    for path in same[keep:]:
        shutil.rmtree(str(path))


def _collect_garbage(root: Path) -> None:
    """删掉没有任何备份引用的内容。有一份清单读不出来就整个不删。"""
    try:
        shutil.rmtree(str(root / PARTIAL), ignore_errors=True)
        used = set()
        for path in _snapshots(root):
            manifest = _read_json(path / "manifest.json")
            if manifest is None:
                log.warning("读不出 %s 的清单，这次不清理旧内容", path)
                return
            used.update(sha256 for sha256, _size in manifest["blobs"])
            used.update(entry[1] for entries in manifest["trees"].values() for entry in entries)
        for path in _walk(root / OBJECTS):
            if path.name not in used:
                path.unlink()
    except (OSError, KeyError, TypeError, ValueError) as exc:
        log.warning("清理旧备份内容失败：%s", exc)


# --------------------------------------------------------------------------- #
# 恢复（服务端停着）
# --------------------------------------------------------------------------- #


def find(root: Path, name: str) -> Path:
    """``latest`` 或某一份的名字。"""
    snapshots = _snapshots(root)
    if not snapshots:
        raise BackupError("%s 里没有备份" % root)
    if name == "latest":
        return snapshots[0]
    for path in snapshots:
        if path.name == name:
            return path
    raise BackupError("没有这份备份：%s" % name)


def _safe_relative(raw: Any) -> str:
    """清单里的相对路径只能落在自己那棵树里：备份可能是从别处拷来的。"""
    text = str(raw)
    if os.name == "nt" and ("\\" in text or ":" in text):
        raise BackupError("备份清单里有不合法的路径：%s" % text)
    if any(part in ("", ".", "..") for part in text.split("/")) or "\x00" in text:
        raise BackupError("备份清单里有不合法的路径：%s" % text)
    return text


def verify(snapshot: Path) -> Tuple[Dict[str, Any], List[str]]:
    """逐个文件核对 sha256，返回 ``(清单, 坏掉或缺失的内容)``。

    数据库或清单本身坏了直接抛；个别内容坏了由调用方决定要不要跳过它们继续 ——
    出事之后，少几个文件的恢复好过不恢复。
    """
    manifest = _read_json(snapshot / "manifest.json")
    if manifest is None:
        raise BackupError("读不出备份清单：%s" % (snapshot / "manifest.json"))
    try:
        if manifest["format"] != FORMAT:
            raise BackupError("这份备份的格式（%s）当前版本不认识" % manifest["format"])
        if manifest["schema"] > LATEST_VERSION:
            raise BackupError("备份来自更新的算衡 %s，先把服务端升级到同一版本" % manifest["version"])
        contents = {sha256: size for sha256, size in manifest["blobs"]}
        manifest["trees"].setdefault("source_removed", [])  # 0.8.0 及以前的备份没有这一棵
        for tree in TREES:
            for name, sha256, size, _mtime in manifest["trees"][tree]:
                _safe_relative(name)
                contents[sha256] = size
        db_sha256 = manifest["db_sha256"]
    except (KeyError, TypeError, ValueError):
        raise BackupError("备份清单不完整：%s" % (snapshot / "manifest.json"))
    pool = _Pool(snapshot.parent / OBJECTS, lambda: False)
    damaged: List[str] = []
    try:
        if _hash(snapshot / DB_NAME) != db_sha256:
            raise BackupError("备份里的数据库已损坏（sha256 不一致）")
        for sha256 in contents:
            if not _SHA256.match(str(sha256)):
                raise BackupError("备份清单不完整：%s" % (snapshot / "manifest.json"))
            try:
                intact = _hash(pool.path_for(sha256)) == sha256
            except OSError:
                intact = False
            if not intact:
                damaged.append(sha256)
    except OSError as exc:
        raise BackupError("备份不完整：%s" % exc)
    return manifest, damaged


def restore(
    settings: Settings, snapshot: Path, manifest: Dict[str, Any], skip: Iterable[str] = ()
) -> Dict[str, Any]:
    """用 ``verify`` 过的备份换掉现有数据，跳过 ``skip`` 里的内容。返回 ``{"previous": 旧数据目录, "keys": …, "key_dir": …}``。

    任何一步失败都换回原样再抛 :class:`BackupError`。
    """
    settings.data_root.mkdir(parents=True, exist_ok=True)
    locks = (serve_lock(settings), _backup_lock(settings))
    if not locks[0].acquire():
        raise BackupError("服务端还在运行，先停掉它")
    try:
        if not locks[1].acquire():
            raise BackupError("另一个进程正在备份或恢复")
        try:
            return _restore(settings, snapshot, manifest, frozenset(skip))
        finally:
            locks[1].release()
    finally:
        locks[0].release()


def _restore(
    settings: Settings, snapshot: Path, manifest: Dict[str, Any], skip: FrozenSet[str]
) -> Dict[str, Any]:
    root = settings.data_root
    staging = root / ".restore-new"
    stamp = (utcnow() + timedelta(minutes=display_offset_minutes())).strftime("%Y%m%d-%H%M%S")
    previous = root / ("before-restore-" + stamp)
    undo: List[Callable[[], None]] = []
    try:
        if staging.exists():
            shutil.rmtree(str(staging))
        staging.mkdir(mode=0o700)
        previous.mkdir(mode=0o700)
        _stage(snapshot, manifest, staging, skip)
        key_dir = _restore_keys(snapshot / KEYS_DIR, previous / KEYS_DIR, undo)

        arriving = sorted(path.name for path in staging.iterdir())
        for name in arriving + [DB_NAME + "-wal", DB_NAME + "-shm"]:
            if (root / name).exists():
                _move(root / name, previous / name, undo)
        for name in arriving:
            _move(staging / name, root / name, undo)
    except (OSError, BackupError) as exc:
        for step in reversed(undo):
            try:
                step()
            except OSError as again:  # pragma: no cover - 磁盘出错时尽力而为
                log.error("换回原数据时出错：%s（原数据在 %s）", again, previous)
        try:
            previous.rmdir()
        except OSError:
            pass
        raise BackupError("恢复失败，数据保持原样：%s" % (getattr(exc, "detail", None) or exc))
    finally:
        shutil.rmtree(str(staging), ignore_errors=True)
    return {"previous": previous, "keys": manifest.get("keys") or [], "key_dir": key_dir}


def _move(source: Path, target: Path, undo: List[Callable[[], None]]) -> None:
    os.rename(str(source), str(target))
    undo.append(lambda: os.rename(str(target), str(source)))


def _stage(snapshot: Path, manifest: Dict[str, Any], staging: Path, skip: FrozenSet[str]) -> None:
    pool = _Pool(snapshot.parent / OBJECTS, lambda: False)

    def place(sha256: str, size: int, target: Path, link_from: Optional[Path]) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if link_from is not None:
            try:
                os.link(str(link_from), str(target))
                return
            except OSError:
                pass
        current = disk.usage(staging)
        if current is not None and current.room() < size:
            raise BackupError("数据目录所在的磁盘只剩 %s，放不下" % disk.format_bytes(current.free))
        actual, _size = _copy(pool.path_for(sha256), target)
        if actual != sha256:
            raise BackupError("备份里的内容已损坏：%s" % pool.path_for(sha256))

    (staging / "blobs").mkdir()
    for sha256, size in manifest["blobs"]:
        if sha256 not in skip:
            place(sha256, size, staging / "blobs" / sha256[:2] / sha256, pool.path_for(sha256))
    for tree in TREES:
        (staging / tree).mkdir()
        for name, sha256, size, mtime in manifest["trees"][tree]:
            if sha256 in skip:
                continue
            target = staging / tree / _safe_relative(name)
            place(sha256, size, target, None)  # 会被就地改，不能与备份或 blobs/ 是同一份
            os.utime(str(target), (mtime, mtime))
    _copy(snapshot / DB_NAME, staging / DB_NAME)
    os.chmod(str(staging / DB_NAME), 0o600)
    for name, path in (
        (SERVER_ID_FILE, snapshot / SERVER_ID_FILE),
        (PLAYER_TOKEN_KEY_NAME, snapshot / KEYS_DIR / PLAYER_TOKEN_KEY_NAME),
    ):
        if path.is_file():
            _write_secret(staging / name, path.read_bytes())


def _restore_keys(source: Path, previous: Path, undo: List[Callable[[], None]]) -> Optional[Path]:
    """把密钥放回密钥目录；原来的（内容不同时）先存进 ``previous``。返回放到了哪。"""
    names = (keys.RELEASE_SIGNING_KEY_NAME, keys.RELEASE_PUBLIC_KEY_NAME, keys.BOOTSTRAP_KEY_NAME)
    present = [name for name in names if (source / name).is_file()]
    where = keys.key_dir_for_write()
    if not present or where is None:
        return None
    keys.ensure_key_dir(where)
    explicit = os.environ.get("ALGOGAUGE_RELEASE_KEY")
    for name in present:
        target = where / name
        if name == keys.RELEASE_SIGNING_KEY_NAME and explicit:
            target = Path(explicit).expanduser()
        data = (source / name).read_bytes()
        old = target.read_bytes() if target.is_file() else None
        if old == data:
            continue
        if old is None:
            undo.append(lambda path=target: path.unlink() if path.exists() else None)
        else:
            previous.mkdir(mode=0o700, exist_ok=True)
            _write_secret(previous / name, old)
            undo.append(lambda path=target, content=old: _write_secret(path, content))
        _write_secret(target, data)
    return where


# --------------------------------------------------------------------------- #
# 运行期
# --------------------------------------------------------------------------- #


def _next_run(last: datetime, hour: int) -> datetime:
    """``last`` 之后第一个显示时区的 ``hour`` 点（UTC）。"""
    offset = timedelta(minutes=display_offset_minutes())
    local = last + offset
    candidate = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if candidate <= local:
        candidate += timedelta(days=1)
    return candidate - offset


class BackupRunner:
    """一个进程一份，挂在 ``AppContext`` 上。定时与手动共用一把锁，同时只跑一份。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started_at = utcnow()
        self.running = False
        self.error: Optional[str] = None
        self.failed_at: Optional[datetime] = None
        self.waiting: Optional[str] = None

    def next_run(self, settings: Settings, hour: int) -> datetime:
        """从没备份过时就是现在（服务端启动那一刻）。"""
        snapshots = list_backups(settings.backup_root)
        if not snapshots:
            return self._started_at
        return _next_run(_parse(snapshots[0]["created_at"]), hour)

    def tick(self, ctx, now: Optional[datetime] = None) -> bool:
        """到点就备份；返回这一轮有没有跑。"""
        now = now or utcnow()
        with ctx.db.session() as session:
            settings = load_settings(session)
            contest = contest_reason(session)
        owed = ctx.settings.data_root / OWED_NAME
        self.waiting = None
        if not settings["enabled"]:
            return False
        if contest and not owed.exists():
            owed.touch()
        due_at = self.next_run(ctx.settings, settings["hour"])
        if due_at > now and (contest or not owed.exists()):
            return False
        if contest and now - due_at < MAX_POSTPONE:
            self.waiting = contest
            return False
        if self.failed_at is not None and now - self.failed_at < RETRY_INTERVAL:
            return False
        return self._run(ctx, settings, "auto", None)

    def start(self, ctx, by: str) -> bool:
        """手动备份，在自己的线程里跑；已经在跑返回 ``False``。"""
        with ctx.db.session() as session:
            settings = load_settings(session)
        with self._lock:
            if self.running or self._stop.is_set():
                return False
            self.running = True
        self._thread = threading.Thread(
            target=self._finish, args=(ctx, settings, "manual", by), name="backup"
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        """服务端退出：正在做的那一份在下一个文件处停下，不留半份。"""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join()

    def _run(self, ctx, settings: Dict[str, Any], trigger: str, by: Optional[str]) -> bool:
        with self._lock:
            if self.running or self._stop.is_set():
                return False
            self.running = True
        self._finish(ctx, settings, trigger, by)
        return True

    def _finish(self, ctx, settings: Dict[str, Any], trigger: str, by: Optional[str]) -> None:
        before = self.error
        try:
            summary = create_backup(
                ctx.settings, trigger, settings["keep"], settings["include_keys"], self._stop.is_set
            )
            self.error = self.failed_at = None
            try:
                (ctx.settings.data_root / OWED_NAME).unlink()
            except FileNotFoundError:
                pass
            problems = summary["problems"]
            self._record(
                ctx, "warning" if problems else "info",
                "已备份：%s（%s）%s" % (
                    summary["name"], disk.format_bytes(summary["bytes"] + summary["db_bytes"]),
                    "；" + "；".join(problems) if problems else "",
                ), by,
            )
            ctx.notifier.backup(ctx, None)
        except Exception as exc:
            if self._stop.is_set():
                return
            self.error = exc.detail if isinstance(exc, BackupError) else "备份失败：%s" % exc
            self.failed_at = utcnow()
            log.error("%s", self.error, exc_info=not isinstance(exc, BackupError))
            # 每小时重试一次，同一个原因只记一条审计
            if self.error != before:
                self._record(ctx, "error", self.error, by)
            ctx.notifier.backup(ctx, self.error)
        finally:
            self.running = False

    @staticmethod
    def _record(ctx, level: str, message: str, by: Optional[str]) -> None:
        with ctx.db.session() as session:
            session.add(EventLog(
                level=level, category="backup", message=message,
                meta_json=json.dumps({"by": by}, ensure_ascii=False) if by else None,
            ))


def _parse(text: str) -> datetime:
    return datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")
