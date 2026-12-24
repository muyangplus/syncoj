"""Windows 的探测：指纹解析到处都能测，目录联接与注册表只在 Windows 上测。"""

from __future__ import annotations

import os
import struct
import subprocess
import uuid
from pathlib import Path

import pytest

from syncoj_agent import winplat
from syncoj_agent.cleanup import clean
from syncoj_agent.safepath import PathError, resolve_within
from syncoj_agent.scan import ScanPolicy, scan_directory

MACHINE = uuid.UUID("11223344-5566-7788-99aa-bbccddeeff00")
windows_only = pytest.mark.skipif(os.name != "nt", reason="只有 Windows 有目录联接与注册表")


def smbios(version, value: bytes) -> bytes:
    bios = bytes([0, 0x12]) + b"\x00" * 16 + b"Vendor\x00\x00"
    system = bytes([1, 0x1B]) + b"\x00" * 6 + value + b"\x00" * 3 + b"Maker\x00Model\x00\x00"
    table = bios + system + bytes([127, 4, 0, 0, 0, 0])
    return bytes([0, version[0], version[1], 0]) + struct.pack("<I", len(table)) + table


def test_smbios_2_6_起前三段按小端() -> None:
    assert winplat.parse_smbios_uuid(smbios((2, 6), MACHINE.bytes_le)) == str(MACHINE)
    assert winplat.parse_smbios_uuid(smbios((3, 2), MACHINE.bytes_le)) == str(MACHINE)
    assert winplat.parse_smbios_uuid(smbios((2, 4), MACHINE.bytes)) == str(MACHINE)


@pytest.mark.parametrize("raw", [b"", b"\x00" * 7, smbios((3, 0), MACHINE.bytes_le)[:40], b"\x00" * 64])
def test_smbios_残缺时返回空串(raw: bytes) -> None:
    assert winplat.parse_smbios_uuid(raw) == ""


def test_普通目录不是链接(tmp_path: Path) -> None:
    assert not winplat.is_link(tmp_path)
    assert not winplat.is_link(tmp_path / "没有这个")


def junction(link: Path, target: Path) -> None:
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, stdout=subprocess.DEVNULL)


@windows_only
def test_目录联接不跟随(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.cpp").write_text("别人的", encoding="utf-8")
    root = tmp_path / "S001"
    root.mkdir()
    (root / "a.cpp").write_text("", encoding="utf-8")
    os.chmod(str(root / "a.cpp"), 0o444)
    junction(root / "link", outside)

    outcome = scan_directory(root, ScanPolicy.from_mapping({"extensions": [".cpp"]}))
    assert [entry.path for entry in outcome.entries] == ["a.cpp"] and outcome.complete
    with pytest.raises(PathError):
        resolve_within(root, "link/x.cpp")

    report = clean({"extensions": [".cpp"], "saved": [], "deployed": []},
                   [("", root, True)], tmp_path, [tmp_path], {})
    assert report["state"] == "done", report
    assert not root.exists(), "只读文件与联接本身都要删掉"
    assert (outside / "secret.cpp").is_file(), "联接指向的目录不能动"


@windows_only
def test_本账号的家目录桌面与指纹() -> None:
    user = os.environ["USERNAME"]
    assert winplat.account_sid(user).startswith("S-1-5-")
    assert winplat.home_of(user) == Path.home()
    assert winplat.home_of("没有这个账号") is None
    desktop = winplat.desktop_of(Path.home())
    assert desktop is not None and desktop.is_absolute()
    uuid.UUID(winplat.smbios_uuid())
