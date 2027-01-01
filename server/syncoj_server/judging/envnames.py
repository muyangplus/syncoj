"""环境变量改名（ADR-0026）：``SYNCOJ_*`` → ``ALGOGAUGE_*``。

写在启动脚本、systemd 单元、计划任务里的旧名字我们改不到。悄悄不认的话，服务端会退回默认的数据目录和
端口，看上去像数据丢了；所以照样生效，并在启动时逐个提示改名。代码里只读新名字。

放在 ``judging`` 下：评测机单独打包，只带这个目录。
"""

from __future__ import annotations

import os
from typing import List, MutableMapping, Optional, Tuple

LEGACY_PREFIX = "SYNCOJ_"
PREFIX = "ALGOGAUGE_"


def adopt_legacy(environ: Optional[MutableMapping[str, str]] = None) -> List[Tuple[str, str]]:
    """把旧名字的值补到新名字上，返回这次补了哪些 ``(旧, 新)``。两个都设了以新的为准。

    旧的留着不删：自更新失败退回旧版本时，旧程序还要读它。
    """
    env = os.environ if environ is None else environ
    adopted = []
    for old in sorted(name for name in env if name.startswith(LEGACY_PREFIX)):
        new = PREFIX + old[len(LEGACY_PREFIX):]
        if new not in env:
            env[new] = env[old]
            adopted.append((old, new))
    return adopted


def notice(adopted: List[Tuple[str, str]]) -> str:
    """给人看的提示，一行。"""
    return "环境变量改名了，这次仍按旧名字的值运行，请改过来：" + "，".join("%s → %s" % pair for pair in adopted)
