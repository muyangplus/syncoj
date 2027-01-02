"""安装器的 Windows 部分：计划任务定义、启动守卫、交接请求。

真的装一遍（权限、计划任务、升级回滚、卸载）由 ``scripts/smoke_agent_windows.py`` 在 CI 的
Windows 上做；这里用假的命令执行器，在任何系统上都能跑。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ElementTree
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packaging"))

from syncoj_install import windows  # noqa: E402
from syncoj_install.cli import build_parser  # noqa: E402
from syncoj_install.handoff import _load_upgrade_state, _rolled_back_versions, _save_upgrade_state  # noqa: E402
from syncoj_install.report import InstallError, Reporter  # noqa: E402

SID = "S-1-5-21-1-2-3-1001"
NS = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"


@pytest.fixture()
def commands(monkeypatch):
    seen = []

    def fake_run(cmd, check=True):
        seen.append(list(cmd))
        return 0

    monkeypatch.setattr(windows, "run", fake_run)
    monkeypatch.setattr(windows.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(windows.winplat(), "account_sid", lambda user: SID if user else None)
    return seen


@pytest.fixture()
def installer(workdir, commands):
    root = workdir / "Program Files" / "agent"
    for name in ("app/releases/1.0.0", "app/releases/1.0.1", "state/handoff", "state/upgrade", "admin", "log"):
        (root / name).mkdir(parents=True)
    options = build_parser().parse_args([
        "--admin-handoff", "--prefix", str(root / "app"), "--config-dir", str(root / "etc"),
        "--state-dir", str(root / "state"), "--admin-dir", str(root / "admin"),
        "--user", "PC\\student", "--python", str(root / "python" / "python.exe"),
    ])
    return windows.WindowsInstaller(options, Reporter(quiet=True))


def _link(installer, version):
    try:
        os.symlink(str(installer.prefix / "releases" / version), str(installer.prefix / "current"))
    except OSError:
        pytest.skip("这台 Windows 不允许建符号链接")


def test_任务定义是合法的_XML_且转义了特殊字符(installer) -> None:
    for text in (installer.agent_task_xml(SID), installer.enroll_task_xml(), installer.admin_task_xml()):
        root = ElementTree.fromstring(text.split("\n", 1)[1])
        assert root.tag == NS + "Task"
        assert root.find(".//%sMultipleInstancesPolicy" % NS).text == "IgnoreNew"


def test_Agent_以运行账号跑_另外两个以_SYSTEM_跑(installer) -> None:
    agent = ElementTree.fromstring(installer.agent_task_xml(SID).split("\n", 1)[1])
    assert agent.find(".//%sPrincipal/%sUserId" % (NS, NS)).text == SID
    assert agent.find(".//%sRunLevel" % NS).text == "LeastPrivilege"
    assert agent.find(".//%sLogonType" % NS).text == "InteractiveToken"
    assert agent.find(".//%sCommand" % NS).text.endswith("pythonw.exe")
    for text in (installer.enroll_task_xml(), installer.admin_task_xml()):
        task = ElementTree.fromstring(text.split("\n", 1)[1])
        assert task.find(".//%sPrincipal/%sUserId" % (NS, NS)).text == windows.SYSTEM_SID


def test_路径都带引号(installer) -> None:
    task = ElementTree.fromstring(installer.admin_task_xml().split("\n", 1)[1])
    for node in task.iter(NS + "Arguments"):
        outside = "".join(node.text.split('"')[::2])
        assert "Program Files" not in outside


@pytest.mark.parametrize("value", ['a"b', "C:\\%PATH%\\x"])
def test_引号与百分号不接受(value) -> None:
    with pytest.raises(InstallError):
        windows.quote(value)


def test_收尾不删状态目录(installer) -> None:
    joined = " ".join(installer.cleanup_commands())
    assert "state" not in joined
    last = installer.cleanup_commands()[-1]
    assert "rmdir /s" not in last, "安装目录本身只在空了的时候删"
    assert last.startswith("if not exist %s (" % windows.quote(Path(installer._python).parent)), \
        "Python 没删干净就留着任务，下一分钟再来"
    assert "schtasks /delete" in last


def test_卸载留下收尾标记(installer, commands, monkeypatch) -> None:
    """卸载会先删掉安装器自己：收尾标记不能以它还在为前提（CI 的 Windows 上漏过）。"""
    monkeypatch.setattr(windows.Installer, "uninstall", lambda self: windows.EXIT_OK)
    assert installer.uninstall() == windows.EXIT_OK
    assert (installer.root / windows.REMOVE_MARKER).exists()


def _upgrade_state(installer):
    _save_upgrade_state(installer.prefix, {
        "version": "1.0.1", "previous": "1.0.0", "boots": 0, "applied_at": 1766000000.123456})
    return repr(_load_upgrade_state(installer.prefix)["applied_at"])


def test_启动次数超过上限才回滚(installer, commands) -> None:
    _link(installer, "1.0.1")
    token = _upgrade_state(installer)
    log = installer.state_dir / windows.BOOT_LOG
    log.write_text((token + "\n") * 2 + "别的升级留下的\n" * 5, encoding="utf-8")
    installer.boot_guard()
    assert os.readlink(str(installer.prefix / "current")).endswith("1.0.1")

    log.write_text((token + "\n") * 3, encoding="utf-8")
    installer.boot_guard()
    assert os.readlink(str(installer.prefix / "current")).endswith("1.0.0")
    assert _rolled_back_versions(installer.prefix) == ["1.0.1"]
    assert _load_upgrade_state(installer.prefix) is None
    assert ["schtasks", "/run", "/tn", windows.AGENT_TASK] in commands


def test_旧名字的任务删掉_升级途中不动(installer, commands) -> None:
    installer.retire_legacy_service()
    deleted = [cmd[3] for cmd in commands if cmd[:3] == ["schtasks", "/delete", "/tn"]]
    assert deleted == list(windows.LEGACY_TASKS)
    commands.clear()
    installer._handoff_in_progress = True
    installer.retire_legacy_service()
    assert commands == []


def test_切换断在一半时守卫接着做完(installer) -> None:
    _link(installer, "1.0.1")
    os.rename(str(installer.prefix / "current"), str(installer.prefix / "current.tmp"))
    installer.boot_guard()
    assert os.readlink(str(installer.prefix / "current")).endswith("1.0.1")


def test_启动器在回滚期内记启动次数_起不来的原因落到文件(installer) -> None:
    token = _upgrade_state(installer)
    _link(installer, "1.0.1")
    (installer.prefix / "releases" / "1.0.1" / "run_agent.py").write_text(
        "import os, sys\nassert os.environ['ALGOGAUGE_HANDOFF_ONLY']\nsys.exit('起不来')\n", encoding="utf-8")
    launcher = installer.admin_dir / "launch.py"
    launcher.write_text(windows.LAUNCHER, encoding="utf-8")
    command = [sys.executable, "-E", "-s", str(launcher), str(installer.prefix), "agent.ini", str(installer.state_dir)]
    for _ in range(2):
        assert subprocess.run(command).returncode == 1
    assert (installer.state_dir / windows.BOOT_LOG).read_text(encoding="utf-8").splitlines() == [token] * 2
    assert "起不来" in (installer.state_dir / "crash.log").read_text(encoding="utf-8")

    (installer.prefix / "upgrade-state.json").unlink()
    subprocess.run(command)
    assert not (installer.state_dir / windows.BOOT_LOG).exists(), "不在回滚期就清掉"


def test_坏请求被取走并写回执(installer) -> None:
    handoff = installer.state_dir / "handoff"
    (handoff / "request.json").write_text("不是 JSON", encoding="utf-8")
    with pytest.raises(InstallError):
        installer.admin_handoff()
    assert not (handoff / "request.json").exists()
    result = json.loads((handoff / "result.json").read_text(encoding="utf-8"))
    assert result["ok"] is False
    assert installer.admin_handoff() == 0, "没有请求时什么都不做"


def test_超长的请求与放成目录的请求都拒绝(installer) -> None:
    request = installer.state_dir / "handoff" / "request.json"
    request.write_bytes(b"x" * (windows.MAX_HANDOFF_BYTES + 1))
    with pytest.raises(InstallError, match="太大"):
        installer.admin_handoff()
    request.mkdir()
    with pytest.raises(InstallError, match="不是普通文件"):
        installer.admin_handoff()
    assert not request.exists()


def test_运行账号没有目录本身的删除权(installer, commands) -> None:
    installer._give_state_dir()
    grants = [cmd for cmd in commands if cmd[0] == "icacls" and cmd[1] == str(installer.state_dir)]
    direct = [arg for cmd in grants for arg in cmd if arg.startswith("*" + SID)]
    assert direct == ["*%s:(RX,W)" % SID, "*%s:(OI)(CI)(IO)M" % SID]
    for name in ("", "handoff", "upgrade"):
        assert (installer.state_dir / name / windows.KEEP_FILENAME).exists()


def test_Python_版本与校验和和服务端一致() -> None:
    import re

    repo = Path(__file__).resolve().parents[2]
    ps1 = (repo / "agent" / "packaging" / "bootstrap.ps1").read_text(encoding="utf-8-sig")
    server = (repo / "server" / "syncoj_server" / "services" / "python_embed.py").read_text(encoding="utf-8")
    for in_ps1, in_server in ((r"\$PythonVersion = '([^']+)'", r'VERSION = "([^"]+)"'),
                              (r"\$PythonSha256 = '([^']+)'", r'SHA256 = "([^"]+)"')):
        assert re.search(in_ps1, ps1).group(1) == re.search(in_server, server).group(1)
