"""存储相关的后台循环：磁盘余量（§7.8）与定时备份（§7.7）。规则在 ``services/`` 里，这里只管节奏。"""

from __future__ import annotations

import asyncio
import logging

from ..context import AppContext

__all__ = ["run_storage_loop"]

log = logging.getLogger(__name__)

INTERVAL_SECONDS = 60.0


async def run_storage_loop(ctx: AppContext) -> None:
    loop = asyncio.get_event_loop()

    async def watch_disk() -> None:
        await loop.run_in_executor(None, ctx.disk_watch.check, ctx)

    async def back_up() -> None:
        await asyncio.sleep(INTERVAL_SECONDS)  # 刚启动时先让机器连上来
        while True:
            await _guard(loop.run_in_executor(None, ctx.backup.tick, ctx), "定时备份")
            await asyncio.sleep(INTERVAL_SECONDS)

    # 分开跑：第一份备份可能要拷很久，这期间磁盘余量照样要看
    backup = asyncio.ensure_future(back_up())
    try:
        while True:
            await _guard(watch_disk(), "检查磁盘余量")
            await asyncio.sleep(INTERVAL_SECONDS)
    finally:
        backup.cancel()


async def _guard(work, what: str) -> None:
    try:
        await work
    except asyncio.CancelledError:
        raise
    except Exception:  # pragma: no cover - 后台任务绝不能把主进程带崩
        log.exception("%s失败，将在下一周期重试", what)
