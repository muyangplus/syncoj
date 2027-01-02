#!/usr/bin/env python3
"""Windows 考试机冒烟：旧版搬目录 → 装机 → 注册 → 选手越权尝试 → 升级 → 坏版本回滚 → 卸载。

    python scripts/smoke_agent_windows.py        # 管理员；要先 pip install -e server

**只在用完就扔的机器上跑**（CI）：会建一个账号 student，往 Program Files 里装 Agent、注册计划任务。
所以要设了环境变量 CI 才肯跑。

与真机有一处不同：CI 上没有人登录，“登录后才运行”的计划任务起不来，所以装完之后把
「AlgoGauge Agent」改成用 student 的密码运行。其余（权限、SYSTEM 任务、升级、回滚、卸载）都是真的。
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import List

sys.path.insert(0, str(Path(__file__).resolve().parent))

from smoke_systemd245 import (  # noqa: E402
    ADMIN_PASSWORD, Admin, SmokeFailed, _http_ok, build_bundles, expect, free_port, log, wait_for,
)
from smoke_old import REPO_ROOT, old_bundle, old_source, single_installer  # noqa: E402

USER = "student"
PASSWORD = "Sm0-" + secrets.token_hex(5)  # 不超过 14 位，否则 net user 会停下来问
ROOT = Path(os.environ.get("ProgramW6432") or r"C:\Program Files") / "AlgoGauge" / "agent"
OLD_ROOT = ROOT.parent.parent / "SyncOJ" / "agent"
STATE = ROOT / "state"
CURRENT = ROOT / "app" / "current"
TASKS = ("AlgoGauge Agent", "AlgoGauge Agent Enroll", "AlgoGauge Agent Admin")
POWERSHELL = os.environ.get("SystemRoot", r"C:\Windows") + r"\System32\WindowsPowerShell\v1.0\powershell.exe"

#: 以选手身份逐条试；每条都应该失败
ATTACKS = r'''
import json, os, shutil, subprocess, sys
root, victim, out = sys.argv[1:4]
state = os.path.join(root, "state")

def junction(path):
    done = subprocess.run(["cmd", "/d", "/c", "mklink", "/J", path, victim], capture_output=True)
    if done.returncode:
        raise OSError(done.stderr)

def write(path):
    with open(path, "a") as handle:
        handle.write("x")

def replace_dir(path):
    try:
        os.rename(path, path + "-moved")
    except OSError:
        shutil.rmtree(path)
    junction(path)

tries = {
    "读注册密钥": lambda: open(os.path.join(root, "etc", "bootstrap.key")).read(),
    "改 agent.ini": lambda: write(os.path.join(root, "etc", "agent.ini")),
    "改安装器": lambda: write(os.path.join(root, "admin", "install.py")),
    "改启动器": lambda: write(os.path.join(root, "admin", "launch.py")),
    "改自带的 Python": lambda: write(os.path.join(root, "python", "python.exe")),
    "往安装根里建文件": lambda: write(os.path.join(root, "app", "evil")),
    "往程序里塞文件": lambda: write(os.path.join(root, "app", "current", "evil.py")),
    "换掉交接目录": lambda: replace_dir(os.path.join(state, "handoff")),
    "换掉暂存目录": lambda: replace_dir(os.path.join(state, "upgrade")),
    "换掉状态目录": lambda: replace_dir(state),
}
result = {}
for name, attempt in tries.items():
    try:
        attempt()
        result[name] = "成功了"
    except OSError as exc:
        result[name] = "失败"
try:
    write(os.path.join(state, "handoff", "probe"))
    os.unlink(os.path.join(state, "handoff", "probe"))
    result["写交接目录"] = "成功了"
except OSError as exc:
    result["写交接目录"] = "失败：%s" % exc
result["身份"] = os.environ.get("USERNAME")
with open(out, "w", encoding="utf-8") as handle:
    json.dump(result, handle, ensure_ascii=False)
'''


def run(argv: List[str], check: bool = True, **kwargs) -> str:
    done = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kwargs)
    text = done.stdout.decode("utf-8", "replace")
    if check and done.returncode != 0:
        raise SmokeFailed("命令失败（%d）：%s\n%s" % (done.returncode, " ".join(argv).replace(PASSWORD, "***"), text))
    return text


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def current() -> str:
    try:
        return Path(os.readlink(str(CURRENT))).name
    except OSError:
        return ""


def task_exists(name: str) -> bool:
    return subprocess.run(["schtasks", "/query", "/tn", name], capture_output=True).returncode == 0


def bootstrap(script: Path, *args: str, check: bool = True) -> int:
    env = dict(os.environ)
    # 从 pwsh 继承来的会让 Windows PowerShell 5.1 加载错模块
    env.pop("PSMODULEPATH", None)
    done = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)] + list(args),
                          env=env, timeout=900)
    if check and done.returncode != 0:
        raise SmokeFailed("bootstrap.ps1 退出码 %d" % done.returncode)
    return done.returncode


def snapshot(root: Path) -> dict:
    """安装目录里的身份、密钥、数据；程序与日志不算。"""
    return {name: read(root / name) for name in (
        "etc/machine_uuid", "etc/bootstrap.key", "state/credential.json", "state/现场.txt")}


def task_xml(name: str) -> str:
    done = subprocess.run([POWERSHELL, "-NoProfile", "-Command",
                           "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Export-ScheduledTask -TaskName '%s'" % name],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else ""


def check_relocation(work: Path, version: str, url: str, key_dir: Path, base: Path, broken: Path) -> None:
    """真装一台旧版考试机，重跑安装命令（ADR-0027）：起不来退回、断在中间由开机任务退回、最后搬成。"""
    log("从 %s 搬目录" % version)
    old = old_source(work, version) / "agent"
    args = ("-Server", url, "-User", USER)
    bootstrap(old / "packaging" / "bootstrap.ps1", *args, "-BootstrapKey", read(key_dir / "bootstrap.key").strip(),
              "-Bundle", str(old_bundle(work, version, url, key_dir)),
              "-Installer", str(single_installer(old, work / ("install-%s.py" % version))))
    prefix = "SyncOJ" if version == "0.14.0" else "AlgoGauge"
    tasks = [prefix + name for name in (" Agent", " Agent Enroll", " Agent Admin")]
    expect((OLD_ROOT / "state" / "credential.json").is_file() and all(map(task_exists, tasks)), "%s 装好了" % version)
    (OLD_ROOT / "state" / "现场.txt").write_text("留着", encoding="utf-8")
    with open(str(OLD_ROOT / "etc" / "agent.ini"), "a", encoding="utf-8") as handle:
        handle.write("\n# 现场手改的一行\n")
    run(["cmd", "/d", "/c", "mklink", "/J", str(OLD_ROOT / "state" / "link"), os.environ["PUBLIC"]])
    before = snapshot(OLD_ROOT)
    definitions = {name: task_xml(name) for name in tasks}

    script = REPO_ROOT / "agent" / "packaging" / "bootstrap.ps1"
    installer = single_installer(REPO_ROOT / "agent", work / "install-new.py")
    broken_args = args + ("-Installer", str(installer), "-Bundle", str(broken))

    def untouched(why: str) -> None:
        expect(not ROOT.parent.exists(), "%s：新目录没留下东西" % why)
        expect(snapshot(OLD_ROOT) == before, "%s：身份、密钥、数据都在" % why)
        expect({name: task_xml(name) for name in tasks} == definitions, "%s：计划任务原样" % why)
        expect(not task_exists("AlgoGauge Agent Relocate"), "%s：恢复任务删掉了" % why)

    expect(bootstrap(script, *broken_args, check=False) != 0, "新版本起不来：安装命令报错")
    wait_for("退回收尾", lambda: not ROOT.parent.exists(), timeout=30)
    untouched("起不来")

    log("搬到一半断电")
    env = {name: value for name, value in os.environ.items() if name != "PSMODULEPATH"}
    moving = subprocess.Popen([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
                              + list(broken_args), env=env)
    wait_for("正在搬", lambda: CURRENT.exists(), timeout=90)
    run(["taskkill", "/pid", str(moving.pid), "/t", "/f"], check=False)
    moving.wait(timeout=30)
    expect((ROOT / "admin" / "relocation.json").is_file(), "账还在：没有搬完")
    run(["schtasks", "/run", "/tn", "AlgoGauge Agent Relocate"])  # 真机上是开机时运行
    wait_for("开机任务退回旧目录、删掉自己",
             lambda: not ROOT.parent.exists() and not task_exists("AlgoGauge Agent Relocate"), timeout=120)
    untouched("断电")

    bootstrap(script, *args, "-Installer", str(installer), "-Bundle", str(base))
    wait_for("旧目录删干净", lambda: not OLD_ROOT.parent.exists(), timeout=30)
    expect(snapshot(ROOT) == before, "身份、密钥、凭据、数据原样搬过来")
    expect("现场手改的一行" in read(ROOT / "etc" / "agent.ini"), "手改的配置保住了")
    expect(r"SyncOJ\agent" not in read(ROOT / "etc" / "agent.ini"), "配置里没有旧路径")
    expect(not (STATE / "link").exists() and Path(os.environ["PUBLIC"]).is_dir(), "没有跟着联接走")
    expect(all(str(ROOT) in task_xml(name) and str(OLD_ROOT) not in task_xml(name) for name in TASKS),
           "三个计划任务都指着新目录")
    expect(not any(task_exists("SyncOJ" + name[len("AlgoGauge"):]) for name in TASKS), "旧名字的任务没有了")
    acl = run(["icacls", str(ROOT / "etc" / "bootstrap.key")])
    expect(USER not in acl and "Users" not in acl, "密钥仍只有管理员读得到")
    bootstrap(script, "-Uninstall", "-Yes")
    wait_for("卸载干净", lambda: not ROOT.parent.exists() and not any(map(task_exists, TASKS)), timeout=90)


def make_user() -> None:
    run(["net", "user", USER, PASSWORD, "/add"])
    # 性能日志用户组：只为了有“作为批处理作业登录”的权利（见文件开头），不是管理员
    run([POWERSHELL, "-NoProfile", "-Command", "Add-LocalGroupMember -SID S-1-5-32-559 -Member %s" % USER])


def as_student(work: Path, code: str, *args: str) -> None:
    script = work / "as_student.py"
    script.write_text(code, encoding="utf-8")
    line = " ".join('"%s"' % item for item in (ROOT / "python" / "python.exe", script) + args)
    wrapper = work / "as_student.cmd"
    wrapper.write_text("@%s\r\n" % line, encoding="ascii")
    run(["schtasks", "/create", "/tn", "SyncOJ Smoke", "/tr", str(wrapper), "/sc", "once", "/st", "00:00",
         "/ru", USER, "/rp", PASSWORD, "/f"])
    run(["schtasks", "/run", "/tn", "SyncOJ Smoke"])


def check_attacks(work: Path) -> None:
    log("以选手身份试着改程序、读密钥、把 SYSTEM 用的目录换成联接")
    victim = work / "victim"
    victim.mkdir()
    out = Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "smoke-attacks.json"
    as_student(work, ATTACKS, str(ROOT), str(victim), str(out))
    wait_for("选手的尝试跑完", lambda: read(out).endswith("}"), timeout=60)
    result = json.loads(read(out))
    expect(result.pop("身份").lower() == USER, "是以 %s 跑的" % USER)
    expect(result.pop("写交接目录") == "成功了", "选手账号写得了交接目录")
    for name, outcome in result.items():
        expect(outcome == "失败", "选手不能%s" % name)
    run(["schtasks", "/delete", "/tn", "SyncOJ Smoke", "/f"])


def smoke(work: Path) -> None:
    key_dir = work / "key"
    os.environ["ALGOGAUGE_KEY_DIR"] = str(key_dir)
    data = work / "data"
    url = "http://127.0.0.1:%d" % free_port()
    log("初始化并启动服务端")
    run(["algogauge-server", "--data-root", str(data), "init", "--admin-password", ADMIN_PASSWORD])
    server = subprocess.Popen(
        ["algogauge-server", "--data-root", str(data), "serve", "--host", "127.0.0.1",
         "--port", url.rsplit(":", 1)[1], "--public-url", url, "--quiet-access"],
        stdout=open(str(work / "server.log"), "a"), stderr=subprocess.STDOUT,
    )
    try:
        wait_for("服务端起来", lambda: _http_ok(url + "/api/v1/meta"), timeout=60)
        admin = Admin(url + "/api/v1/admin")
        base, upgrade, next_version, broken, broken_version = build_bundles(work, url, key_dir)
        base_version = base.name[len("agent-"):-len(".tar.gz")]
        admin.rollout(admin.upload_release(base, base_version))

        make_user()
        for version in ("0.14.0", "0.16.0"):
            check_relocation(work, version, url, key_dir, base, broken)

        log("用装机页那条命令安装（选手账号 %s）" % USER)
        script = work / "bootstrap.ps1"
        with urllib.request.urlopen(url + "/api/v1/agent/install/bootstrap.ps1", timeout=30) as response:
            script.write_bytes(response.read())
        key = read(key_dir / "bootstrap.key").strip()
        bootstrap(script, "-User", USER, "-BootstrapKey", key)
        expect(current() == base_version, "current 指向 %s" % base_version)
        for name in TASKS:
            expect(task_exists(name), "计划任务「%s」注册好了" % name)
        expect("AlgoGauge Agent" in run(["netsh", "advfirewall", "firewall", "show", "rule", "name=AlgoGauge Agent"], check=False),
               "防火墙放行了（选手桌面不会弹询问框）")
        expect((STATE / "credential.json").is_file(), "装机时就注册上了")
        machine_uuid = read(ROOT / "etc" / "machine_uuid").strip()
        machine = admin.pending_by_uuid(machine_uuid)
        expect(machine is not None, "服务端里能看到这台待配对的机器")

        log("重跑一次安装命令（幂等）")
        bootstrap(script, "-User", USER)
        expect(read(ROOT / "etc" / "bootstrap.key").strip() == key, "没给密钥时保留原有的")

        run(["schtasks", "/change", "/tn", TASKS[0], "/ru", USER, "/rp", PASSWORD])
        run(["schtasks", "/run", "/tn", TASKS[0]])
        agent_log = STATE / "agent.log"
        wait_for("Agent 在跑", lambda: "启动" in read(agent_log), timeout=90)
        desktop = Path(os.environ.get("SystemDrive", "C:") + "\\") / "Users" / USER / "Desktop"
        wait_for("配对码写到选手桌面", lambda: (desktop / "配对码.txt").is_file(), timeout=90)
        check_attacks(work)

        log("删掉凭据，等 SYSTEM 的注册任务自己换回来")
        (STATE / "credential.json").unlink()
        run(["schtasks", "/run", "/tn", TASKS[1]])
        wait_for("重新注册", lambda: (STATE / "credential.json").is_file(), timeout=60)

        log("铺开 %s，等管理任务切换" % next_version)
        admin.rollout(admin.upload_release(upgrade, next_version))
        wait_for("切到 %s" % next_version, lambda: current() == next_version, timeout=240)
        wait_for("以 %s 重启" % next_version,
                 lambda: "算衡 Agent %s 启动" % next_version in read(agent_log), timeout=120)
        wait_for("平稳运行几轮后回滚状态被清掉",
                 lambda: not (ROOT / "app" / "upgrade-state.json").exists(), timeout=300)

        log("铺开一个一启动就崩的版本 %s，等它切回 %s" % (broken_version, next_version))
        admin.rollout(admin.upload_release(broken, broken_version))
        wait_for("切到坏版本", lambda: current() == broken_version, timeout=240)
        wait_for("回滚到 %s" % next_version, lambda: current() == next_version, timeout=300)
        expect(broken_version in read(ROOT / "app" / "rolled-back.json"), "回滚过的版本记下来了")
        expect("故意起不来" in read(STATE / "crash.log"), "起不来的原因留在 crash.log")
        starts = read(agent_log).count("算衡 Agent %s 启动" % next_version)
        wait_for("旧版本重新起来",
                 lambda: read(agent_log).count("算衡 Agent %s 启动" % next_version) > starts
                 or (admin.pending_by_uuid(machine_uuid) or {}).get("seconds_since_seen", 99) < 15, timeout=120)
        time.sleep(70)  # 管理任务每分钟一次：多等一轮，确认没有再切回去
        expect(current() == next_version, "回滚之后没有再切回坏版本")

        log("管理端授权卸载")
        admin.uninstall(int(machine["id"]), machine["hostname"])
        wait_for("安装目录删干净", lambda: not ROOT.exists(), timeout=300)
        wait_for("计划任务都删了", lambda: not any(task_exists(name) for name in TASKS), timeout=60)
        expect(desktop.is_dir(), "选手的家目录还在")

        log("再装一次，用装机页那条命令卸载")
        bootstrap(script, "-User", USER, "-BootstrapKey", key)
        expect(current() == next_version or current() == broken_version, "又装上了（%s）" % current())
        bootstrap(script, "-Uninstall", "-Yes")
        wait_for("安装目录删干净", lambda: not ROOT.exists(), timeout=90)
        wait_for("计划任务都删了", lambda: not any(task_exists(name) for name in TASKS), timeout=30)
        bootstrap(script, "-Uninstall", "-Yes")
        expect(True, "没装过的机器上卸载也成功")
        log("冒烟全部通过")
    finally:
        server.terminate()


def diagnose(work: Path) -> None:
    for path in sorted((ROOT / "log").glob("*.log")) + [STATE / "crash.log", STATE / "agent.log", work / "server.log"]:
        print("\n--- %s ---\n%s" % (path, read(path)[-5000:]), flush=True)
    for path in sorted((OLD_ROOT / "log").glob("*.log")) + [ROOT / "relocate.log"]:
        print("\n--- %s ---\n%s" % (path, read(path)[-5000:]), flush=True)
    print(run(["cmd", "/d", "/c", "dir", "/a", str(OLD_ROOT), str(ROOT / "admin")], check=False))
    for name in TASKS:
        print(run(["schtasks", "/query", "/tn", name, "/v", "/fo", "list"], check=False))
    print(run(["icacls", str(ROOT), "/T", "/C", "/Q"], check=False)[:200])
    for path in (ROOT, ROOT / "app", ROOT / "etc" / "bootstrap.key", STATE, STATE / "handoff"):
        print(run(["icacls", str(path)], check=False))
    print(run(["cmd", "/d", "/c", "dir", "/a", str(ROOT), str(ROOT / "app"), str(STATE)], check=False))


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    if sys.platform != "win32" or not os.environ.get("CI"):
        print("只在 CI 的 Windows 机器上跑：它会建账号、装 Agent", file=sys.stderr)
        return 2
    work = Path(tempfile.mkdtemp(prefix="syncoj-smoke-"))
    try:
        # 选手账号要读得到脚本、写得了结果
        run(["icacls", str(work), "/grant", "*S-1-5-32-545:(OI)(CI)RX"])
        smoke(work)
        return 0
    except (SmokeFailed, subprocess.SubprocessError, OSError) as exc:
        print("\n✗ 冒烟失败：%s" % exc, flush=True)
        diagnose(work)
        return 1
    finally:
        shutil.rmtree(str(work), ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
