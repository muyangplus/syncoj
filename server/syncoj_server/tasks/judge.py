"""评测成绩的后台扫描。

为什么不做成"文件变化就触发"
------------------------------
inotify 监听评测输出目录看起来更实时，但引入三个问题：跨平台差异、目录被整体
替换时事件丢失、以及递归 watch 的 fd 开销。而成绩回写本身对延迟完全不敏感 ——
教师在 LemonLime 里点完"评测"，几秒后界面上出现成绩，和十几秒后出现，体验上
没有区别。周期性扫描因此是更划算的选择。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Set

from sqlalchemy import select

from ..context import AppContext
from ..models import Contest, ContestStatus
from ..services.judge import SCAN_LOCK, scan_contest_results

__all__ = ["run_judge_scan_loop", "scan_all_contests"]

log = logging.getLogger(__name__)


async def run_judge_scan_loop(ctx: AppContext) -> None:
    interval = max(2.0, ctx.settings.judge_scan_interval)
    while True:
        try:
            await asyncio.sleep(interval)
            await asyncio.get_event_loop().run_in_executor(None, scan_all_contests, ctx)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - 后台任务绝不能把主进程带崩
            log.exception("成绩扫描失败，将在下一周期重试")


def scan_all_contests(ctx: AppContext, force: bool = False) -> int:
    """扫描所有未归档场次的结果目录，返回更新的条数。

    **每个场次一个短事务**：曾经一个会话扫完所有场次，第一个有变更的场次 flush
    之后，SQLite 的写锁一直持有到最后一个场次扫完（期间还在遍历目录、读文件），
    把心跳、上传、管理端写操作都挡在 busy_timeout 上。与"重新扫描"接口共用
    ``SCAN_LOCK``。
    """
    dirty: Set[int] = set()
    pending = getattr(ctx, "judge_dirty_contests", None)
    if pending:
        dirty = set(pending)
        pending.difference_update(dirty)
    with ctx.db.session() as session:
        contests = [
            (contest.id, contest.slug)
            for contest in session.execute(
                select(Contest).where(
                    Contest.status != ContestStatus.ARCHIVED,
                    (Contest.status != ContestStatus.CLOSED) | Contest.id.in_(sorted(dirty) or [-1]),
                )
            ).scalars()
        ]

    updated = 0
    for contest_id, slug in contests:
        try:
            with SCAN_LOCK, ctx.db.session() as session:
                contest = session.get(Contest, contest_id)
                if contest is None:
                    continue
                report = scan_contest_results(session, ctx.settings, contest, force=force)
            if report.unsettled:
                # 有结果文件刚写过：已结束的场次平时不扫，记下来下一轮再读一遍
                ctx.judge_dirty_contests.add(contest_id)
        except Exception as exc:  # pragma: no cover - 单个场次出错不影响其他
            log.exception("扫描场次 %s 的成绩失败: %s", slug, exc)
            if contest_id in dirty:
                # 标记开头就取走了：不放回去，已结束的场次不会再扫，考后重评的成绩就进不了矩阵
                ctx.judge_dirty_contests.add(contest_id)
            continue
        if report.parsed or report.unparsed:
            log.info(
                "场次 %s 成绩扫描：解析 %d、未解析 %d、未变化 %d",
                slug, report.parsed, report.unparsed, report.unchanged,
            )
        updated += report.parsed + report.unparsed
    return updated
