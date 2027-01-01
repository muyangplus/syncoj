"""管理端：从其他场次选题（§4.16）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import func, select

from ..context import AppContext
from ..errors import ApiError
from ..models import Contest, EventLog, Problem
from ..schemas import ProblemCopyIn, ProblemCopyOut
from ..services import builtin_judge, std_verify
from ..services.problem_copy import copy_problems
from .admin import AdminIdentity, require_admin
from .admin_judge import _check_grader_names
from .admin_problems import _problem_out, _validate_problem_ident, confirm_if_live
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.post("/contests/{contest_id}/problems/copy", response_model=ProblemCopyOut)
def copy_problems_from(
    contest_id: int,
    payload: ProblemCopyIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ProblemCopyOut:
    """把别的场次的题抄进本场次：题目设置、评测设置、数据包、标程、题面与附件。

    排在本场次已有题目之后。标识已被占用或互相重复时 409 ``ident_conflict``（``details.idents``），
    整批不动。
    """
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise ApiError(404, "not_found", "场次不存在")
        found = {
            row.id: row
            for row in session.execute(
                select(Problem).where(Problem.id.in_([item.problem_id for item in payload.items]))
            ).scalars()
        }
        if any(item.problem_id not in found for item in payload.items):
            raise ApiError(404, "not_found", "有题目已被删除，刷新后重选")
        for row in found.values():
            admin.require_contest(row.contest_id)
        if len(found) != len(payload.items):
            raise ApiError(400, "validation_error", "同一道题选了多次")

        taken = set(session.execute(select(Problem.ident).where(Problem.contest_id == contest_id)).scalars())
        order = session.execute(
            select(func.max(Problem.order_index)).where(Problem.contest_id == contest_id)
        ).scalar() or 0
        picked = []
        clashes = []
        for number, item in enumerate(payload.items, 1):
            source = found[item.problem_id]
            ident = _validate_problem_ident(item.ident or source.ident)
            if ident in taken:
                clashes.append(ident)
            taken.add(ident)
            picked.append((source, {"ident": ident, "order_index": order + number}))
        if clashes:
            raise ApiError(409, "ident_conflict", "题目标识已被占用：%s" % "、".join(clashes),
                           details={"idents": clashes})

        rows = copy_problems(session, contest_id, picked)
        for row in rows:
            # 换了标识可能正好和 grader 的文件重名
            _check_grader_names(row, builtin_judge.problem_type_of(row))
            std_verify.refresh(session, row, admin.username)
        confirm_if_live(admin, session, "从其他场次选题", contest_id, [row.ident for row in rows])
        names = dict(session.execute(
            select(Contest.id, Contest.name).where(Contest.id.in_({source.contest_id for source, _ in picked}))
        ).all())
        session.add(EventLog(
            level="info", category="problem_copy", contest_id=contest_id,
            message="从其他场次选题 %d 道：%s" % (len(rows), "、".join(
                "%s（%s「%s」）" % (row.ident, names.get(source.contest_id, ""), source.ident)
                for row, (source, _) in list(zip(rows, picked))[:20])),
        ))
        return ProblemCopyOut(problems=[_problem_out(row, ctx.settings) for row in rows])
