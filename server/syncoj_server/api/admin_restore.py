"""管理端：把已回收的代码恢复到选手现在的机器（§4.11）。换机时自动进行，这里是手动触发。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from ..context import AppContext
from ..errors import ApiError
from ..models import CodeRestore, Contest, EventLog, Player, utcnow
from ..schemas import CodeRestoreIn, CodeRestoreOut
from ..services import bindings as agent_bindings
from ..services import code_restore, upload
from .admin import AdminIdentity, require_admin
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.post("/players/{player_id}/restore-code", response_model=CodeRestoreOut)
def restore_code(
    player_id: int,
    payload: CodeRestoreIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> CodeRestoreOut:
    """把这名选手已回收的最新代码发到他现在的机器；机器下一次心跳时开始。

    只补缺的和旧的：机器上改过的同名文件保留。场次时间窗之外不收也不发代码，409。
    """
    now = utcnow()
    with ctx.db.session() as session:
        player = session.get(Player, player_id)
        contest = session.get(Contest, player.contest_id) if player is not None else None
        if player is None or contest is None:
            raise HTTPException(status_code=404, detail="选手不存在")
        if not any(row.id == player_id for _, _, row in agent_bindings.agents_in_contest(session, contest)):
            raise ApiError(409, "player_no_machine", "%s 还没有配对机器" % player.player_no)
        closed = upload.window_violation(contest, now, player)
        if closed is not None:
            raise ApiError(closed.status_code, closed.code, closed.detail, closed.details)
        count = code_restore.request(session, player_id, now, include_deleted=payload.include_deleted)
        if not count:
            raise ApiError(409, "nothing_to_restore", "%s 没有可恢复的代码" % player.player_no)
        admin.confirm("把已回收的代码发到选手的机器", players=[player.player_no], counts={"代码文件": count})
        session.add(
            EventLog(
                level="info", category="code_restore", contest_id=contest.id, player_id=player_id,
                message="%s 要求恢复 %s 的 %d 个代码文件" % (admin.username, player.player_no, count),
            )
        )
        session.flush()
        result = code_restore.summary(session.get(CodeRestore, player_id))
    assert result is not None  # 上面刚列好清单
    return result
