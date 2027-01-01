"""目录与环境变量改名（ADR-0026、ADR-0027）：重跑安装器搬目录，旧变量名照样生效。"""

from __future__ import annotations

import importlib
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from syncoj_agent import selfupdate
from syncoj_agent.config import AgentConfig

from test_installer_reinstall import OLD_MAIN, make_bundle

posix_only = pytest.mark.skipif(os.name == "nt", reason="假的是 systemd；Windows 由 smoke_agent_windows.py 真跑")
NAMES = ("prefix", "config", "state", "admin")


@pytest.fixture()
def machine(installer_module, workdir: Path, monkeypatch):
    """一台 0.16.0 装的机器：四个目录都是旧名字，单元已经是新名字。"""
    old = {name: workdir / name / "syncoj" for name in NAMES}
    new = {name: workdir / name / "algogauge" for name in NAMES}
    units = workdir / "units"
    for name, constant in (("prefix", "PREFIX"), ("config", "CONFIG_DIR"), ("state", "STATE_DIR"), ("admin", "ADMIN_DIR")):
        monkeypatch.setattr(installer_module, "LEGACY_" + constant, old[name])
        monkeypatch.setattr(installer_module, "DEFAULT_" + constant, new[name])
    commands = []

    def run(cmd, check=True):
        commands.append(list(cmd))
        return 0

    monkeypatch.setattr(installer_module, "visudo_lint", lambda path: True)
    monkeypatch.setattr(installer_module, "_which", lambda name: "/bin/" + name)
    monkeypatch.setattr(installer_module, "run", run)
    monkeypatch.setattr(installer_module, "_service_active", lambda name: True)
    layout = importlib.import_module("syncoj_install.legacy").LegacyLayoutSteps
    monkeypatch.setattr(layout, "_agent_healthy", lambda self: True)
    monkeypatch.setattr(layout, "_contest_running", lambda self, found: False)

    def install(*extra: str, layout=new, action=None) -> int:
        bundle = workdir / "a.tar.gz"
        if not bundle.exists():  # 包里有打包时间：重打一次指纹就变了
            make_bundle(bundle, main_text=OLD_MAIN)
        return installer_module.main([
            "--prefix", str(layout["prefix"]), "--config-dir", str(layout["config"]),
            "--state-dir", str(layout["state"]), "--admin-dir", str(layout["admin"]),
            "--unit-dir", str(units), "--user", "student", "--quiet"]
            + (action or ["--bundle", str(bundle), "--skip-user", "--skip-python-check"]) + list(extra))

    # 明说装在旧目录：得到的单元、配置与旧安装器写的一样
    assert install("--bootstrap-key", "k" * 43, "--server", "http://10.0.0.9:8000", layout=old) == 0
    for folder in new.values():
        assert not folder.exists()
    (old["state"] / "credential.json").write_text('{"token": "t"}', encoding="utf-8")
    (old["state"] / "download").mkdir()
    (old["state"] / "download" / "x.part").write_bytes(b"part")
    with (old["config"] / "agent.ini").open("a", encoding="utf-8") as handle:
        handle.write("; 现场改过的，证书在 %s/ca.pem\n" % old["config"])
    (units / "algogauge-agent.service.d").mkdir()
    (units / "algogauge-agent.service.d" / "x.conf").write_text(
        "[Service]\nReadWritePaths=-%s\nEnvironment=KEY=%s/bootstrap.key\n" % (old["state"], old["config"]),
        encoding="utf-8")
    (units.parent / "autostart" / "algogauge-desktop.desktop").rename(
        units.parent / "autostart" / "syncoj-desktop.desktop")
    commands.clear()
    return SimpleNamespace(old=old, new=new, units=units, root=workdir, install=install, commands=commands,
                           layout=layout, module=installer_module, patch=monkeypatch)


def snapshot(root: Path):
    return {
        str(path.relative_to(root)): (path.stat().st_mode, path.read_bytes())
        for path in sorted(root.rglob("*")) if path.is_file() and not path.is_symlink() and path.name != "a.tar.gz"
    }


