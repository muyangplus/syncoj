#!/usr/bin/env python3
"""Windows 评测机冒烟：install.ps1 → 环境管理装 g++ / JDK / Kotlin → 自检 → 换 Python 重装 → 卸载。

    python scripts/smoke_judge_windows.py        # 管理员；要先 pip install -e server

**只在用完就扔的机器上跑**（CI）：会把系统 PATH 改成只剩 Windows 自带的目录、把 py.exe 改名、抹掉预装的
Python 3.13 的安装登记，好造出一台什么都没装的评测机，并且会装一份 Python。所以要设了环境变量 CI 才肯跑。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Callable, List
from urllib.parse import quote

PASSWORD = "smoke-admin-password"
NAME = "冒烟评测机"
INSTALL_DIR = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "SyncOJ" / "judge"
SYSTEM_ROOT = os.environ.get("SystemRoot", r"C:\Windows")
BARE_PATH = os.pathsep.join([
    SYSTEM_ROOT + r"\System32", SYSTEM_ROOT, SYSTEM_ROOT + r"\System32\Wbem",
    SYSTEM_ROOT + r"\System32\WindowsPowerShell\v1.0",
])


class SmokeFailed(RuntimeError):
    pass


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeFailed(message)
    print("    ✓ %s" % message, flush=True)


def wait_for(what: str, probe: Callable[[], bool], timeout: float) -> None:
    began = time.monotonic()
    while time.monotonic() - began < timeout:
        if probe():
            print("    ✓ %s（%.0f 秒）" % (what, time.monotonic() - began), flush=True)
            return
        time.sleep(2)
    raise SmokeFailed("等了 %.0f 秒还没等到：%s" % (timeout, what))


class Admin:
    def __init__(self, base: str) -> None:
        self.base = base + "/api/v1/admin"
        self.token = ""
        self.token = self.call("POST", "/login", {"username": "admin", "password": PASSWORD})["token"]

    def call(self, method: str, path: str, body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if self.token:
            request.add_header("Authorization", "Bearer " + self.token)
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))

    def worker(self) -> dict:
        rows = [row for row in self.call("GET", "/judge-workers?limit=100")["items"] if row["name"] == NAME]
        return rows[0] if rows else {}

    def environment(self, action: str, *components: str) -> None:
        self.call("POST", "/judge-workers/%d/environment" % self.worker()["id"],
                  {"action": action, "components": list(components)})

    def settled(self) -> bool:
        row = self.worker()
        return bool(row.get("online")) and row["desired"] == "run" and row["environment"]["setup"] != "running"


def http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return response.status == 200
    except OSError:
        return False


def bare_machine() -> None:
    import winreg

    key = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key, 0, winreg.KEY_SET_VALUE) as handle:
        winreg.SetValueEx(handle, "Path", 0, winreg.REG_EXPAND_SZ, BARE_PATH)
    launcher = Path(SYSTEM_ROOT) / "py.exe"
    if launcher.exists():
        launcher.rename(launcher.with_name("py-hidden.exe"))
    # runner 镜像预装了更新的 3.13.x，安装包拒绝降级（1603）；镜像里那份又用 msiexec 卸不干净，
    # 所以只抹掉 Windows Installer 的登记
    for code in installed_products("Python 3.13."):
        for parent in (r"HKLM\SOFTWARE\Classes\Installer\Products",
                       r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Installer\UserData\S-1-5-18\Products"):
            subprocess.run(["reg.exe", "delete", parent + "\\" + code, "/f"], check=False, stdout=subprocess.DEVNULL)
    expect(not installed_products("Python 3.13."), "预装的 Python 3.13 不再登记")


def installed_products(prefix: str) -> List[str]:
    """按产品名找 Windows Installer 登记的产品（键名是压缩过的产品代码）。"""
    import winreg

    found = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Classes\Installer\Products") as root:
        for index in range(winreg.QueryInfoKey(root)[0]):
            code = winreg.EnumKey(root, index)
            try:
                with winreg.OpenKey(root, code) as handle:
                    name = str(winreg.QueryValueEx(handle, "ProductName")[0])
            except OSError:
                continue
            if name.startswith(prefix):
                found.append(code)
    return found


def python_setup_logs() -> None:
    """Python 安装包失败时：本机登记了哪些 Python，以及日志里出错的那几行。"""
    listing = subprocess.run(
        ["reg.exe", "query", r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", "/s", "/f", "Python", "/d"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print(listing.stdout.decode("utf-8", errors="replace")[-6000:])
    for path in sorted((Path(SYSTEM_ROOT) / "Temp").glob("syncoj-python-*/*.log")):
        raw = path.read_bytes()
        lines = raw.decode("utf-16" if raw[:2] == b"\xff\xfe" else "utf-8", errors="replace").splitlines()
        hits = [i for i, line in enumerate(lines)
                if "Return value 3" in line or "Error 0x" in line or "Detected related" in line or ": e0" in line]
        print("\n--- %s（%d 行）---" % (path, len(lines)))
        print("\n".join(lines[i] for i in sorted({j for i in hits for j in range(max(0, i - 12), i + 2)})[-150:]))


def smoke(work: Path) -> None:
    os.environ["ALGOGAUGE_KEY_DIR"] = str(work / "key")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = "http://127.0.0.1:%d" % port
    server_argv = [sys.executable, "-m", "syncoj_server.cli", "--data-root", str(work / "data")]
    subprocess.run(server_argv + ["init", "--admin-password", PASSWORD], check=True)
    server = subprocess.Popen(server_argv + ["serve", "--host", "127.0.0.1", "--port", str(port), "--quiet-access"])
    try:
        wait_for("服务端起来", lambda: http_ok(url + "/api/v1/meta"), 60)
        admin = Admin(url)
        token = admin.call("POST", "/judge-workers", {"name": NAME})["token"]

        print("==> 什么都没装的机器上跑 install.ps1", flush=True)
        bare_machine()
        script = work / "install.ps1"
        with urllib.request.urlopen(url + "/judge/install.ps1", timeout=30) as response:
            script.write_bytes(response.read())
        env = dict(os.environ, PATH=BARE_PATH)
        # 从 pwsh 继承来的会让 Windows PowerShell 5.1 加载错模块（os.environ 的键在 Windows 上全是大写）
        env.pop("PSMODULEPATH", None)
        install = [SYSTEM_ROOT + r"\System32\WindowsPowerShell\v1.0\powershell.exe", "-NoProfile",
                   "-ExecutionPolicy", "Bypass", "-File", str(script), "-Token", token]
        subprocess.run(install + ["-InstallPython"], env=env, check=True, timeout=1200)
        wait_for("评测机上线", lambda: bool(admin.worker().get("online")), 60)
        row = admin.worker()
        expect(row["setup_control"] is True, "评测机报了环境管理能力")
        expect(set(row["environment"]["components"]) == {"python"}, "一开始只有 Python：%s" % row["environment"])

        print("==> 装 g++、JDK、Kotlin", flush=True)
        admin.environment("install", "gxx", "java", "kotlin")
        wait_for("装完并重启自检",
                 lambda: admin.settled() and (len(admin.worker()["environment"]["components"]) == 4
                                              or admin.worker()["environment"]["setup"] == "failed"), 900)
        row = admin.worker()
        print("    %s" % row["environment"])
        expect(row["environment"]["setup"] == "idle", "没有失败")
        expect(sorted(row["languages"]) == ["java", "kotlin", "python"], "三种语言都通过自检（%s）" % row["languages"])

        print("==> 卸载 Kotlin", flush=True)
        admin.environment("remove", "kotlin")
        wait_for("卸载完", lambda: admin.settled() and "kotlin" not in admin.worker()["environment"]["components"], 300)
        expect(sorted(admin.worker()["languages"]) == ["java", "python"], "其余照常能评")

        print("==> 换成不在 Program Files 下的 Python 重装，再装 Kotlin", flush=True)
        expect(not sys.executable.startswith(os.environ["ProgramFiles"] + os.sep), "本机 Python：%s" % sys.executable)
        subprocess.run(install + ["-Python", sys.executable], env=env, check=True, timeout=600)
        wait_for("评测机重新上线", admin.settled, 60)
        count = subprocess.run(
            install[:4] + ["-Command", "@(Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
                           "Where-Object { $_.CommandLine -like '*algogauge-judge.pyz*--server*' }).Count"],
            env=env, stdout=subprocess.PIPE, check=True).stdout.decode().strip()
        expect(count == "1", "只有一个评测机进程（%s）" % count)
        expect((INSTALL_DIR / "python" / "python.exe").is_file(), "安装目录里有一份 Python")
        subprocess.run(["icacls.exe", str(INSTALL_DIR / "python" / "python.exe")], check=False)
        admin.environment("install", "kotlin")
        wait_for("装完并重启自检", lambda: admin.settled() and (
            "kotlin" in admin.worker()["languages"] or admin.worker()["environment"]["setup"] == "failed"), 300)
        expect(sorted(admin.worker()["languages"]) == ["java", "kotlin", "python"], "Kotlin 装上了")

        print("==> 卸载评测机", flush=True)
        admin.call("POST", "/judge-workers/%d/uninstall?confirm=%s" % (admin.worker()["id"], quote(NAME)))
        wait_for("评测机告别", lambda: not admin.worker(), 60)
        wait_for("安装目录被删", lambda: not INSTALL_DIR.exists(), 240)
        print("==> 冒烟全部通过", flush=True)
    finally:
        server.terminate()


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    if sys.platform != "win32" or not os.environ.get("CI"):
        print("只在 CI 的 Windows 机器上跑：它会改系统 PATH", file=sys.stderr)
        return 2
    try:
        smoke(Path(tempfile.mkdtemp(prefix="syncoj-smoke-")))
        return 0
    except (SmokeFailed, subprocess.SubprocessError, OSError) as exc:
        print("\n✗ 冒烟失败：%s" % exc, flush=True)
        python_setup_logs()
        for name in ("setup.log", "judge.log", "setup.json", "env.json", "install.json"):
            path = INSTALL_DIR / name
            if path.exists():
                print("\n--- %s ---\n%s" % (name, path.read_text(encoding="utf-8", errors="replace")[-6000:]))
        return 1


if __name__ == "__main__":
    sys.exit(main())
