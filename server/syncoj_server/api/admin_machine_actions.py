"""管理端：远程操作考试机 —— 打开考生页、启动程序、取调试信息（§7.12）。"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from ..context import AppContext
from ..errors import ApiError
from ..models import Agent, EventLog, utcnow
from ..schemas import (
    MachineActionIn, MachineActionRowOut, MachineAppOut, Page, SimpleAck, slice_page,
)
from ..services import machine_actions, runtime_settings
from .admin import AdminIdentity, require_admin
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.get("/machine-actions/machines", response_model=Page[MachineActionRowOut])
def list_action_machines(
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[MachineActionRowOut]:
    """全部考试机：在不在线、是不是正在比赛、最近一次操作的结果。"""
    with ctx.db.session() as session:
        live = runtime_settings.load(session)
        rows = machine_actions.overview(session, utcnow(), live.offline_after_seconds)
    return slice_page(rows, page)


@router.get("/machine-actions/apps", response_model=Page[MachineAppOut])
def list_machine_apps(
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[MachineAppOut]:
    """能远程启动的程序：各台考试机系统应用菜单里已有的，来自最近一份诊断包。"""
    with ctx.db.session() as session:
        return slice_page(machine_actions.apps(session), page)


@router.post("/machine-actions", response_model=SimpleAck)
def request_machine_action(
    payload: MachineActionIn,
    request: Request,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """让一批考试机在选手的桌面里打开考生页 / 启动程序，或回传一份诊断包。

    下一次心跳时执行。打开网页与程序两分钟内没做成就作废，不会等机器下次开机再弹出来；
    取诊断包会一直等到机器上线。
    """
    now = utcnow()
    with ctx.db.session() as session:
        agents = list(session.execute(
            select(Agent).where(Agent.id.in_(set(payload.agent_ids)), Agent.revoked_at.is_(None))
        ).scalars())
        if not agents:
            raise ApiError(404, "agent_not_found", "这台机器不在台账里")

        if payload.kind == "diagnostics":
            for agent in agents:
                agent.diagnostics_requested_at = now
            label, category = "取调试信息", "diagnostics_request"
        else:
            category = "machine_action"
            app_name = None
            if payload.kind == machine_actions.LAUNCH_APP:
                agents, app_name = _with_app(session, agents, payload.app_id)
            running = machine_actions.running_seats(session)
            busy = [agent for agent in agents if agent.id in running]
            if busy and not payload.during_contest:
                raise ApiError(
                    409, "machine_in_contest",
                    "其中 %d 台正在比赛，窗口会弹到选手正在用的屏幕上" % len(busy),
                    {"count": len(busy)},
                )
            launch = payload.kind == machine_actions.LAUNCH_APP
            machine_actions.request(
                session, agents, payload.kind, now,
                idle_seconds=runtime_settings.load(session).tick_idle_seconds,
                app_id=payload.app_id if launch else None, app_name=app_name,
                player_port=None if launch else _player_port(ctx, request),
            )
            label = machine_actions.LABELS[payload.kind] + ("「%s」" % app_name if app_name else "")
        running_now = machine_actions.running_seats(session)
        admin.confirm(
            "远程操作考试机：%s" % label,
            machines=["%s（#%d）" % (machine_actions.name_of(agent), agent.id) for agent in agents],
            counts={"正在比赛的机器": sum(1 for agent in agents if agent.id in running_now)},
        )
        only = agents[0] if len(agents) == 1 else None
        session.add(EventLog(
            level="info", category=category, agent_id=only.id if only else None,
            message="%s：%s（由 %s 发起）" % (
                label, machine_actions.name_of(only) if only else "%d 台考试机" % len(agents),
                admin.username,
            ),
            meta_json=json.dumps({"agent_ids": sorted(agent.id for agent in agents)}),
        ))
        count = len(agents)
    return SimpleAck(ok=True, detail="%s：已通知 %d 台，下次心跳时执行" % (label, count))


def _with_app(session, agents, app_id):
    """只留下装了这个程序的机器。清单之外的 id 到这里就停住，不往机器上发。"""
    app = next((item for item in machine_actions.apps(session) if item.id == app_id), None)
    chosen = [agent for agent in agents if app is not None and agent.id in app.agent_ids]
    if app is None or not chosen:
        raise ApiError(409, "app_not_installed", "所选机器上都没有这个程序")
    return chosen, app.name


def _player_port(ctx: AppContext, request: Request):
    """公开端口真的开着才给。配了对外地址（反向代理、端口映射）时端口对不上，用机器连的那个。"""
    if ctx.settings.public_url:
        return None
    return getattr(request.app.state, "public_port", None) or None
