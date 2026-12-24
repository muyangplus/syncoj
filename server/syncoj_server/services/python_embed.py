"""Windows 考试机自带的 Python：服务端下载一次官方嵌入版，缓存后转发（§7.10）。

Windows 没有系统 Python，而考试机常常不通外网。第一台机器来要的时候服务端去下载，
校验 sha256 后放进 ``<数据目录>/cache/python/``；服务端也不通外网时，把同名文件手工放进
那个目录效果一样。
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)

VERSION = "3.13.7"
FILENAME = "python-%s-embed-amd64.zip" % VERSION
#: 取自 python.org 随这个文件发布的 SPDX 清单；``agent/packaging/bootstrap.ps1`` 里有同一个值
SHA256 = "f6cca216a359be84797cabb54149ce5e062afb16cc7567eb7fc51cacb2d86b65"
URLS = tuple(base + "%s/%s" % (VERSION, FILENAME) for base in (
    "https://mirrors.huaweicloud.com/python/",
    "https://registry.npmmirror.com/-/binary/python/",
    "https://www.python.org/ftp/python/",
))
MAX_BYTES = 64 * 1024 * 1024
#: 全部来源都失败后歇多久再试：这个接口不鉴权，不能每次请求都让服务端去连一遍外网
RETRY_SECONDS = 300.0

_lock = threading.Lock()
_failed_at = 0.0


class Unavailable(RuntimeError):
    """下载不到。消息能直接给现场看。"""


def cached(data_root: Path) -> Path:
    """本地缓存的那一份；没有就下载。同时来的请求只有一个在下载。"""
    global _failed_at
    target = Path(data_root) / "cache" / "python" / FILENAME
    if _good(target):
        return target
    with _lock:
        if _good(target):
            return target
        if not _failed_at or time.monotonic() - _failed_at > RETRY_SECONDS:
            if _download(target):
                _failed_at = 0.0
                return target
            _failed_at = time.monotonic()
    raise Unavailable(
        "服务端下载不到 %s。把这个文件放到服务端的 %s 后重试" % (FILENAME, target.parent)
    )


def _good(path: Path) -> bool:
    # 手工放进来的也可能放错，每次都核对（10 MB，几十毫秒）
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest() == SHA256
    except OSError:
        return False


def _download(target: Path) -> bool:
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(".%s.part" % target.name)
    for url in URLS:
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                data = response.read(MAX_BYTES + 1)
        except (OSError, ValueError) as exc:
            log.warning("下载 %s 失败：%s", url, exc)
            continue
        if hashlib.sha256(data).hexdigest() != SHA256:
            log.warning("%s 的 sha256 不对，换下一个来源", url)
            continue
        partial.write_bytes(data)
        os.replace(str(partial), str(target))
        return True
    return False
