"""Windows 专用的几样探测：账号的家目录与桌面、硬件指纹、目录联接。

在别的系统上可以照常 import；函数一律返回“没有”，由调用方走原来的路。
只用标准库（``ctypes`` / ``winreg``）。
"""

from __future__ import annotations

import os
import re
import struct
import uuid
from pathlib import Path
from typing import List, Optional

__all__ = [
    "IS_WINDOWS", "account_sid", "desktop_of", "has_reparse_point", "home_of", "is_link",
    "parse_smbios_uuid", "smbios_uuid",
]

IS_WINDOWS = os.name == "nt"

#: ``FILE_ATTRIBUTE_REPARSE_POINT``：符号链接、目录联接（junction）都带它
_REPARSE_POINT = 0x400
#: ``IO_REPARSE_TAG_MOUNT_POINT`` / ``IO_REPARSE_TAG_SYMLINK``。OneDrive 的占位文件也是
#: reparse point，但它们是选手真正的文件，不能当链接跳过，所以要看 tag
_LINK_TAGS = (0xA0000003, 0xA000000C)

_PROFILE_LIST = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList"
_SHELL_FOLDERS = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"


def has_reparse_point(info: os.stat_result) -> bool:
    """``lstat`` 的结果是不是指向别处的链接（符号链接或目录联接）。"""
    if not getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
        return False
    return getattr(info, "st_reparse_tag", 0) in _LINK_TAGS


def is_link(path: Path) -> bool:
    """符号链接或目录联接。

    ``Path.is_symlink()`` 认不出目录联接，而建联接**不需要任何特权**：选手把目录换成
    指向别处的联接，按“不跟随符号链接”写的代码会照样跟进去。
    """
    try:
        info = os.lstat(str(path))
    except (OSError, ValueError):
        return False
    return os.path.islink(str(path)) or has_reparse_point(info)


def final_path(fd: int) -> str:
    """打开着的文件真正的路径，链接与联接都已解析。问不到返回空串。"""
    import ctypes
    import msvcrt

    buffer = ctypes.create_unicode_buffer(32768)
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(fd))  # type: ignore[attr-defined]
    length = ctypes.windll.kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)  # type: ignore[attr-defined]
    text = buffer.value if 0 < length < len(buffer) else ""
    return text[4:] if text.startswith("\\\\?\\") else text


# --------------------------------------------------------------------------- #
# 账号
# --------------------------------------------------------------------------- #


def account_sid(user: str) -> Optional[str]:
    """账号名 → SID 字符串；查不到返回 ``None``。"""
    if not IS_WINDOWS or not user:
        return None
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    sid = ctypes.create_string_buffer(256)
    sid_size = wintypes.DWORD(len(sid))
    domain = ctypes.create_unicode_buffer(256)
    domain_size = wintypes.DWORD(len(domain))
    use = wintypes.DWORD()
    if not advapi32.LookupAccountNameW(
        None, ctypes.c_wchar_p(user), sid, ctypes.byref(sid_size),
        domain, ctypes.byref(domain_size), ctypes.byref(use),
    ):
        return None
    text = ctypes.c_wchar_p()
    if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        return None
    try:
        return text.value
    finally:
        kernel32.LocalFree(ctypes.cast(text, ctypes.c_void_p))


def _registry_value(root: int, key: str, name: str) -> Optional[str]:
    import winreg

    try:
        with winreg.OpenKey(root, key) as handle:  # type: ignore[attr-defined]
            value = winreg.QueryValueEx(handle, name)[0]  # type: ignore[attr-defined]
    except OSError:
        return None
    return value if isinstance(value, str) and value.strip() else None


