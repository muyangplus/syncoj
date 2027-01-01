"""桌面助手的自动启动项（设计 §7.12）：装、幂等、卸载、位置。"""

from __future__ import annotations

import configparser
import shlex
from pathlib import Path

import pytest


def make(installer_module, workdir: Path, extra=()):
    options = installer_module.build_parser().parse_args([
        "--user", "noi", "--prefix", str(workdir / "opt"), "--config-dir", str(workdir / "etc"),
        "--state-dir", str(workdir / "state"), "--unit-dir", str(workdir / "units"),
    ] + list(extra))
    return installer_module.Installer(
        options, installer_module.Reporter(dry_run=options.dry_run, quiet=True)
    )


def test_写出的启动项能被桌面读懂且重跑不改动(installer_module, workdir: Path) -> None:
    instance = make(installer_module, workdir)
    instance.install_autostart()
    path = workdir / "autostart" / "algogauge-desktop.desktop"
    parser = configparser.RawConfigParser()
    parser.optionxform = str
    parser.read(str(path), encoding="utf-8")
    argv = shlex.split(parser.get("Desktop Entry", "Exec"))
    assert argv[1:3] == ["-E", "-s"] and argv[-1] == "--desktop-session"
    assert argv[3].endswith("/current/run_agent.py")
    assert argv[4:6] == ["--config", (workdir / "etc" / "agent.ini").as_posix()]

    before = path.stat().st_mtime_ns
    make(installer_module, workdir).install_autostart()
    assert path.stat().st_mtime_ns == before


@pytest.mark.parametrize("flag", ["--dry-run", "--skip-service"])
def test_试运行和不装服务时不写(installer_module, workdir: Path, flag: str) -> None:
    make(installer_module, workdir, [flag]).install_autostart()
    assert not (workdir / "autostart").exists()


def test_默认装在系统的自动启动目录(installer_module) -> None:
    options = installer_module.build_parser().parse_args(["--user", "noi"])
    instance = installer_module.Installer(options, installer_module.Reporter(quiet=True))
    assert instance.autostart_path.as_posix() == "/etc/xdg/autostart/algogauge-desktop.desktop"


def test_卸载时一起删掉(installer_module, workdir: Path) -> None:
    instance = make(installer_module, workdir, ["--uninstall", "--yes"])
    instance.install_autostart()
    assert instance.autostart_path.is_file()
    instance.uninstall()
    assert not instance.autostart_path.exists()
