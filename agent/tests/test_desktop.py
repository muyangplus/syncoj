"""桌面动作（设计 §7.12）：考生页地址怎么拼、哪些程序能启动、和桌面助手的交接。

守的是边界：服务端给的只有"哪种动作 + 应用菜单里的哪一项"，菜单之外的一律打不开。
"""

from __future__ import annotations

import getpass
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from syncoj_agent import desktop
from syncoj_agent.desktop import DesktopError

linux_only = pytest.mark.skipif(sys.platform == "win32", reason="桌面助手与 .desktop 只在 Linux 上用")


@pytest.mark.parametrize("base, port, expected", [
    ("http://10.0.0.1:8000", 80, "http://10.0.0.1/player"),
    ("http://10.0.0.1:8000", 8080, "http://10.0.0.1:8080/player"),
    ("http://10.0.0.1:8000/", None, "http://10.0.0.1:8000/player"),
    ("http://[fd00::1]:8000", 80, "http://[fd00::1]/player"),
    ("https://oj.example.com", 80, "https://oj.example.com/player"),
    ("http://10.0.0.1:8000", 70000, "http://10.0.0.1:8000/player"),
    ("http://10.0.0.1:8000", "80/x", "http://10.0.0.1:8000/player"),
    ("http://10.0.0.1:8000", True, "http://10.0.0.1:8000/player"),
])
def test_考生页地址只由本机连着的服务端拼出来(base, port, expected) -> None:
    assert desktop.player_url(base, port) == expected


def entry(folder: Path, name: str, body: str) -> None:
    path = folder / (name + ".desktop")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[Desktop Entry]\nType=Application\n" + body, encoding="utf-8")


@linux_only
def test_清单只收菜单里看得见的程序(workdir: Path) -> None:
    entry(workdir, "code", "Name=Code\nName[zh_CN]=编辑器\nExec=/usr/bin/code %F\n")
    entry(workdir, "kde/dolphin", "Name=Dolphin\nExec=dolphin\n")
    entry(workdir, "hidden", "Name=Hidden\nExec=x\nNoDisplay=true\n")
    entry(workdir, "gone", "Name=Gone\nExec=x\nTryExec=/no/such/program\n")
    entry(workdir, "noexec", "Name=NoExec\n")
    (workdir / "broken.desktop").write_text("不是菜单项\n", encoding="utf-8")
    (workdir / "link.desktop").write_text(
        "[Desktop Entry]\nType=Link\nName=L\nURL=http://x\nExec=x\n", encoding="utf-8"
    )

    assert desktop.list_apps([workdir, workdir / "没有这个目录"]) == [
        {"id": "kde-dolphin", "name": "Dolphin"}, {"id": "code", "name": "编辑器"},
    ]


@linux_only
def test_启动时去掉占位符且参数不经过_shell(workdir: Path) -> None:
    out = workdir / "out"
    entry(workdir, "tool", 'Name=Tool\nExec=/usr/bin/touch "%s" "%s/$(id)" %%F %%u\n' % (out, workdir))
    assert desktop._launch("tool", [workdir]) == "Tool"
    assert out.exists() and (workdir / "$(id)").exists()


@linux_only
@pytest.mark.parametrize("app_id", [
    "/bin/sh", "../tool", "tool.desktop", "sh", "", "tool; id",
])
def test_菜单之外的一律打不开(workdir: Path, app_id: str) -> None:
    menu = workdir / "menu"
    entry(menu, "inside", "Name=Inside\nExec=/bin/true\n")
    entry(workdir, "tool", "Name=Tool\nExec=/bin/true\n")
    with pytest.raises(DesktopError, match="没有安装"):
        desktop._launch(app_id, [menu])


@linux_only
def test_一启动就失败的说出来(workdir: Path) -> None:
    entry(workdir, "bad", "Name=Bad\nExec=/bin/false\n")
    entry(workdir, "missing", "Name=Missing\nExec=/no/such/program\n")
    with pytest.raises(DesktopError, match="Bad：一启动就退出了（退出码 1）"):
        desktop._launch("bad", [workdir])
    with pytest.raises(DesktopError, match="Missing："):
        desktop._launch("missing", [workdir])