@posix_only
def test_重跑安装器把四个目录都搬走(machine) -> None:
    uuid = (machine.old["config"] / "machine_uuid").read_text(encoding="utf-8")
    (machine.old["config"] / "ca.pem").write_text("ca", encoding="utf-8")
    (machine.old["config"] / "agent.ini.syncoj-default").write_text("0.1.0 留的", encoding="utf-8")
    assert machine.install() == 0

    new = machine.new
    assert (new["config"] / "machine_uuid").read_text(encoding="utf-8") == uuid
    assert (new["config"] / "bootstrap.key").read_text(encoding="utf-8").strip() == "k" * 43
    assert (new["config"] / "bootstrap.key").stat().st_mode & 0o777 == 0o600
    assert (new["state"] / "credential.json").read_text(encoding="utf-8") == '{"token": "t"}'
    assert (new["state"] / "download" / "x.part").read_bytes() == b"part"
    assert (new["prefix"] / "current" / "run_agent.py").is_file()
    text = (new["config"] / "agent.ini").read_text(encoding="utf-8")
    for line in ("state_dir = %s" % new["state"], "install_root = %s" % new["prefix"],
                 "bootstrap_key_file = %s/bootstrap.key" % new["config"], "url = http://10.0.0.9:8000"):
        assert line + "\n" in text
    # 不是安装器放的文件不动，配置里也照旧指着它
    assert [path.name for path in machine.old["config"].iterdir()] == ["ca.pem"]
    assert "%s/ca.pem" % machine.old["config"] in text
    for name in ("prefix", "state", "admin"):
        assert not machine.old[name].exists()
    texts = [path for path in machine.root.rglob("*") if path.suffix in (".service", ".path", ".conf", ".desktop")]
    assert len(texts) == 6, "恢复单元与旧自启动项都不留"
    for path in texts:
        content = path.read_text(encoding="utf-8")
        assert not any(str(folder) in content for folder in machine.old.values()), path
    assert not (new["admin"] / "relocation.json").exists() and not (new["admin"] / "relocation").exists()

    before = snapshot(machine.root)
    assert machine.install() == 0
    assert snapshot(machine.root) == before, "再跑一遍什么都不变"


@posix_only
@pytest.mark.parametrize("step", ["_copy_state", "_copy_config", "install_release", "write_config", "install_admin_unit",
                                  "retire_legacy_service", "start_service", "_agent_healthy"])
def test_哪一步失败都退回旧目录(machine, step: str) -> None:
    before = snapshot(machine.root)
    cls = importlib.import_module("syncoj_install.installer").Installer

    def broken(self, *args):  # type: ignore[no-untyped-def]
        if step == "_agent_healthy":
            return False
        raise OSError("盘坏了")

    with machine.patch.context() as patch:
        patch.setattr(cls, step, broken)
        assert machine.install() != 0
    assert snapshot(machine.root) == before
    for folder in machine.new.values():
        assert not folder.exists()
    assert ["systemctl", "--no-block", "start", "algogauge-agent.service"] in machine.commands
    assert machine.install() == 0, "再跑一次照样能搬"
    assert not machine.old["state"].exists()


@posix_only
@pytest.mark.parametrize("step", ["_copy_config", "install_admin_unit", "start_service"])
def test_断电后开机退回旧目录(machine, step: str) -> None:
    """断电 = 没有机会当场退回：只剩盘上的账与恢复单元。"""
    before = snapshot(machine.root)
    cls = importlib.import_module("syncoj_install.installer").Installer

    def power_cut(self, *args):  # type: ignore[no-untyped-def]
        raise RuntimeError("断电")

    with machine.patch.context() as patch:
        patch.setattr(cls, step, power_cut)
        patch.setattr(machine.layout, "roll_back_relocation", power_cut)
        with pytest.raises(RuntimeError):
            machine.install()
    unit = (machine.units / "algogauge-agent-relocate.service").read_text(encoding="utf-8")
    assert "--recover-relocation" in unit and str(machine.new["admin"] / "install.py") in unit
    assert (machine.old["state"] / "credential.json").is_file()

    assert machine.install(action=["--recover-relocation"]) == 0
    assert snapshot(machine.root) == before


