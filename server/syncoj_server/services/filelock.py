"""跨进程的独占锁：进程退出（包括崩溃）时由系统释放，不会留下要人手工删的锁文件。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

__all__ = ["FileLock"]


class FileLock:
    """``acquire()`` 不等待：拿不到立即返回 ``False``。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fd: Optional[int] = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":  # pragma: no cover - Windows
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self) -> None:
        # 关掉描述符就放锁；文件留着（删掉的话，另一个进程可能正锁着同名的旧文件）
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
