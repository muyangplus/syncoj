"""环境变量改名（ADR-0026）：旧名字照样生效、提示改名；代码里只读新名字。"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from syncoj_server.judging import envnames

SERVER = Path(__file__).resolve().parents[1]
REPO = SERVER.parent


def test_旧名字补到新名字上_两个都设了以新的为准() -> None:
    env = {"SYNCOJ_DATA_ROOT": "/srv/old", "SYNCOJ_TZ": "UTC", "ALGOGAUGE_TZ": "+09:00", "PATH": "/bin"}
    assert envnames.adopt_legacy(env) == [("SYNCOJ_DATA_ROOT", "ALGOGAUGE_DATA_ROOT")]
    assert env["ALGOGAUGE_DATA_ROOT"] == "/srv/old" and env["ALGOGAUGE_TZ"] == "+09:00"
    assert env["SYNCOJ_DATA_ROOT"] == "/srv/old", "自更新退回旧版本时还要读它"
    assert envnames.adopt_legacy(env) == [], "子进程不再重复提示"


def test_只设旧名字启动命令行_数据落在指定目录并提示(tmp_path: Path) -> None:
    env = {name: value for name, value in os.environ.items() if not name.startswith(("SYNCOJ_", "ALGOGAUGE_"))}
    env.update(SYNCOJ_DATA_ROOT=str(tmp_path / "data"), SYNCOJ_KEY_DIR=str(tmp_path / "key"), PYTHONUTF8="1")
    done = subprocess.run(
        [sys.executable, "-m", "syncoj_server.cli", "init", "--admin-password", "rename-Pass-1"],
        cwd=str(tmp_path), env={**env, "PYTHONPATH": str(SERVER)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "data" / "syncoj.db").is_file() and (tmp_path / "key" / "bootstrap.key").is_file()
    assert "SYNCOJ_DATA_ROOT → ALGOGAUGE_DATA_ROOT" in done.stderr


def test_代码里不再直接读旧名字() -> None:
    """只有认旧名字的那几处可以写 SYNCOJ_*。"""
    allowed = {
        "server/syncoj_server/judging/envnames.py",
        "agent/syncoj_agent/config.py", "agent/syncoj_agent/constants.py",
        "agent/packaging/syncoj_install/windows.py",
    }
    found = set()
    for root in (SERVER / "syncoj_server", REPO / "agent" / "syncoj_agent", REPO / "agent" / "packaging"):
        for path in root.rglob("*"):
            if path.suffix in (".py", ".sh", ".ps1") and re.search(
                    r"\bSYNCOJ_[A-Z]", path.read_text(encoding="utf-8-sig")):
                found.add(path.relative_to(REPO).as_posix())
    assert found <= allowed
