"""安装包里有哪些文件 —— 打包（``build_bundle.py``）与 ``--from-dir`` 共用这一份清单。

两边各写一份的结果是：``--from-dir`` 指向仓库的 ``agent/`` 时，会把测试、打包脚本、
``__pycache__`` 一起装进版本目录，而且跑一次测试生成的 ``.pyc`` 就让内容指纹变了。

只用标准库、不做包内导入：``build_bundle.py`` 直接用它。
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Tuple

PACKAGE_NAME = "syncoj_agent"
LAUNCHER_NAME = "run_agent.py"

#: 包目录之外、与启动器同级的可选文件：升级公钥、服务端地址、统一密钥、装机策略。
OPTIONAL_TOP_FILES = ("bootstrap.key", "install_policy.json", "release-key.pub.json", "server.json")

EXCLUDE_DIRS = frozenset({
    "__pycache__", "tests", "tools", "packaging", ".pytest_cache", ".mypy_cache",
})
EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".pyd")


def package_files(root: Path) -> List[Path]:
    """``root/syncoj_agent/`` 里要分发的文件，按路径排序。"""
    package = root / PACKAGE_NAME
    files: List[Path] = []
    for path in sorted(package.rglob("*")):
        relative = path.relative_to(package)
        if not path.is_file() or set(relative.parts) & EXCLUDE_DIRS:
            continue
        if path.suffix in EXCLUDE_SUFFIXES or path.name.startswith("."):
            continue
        files.append(path)
    return files


def directory_entries(root: Path) -> List[Tuple[str, Path]]:
    """一个已解开的 Agent 目录里要装的全部文件：``[(相对路径, 来源)]``。"""
    entries = [
        (name, root / name)
        for name in (LAUNCHER_NAME,) + OPTIONAL_TOP_FILES
        if (root / name).is_file()
    ]
    entries += [(path.relative_to(root).as_posix(), path) for path in package_files(root)]
    return sorted(entries)
