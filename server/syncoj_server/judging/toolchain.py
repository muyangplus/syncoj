"""评测机环境管理（§12.22）：看装了哪些编译器与运行环境，安装、更新、卸载。

    python3 algogauge-judge.pyz setup-env                         # 列出每种的现状
    python3 algogauge-judge.pyz setup-env install java kotlin     # 安装（要 root / 管理员）
    python3 algogauge-judge.pyz setup-env update kotlin           # 更新、remove 卸载：只对本模块装的
    python3 algogauge-judge.pyz setup-env install java --from DIR # 先用 DIR 里手动下载好的安装包

系统里原有的只显示，不升级、不替换、不卸载。Linux 上 g++、JDK、Python 用系统的包管理器装（来源就是
这台机器配好的软件源），Kotlin 从官方压缩包装；Windows 上都从官方压缩包装进安装目录的 ``env\\``，
不改系统 PATH。压缩包的版本与 sha256 写死在这里，所以从哪个镜像下载都一样：内容不对就换下一个来源。
装了什么记在 ``env.json``：压缩包记 sha256，包管理器装的记这次新增的包名，卸载时只动这些。

管理端下的操作：评测机自己没有权限装软件，只把操作与组件名写进缓存目录的标记文件；install.sh 装的
path 单元（root）/ install.ps1 装的计划任务（SYSTEM）看到标记后运行本模块（``--requested``）。
标记里只认 :data:`ACTIONS` 与 :data:`COMPONENTS` 里的名字，别的一概忽略；从哪下载、装到哪都由本模块定。
进度写进程序目录的 ``setup.json``（评测机只读），评测机转报给服务端，做完重启自检。

本模块只用标准库。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

from .sandbox import SANDBOX_PATH

log = logging.getLogger("syncoj.judge")

#: 组件 → 显示名，也是安装顺序
COMPONENTS: Dict[str, str] = {"gxx": "g++", "python": "Python 3", "java": "JDK", "kotlin": "Kotlin"}
#: 组件要有哪些命令才算装了
_COMMANDS: Dict[str, Tuple[str, ...]] = {"gxx": ("gcc", "g++"), "python": ("python3",), "java": ("java", "javac"), "kotlin": ("kotlinc",)}

ACTIONS: Dict[str, str] = {"install": "安装", "update": "更新", "remove": "卸载"}

ENV_DIR = "env"
RECORD_NAME = "env.json"
STATUS_NAME = "setup.json"
MARKER_NAME = ".setup-requested"
#: Linux 上 Kotlin 装在这里（沙箱只看得见 /usr 等目录），再链接到 /usr/local/bin/kotlinc
LINUX_KOTLIN = Path("/usr/local/lib/algogauge-judge/kotlinc")
#: 0.17.0 之前装在这里（ADR-0027）：重跑安装命令时搬走；没重跑的照用，更新、卸载时删掉
LEGACY_LINUX_KOTLIN = Path("/usr/local/lib/syncoj-judge/kotlinc")
LINUX_KOTLIN_LINK = Path("/usr/local/bin/kotlinc")

#: 国内常用的 GitHub 加速镜像。评测机单独安装，不读服务端的线路清单。搬错或搬假都过不了 sha256
GITHUB_MIRRORS = (
    "https://gh-proxy.com/",
    "https://gh-proxy.org/",
    "https://github.ednovas.xyz/",
    "https://fastgit.cc/",
)
CONNECT_TIMEOUT = 20
#: 一个来源下了这么久还达不到最低速度就换下一个；最后一轮不设下限
SLOW_SECONDS = 20
MIN_SPEED = 200 * 1024
PACKAGE_TIMEOUT = 1800


class SetupError(RuntimeError):
    """一句能直接显示给教师的中文。"""


class Archive(NamedTuple):
    url: str
    sha256: str
    size: int
    #: 压缩包里唯一的顶层目录
    top: str
    #: 除 GitHub 加速镜像之外，另有的国内镜像
    mirrors: Tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return self.url.rsplit("/", 1)[1]


#: 换版本时一起换 url、sha256、size 与 top；sha256 与发布页上官方给的核对过
KOTLIN = Archive(
    "https://github.com/JetBrains/kotlin/releases/download/v2.4.21/kotlin-compiler-2.4.21.zip",
    "7cc140e76daf416a0424a5557f99afd7ca89ebd463ea1101261e3e01c33e75cd", 89733618, "kotlinc",
)
WINDOWS_JDK = Archive(
    "https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21.0.13%2B9/"
    "OpenJDK21U-jdk_x64_windows_hotspot_21.0.13_9.zip",
    "a4dbaa05fca4bd89d84584e58c459bd732efebb1722af80ab13c6516832004f9", 205421281, "jdk-21.0.13+9",
    # 清华镜像只留最新版：过期后这里 404，自动换下一个来源
    ("https://mirrors.tuna.tsinghua.edu.cn/Adoptium/21/jdk/x64/windows/"
     "OpenJDK21U-jdk_x64_windows_hotspot_21.0.13_9.zip",),
)
WINDOWS_GXX = Archive(
    "https://github.com/brechtsanders/winlibs_mingw/releases/download/15.3.0posix-14.0.0-ucrt-r1/"
    "winlibs-x86_64-posix-seh-gcc-15.3.0-mingw-w64ucrt-14.0.0-r1.zip",
    "ae31de2d5c1da830422b2b65384e3ad17f59c4daa8f11d9234e67090c32734e2", 267618143, "mingw64",
)
#: Windows 上的组件 → (压缩包, ``env`` 下的目录名)
WINDOWS_ARCHIVES = {"gxx": (WINDOWS_GXX, "mingw64"), "java": (WINDOWS_JDK, "jdk"), "kotlin": (KOTLIN, "kotlinc")}

#: Linux 包管理器 → 各组件的包名
LINUX_PACKAGES = {
    "apt-get": {"gxx": ["g++"], "python": ["python3"], "java": ["default-jdk-headless"]},
    "dnf": {"gxx": ["gcc-c++"], "python": ["python3"], "java": ["java-devel"]},
    "yum": {"gxx": ["gcc-c++"], "python": ["python3"], "java": ["java-devel"]},
}


def _windows() -> bool:
    return sys.platform == "win32"


# --------------------------------------------------------------------------- #
# 检测
# --------------------------------------------------------------------------- #


def program_dir() -> Optional[Path]:
    """评测机程序（pyz）所在的目录；不是从 pyz 启动时为 None。"""
    argv0 = sys.argv[0] if sys.argv else ""
    if not argv0 or not os.path.isfile(argv0) or not zipfile.is_zipfile(argv0):
        return None
    return Path(argv0).resolve().parent


def _machine_path() -> List[str]:
    """Windows 的「系统」PATH，直接读注册表：计划任务的环境可能还是装软件之前的。"""
    import winreg  # type: ignore[import-not-found]

    key = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as handle:  # type: ignore[attr-defined]
            value = winreg.QueryValueEx(handle, "Path")[0]  # type: ignore[attr-defined]
    except OSError:
        return []
    return [item for item in os.path.expandvars(str(value)).split(os.pathsep) if item]


def _env_bins(root: Optional[Path]) -> List[str]:
    if root is None:
        return []
    return [str(root / ENV_DIR / name / "bin") for _, name in WINDOWS_ARCHIVES.values()]


def activate(root: Optional[Path]) -> None:
    """Windows：把系统 PATH、本模块装的环境与正在用的 Python 接到本进程 PATH 后面，
    评测机找编译器、沙箱里的程序找 DLL 都靠它。已有的排在前面，教师自己装的优先。"""
    if not _windows():
        return
    current = [item for item in os.environ.get("PATH", "").split(os.pathsep) if item]
    seen = {item.rstrip("\\").lower() for item in current}
    for item in _machine_path() + _env_bins(root) + [os.path.dirname(sys.executable)]:
        if item.rstrip("\\").lower() not in seen and os.path.isdir(item):
            seen.add(item.rstrip("\\").lower())
            current.append(item)
    os.environ["PATH"] = os.pathsep.join(current)


def search_path(root: Optional[Path]) -> str:
    """装的时候到哪里找"已经有了的"。Windows 不看当前用户的 PATH：评测机以 LOCAL SERVICE 运行，看不见。"""
    if _windows():
        return os.pathsep.join(_machine_path() + _env_bins(root) + [os.path.dirname(sys.executable)])
    return os.pathsep.join(SANDBOX_PATH)


def missing(path: str) -> List[str]:
    """在 ``path`` 里找不全命令的组件。"""
    result = []
    for name, commands in _COMMANDS.items():
        if name == "python" and _windows():
            commands = ("python",)
        if any(shutil.which(command, path=path) is None for command in commands):
            result.append(name)
    return result


def _version_of(name: str, path: str) -> str:
    """已装组件的版本；问不出来时为空串。"""
    if name == "kotlin":
        home = Path(os.path.realpath(shutil.which("kotlinc", path=path) or "")).parent.parent
        try:
            return (home / "build.txt").read_text(encoding="utf-8").strip().split("-")[0][:32]
        except (OSError, ValueError):
            return ""
    command, option = {
        "gxx": ("g++", "-dumpfullversion"), "java": ("javac", "-version"),
        "python": ("python" if _windows() else "python3", "--version"),
    }[name]
    try:
        result = subprocess.run([shutil.which(command, path=path) or command, option], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    # JDK 可能先打印一行 Picked up JAVA_TOOL_OPTIONS，所以按整行认
    found = re.search(r"^(?:javac |Python )?(\d+(?:[._]\d+)*)\S*\s*$", result.stdout.decode("utf-8", "replace"), re.M)
    return found.group(1)[:32] if found else ""


def _archive_of(name: str) -> Optional[Archive]:
    """这个组件在本平台上从哪个压缩包装；用包管理器装的为 None。"""
    if _windows():
        return WINDOWS_ARCHIVES[name][0] if name in WINDOWS_ARCHIVES else None
    return KOTLIN if name == "kotlin" else None


def inventory(path: str, state_dir: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    """已装的组件 → 版本、是不是本模块装的、能不能更新。压缩包只在换了版本后才能更新；
    包管理器装的不联网不知道有没有新版，一律可以更新。"""
    absent = missing(path)
    record = read_record(state_dir)
    result = {}
    for name in COMPONENTS:
        if name in absent:
            continue
        entry = record.get(name)
        archive = _archive_of(name)
        result[name] = {
            "version": _version_of(name, path),
            "managed": entry is not None,
            "updatable": entry is not None and (archive is None or entry.get("sha256") != archive.sha256),
        }
    return result


def read_record(state_dir: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    """``env.json``：本模块装了哪些组件。没有、读不懂都算没装过（于是不会去动它们）。"""
    if state_dir is None:
        return {}
    try:
        data = json.loads((state_dir / RECORD_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {name: entry for name, entry in data.items() if name in COMPONENTS and isinstance(entry, dict)}


def write_record(state_dir: Path, record: Dict[str, Dict[str, Any]]) -> None:
    _write_json(state_dir / RECORD_NAME, record)


# --------------------------------------------------------------------------- #
# 下载与解压
# --------------------------------------------------------------------------- #


def _sources(archive: Archive) -> List[str]:
    return list(archive.mirrors) + [mirror + archive.url for mirror in GITHUB_MIRRORS] + [archive.url]


def _fetch(url: str, target: Path, archive: Archive, floor: int) -> None:
    """下载到 ``target`` 并核对大小与 sha256；不对就抛 :class:`SetupError`。"""
    digest = hashlib.sha256()
    size = 0
    request = urllib.request.Request(url, headers={"User-Agent": "syncoj-judge"})
    began = time.monotonic()
    with urllib.request.urlopen(request, timeout=CONNECT_TIMEOUT) as response, target.open("wb") as out:
        while True:
            chunk = response.read(1 << 18)
            if not chunk:
                break
            size += len(chunk)
            if size > archive.size:
                raise SetupError("内容不对")
            digest.update(chunk)
            out.write(chunk)
            spent = time.monotonic() - began
            if floor and spent > SLOW_SECONDS and size / spent < floor:
                raise SetupError("太慢（%d KB/s）" % (size / spent / 1024))
    if size != archive.size or digest.hexdigest() != archive.sha256:
        raise SetupError("内容不对")


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(archive: Archive, folder: Path, local: Optional[Path] = None) -> Path:
    """取到核对过的压缩包：先看 ``local`` 目录，再依次试各个来源；都太慢时不设下限再来一轮。"""
    if local is not None and (local / archive.name.replace("%2B", "+")).is_file():
        candidate = local / archive.name.replace("%2B", "+")
        if _sha256_of(candidate) != archive.sha256:
            raise SetupError("%s 的内容不对（sha256 不符），重新下载这个文件" % candidate)
        return candidate
    target = folder / "package.zip"
    slow = []  # type: List[str]
    for floor, urls in ((MIN_SPEED, _sources(archive)), (0, slow)):
        for url in urls:
            host = url.split("/")[2]
            log.info("下载 %s（%s，%d MB）", archive.name, host, archive.size >> 20)
            try:
                _fetch(url, target, archive, floor)
                return target
            except (OSError, ValueError, SetupError) as exc:
                log.warning("%s 下载失败：%s", host, exc)
                if floor and str(exc).startswith("太慢"):
                    slow.append(url)
    raise SetupError("下载 %s 失败，各个来源都不行。可以在别的电脑上从 %s 下载，拷过来后用 setup-env --from <所在目录> 安装"
                     % (archive.name, archive.url))


def unpack(package: Path, top: str, target: Path) -> None:
    """解压到 ``target``（先解到旁边再改名，中途断电不会留下半份）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    # 不用 mkdtemp：Windows 上 Python 3.12.4 起它建的目录只有管理员能读，改名后权限不变，
    # 以 LOCAL SERVICE 运行的评测机就用不了
    staging = target.parent / (".new-" + uuid.uuid4().hex)
    staging.mkdir()
    try:
        with zipfile.ZipFile(str(package)) as archive:
            for info in archive.infolist():
                path = Path(archive.extract(info, str(staging)))
                if not _windows() and not info.is_dir():
                    # 不看 umask：选手账号要读得到
                    os.chmod(str(path), 0o755 if path.parent.name == "bin" else 0o644)
        if not _windows():
            for folder, _dirs, _files in os.walk(str(staging)):
                os.chmod(folder, 0o755)
        if target.exists():
            shutil.rmtree(str(target))
        for attempt in range(10):
            try:
                os.replace(str(staging / top), str(target))
                break
            except PermissionError:
                # Windows 上杀毒软件可能正在扫刚解压的文件
                if attempt == 9:
                    raise
                time.sleep(2)
    finally:
        shutil.rmtree(str(staging), ignore_errors=True)


