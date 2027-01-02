"""已回收的代码：列表、下载、导出、清理。"""

from __future__ import annotations

import tempfile
import zipfile
from typing import Dict, Iterator, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
# 返回类型必须在模块顶层可见：标注是字符串，FastAPI 生成 OpenAPI 时才去解析，找不到就让 /openapi.json 报错
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import func, or_, select

from ..context import AppContext
from ..models import Contest, EventLog, Player, SourceFile, SourceVersion
from ..schemas import FileClearIn, Page, SimpleAck, SourceFileOut, page_of
from ..services import manual_submit, matching, problem_rules
from .admin import (
    AdminIdentity,
    _bulk_delete,
    _count,
    _iso,
    _reclaim_blobs,
    require_admin,
    require_confirm,
    _unreferenced,
)
from .attachments import attachment_header, blob_response
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.get("/contests/{contest_id}/files", response_model=Page[SourceFileOut])
def list_files(
    contest_id: int,
    page: PageParams = Depends(),
    player_id: Optional[int] = None,
    include_deleted: bool = False,
    q: str = Query("", max_length=128, description="路径、考号或姓名里的一段"),
    problem: Optional[str] = Query(None, max_length=64, description="只看归到这道题的"),
    matched: Optional[bool] = Query(None, description="true 只看已归题，false 只看未归类"),
    order: Literal["path", "recent"] = "path",
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[SourceFileOut]:
    """这场比赛回收上来的代码台账。

    ``total`` 是**过滤后**的总条数（含全部筛选），因为前端要拿它
    显示"共 N 份"并且据此分页；拿本页条数充数会让第二页显示"共 50 份"。
    """
    with ctx.db.session() as session:
        # 归属是**算出来的**，不是存下来的：教师改一个模式，界面上立刻跟着变，
        # 不需要重收文件，也不用担心存量数据里的旧归属变成脏数据
        rules = problem_rules.rules_for(session, contest_id, ctx.settings)

        filters = [Player.contest_id == contest_id]
        if player_id is not None:
            filters.append(SourceFile.player_id == player_id)
        if not include_deleted:
            filters.append(SourceFile.deleted_at.is_(None))
        if q.strip():
            needle = q.strip()
            filters.append(
                or_(*(
                    column.icontains(needle, autoescape=True)
                    for column in (SourceFile.rel_path, Player.player_no, Player.name)
                ))
            )
        by_path = (SourceFile.player_id, SourceFile.rel_path)
        ordering = (SourceFile.last_seen_at.desc(), *by_path) if order == "recent" else by_path

        stmt = (
            select(SourceFile, Player.player_no)
            .join(Player, SourceFile.player_id == Player.id)
            .order_by(*ordering)
        )
        if problem is None and matched is None:
            total = session.execute(
                select(func.count(SourceFile.id))
                .join(Player, SourceFile.player_id == Player.id)
                .where(*filters)
            ).scalar_one()
            stmt = stmt.where(*filters).limit(page.limit).offset(page.offset)
        else:
            # 归属不在库里，按路径现算：先只取 id 与路径筛一遍，整行只取这一页
            wanted = []
            for file_id, rel_path in session.execute(
                select(SourceFile.id, SourceFile.rel_path)
                .join(Player, SourceFile.player_id == Player.id)
                .where(*filters)
                .order_by(*ordering)
            ):
                ident = matching.match_problem(rel_path, rules)
                if problem is not None and ident != problem:
                    continue
                if matched is not None and (ident is not None) != matched:
                    continue
                wanted.append(file_id)
            total = len(wanted)
            stmt = stmt.where(SourceFile.id.in_(wanted[page.offset:page.offset + page.limit]))

        found = session.execute(stmt).all()
        manual = manual_submit.manual_shas(session, [row.player_id for row, _ in found])
        items = [
            SourceFileOut(
                id=row.id,
                player_id=row.player_id,
                player_no=player_no,
                rel_path=row.rel_path,
                sha256=row.sha256,
                size=row.size,
                revision=row.revision,
                content_stored=row.content_stored,
                first_seen_at=_iso(row.first_seen_at) or "",
                last_seen_at=_iso(row.last_seen_at) or "",
                deleted_at=_iso(row.deleted_at),
                problem=matching.match_problem(row.rel_path, rules),
                manual=(row.player_id, row.rel_path, row.sha256) in manual,
            )
            for row, player_no in found
        ]
        return page_of(items, total, page)


@router.get("/files/{file_id}/content")
def download_source_file(
    file_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Response:
    """下载一份回收上来的代码。

    "收代码"的系统收完之后教师只能去磁盘上翻 ``source/``，这是最刺眼的一处缺口 ——
    而这个端点让"看一眼某个学生交了什么"变成一次点击。

    内容走内容寻址的 blob 存储，所以这里是**按哈希取文件**，
    不存在路径穿越的可能（``rel_path`` 只用来决定下载时显示的文件名）。
    """
    with ctx.db.session() as session:
        row = session.get(SourceFile, file_id)
        if row is None:
            raise HTTPException(status_code=404, detail="这份文件不在台账里")
        sha256 = row.sha256
        rel_path = row.rel_path
        stored = bool(row.content_stored)

    if not stored or not ctx.blobs.has(sha256):
        raise HTTPException(
            status_code=404,
            detail="这条台账只有索引，内容从未成功上传过（Agent 上报了它，但上传没完成）",
        )

    # 用 basename 做下载名：rel_path 里的目录结构对教师没用，反而会让浏览器
    # 把文件名拼成一长串
    filename = rel_path.rsplit("/", 1)[-1] or "code.txt"
    return _blob_response(ctx, sha256, download_name=filename)


def _blob_response(ctx: AppContext, sha256: str, download_name: str) -> Response:
    """把 blob 作为附件流出去（实现见 ``api/attachments.py``，考生页共用）。"""
    return blob_response(ctx, sha256, download_name, fallback="code.txt")


@router.delete("/files/{file_id}", response_model=SimpleAck)
def delete_source_file(
    file_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """删掉台账里的一条代码记录（连同不再被引用的内容）。

    三件事必须说清楚，否则这个按钮会让人误判：

    1. **不会删除选手机器上的文件。** 服务端管不到那边。
    2. **文件还在的话，下一轮 tick 会把它重新收上来。** 这个按钮的持久用途是
       清掉"选手已经删掉、服务端还留着墓碑记录"的那些行，以及把误收的文件
       从归档里去掉。
    3. 内容按哈希共享：只有**没有任何其他记录引用**这份内容时才会真删掉它。
    """
    with ctx.db.session() as session:
        row = session.get(SourceFile, file_id)
        if row is None:
            return SimpleAck(ok=True, detail="这条记录已经不在了")
        player = session.get(Player, row.player_id)
        rel_path = row.rel_path
        sha256 = row.sha256
        was_live = row.deleted_at is None
        player_no = player.player_no if player else "?"
        versions = _count(session, SourceVersion, SourceVersion.player_id == row.player_id, SourceVersion.rel_path == rel_path)
        admin.confirm(
            "删除代码记录", players=[player_no], counts={"历史版本": versions},
            changes=["删除 %s" % rel_path], state=[sha256, was_live],
        )
        # 这个路径的版本历史一起删（§12.9）
        version_filter = (SourceVersion.player_id == row.player_id, SourceVersion.rel_path == rel_path)
        version_hashes = list(session.execute(
            select(SourceVersion.sha256).where(*version_filter).distinct()
        ).scalars())
        _bulk_delete(session, SourceVersion, *version_filter)
        session.delete(row)
        session.flush()
        candidates = _unreferenced(session, [sha256] + version_hashes)
    freed = _reclaim_blobs(ctx, candidates)

    detail = "已删除 %s 的台账记录 %s" % (player_no, rel_path)
    if was_live:
        detail += "。注意：文件若仍在选手机器上，下一轮会被重新收上来"
    if freed:
        detail += "；内容已从存储中清除"
    return SimpleAck(ok=True, detail=detail)


@router.post("/contests/{contest_id}/files/clear", response_model=SimpleAck)
def clear_source_files(
    contest_id: int,
    payload: FileClearIn,
    player_id: Optional[int] = None,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """清理代码台账。

    这是**硬删除**：行直接删掉，``blobs/`` 里的内容只在没有任何记录再引用它时
    才一并删掉；``source/`` 里已落盘的文件不碰。被删的行找不回来，也不会出现在
    ``?include_deleted=true`` 里 —— 见 ``docs/reference/api-conventions.md`` §5.2。
    （ADR-0003 v1 原定这里是软删留墓碑，从未实现；2026-11 修订改为承认硬删。）

    默认 ``purge=false``：只删扫描对账标成**已消失**的行（选手在机器上删掉的文件，
    ``deleted_at`` 非空 —— 系统里唯一的墓碑），这不会影响任何还在的东西 ——
    也是这个操作最常见的用途。

    ``purge=true`` 会连活的一起删，但**机器还在报的文件下一轮就会回来**，
    所以它只适合"比赛结束后归档完毕、准备清场"。界面上的按钮要写明这一点。

    确认内容是**场次 slug**。
    """
    purge = payload.purge
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise HTTPException(status_code=404, detail="场次不存在")
        require_confirm(contest.slug, payload.confirm, "场次标识")

        conditions = [
            SourceFile.player_id.in_(select(Player.id).where(Player.contest_id == contest_id))
        ]
        if player_id is not None:
            conditions.append(SourceFile.player_id == player_id)
        if not purge:
            conditions.append(SourceFile.deleted_at.isnot(None))

        # 一场比赛的台账能有上万行：只取要回收的内容指纹，删除走一条 DELETE
        hashes = set(
            session.execute(select(SourceFile.sha256).where(*conditions).distinct()).scalars()
        )
        players = session.execute(
            select(Player.player_no).join(SourceFile, SourceFile.player_id == Player.id)
            .where(*conditions).distinct().order_by(Player.player_no)
        ).scalars()
        admin.confirm(
            "清理代码记录", contests=[contest.slug], players=players,
            counts={"代码记录": _count(session, SourceFile, *conditions)},
            changes=["连还在的文件一起清" if purge else "只清已消失的"],
            typed=payload.confirm, state=sorted(hashes),
        )
        # 版本历史（§12.9）跟着被删的台账行走：同一 (选手, 路径) 的历史一起删
        doomed = select(SourceFile.id).where(
            *conditions,
            SourceFile.player_id == SourceVersion.player_id,
            SourceFile.rel_path == SourceVersion.rel_path,
        ).exists()
        hashes.update(
            session.execute(select(SourceVersion.sha256).where(doomed).distinct()).scalars()
        )
        _bulk_delete(session, SourceVersion, doomed)
        removed = _bulk_delete(session, SourceFile, *conditions)

        candidates = _unreferenced(session, hashes)
        freed = len(candidates)

        session.add(
            EventLog(
                level="warning",
                category="files_clear",
                contest_id=contest_id,
                message="清理代码台账：%d 条%s（释放 %d 份内容）"
                % (removed, "（含未消失的）" if purge else "（只清已消失的）", freed),
            )
        )

    _reclaim_blobs(ctx, candidates)
    detail = "已清理 %d 条台账记录，释放 %d 份内容" % (removed, freed)
    if purge:
        detail += "。机器还在报的文件会在下一轮重新出现"
    return SimpleAck(ok=True, detail=detail)


@router.get("/contests/{contest_id}/files/export")
def export_source_files(
    contest_id: int,
    player_id: Optional[int] = None,
    problem: Optional[str] = None,
    include_deleted: bool = True,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> StreamingResponse:
    """把回收的代码打包成一个 zip。

    **默认带上扫描对账标了"已消失"的代码**（与界面一致）：考场现实是"选手确实交过，
    只是后来被清了"，复核成绩时这份历史比干净的数据重要。列表接口默认不带，是因为
    列表看的是"现在机器上有什么"；导出是归档，口径不同。

    包里有两个东西：

    * ``代码/`` —— 按 ``<准考证号>/<相对路径>`` 放，结构与 ``source/`` 一致，
      解压出来就能直接丢给 LemonLime / Arbiter
    * ``清单.csv`` —— 每份文件的**精确字节数与 SHA256**

    清单是这个功能的一半价值：教师拿到归档之后要能核对"是不是收全了、有没有传坏"，
    而只看文件列表做不到这一点（同名文件、大小相近的代码太常见了）。
    """
    with ctx.db.session() as session:
        rules = problem_rules.rules_for(session, contest_id, ctx.settings)
        stmt = (
            select(SourceFile, Player.player_no)
            .join(Player, SourceFile.player_id == Player.id)
            .where(Player.contest_id == contest_id)
        )
        if player_id is not None:
            stmt = stmt.where(SourceFile.player_id == player_id)
        if not include_deleted:
            stmt = stmt.where(SourceFile.deleted_at.is_(None))
        stmt = stmt.order_by(Player.player_no, SourceFile.rel_path)

        rows = []
        for row, player_no in session.execute(stmt):
            ident = matching.match_problem(row.rel_path, rules)
            if problem and ident != problem:
                continue
            rows.append((row, player_no, ident))

    if not rows:
        raise HTTPException(status_code=404, detail="没有符合条件的代码可以导出")

    # 先落到临时文件再流出去：zip 需要能随机写（中央目录在末尾），
    # 而边生成边流式输出做不到这一点。Spooled 会先放内存，
    # 超过阈值自动落到磁盘 —— 小场次不碰盘，大场次不占内存。
    spool = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024, mode="w+b")
    try:
        with zipfile.ZipFile(spool, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("清单.csv", _export_manifest(rows))
            used_paths: Dict[str, int] = {}
            for row, player_no, ident in rows:
                if not row.content_stored or not ctx.blobs.has(row.sha256):
                    # 内容缺失的条目仍然写进清单（教师要知道少了哪个），但不建空文件
                    continue
                arcname = _unique_arcname(used_paths, "代码/%s/%s" % (player_no, row.rel_path))
                with ctx.blobs.open(row.sha256) as handle:
                    archive.writestr(arcname, handle.read())
        spool.seek(0)
    except Exception:
        spool.close()
        raise

    return StreamingResponse(
        _spool_chunks(spool),
        media_type="application/zip",
        headers={
            "Content-Disposition": _attachment_header("代码归档-%d.zip" % contest_id),
        },
    )


def _export_manifest(rows) -> str:
    """导出的清单 CSV。

    带 BOM：Excel 打开中文列名才不会乱码（和成绩导出同一个理由）。
    """
    lines = [
        "准考证号,题目,相对路径,字节数,sha256,修订号,首次回收,最近出现,内容完整"
    ]
    for row, player_no, ident in rows:
        lines.append(
            ",".join(
                [
                    _csv_cell(player_no),
                    _csv_cell(ident or ""),
                    _csv_cell(row.rel_path),
                    str(int(row.size)),
                    row.sha256,
                    str(int(row.revision)),
                    _iso(row.first_seen_at) or "",
                    _iso(row.last_seen_at) or "",
                    "是" if row.content_stored else "否（只有索引）",
                ]
            )
        )
    return "\ufeff" + "\r\n".join(lines) + "\r\n"


def _csv_cell(value: str) -> str:
    """CSV 单元格转义。路径里出现逗号是完全可能的。

    文件名是选手起的：``=`` 一类开头的前面加一个单引号，表格软件才不会当公式算。"""
    text = str(value)
    if text[:1] in tuple("=+-@\t\r"):
        text = "'" + text
    if any(ch in text for ch in ',"\r\n'):
        return '"%s"' % text.replace('"', '""')
    return text


def _unique_arcname(used: Dict[str, int], candidate: str) -> str:
    """zip 里同名条目要避开。

    什么情况下会重名：同一份 ``rel_path`` 在同一个选手名下只会有一条台账记录
    （以玩家+路径为唯一），但**导出全部选手**时，两个选手的 ``rel_path`` 相同
    是完全正常的 —— 所以外层套了准考证号目录。这里再兜一层是为了万一
    （比如台账里出现过大小写不同的路径），宁可多一个后缀，也不要覆盖丢文件。
    """
    if candidate not in used:
        used[candidate] = 1
        return candidate
    used[candidate] += 1
    stem, _, suffix = candidate.rpartition(".")
    if stem:
        return "%s(%d).%s" % (stem, used[candidate], suffix)
    return "%s(%d)" % (candidate, used[candidate])


def _attachment_header(filename: str, fallback: str = "download") -> str:
    """附件头（实现见 ``api/attachments.py``，考生页共用）。"""
    return attachment_header(filename, fallback)


def _spool_chunks(spool) -> Iterator[bytes]:
    """把临时文件分块吐出去，结束后关掉。

    关闭放在生成器的 finally 里：客户端中途断开时生成器会被 GC，
    finally 仍然会跑 —— 否则每个中断的下载都会漏一个临时文件。
    """
    try:
        while True:
            chunk = spool.read(256 * 1024)
            if not chunk:
                break
            yield chunk
    finally:
        try:
            spool.close()
        except OSError:  # pragma: no cover
            pass
