#!/usr/bin/env python3
"""Windows 考试机冒烟：装机 → 注册 → 选手越权尝试 → 升级 → 坏版本回滚 → 卸载。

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

USER = "student"
PASSWORD = "Sm0-" + secrets.token_hex(5)  # 不超过 14 位，否则 net user 会停下来问
ROOT = Path(os.environ.get("ProgramW6432") or r"C:\Program Files") / "SyncOJ" / "agent"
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


def bootstrap(script: Path, *args: str) -> None:
    env = dict(os.environ)
    # 从 pwsh 继承来的会让 Windows PowerShell 5.1 加载错模块
    env.pop("PSMODULEPATH", None)
    done = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)] + list(args),
                          env=env, timeout=900)
    if done.returncode != 0:
        raise SmokeFailed("bootstrap.ps1 退出码 %d" % done.returncode)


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

        log("用装机页那条命令安装（选手账号 %s）" % USER)
        make_user()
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
