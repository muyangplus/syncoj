"""和操作系统打交道的小函数：跑命令、查账号、写文件。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

from .constants import DEFAULT_RUN_USER
from .report import InstallError
from .vendored_bundle import BundleError, parse_version


# --------------------------------------------------------------------------- #
# 模板
# --------------------------------------------------------------------------- #


def _is_posix_platform() -> bool:
    """目标机是不是 POSIX（Linux）。

    远程卸载的辅助件（sudoers、以 root 跑的脚本）只对 Linux 有意义；开发机/
    构建机是 Windows 时硬写只会往 ``C:\\usr\\local\\...`` 塞文件。

    抽成函数是为了让测试能把它换成 True 去检查落盘产物 —— 直接改 ``os.name``
    会把 ``pathlib`` 也带偏（Windows 上实例化 PosixPath 直接抛异常）。
    """
    return os.name == "posix"


def _posix(path: Path) -> str:
    """把路径渲染成 POSIX 形式。

    生成的 agent.ini 与 systemd 单元**只被 Linux 读取**，所以无论安装器跑在什么
    平台上，里面都必须写正斜杠。直接 ``str(Path)`` 在 Windows 上会得到
    ``\\opt\\syncoj`` —— 那样产出的配置拿到目标机上就是废的，而问题只在
    现场暴露。
    """
    return path.as_posix()


def _version_key(text: str) -> Tuple[int, ...]:
    """用来比新旧的版本号；认不出来的排在最前面。"""
    try:
        return parse_version(text)
    except BundleError:
        return ()


def _best_effort_unlink(path: Path) -> None:
    """删文件，失败也不抛（临时文件的失败路径专用）。

    Windows 上只读位会挡住 ``unlink``，所以先把只读摘掉再删。
    """
    try:
        os.chmod(str(path), 0o600)
    except OSError:
        pass
    try:
        path.unlink()
    except OSError:
        pass


def _read_text_or_none(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _write_text_file(path: Path, content: str, mode: int) -> None:
    """按固定权限写一个文本文件。

    **先建成目标权限再写内容**：这些文件里有 sudoers 规则和以 root 执行的脚本，
    不能出现"先宽权限、之后再 chmod"的窗口。3.8 上 ``write_text`` 没有 ``newline``
    参数，所以用 ``open``；``os.open(..., mode)`` 会被 umask 削，末尾再 chmod 一次钉死。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(str(path), "w", encoding="utf-8", newline="\n")
    try:
        os.chmod(str(path), mode)
        handle.write(content)
    finally:
        handle.close()
    os.chmod(str(path), mode)


