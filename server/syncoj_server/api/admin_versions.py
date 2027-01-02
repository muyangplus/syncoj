"""管理端：取一版代码的原文、对比同一名选手的两版代码（§12.17）。版本列表在 ``admin_judge.py``。"""

from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response

from ..context import AppContext
from ..errors import ApiError
from ..models import Player, SourceVersion
from ..schemas import DiffChangeOut, VersionDiffOut
from ..services import code_diff
from .admin import AdminIdentity, require_admin
from .attachments import blob_response
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.get("/contests/{contest_id}/judge/versions/{version_id}/content")
def download_source_version(
    contest_id: int,
    version_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Response:
    """一版代码的原文，逐字节与选手交的相同（不转码：老代码里常有 GBK 注释）。没评测过的版本也能取。

    对外稳定接口：有 ``read_results`` 权限的访问令牌也能调。内容已不在服务端 410。
    """
    with ctx.db.session() as session:
        version = session.get(SourceVersion, version_id)
        player = session.get(Player, version.player_id) if version is not None else None
        if version is None or player is None or player.contest_id != contest_id:
            raise ApiError(404, "not_found", "这个版本不在本场次")
        sha256, rel_path = version.sha256, version.rel_path
    if not ctx.blobs.has(sha256):
        raise ApiError(410, "gone", "这一版代码的内容已不在服务端")
    return blob_response(ctx, sha256, rel_path.rsplit("/", 1)[-1], fallback="code.txt")


@router.get("/contests/{contest_id}/judge/versions/diff", response_model=VersionDiffOut)
def diff_source_versions(
    contest_id: int,
    base: int = Query(..., description="旧版的版本 id"),
    target: int = Query(..., description="新版的版本 id"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> VersionDiffOut:
    """两版代码的全文与不同的行。只差换行符的行不算不同。

    两版必须是同一名选手的（比两个人的代码用「代码相似度」）。文件过大 413，内容已不在
    服务端 410，认不出文字编码 422 ``encoding_unknown``。
    """
    with ctx.db.session() as session:
        versions = [session.get(SourceVersion, version_id) for version_id in (base, target)]
        if versions[0] is None or versions[1] is None:
            raise ApiError(404, "not_found", "这个版本不在本场次")
        player = session.get(Player, versions[0].player_id)
        if player is None or player.contest_id != contest_id or versions[1].player_id != player.id:
            raise ApiError(404, "not_found", "这个版本不在本场次，或不是同一名选手的")
        hashes = [version.sha256 for version in versions]
        path = versions[0].rel_path
    sides: List[List[str]] = []
    for sha256 in hashes:
        blob = ctx.blobs.path_for(sha256)
        try:
            data = blob.read_bytes() if blob.stat().st_size <= code_diff.MAX_BYTES else None
        except OSError:
            raise ApiError(410, "gone", "这一版代码的内容已不在服务端")
        lines = code_diff.split_lines(data, path) if data is not None else None
        if lines is None or len(lines) > code_diff.MAX_LINES:
            raise ApiError(413, "payload_too_large", "文件太大，不能对比（上限 %d KB、%d 行）" % (
                code_diff.MAX_BYTES // 1024, code_diff.MAX_LINES))
        sides.append(lines)
    found = code_diff.changes(sides[0], sides[1])
    return VersionDiffOut(
        base_lines=sides[0], target_lines=sides[1],
        changes=[
            DiffChangeOut(base_start=a, base_count=n, target_start=b, target_count=m) for a, n, b, m in found
        ],
        added=sum(item[3] for item in found), removed=sum(item[1] for item in found),
        identical=hashes[0] == hashes[1],
    )
