"""考后清理：先核对再删，有一份没回收的就一个文件都不动；不跟随符号链接，不碰别处。"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from syncoj_agent.cleanup import CleanupError, check_segment, clean, is_dedicated
from syncoj_agent.download import part_path_for
from syncoj_agent.policy import DEFAULT_POLICY


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Desk:
    """一张桌面：``S001`` 是选手目录，下发根就是桌面。"""

    def __init__(self, base: Path) -> None:
        self.base = base / "desktop"
        self.base.mkdir()
        self.root = self.base / "S001"

    def put(self, rel: str, data: bytes) -> Path:
        path = self.base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def clean(self, saved=(), deployed=(), roots=None, **job) -> dict:
        return clean(
            {
                "saved": [sha(data) for data in saved],
                "deployed": [{"dest": dest, "sha256": sha(data)} for dest, data in deployed],
                "extensions": [".cpp"], **job,
            },
            roots if roots is not None else [("", self.root, True)],
            self.base, [self.base], DEFAULT_POLICY,
        )


@pytest.fixture()
def desk(workdir: Path) -> Desk:
    return Desk(workdir)


def test_核对过就删掉整个选手目录和下发文件(desk: Desk) -> None:
    desk.put("S001/p1/p1.cpp", b"code")
    desk.put("S001/p1/p1", b"\x7fELF")
    desk.put("S001/.vscode/x.json", b"{}")
    desk.put("题面.zip", b"zip")
    desk.put("samples/a.in", b"1")
    desk.put("别人的.txt", b"keep")
    part = part_path_for(desk.base, sha(b"zip"))
    part.parent.mkdir()
    part.write_bytes(b"z")

    report = desk.clean(saved=[b"code"], deployed=[("题面.zip", b"zip"), ("samples/a.in", b"1")])
    assert report == {"state": "done", "removed_files": 5, "removed_bytes": 4 + 4 + 2 + 3 + 1}
    assert [p.name for p in desk.base.iterdir()] == ["别人的.txt"]
    assert desk.clean(saved=[b"code"])["state"] == "done", "再来一次也算清理好了"


def test_有没回收的代码就一个文件都不删(desk: Desk) -> None:
    desk.put("S001/p1/p1.cpp", b"code")
    desk.put("S001/gen.cpp", b"new")
    desk.put("S001/empty.cpp", b"")
    desk.put("题面.zip", b"edited")
    before = sorted(desk.base.rglob("*"))
    report = desk.clean(saved=[b"code"], deployed=[("题面.zip", b"zip")])
    assert report["state"] == "blocked" and report["unsaved_total"] == 2
    assert [(i["path"], i["kind"], i["sha256"]) for i in report["unsaved"]] == [
        ("gen.cpp", "code", sha(b"new")), ("题面.zip", "deploy", sha(b"edited")),
    ]
    assert sorted(desk.base.rglob("*")) == before

    assert desk.clean(saved=[b"code", b"new", b"edited"], deployed=[("题面.zip", b"zip")])["state"] == "done"
    assert not list(desk.base.iterdir())


def test_超过回收上限的代码也要报出来(desk: Desk) -> None:
    desk.put("S001/big.cpp", b"x" * (int(DEFAULT_POLICY["max_file_size"]) + 1))
    assert desk.clean()["state"] == "blocked"


@pytest.mark.parametrize("folder", ["build", "dist", "target"])
def test_平时不回收的目录里有代码也要报出来(desk: Desk, folder: str) -> None:
    desk.put("S001/%s/a.cpp" % folder, b"never collected")
    desk.put("S001/cmake-build-debug/id.cpp", b"generated")
    report = desk.clean()
    assert [item["path"] for item in report["unsaved"]] == ["%s/a.cpp" % folder]
    assert (desk.root / folder / "a.cpp").exists()


def test_原样的代码模板不算没回收(desk: Desk) -> None:
    desk.put("S001/p1/p1.cpp", b"template")
    assert desk.clean(deployed=[("S001/p1/p1.cpp", b"template")])["state"] == "done"
    assert not desk.root.exists()


def test_公用目录只删核对过的代码(desk: Desk) -> None:
    desk.put("code/p1.cpp", b"code")
    desk.put("code/notes.txt", b"keep")
    report = desk.clean(saved=[b"code"], roots=[("", desk.base / "code", False)])
    assert report["removed_files"] == 1
    assert [p.name for p in (desk.base / "code").iterdir()] == ["notes.txt"]


def test_选手目录算出来是桌面时绝不整个删(desk: Desk) -> None:
    desk.put("p1.cpp", b"code")
    desk.put("family.jpg", b"keep")
    for root in (desk.base, desk.base.parent):
        assert desk.clean(saved=[b"code"], roots=[("", root, True)])["state"] == "done"
        assert (desk.base / "family.jpg").exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows 建符号链接要特权")
def test_不跟随符号链接(desk: Desk, workdir: Path) -> None:
    outside = workdir / "outside"
    outside.mkdir()
    (outside / "x.cpp").write_bytes(b"other")
    desk.put("S001/p1.cpp", b"code")
    (desk.root / "dir").symlink_to(outside, target_is_directory=True)
    (desk.root / "file.cpp").symlink_to(outside / "x.cpp")
    assert desk.clean(saved=[b"code"])["state"] == "done"
    assert not desk.root.exists() and (outside / "x.cpp").read_bytes() == b"other"

    desk.root.symlink_to(outside, target_is_directory=True)
    assert desk.clean(saved=[b"other"])["state"] == "failed"
    desk.put("keep", b"")
    (desk.base / "sub").symlink_to(outside, target_is_directory=True)
    report = desk.clean(roots=[], deployed=[("sub/x.cpp", b"other")])
    assert report["state"] == "failed"
    assert (outside / "x.cpp").exists()


@pytest.mark.skipif(os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0, reason="root 不受权限约束")
def test_目录读不全就不删(desk: Desk) -> None:
    desk.put("S001/p1.cpp", b"code")
    locked = desk.put("S001/locked/a.cpp", b"new").parent
    locked.chmod(0)
    try:
        assert desk.clean(saved=[b"code"])["state"] == "failed"
        assert (desk.root / "p1.cpp").exists()
    finally:
        locked.chmod(0o755)


def test_删不掉的如实报失败(desk: Desk, monkeypatch) -> None:
    from syncoj_agent import cleanup

    desk.put("S001/p1.cpp", b"code")
    desk.put("S001/p2.cpp", b"code")
    real = os.unlink

    def unlink(path, *args, **kwargs):
        if str(path).endswith("p1.cpp"):
            raise PermissionError(13, "Permission denied")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(cleanup.os, "unlink", unlink)
    report = desk.clean(saved=[b"code"])
    assert report["state"] == "failed" and report["removed_files"] == 1
    assert "p1.cpp" in report["reason"]


@pytest.mark.parametrize("dest", ["../x", "/etc/passwd", "a/../../x"])
def test_作业里的路径不可信(desk: Desk, dest: str) -> None:
    desk.put("S001/p1.cpp", b"code")
    assert desk.clean(saved=[b"code"], deployed=[(dest, b"x")])["state"] == "failed"
    assert (desk.root / "p1.cpp").exists()


def test_作业字段不全就不删(desk: Desk) -> None:
    desk.put("S001/p1.cpp", b"code")
    assert desk.clean(extensions=[])["state"] == "failed"
    assert desk.root.exists()


@pytest.mark.parametrize("value", ["", None, "..", "a/b", ".", " S001"])
def test_考号必须是单独一段(value) -> None:
    with pytest.raises(CleanupError):
        check_segment(value, "考号")


def test_专用目录看模板() -> None:
    assert is_dedicated("/home/x/桌面/{player_no}") and is_dedicated("/c/{contest_slug}")
    assert not is_dedicated("/home/x/桌面")
