"""换机恢复代码：只写"没有的"和"服务端点名的旧版本"，别的一律不碰。"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from syncoj_agent import restore
from syncoj_agent.client import NetworkError
from syncoj_agent.restore import RestoreError, locate, restore_file


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeClient:
    def __init__(self, data: bytes, during=None) -> None:
        self.data, self.during, self.paths = data, during, []

    def download_to_file(self, path, dest, max_bytes):
        self.paths.append(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.data)
        if self.during:
            self.during()
        return len(self.data)


def run(client, dest: Path, data: bytes = b"new", replaces=None):
    item = {"sha256": sha(data), "replaces": sha(replaces) if replaces is not None else None}
    result = restore_file(client, item, dest, 1024)
    assert not list(dest.parent.glob(".syncoj-restore-*")), "临时文件没清掉"
    return result


def test_目录不存在时建出来并写入(workdir: Path) -> None:
    dest = locate([("", workdir / "S001")], "a/a.cpp")
    client = FakeClient(b"new")
    assert run(client, dest) is True
    assert (workdir / "S001" / "a" / "a.cpp").read_bytes() == b"new"
    assert client.paths == ["/api/v1/agent/code/" + sha(b"new")]


def test_本机内容不同就不碰也不下载(workdir: Path) -> None:
    dest = workdir / "a.cpp"
    dest.write_bytes(b"mine")
    client = FakeClient(b"new")
    assert run(client, dest) is None
    assert run(client, dest, replaces=b"old") is None
    assert dest.read_bytes() == b"mine" and client.paths == []


def test_点名的旧版本会被替换_已是新版本不下载(workdir: Path) -> None:
    dest = workdir / "a.cpp"
    dest.write_bytes(b"old")
    client = FakeClient(b"new")
    assert run(client, dest, replaces=b"old") is True
    assert dest.read_bytes() == b"new"
    assert run(client, dest) is True
    assert len(client.paths) == 1


@pytest.mark.parametrize("replaces", [None, b"old"])
@pytest.mark.parametrize("hardlink", [True, False])
def test_下载期间选手保存了文件就让给选手(workdir: Path, monkeypatch, replaces, hardlink) -> None:
    if not hardlink:
        def no_link(*_args, **_kwargs):
            raise PermissionError(1, "不支持硬链接")
        monkeypatch.setattr(restore.os, "link", no_link)
    dest = workdir / "a.cpp"
    if replaces is not None:
        dest.write_bytes(replaces)
    client = FakeClient(b"new", during=lambda: dest.write_bytes(b"mine"))
    assert run(client, dest, replaces=replaces) is None
    assert dest.read_bytes() == b"mine"


def test_不支持硬链接也能写(workdir: Path, monkeypatch) -> None:
    def no_link(*_args, **_kwargs):
        raise PermissionError(1, "不支持硬链接")
    monkeypatch.setattr(restore.os, "link", no_link)
    assert run(FakeClient(b"new"), workdir / "a.cpp") is True


def test_内容不符与目标被占都算失败(workdir: Path) -> None:
    with pytest.raises(RestoreError, match="校验"):
        run(FakeClient(b"tampered"), workdir / "a.cpp")
    assert not (workdir / "a.cpp").exists()
    (workdir / "d.cpp").mkdir()
    with pytest.raises(RestoreError, match="占着"):
        run(FakeClient(b"new"), workdir / "d.cpp")


def test_下载中断算断网不算失败(workdir: Path) -> None:
    def broken():
        raise ConnectionResetError("peer")
    with pytest.raises(NetworkError):
        run(FakeClient(b"new", during=broken), workdir / "a.cpp")


def test_按前缀找到对应的扫描根(workdir: Path) -> None:
    roots = [("one", workdir / "one"), ("two", workdir / "two")]
    assert locate(roots, "two/a.cpp") == (workdir / "two" / "a.cpp").resolve()
    with pytest.raises(RestoreError):
        locate(roots, "three/a.cpp")


@pytest.mark.parametrize("path", ["../x.cpp", "/etc/x.cpp", "a/../../x.cpp"])
def test_越界路径拒绝(workdir: Path, path: str) -> None:
    with pytest.raises(RestoreError):
        locate([("", workdir / "S001")], path)


@pytest.mark.skipif(os.name == "nt", reason="要符号链接")
def test_经过符号链接的路径拒绝(workdir: Path) -> None:
    (workdir / "S001").mkdir()
    (workdir / "out").mkdir()
    (workdir / "S001" / "a").symlink_to(workdir / "out")
    with pytest.raises(RestoreError):
        locate([("", workdir / "S001")], "a/a.cpp")
