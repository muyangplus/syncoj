"""管理端：手工补交代码（§4.14）。规则在 ``services/manual_submit.py``。"""

from __future__ import annotations

from typing import Dict, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import func, select

from ..context import AppContext
from ..errors import ApiError
from ..models import Player, SourceFile, SourceVersion, utcnow
from ..paths import PathValidationError, validate_relpath
from ..schemas import ManualSubmitOut, ManualSubmitPreviewIn, ManualSubmitPreviewItem, ManualSubmitPreviewOut
from ..services import manual_submit, problem_rules, upload
from .admin import AdminIdentity, _iso, require_admin
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.post("/contests/{contest_id}/manual-submit/preview", response_model=ManualSubmitPreviewOut)
def preview_manual_submit(
    contest_id: int,
    payload: ManualSubmitPreviewIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ManualSubmitPreviewOut:
    """这些文件会放到哪、归哪道题、会不会替换已收到的代码。只读，不收文件内容。"""
    with ctx.db.session() as session:
        player = session.get(Player, payload.player_id)
        if player is None or player.contest_id != contest_id:
            raise ApiError(404, "not_found", "选手不在本场次")
        rules = problem_rules.rules_for(session, contest_id, ctx.settings)
        received = {
            path: at for path, at in session.execute(
                select(SourceVersion.rel_path, func.max(SourceVersion.received_at))
                .where(SourceVersion.player_id == player.id)
                .group_by(SourceVersion.rel_path)
            )
        }
        stored: Dict[str, SourceFile] = {
            row.rel_path: row for row in session.execute(
                select(SourceFile).where(
                    SourceFile.player_id == player.id, SourceFile.content_stored.is_(True)
                )
            ).scalars()
        }
        items = []
        for name in payload.names:
            path, ident = manual_submit.suggest_path(name, player.player_no, rules)
            error = None
            try:
                path = validate_relpath(path, max_length=ctx.settings.max_relpath_length)
            except PathValidationError as exc:
                error = str(exc)
            else:
                if rules and ident is None:
                    error = "不属于任何题目"
            row = stored.get(path)
            items.append(ManualSubmitPreviewItem(
                name=name, path=path, problem=ident, error=error,
                current_size=int(row.size or 0) if row is not None else None,
                current_received_at=_iso(received.get(path)) if row is not None else None,
            ))
    return ManualSubmitPreviewOut(items=items)


@router.post("/contests/{contest_id}/manual-submit", response_model=ManualSubmitOut)
def submit_manual_code(
    contest_id: int,
    player_id: int = Form(...),
    path: str = Form(..., description="选手目录里的相对路径"),
    file: UploadFile = File(...),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ManualSubmitOut:
    """把一个文件补进这名选手的代码，成为当前版本；被替换的那一版留在版本历史里。

    不受考试时间限制。归不到题目的路径 400 ``path_unmatched``，已归档的场次 409
    ``contest_archived``。
    """
    def confirm(player_no: str, rel_path: str, ident: Optional[str], replaced: Optional[str]) -> None:
        admin.confirm(
            "补交代码", players=[player_no], problems=[ident] if ident else [],
            changes=["%s %s" % ("替换" if replaced else "新增", rel_path)], state=replaced,
        )

    try:
        done = manual_submit.submit(
            ctx, contest_id, player_id, path, file.file, admin.username, utcnow(), confirm
        )
    except upload.UploadRejected as exc:
        if exc.code is None:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)
        raise ApiError(exc.status_code, exc.code, exc.detail, exc.details)
    return ManualSubmitOut(
        path=done.path, sha256=done.sha256, size=done.size, revision=done.revision,
        problem=done.problem, unchanged=done.unchanged, judge_queued=done.judge_queued,
    )
