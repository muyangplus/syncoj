"""在选手登录的桌面里打开考生页、启动已安装的程序（服务端设计 §7.12）。

服务端只能点这两件事，**不能给出命令、路径、参数或网址**：

* 考生页的地址由本机按自己连着的服务端拼出来；
* 程序只能是**系统应用菜单**里已有的一项（装机时由管理员装进去的），按清单里的 id 找。
  选手自己目录里的菜单项不算，下发的文件也进不了系统菜单。

Windows 上 Agent 本来就跑在选手的桌面会话里，直接打开。Linux 上 Agent 是系统服务，
沙箱里没有图形会话（连不上 X / Wayland，内存只有 200M），所以由选手登录时自动启动的
桌面助手（``run_agent.py --desktop-session``）去打开。两边是同一个账号，经
``<状态目录>/desktop/`` 里的文件交接：

* ``alive``         助手每秒碰一下，说明桌面在；
* ``request.json``  ``{"id", "kind", "target"}``，助手取走即删；
* ``result.json``   ``{"id", "ok", "detail"}``。
"""

from __future__ import annotations

import configparser
import json
import logging
import os
import shlex
import shutil
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .state import atomic_write_text
from .winplat import IS_WINDOWS

__all__ = [
    "DesktopError", "DesktopSteps", "OPEN_PLAYER", "LAUNCH_APP", "list_apps", "player_url",
    "run_session", "session_ready",
]

log = logging.getLogger("syncoj.agent")

OPEN_PLAYER = "open_player"
LAUNCH_APP = "launch_app"

DIRNAME = "desktop"
ALIVE = "alive"
REQUEST = "request.json"
RESULT = "result.json"

#: 助手每秒碰一次 ``alive``；这么久没碰就当桌面不在
ALIVE_SECONDS = 10.0
#: 等助手回话多久。助手自己最多花 ``SETTLE_SECONDS`` × 候选数
RESULT_SECONDS = 15.0
#: 起来之后看多久：这段时间里以非 0 退出算没打开
SETTLE_SECONDS = 2.0
#: 清单上限：给教师挑程序用的，不是软件盘点
MAX_APPS = 300
#: 一轮心跳最多执行几个
MAX_ACTIONS = 3

_LINUX_APP_DIRS = (
    "/usr/local/share/applications",
    "/usr/share/applications",
    "/var/lib/snapd/desktop/applications",
    "/var/lib/flatpak/exports/share/applications",
)

NO_DESKTOP = "没有选手登录桌面；刚重跑过安装命令的，要注销后重新登录一次"


class DesktopError(Exception):
    """没打开，``str()`` 是给教师看的原因。"""


# --------------------------------------------------------------------------- #
# 应用清单
# --------------------------------------------------------------------------- #


