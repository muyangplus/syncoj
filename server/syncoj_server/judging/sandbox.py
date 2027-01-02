"""运行不可信程序的沙箱后端（§12）。

三个后端，接口相同（:class:`Sandbox`）；``winjob``（Windows Job Object）在 :mod:`.sandbox_win`：

``isolate``（推荐，正式考试用）
    调用 IOI 的 isolate（命名空间 + 可选 cgroup）。它是竞赛圈事实标准的沙箱，自己写一份
    同等强度的东西（unshare + seccomp + cgroup）维护成本和出错代价都不值得。这里只是
    **调用**它（它是 GPL-2），不链接。
``rlimit``（只给开发与自测）
    ``fork`` + ``setrlimit``（CPU / 内存 / 输出大小 / 进程数）+ 以另一个账号运行 + 每个
    测试点前清空工作目录。**没有网络与文件系统隔离**，界面上标红"不隔离"。worker 以 root
    运行时必须给 ``run_as``，否则拒绝 —— 以 root 跑选手代码是绝对不行的。

计时判 TLE 用 **CPU 时间**；墙钟只作硬上限（防 sleep 卡死）。内存用峰值常驻集（isolate 开
cgroup 时用 cgroup 的峰值）。
"""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

__all__ = [
    "Limits",
    "RunResult",
    "Running",
    "boot_ticks",
    "Sandbox",
    "SandboxError",
    "RlimitSandbox",
    "IsolateSandbox",
    "make_sandbox",
    "default_backend",
    "backend_problem",
    "BACKENDS",
    "parse_isolate_meta",
    "resolve_program",
    "read_regular",
    "runtime_dirs",
]

OK, TLE, MLE, RE, OLE, SE = "OK", "TLE", "MLE", "RE", "OLE", "SE"

#: isolate 评测侧 box 编号默认比选手 box 大这么多（§12.15）
TRUSTED_BOX_OFFSET = 500

#: rlimit 后端每个运行账号的进程数上限（见 RlimitSandbox.run 里的说明）
RLIMIT_NPROC_CAP = 64


class SandboxError(RuntimeError):
    """评测系统自己的问题（沙箱起不来、配置不对）—— 结果记 SE，不算选手的分。"""


@dataclass
class Limits:
    cpu_seconds: float
    wall_seconds: float
    memory_bytes: int
    output_bytes: int = 64 * 1024 * 1024
    #: None = 不限（编译器要起子进程）
    processes: Optional[int] = 1
    #: None = 栈不单独限制（只受内存限制）
    stack_bytes: Optional[int] = None
    #: 允许的线程数（JVM、解释器自己要起线程）；内核按"进程 + 线程"计数，与 ``processes`` 取大的
    threads: int = 1
    #: 按地址空间限内存时多给的余量（动态库、栈）；JVM 预留得多，要给大得多
    address_slack: int = 64 * 1024 * 1024
    #: 超过 ``cpu_seconds`` 后再让它跑这么久才杀：判超时照旧，只为量出"超了多少"（§12.23）
    cpu_grace: float = 0.0


@dataclass
class RunResult:
    status: str
    exit_code: Optional[int] = None
    signal: Optional[int] = None
    cpu_seconds: float = 0.0
    wall_seconds: float = 0.0
    memory_bytes: int = 0
    message: str = ""
    #: 运行结束后清掉的、逃出进程组的进程数（rlimit 后端 ``kill_strays`` 时；其余后端为 0）
    escaped: int = 0
    #: 自己跑完、退出码为 0（不是被时限或墙钟杀掉的）。判了 TLE 也可以为真：跑完了，只是超了时限
    finished: bool = False


def create_fresh(path: Path, mode: int, owner: Optional[Tuple[int, int]] = None) -> int:
    """在工作目录里新建文件并返回可写的 fd：先删掉同名条目，再 ``O_CREAT | O_EXCL | O_NOFOLLOW``。

    工作目录对选手程序可写：它可以把 ``prog`` / ``out.txt`` 换成指向任意路径的符号链接，
    按路径 ``write_bytes`` / ``chmod`` / ``chown`` 会跟着链接以评测机的身份（可能是 root）
    写到别处。这里只在新建出来的那个 inode 上操作（属主、权限都经 fd 设置）。
    """
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(str(path), ignore_errors=True)
        else:
            os.unlink(str(path))
    except FileNotFoundError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(str(path), flags, mode)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        if owner is not None:
            os.fchown(fd, owner[0], owner[1])
    except OSError:
        os.close(fd)
        raise
    return fd


