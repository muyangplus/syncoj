"""管理端：题目的题面与附件（ADR-0021）。随原生题目包导入，这里只列出、下载、删除。

只在管理端：考生页与评测机的接口都不提供这些文件。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import func, select

from ..context import AppContext
from ..errors import ApiError
from ..models import Problem, ProblemFile
from ..schemas import ProblemFileListOut, ProblemFileOut, SimpleAck
from .admin import AdminIdentity, _reclaim_blobs, require_admin
from .attachments import blob_response
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _load(session, problem_id: int, file_id: int) -> ProblemFile:
    row = session.get(ProblemFile, file_id)
    if row is None or row.problem_id != problem_id:
        raise ApiError(404, "not_found", "文件不存在")
    return row


@router.get("/problems/{problem_id}/files", response_model=ProblemFileListOut)
def list_problem_files(
    problem_id: int,
    limit: int = Query(default=500, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ProblemFileListOut:
    """题目的题面与附件：题面在前，按路径排序。"""
    with ctx.db.session() as session:
        if session.get(Problem, problem_id) is None:
            raise ApiError(404, "not_found", "题目不存在")
        where = ProblemFile.problem_id == problem_id
        rows = session.execute(
            select(ProblemFile).where(where)
            .order_by(ProblemFile.kind.desc(), ProblemFile.path).limit(limit).offset(offset)
        ).scalars()
        return ProblemFileListOut(
            items=[ProblemFileOut(id=r.id, kind=r.kind, path=r.path, size=int(r.size), sha256=r.sha256) for r in rows],
            total=session.execute(select(func.count()).select_from(ProblemFile).where(where)).scalar() or 0,
            limit=limit, offset=offset,
        )


@router.get("/problems/{problem_id}/files/{file_id}")
def download_problem_file(
    problem_id: int,
    file_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Response:
    """下载一个题面 / 附件文件（字节不变，一律当附件下载，不在浏览器里打开）。"""
    with ctx.db.session() as session:
        row = _load(session, problem_id, file_id)
        sha256, name = row.sha256, row.path.rsplit("/", 1)[-1]
    if not ctx.blobs.has(sha256):
        raise ApiError(404, "not_found", "文件内容不在了")
    return blob_response(ctx, sha256, name)


@router.delete("/problems/{problem_id}/files/{file_id}", response_model=SimpleAck)
def delete_problem_file(
    problem_id: int,
    file_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """删除一个题面 / 附件文件，不可恢复。"""
    with ctx.db.session() as session:
        row = _load(session, problem_id, file_id)
        sha256, path = row.sha256, row.path
        problem = session.get(Problem, problem_id)
        admin.confirm("删除题面或附件", problems=[problem.ident], changes=["删除 %s" % path], state=sha256)
        session.delete(row)
    _reclaim_blobs(ctx, [sha256])
    return SimpleAck(ok=True, detail="已删除 %s" % path)
