"""管理端：考后清理考试机（§4.17）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ..context import AppContext
from ..errors import ApiError
from ..models import Contest, MachineCleanup, Player, utcnow
from ..schemas import CleanupAllowIn, CleanupOut, CleanupStartIn, SimpleAck
from ..services import cleanup
from .admin import AdminIdentity, require_admin, require_confirm
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _finished_contest(session, contest_id: int) -> Contest:
    contest = _contest(session, contest_id)
    if contest.status not in cleanup.FINISHED:
        raise ApiError(409, "contest_not_finished", "场次「%s」还没有结束，不能清理考试机" % contest.name)
    return contest


def _contest(session, contest_id: int) -> Contest:
    contest = session.get(Contest, contest_id)
    if contest is None:
        raise ApiError(404, "not_found", "场次不存在")
    return contest


@router.get("/contests/{contest_id}/cleanup", response_model=CleanupOut)
def contest_cleanup(
    contest_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> CleanupOut:
    """这一场用过的机器：代码收齐没有、清理到哪一步。只读。"""
    with ctx.db.session() as session:
        return cleanup.overview(ctx, session, _contest(session, contest_id), utcnow())


@router.post("/contests/{contest_id}/cleanup", response_model=SimpleAck)
def start_cleanup(
    contest_id: int,
    payload: CleanupStartIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """删掉考试机上的选手目录和下发文件，不可撤销；场次结束后才能用，要原样输入场次名称。

    机器动手前自己核对：有服务端没存下的代码就一个文件都不删，报回来等确认。
    """
    with ctx.db.session() as session:
        contest = _finished_contest(session, contest_id)
        require_confirm(contest.name, payload.confirm, "场次名称")
        count = cleanup.start(
            session, contest, utcnow(), discard_extras=payload.discard_extras,
            agent_ids=payload.agent_ids, operator=admin.username,
        )
    if not count:
        raise ApiError(409, "nothing_to_clean", "没有需要清理的考试机")
    return SimpleAck(ok=True, detail="已要求 %d 台考试机清理" % count)


@router.post("/contests/{contest_id}/cleanup/cancel", response_model=SimpleAck)
def cancel_cleanup(
    contest_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """撤下还没执行的清理；已经删掉的找不回来。"""
    with ctx.db.session() as session:
        count = cleanup.cancel(session, _contest(session, contest_id), admin.username)
    return SimpleAck(ok=True, detail="已取消 %d 台考试机的清理" % count)


@router.post("/cleanups/{cleanup_id}/allow", response_model=SimpleAck)
def allow_cleanup(
    cleanup_id: int,
    payload: CleanupAllowIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """同意丢弃这台机器报回的未回收文件，不可撤销；要原样输入考号。

    只放行清单上那几份内容：机器重新核对时又出现别的，仍然不删。
    """
    with ctx.db.session() as session:
        row = session.get(MachineCleanup, cleanup_id)
        player = session.get(Player, row.player_id) if row is not None else None
        if row is None or player is None:
            raise ApiError(404, "not_found", "清理记录不存在")
        _finished_contest(session, player.contest_id)
        if row.state != cleanup.BLOCKED:
            raise ApiError(409, "cleanup_not_blocked", "这台机器没有等待确认的文件")
        require_confirm(player.player_no, payload.confirm, "考号")
        count = cleanup.allow(session, row, player, utcnow(), admin.username)
    return SimpleAck(ok=True, detail="已同意丢弃 %d 个文件，机器会重新核对后清理" % count)