def open_existing(path: Path) -> int:
    """只读打开工作目录里的文件，不跟随符号链接。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    return os.open(str(path), flags)  # O_NONBLOCK：被换成 FIFO 时不会卡住评测机


def read_regular(path: Path, limit: int) -> Optional[bytes]:
    """读工作目录里的一个普通文件；不存在、不是普通文件或超过 ``limit`` 字节为 None。

    不跟随符号链接：选手程序可能把输出文件换成指向别处的链接或 FIFO。"""
    try:
        fd = open_existing(path)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        return handle.read(limit + 1)[:limit]


class Sandbox:
    """一个工作目录 + 在里面运行程序的能力。路径都相对于 :attr:`workdir`。"""

    workdir: Path
    isolated = False

    def run(
        self,
        argv: Sequence[str],
        limits: Limits,
        *,
        stdin: Optional[str] = None,
        stdout: Optional[str] = None,
        stderr: Optional[str] = None,
    ) -> RunResult:  # pragma: no cover - 接口
        raise NotImplementedError

    def clean(self, keep: Sequence[str] = ()) -> None:
        """清空工作目录，只留 ``keep`` 里的文件（程序不能跨测试点留东西）。"""
        for entry in self.workdir.iterdir():
            if entry.name in keep:
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(str(entry), ignore_errors=True)
            else:
                try:
                    entry.unlink()
                except OSError:
                    pass

    def put(self, name: str, data: bytes, mode: int = 0o644) -> Path:
        path = self.workdir / name
        fd = create_fresh(path, mode, self._owner())
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        return path

    def _owner(self) -> Optional[Tuple[int, int]]:
        """新建文件的属主（uid, gid）；None = 评测机自己。"""
        return None

    #: 能不能 :meth:`spawn`（两个程序同时跑、用管道连起来；交互题要用）
    supports_spawn = False

    def spawn(self, argv, limits, *, stdin=None, stdout=None, stderr=None, stdin_fd=None, stdout_fd=None,
              kill_strays: Optional[bool] = None) -> "Running":
        """起一个程序、不等它结束；``stdin_fd`` / ``stdout_fd`` 是调用方给的管道端。"""
        raise SandboxError("这个沙箱后端不支持同时运行两个程序（交互题）")

    def reap_strays(self, since: Optional[int]) -> int:
        return 0

    def peer(self) -> "Sandbox":
        """评测侧的另一个工作目录（trusted box，§12.15）：checker / interactor / grader 在这里
        编译与运行，选手程序的工作目录里只有它自己。用完由调用方 ``close``。"""
        raise SandboxError("这个沙箱后端没有评测侧工作目录")

    def close(self) -> None:  # pragma: no cover - 接口
        raise NotImplementedError


#: C++ 申请内存失败、异常没接住时，libstdc++ 在 ``abort()`` 之前写到标准错误的话
BAD_ALLOC = b"terminate called after throwing an instance of 'std::bad_alloc'"
#: 标准错误只留开头与末尾各这么多字节
STDERR_KEEP = 4096


def _classify(
    *, killed_by_wall: bool, cpu: float, limits: Limits, memory: int,
    exit_code: Optional[int], sig: Optional[int], output_full: bool = False, finished: bool = False,
    stderr_tail: bytes = b"",
) -> Tuple[str, str]:
    """判定结果状态与说明：OLE > TLE > MLE > RE（docs/design/10-builtin-judge.md「超限判定的顺序」）。

    ``output_full``：有输出文件写到了上限。忽略 ``SIGXFSZ`` 的程序（Python 默认就是）收不到信号，
    写失败后自己退出或一直重试，只能从文件大小看出来；没超时又自己正常跑完的（``finished``）不算。

    内存申请失败要有证据才判 MLE，不看"峰值接近限制"：没申请到的那块不计入峰值，``vector`` 翻倍失败时
    峰值常常只有限制的一半，而内存用得多的普通崩溃却会被误判。
    """
    timed_out = killed_by_wall or cpu > limits.cpu_seconds or sig == getattr(signal, "SIGXCPU", -1)
    if sig == getattr(signal, "SIGXFSZ", -1) or (output_full and (timed_out or not finished)):
        return OLE, ""
    if timed_out:
        return TLE, ""
    if memory > limits.memory_bytes:
        return MLE, ""
    if sig == signal.SIGABRT and BAD_ALLOC in stderr_tail:
        return MLE, "内存分配失败（std::bad_alloc）"
    if sig is not None or (exit_code or 0) != 0:
        return RE, ""
    return OK, ""


def _file_sizes(folder: Path) -> Dict[str, int]:
    """工作目录第一层各普通文件的大小（不跟随符号链接）。"""
    sizes = {}  # type: Dict[str, int]
    try:
        for entry in os.scandir(str(folder)):
            if entry.is_file(follow_symlinks=False):
                sizes[entry.name] = entry.stat(follow_symlinks=False).st_size
    except OSError:
        pass
    return sizes


class _OutputWatch:
    """运行前后各看一次工作目录，判断有没有输出文件写到上限。

    只认这次运行写出来的：输入文件、程序本身可以比输出上限大。标准错误不算输出。"""

    def __init__(self, folder: Path, limit: int, stderr: Optional[str]) -> None:
        self._folder = folder
        self._limit = limit
        self._stderr = stderr
        self._before = _file_sizes(folder)

    def full(self) -> bool:
        return any(
            size >= self._limit and name != self._stderr and self._before.get(name) != size
            for name, size in _file_sizes(self._folder).items()
        )


class _StderrDrain:
    """在后台把管道读空，只留开头与末尾：选手程序可以往标准错误写几个 GB。

    用管道而不是文件：文件受输出上限（``RLIMIT_FSIZE``）约束，调试输出多的程序会被误判成 OLE。"""

    def __init__(self, stream) -> None:
        self._stream = stream
        self.head = b""
        self.tail = b""
        self._thread = threading.Thread(target=self._drain, daemon=True)
        self._thread.start()

    def _drain(self) -> None:
        with self._stream:
            while True:
                chunk = self._stream.read1(64 * 1024)
                if not chunk:
                    return
                if len(self.head) < STDERR_KEEP:
                    self.head += chunk[:STDERR_KEEP - len(self.head)]
                self.tail = (self.tail + chunk[-STDERR_KEEP:])[-STDERR_KEEP:]

    def join(self, timeout: Optional[float] = None) -> None:
        """等读完。逃出去的子进程可能还占着管道：要给 ``timeout``，别一直等。"""
        self._thread.join(timeout)


# --------------------------------------------------------------------------- #
# rlimit
# --------------------------------------------------------------------------- #


#: 中间那一层：再 fork 一次、exec 选手程序、把**它自己的** rusage 从管道报回来。
#:
#: 为什么要这一层：Linux 的 ``ru_maxrss`` 跨 ``execve`` 保留旧地址空间的峰值。直接从 worker
#: （一个几十上百 MB 的 Python 进程）fork 出来再 exec，选手程序的"峰值内存"就是 worker 的
#: 大小 —— A+B 都会被判超内存。从这个小进程再 fork 一次，孙进程的峰值只会被抬高到 shim
#: 自己的几 MB。管道在 exec 之前关掉，选手程序写不到它。
#: 每个测试点都要起一次，所以不导入 ``json`` / ``signal``：光这两个就占去一半启动时间。
_SHIM = r"""
import os, sys, _signal
report = int(sys.argv[1])
argv = sys.argv[2:]
pid = os.fork()
if pid == 0:
    os.close(report)
    _signal.signal(_signal.SIGPIPE, _signal.SIG_DFL)  # Python 启动时忽略了这两个，exec 前恢复：
    _signal.signal(_signal.SIGXFSZ, _signal.SIG_DFL)  # 不恢复的话，输出超限时选手程序收不到信号
    try:
        os.execvp(argv[0], argv)
    except OSError:
        os._exit(127)
