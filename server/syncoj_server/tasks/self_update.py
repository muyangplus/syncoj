"""服务端自更新的后台循环（§7.6）。规则都在 ``services/self_update.py``，这里只管节奏。"""

from __future__ import annotations

import asyncio
import logging

from ..context import AppContext

__all__ = ["run_self_update_loop"]

log = logging.getLogger(__name__)

INTERVAL_SECONDS = 60.0


async def run_self_update_loop(ctx: AppContext) -> None:
    loop = asyncio.get_event_loop()
    try:
        await loop.run_in_executor(None, ctx.updater.resume, ctx)
    except Exception:  # pragma: no cover - 后台任务绝不能把主进程带崩
        log.exception("更新后的收尾失败")
    while True:
        try:
            await asyncio.sleep(INTERVAL_SECONDS)
            await loop.run_in_executor(None, ctx.updater.tick, ctx)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - 同上
            log.exception("检查更新失败，将在下一周期重试")
