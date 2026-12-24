"""评测机一次运行期间重复用的编译产物（§12.20）：checker / interactor / grader、C++ 预编译头、JVM 类归档。

同一道题几十个选手，checker 都是同一份，testlib 编一次要好几秒；``bits/stdc++.h`` 与 Java / Kotlin
编译器每次启动也在重复同样的准备。这里按内容指纹各做一次，之后直接放进工作目录。

产物只来自出题人的程序与评测机自带的代码，**选手代码的编译结果从不进缓存**。文件在评测机自己的
目录里，每次用都复制一份进工作目录：选手程序改得到的只是那份复制品。
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import threading
from pathlib import Path
from typing import Callable, Dict, Iterable, Optional, Union

log = logging.getLogger("syncoj.judge")

#: 缓存目录下放产物的子目录；卸载时整个删
BUILDS_DIR = "builds"
#: 产物总量上限；超过时先删最久没用的
MAX_BUILD_BYTES = 1024 * 1024 * 1024


def fingerprint(*parts: Union[str, bytes, Iterable[str]]) -> str:
    """各部分连同长度一起算 sha256：``("ab", "c")`` 与 ``("a", "bc")`` 不会撞。"""
    digest = hashlib.sha256()
    for part in parts:
        if not isinstance(part, (str, bytes)):
            part = fingerprint(*part)
        raw = part.encode("utf-8") if isinstance(part, str) else part
        digest.update(b"%d:" % len(raw))
        digest.update(raw)
    return digest.hexdigest()


class BuildCache:
    """``root`` 每次启动清空：编译器可能在两次启动之间升级过，旧产物不能接着用。"""

    def __init__(self, root: Path, max_bytes: int = MAX_BUILD_BYTES) -> None:
        self.root = Path(root)
        self.max_bytes = max_bytes
        shutil.rmtree(str(self.root), ignore_errors=True)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._making: Dict[str, threading.Lock] = {}
        #: 指纹 → 大小；None = 做过、这台评测机上用不了。先后就是最近使用的先后
        self._entries: Dict[str, Optional[int]] = {}

    def read(self, key: str, make: Callable[[], Optional[bytes]]) -> Optional[bytes]:
        """取产物；没有就 ``make`` 一份（并发位同时要同一份时只做一次）。

        ``make`` 返回 None 表示这台评测机用不了，记下来不再试；抛异常不记，下次重来。"""
        with self._lock:
            making = self._making.setdefault(key, threading.Lock())
        with making:
            with self._lock:
                known = key in self._entries
                size = self._entries.pop(key, None)
                if known:
                    self._entries[key] = size  # 挪到最后：刚用过
            if known and size is None:
                return None
            if known:
                try:
                    return (self.root / key).read_bytes()
                except OSError:
                    log.warning("编译产物 %s 不见了，重做一份", key[:12])
            data = make()
            if data is not None:
                self._store(key, data)
            with self._lock:
                self._entries.pop(key, None)
                self._entries[key] = None if data is None else len(data)
                self._prune()
            return data

    def _store(self, key: str, data: bytes) -> None:
        tmp = self.root / (key + ".part")
        tmp.write_bytes(data)
        os.replace(str(tmp), str(self.root / key))

    def _prune(self) -> None:
        total = sum(size or 0 for size in self._entries.values())
        for key, size in list(self._entries.items())[:-1]:  # 刚放进来的那份不删
            if total <= self.max_bytes:
                return
            if size is None:
                continue
            try:
                (self.root / key).unlink()
            except OSError:
                pass  # 已经不在，或 Windows 上正被读：下次启动会清
            del self._entries[key]
            total -= size
