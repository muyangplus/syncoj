"""服务端磁盘余量（§7.8）：低于阈值时提醒，并给选手代码留一截空间。

写满之后收不了代码，也写不了数据库，而这两件事恰好都发生在考试收尾的时候。所以除了提醒，
**会占大块空间的管理操作**（上传下发文件、数据包、发布包，以及备份）在快写满时先被拒掉
（:func:`ensure_room`），剩下的空间只留给选手代码与数据库。
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..errors import ApiError
from ..models import EventLog

__all__ = ["DiskUsage", "DiskWatch", "ensure_room", "thresholds", "usage", "watched"]

log = logging.getLogger(__name__)

_MIB = 1024 * 1024
_GIB = 1024 * _MIB

LEVEL_TEXT = {"ok": "已恢复", "warning": "偏低", "critical": "即将写满"}


def thresholds(total: int) -> Tuple[int, int]:
    """``(提醒线, 告急线)``：剩余字节低于它就算。

    按比例算，但两头都封住：大盘的 10% 有几百 GB，不值得提醒；小盘的 3% 又不够收一场代码。
    """
    warning = min(max(total // 10, _GIB), 5 * _GIB)
    critical = min(max(total * 3 // 100, 200 * _MIB), _GIB)
    return warning, critical


@dataclass(frozen=True)
class DiskUsage:
    free: int
    total: int
    #: ``ok`` / ``warning`` / ``critical``
    level: str

    def room(self) -> int:
        """离告急线还有多少字节可写。"""
        return self.free - thresholds(self.total)[1]


def usage(path: Path) -> Optional[DiskUsage]:
    """``path`` 所在磁盘的余量；读不出来返回 ``None``（不提醒，也不拦）。"""
    try:
        raw = shutil.disk_usage(str(path))
    except OSError as exc:
        log.warning("读不出 %s 的磁盘余量：%s", path, exc)
        return None
    warning, critical = thresholds(raw.total)
    level = "critical" if raw.free < critical else "warning" if raw.free < warning else "ok"
    return DiskUsage(free=raw.free, total=raw.total, level=level)


def watched(settings) -> List[Tuple[str, DiskUsage]]:
    """要盯的磁盘：数据目录，以及在另一块盘上的备份目录。"""
    paths = [("数据目录", settings.data_root)]
    if settings.backup_dir is not None and _other_disk(settings.backup_dir, settings.data_root):
        paths.append(("备份目录", settings.backup_dir))
    return [(label, found) for label, found in ((label, usage(path)) for label, path in paths) if found]


def _other_disk(left: Path, right: Path) -> bool:
    try:
        return left.stat().st_dev != right.stat().st_dev
    except OSError:
        return False  # 没挂上：由备份自己报


def format_bytes(size: int) -> str:
    if size >= _GIB:
        return "%.1f GB" % (size / _GIB)
    return "%.0f MB" % (size / _MIB) if size >= _MIB else "%.0f KB" % (size / 1024)


def ensure_room(ctx, incoming: Optional[int]) -> None:
    """再写 ``incoming`` 字节会不会压到告急线；会就 507。选手代码上传**不走**这里。"""
    current = usage(ctx.settings.data_root)
    if current is not None and current.room() < (incoming or 0):
        raise ApiError(
            507, "disk_full",
            "服务端磁盘只剩 %s，要留给选手代码，这次没有保存" % format_bytes(current.free),
        )


class DiskWatch:
    """记住上一次的级别，只在**变化时**写审计。只在内存里：重启后仍偏低就再记一条。"""

    def __init__(self) -> None:
        self._levels: Dict[str, str] = {}

    def check(self, ctx) -> None:
        for label, current in watched(ctx.settings):
            self._check(ctx, label, current)

    def _check(self, ctx, label: str, current: DiskUsage) -> None:
        before = self._levels.get(label, "ok")
        self._levels[label] = current.level
        message = "%s所在磁盘空间%s：剩余 %s / %s" % (
            label, LEVEL_TEXT[current.level], format_bytes(current.free), format_bytes(current.total)
        )
        ctx.notifier.disk(ctx, label, current.level, message)
        if current.level == before:
            return
        level = {"ok": "info", "warning": "warning", "critical": "error"}[current.level]
        log.log(logging.INFO if level == "info" else logging.WARNING, "%s", message)
        with ctx.db.session() as session:
            session.add(EventLog(level=level, category="disk_space", message=message))
