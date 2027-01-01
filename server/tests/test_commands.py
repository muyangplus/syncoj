"""命令改名（ADR-0025）：新装的只有新命令；自更新上来的补上新命令、再收走旧的。"""

from __future__ import annotations

import hashlib
import re
from importlib import metadata
from pathlib import Path

from syncoj_server import commands

SERVER = Path(__file__).resolve().parents[1]


def _names(scripts: Path) -> list:
    return sorted(path.name[: -len(commands.SUFFIX)] if commands.SUFFIX else path.name for path in scripts.iterdir())


def test_装出来的命令只有新名字() -> None:
    names = {item.name for item in metadata.distribution("syncoj-server").entry_points
             if item.group == "console_scripts"}
    assert names == {"algogauge-server", "algogauge-judge"}
    assert names == {new for _, new in commands.RENAMED}


def test_自更新后补上新命令_用新命令启动时才删旧的(tmp_path: Path) -> None:
    for old, _ in commands.RENAMED:
        (tmp_path / (old + commands.SUFFIX)).write_text(old, encoding="utf-8")
    # 更新后的第一次启动：python -m syncoj_server.cli
    commands.migrate(tmp_path, argv0="/app/server/syncoj_server/cli.py")
    assert _names(tmp_path) == ["algogauge-judge", "algogauge-server", "syncoj-judge", "syncoj-server"]
    assert (tmp_path / ("algogauge-server" + commands.SUFFIX)).read_text(encoding="utf-8") == "syncoj-server"
    # 开机时 systemd / 计划任务还写着旧命令：照样能起，不删
    commands.migrate(tmp_path, argv0=str(tmp_path / "syncoj-server"))
    assert "syncoj-server" in _names(tmp_path)
    commands.migrate(tmp_path, argv0=str(tmp_path / ("algogauge-server" + commands.SUFFIX)))
    assert _names(tmp_path) == ["algogauge-judge", "algogauge-server"]


def test_自更新时_pip_删掉的旧命令先还回来(tmp_path: Path) -> None:
    (tmp_path / ("algogauge-server" + commands.SUFFIX)).write_text("x", encoding="utf-8")
    commands.migrate(tmp_path, argv0="cli.py")  # 自己跑过 pip 的不还
    assert _names(tmp_path) == ["algogauge-server"]
    commands.migrate(tmp_path, argv0="cli.py", self_updated=True)
    assert _names(tmp_path) == ["algogauge-server", "syncoj-server"]
    commands.migrate(tmp_path, argv0="algogauge-server", self_updated=True)
    assert _names(tmp_path) == ["algogauge-server"]


def test_只有从旧名字的版本自更新上来才算() -> None:
    class Fake:
        def __init__(self, result):
            self.last_result = lambda: result

    assert commands.updated_from_old_name(Fake({"ok": True, "previous": "0.13.0"}))
    assert not commands.updated_from_old_name(Fake({"ok": True, "previous": "0.15.0"}))
    assert not commands.updated_from_old_name(Fake({"ok": False, "previous": "0.13.0"}))
    assert not commands.updated_from_old_name(Fake(None))


def test_没有旧命令时什么都不做(tmp_path: Path) -> None:
    commands.migrate(tmp_path, argv0="algogauge-server")
    assert _names(tmp_path) == []


def test_pyproject_除版本号外与_0_14_0_相同() -> None:
    """差一个字，0.14.0 的自更新就要联网跑 pip：断网的装不上，Windows 上换不掉正在运行的 exe。

    真要改依赖时更新这个值，并在更新日志里写明这一版更新要联网。命令名在 setup.py。
    """
    text = (SERVER / "pyproject.toml").read_text(encoding="utf-8")
    rest = re.sub(r"(?m)^version\s*=.*$", "", text)
    assert hashlib.sha256(rest.encode("utf-8")).hexdigest() == "43ff47f2c035847640d26e1be105b118ed68eeedfc36dc4ac6eb1498cd351dab"