@pytest.mark.parametrize("kind, target", [
    ("shell", "id"), ("open_player", "file:///etc/passwd"), ("open_player", "/bin/sh"), ("", ""),
])
def test_不认识的动作和不是网页的地址都拒绝(kind: str, target: str, monkeypatch) -> None:
    monkeypatch.setattr(desktop.subprocess, "Popen", lambda *_a, **_k: pytest.fail("不该起进程"))
    with pytest.raises(DesktopError):
        desktop.perform(kind, target)


class Steps(desktop.DesktopSteps):
    def __init__(self, state_dir: Path) -> None:
        self.config = SimpleNamespace(state_dir=state_dir, base_url="http://10.0.0.1:8000")
        self._action_report = []


@linux_only
def test_没人登录桌面时马上回失败(workdir: Path) -> None:
    steps = Steps(workdir)
    steps._run_actions([{"id": 7, "kind": "open_player", "player_port": 80}])
    assert steps._action_report == [{"id": 7, "ok": False, "detail": desktop.NO_DESKTOP}]


@pytest.mark.parametrize("jobs", [None, "x", {}, [None, 1, {"kind": "open_player"}, {"id": "1"}]])
def test_形状不对的作业跳过(workdir: Path, jobs) -> None:
    steps = Steps(workdir)
    steps._run_actions(jobs)
    assert steps._action_report == []


@pytest.fixture()
def helper(workdir: Path, monkeypatch):
    """跑着一个真的桌面助手；浏览器与菜单换成假的。"""
    menu, opened = workdir / "menu", workdir / "opened"
    browser = workdir / "bin" / "xdg-open"
    browser.parent.mkdir()
    browser.write_text('#!/bin/sh\nprintf %%s "$1" > "%s"\n' % opened, encoding="utf-8")
    browser.chmod(0o755)
    entry(menu, "ok", "Name=好的\nExec=/bin/true\n")
    monkeypatch.setenv("PATH", "%s:%s" % (browser.parent, os.environ["PATH"]))
    monkeypatch.setattr(desktop, "app_dirs", lambda: [menu])
    over = threading.Event()
    config = SimpleNamespace(state_dir=workdir, run_user=getpass.getuser())
    thread = threading.Thread(target=desktop.run_session, args=(config, over.is_set))
    thread.start()
    deadline = time.monotonic() + 10
    while not desktop.session_ready(workdir) and time.monotonic() < deadline:
        time.sleep(0.05)
    yield SimpleNamespace(opened=opened, config=config)
    over.set()
    thread.join(10)
    assert not thread.is_alive()
    assert not desktop.session_ready(workdir), "助手退出后桌面就不在了"


@linux_only
def test_助手替_Agent_打开并把结果带回来(workdir: Path, helper) -> None:
    steps = Steps(workdir)
    steps._run_actions([
        {"id": 1, "kind": "open_player", "player_port": 80},
        {"id": 2, "kind": "launch_app", "app": "ok"},
        {"id": 3, "kind": "launch_app", "app": "/bin/sh"},
        {"id": 4, "kind": "launch_app", "app": "ok"},
    ])
    assert steps._action_report == [
        {"id": 1, "ok": True, "detail": "http://10.0.0.1/player"},
        {"id": 2, "ok": True, "detail": "好的"},
        {"id": 3, "ok": False, "detail": "本机没有安装这个程序"},
    ], "一轮最多做 3 个，多的等下一轮"
    assert helper.opened.read_text(encoding="utf-8") == "http://10.0.0.1/player"
    assert not (workdir / "desktop" / "request.json").exists()


@linux_only
def test_别的账号登录时助手安静退出(workdir: Path) -> None:
    config = SimpleNamespace(state_dir=workdir, run_user="somebody-else")
    assert desktop.run_session(config, lambda: False) == 0
    assert not (workdir / "desktop").exists()
