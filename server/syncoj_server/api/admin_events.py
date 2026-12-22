"""审计日志。"""

from __future__ import annotations

import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select

from ..context import AppContext
from ..models import Contest, EventLog, Player, utcnow
from ..schemas import GLOBAL_CONFIRM, ConfirmIn, EventOut, Page, SimpleAck, page_of
from .admin import AdminIdentity, _bulk_delete, _iso, require_admin, require_confirm
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.get("/events", response_model=Page[EventOut])
def list_all_events(
    page: PageParams = Depends(),
    level: Optional[str] = None,
    category: Optional[str] = None,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[EventOut]:
    """不按场次过滤的审计事件。

    有些事件**根本不属于任何场次**，而它们恰恰是最需要被看到的：
    "有机器用统一密钥注册上来了"、"某台机器报的硬件指纹与一台**在线**机器相同"。
    注册发生在配对之前，那台机器那时还没有场次归属 —— 如果只能按场次查，
    这些告警会写进库然后永远没人看见。那和没记录没有区别。
    """
    with ctx.db.session() as session:
        filters = []
        if level:
            filters.append(EventLog.level == level)
        if category:
            filters.append(EventLog.category == category)

        total = session.execute(
            select(func.count(EventLog.id)).where(*filters)
        ).scalar_one()
        stmt = (
            select(EventLog, Player.player_no)
            .outerjoin(Player, EventLog.player_id == Player.id)
            .where(*filters)
            .order_by(EventLog.id.desc())
            .limit(page.limit)
            .offset(page.offset)
        )
        items = [_event_out(row, player_no) for row, player_no in session.execute(stmt)]
        return page_of(items, total, page)


@router.get("/contests/{contest_id}/events", response_model=Page[EventOut])
def list_events(
    contest_id: int,
    page: PageParams = Depends(),
    category: Optional[str] = None,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[EventOut]:
    with ctx.db.session() as session:
        filters = [EventLog.contest_id == contest_id]
        if category:
            filters.append(EventLog.category == category)

        total = session.execute(
            select(func.count(EventLog.id)).where(*filters)
        ).scalar_one()
        stmt = (
            select(EventLog, Player.player_no)
            .outerjoin(Player, EventLog.player_id == Player.id)
            .where(*filters)
            .order_by(EventLog.id.desc())
            .limit(page.limit)
            .offset(page.offset)
        )
        items = [_event_out(row, player_no) for row, player_no in session.execute(stmt)]
        return page_of(items, total, page)


@router.post("/events/clear", response_model=SimpleAck)
def clear_events(
    payload: ConfirmIn,
    contest_id: Optional[int] = None,
    level: Optional[str] = None,
    older_than_days: Optional[int] = None,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """清空审计日志。

    ``older_than_days`` 是**推荐用法**：日志的价值在于事后回看，
    一把全清掉很容易把"三天前那台机器为什么掉线"的唯一线索抹掉。
    界面上的默认值就填一个天数，而不是"全部"。

    ``contest_id`` 留空表示所有场次（含不属于任何场次的那批全局事件，
    比如统一密钥注册与克隆告警）。

    确认内容跟着**范围**走：指定了场次就输场次 slug，全局清空则输 ``all`` ——
    因为这次删的不是某一个对象，而是"这一片日志"，输入名字才有意义。
    """
    from datetime import timedelta

    with ctx.db.session() as session:
        if contest_id is not None:
            contest = session.get(Contest, contest_id)
            if contest is None:
                raise HTTPException(status_code=404, detail="场次不存在")
            require_confirm(contest.slug, payload.confirm, "场次标识")
        else:
            require_confirm(GLOBAL_CONFIRM, payload.confirm, "清空确认")

        conditions = []
        if contest_id is not None:
            conditions.append(EventLog.contest_id == contest_id)
        if level:
            conditions.append(EventLog.level == level)
        if older_than_days is not None:
            cutoff = utcnow() - timedelta(days=max(0, older_than_days))
            conditions.append(EventLog.ts < cutoff)

        # 审计日志动辄几十万行，逐行载入再删能把一次清理拖上几分钟
        removed = _bulk_delete(session, EventLog, *conditions)
        if removed:
            # 记一条"谁清的"—— 否则日志被清这件事本身没有痕迹
            session.add(
                EventLog(
                    level="warning",
                    category="events_clear",
                    message="清理审计日志 %d 条（场次=%s，级别=%s，早于 %s 天）"
                    % (
                        removed,
                        contest_id if contest_id is not None else "全部",
                        level or "全部",
                        older_than_days if older_than_days is not None else "不限",
                    ),
                )
            )

    return SimpleAck(ok=True, detail="已清理 %d 条审计日志" % removed)


def _event_out(row: EventLog, player_no: Optional[str]) -> EventOut:
    meta = None
    if row.meta_json:
        try:
            meta = json.loads(row.meta_json)
        except ValueError:
            meta = {"_raw": row.meta_json[:500]}
    return EventOut(
        id=row.id,
        ts=_iso(row.ts) or "",
        level=row.level,
        category=row.category,
        player_no=player_no,
        message=row.message,
        meta=meta,
    )
