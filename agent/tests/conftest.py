"""Agent 测试夹具。

Agent 本身零依赖，测试需要 pytest —— 但 pytest 只在开发机上用，
不会出现在考试机。``agent/pyproject.toml`` 也只声明 pytest 配置，不声明依赖。
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import os
import shutil
import sys
import uuid
from pathlib import Path
from typing import Iterator, List

import pytest

AGENT_ROOT = Path(__file__).resolve().parents[1]
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))

REPO_ROOT = AGENT_ROOT.parent
TMP_ROOT = REPO_ROOT / ".pytest-tmp" / "agent"


@pytest.fixture(scope="session", autouse=True)
def _basetemp_must_not_be_our_workdir_root(pytestconfig) -> None:
    """``--basetemp`` 不能和这个文件里的 ``TMP_ROOT`` 是同一个目录。

    踩过一次，而且现象极具误导性：两者曾经都是 ``.pytest-tmp/agent``，于是
    pytest 在**第一次**用到 ``tmp_path`` 时会清空整个 basetemp —— 而那时里面
    已经躺着本次会话里别的测试的临时目录，其中 ``state/agent.log`` 还被日志
    处理器占着（Windows 上删不掉）。报出来是一串

        PermissionError: [WinError 32] 另一个程序正在使用此文件

    指向一个跟被测代码毫无关系的文件，而且只在某些测试**顺序**下出现。

    读的是命令行给的 ``--basetemp``，不是 ``tmp_path_factory.getbasetemp()``：
    后者会在夹具里**建目录**，而它的父目录不存在时抛的是
    ``FileNotFoundError`` —— 一个关于路径、与被测代码毫无关系的报错。
    """
    given = getattr(pytestconfig.option, "basetemp", None)
    if not given:
        return  # 没给 --basetemp 就落在系统临时目录里，不可能和我们撞
    base = Path(given).resolve()
    ours = TMP_ROOT.resolve()
    # 危险的是**basetemp 把 TMP_ROOT 包住**（或者就等于它）：pytest 清空 basetemp
    # 时会把 TMP_ROOT 连同里面正在用的临时目录一起删掉。
    # 反过来（basetemp 落在 TMP_ROOT 里面）是安全的 —— 清空只动它自己那一棵。
    dangerous = base == ours or base in ours.parents
    assert not dangerous, (
        "--basetemp（%s）把 TMP_ROOT（%s）包住了，或者就等于它。\n"
        "pytest 会清空 basetemp，于是这里正在用的临时目录会被一起删掉；\n"
        "表现是 Windows 上删文件失败引发的 PermissionError。\n"
        "请在 scripts/check.py 里把 basetemp 指到 .pytest-tmp/basetemp/ 这类独立目录。"
        % (base, ours)
    )


@pytest.fixture()
def workdir() -> Iterator[Path]:
    """仓库内的临时目录。

    不用 ``tempfile``：受限环境下它对新建目录做 chmod 会失败，反而留下删不掉的
    残留目录污染 git。
    """
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    path = TMP_ROOT / uuid.uuid4().hex[:12]
    path.mkdir(parents=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def make_tree(root: Path, files) -> None:
    """按 ``{"相对路径": b"内容"}`` 建目录树。"""
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))


class _LogCollector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.items: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - 平凡
        self.items.append(record)


@pytest.fixture()
def capture_logs():
    """按 logger 名收集日志：``records = capture_logs("syncoj.agent.client")``。

    为什么不直接用 ``caplog``：有别的用例会调 ``setup_logging()``，而那一句是
    ``root.handlers = []`` —— pytest 挂在 root 上的捕获 handler 会被一起换掉，
    于是 caplog 之后什么都看不到（单独跑绿、全量跑红，而且报的是"日志条数是 0"）。
    挂在具体 logger 上的 handler 不受影响。
    """

    def factory(name: str) -> List[logging.LogRecord]:
        logger = logging.getLogger(name)
        handler = _LogCollector()
        old_level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        installed.append((logger, handler, old_level))
        return handler.items

    installed = []
    try:
        yield factory
    finally:
        for logger, handler, old_level in installed:
            logger.removeHandler(handler)
            logger.setLevel(old_level)


class InstallerFacade:
    """把 ``syncoj_install`` 包的各模块当成一个模块来读、来打补丁。

    安装器拆成多个模块后，``from .system import run`` 让同一个名字出现在好几个模块里；
    ``monkeypatch.setattr(installer_module, "run", …)`` 必须**每一处都换掉**，漏一处就是
    "补丁打在空气上"、被测代码照旧去跑真的 systemctl。读取时哪一处都一样，取第一处。
    """

    def __init__(self, modules) -> None:
        object.__setattr__(self, "_modules", tuple(modules))
        object.__setattr__(self, "_originals", {})

    def __getattr__(self, name):
        for module in self._modules:
            if name in vars(module):
                return vars(module)[name]
        raise AttributeError(name)

    def __setattr__(self, name, value) -> None:
        holders = [module for module in self._modules if name in vars(module)]
        if not holders:
            raise AttributeError(name)
        self._originals.setdefault(name, vars(holders[0])[name])
        for module in holders:
            setattr(module, name, value)

    def __delattr__(self, name) -> None:
        """新版 pytest 撤销补丁时对"不在实例自己 ``__dict__`` 里"的名字用 ``delattr``：换回原值。"""
        if name not in self._originals:
            raise AttributeError(name)
        setattr(self, name, self._originals[name])


@pytest.fixture(scope="session")
def installer_module():
    """安装器（``packaging/syncoj_install``）—— **整个测试会话只加载一次**。

    ``packaging/`` 不在 Agent 的 import 路径上，这里加进去。补丁都经
    :class:`InstallerFacade` 打，别的测试文件不要自己再加载一份。
    """
    packaging = AGENT_ROOT / "packaging"
    if str(packaging) not in sys.path:
        sys.path.insert(0, str(packaging))
    names = sorted(path.stem for path in (packaging / "syncoj_install").glob("*.py"))
    facade = InstallerFacade(
        importlib.import_module("syncoj_install." + name) for name in names if name != "__init__"
    )
    sys.modules["syncoj_installer"] = facade
    return facade


# --------------------------------------------------------------------------- #
# 安装器沙箱：测试绝不碰宿主的系统路径
# --------------------------------------------------------------------------- #
#
# ``install.py`` 里有几处**写死的系统路径**（``/usr/local/lib/syncoj``、
# ``/etc/sudoers.d/syncoj-uninstall``），而且 ``--skip-service`` 管不住注册单元的
# ``systemctl enable/start``。以 root 跑测试时（容器里的 CI 通常就是 root），整机
# 安装用例会**真的往宿主写 sudoers、真的去 enable 单元** —— 审计时实测发生过。
#
# 根治是让所有路径由一个 ``Layout(root)`` 派生（重构计划阶段 2）；在那之前，
# 这里对**每一个**测试兜底：
#
# * 把那几处常量改指到本次会话的临时目录；
# * ``systemctl`` 一律"不存在"（测试从不需要真的管理宿主的服务）；
# * 以 root 跑时模拟"用 sudo 装机"（``SUDO_USER``）：默认运行账号就不会算成
#   root，否则 preflight 会按设计拒绝，整批用例因为"跑测试的人是谁"而红。

SANDBOX_SYSTEM_ROOT = REPO_ROOT / ".pytest-tmp" / "agent-sysroot"

#: 以 root 跑测试时模拟的装机人。它在宿主上多半不存在 —— chown 失败会被安装器
#: 报成警告，这正是"用户名有了、账号还没建"的真实情形。
SANDBOX_SUDO_USER = "syncoj-test"


def pytest_configure(config) -> None:
    config.addinivalue_line(
        "markers",
        "real_system_paths: 只**渲染**单元 / sudoers 文本、断言其中的真实系统路径；"
        "沙箱不改写路径常量（systemctl 与 SUDO_USER 仍然隔离）。"
        "带这个标记的用例不得写盘到那些路径。",
    )


@pytest.fixture(autouse=True)
def _installer_never_touches_the_host(installer_module, monkeypatch, request) -> None:
    root = SANDBOX_SYSTEM_ROOT / uuid.uuid4().hex[:8]
    if request.node.get_closest_marker("real_system_paths") is None:
        helper = root / "usr" / "local" / "lib" / "syncoj"
        monkeypatch.setattr(installer_module, "HELPER_DIR", helper)
        monkeypatch.setattr(installer_module, "SELF_UNINSTALL_PATH", helper / "self_uninstall.sh")
        monkeypatch.setattr(installer_module, "VERIFY_TOKEN_PATH", helper / "verify_uninstall_token.py")
        monkeypatch.setattr(
            installer_module, "SUDOERS_PATH", root / "etc" / "sudoers.d" / "syncoj-uninstall"
        )
        monkeypatch.setattr(installer_module, "DEFAULT_ADMIN_DIR", root / "usr" / "lib" / "algogauge")
        for name in ("LEGACY_PREFIX", "LEGACY_CONFIG_DIR", "LEGACY_STATE_DIR", "LEGACY_ADMIN_DIR"):
            monkeypatch.setattr(installer_module, name, root / "legacy" / name.lower())
    # 开发机上跑过 `algogauge-server init` 就会有 <仓库>/.key/bootstrap.key，安装器从源码
    # 跑时会自动用它 —— 测试结果不能取决于开发者有没有初始化过服务端
    monkeypatch.setattr(
        installer_module, "DEFAULT_BOOTSTRAP_KEY_FILE", root / "no-repo-key" / "bootstrap.key"
    )
    real_which = installer_module._which
    monkeypatch.setattr(
        installer_module, "_which",
        lambda name: None if name == "systemctl" else real_which(name),
    )
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None and geteuid() == 0:
        monkeypatch.setenv("SUDO_USER", SANDBOX_SUDO_USER)
    try:
        yield
    finally:
        shutil.rmtree(root, ignore_errors=True)
