"""安装器的 Windows 部分：计划任务代替 systemd，icacls 代替属主。

布局（``constants.WINDOWS_ROOT``，默认 ``%ProgramFiles%\\AlgoGauge\\agent``）::

    python\\   自带的 Python（bootstrap.ps1 放的官方嵌入版，不装进系统）
    admin\\    install.py（管理任务与注册任务以 SYSTEM 跑的都是它）、launch.py
    app\\      releases\\<版本>\\ 与 current 目录链接
    etc\\      agent.ini、machine_uuid、发布公钥、bootstrap.key（只有管理员读得到）
    state\\    凭据、日志、交接目录；只有这里运行账号可写
    log\\      两个 SYSTEM 任务最近一次的输出

三个计划任务对应三个 systemd 单元：Agent 本体（运行账号登录后跑、崩了每分钟补起）、注册
（SYSTEM，没有凭据时每 5 分钟试一次）、管理任务（SYSTEM，每分钟看一眼交接请求与回滚状态，
平常只是 cmd.exe 判断文件在不在）。

**SYSTEM 会进运行账号可写的目录**，而建目录联接（junction）不需要特权。所以 ``state`` 与它
下面 SYSTEM 要用的两个子目录都放一个运行账号删不掉的占位文件：非空目录变不成联接，运行账号
也没有这几个目录本身的删除权，换不掉它们。
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape

from .bundle import current_version
from .constants import (
    ADMIN_SCRIPT_NAME, BOOTSTRAP_KEY_FILENAME, CURRENT_LINK, EXIT_ERROR, EXIT_OK, HANDOFF_DIRNAME,
    HANDOFF_REQUEST, HANDOFF_RESULT, LAUNCHER_NAME, LEGACY_ADMIN_DIR, MAX_HANDOFF_BYTES,
)
from .handoff import (
    MAX_BOOT_ATTEMPTS, UPGRADE_STATE_FILE, _clear_upgrade_state, _load_upgrade_state,
)
from .installer import Installer
from .legacy import HEALTHY_SECONDS, JOURNAL_FILENAME, NOT_COPIED
from .report import InstallError
from .system import _is_root, _write_binary_file, restrict_to_root, run, winplat

LEGACY_WINDOWS_ROOT = LEGACY_ADMIN_DIR.parent

AGENT_TASK = "AlgoGauge Agent"
ENROLL_TASK = "AlgoGauge Agent Enroll"
ADMIN_TASK = "AlgoGauge Agent Admin"
#: 0.15.0 之前的任务名与防火墙规则名（ADR-0025）：重跑安装器或卸载时删掉
LEGACY_TASKS = ("SyncOJ Agent", "SyncOJ Agent Enroll", "SyncOJ Agent Admin")
LEGACY_FIREWALL_RULE = "SyncOJ Agent"

FIREWALL_RULE = "AlgoGauge Agent"

#: 搬目录断在中间时开机运行，做完删掉自己
RELOCATE_TASK = "AlgoGauge Agent Relocate"
TASKS_DIR = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "Tasks"

LAUNCHER_FILENAME = "launch.py"
#: 占位文件：让目录非空，且运行账号删不掉
KEEP_FILENAME = ".syncoj-keep"
#: 启动器在回滚期内每次启动记一行（内容是那次升级的 ``applied_at``）
BOOT_LOG = "boots.log"
MAX_BOOT_LOG_BYTES = 64 * 1024
#: 卸载做完的标记：正在运行的 Python 删不掉自己，由管理任务的最后一步（cmd.exe）收尾
REMOVE_MARKER = ".remove"

SYSTEM_SID = "S-1-5-18"
ADMINISTRATORS_SID = "S-1-5-32-544"

#: 以运行账号身份跑的启动器。只做三件事：回滚期内记一次启动、告诉 Agent 版本切换不归它管、
#: 跑 ``current`` 里的 Agent。pythonw 没有输出，起不来的原因写进状态目录。
LAUNCHER = r'''"""算衡 Agent 启动器（计划任务「AlgoGauge Agent」，由安装器写入）。