_, status, usage = os.wait4(pid, 0)
os.write(report, b"%d %.6f %d" % (status, usage.ru_utime + usage.ru_stime, usage.ru_maxrss))
"""


def boot_ticks() -> Optional[int]:
    """开机以来的时钟滴答数（与 ``/proc/<pid>/stat`` 第 22 列同一口径）；读不到返回 None。"""
    try:
        with open("/proc/uptime") as handle:
            uptime = float(handle.read().split()[0])
        return int(uptime * os.sysconf("SC_CLK_TCK"))
    except (OSError, ValueError, IndexError):
        return None


def kill_processes_since(
    uid: int, since_ticks: int, proc_root: str = "/proc", exclude_pgid: Optional[int] = None,
) -> int:
    """杀掉属于 ``uid``、且在 ``since_ticks`` 之后启动的进程；返回杀掉的个数。

    僵尸进程（已退出、等收尸）跳过。``exclude_pgid`` 里的进程照杀但不计数：那是本次运行的
    进程组，刚被 ``killpg`` 过、还没来得及消失的不算"逃出"。
    """
    killed = set()
    counted = 0
    for _ in range(3):  # 杀的同时它可能还在 fork：多扫几遍
        found = 0
        try:
            entries = os.listdir(proc_root)
        except OSError:
            break
        for entry in entries:
            if not entry.isdigit() or int(entry) in killed:
                continue
            try:
                if os.stat(os.path.join(proc_root, entry)).st_uid != uid:
                    continue
                with open(os.path.join(proc_root, entry, "stat")) as handle:
                    fields = handle.read().rsplit(")", 1)[1].split()
                state = fields[0]
                pgid = int(fields[2])
                start = int(fields[19])  # 第 22 列（comm 之后从第 3 列算起）
            except (OSError, ValueError, IndexError):
                continue
            if start + 1 < since_ticks or state in ("Z", "X"):
                continue
            try:
                os.kill(int(entry), signal.SIGKILL)
                killed.add(int(entry))
                found += 1
                if exclude_pgid is None or pgid != exclude_pgid:
                    counted += 1
            except OSError:
                pass
        if not found:
            break
    return counted


class RlimitSandbox(Sandbox):
    """``fork`` + ``setrlimit``。只给开发与自测（见模块说明）。"""

    isolated = False
    supports_spawn = True

    def __init__(self, base: Optional[Path] = None, run_as: Optional[str] = None,
                 kill_strays: bool = False) -> None:
        import resource  # noqa: F401  （Windows 上没有：在这里就失败，而不是跑到一半）

        #: 每次运行后杀掉运行账号在本次运行开始之后起的全部进程（``setsid`` 能逃出进程组清理）。
        #: 只在专用运行账号下打开（worker 用 ``--run-as`` 时）：按账号 + 启动时刻认，不误伤别的服务
        self._kill_strays = kill_strays
        self._base = base
        self._run_as = run_as

        self._uid = self._gid = None
        if run_as:
            import pwd

            entry = pwd.getpwnam(run_as)
            self._uid, self._gid = entry.pw_uid, entry.pw_gid
        elif hasattr(os, "geteuid") and os.geteuid() == 0:
            raise SandboxError("rlimit 后端以 root 运行时必须用 --run-as 指定一个普通账号")
        self.workdir = Path(tempfile.mkdtemp(prefix="syncoj-judge-", dir=str(base) if base else None))
        os.chmod(str(self.workdir), 0o700)
        if self._uid is not None:
            os.chown(str(self.workdir), self._uid, self._gid)

    def _owner(self) -> Optional[Tuple[int, int]]:
        return None if self._uid is None else (self._uid, self._gid)

    def peer(self) -> "RlimitSandbox":
        """再建一个 0700 的工作目录，同一个运行账号（rlimit 只给开发自测，不做账号隔离）。
        评测侧程序跑完即清空，选手程序运行时那里没有 checker 与答案。"""
        return RlimitSandbox(base=self._base, run_as=self._run_as, kill_strays=False)

    def run(self, argv, limits, *, stdin=None, stdout=None, stderr=None) -> RunResult:
        return self.spawn(argv, limits, stdin=stdin, stdout=stdout, stderr=stderr,
                          kill_strays=self._kill_strays).wait()

    def spawn(self, argv, limits, *, stdin=None, stdout=None, stderr=None, stdin_fd=None, stdout_fd=None,
              kill_strays: Optional[bool] = None) -> "Running":
        import resource
        import sys

        uid, gid = self._uid, self._gid

        def apply_limits() -> None:  # 在子进程里、exec 之前
            cpu = int(limits.cpu_seconds + limits.cpu_grace) + 1
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
            memory = limits.memory_bytes + limits.address_slack  # 动态库、栈的余量；判 MLE 看峰值
            resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
            stack = resource.RLIM_INFINITY if limits.stack_bytes is None else limits.stack_bytes
            resource.setrlimit(resource.RLIMIT_STACK, (stack, stack))
            resource.setrlimit(resource.RLIMIT_FSIZE, (limits.output_bytes, limits.output_bytes))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            if uid is not None:
                if limits.processes is not None:
                    # NPROC 按**账号**计、不按这一次运行计：同一个账号下并行的几次评测（多个
                    # worker、并行测试）会互相挤占，设成 2 就会让别人的 fork 失败。所以这里只
                    # 挡 fork 炸弹（每账号 64），"只许一个进程"做不到 —— 这是 rlimit 后端只给
                    # 开发自测的又一个原因；isolate 每个 box 一个账号，没有这个问题。
                    resource.setrlimit(resource.RLIMIT_NPROC, (RLIMIT_NPROC_CAP, RLIMIT_NPROC_CAP))
                os.setgroups([])
                os.setgid(gid)
                os.setuid(uid)

        def open_or_null(name: Optional[str], mode: str):
            if name is None:
                return open(os.devnull, mode)
            if mode == "rb":
                return os.fdopen(open_existing(self.workdir / name), mode)
            return os.fdopen(create_fresh(self.workdir / name, 0o644, self._owner()), mode)

        watch = _OutputWatch(self.workdir, limits.output_bytes, stderr)
        files = [
            None if stdin_fd is not None else open_or_null(stdin, "rb"),
            None if stdout_fd is not None else open_or_null(stdout, "wb"),
            None if stderr is None else open_or_null(stderr, "wb"),
        ]
        report_read, report_write = os.pipe()
        since = boot_ticks()
        started = time.monotonic()
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _SHIM, str(report_write)] + list(argv),
                cwd=str(self.workdir),
                stdin=stdin_fd if stdin_fd is not None else files[0],
                stdout=stdout_fd if stdout_fd is not None else files[1],
                stderr=subprocess.PIPE if files[2] is None else files[2],
                env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C"},
                preexec_fn=apply_limits, start_new_session=True, pass_fds=(report_write,),
            )
        except OSError as exc:
            for handle in files:
                if handle is not None:
                    handle.close()
            os.close(report_read)
            os.close(report_write)
            raise SandboxError("起不来：%s" % exc)
        os.close(report_write)
        for handle in files:
            if handle is not None:
                handle.close()
        strays = self._kill_strays if kill_strays is None else kill_strays
        return _RlimitRun(proc, report_read, limits, since, started, uid if strays else None, watch)

    def reap_strays(self, since: Optional[int]) -> int:
        """清掉运行账号在 ``since`` 之后起的进程（交互题两边都结束后统一清）。"""
        if not self._kill_strays or self._uid is None or since is None:
            return 0
        return kill_processes_since(self._uid, since)

    def close(self) -> None:
        shutil.rmtree(str(self.workdir), ignore_errors=True)


def _group_cpu(shim_pid: int) -> Optional[float]:
    """中间层的子进程（选手程序）已用的 CPU 秒数；读不到（非 Linux、已退出）返回 None。"""
    try:
        with open("/proc/%d/task/%d/children" % (shim_pid, shim_pid)) as handle:
            children = handle.read().split()
        total = 0.0
        for pid in children:
            with open("/proc/%s/stat" % pid) as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
            total += (int(fields[11]) + int(fields[12])) / float(os.sysconf("SC_CLK_TCK"))
        return total if children else None
    except (OSError, ValueError, IndexError):
        return None


class Running:
    """:meth:`Sandbox.spawn` 起来、还在跑的程序。``finished_at`` 是它结束的时刻（monotonic）。"""

    finished_at: Optional[float] = None

    def wait(self, timeout: Optional[float] = None) -> Optional[RunResult]:  # pragma: no cover - 接口
        raise NotImplementedError

    def done(self, timeout: float = 0) -> bool:  # pragma: no cover - 接口
        raise NotImplementedError

    def kill(self) -> None:  # pragma: no cover - 接口
        raise NotImplementedError


class _RlimitRun(Running):
    def __init__(self, proc, report_read: int, limits: Limits, since: Optional[int], started: float,
                 stray_uid: Optional[int], watch: _OutputWatch) -> None:
        self.proc = proc
        self.limits = limits
        self.since = since
        self.started = started
        self.stray_uid = stray_uid
        self._watch = watch
        self._stderr = None if proc.stderr is None else _StderrDrain(proc.stderr)
        self.killed = threading.Event()
        #: 被墙钟杀掉那一刻选手程序已用的 CPU 时间（读不到为 None）：区分"算超时"与"空等"
        self.cpu_at_kill: Optional[float] = None
        self.report = b""
        self._report_read = report_read
        self._timer = threading.Timer(limits.wall_seconds, self.kill)
        self._timer.daemon = True
        self._timer.start()
        self._thread = threading.Thread(target=self._collect, daemon=True)
        self._thread.start()
        self._result: Optional[RunResult] = None

    def _collect(self) -> None:
        try:
            while True:
                chunk = os.read(self._report_read, 4096)
                if not chunk:
                    break
                self.report += chunk
            self.proc.wait()
        finally:
            self.finished_at = time.monotonic()
            self._timer.cancel()
            os.close(self._report_read)

    def kill(self) -> None:
        if not self.killed.is_set():
            self.cpu_at_kill = _group_cpu(self.proc.pid)
        self.killed.set()
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except OSError:
            pass

    def done(self, timeout: float = 0) -> bool:
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def wait(self, timeout: Optional[float] = None) -> RunResult:
        if self._result is not None:
            return self._result
        self._thread.join()
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)  # 收拾留下的子进程
        except OSError:
            pass
        escaped = 0
        if self.stray_uid is not None and self.since is not None:
            escaped = kill_processes_since(self.stray_uid, self.since, exclude_pgid=self.proc.pid)
        wall = (self.finished_at or time.monotonic()) - self.started
        if self._stderr is not None:
            self._stderr.join(2)
        limits = self.limits
        output_full = self._watch.full()
        try:
            fields = self.report.split()
            status, cpu, maxrss = int(fields[0]), float(fields[1]), int(fields[2])
        except (ValueError, IndexError):
            if self.killed.is_set():
                cpu = limits.cpu_seconds if self.cpu_at_kill is None else self.cpu_at_kill
                self._result = RunResult(OLE if output_full else TLE, None, signal.SIGKILL, cpu, wall, 0, escaped=escaped)
                return self._result
            raise SandboxError("沙箱中间层没有报回结果（退出码 %s）" % self.proc.returncode)
        memory = maxrss * 1024
        sig = os.WTERMSIG(status) if os.WIFSIGNALED(status) else None
        code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else None
        finished = code == 0 and not self.killed.is_set()
        verdict, note = _classify(
            killed_by_wall=self.killed.is_set(), cpu=cpu, limits=limits, memory=memory,
            exit_code=code, sig=sig, output_full=output_full, finished=finished,
            stderr_tail=b"" if self._stderr is None else self._stderr.tail,
        )
        self._result = RunResult(verdict, code, sig, cpu, wall, memory, note, escaped=escaped, finished=finished)
        return self._result


# --------------------------------------------------------------------------- #
# isolate
# --------------------------------------------------------------------------- #


def parse_isolate_meta(text: str) -> Dict[str, str]:
    meta: Dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip()
    return meta


#: 沙箱里的 PATH，也是给 isolate 找编译器的顺序
SANDBOX_PATH = ("/usr/local/bin", "/usr/bin", "/bin")
#: isolate 默认挂进沙箱、放得下程序的目录（没有 /etc、/opt、/home）
ISOLATE_VISIBLE = ("/usr", "/bin", "/lib", "/lib64")


def _visible_target(path: str, visible: Sequence[str]) -> Optional[str]:
    """沿符号链接走，返回链上第一个"从它起全程都在 ``visible`` 里"的路径；没有返回 None。

    Ubuntu 的 ``/usr/bin/g++ → /etc/alternatives/g++ → /usr/bin/g++-13``：沙箱里没有 ``/etc``，
    前两跳都断，返回第三跳。不直接取链的终点：``g++ → ccache`` / ``clang++ → clang`` 这类程序靠
    自己被叫什么名字决定干什么，本来就看得见的链接要原样用。
    """
    found = None  # type: Optional[str]
    for _ in range(40):  # 与内核的 ELOOP 上限一致
        # 目录部分可能也经过链接（/bin → usr/bin），按真实位置判断看不看得见
        real_dir = os.path.realpath(os.path.dirname(path))
        inside = all(
            any(folder == root or folder.startswith(root + "/") for root in visible)
            for folder in (os.path.dirname(path), real_dir)
        )
        found = (found or path) if inside else None
        if not os.path.islink(path):
            return found if os.path.isfile(path) and os.access(path, os.X_OK) else None
        path = os.path.normpath(os.path.join(real_dir, os.readlink(path)))
    return None


def resolve_program(name: str, search: Sequence[str] = SANDBOX_PATH,
                    visible: Sequence[str] = ISOLATE_VISIBLE) -> str:
    """把 ``g++`` 这样的程序名换成 isolate 沙箱里能执行的完整路径；带 ``/`` 的原样返回。

    isolate 用 ``execve`` 起程序、不查 PATH。找不到是评测机没装好，不是选手的错：抛
    :class:`SandboxError`（记 SE、可重试），不能当成 CE。
    """
    if "/" in name:
        return name
    broken = []
    for folder in search:
        path = os.path.join(folder, name)
        if not os.path.lexists(path):
            continue
        target = _visible_target(path, visible)
        if target is not None:
            return target
        broken.append("%s（指向 %s）" % (path, os.path.realpath(path)))
    if broken:
        raise SandboxError("评测机上的 %s 在 isolate 沙箱里用不了：%s；要装在 %s 下"
                           % (name, "、".join(broken), " / ".join(visible)))
    raise SandboxError("评测机上没有 %s（在 %s 里找过）：先安装编译器" % (name, "、".join(search)))


def runtime_dirs(program: str, root: str = "/etc") -> List[str]:
    """除默认目录外要只读挂进沙箱的目录。Debian / Ubuntu 的 JDK 把 ``jvm.cfg`` 与安全配置放在
    ``/etc/java-<版本>-openjdk``，``/usr/lib/jvm`` 里只是链接；看不见它们 JVM 起不来。"""
    if os.path.basename(program) not in ("java", "javac"):
        return []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    return [os.path.join(root, name) for name in names
            if name.startswith("java-") and os.path.isdir(os.path.join(root, name))]


class IsolateSandbox(Sandbox):
    """IOI isolate。``--cg`` 打开时用 cgroup 记内存（更准，需要 isolate 配好 cgroup）。"""

    isolated = True
    supports_spawn = True

    def __init__(self, box_id: int = 0, binary: str = "isolate", cgroups: bool = False,
                 trusted_box_id: Optional[int] = None) -> None:
        self.binary = binary
        self.box_id = box_id
        self.cgroups = cgroups
        #: 评测侧 box 的编号（默认 box_id + 500；同机各 worker 的号段不能重叠）
        self.trusted_box_id = box_id + TRUSTED_BOX_OFFSET if trusted_box_id is None else trusted_box_id
        self._base = [binary, "--box-id=%d" % box_id] + (["--cg"] if cgroups else [])
        self._init_box()
        self._meta_dir = Path(tempfile.mkdtemp(prefix="syncoj-isolate-meta-"))
        self._spawned = 0

    def _init_box(self) -> None:
        subprocess.run(self._base + ["--cleanup"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        result = subprocess.run(
            self._base + ["--init"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        if result.returncode != 0:
            raise SandboxError("isolate --init 失败：%s" % (result.stderr or result.stdout).strip()[:500])
        self.box = Path(result.stdout.strip().splitlines()[-1])
        self.workdir = self.box / "box"

    def clean(self, keep: Sequence[str] = ()) -> None:
        """``--cg`` 时整个重建 box：cgroup 从 ``--init`` 起累计 CPU 与内存峰值，不重建的话编译和
        前面测试点用掉的都会算到下一次运行头上（testlib 编译要好几秒，interactor 一起来就超时）。"""
        if self.cgroups and not keep:
            self._init_box()
        else:
            super().clean(keep)

    def _command(self, argv, limits, stdin, stdout, stderr, meta: Path) -> List[str]:
        command = self._base + [
            "--run",
            "--meta=%s" % meta,
            "--time=%.3f" % limits.cpu_seconds,
            "--wall-time=%.3f" % limits.wall_seconds,
            # 手册说是"超时之后再给多久"，实际各版本都拿它与**总用时**比，所以要加上时限
            "--extra-time=%.3f" % (limits.cpu_seconds + limits.cpu_grace),
            "--fsize=%d" % max(1, limits.output_bytes // 1024),
            "--env=PATH=" + ":".join(SANDBOX_PATH),
        ]
        command.append("--processes" if limits.processes is None
                       else "--processes=%d" % max(limits.processes, limits.threads))
        if limits.stack_bytes is not None:
            command.append("--stack=%d" % (limits.stack_bytes // 1024))
        memory_kb = limits.memory_bytes // 1024
        if self.cgroups:
            command.append("--cg-mem=%d" % memory_kb)
        else:
            # 没有 cgroup 时只能限地址空间（给动态库留余量），判 MLE 看峰值常驻集
            command.append("--mem=%d" % (memory_kb + limits.address_slack // 1024))
        command += ["--dir=" + path for path in runtime_dirs(argv[0])]
        for flag, name in (("--stdin", stdin), ("--stdout", stdout), ("--stderr", stderr)):
            if name:
                command.append("%s=%s" % (flag, name))
        return command + ["--", resolve_program(argv[0])] + list(argv[1:])

    def run(self, argv, limits, *, stdin=None, stdout=None, stderr=None) -> RunResult:
        meta_path = self._meta_dir / "meta.txt"
        try:
            meta_path.unlink()
        except FileNotFoundError:
            pass
        command = self._command(argv, limits, stdin, stdout, stderr, meta_path)
        watch = self._watch(limits, stderr)
        # 没重定向的标准流由程序直接继承：stderr 里既有 isolate 自己的话，也有选手程序写的
        # （可以有几 GB、也可以不是 UTF-8），边读边丢，只留开头与末尾
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        output = _StderrDrain(proc.stderr)
        proc.wait()
        output.join()
        try:
            meta = parse_isolate_meta(meta_path.read_text(encoding="utf-8"))
        except OSError:
            detail = output.head.decode("utf-8", "replace").strip()[:500]
            raise SandboxError("isolate 没有写 meta（退出码 %d）：%s" % (proc.returncode, detail))
        return self._result_from_meta(meta, limits, watch.full(), output.tail)

    def _watch(self, limits: Limits, stderr: Optional[str]) -> _OutputWatch:
        # --fsize 以 KB 为单位，向下取整
        return _OutputWatch(self.workdir, max(1, limits.output_bytes // 1024) * 1024, stderr)

    def _result_from_meta(self, meta: Dict[str, str], limits: Limits, output_full: bool = False,
                          stderr_tail: bytes = b"") -> RunResult:
        cpu = float(meta.get("time", "0") or 0)
        wall = float(meta.get("time-wall", "0") or 0)
        memory_kb = int(meta.get("cg-mem") or meta.get("max-rss") or 0)
        exit_code = int(meta["exitcode"]) if "exitcode" in meta else None
        sig = int(meta["exitsig"]) if "exitsig" in meta else None
        status = meta.get("status", "")
        message = meta.get("message", "")
        if status == "XX":
            return RunResult(SE, exit_code, sig, cpu, wall, memory_kb * 1024, message)
        if meta.get("cg-oom-killed"):
            return RunResult(MLE, exit_code, sig, cpu, wall, memory_kb * 1024)
        # 超了时限但自己跑完的，isolate 也报 TO、不写 exitcode；被它杀掉的才有 killed。
        # 超时后因信号结束的（输出写满）同样只报 TO，看不出信号，所以超时时要另看输出文件大小
        finished = "killed" not in meta and sig is None and not exit_code
        verdict, note = _classify(
            killed_by_wall=(status == "TO"), cpu=cpu, limits=limits, memory=memory_kb * 1024,
            exit_code=exit_code, sig=sig, output_full=output_full, finished=finished, stderr_tail=stderr_tail,
        )
        return RunResult(verdict, exit_code, sig, cpu, wall, memory_kb * 1024,
                         note if verdict == MLE else message, finished=finished)

    def peer(self) -> "IsolateSandbox":
        if self.trusted_box_id == self.box_id:
            raise SandboxError("评测侧 box 编号不能与选手 box 相同（%d）" % self.box_id)
        return IsolateSandbox(box_id=self.trusted_box_id, binary=self.binary, cgroups=self.cgroups,
                              trusted_box_id=self.box_id)

    def close(self) -> None:
        subprocess.run(self._base + ["--cleanup"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(str(self._meta_dir), ignore_errors=True)

    def spawn(self, argv, limits, *, stdin=None, stdout=None, stderr=None, stdin_fd=None, stdout_fd=None,
              kill_strays: Optional[bool] = None) -> "Running":
        """起一个程序、不等它结束（交互题两边同时跑）。标准输入 / 输出直接继承给 isolate（不写
        ``--stdin`` / ``--stdout``）；``stderr`` 给了名字就写进 box 里的文件，没给就与 isolate 自己的
        输出一起进管道，由后台线程读空（没人读的话管道写满会把 isolate 卡住）。"""
        self._spawned += 1
        meta_path = self._meta_dir / ("meta-%d.txt" % self._spawned)
        command = self._command(argv, limits, None if stdin_fd is not None else stdin,
                                None if stdout_fd is not None else stdout, stderr, meta_path)
        watch = self._watch(limits, stderr)
        try:
            proc = subprocess.Popen(
                command,
                stdin=stdin_fd if stdin_fd is not None else subprocess.DEVNULL,
                stdout=stdout_fd if stdout_fd is not None else subprocess.DEVNULL,
                stderr=subprocess.PIPE, close_fds=True,
            )
        except OSError as exc:
            raise SandboxError("isolate 起不来：%s" % exc)
        return _IsolateRun(self, proc, limits, meta_path, watch)


class _IsolateRun(Running):
    #: isolate 自己的墙钟之外再等这么久，还不结束就由宿主侧杀掉、记 SE
    HOST_GRACE = 10.0

    def __init__(self, box: "IsolateSandbox", proc, limits: Limits, meta_path: Path,
                 watch: _OutputWatch) -> None:
        self.box = box
        self.proc = proc
        self.limits = limits
        self.meta_path = meta_path
        self._output = watch
        self._stderr = _StderrDrain(proc.stderr)
        self.started = time.monotonic()
        self.forced = False
        self._result: Optional[RunResult] = None
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()

    def _watch(self) -> None:
        try:
            self.proc.wait(timeout=self.limits.wall_seconds + self.HOST_GRACE)
        except subprocess.TimeoutExpired:
            self.forced = True
            self.proc.kill()
            self.proc.wait()
        self.finished_at = time.monotonic()

    def kill(self) -> None:
        # isolate 收到 SIGTERM 会杀掉 box 里的程序再退出；宿主侧兜底见 _watch
        try:
            self.proc.terminate()
        except OSError:
            pass

    def done(self, timeout: float = 0) -> bool:
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def wait(self, timeout: Optional[float] = None) -> RunResult:
        if self._result is not None:
            return self._result
        self._thread.join()
        self._stderr.join(2)
        if self.forced:
            raise SandboxError("isolate 超过墙钟 %.0f 秒仍未结束，被评测机杀掉" % self.HOST_GRACE)
        try:
            meta = parse_isolate_meta(self.meta_path.read_text(encoding="utf-8"))
        except OSError:
            detail = self._stderr.head.decode("utf-8", "replace").strip()[:500]
            raise SandboxError("isolate 没有写 meta（退出码 %s）：%s" % (self.proc.returncode, detail))
        self._result = self.box._result_from_meta(meta, self.limits, self._output.full(), self._stderr.tail)
        return self._result


BACKENDS = ("isolate", "rlimit", "winjob")
LINUX_BACKENDS = ("isolate", "rlimit")


def default_backend(platform: str) -> str:
    return "winjob" if platform == "win32" else "isolate"


def backend_problem(backend: str, platform: str, run_as: Optional[str] = None) -> Optional[str]:
    """这个平台能不能用这个后端；不能时返回给人看的原因。"""
    if platform.startswith("linux"):
        if backend in LINUX_BACKENDS:
            return None
        return "%s 后端只能在 Windows 上用；Linux 上用 isolate（推荐）或 rlimit" % backend
    if platform == "win32":
        if backend != "winjob":
            return "%s 后端只能在 Linux 上用；Windows 上用 winjob" % backend
        if run_as:
            return "winjob 后端不支持 --run-as：请直接以低权限专用账号运行评测机"
        return None
    return "algogauge-judge 只支持 Linux（isolate / rlimit）与 Windows（winjob），当前平台 %s" % platform


def make_sandbox(
    backend: str, *, base: Optional[Path] = None, run_as: Optional[str] = None,
    box_id: int = 0, isolate_binary: str = "isolate", cgroups: bool = False,
    trusted_box_id: Optional[int] = None,
) -> Sandbox:
    if backend == "isolate":
        return IsolateSandbox(box_id=box_id, binary=isolate_binary, cgroups=cgroups, trusted_box_id=trusted_box_id)
    if backend == "rlimit":
        return RlimitSandbox(base=base, run_as=run_as, kill_strays=bool(run_as))
    if backend == "winjob":
        from .sandbox_win import WinJobSandbox

        return WinJobSandbox(base=base, run_as=run_as)
    raise SandboxError("不认识的沙箱后端：%s（%s）" % (backend, " / ".join(BACKENDS)))