@posix_only
def test_搬到一半关机_账留着开机再退回(machine) -> None:
    """systemd 先走、安装器还活着一小会儿：这时启用旧单元不会生效，不能把账清掉。"""
    before = snapshot(machine.root)
    cls = importlib.import_module("syncoj_install.installer").Installer

    def broken(self, *args):  # type: ignore[no-untyped-def]
        raise OSError("systemd 走了")

    with machine.patch.context() as patch:
        patch.setattr(cls, "start_service", broken)
        patch.setattr(machine.layout, "_service_manager_gone", lambda self: True)
        assert machine.install() != 0
    assert (machine.new["admin"] / "relocation.json").is_file()
    assert (machine.units / "algogauge-agent-relocate.service").is_file()
    assert machine.install(action=["--recover-relocation"]) == 0
    assert snapshot(machine.root) == before


@posix_only
def test_确认之后断电_开机接着删旧目录(machine) -> None:
    def power_cut(self):  # type: ignore[no-untyped-def]
        raise RuntimeError("断电")

    with machine.patch.context() as patch:
        patch.setattr(machine.layout, "_retire_legacy_dirs", power_cut)
        with pytest.raises(RuntimeError):
            machine.install()
    assert machine.old["state"].is_dir()
    assert machine.install(action=["--recover-relocation"]) == 0
    assert not any(folder.exists() for folder in machine.old.values())
    assert (machine.new["state"] / "credential.json").is_file()
    assert not (machine.units / "algogauge-agent-relocate.service").exists()


@posix_only
@pytest.mark.parametrize("reason", ["contest", "space", "occupied", "skip-service"])
def test_现在搬不得就照旧装在旧目录(machine, reason: str) -> None:
    extra = []
    with machine.patch.context() as patch:
        if reason == "contest":
            patch.setattr(machine.layout, "_contest_running", lambda self, found: True)
        elif reason == "space":
            patch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=1 << 20))
        elif reason == "occupied":
            machine.new["state"].mkdir()
            (machine.new["state"] / "credential.json").write_text("别人的", encoding="utf-8")
        else:
            extra = ["--skip-service"]
        assert machine.install(*extra) == 0
    assert (machine.old["state"] / "credential.json").read_text(encoding="utf-8") == '{"token": "t"}'
    assert (machine.old["prefix"] / "current").is_symlink()
    assert str(machine.old["state"]) in (machine.units / "algogauge-agent-admin.path").read_text(encoding="utf-8")
    assert not machine.new["prefix"].exists() and not machine.new["config"].exists()


@posix_only
def test_选手在状态目录里放的链接不跟进去(machine) -> None:
    secret = machine.root / "secret"
    secret.write_text("root 才看得到", encoding="utf-8")
    (machine.old["state"] / "a").symlink_to(secret)
    (machine.old["state"] / "b").symlink_to(machine.root, target_is_directory=True)
    os.link(str(secret), str(machine.old["state"] / "c"))
    os.mkfifo(str(machine.old["state"] / "d"))
    assert machine.install() == 0
    names = {path.name for path in machine.new["state"].iterdir()}
    assert not names & {"a", "b", "c", "d"} and "credential.json" in names
    assert secret.exists()


@posix_only
def test_服务端也用旧配置目录时_不删它的密钥对(machine) -> None:
    (machine.old["config"] / "release-key.pem").write_text("私钥", encoding="utf-8")
    (machine.old["config"] / "release-key.pub.json").write_text("{}", encoding="utf-8")
    assert machine.install() == 0
    assert sorted(path.name for path in machine.old["config"].iterdir()) == ["release-key.pem", "release-key.pub.json"]


@posix_only
def test_指到别处的不搬(machine, tmp_path: Path) -> None:
    layout = {name: tmp_path / name for name in NAMES}
    assert machine.install(layout=layout) == 0
    assert all(folder.is_dir() for folder in machine.old.values())
    assert not any(folder.exists() for folder in machine.new.values())


