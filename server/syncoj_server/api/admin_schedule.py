"""管理端：定时下发（§5.8）。到点的判断在 ``services/deploy_schedule.py``，这里只管建、列、撤。"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends
from sqlalchemy import select

from ..context import AppContext
from ..errors import ApiError
from ..models import (
    Asset,
    Contest,
    ContestStatus,
    DeploySchedule,
    EventLog,
    iso_utc,
    utcnow,
)
from ..schemas import DeployScheduleCreate, DeployScheduleOut, Page, SimpleAck, slice_page
from ..services import deploy_schedule
from ..timeutil import to_display
from .admin import AdminIdentity, _parse_iso, require_admin, require_confirm
from .admin_deploys import _deploy_dest_dir, _resolve_target_players
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _clock(value) -> str:
    """带日期的显示时间：日期填错和钟点填错一样会泄题，回执与审计两样都要写。"""
    return to_display(value).strftime("%Y-%m-%d %H:%M")


def _target_desc(schedule: DeploySchedule) -> str:
    if schedule.target_kind == "all":
        return "全员"
    if schedule.target_kind == "group":
        return "分组「%s」" % schedule.target_group
    return "指定 %d 人" % len(deploy_schedule.player_ids(schedule))


def _out(schedule: DeploySchedule, contest: Contest, asset: Asset) -> DeployScheduleOut:
    release_at = deploy_schedule.effective_release_at(schedule, contest)
    return DeployScheduleOut(
        id=schedule.id,
        contest_id=schedule.contest_id,
        asset_id=schedule.asset_id,
        filename=asset.filename,
        size=int(asset.size),
        target_kind=schedule.target_kind,
        target_desc=_target_desc(schedule),
        dest_dir=schedule.dest_dir,
        mode=schedule.mode,
        anchor=schedule.anchor,
        offset_minutes=int(schedule.offset_minutes or 0),
        release_at=iso_utc(release_at),
        before_start=bool(
            release_at is not None
            and contest.starts_at is not None
            and release_at < contest.starts_at
        ),
        hold_reason=schedule.hold_reason,
        created_at=iso_utc(schedule.created_at) or "",
    )


@router.post("/contests/{contest_id}/deploy-schedules", response_model=DeployScheduleOut)
def create_deploy_schedule(
    contest_id: int,
    payload: DeployScheduleCreate,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> DeployScheduleOut:
    """排一次定时下发。早于开考的固定时间要原样输入场次标识。"""
    dest_dir = _deploy_dest_dir(payload)
    release_at = _parse_iso(payload.release_at, "下发时间") if payload.anchor == "at" else None

    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise ApiError(404, "not_found", "场次不存在")
        if contest.status in (ContestStatus.CLOSED, ContestStatus.ARCHIVED):
            raise ApiError(409, "conflict", "场次「%s」已经结束，不能再排定时下发" % contest.name)
        asset = session.get(Asset, payload.asset_id)
        if asset is None or asset.contest_id != contest_id:
            raise ApiError(404, "not_found", "资源不存在或不属于本场次")
        players = _resolve_target_players(session, contest_id, payload)
        if not players:
            raise ApiError(400, "bad_request", "下发目标为空，没有匹配到任何选手")

        schedule = DeploySchedule(
            contest_id=contest_id,
            asset_id=asset.id,
            target_kind=payload.target_kind,
            player_ids_json=(
                json.dumps(sorted(set(payload.player_ids)))
                if payload.target_kind == "player" else None
            ),
            target_group=payload.target_group if payload.target_kind == "group" else None,
            dest_dir=dest_dir,
            mode=payload.mode,
            anchor=payload.anchor,
            offset_minutes=payload.offset_minutes if payload.anchor == "start" else 0,
            release_at=release_at,
            had_start=contest.starts_at is not None,
        )
        _check_time(schedule, contest, payload.confirm_before_start)
        session.add(schedule)
        session.flush()
        effective = deploy_schedule.effective_release_at(schedule, contest)
        admin.confirm(
            "定时下发", contests=[contest.slug], players=[player.player_no for player in players],
            changes=["%s 下发「%s」到 %s" % (iso_utc(effective), asset.filename, dest_dir)],
            typed=payload.confirm_before_start, state=asset.sha256,
        )
        session.add(
            EventLog(
                level="info",
                category="deploy_scheduled",
                contest_id=contest_id,
                message="定时下发 %s 给%s，时间 %s%s"
                % (
                    asset.filename,
                    _target_desc(schedule),
                    _clock(effective),
                    "（已确认早于开考）" if schedule.early_ok_start is not None else "",
                ),
            )
        )
        return _out(schedule, contest, asset)


def _check_time(schedule: DeploySchedule, contest: Contest, confirm) -> None:
    """时间填错的几种样子都在这里挡下：过去、晚于结束、早于开考。"""
    if schedule.anchor == "start" and contest.starts_at is None:
        raise ApiError(400, "release_time_invalid", "场次没有设开考时间，不能跟随开考下发")
    if schedule.anchor == "at" and schedule.release_at is None:
        raise ApiError(400, "release_time_invalid", "请填写下发时间")

    planned = (
        schedule.release_at
        if schedule.anchor == "at"
        else deploy_schedule.effective_release_at(schedule, contest)
    )
    details = {
        "release_at": iso_utc(planned),
        "starts_at": iso_utc(contest.starts_at),
        "ends_at": iso_utc(contest.ends_at),
    }
    if planned <= utcnow():
        # 不当成"立即下发"：上午 / 下午或日期填错时，立即发出去正是最坏的结果
        raise ApiError(
            400, "release_time_invalid", "下发时间 %s 已经过去" % _clock(planned), details
        )
    if contest.ends_at is not None and planned >= contest.ends_at:
        raise ApiError(
            400,
            "release_time_invalid",
            "下发时间 %s 不早于结束时间 %s" % (_clock(planned), _clock(contest.ends_at)),
            details,
        )
    if contest.starts_at is not None and planned < contest.starts_at:
        if confirm is None:
            raise ApiError(
                409,
                "release_before_start",
                "下发时间 %s 早于开考时间 %s，会提前泄题。确实要提前发，请输入场次标识确认"
                % (_clock(planned), _clock(contest.starts_at)),
                details,
            )
        require_confirm(contest.slug, confirm, "场次标识")
        schedule.early_ok_start = contest.starts_at


@router.get("/contests/{contest_id}/deploy-schedules", response_model=Page[DeployScheduleOut])
def list_deploy_schedules(
    contest_id: int,
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[DeployScheduleOut]:
    """还没发出的定时下发，先到点的在前。发出后转成下发任务，不再列在这里。"""
    with ctx.db.session() as session:
        rows = session.execute(
            select(DeploySchedule, Contest, Asset)
            .join(Contest, DeploySchedule.contest_id == Contest.id)
            .join(Asset, DeploySchedule.asset_id == Asset.id)
            .where(DeploySchedule.contest_id == contest_id)
        ).all()
        items = [_out(*row) for row in rows]
        items.sort(key=lambda item: (item.release_at is None, item.release_at or "", item.id))
        return slice_page(items, page)


@router.delete("/deploy-schedules/{schedule_id}", response_model=SimpleAck)
def delete_deploy_schedule(
    schedule_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """撤销定时下发。已经发出的回 409 —— 不能让教师以为拦下来了。"""
    with ctx.db.session() as session:
        schedule = session.get(DeploySchedule, schedule_id)
        contest_id = schedule.contest_id if schedule is not None else None
        filename = schedule.asset.filename if schedule is not None else ""
        if schedule is None or not deploy_schedule.claim(session, schedule_id):
            raise ApiError(409, "conflict", "这条定时下发已经发出或撤销，请看下发任务")
        admin.confirm("撤销定时下发", changes=["撤销「%s」的定时下发" % filename])
        session.add(
            EventLog(
                level="info",
                category="deploy_schedule_cancelled",
                contest_id=contest_id,
                message="撤销定时下发「%s」" % filename,
            )
        )
    return SimpleAck(ok=True, detail="已撤销定时下发「%s」" % filename)