launch.py <安装根> <agent.ini> <状态目录>
"""

import json
import os
import runpy
import sys
import time
import traceback


def note_boot(prefix, state_dir):
    log = os.path.join(state_dir, "%(boot_log)s")
    try:
        with open(os.path.join(prefix, "%(upgrade_state)s"), encoding="utf-8") as handle:
            token = repr(json.load(handle)["applied_at"])
    except (OSError, ValueError, KeyError, TypeError):
        try:
            os.unlink(log)
        except OSError:
            pass
        return
    try:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(token + "\n")
    except OSError:
        pass


def main():
    prefix, config, state_dir = sys.argv[1:4]
    note_boot(prefix, state_dir)
    os.environ["ALGOGAUGE_HANDOFF_ONLY"] = "1"
    os.environ["SYNCOJ_HANDOFF_ONLY"] = "1"  # 装进来的可能是 0.17.0 之前的 Agent
    script = os.path.join(prefix, "current", "run_agent.py")
    sys.argv = [script, "--config", config]
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as exc:
        if exc.code in (None, 0) or isinstance(exc.code, int):
            raise
        reason = str(exc.code)
    except BaseException:
        reason = traceback.format_exc()
    with open(os.path.join(state_dir, "crash.log"), "w", encoding="utf-8") as handle:
        handle.write(time.strftime("%%Y-%%m-%%d %%H:%%M:%%S ") + reason + "\n")
    sys.exit(1)


main()
''' % {"boot_log": BOOT_LOG, "upgrade_state": UPGRADE_STATE_FILE}


# --------------------------------------------------------------------------- #
# 计划任务
# --------------------------------------------------------------------------- #


def quote(value: object) -> str:
    """命令行里的一个参数，总是带引号：``&``、括号在 cmd.exe 的引号里没有特殊含义。"""
    text = str(value)
    if '"' in text or "%" in text:
        raise InstallError("路径或账号里不能有引号与百分号：%s" % text)
    # 末尾的反斜杠会转义收尾的引号
    return '"%s"' % (text + "\\" if text.endswith("\\") else text)


def _every(minutes: int) -> str:
    # 不写 Duration 就是一直重复
    return (
        "<TimeTrigger><Repetition><Interval>PT%dM</Interval></Repetition>"
        "<StartBoundary>2020-01-01T00:00:00</StartBoundary><Enabled>true</Enabled></TimeTrigger>" % minutes
    )


def render_task(
    description: str, triggers: str, principal: str, actions: "List[Tuple[str, str]]",
    time_limit: str,
) -> str:
    """一份计划任务定义。用 XML 而不是 ``schtasks`` 的参数：那些参数表达不了
    “只在登录时运行 + 每分钟补起 + 用电池也跑 + 不限时长”，命令还限 261 个字符。"""
    execs = "".join(
        "<Exec><Command>%s</Command><Arguments>%s</Arguments></Exec>" % (escape(command), escape(arguments))
        for command, arguments in actions
    )
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        "<RegistrationInfo><Description>%s</Description></RegistrationInfo>"
        "<Triggers>%s</Triggers>"
        '<Principals><Principal id="Author">%s</Principal></Principals>'
        "<Settings>"
        "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>"
        "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>"
        "<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>"
        "<Hidden>true</Hidden>"
        "<ExecutionTimeLimit>%s</ExecutionTimeLimit>"
        "</Settings>"
        '<Actions Context="Author">%s</Actions>'
        "</Task>\n"
    ) % (escape(description), triggers, principal, time_limit, execs)


_SYSTEM_PRINCIPAL = "<UserId>%s</UserId><RunLevel>HighestAvailable</RunLevel>" % SYSTEM_SID


def _read_plain_file(path: Path, limit: int) -> Optional[bytes]:
    """读运行账号可写目录里的一个普通文件；不存在返回 ``None``，链接与超长的拒绝。"""
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise InstallError("读不了 %s：%s" % (path.name, exc))
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_reparse_tag", 0):
        raise InstallError("%s 不是普通文件" % path.name)
    if info.st_size > limit:
        raise InstallError("%s 太大（%d 字节）" % (path.name, info.st_size))
    try:
        with open(str(path), "rb") as handle:
            if os.fstat(handle.fileno()).st_ino != info.st_ino:
                raise InstallError("%s 在读取时被换掉了" % path.name)
            data = handle.read(limit + 1)
    except OSError as exc:
        raise InstallError("读不了 %s：%s" % (path.name, exc))
    if len(data) > limit:
        raise InstallError("%s 太大" % path.name)
    return data


class WindowsInstaller(Installer):
    """与 Linux 同一套流程，只换掉和操作系统打交道的步骤。"""

    # ---------------------------------------------------------------- #
    # 路径与命令行
    # ---------------------------------------------------------------- #

    @property
    def root(self) -> Path:
        return self.admin_dir.parent

    @property
    def log_dir(self) -> Path:
        return self.root / "log"

    @property
    def _python(self) -> str:
        return self.options.python or sys.executable

    def _layout_args(self) -> List[str]:
        args = [
            "--prefix", str(self.prefix),
            "--config-dir", str(self.config_dir),
            "--state-dir", str(self.state_dir),
            "--admin-dir", str(self.admin_dir),
            "--user", self.run_user,
            "--python", self._python,
            "--skip-user", "--skip-python-check",
        ]
        if self.options.public_key:
            args += ["--public-key", str(Path(self.options.public_key))]
        return args

    def _admin_command(self, *args: str) -> str:
        """SYSTEM 任务里跑安装器的命令行。``-X utf8``：输出重定向到文件时不用本地代码页。"""
        return " ".join(
            [quote(self._python), "-X utf8 -E -s", quote(self.admin_dir / ADMIN_SCRIPT_NAME)]
            + [arg if arg.startswith("--") else quote(arg) for arg in args]
        )

    # ---------------------------------------------------------------- #
    # 前置检查、账号、目录
    # ---------------------------------------------------------------- #

    def preflight(self) -> None:
        if not self.report.dry_run and not self.options.skip_user and not _is_root():
            raise InstallError("需要管理员权限：右键「以管理员身份运行」PowerShell 后重试，或加 --dry-run 预览。")
        for value in (self.admin_dir, self.prefix, self.config_dir, self.state_dir, self.run_user, self._python):
            quote(value)
        name = self.run_user.split("\\")[-1]
        if name.upper() == "SYSTEM" or name.endswith("$"):
            raise InstallError("不能让 Agent 以 %s 运行，请用 --user 指定考试机上选手登录的账号" % self.run_user)
        super().preflight()

    def ensure_user(self) -> None:
        if self.options.skip_user:
            self.report.skip("跳过账号检查（--skip-user）")
        elif winplat().account_sid(self.run_user) is None:
            raise InstallError("账号 %s 不存在：先建好选手登录用的账号，或用 --user 指定另一个" % self.run_user)
        else:
            self.report.skip("账号 %s 存在" % self.run_user)

    def _user_sid(self) -> str:
        sid = winplat().account_sid(self.run_user)
        if sid is None:
            raise InstallError("账号 %s 不存在" % self.run_user)
        return sid

    def _icacls(self, path: Path, *args: str) -> None:
        code = run(["icacls", str(path)] + list(args), check=False)
        if code != 0:
            # 不能只警告：权限没设上，要么 Agent 写不了状态，要么选手能换掉 SYSTEM 用的目录
            raise InstallError("设置 %s 的权限失败（icacls 退出码 %d）" % (path, code))

    def _guard_dir(self, path: Path, sid: str) -> None:
        """运行账号在里面随便读写，但删不掉、换不掉这个目录本身（见模块说明）。"""
        path.mkdir(parents=True, exist_ok=True)
        if winplat().is_link(path):
            raise InstallError("%s 是一个指向别处的链接，拒绝使用：删掉它再重跑" % path)
        keep = path / KEEP_FILENAME
        if not keep.exists():
            keep.touch()
        self._icacls(keep, "/inheritance:r", "/grant:r", "*%s:F" % SYSTEM_SID,
                     "*%s:F" % ADMINISTRATORS_SID, "*%s:R" % sid)
        # 先清掉上一次的授权（可能是另一个运行账号的），再一条条加
        self._icacls(path, "/reset")
        self._icacls(path, "/inheritance:r", "/grant:r", "*%s:(OI)(CI)F" % SYSTEM_SID,
                     "*%s:(OI)(CI)F" % ADMINISTRATORS_SID, "*%s:(RX,W)" % sid)
        # 里面的东西可改可删（M 含删除自己）；目录本身只有上面那条，不含删除
        self._icacls(path, "/grant", "*%s:(OI)(CI)(IO)M" % sid)

    def _give_state_dir(self) -> None:
        if self.report.dry_run:
            self.report.plan("把 %s 授权给 %s" % (self.state_dir, self.run_user))
            return
        try:
            (self.root / REMOVE_MARKER).unlink()
        except OSError:
            pass
        sid = self._user_sid()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        if getattr(self, "_handoff_in_progress", False):
            return  # 升级不换账号、不换目录：权限装机时已经设好
        for path in (self.state_dir, self.state_dir / HANDOFF_DIRNAME, self.state_dir / "upgrade"):
            self._guard_dir(path, sid)
        self.report.action("已把 %s 授权给 %s" % (self.state_dir, self.run_user))

    # ---------------------------------------------------------------- #
    # 计划任务
    # ---------------------------------------------------------------- #

    def _register_task(self, name: str, xml: str) -> None:
        path = self.admin_dir / (".task-%d.xml" % os.getpid())
        try:
            path.write_bytes(xml.encode("utf-16"))
            run(["schtasks", "/create", "/tn", name, "/xml", str(path), "/f"])
        finally:
            try:
                path.unlink()
            except OSError:
                pass
        self.report.action("已注册计划任务「%s」" % name)

    def _task_exists(self, name: str) -> bool:
        return run(["schtasks", "/query", "/tn", name], check=False) == 0

    def _delete_task(self, name: str) -> None:
        run(["schtasks", "/end", "/tn", name], check=False)
        run(["schtasks", "/delete", "/tn", name, "/f"], check=False)

    def _skip_tasks(self) -> bool:
        if self.options.skip_service:
            self.report.skip("跳过计划任务（--skip-service）")
            return True
        if getattr(self, "_handoff_in_progress", False):
            # 正在执行升级的就是其中一个任务；升级包里没有安装器，任务定义也不会变
            self.report.skip("升级不改计划任务")
            return True
        return False

    def agent_task_xml(self, sid: str) -> str:
        pythonw = Path(self._python).with_name("pythonw.exe")
        arguments = " ".join(
            ["-E -s"] + [quote(item) for item in (
                self.admin_dir / LAUNCHER_FILENAME, self.prefix, self.config_path, self.state_dir)]
        )
        return render_task(
            "算衡 Agent：回收代码、接收下发文件",
            "<LogonTrigger><Enabled>true</Enabled><UserId>%s</UserId></LogonTrigger>%s" % (sid, _every(1)),
            "<UserId>%s</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>" % sid,
            [(str(pythonw), arguments)],
            "PT0S",
        )

    def _provision_args(self) -> List[str]:
        return ["--provision", "--config", str(self.config_path), "--chown-to", self.run_user]

    def enroll_task_xml(self) -> str:
        return render_task(
            "算衡 Agent：没有凭据时用统一密钥注册本机",
            "<BootTrigger><Enabled>true</Enabled></BootTrigger>%s" % _every(5),
            _SYSTEM_PRINCIPAL,
            [self._cmd("if not exist %s %s > %s 2>&1" % (
                quote(self.state_dir / "credential.json"), self._admin_command(*self._provision_args()),
                quote(self.log_dir / "enroll.log")))],
            "PT10M",
        )

    def admin_task_xml(self) -> str:
        request = quote(self.state_dir / HANDOFF_DIRNAME / HANDOFF_REQUEST)
        guard = "%s > %s 2>&1" % (
            self._admin_command("--boot-guard", *self._layout_args()), quote(self.log_dir / "guard.log"))
        marker = quote(self.root / REMOVE_MARKER)
        return render_task(
            "算衡 Agent：以 SYSTEM 处理升级、回滚与卸载",
            _every(1),
            _SYSTEM_PRINCIPAL,
            [
                self._cmd("if exist %s %s > %s 2>&1" % (
                    request, self._admin_command("--admin-handoff", *self._layout_args()),
                    quote(self.log_dir / "admin.log"))),
                self._cmd("if exist %s %s" % (quote(self.prefix / UPGRADE_STATE_FILE), guard)),
                # 切换版本断在“删掉旧链接”与“改名”之间（断电）：由守卫接着做完
                self._cmd("if not exist %s if exist %s %s" % (
                    quote(self.prefix / CURRENT_LINK), quote(self.prefix / (CURRENT_LINK + ".tmp")), guard)),
                self._cmd("if exist %s (%s)" % (marker, " & ".join(self.cleanup_commands()))),
            ],
            "PT30M",
        )

    def cleanup_commands(self) -> List[str]:
        """卸载的收尾（cmd.exe）：删掉 Python 自己那一份与空目录，最后删管理任务自己。

        ``state`` 不在里面：该删的话前面已经删了，``--keep-state`` 时它要留下。
        """
        python = Path(self._python).parent
        last = [
            "del /q %s" % quote(self.root / REMOVE_MARKER),
            "rmdir %s" % quote(self.root),
            # 上一级只在空了时删得掉（同一台机器上可能还装着别的算衡组件）
            "rmdir %s" % quote(self.root.parent),
            "schtasks /delete /tn %s /f" % quote(ADMIN_TASK),
        ]
        # Python 还没退出、没删干净时留着标记与任务，下一分钟再来
        return [
            "rmdir /s /q %s" % quote(path)
            for path in (python, self.log_dir, self.admin_dir)
            if self.root in path.parents
        ] + ["if not exist %s (%s)" % (quote(python), " & ".join(last))]

    @staticmethod
    def _cmd(script: str) -> "Tuple[str, str]":
        return r"%SystemRoot%\System32\cmd.exe", "/d /c " + script

    def install_unit(self, agent_version: str) -> None:
        self.report.section("计划任务")
        if self._skip_tasks():
            return
        if self.report.dry_run:
            self.report.plan("注册计划任务「%s」（%s 登录后运行）" % (AGENT_TASK, self.run_user))
            return
        self._install_admin_script()
        _write_binary_file(self.admin_dir / LAUNCHER_FILENAME, LAUNCHER.encode("utf-8"), 0o644)
        self._allow_firewall()
        self._register_task(AGENT_TASK, self.agent_task_xml(self._user_sid()))

    def install_autostart(self) -> None:
        pass  # Agent 本来就跑在选手的桌面会话里

    def _allow_firewall(self, python: Optional[Path] = None) -> None:
        """放行 Agent 收服务端的 UDP 通告（§11）。没有这条规则，Windows 会在选手桌面上弹
        防火墙询问框 —— 考试中途弹出来，谁点什么都不对。"""
        self._drop_firewall()
        code = run(["netsh", "advfirewall", "firewall", "add", "rule", "name=" + FIREWALL_RULE, "dir=in",
                    "action=allow", "protocol=UDP", "program=%s" % (python or Path(self._python)).with_name("pythonw.exe")],
                   check=False)
        if code != 0:
            self.report.warn("没能放行防火墙：服务端换地址时机器要多等一会儿才能找到它")

    @staticmethod
    def _drop_firewall() -> None:
        for name in (FIREWALL_RULE, LEGACY_FIREWALL_RULE):
            run(["netsh", "advfirewall", "firewall", "delete", "rule", "name=" + name], check=False)

    def install_enroll_unit(self, has_bootstrap_key: bool) -> None:
        self.report.section("注册")
        if self._skip_tasks():
            return
        if self.report.dry_run:
            self.report.plan("注册计划任务「%s」并注册本机" % ENROLL_TASK)
            return
        if not has_bootstrap_key:
            self._delete_task(ENROLL_TASK)
            self.report.skip("没有统一密钥，不能注册")
            self.report.note("拿到密钥后加 --bootstrap-key <密钥> 重跑安装器")
            return
        self._register_task(ENROLL_TASK, self.enroll_task_xml())
        if (self.state_dir / "credential.json").exists():
            self.report.skip("本机已有凭据")
            return
        completed = subprocess.run(
            [self._python, "-X", "utf8", "-E", "-s", str(self.admin_dir / ADMIN_SCRIPT_NAME)] + self._provision_args(),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        output = completed.stdout.decode("utf-8", "replace").strip()
        if completed.returncode == 0:
            self.report.action(output or "本机已注册")
        else:
            self.report.warn("本机还没注册上，每 5 分钟会自动再试：\n%s" % output)

    def install_admin_unit(self) -> None:
        self.report.section("管理任务")
        if self._skip_tasks():
            return
        if self.report.dry_run:
            self.report.plan("注册计划任务「%s」（SYSTEM）" % ADMIN_TASK)
            return
        self._register_task(ADMIN_TASK, self.admin_task_xml())

    def _stop_agent(self) -> None:
        for name in (AGENT_TASK, LEGACY_TASKS[0]):
            run(["schtasks", "/end", "/tn", name], check=False)
        time.sleep(2)  # 等进程真正退出、松开打开的文件

    def _stop_service_for_replace(self) -> None:
        self._stop_agent()

    def retire_legacy_service(self) -> None:
        """删掉旧名字的任务（ADR-0025）：新任务都注册好了才走到这里。"""
        if self.options.skip_service or getattr(self, "_handoff_in_progress", False):
            return
        old = [name for name in LEGACY_TASKS if self._task_exists(name)]
        if not old:
            return
        self.report.section("旧名字的计划任务")
        for name in old:
            if self.report.dry_run:
                self.report.plan("删除计划任务「%s」" % name)
                continue
            self._delete_task(name)
            self.report.action("已删除计划任务「%s」" % name)
        if not self.report.dry_run:
            self._service_stale = True

    def start_service(self) -> None:
        if self.options.skip_service or self.report.dry_run:
            return
        self.report.section("启动 Agent")
        if self._service_stale or getattr(self, "_handoff_in_progress", False):
            self._stop_agent()
        # 已经在跑时，再触发一次会被忽略
        if run(["schtasks", "/run", "/tn", AGENT_TASK], check=False) == 0:
            self.report.action("已触发「%s」；%s 没登录的话，登录后自动运行" % (AGENT_TASK, self.run_user))
        else:
            self.report.warn("触发「%s」失败：%s 登录后会自动运行" % (AGENT_TASK, self.run_user))

    def _status_hints(self) -> List[str]:
        return ['查看状态: schtasks /query /tn "%s"' % AGENT_TASK,
                "查看日志: %s" % (self.state_dir / "agent.log")]

    # ---------------------------------------------------------------- #
    # 管理任务：交接请求、启动守卫
    # ---------------------------------------------------------------- #

    def admin_handoff(self) -> int:
        directory = self.state_dir / HANDOFF_DIRNAME
        request = directory / HANDOFF_REQUEST
        if winplat().is_link(directory):
            raise InstallError("交接目录被换成了链接，拒绝处理")
        problem = None
        raw = None
        try:
            raw = _read_plain_file(request, MAX_HANDOFF_BYTES)
        except InstallError as exc:
            problem = exc
        if raw is None and problem is None:
            self.report.skip("没有待处理的请求")
            return EXIT_OK
        try:
            os.unlink(str(request))
        except OSError:
            try:
                os.rmdir(str(request))
            except OSError:
                pass
        if problem is not None:
            self._reply("?", False, str(problem))
            raise problem
        return self._process_request(raw or b"", self._reply)

    def _reply(self, kind: str, ok: bool, message: str) -> None:
        """写回执。临时名随机、必须新建；改名替换的是目录项本身，不会顺着链接写到别处。"""
        directory = self.state_dir / HANDOFF_DIRNAME
        payload = {"kind": kind, "ok": bool(ok), "message": str(message)[:500], "at": int(time.time())}
        tmp = directory / (".result-%s.tmp" % secrets.token_hex(8))
        try:
            with open(str(tmp), "x", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            os.replace(str(tmp), str(directory / HANDOFF_RESULT))
        except OSError:  # 回执写不进去不影响主流程
            try:
                tmp.unlink()
            except OSError:
                pass

    def _copy_staged_bundle(self, version: str, target: Path, size: int) -> str:
        directory = self.state_dir / "upgrade"
        if winplat().is_link(directory):
            raise InstallError("暂存目录被换成了链接，拒绝切换")
        data = _read_plain_file(directory / ("%s.tar.gz" % version), size)
        if data is None:
            raise InstallError("找不到暂存的包 %s" % version)
        if len(data) != size:
            raise InstallError("暂存的包大小不符（%d ≠ %d）" % (len(data), size))
        with open(str(target), "xb") as handle:
            handle.write(data)
        return hashlib.sha256(data).hexdigest()

    def boot_guard(self) -> int:
        """每分钟看一眼：新版本启动次数超过上限就切回上一版，并让 Agent 以旧版本重新起来。

        启动次数由启动器记在状态目录里（它以运行账号跑，写不了安装根）。伪造它只能让**自己
        这台**退回上一版，和运行账号反复结束 Agent 进程的效果一样。
        """
        link = self.prefix / CURRENT_LINK
        tmp_link = self.prefix / (CURRENT_LINK + ".tmp")
        if not link.is_symlink() and tmp_link.is_symlink():
            os.replace(str(tmp_link), str(link))
            self.report.action("接着做完上次断掉的版本切换")
        state = _load_upgrade_state(self.prefix)
        if state is None:
            return EXIT_OK
        if state.get("version") != current_version(self.prefix):
            _clear_upgrade_state(self.prefix)
            return EXIT_OK
        try:
            raw = _read_plain_file(self.state_dir / BOOT_LOG, MAX_BOOT_LOG_BYTES) or b""
        except InstallError:
            return EXIT_OK
        boots = raw.decode("utf-8", "replace").splitlines().count(repr(state.get("applied_at")))
        if boots > MAX_BOOT_ATTEMPTS and self._roll_back(state, boots):
            self._stop_agent()
            run(["schtasks", "/run", "/tn", AGENT_TASK], check=False)
        return EXIT_OK

    # ---------------------------------------------------------------- #
    # 从旧名字的目录搬过来（流程在 legacy.py）
    # ---------------------------------------------------------------- #

    @property
    def _task_names(self) -> "Tuple[str, ...]":
        return (AGENT_TASK, ENROLL_TASK, ADMIN_TASK) + LEGACY_TASKS

    def _use_legacy_runtime(self) -> None:
        # 现在跑着的 Python 在新目录里，bootstrap.ps1 随后会把它删掉
        self.options.python = str(LEGACY_WINDOWS_ROOT / "python" / "python.exe")

    def _retire_legacy_runtime(self, dirs: "Dict[str, List[str]]") -> None:
        root = next(Path(old).parent for old, _new in dirs.values())
        for name in ("python", "log"):
            self._delete_or_warn(root / name)
        for folder in (root, root.parent):
            try:
                folder.rmdir()
            except OSError:
                return  # 上一级里可能还有评测机以外的东西；没删干净的前面已经说过

    def _tracked_files(self) -> List[Path]:
        return [self.config_dir / path.name for path in self._managed_files(self.config_dir)]

    def _service_texts(self) -> List[bytes]:
        found = []
        for name in self._task_names:
            try:
                found.append((TASKS_DIR / name).read_bytes().decode("utf-16").encode("utf-8"))
            except (OSError, UnicodeError):
                continue
        return found

    def _service_snapshot(self, backup: Path) -> "Dict[str, Any]":
        """计划任务的定义原样存一份（系统自己存的那个 XML 文件，不经 schtasks 的代码页）。"""
        tasks = {}
        for index, name in enumerate(self._task_names):
            if not self._task_exists(name):
                continue
            saved = backup / ("task-%d.xml" % index)
            shutil.copyfile(str(TASKS_DIR / name), str(saved))
            tasks[name] = str(saved)
        return {"tasks": tasks, "python": str(LEGACY_WINDOWS_ROOT / "python" / "python.exe")}

    def _service_manager_gone(self) -> bool:
        return False

    def _stop_for_move(self) -> None:
        for name in self._task_names:
            run(["schtasks", "/end", "/tn", name], check=False)
        time.sleep(2)  # 等进程真正退出、松开打开的文件

    def _drop_services(self) -> None:
        pass  # 见 _restore_services：同名的直接覆盖

    def _restore_services(self, snapshot: "Dict[str, Any]") -> None:
        for name in self._task_names:
            saved = snapshot["tasks"].get(name)
            if saved is None:
                self._delete_task(name)
            else:
                run(["schtasks", "/create", "/tn", name, "/xml", saved, "/f"])
        self._allow_firewall(Path(snapshot["python"]))
        for name in (AGENT_TASK, LEGACY_TASKS[0]):
            if name in snapshot["tasks"]:
                run(["schtasks", "/run", "/tn", name], check=False)

    def _arm_recovery(self) -> None:
        journal = quote(self.admin_dir / JOURNAL_FILENAME)
        self._register_task(RELOCATE_TASK, render_task(
            "算衡 Agent：接着处理断在中间的目录搬迁",
            "<BootTrigger><Enabled>true</Enabled></BootTrigger>",
            _SYSTEM_PRINCIPAL,
            [
                self._cmd("if exist %s %s > %s 2>&1" % (
                    journal, self._admin_command("--recover-relocation", *self._layout_args()),
                    quote(self.root / "relocate.log"))),
                # 退回旧目录之后，新目录里只剩正在跑的那份 Python：由 cmd.exe 收尾
                self._cmd("if not exist %s (if not exist %s (rmdir /s /q %s & rmdir %s)) & "
                          "if not exist %s schtasks /delete /tn %s /f" % (
                              journal, quote(self.admin_dir / ADMIN_SCRIPT_NAME), quote(self.root),
                              quote(self.root.parent), journal, quote(RELOCATE_TASK))),
            ],
            "PT30M",
        ))

    def _disarm_recovery(self) -> None:
        if getattr(self.options, "recover_relocation", False):
            return  # 正由它执行，第二步会删掉它自己
        if self._task_exists(RELOCATE_TASK):
            self._delete_task(RELOCATE_TASK)
        try:
            (self.root / "relocate.log").unlink()
        except OSError:
            pass

    def _lock_down(self, folder: Path) -> None:
        self._icacls(folder, "/inheritance:r", "/grant:r", "*%s:(OI)(CI)F" % SYSTEM_SID,
                     "*%s:(OI)(CI)F" % ADMINISTRATORS_SID)

    @staticmethod
    def _copy_access(name: str, target: Path, info: os.stat_result) -> None:
        del info
        if name.startswith(BOOTSTRAP_KEY_FILENAME):
            restrict_to_root(target)

    def _copy_untrusted(self, source: Path, target: Path) -> List[str]:
        """复制运行账号可写的目录。它随时能把子目录换成联接，所以每个文件打开之后
        再问系统一遍“这个句柄到底是哪个文件”，不在状态目录里的不要。"""
        skipped: List[str] = []
        platform = winplat()
        if platform.is_link(source):
            raise InstallError("%s 是一个指向别处的链接，拒绝使用" % source)
        base = os.path.normcase(os.path.realpath(str(source)))

        def walk(folder: Path, relative: str) -> None:
            for entry in sorted(os.scandir(str(folder)), key=lambda item: item.name):
                where = os.path.join(relative, entry.name)
                path = Path(entry.path)
                if platform.is_link(path):
                    skipped.append(where)
                elif entry.is_dir(follow_symlinks=False):
                    (target / where).mkdir(exist_ok=True)
                    walk(path, where)
                elif where not in NOT_COPIED:
                    with open(entry.path, "rb") as reader:
                        final = platform.final_path(reader.fileno())
                        if os.fstat(reader.fileno()).st_nlink > 1 or \
                                not os.path.normcase(final).startswith(base + os.sep):
                            skipped.append(where)
                            continue
                        with open(str(target / where), "wb") as writer:
                            shutil.copyfileobj(reader, writer)

        walk(source, "")
        return skipped

    def _copy_state(self, source: Path) -> None:
        super()._copy_state(source)
        self._log_size = self._agent_log_size()

    def _agent_log_size(self) -> int:
        try:
            return (self.state_dir / "agent.log").stat().st_size
        except OSError:
            return 0

    def repoint_dropins(self) -> None:
        pass

    def _agent_healthy(self) -> bool:
        """选手登录着：看新日志有没有写、启动器有没有记崩溃。没登录：任务起不来，只验程序跑得动。"""
        before = getattr(self, "_log_size", 0)
        crash = self.state_dir / "crash.log"
        for _attempt in range(20):
            if crash.exists():
                return False
            if self._agent_log_size() != before:
                time.sleep(HEALTHY_SECONDS)
                return not crash.exists()
            time.sleep(1)
        script = self.prefix / CURRENT_LINK / LAUNCHER_NAME
        return self.config_path.is_file() and run(
            [self._python, "-X", "utf8", "-E", "-s", str(script), "--help"], check=False) == 0

    # ---------------------------------------------------------------- #
    # 卸载
    # ---------------------------------------------------------------- #

    def uninstall(self) -> int:
        winplat()  # 先载入：下面会删掉它所在的安装器
        code = super().uninstall()
        if self.report.dry_run or code != EXIT_OK or not self.root.is_dir():
            return code
        if self.root not in Path(self._python).parents:
            return code  # 不是用自带的 Python 跑的：没有要收尾的
        try:
            (self.root / REMOVE_MARKER).touch()
        except OSError as exc:
            self.report.warn("没能登记收尾：%s；请手工删除 %s" % (exc, self.root))
            return EXIT_ERROR
        self.report.note("自带的 Python 会在一分钟内删掉")
        return code

    def _uninstall_units(self) -> "Tuple[bool, bool]":
        self.report.section("停止并删除计划任务")
        removed = False
        for name in (AGENT_TASK, ENROLL_TASK) + LEGACY_TASKS:
            if not self._task_exists(name):
                if name in LEGACY_TASKS:
                    continue
                self.report.skip("计划任务不存在，跳过：%s" % name)
                continue
            removed = True
            if self.report.dry_run:
                self.report.plan("删除计划任务「%s」" % name)
                continue
            self._delete_task(name)
            self.report.action("已删除计划任务「%s」" % name)
        # 管理任务不在这里删：多半正由它执行，收尾也靠它（见 cleanup_commands）
        if removed and not self.report.dry_run:
            self._drop_firewall()
            time.sleep(2)
        return removed, False

    def _uninstall_remote_helper(self) -> "Tuple[bool, bool]":
        return False, False  # sudoers 那套只在 Linux 上有

    def _remove_user(self, created_user: Optional[str] = None) -> "Tuple[bool, bool]":
        return False, False  # Windows 上从不建账号，也就从不删

    @staticmethod
    def _delete_tree(path: Path) -> None:
        """删整棵树；去掉只读位，文件还被占用（杀毒扫描、进程刚退出）就等一等再来。"""

        def make_writable(function, name, _info):  # type: ignore[no-untyped-def]
            os.chmod(name, stat.S_IWRITE)
            function(name)

        for attempt in range(5):
            try:
                shutil.rmtree(str(path), onerror=make_writable)
                return
            except OSError:
                if attempt == 4:
                    raise
                time.sleep(2)
