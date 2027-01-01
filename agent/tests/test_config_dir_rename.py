"""配置目录与环境变量改名（ADR-0026）：重跑安装器搬配置，旧变量名照样生效。"""

from __future__ import annotations

import importlib
import os
from pathlib import Path

import pytest

from syncoj_agent import selfupdate
from syncoj_agent.config import AgentConfig

from test_installer_reinstall import OLD_MAIN, make_bundle

posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows 上配置目录没有改名")


@pytest.fixture()
def machine(installer_module, workdir: Path, monkeypatch):
    """一台 0.16.0 装的机器：配置、密钥、身份都在旧目录里，单元已经是新名字。"""
    legacy = importlib.import_module("syncoj_install.legacy")
    old, new = workdir / "etc" / "syncoj", workdir / "etc" / "algogauge"
    monkeypatch.setattr(legacy, "LEGACY_CONFIG_DIR", old)
    monkeypatch.setattr(legacy, "DEFAULT_CONFIG_DIR", new)
    monkeypatch.setattr(installer_module, "visudo_lint", lambda path: True)
    monkeypatch.setattr(installer_module, "_which", lambda name: "/bin/" + name)
    monkeypatch.setattr(installer_module, "run", lambda cmd, check=True: 0)
    monkeypatch.setattr(installer_module, "_service_active", lambda name: True)
    old.mkdir(parents=True)
    (old / "agent.ini").write_text(
        "; 现场改过的\n[server]\nurl = http://10.0.0.9:8000\nca_file = %(o)s/ca.pem\n[agent]\nrun_user = student\n"
        "bootstrap_key_file = %(o)s/bootstrap.key\n[upgrade]\nmode = apply\n"
        "public_key = %(o)s/release-key.pub.json\n" % {"o": old}, encoding="utf-8")
    (old / "bootstrap.key").write_text("k" * 43 + "\n", encoding="utf-8")
    (old / "bootstrap.key").chmod(0o600)
    (old / "machine_uuid").write_text("a" * 32 + "\n", encoding="utf-8")
    (old / "release-key.pub.json").write_text("{}", encoding="utf-8")
    dropins = workdir / "units" / "algogauge-agent.service.d"
    dropins.mkdir(parents=True)
    (dropins / "x.conf").write_text("[Service]\nEnvironment=KEY=%s/bootstrap.key\n" % old, encoding="utf-8")

    def run(*extra: str) -> int:
        return installer_module.main([
            "--prefix", str(workdir / "opt"), "--config-dir", str(new), "--state-dir", str(workdir / "state"),
            "--unit-dir", str(workdir / "units"), "--admin-dir", str(workdir / "admin"),
            "--user", "student", "--quiet"] + list(extra))

    def install(*extra: str) -> int:
        bundle = make_bundle(workdir / "a.tar.gz", main_text=OLD_MAIN)
        return run("--bundle", str(bundle), "--skip-user", "--skip-python-check", *extra)

    return old, new, workdir, run, install


@posix_only
def test_重跑安装器把配置搬到新目录(machine) -> None:
    old, new, workdir, _, install = machine
    (old / "ca.pem").write_text("ca", encoding="utf-8")
    assert install() == 0

    assert (new / "machine_uuid").read_text(encoding="utf-8").strip() == "a" * 32
    assert (new / "bootstrap.key").read_text(encoding="utf-8").strip() == "k" * 43
    assert (new / "bootstrap.key").stat().st_mode & 0o777 == 0o600
    config = (new / "agent.ini").read_text(encoding="utf-8")
    assert "现场改过的" in config and "http://10.0.0.9:8000" in config
    assert "%s/bootstrap.key" % new in config and "%s/release-key.pub.json" % new in config
    # 不是安装器放的文件不动，配置里也照旧指着它
    assert [path.name for path in old.iterdir()] == ["ca.pem"] and "%s/ca.pem" % old in config
    for unit in (workdir / "units").rglob("*.*"):
        if unit.is_file():
            assert str(old) not in unit.read_text(encoding="utf-8"), unit
    assert install() == 0, "再跑一遍什么都不变"
    assert (new / "agent.ini").read_text(encoding="utf-8") == config


@posix_only
def test_中途失败时旧目录原样还在_再跑接着搬(machine, installer_module, monkeypatch) -> None:
    old, new, _, _, install = machine
    before = {path.name: path.read_bytes() for path in old.iterdir()}
    with monkeypatch.context() as patch:
        def broken(self, version):  # type: ignore[no-untyped-def]
            raise importlib.import_module("syncoj_install.report").InstallError("断电")
        patch.setattr(importlib.import_module("syncoj_install.installer").Installer, "install_unit", broken)
        assert install() != 0
    assert {path.name: path.read_bytes() for path in old.iterdir()} == before
    (new / "agent.ini").unlink()
    assert install() == 0
    assert not old.exists() and (new / "agent.ini").is_file()


@posix_only
def test_服务端也用旧目录时_不删它的密钥对(machine) -> None:
    old, _, _, _, install = machine
    (old / "release-key.pem").write_text("私钥", encoding="utf-8")
    assert install() == 0
    assert sorted(path.name for path in old.iterdir()) == ["release-key.pem", "release-key.pub.json"]


@posix_only
def test_单元自己管的不删旧目录_指到别处的不搬(machine, tmp_path: Path) -> None:
    old, new, _, _, install = machine
    assert install("--config-dir", str(tmp_path / "other")) == 0
    assert (old / "agent.ini").is_file() and not new.exists()
    assert install("--skip-service") == 0
    assert (old / "agent.ini").is_file() and (new / "agent.ini").is_file()


@posix_only
def test_没搬过的机器卸载时旧目录一起删(machine) -> None:
    old, _, _, run, _ = machine
    assert run("--uninstall", "--yes") == 0
    assert not old.exists()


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