def _install_archive(archive: Archive, target: Path, local: Optional[Path]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=".download-", dir=str(target.parent)))
    try:
        if shutil.disk_usage(str(folder)).free < archive.size * 6:
            raise SetupError("磁盘空间不够：装 %s 要留 %d MB" % (archive.name, archive.size * 6 >> 20))
        unpack(download(archive, folder, local), archive.top, target)
    finally:
        shutil.rmtree(str(folder), ignore_errors=True)


# --------------------------------------------------------------------------- #
# 安装
# --------------------------------------------------------------------------- #


def _run(argv: Sequence[str]) -> None:
    log.info("运行：%s", " ".join(argv))
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", LC_ALL="C")
    try:
        result = subprocess.run(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env=env, timeout=PACKAGE_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise SetupError("%s 超过 %d 分钟没有完成" % (argv[0], PACKAGE_TIMEOUT // 60))
    if result.returncode != 0:
        lines = [line.strip() for line in result.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
        for line in lines[-20:]:
            log.warning("  %s", line)
        errors = [line for line in lines if re.match(r"(E|Error)\b", line)] or lines[-1:]
        raise SetupError("%s 失败：%s" % (argv[0], errors[0][:200] if errors else "退出码 %d" % result.returncode))


def _manager() -> str:
    found = next((item for item in LINUX_PACKAGES if shutil.which(item)), None)
    if found is None:
        raise SetupError("没有 apt 或 dnf，请用这台机器自己的包管理器装")
    return found


def _packages_installed(manager: str) -> List[str]:
    if manager == "apt-get":
        argv = ["dpkg-query", "-W", "-f", "${db:Status-Abbrev} ${binary:Package}\n"]
    else:
        argv = ["rpm", "-qa", "--qf", "ii  %{NAME}\n"]
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    lines = result.stdout.decode("utf-8", "replace").splitlines()
    return sorted({line.split()[-1] for line in lines if line.startswith("ii")})


_APT = ["apt-get", "-o", "DPkg::Lock::Timeout=300", "-o", "Acquire::Retries=3"]


def _refresh(manager: str, prepared: Dict[str, bool]) -> None:
    if manager != "apt-get" or prepared.get("apt"):
        return
    prepared["apt"] = True
    try:
        _run(_APT + ["update"])
    except SetupError as exc:
        # 某个第三方源坏了不影响从别的源装；真装不了时下一步会报
        log.warning("%s", exc)


def _install_packages(name: str, prepared: Dict[str, bool]) -> List[str]:
    """装上并返回这次新增的包名（含依赖）。"""
    manager = _manager()
    packages = LINUX_PACKAGES[manager][name]
    before = set(_packages_installed(manager))
    _refresh(manager, prepared)
    if manager == "apt-get":
        _run(_APT + ["install", "-y", "--no-install-recommends", "--no-upgrade"] + packages)
    else:
        _run([manager, "install", "-y"] + packages)
    return [item for item in _packages_installed(manager) if item not in before]


def _update_packages(packages: Sequence[str], prepared: Dict[str, bool]) -> None:
    manager = _manager()
    wanted = [item for item in _packages_installed(manager) if item in set(packages)]
    if not wanted:
        raise SetupError("包已经不在了，重新安装")
    _refresh(manager, prepared)
    if manager == "apt-get":
        _run(_APT + ["install", "-y", "--no-install-recommends", "--only-upgrade"] + wanted)
    else:
        _run([manager, "upgrade", "-y"] + wanted)


def _remove_packages(packages: Sequence[str]) -> None:
    """只卸记下的那几个包。别的软件还依赖它们时 dpkg / rpm 会拒绝，先空跑一遍，不留下卸了一半的样子。"""
    manager = _manager()
    wanted = [item for item in _packages_installed(manager) if item in set(packages)]
    if not wanted:
        return
    tool, dry = (["dpkg", "--remove"], ["dpkg", "--no-act", "--remove"]) if manager == "apt-get" else (
        ["rpm", "-e"], ["rpm", "-e", "--test"])
    try:
        _run(dry + wanted)
    except SetupError:
        raise SetupError("别的软件还在用它，没有卸载")
    _run(tool + wanted)


def _archive_target(name: str, root: Optional[Path]) -> Path:
    if not _windows():
        return LINUX_KOTLIN
    if root is None:
        raise SetupError("要从安装目录里的 algogauge-judge.pyz 运行")
    return root / ENV_DIR / WINDOWS_ARCHIVES[name][1]


def _link_kotlin() -> None:
    link = LINUX_KOTLIN_LINK
    if link.is_symlink():
        link.unlink()
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(LINUX_KOTLIN / "bin" / "kotlinc")
    _drop_legacy_kotlin()


def _drop_legacy_kotlin() -> None:
    if LEGACY_LINUX_KOTLIN.exists():
        shutil.rmtree(str(LEGACY_LINUX_KOTLIN))
        try:
            LEGACY_LINUX_KOTLIN.parent.rmdir()
        except OSError:
            pass


def _install(name: str, root: Optional[Path], local: Optional[Path], prepared: Dict[str, bool]) -> Dict[str, Any]:
    """装一个组件，返回要记进 ``env.json`` 的内容。"""
    archive = _archive_of(name)
    if archive is None:
        if _windows():
            raise SetupError("重新运行安装命令")
        return {"packages": _install_packages(name, prepared)}
    if not _windows() and os.path.lexists(str(LINUX_KOTLIN_LINK)) and LINUX_KOTLIN_LINK.exists():
        raise SetupError("%s 已存在却不能用，先处理掉它" % LINUX_KOTLIN_LINK)
    _install_archive(archive, _archive_target(name, root), local)
    if not _windows():
        _link_kotlin()
    return {"sha256": archive.sha256}


def _update(name: str, entry: Dict[str, Any], root: Optional[Path], local: Optional[Path],
            prepared: Dict[str, bool]) -> Dict[str, Any]:
    archive = _archive_of(name)
    if archive is None:
        _update_packages(entry.get("packages") or [], prepared)
        return entry
    if entry.get("sha256") != archive.sha256:
        _install_archive(archive, _archive_target(name, root), local)
        if not _windows():
            _link_kotlin()
    return {"sha256": archive.sha256}


def _remove(name: str, entry: Dict[str, Any], root: Optional[Path]) -> None:
    if _archive_of(name) is None:
        _remove_packages(entry.get("packages") or [])
        return
    target = _archive_target(name, root)
    if not _windows():
        if LINUX_KOTLIN_LINK.is_symlink() and os.readlink(
                str(LINUX_KOTLIN_LINK)).startswith((str(target), str(LEGACY_LINUX_KOTLIN))):
            LINUX_KOTLIN_LINK.unlink()
        _drop_legacy_kotlin()
    if target.exists():
        shutil.rmtree(str(target))


def apply(action: str, names: Sequence[str], root: Optional[Path], state_dir: Path, local: Optional[Path] = None,
          progress: Callable[[str], None] = lambda text: None) -> List[str]:
    """对 ``names`` 逐个做 ``action``，返回失败的说明（全部成功为空）。一项失败不影响别的。

    更新、卸载只对 ``env.json`` 里记着的；评测机自己要用 Python，不卸。"""
    problems = []
    prepared = {}  # type: Dict[str, bool]
    path = search_path(root)
    record = read_record(state_dir)
    if action == "install":
        absent = missing(path)
        wanted = [name for name in COMPONENTS if name in names and name in absent]
    else:
        wanted = [name for name in COMPONENTS if name in names]
    for index, name in enumerate(wanted, 1):
        label = COMPONENTS[name]
        progress("%s %s（%d/%d）" % (ACTIONS[action], label, index, len(wanted)))
        log.info("%s %s", ACTIONS[action], label)
        try:
            if action == "install":
                record[name] = _install(name, root, local, prepared)
                write_record(state_dir, record)
            elif name not in record:
                raise SetupError("是系统里原有的，这里不动它")
            elif action == "update":
                record[name] = _update(name, record[name], root, local, prepared)
                write_record(state_dir, record)
            elif name == "python":
                raise SetupError("评测机自己要用，不能卸载")
            else:
                _remove(name, record[name], root)
                del record[name]
                write_record(state_dir, record)
            if action != "remove" and name in missing(path):
                raise SetupError("装完仍找不到命令")
        except (OSError, SetupError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
            log.error("%s %s 失败：%s", ACTIONS[action], label, exc)
            problems.append("%s %s 失败：%s" % (ACTIONS[action], label, exc))
    return problems


# --------------------------------------------------------------------------- #
# 状态文件：装的一方（root / SYSTEM）写，评测机读
# --------------------------------------------------------------------------- #


def _write_json(target: Path, data: Any) -> None:
    partial = target.with_name(target.name + ".new")
    partial.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.chmod(str(partial), 0o644)
    for attempt in range(5):
        try:
            os.replace(str(partial), str(target))
            return
        except PermissionError:  # Windows：评测机恰好在读
            if attempt == 4:
                raise
            time.sleep(0.2 * (attempt + 1))


def write_status(root: Path, state: str, message: str = "") -> None:
    _write_json(root / STATUS_NAME, {"state": state, "message": message[:300]})


def read_status(root: Optional[Path]) -> Tuple[str, str]:
    """``(状态, 说明)``；没装过、读不懂都算 ``idle``。"""
    if root is None:
        return "idle", ""
    try:
        data = json.loads((root / STATUS_NAME).read_text(encoding="utf-8"))
        state, message = data["state"], str(data.get("message") or "")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "idle", ""
    return (state, message) if state in ("running", "done", "failed") else ("idle", "")


def read_marker(marker: str) -> Optional[Tuple[str, List[str]]]:
    """标记里的操作与组件；没有标记为 None，写的不认识时组件为空。

    标记由低权限的评测机写：不跟随链接、只读一小段、只认已知名字。"""
    if not os.path.lexists(marker):
        return None
    try:
        fd = os.open(marker, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            words = os.read(fd, 256).decode("ascii", "replace").split()
        finally:
            os.close(fd)
    except OSError:
        words = []
    os.unlink(marker)
    if not words or words[0] not in ACTIONS:
        return "install", []
    return words[0], [name for name in COMPONENTS if name in words[1:]]


class Request:
    """评测机一侧：请求一次操作，之后每次轮询看一眼进度。

    ``marker`` 为空 = 评测机自己就是 root（服务端拉起的本机评测机、手动运行），直接起子进程装。"""

    #: 写了标记这么久还没开始，多半是 path 单元 / 计划任务没在
    START_SECONDS = 300
    TOTAL_SECONDS = 2 * 3600

    def __init__(self, action: str, names: Sequence[str], root: Path, marker: Optional[Path],
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.action = action if action in ACTIONS else "install"
        self.names = [name for name in COMPONENTS if name in names]
        self.root = root
        self.marker = marker
        self.clock = clock
        self.began = clock()
        self.before = self._stamp()

    def _stamp(self) -> Optional[int]:
        try:
            return (self.root / STATUS_NAME).stat().st_mtime_ns
        except OSError:
            return None

    def start(self) -> None:
        if self.marker is None:
            code = "import sys; from syncoj_server.judging.toolchain import main; sys.exit(main())"
            # 从 pyz 启动时包在压缩包里，其余时候在当前的 sys.path 上
            env = dict(os.environ, PYTHONPATH=os.pathsep.join(item for item in sys.path if item))
            subprocess.Popen([sys.executable, "-c", code, "--status-dir", str(self.root), self.action] + self.names,
                             stdin=subprocess.DEVNULL, env=env)
            return
        partial = self.marker.with_name(self.marker.name + ".new")
        partial.write_text(" ".join([self.action] + self.names) + "\n", encoding="ascii")
        os.replace(str(partial), str(self.marker))

    def poll(self) -> Tuple[str, str]:
        """``running`` / ``done`` / ``failed`` 与说明。"""
        spent = self.clock() - self.began
        if self._stamp() == self.before:
            if spent < self.START_SECONDS:
                return "running", ""
            if self.marker is not None:
                try:
                    self.marker.unlink()
                except OSError:
                    pass
            return "failed", "没有开始：在这台机器上重新运行一次安装命令"
        state, message = read_status(self.root)
        if state in ("running", "idle"):
            return ("failed", "两小时还没做完") if spent > self.TOTAL_SECONDS else ("running", message)
        return state, message


# --------------------------------------------------------------------------- #
# 命令行
# --------------------------------------------------------------------------- #


def _privileged() -> bool:
    if _windows():
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
    return os.geteuid() == 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="algogauge-judge setup-env", description="评测机环境：查看、安装、更新、卸载")
    parser.add_argument("action", nargs="?", choices=list(ACTIONS), help="不写只列出现状")
    parser.add_argument("names", nargs="*", metavar="组件", help=" / ".join(COMPONENTS))
    parser.add_argument("--from", dest="local", default=None, metavar="DIR", help="先用这个目录里手动下载好的安装包")
    parser.add_argument("--requested", default=None, metavar="MARKER",
                        help="由 path 单元 / 计划任务调用：标记文件在才动手，做标记里写的")
    parser.add_argument("--status-dir", default=None, help="进度与安装记录写到这个目录（默认程序所在目录）")
    parser.add_argument("--log-file", default=None, help="日志写到这个文件（默认 stderr）")
    args = parser.parse_args(argv)
    action, names = args.action, args.names
    if args.requested:
        requested = read_marker(args.requested)
        if requested is None:
            return 0
        action, names = requested
    unknown = [name for name in names if name not in COMPONENTS]
    if unknown:
        parser.error("不认识的组件：%s" % " ".join(unknown))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", filename=args.log_file)
    root = program_dir()
    state_dir = Path(args.status_dir) if args.status_dir else root
    if action is None:
        found = inventory(search_path(root), state_dir)
        for name, label in COMPONENTS.items():
            entry = found.get(name)
            state = "未装" if entry is None else "%s%s" % (entry["version"] or "已装", "" if entry["managed"] else "（系统）")
            print("%-8s%-10s%s" % (name, label, state))
        return 0
    if not names and not args.requested:
        parser.error("要写组件：%s" % " ".join(COMPONENTS))
    if not _privileged():
        print("需要%s" % ("管理员权限" if _windows() else " root：在命令前加 sudo"), file=sys.stderr)
        return 2
    if state_dir is None:
        parser.error("从安装目录里的 algogauge-judge.pyz 运行，或加 --status-dir")

    def report(state: str, message: str = "") -> None:
        write_status(state_dir, state, message)

    report("running")
    try:
        problems = apply(action, names, root, state_dir, Path(args.local) if args.local else None,
                         lambda text: report("running", text))
    except BaseException as exc:  # noqa: BLE001 - 被打断也要留下结果，评测机在等
        report("failed", "中断：%s" % (exc or type(exc).__name__))
        raise
    if problems:
        report("failed", "；".join(problems))
        return 1
    report("done")
    log.info("完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