def home_of(user: str) -> Optional[Path]:
    """账号的家目录。账号存在但还没登录过时按惯例猜 ``C:\\Users\\<账号>``；账号不存在返回 ``None``。"""
    sid = account_sid(user)
    if sid is None:
        return None
    import winreg

    machine = winreg.HKEY_LOCAL_MACHINE  # type: ignore[attr-defined]
    raw = _registry_value(machine, _PROFILE_LIST + "\\" + sid, "ProfileImagePath")
    if raw:
        return Path(os.path.expandvars(raw))
    base = _registry_value(machine, _PROFILE_LIST, "ProfilesDirectory") or r"%SystemDrive%\Users"
    return Path(os.path.expandvars(base)) / re.split(r"[\\/]", user)[-1]


def desktop_of(home: Path) -> Optional[Path]:
    """``home`` 这个家目录的主人把桌面放在哪（可能被挪到 D 盘或 OneDrive）。

    读的是那个账号自己的注册表，它登录着才读得到；读不到返回 ``None``，由调用方按目录名找。
    """
    if not IS_WINDOWS:
        return None
    import winreg

    machine = winreg.HKEY_LOCAL_MACHINE  # type: ignore[attr-defined]
    wanted = os.path.normcase(str(home))
    for sid in _profile_sids():
        profile = _registry_value(machine, _PROFILE_LIST + "\\" + sid, "ProfileImagePath")
        if not profile or os.path.normcase(os.path.expandvars(profile)) != wanted:
            continue
        raw = _registry_value(
            winreg.HKEY_USERS, sid + "\\" + _SHELL_FOLDERS, "Desktop"  # type: ignore[attr-defined]
        )
        if raw is None:
            return None
        # 里面写的是 %USERPROFILE%\Desktop：要按**那个账号**展开，不是当前进程的
        # 替换用函数：路径里的反斜杠不能被当成替换模板的转义
        text = re.sub("%USERPROFILE%", lambda _: str(home), raw, flags=re.IGNORECASE)
        return Path(os.path.expandvars(text))
    return None


def _profile_sids() -> List[str]:
    import winreg

    found: List[str] = []
    try:
        with winreg.OpenKey(  # type: ignore[attr-defined]
            winreg.HKEY_LOCAL_MACHINE, _PROFILE_LIST  # type: ignore[attr-defined]
        ) as root:
            for index in range(winreg.QueryInfoKey(root)[0]):  # type: ignore[attr-defined]
                found.append(winreg.EnumKey(root, index))  # type: ignore[attr-defined]
    except OSError:
        pass
    return found


# --------------------------------------------------------------------------- #
# 硬件指纹
# --------------------------------------------------------------------------- #


def smbios_uuid() -> str:
    """主板的 SMBIOS UUID（与 Linux 的 ``product_uuid`` 同一个值）；读不到返回空串。不需要特权。"""
    if not IS_WINDOWS:
        return ""
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    provider = 0x52534D42  # 'RSMB'
    size = kernel32.GetSystemFirmwareTable(provider, 0, None, 0)
    if size <= 0:
        return ""
    buffer = ctypes.create_string_buffer(size)
    if kernel32.GetSystemFirmwareTable(provider, 0, buffer, size) != size:
        return ""
    return parse_smbios_uuid(buffer.raw)


def parse_smbios_uuid(raw: bytes) -> str:
    """从 ``RawSMBIOSData`` 里取出 System Information（类型 1）的 UUID，小写带连字符。"""
    if len(raw) < 8:
        return ""
    major, minor = raw[1], raw[2]
    length = struct.unpack_from("<I", raw, 4)[0]
    table = raw[8:8 + length]
    offset = 0
    while offset + 4 <= len(table):
        kind, size = table[offset], table[offset + 1]
        if size < 4:
            break
        if kind == 1 and size >= 0x19 and offset + 24 <= len(table):
            value = table[offset + 8:offset + 24]
            # 2.6 起前三段按小端存；更早的按大端。Linux 内核（dmi_scan.c）同样这么分
            little = (major, minor) >= (2, 6)
            parsed = uuid.UUID(bytes_le=value) if little else uuid.UUID(bytes=value)
            return str(parsed)
        # 结构体后面跟着字符串区，以两个 0 结尾
        end = table.find(b"\x00\x00", offset + size)
        if end < 0:
            break
        offset = end + 2
    return ""
