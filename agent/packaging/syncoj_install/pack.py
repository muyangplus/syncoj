"""把安装器打成单个文件：shebang + zip（与 ``zipapp`` 同一种格式）。

装机入口、``bootstrap.sh`` 与管理单元都只认**一个** ``install.py``；源码则拆成
``syncoj_install/`` 包。产物仍叫 ``install.py`` —— ``python3 install.py`` 看的是内容
不是扩展名，里面是 zip 就从 zip 里跑，所以命令行与各处文档都不用变。

包里还带着完整的 ``syncoj_agent/``：root 的注册单元用它注册（``install.py --provision``），
不去执行发布目录里的代码 —— 那份会随自更新换掉。

本模块只用标准库、不做包内导入：服务端与 ``scripts/release.py`` 按路径单独加载它。
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Optional

PACKAGE_DIR = Path(__file__).resolve().parent
AGENT_PACKAGE_DIR = PACKAGE_DIR.parents[1] / "syncoj_agent"
SHEBANG = b"#!/usr/bin/env python3\n"
MAIN = "from syncoj_install.cli import main\n\nraise SystemExit(main())\n"


def running_archive() -> Optional[Path]:
    """正在运行的单文件安装器；从源码目录跑时是 ``None``。"""
    archive = PACKAGE_DIR.parent
    return archive if archive.is_file() else None


def single_file_bytes() -> bytes:
    """单文件安装器的内容。同一份源码每次产出同样的字节（时间戳固定、顺序固定）。"""
    archive = running_archive()
    if archive is not None:
        return archive.read_bytes()
    buffer = io.BytesIO()
    buffer.write(SHEBANG)
    with zipfile.ZipFile(buffer, "a", compression=zipfile.ZIP_DEFLATED) as bundle:
        entries = [("__main__.py", MAIN.encode("utf-8"))]
        for path in sorted(AGENT_PACKAGE_DIR.glob("*.py")) + sorted(PACKAGE_DIR.glob("*.py")):
            # 行尾统一成 LF：Windows 检出的 CRLF 不该让产物变样
            entries.append(
                ("%s/%s" % (path.parent.name, path.name), path.read_bytes().replace(b"\r\n", b"\n"))
            )
        for name, payload in entries:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o644 << 16
            bundle.writestr(info, payload)
    return buffer.getvalue()