def _write_binary_file(path: Path, content: bytes, mode: int) -> None:
    """原子写一个二进制文件：临时名写好、定好权限再改名。

    用在管理单元的 ``install.py`` 上：它可能正被启动守卫执行，原地改写会让对方读到半个 zip。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.chmod(str(tmp), mode)
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink()


def home_of(user: str) -> str:
    """运行账号的家目录（安装时解析成绝对路径）。查不到就按惯例 ``/home/<账号>``。"""
    try:
        import pwd

        return pwd.getpwnam(user).pw_dir or "/home/%s" % user
    except (ImportError, KeyError):
        return "/home/%s" % user


def own_by_root(path: Path) -> None:
    """属主改成 root:root；失败抛 ``OSError`` / ``LookupError``，由调用方决定怎么说。

    Windows 上不用做：安装目录在 Program Files 下，新文件继承的权限就是只有管理员能写。
    """
    if os.name != "nt":
        shutil.chown(str(path), user="root", group="root")


def restrict_to_root(path: Path) -> None:
    """只让 root / 管理员读得到（注册密钥）。POSIX 上由调用方的 0600 保证，这里只管属主。"""
    if os.name != "nt":
        own_by_root(path)
        return
    code = run(["icacls", str(path), "/inheritance:r", "/grant:r", "*S-1-5-18:F", "*S-1-5-32-544:F"],
               check=False)
    if code != 0:
        raise OSError("icacls 退出码 %d" % code)


def move_link(tmp_link: Path, link: Path) -> None:
    """把建好的目录链接换到 ``link``。POSIX 上一步原子完成。

    Windows 的改名不能覆盖目录链接，只能先删再改名；断在中间时 ``tmp_link`` 还在，
    启动守卫会接着改完（见 ``windows.py``）。
    """
    if os.name == "nt" and link.is_symlink():
        link.unlink()
    os.replace(str(tmp_link), str(link))


def winplat():
    """Agent 包里的 Windows 探测函数（安装器单文件里带着 ``syncoj_agent``）。"""
    from .pack import AGENT_PACKAGE_DIR, running_archive

    if running_archive() is None and str(AGENT_PACKAGE_DIR.parent) not in sys.path:
        sys.path.insert(0, str(AGENT_PACKAGE_DIR.parent))
    from syncoj_agent import winplat as module

    return module


# --------------------------------------------------------------------------- #
# 系统辅助
# --------------------------------------------------------------------------- #


def run(cmd: List[str], check: bool = True) -> int:
    try:
        completed = subprocess.run(cmd, capture_output=True)
    except (OSError, FileNotFoundError) as exc:
        if check:
            raise InstallError("执行 %s 失败: %s" % (" ".join(cmd), exc))
        return 127
    if check and completed.returncode != 0:
        raise InstallError(
            "执行 %s 失败（退出码 %d）: %s"
            % (" ".join(cmd), completed.returncode,
               (completed.stderr or b"").decode("utf-8", "replace").strip())
        )
    return completed.returncode


def _which(name: str) -> Optional[str]:
    return shutil.which(name)


def _is_root() -> bool:
    """有没有 root / 管理员权限。"""
    if os.name == "nt":
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:
        return False
    try:
        return geteuid() == 0
    except OSError:  # pragma: no cover
        return False


def _user_exists(name: str) -> bool:
    if os.name == "nt":
        return winplat().account_sid(name) is not None
    try:
        import pwd
    except ImportError:  # pragma: no cover - 非 POSIX
        return False
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def _current_user_name() -> Optional[str]:
    """当前**有效**用户的名字；取不到（非 POSIX）返回 None。"""
    if os.name == "nt":
        name = (os.environ.get("USERNAME") or "").strip()
        domain = (os.environ.get("USERDOMAIN") or "").strip()
        return "%s\\%s" % (domain, name) if domain and name else name or None
    getuid = getattr(os, "getuid", None)
    if getuid is None:  # pragma: no cover
        return None
    try:
        import pwd
    except ImportError:  # pragma: no cover - 非 POSIX
        return None
    try:
        return pwd.getpwuid(getuid()).pw_name
    except (KeyError, OSError):  # pragma: no cover - 极罕见
        return None


def default_run_user() -> str:
    """默认 Agent 以哪个账号运行：**跑安装的那个人**。

    顺序：

    1. ``SUDO_USER`` —— 用 ``sudo`` 跑安装时 sudo 会把它设成真正坐在机器前的
       那个人的名字（而有效用户是 root）；
    2. 当前有效用户（``os.getuid()`` → ``pwd``）；
    3. 兜底 ``DEFAULT_RUN_USER``（只在非 POSIX 的构建机/dry-run 上会用到）。

    为什么必须是"那个人"：Agent 要读的是**选手桌面上的文件**，而桌面是那个人
    家目录下的东西。安装器自己新建一个专用账号（``syncoj``）的话，它的家目录
    其实是状态目录 —— 读不到选手的桌面，表现是"服务起来了但扫描/下发全是空的"。
    而且专用账号还多出"卸载时可能误删人账号"的风险，见 :data:`CREATED_USER_MARKER_FILENAME`。

    **以 root 跑安装时这里会算出 ``root``**：不静默接受，由 :meth:`Installer.preflight`
    报错要求显式 ``--user``（显式写 ``--user root`` 才允许，并且会打一条警告）。
    """
    sudo_user = (os.environ.get("SUDO_USER") or "").strip()
    if sudo_user:
        return sudo_user
    return _current_user_name() or DEFAULT_RUN_USER


def _python_ok(python: str) -> bool:
    try:
        completed = subprocess.run(
            [python, "-c", "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 3)"],
            capture_output=True,
        )
        return completed.returncode == 0
    except (OSError, FileNotFoundError):
        return False


def unit_property(name: str, key: str) -> str:
    """``systemctl show`` 里的一个值；问不到返回空串。"""
    try:
        completed = subprocess.run(["systemctl", "show", "-p", key, name], capture_output=True)
    except OSError:
        return ""
    return completed.stdout.decode("utf-8", "replace").strip().partition("=")[2]


def _service_active(name: str) -> bool:
    try:
        completed = subprocess.run(
            ["systemctl", "is-active", "--quiet", name], capture_output=True
        )
        return completed.returncode == 0
    except (OSError, FileNotFoundError):
        return False
