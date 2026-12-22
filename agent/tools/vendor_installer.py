#!/usr/bin/env python3
"""把安装器要用的 Agent 模块逐字节拷进 ``agent/packaging/syncoj_install/``。

安装器运行时目标机上还没有 Agent 代码，又不能为了验签先去 import 一份尚未验证的包，
所以它必须自带这几份代码。改了源文件之后重新跑一次::

    python agent/tools/vendor_installer.py           # 重新生成
    python agent/tools/vendor_installer.py --check   # 只比对，不一致时退出码 1

路径校验（``safepath.py`` 与服务端 ``paths.py``）不走这一套：那是刻意保持的两份独立实现。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import List, Optional

AGENT_ROOT = Path(__file__).resolve().parents[1]
SOURCE = AGENT_ROOT / "syncoj_agent"
TARGET = AGENT_ROOT / "packaging" / "syncoj_install"

#: ``{Agent 里的源文件: 安装器里的拷贝}``
VENDORED = {"bundle.py": "vendored_bundle.py", "rsa.py": "vendored_rsa.py"}


def outdated() -> List[str]:
    """与源文件不一致（或缺失）的拷贝。"""
    return [
        copy for name, copy in sorted(VENDORED.items())
        if not (TARGET / copy).is_file()
        or (TARGET / copy).read_bytes() != (SOURCE / name).read_bytes()
    ]


def main(argv: Optional[List[str]] = None) -> int:
    check = "--check" in (sys.argv[1:] if argv is None else argv)
    stale = outdated()
    if check:
        for copy in stale:
            print("与源文件不一致: %s（跑 python agent/tools/vendor_installer.py）" % copy)
        return 1 if stale else 0
    for name, copy in VENDORED.items():
        if copy in stale:
            (TARGET / copy).write_bytes((SOURCE / name).read_bytes())
            print("已更新 %s" % copy)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
