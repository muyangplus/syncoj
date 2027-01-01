"""自更新上来的服务端：补上新命令、收走旧命令（ADR-0025）。

0.14.0 的自更新只换程序文件，不重跑 pip，装出来的命令还是旧名字；更早的会重跑，旧命令当场没了。pip 生成的启动文件里只写了要调用哪个
函数，没有命令名，照抄一份换个文件名就是新命令（Windows 的 .exe 也一样）。

旧命令留到第一次用新命令启动服务端为止：更新默认是自动的，当场删掉的话，还写着旧命令的
systemd 单元和计划任务下次开机就起不来。新装的、自己跑过 pip 的没有旧命令。
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import sysconfig
from pathlib import Path
from typing import Optional

from .services.self_update import Updater, version_key

log = logging.getLogger("syncoj")

RENAMED = (("syncoj-server", "algogauge-server"), ("syncoj-judge", "algogauge-judge"))
SUFFIX = ".exe" if os.name == "nt" else ""


def updated_from_old_name(updater: Updater) -> bool:
    """上一次自更新是不是从还叫旧命令的版本（0.15.0 之前）升上来的。"""
    result = updater.last_result() or {}
    previous = result.get("previous")
    return bool(result.get("ok")) and isinstance(previous, str) and version_key(previous) < version_key("0.15.0")


def _copy(source: Path, target: Path) -> None:
    temporary = target.with_name(target.name + ".tmp")
    shutil.copy2(str(source), str(temporary))
    os.replace(str(temporary), str(target))


def migrate(scripts: Optional[Path] = None, argv0: Optional[str] = None, self_updated: bool = False) -> None:
    """``serve`` 启动时调用。做不成只记日志：旧命令照样能用，不能因此起不来。"""
    scripts = scripts if scripts is not None else Path(sysconfig.get_path("scripts"))
    started_as = Path(argv0 if argv0 is not None else sys.argv[0]).name
    if started_as.lower().endswith(".exe"):
        started_as = started_as[:-4]
    for old_name, new_name in RENAMED:
        old, new = scripts / (old_name + SUFFIX), scripts / (new_name + SUFFIX)
        with_new = started_as == RENAMED[0][1]
        try:
            if not old.is_file():
                if self_updated and not with_new and new.is_file():
                    _copy(new, old)  # 自更新时 pip 删掉的：还给写着旧命令的启动项
                continue
            if not new.exists():
                _copy(old, new)
            if not with_new:
                log.warning("命令改名了：%s → %s。启动脚本、systemd 单元、计划任务里的请改过来", old_name, new)
            else:
                old.unlink()
                log.info("已删除旧命令 %s", old)
        except OSError as exc:
            log.warning("没能把命令 %s 换成 %s：%s", old_name, new_name, exc)