@posix_only
def test_没搬过的机器卸载时旧目录一起删(machine) -> None:
    assert machine.install(action=["--uninstall", "--yes"]) == 0
    assert not any(folder.exists() for folder in machine.old.values())
    assert not list((machine.root / "autostart").iterdir())


@posix_only
def test_建的账号家目录跟着换_失败时换回来(machine) -> None:
    import pwd

    machine.patch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(
        pw_dir=str(machine.old["state"]), pw_uid=os.getuid()))
    with machine.patch.context() as patch:
        patch.setattr(machine.layout, "_agent_healthy", lambda self: False)
        assert machine.install() != 0
    moves = [cmd[2] for cmd in machine.commands if cmd[0] == "usermod"]
    assert moves == [str(machine.new["state"]), str(machine.old["state"])]


@pytest.mark.parametrize("body, running", [
    ({"version": "1", "contest_running": True}, True), ({"version": "1"}, False),
    ({"detail": "还没铺开", "details": {"contest_running": True}}, True), (None, False),
])
def test_有没有场次在进行_问服务端(installer_module, workdir: Path, monkeypatch, body, running: bool) -> None:
    import io
    import urllib.error
    import urllib.request

    def answer(url, timeout):  # type: ignore[no-untyped-def]
        assert url == "http://10.0.0.9:8000/api/v1/agent/install.json"
        if body is None:
            raise urllib.error.URLError("连不上")
        raw = io.BytesIO(json.dumps(body).encode("utf-8"))
        if "details" in body:
            raise urllib.error.HTTPError(url, 404, "", {}, raw)  # type: ignore[arg-type]
        return raw

    monkeypatch.setattr(urllib.request, "urlopen", answer)
    (workdir / "agent.ini").write_text("[server]\nurl = http://10.0.0.9:8000/\n", encoding="utf-8")
    steps = importlib.import_module("syncoj_install.legacy").LegacyLayoutSteps()
    steps.config_dir = workdir  # type: ignore[attr-defined]
    steps.ledger = None  # type: ignore[attr-defined]
    steps.options = SimpleNamespace(server=None)  # type: ignore[attr-defined]
    assert steps._contest_running({"config_dir": workdir}) is running


def test_只认整段路径(installer_module) -> None:
    legacy = importlib.import_module("syncoj_install.legacy")
    pattern = legacy._path_pattern(Path("/var/lib/syncoj"))
    assert pattern.sub(b"X", b"-/var/lib/syncoj /var/lib/syncoj/a /var/lib/syncoj-b") == b"-X X/a /var/lib/syncoj-b"


def test_旧环境变量照样生效_新的优先(tmp_path: Path, monkeypatch, caplog) -> None:
    for name in ("SERVER_URL", "STATE_DIR"):
        monkeypatch.setenv("ALGOGAUGE_" + name, "")
        monkeypatch.delenv("ALGOGAUGE_" + name)
    monkeypatch.setenv("SYNCOJ_SERVER_URL", "http://10.0.0.7:8000")
    with caplog.at_level("WARNING"):
        assert AgentConfig.load(None).server_url == "http://10.0.0.7:8000"
    assert "SYNCOJ_SERVER_URL → ALGOGAUGE_SERVER_URL" in caplog.text
    monkeypatch.setenv("ALGOGAUGE_SERVER_URL", "http://10.0.0.8:8000")
    assert AgentConfig.load(None).server_url == "http://10.0.0.8:8000"


def test_旧目录里的配置没写密钥路径时在旁边找(tmp_path: Path) -> None:
    path = tmp_path / "agent.ini"
    path.write_text("[server]\nurl = http://10.0.0.1:8000\n", encoding="utf-8")
    assert AgentConfig.load(path).bootstrap_key_file == tmp_path / "bootstrap.key"


@pytest.mark.parametrize("name", ["ALGOGAUGE_HANDOFF_ONLY", "SYNCOJ_HANDOFF_ONLY"])
def test_旧启动器设的开关照样认(tmp_path: Path, monkeypatch, name: str) -> None:
    monkeypatch.setenv(name, "1")
    assert not selfupdate._writable(tmp_path)
