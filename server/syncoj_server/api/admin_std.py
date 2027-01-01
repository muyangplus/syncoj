"""管理端：标程与验题（§12.18）。"""

from __future__ import annotations

from pathlib import PurePosixPath

from fastapi import APIRouter, Depends, File, UploadFile
from sqlalchemy import select

from ..context import AppContext
from ..errors import ApiError
from ..judging.languages import LANGUAGES
from ..models import Contest, ContestStatus, EventLog, Problem
from ..schemas import BuiltinJudgeQueuedOut, Page, ProblemOut, StdVerifyIn, StdVerifyOut, slice_page
from ..services import disk, std_verify
from ..storage import BlobTooLarge
from .admin import AdminIdentity, _reclaim_blobs, require_admin
from .admin_judge import _load_problem
from .admin_problems import _problem_out, confirm_if_live
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

MAX_STD_BYTES = 1024 * 1024


@router.post("/problems/{problem_id}/std", response_model=ProblemOut)
def upload_std(
    problem_id: int,
    file: UploadFile = File(...),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ProblemOut:
    """上传标程（C / C++ / Python / Java / Kotlin 源文件，≤ 1 MB），替换原来的。题目有数据包、比赛没在进行时马上排一次验题。"""
    name = PurePosixPath((file.filename or "").replace("\\", "/")).name
    suffix = PurePosixPath(name).suffix.lower()
    if suffix not in LANGUAGES:
        raise ApiError(400, "validation_error", "标程要是 %s 文件" % " / ".join(sorted(LANGUAGES)))
    # 截短时留住后缀：评测机按它认语言
    name = name[: -len(suffix)][: 255 - len(suffix)] + suffix
    with ctx.db.session() as session:
        _load_problem(session, problem_id)
    disk.ensure_room(ctx, file.size)
    try:
        sha256, size = ctx.blobs.put_stream(file.file, max_bytes=MAX_STD_BYTES)
    except BlobTooLarge as exc:
        raise ApiError(413, "payload_too_large", str(exc))
    if not size:
        _reclaim_blobs(ctx, [sha256])
        raise ApiError(400, "validation_error", "标程是空文件")
    try:
        with ctx.db.session() as session:
            row = _load_problem(session, problem_id)
            old = row.std_sha256
            confirm_if_live(
                admin, session, "上传标程", row.contest_id, [row.ident],
                changes=["标程：%s → %s" % (row.std_name or "无", name)], state=old,
            )
            row.std_sha256, row.std_name, row.std_size = sha256, name, size
            session.flush()
            std_verify.refresh(session, row, admin.username)
            out = _problem_out(row, ctx.settings)
    except ApiError:
        _reclaim_blobs(ctx, [sha256])
        raise
    if old != sha256:
        _reclaim_blobs(ctx, [old])
    return out


@router.delete("/problems/{problem_id}/std", response_model=ProblemOut)
def delete_std(
    problem_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ProblemOut:
    """删除标程，连同它的验题结果。"""
    with ctx.db.session() as session:
        row = _load_problem(session, problem_id)
        old = row.std_sha256
        admin.confirm("删除标程", problems=[row.ident], changes=["删除 %s" % (row.std_name or "（没有标程）")], state=old)
        row.std_sha256 = row.std_name = row.std_size = None
        std_verify.forget(session, row.contest_id, [row.ident])
        session.flush()
        out = _problem_out(row, ctx.settings)
    _reclaim_blobs(ctx, [old])
    return out


def _problems(session, contest_id: int):
    return list(session.execute(
        select(Problem).where(Problem.contest_id == contest_id).order_by(Problem.order_index, Problem.ident)
    ).scalars())


@router.get("/contests/{contest_id}/judge/verify", response_model=Page[StdVerifyOut])
def list_std_verify(
    contest_id: int,
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[StdVerifyOut]:
    """各题的验题结果。只含自带评测的题，提交答案题除外。"""
    with ctx.db.session() as session:
        rows = std_verify.results(session, contest_id, _problems(session, contest_id))
        return slice_page([result for _, result in rows], page)


@router.post("/contests/{contest_id}/judge/verify", response_model=BuiltinJudgeQueuedOut)
def queue_std_verify(
    contest_id: int,
    payload: StdVerifyIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> BuiltinJudgeQueuedOut:
    """用标程跑一遍数据：指定的题，或全部有标程和数据包的题。总是真跑，不复用旧结果。"""
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise ApiError(404, "not_found", "场次不存在")
        if contest.status == ContestStatus.ARCHIVED:
            raise ApiError(409, "contest_archived", "场次已归档，取消归档后再验题")
        rows = _problems(session, contest_id)
        if payload.problem:
            rows = [row for row in rows if row.ident == payload.problem]
            if not rows:
                raise ApiError(404, "not_found", "题目不存在")
        rows = [row for row in rows if std_verify.verifiable(row)]
        if not rows:
            raise ApiError(400, "validation_error", "没有可验的题：要用自带评测、有数据包和标程")
        idents = [row.ident for row in rows]
        queued = std_verify.enqueue(session, contest_id, rows, admin.username)
        session.add(EventLog(
            level="info", category="judge_verify", contest_id=contest_id,
            message="标程验题 %d 道（%s）" % (queued, "、".join(idents)),
        ))
    return BuiltinJudgeQueuedOut(queued=queued, problems=idents)