def app_dirs() -> List[Path]:
    """系统级应用菜单的目录：只有管理员写得进去。"""
    if IS_WINDOWS:
        base = os.environ.get("ProgramData") or r"C:\ProgramData"
        return [Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"]
    return [Path(item) for item in _LINUX_APP_DIRS]


def _installed(dirs: Optional[List[Path]] = None) -> Dict[str, Tuple[str, Path]]:
    """``id -> (显示名, 菜单项文件)``。前面的目录优先。"""
    suffix = ".lnk" if IS_WINDOWS else ".desktop"
    found: Dict[str, Tuple[str, Path]] = {}
    for base in app_dirs() if dirs is None else dirs:
        for current, _dirs, names in os.walk(str(base)):
            for filename in names:
                if not filename.lower().endswith(suffix):
                    continue
                path = Path(current) / filename
                relative = path.relative_to(base).as_posix()[: -len(suffix)]
                app_id = relative if IS_WINDOWS else relative.replace("/", "-")
                if app_id in found or len(app_id) > 200:
                    continue
                name = _shortcut_name(path) if IS_WINDOWS else _entry_name(path)
                if name:
                    found[app_id] = (name[:100], path)
    return found


def list_apps(dirs: Optional[List[Path]] = None) -> List[Dict[str, str]]:
    """本机能启动的程序，按名字排序。"""
    items = [{"id": app_id, "name": name} for app_id, (name, _path) in _installed(dirs).items()]
    return sorted(items, key=lambda item: (item["name"].lower(), item["id"]))[:MAX_APPS]


def _shortcut_name(path: Path) -> Optional[str]:
    name = path.stem
    lowered = name.lower()
    return None if "uninstall" in lowered or "卸载" in name else name


def _read_entry(path: Path) -> Optional[Dict[str, str]]:
    parser = configparser.RawConfigParser(strict=False, delimiters=("=",), comment_prefixes=("#",))
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    try:
        with open(str(path), "r", encoding="utf-8", errors="replace") as handle:
            parser.read_file(handle)
        return dict(parser.items("Desktop Entry"))
    except (OSError, configparser.Error):
        return None


def _entry_name(path: Path) -> Optional[str]:
    entry = _read_entry(path)
    if entry is None or entry.get("Type", "Application") != "Application" or not entry.get("Exec"):
        return None
    if "true" in (entry.get("NoDisplay", "").lower(), entry.get("Hidden", "").lower()):
        return None
    if entry.get("TryExec") and shutil.which(entry["TryExec"]) is None:
        return None
    return entry.get("Name[zh_CN]") or entry.get("Name[zh]") or entry.get("Name")


def _entry_command(path: Path) -> Tuple[List[str], Optional[str]]:
    """菜单项 → ``(命令行, 工作目录)``。``%f`` 这类占位符一律去掉：我们从不带文件打开。"""
    entry = _read_entry(path) or {}
    try:
        words = shlex.split(entry.get("Exec", ""))
    except ValueError:
        words = []
    argv = [
        word.replace("%%", "%") for word in words
        if not (len(word) == 2 and word[0] == "%" and word[1] != "%")
    ]
    if not argv:
        raise DesktopError("菜单项里没有可执行的命令")
    if entry.get("Terminal", "").lower() == "true":
        terminal = shutil.which("x-terminal-emulator") or shutil.which("xterm")
        if terminal is None:
            raise DesktopError("它要在终端里运行，但本机没有终端程序")
        argv = [terminal, "-e"] + argv
    return argv, entry.get("Path") or None


# --------------------------------------------------------------------------- #
# 打开
# --------------------------------------------------------------------------- #


def player_url(base_url: str, public_port: object = None) -> str:
    """本机连着的那台服务端的考生页。

    ``public_port`` 是服务端公开端口（默认 80）：选手该看的是只有考生页的那个端口。
    走 https（反向代理）时没有它，用同一个地址。
    """
    parts = urllib.parse.urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise DesktopError("服务端地址不能在浏览器里打开：%s" % base_url)
    if isinstance(public_port, bool) or not isinstance(public_port, int):
        return base_url.rstrip("/") + "/player"
    if parts.scheme != "http" or not 0 < public_port < 65536:
        return base_url.rstrip("/") + "/player"
    host = "[%s]" % parts.hostname if ":" in parts.hostname else parts.hostname
    return "http://%s%s/player" % (host, "" if public_port == 80 else ":%d" % public_port)


def _spawn(argv: List[str], cwd: Optional[str] = None) -> Optional[str]:
    """起一个不受本进程生死影响的程序；很快就以非 0 退出时返回原因。"""
    try:
        process = subprocess.Popen(
            argv, cwd=cwd if cwd and os.path.isdir(cwd) else str(Path.home()),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return str(exc.strerror or exc)
    try:
        code = process.wait(SETTLE_SECONDS)
    except subprocess.TimeoutExpired:
        return None
    return "一启动就退出了（退出码 %d）" % code if code else None


def _explore(target: str) -> None:
    """交给资源管理器打开。

    不直接起：计划任务结束时会连它起的程序一起结束，升级一次就会把选手正在用的编辑器关掉。
    资源管理器总是返回 1，成没成看不出来。
    """
    explorer = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "explorer.exe"
    try:
        subprocess.Popen([str(explorer), target], close_fds=True)
    except OSError as exc:
        raise DesktopError(str(exc.strerror or exc))


def _open_url(url: str) -> None:
    if IS_WINDOWS:
        return _explore(url)
    reason = "本机没有浏览器"
    for name in ("xdg-open", "x-www-browser", "firefox"):
        command = shutil.which(name)
        if command is None:
            continue
        failed = _spawn([command, url])
        if failed is None:
            return None
        reason = "%s：%s" % (name, failed)
    raise DesktopError("没能打开浏览器：%s" % reason)


def _launch(app_id: str, dirs: Optional[List[Path]] = None) -> str:
    """启动应用菜单里的一项，返回它的名字。"""
    item = _installed(dirs).get(app_id)
    if item is None:
        raise DesktopError("本机没有安装这个程序")
    name, path = item
    if IS_WINDOWS:
        _explore(str(path))
        return name
    argv, cwd = _entry_command(path)
    failed = _spawn(argv, cwd)
    if failed is not None:
        raise DesktopError("%s：%s" % (name, failed))
    return name


def perform(kind: str, target: str) -> str:
    """在当前桌面会话里做一件事，返回给教师看的结果。"""
    if kind == OPEN_PLAYER:
        if urllib.parse.urlsplit(target).scheme not in ("http", "https"):
            raise DesktopError("地址不合法")
        _open_url(target)
        return target
    if kind == LAUNCH_APP:
        return _launch(target)
    raise DesktopError("这个版本的 Agent 不支持这个操作")


# --------------------------------------------------------------------------- #
# Agent 一侧
# --------------------------------------------------------------------------- #


def session_ready(state_dir: Path) -> bool:
    """选手的桌面在不在。"""
    if IS_WINDOWS:
        return True  # 计划任务只在选手登录后运行，本身就在桌面会话里
    try:
        age = time.time() - os.stat(str(Path(state_dir) / DIRNAME / ALIVE)).st_mtime
    except OSError:
        return False
    return abs(age) < ALIVE_SECONDS


def ask_session(state_dir: Path, action_id: int, kind: str, target: str) -> str:
    """请桌面助手去做，等它回话。"""
    if not session_ready(state_dir):
        raise DesktopError(NO_DESKTOP)
    base = Path(state_dir) / DIRNAME
    _discard(base / RESULT)
    atomic_write_text(
        base / REQUEST, json.dumps({"id": action_id, "kind": kind, "target": target}, ensure_ascii=False)
    )
    deadline = time.monotonic() + RESULT_SECONDS
    while time.monotonic() < deadline:
        result = _read_json(base / RESULT)
        if result is not None and result.get("id") == action_id:
            _discard(base / RESULT)
            if result.get("ok") is True:
                return str(result.get("detail") or "")
            raise DesktopError(str(result.get("detail") or "没有说明原因"))
        time.sleep(0.2)
    _discard(base / REQUEST)
    raise DesktopError("桌面没有响应")


class DesktopSteps:
    """``Agent`` 的一部分（见 ``main.py``），不单独使用。"""

    def _run_actions(self, jobs: object) -> None:
        """执行服务端点的动作，结果由下一轮 tick 带走。绝不抛异常。"""
        for job in jobs[:MAX_ACTIONS] if isinstance(jobs, list) else []:
            if not isinstance(job, dict) or not isinstance(job.get("id"), int):
                continue
            kind = str(job.get("kind") or "")
            try:
                if kind == OPEN_PLAYER:
                    target = player_url(self.config.base_url, job.get("player_port"))
                else:
                    target = str(job.get("app") or "")
                if IS_WINDOWS:
                    detail = perform(kind, target)
                else:
                    detail = ask_session(self.config.state_dir, job["id"], kind, target)
                ok = True
                log.info("已在桌面打开：%s", detail)
            except (DesktopError, OSError) as exc:
                ok, detail = False, str(exc)
                log.warning("没能在桌面打开（%s）：%s", kind, exc)
            self._action_report.append({"id": job["id"], "ok": ok, "detail": detail[:300]})


# --------------------------------------------------------------------------- #
# 桌面助手（Linux）
# --------------------------------------------------------------------------- #


def run_session(config, stopped: Optional[Callable[[], bool]] = None) -> int:
    """选手登录后一直跑到注销。不是运行账号登录的、已经有一个在跑的，安静退出。"""
    import fcntl
    import getpass

    if config.run_user and getpass.getuser() != config.run_user:
        return 0
    base = Path(config.state_dir) / DIRNAME
    try:
        base.mkdir(mode=0o700, exist_ok=True)
        lock = open(str(base / "lock"), "w")
    except OSError:
        return 0
    over = stopped or _session_over
    with lock:
        # 注销后马上再登录：上一个助手要过一两秒才发现自己的会话没了
        for _attempt in range(30):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                time.sleep(1)
        else:
            return 0
        _discard(base / REQUEST)  # 上一次会话没来得及做的，不补
        while not over():
            (base / ALIVE).touch()
            request = _read_json(base / REQUEST)
            if request is not None:
                _discard(base / REQUEST)
                try:
                    detail, ok = perform(str(request.get("kind")), str(request.get("target"))), True
                except (DesktopError, OSError) as exc:
                    detail, ok = str(exc), False
                atomic_write_text(
                    base / RESULT,
                    json.dumps({"id": request.get("id"), "ok": ok, "detail": detail}, ensure_ascii=False),
                )
            time.sleep(1)
        _discard(base / ALIVE)
    return 0


def _session_over() -> bool:
    """登录会话结束了没有。注销后本进程不一定会被杀，得自己看。"""
    session = os.environ.get("XDG_SESSION_ID", "")
    if not session.isalnum() or not os.path.isdir("/run/systemd/sessions"):
        return False
    try:
        with open("/run/systemd/sessions/" + session, "r", encoding="utf-8") as handle:
            return "STATE=closing" in handle.read()
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _read_json(path: Path) -> Optional[Dict[str, object]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _discard(path: Path) -> None:
    try:
        os.unlink(str(path))
    except OSError:
        pass
