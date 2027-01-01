"""下发文件的源：上传、在线改正文、zip 打密码。"""

from __future__ import annotations

import hashlib
import logging
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..context import AppContext
from ..errors import ERROR_CODES, ApiError
from ..models import Asset, Contest, DeployStatus, DeployTarget, DeployTask, EventLog, Player, utcnow
from ..paths import PathValidationError, validate_relpath
from ..schemas import (
    AssetOut,
    AssetRenameIn,
    AssetTextEditIn,
    AssetTextIn,
    AssetTextOut,
    AssetTextSavedOut,
    AssetZipPasswordIn,
    AssetZipPasswordOut,
    AssetZipPasswordSavedOut,
    Page,
    SimpleAck,
    page_of,
)
from ..services import disk, zip_process, zipcrypto
from ..storage import BlobTooLarge, HashMismatch
from .admin import AdminIdentity, _count, _iso, _reclaim_blobs, require_admin
from .deps import PageParams, get_ctx

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

#: 「还没落地」的下发状态。改名/删除资产时要看有没有这些 ——
#: 一旦目标已经完成，改名就只是改标签；还没完成的话，新名字会决定它落在哪
ACTIVE_DEPLOY_STATUSES = (DeployStatus.PENDING, DeployStatus.READY)


# --------------------------------------------------------------------------- #
# 资产（下发文件的源）
# --------------------------------------------------------------------------- #


def _validate_asset_filename(name: str) -> str:
    """校验并归一化资产文件名，返回能用的那一个。

    文件名会**参与 Agent 侧的落地路径**，所以按路径段的规则校验一遍：不允许斜杠、
    ``..``、控制字符 —— 否则"改个名字"就能把文件写到别的地方去。

    上传、改名、新建文本三条路都走它：同一条规则抄三遍，迟早有一处松掉。
    """
    name = (name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="文件名不能为空")
    if len(name) > 255:
        raise HTTPException(status_code=400, detail="文件名超过 255 字符")
    if name in (".", ".."):
        raise HTTPException(status_code=400, detail="文件名不合法")
    # 这一条是"文件名"而不是"相对路径"：`validate_relpath` 会**接受** `a/b.txt`
    # （那是合法相对路径），于是一个填了斜杠的文件名会让文件在选手机器上落进一个
    # 凭空多出来的子目录里 —— 界面说的明明是"文件名"。所以自己再拦一道。
    # 上传那条路不受影响：浏览器可能发来完整路径，那边先取 `Path(...).name` 剥掉。
    if "/" in name or "\\" in name:
        raise HTTPException(status_code=400, detail="文件名不能带路径分隔符（/ 或 \\）")
    try:
        validate_relpath(name, max_length=255)
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail="文件名不合法: %s" % exc)
    return name


def _create_asset(
    ctx: AppContext,
    contest_id: int,
    *,
    sha256: str,
    size: int,
    filename: str,
    kind: str,
    session: Optional[Session] = None,
) -> AssetOut:
    """登记一个资产，内容已经在 blob 库里。

    抽出来是因为现在有两条创建路（上传文件、直接写文本），而"同名同内容就复用"
    这条判据必须一致 —— 各写一遍的话，一条会去重、另一条会造出两份一模一样的资产，
    界面上看起来就是"我明明只发了一次"。

    ``session`` 是给调用方**用自己的事务**用的：zip 打密码那一步要把 zip 资产与
    ``password.txt`` 一起改掉，各开一个会话的话 SQLite 上会互相锁，而且一半成功
    一半失败时没人能回滚。不给 session 就自己开一个短会话，上传与新建文本走的
    都是那条路。
    """
    if session is not None:
        return _create_asset_row(
            session, contest_id, sha256=sha256, size=size, filename=filename, kind=kind
        )
    try:
        with ctx.db.session() as own:
            return _create_asset_row(
                own, contest_id, sha256=sha256, size=size, filename=filename, kind=kind
            )
    except HTTPException:
        # 没登记成（场次不存在）：刚写进去的内容没人引用
        _reclaim_blobs(ctx, [sha256])
        raise


def _create_asset_row(
    session: Session, contest_id: int, *, sha256: str, size: int, filename: str, kind: str
) -> AssetOut:
    contest = session.get(Contest, contest_id)
    if contest is None:
        raise HTTPException(status_code=404, detail="场次不存在")

    existing = session.execute(
        select(Asset).where(
            Asset.contest_id == contest_id,
            Asset.sha256 == sha256,
            Asset.filename == filename,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return _asset_out(existing)

    asset = Asset(
        contest_id=contest_id, sha256=sha256, size=size,
        filename=filename, kind=kind[:32],
    )
    session.add(asset)
    session.flush()
    return _asset_out(asset)


def _refuse_twin(session: Session, asset: Asset, *, sha256: str, filename: str) -> None:
    """改名、改正文之后会和本场另一个文件同名又同内容（库里有唯一约束）：说清楚，不改。"""
    twin = session.execute(
        select(Asset.id).where(
            Asset.contest_id == asset.contest_id, Asset.sha256 == sha256,
            Asset.filename == filename, Asset.id != asset.id,
        )
    ).first()
    if twin is not None:
        raise ApiError(409, "asset_duplicate", ERROR_CODES["asset_duplicate"])


#: 上传转存到临时文件时的块大小。与 blob 存储同一个量级。
_UPLOAD_CHUNK = 1024 * 1024


def _packaged_filename(filename: str) -> str:
    """打包之后资产的新文件名：``题面.pdf`` → ``题面.zip``。

    只换**最后一个**后缀（``样例.tar.gz`` → ``样例.tar.zip``）；名字本来就以
    ``.zip`` 结尾时回到它自己，不叠成 ``x.zip.zip``。zip 里的成员名仍然是教师
    上传时的那个名字（``题面.pdf``），改名只发生在"资产"这一层。

    用 ``Path(...).stem`` 而不是 ``with_suffix``：只有后缀的名字（``.zip``）会让
    ``with_suffix`` 抛 ValueError —— 一个改名动作不该因为文件名怪就变成 500。
    """
    stem = Path(filename).stem
    return (stem + ".zip") if stem else (filename + ".zip")


def _spool_upload(source, dest, *, max_bytes: int) -> int:
    """把上传流原样转存进 ``dest``，返回字节数（超过上限就是 413）。

    打包在子进程里做（见 ``services/zip_process.py``），它要的是一个路径。上限那句话与 ``put_stream`` 的
    一致，这样"太大"的报错不会因为走的是哪条路而换一个说法。
    """
    size = 0
    while True:
        chunk = source.read(_UPLOAD_CHUNK)
        if not chunk:
            break
        size += len(chunk)
        if size > max_bytes:
            raise HTTPException(
                status_code=413, detail="内容超过上限 %d 字节" % max_bytes
            )
        dest.write(chunk)
    return size


def _upload_packaged_asset(
    ctx: AppContext,
    contest_id: int,
    source,
    *,
    filename: str,
    kind: str,
    zip_password: str,
) -> AssetOut:
    """上传时就把字节包成 zip（可选加密），并同步写 ``password.txt``。

    密码留空 = 服务端生成一个：这个入口的另一半职责就是把密码写进
    ``password.txt``，没有密码就没有那份文件 —— 教师选了「打包并加密」却拿到一个
    连自己都不知道口令的包，是比"多生成一个密码"坏得多的结果。

    落库与写 ``password.txt`` 在**同一个会话**里做（``_create_asset`` 的
    ``session`` 参数就是为这件事留的）：一半成功一半失败时能整体回滚，不会出现
    "zip 已经是新的、密码文件还是旧的"。
    """
    password = zip_password or zipcrypto.generate_password()
    zip_filename = _packaged_filename(filename)

    _reject_password_file_name(filename)

    # 与"给已有资产打密码"那条路同一道闸门：``password.txt`` 不许再被打成 zip。
    # 判据在这里（而不是只在界面上）：界面管不到"上传时勾了打包"那条路。

    with tempfile.TemporaryDirectory(prefix="syncoj-zip-") as workdir:
        raw = Path(workdir) / "raw"
        packed = Path(workdir) / "packed.zip"
        with raw.open("wb") as spool:
            _spool_upload(source, spool, max_bytes=ctx.settings.max_asset_size)
        try:
            zip_process.pack_file(raw, packed, member_name=filename, password=password)
        except zipcrypto.ZipCryptoError as exc:
            raise ApiError(
                400, "zip_package_failed", "打包「%s」失败（%s）" % (filename, exc)
            )
        with packed.open("rb") as handle:
            try:
                sha256, size = ctx.blobs.put_stream(
                    handle, max_bytes=ctx.settings.max_asset_size
                )
            except BlobTooLarge as exc:  # pragma: no cover - 2 GB 上限下走不到
                raise HTTPException(status_code=413, detail=str(exc))
            except HashMismatch as exc:  # pragma: no cover - 未声明哈希时不会触发
                raise HTTPException(status_code=400, detail=str(exc))

    try:
        with ctx.db.session() as session:
            created = _create_asset(
                ctx,
                contest_id,
                sha256=sha256,
                size=size,
                filename=zip_filename,
                kind=kind,
                session=session,
            )
            asset = session.get(Asset, created.id)
            if asset is None:  # pragma: no cover - _create_asset 刚 flush 过
                raise ApiError(404, "asset_not_found", "资产不存在")
            password_asset, password_requeued, old_password_sha = _upsert_password_asset(
                ctx, session, contest_id, zip_asset=asset, password=password
            )
            session.add(
                EventLog(
                    level="info",
                    category="asset_zip_password",
                    contest_id=contest_id,
                    message="上传时就把「%s」打包成 zip（成员名 %s，新文件名「%s」，"
                    "sha %s），同步写好密码文件 password.txt（资产 #%d，重排 %d 台）"
                    % (
                        filename,
                        filename,
                        zip_filename,
                        sha256[:8],
                        password_asset.id,
                        password_requeued,
                    ),
                )
            )
            session.flush()
            out = _asset_out(asset, _pending_targets(session, asset.id))
    except (ApiError, HTTPException):
        # 没登记成（场次不存在）：刚打好的包没人引用
        _reclaim_blobs(ctx, [sha256])
        raise
    _reclaim_blobs(ctx, [old_password_sha])
    return out


@router.post("/contests/{contest_id}/assets", response_model=AssetOut)
def upload_asset(
    contest_id: int,
    file: UploadFile = File(...),
    kind: str = Form("testdata"),
    package_zip: bool = Form(False),
    zip_password: str = Form(""),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> AssetOut:
    """上传一个待下发文件。

    走与服务端回收同一套内容寻址存储：相同内容只占一份磁盘。因此"给全场下发
    同一份 500MB 测试点"实际只消耗 500MB，而不是 50 × 500MB。

    ``package_zip=true`` 时**磁盘上直接只存打包后的 zip**：成员名是原文件名，
    资产文件名是 ``<原基名>.zip``，并同步写/更新一份 ``password.txt``。这里刻意
    不做"先把原文件存下来再改"：那会凭空留下一份谁都不引用的原始 blob，而"这个
    资产是什么"从落盘那一刻起就只能是那个 zip。
    """
    filename = _validate_asset_filename(Path(file.filename or "unnamed").name)
    disk.ensure_room(ctx, file.size)

    if package_zip:
        with ctx.db.session() as session:
            _confirm_resend(admin, session, "上传并加密，同时换掉已经下发的密码文件", contest_id, None)
        return _upload_packaged_asset(
            ctx,
            contest_id,
            file.file,
            filename=filename,
            kind=kind,
            zip_password=zip_password,
        )

    try:
        sha256, size = ctx.blobs.put_stream(
            file.file,
            max_bytes=ctx.settings.max_asset_size,
        )
    except BlobTooLarge as exc:
        raise HTTPException(status_code=413, detail=str(exc))
    except HashMismatch as exc:  # pragma: no cover - 未声明哈希时不会触发
        raise HTTPException(status_code=400, detail=str(exc))

    return _create_asset(
        ctx, contest_id, sha256=sha256, size=size, filename=filename, kind=kind
    )


def _normalize_text_content(content: str) -> str:
    """把浏览器里来的正文归一成"真正落盘的那一份"。

    两条规则，新建文本资产与在线编辑**共用这一份实现**（各写一遍的话，
    "新建时去掉的 BOM"迟早会在编辑那条路上被存回去）：

    * **去掉开头的 BOM**。从 Windows 记事本粘过来的文本可能带 U+FEFF，
      它到 Linux 上会变成文件开头三个看不见的字节。
    * **换行统一成 LF**。浏览器 textarea 给的是 ``\\n``，但从别处粘进来的内容
      可能带 ``\\r\\n``；目标机是 Linux，留着 ``\\r`` 会在选手的编辑器里
      显示成 ``^M``，看起来像文件坏了。
    """
    if content.startswith("\ufeff"):
        content = content[1:]
    return content.replace("\r\n", "\n").replace("\r", "\n")


@router.post("/contests/{contest_id}/assets/text", response_model=AssetOut)
def create_text_asset(
    contest_id: int,
    payload: AssetTextIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> AssetOut:
    """**直接写一个纯文本资产**（`须知.txt`、`README.md`、`说明.md`…）。

    为什么需要它：教师想给选手发一段"注意事项"，而为此要在自己机器上先造一个文件、
    再上传，是纯粹的仪式 —— 内容本来就是在浏览器里打的。发完之后它和上传的资产
    **完全一样**（同样的内容寻址、同样的下发流程），所以下游一行都不用改。

    两条边界，都是为了让"界面里写的东西"和"落到选手桌面上的文件"逐字节一致：

    * **换行统一成 LF**。浏览器 textarea 给的是 ``\\n``，但从别处粘进来的内容可能带
      ``\\r\\n``，而目标机是 Linux —— 留着那个 ``\\r`` 会在选手的编辑器里显示成
      ``^M``，看起来像文件坏了。
    * **BOM 去掉**。从 Windows 记事本粘过来的文本可能带 U+FEFF，它会在 Linux 上
      变成文件开头三个看不见的字节。
    """
    filename = _validate_asset_filename(payload.filename)
    _reject_binary_filename(filename)

    content = _normalize_text_content(payload.content)

    try:
        sha256, size = ctx.blobs.put_bytes(content.encode("utf-8"))
    except BlobTooLarge as exc:  # pragma: no cover - 上限由 schema 兜着
        raise HTTPException(status_code=413, detail=str(exc))

    log.info("新建文本资产：%s（%s，%d 字节）", filename, payload.kind, size)
    return _create_asset(
        ctx, contest_id, sha256=sha256, size=size, filename=filename, kind=payload.kind
    )

#: 明显是二进制的扩展名。文本入口只服务"随手写一段话"，把 zip/png 之类塞给它
#: 只会造出一个打不开的文件 —— 那时候教师看到的是"文件发下去了但学生打不开"。
_BINARY_SUFFIXES = frozenset(
    ".zip .tar .gz .tgz .bz2 .xz .7z .rar .jar .exe .msi .dll .so .dylib .bin "
    ".img .iso .db .sqlite .png .jpg .jpeg .gif .webp .bmp .ico .pdf .mp3 .mp4 "
    ".avi .mkv .mov .doc .docx .xls .xlsx .ppt .pptx".split()
)


def _reject_binary_filename(name: str) -> None:
    suffix = Path(name).suffix.lower()
    if suffix in _BINARY_SUFFIXES:
        raise HTTPException(
            status_code=400,
            detail="%s 看起来是二进制文件 —— 请用「上传文件」，"
            "这里只能写纯文本（.txt / .md / .csv / .ini …）" % suffix,
        )


# --------------------------------------------------------------------------- #
# 在线改正文：能在线上改哪些文件、怎么判
# --------------------------------------------------------------------------- #

#: 能在线上直接改正文的扩展名**白名单**。
#:
#: 为什么是白名单而不是复用 `_BINARY_SUFFIXES` 那份黑名单：这个功能会**打开**
#: 一份别人的文件、把内容显示给人、再存回去。判据必须是"我认得它是文本"，而不是
#: "我没认出它是二进制" —— 后者对没登记的格式（`.doc`、`.psd`、`.dat`…）一律放行，
#: 放行的后果是在对话框里显示一份乱码、教师改两笔再保存，等于把一份好好的文件
#: 覆盖成半截乱码。
#:
#: 列表页靠这个集合逐行算 `AssetOut.editable`，所以它是**纯扩展名比较** ——
#: 一个字节的磁盘读都不做（见 `_is_editable_text`）。
_TEXT_SUFFIXES = frozenset(
    ".txt .md .markdown .csv .tsv .ini .cfg .conf .json .yaml .yml .log .sh .py "
    ".c .cpp .h .hpp .java .go .rs .js .ts .html .htm .tex .rst".split()
)

#: 能在线上改的正文体积上限（1 MiB）。
#:
#: **必须比「新建文本文件」那条路的上限宽**：新建走的是 ``AssetTextIn.content`` 的
#: 200000 **字符**上限，而 UTF-8 里一个汉字占 3 字节、一个 emoji 占 4 —— 也就是
#: 新建这条路径最多能造出 800 KB 上下的正文。编辑的上限如果比它小，就会出现
#: "刚在界面上写好的公告，回头想改一个字却说过大"，而教师完全无从理解。
#: 反过来宽一点没有代价：真要挡的是一屏塞不下的巨型 blob，不是这几十 KB。
#:
#: 与「新建文本文件」的 200000 字上限是**两回事**：那个管"能写多少"（schema 上的
#: 422），这个管"能不能打开"（400）。上限存在的理由是"打开"这件事本身 ——
#: 一个 300 KB 的 csv 是正常资产、也让改，但是把它整个塞进浏览器 textarea 再
#: PUT 回来没有任何意义，那种规模该在本地改完重新上传。
_TEXT_MAX_BYTES = 1024 * 1024


def _has_text_suffix(name: str) -> bool:
    return Path(name or "").suffix.lower() in _TEXT_SUFFIXES


def _is_editable_text(asset: Asset) -> bool:
    """这个资产**大概**能不能在线上改正文。

    只读元数据（扩展名 + 库里记的 size），所以列表页可以逐行调它而不碰磁盘。
    真正的"这一份到底行不行"在 :func:`_read_editable_text` 里 —— 那一步必须开文件，
    因为它要验的是字节能不能按 UTF-8 解出来，而这件事只有读了才知道。
    """
    return _has_text_suffix(asset.filename) and int(asset.size or 0) <= _TEXT_MAX_BYTES


def _require_editable_asset(asset: Asset) -> None:
    """按元数据判一次，不合格就 400。"""
    if not _has_text_suffix(asset.filename):
        raise ApiError(
            400,
            "asset_not_editable",
            "「%s」不是可在线编辑的文本类型 —— 只有 .txt / .md / .csv 这类文本文件"
            "能在线上改正文，其他格式请改完再上传" % asset.filename,
        )
    size = int(asset.size or 0)
    if size > _TEXT_MAX_BYTES:
        raise ApiError(
            400,
            "asset_not_editable",
            "「%s」有 %d KB，超过 1 MB 的在线编辑上限 —— 请改完再上传"
            % (asset.filename, size // 1024),
        )


def _read_editable_text(ctx: AppContext, asset: Asset) -> str:
    """读出一个可编辑文本资产的正文；不合格一律 400。

    两道关：

    1. **元数据**（扩展名 + 体积）—— 与列表页那个 ``editable`` 同一套判据
    2. **字节**（必须能按 UTF-8 解出来）—— 只能开文件才知道，所以它不在列表那条路上

    读出来的正文按与「新建文本文件」一致的方式归一（去 BOM、换行转 LF），这样
    **打开再原样保存是幂等的** —— 否则一份 CRLF 文件每被打开保存一次就变一次 sha，
    而那会连带把已经下发的机器全部重排一遍。
    """
    _require_editable_asset(asset)

    try:
        with ctx.blobs.open(asset.sha256) as handle:
            # 多读一个字节：库里的 size 是**记录**，真正要拦的是"实际读到的字节"。
            raw = handle.read(_TEXT_MAX_BYTES + 1)
    except OSError as exc:
        raise HTTPException(
            status_code=404,
            detail="「%s」的内容已经不在服务端存储里了（%s）" % (asset.filename, exc),
        )

    if len(raw) > _TEXT_MAX_BYTES:
        raise ApiError(
            400,
            "asset_not_editable",
            "「%s」实际超过 1 MB 的在线编辑上限 —— 请改完再上传" % asset.filename,
        )

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ApiError(
            400,
            "asset_not_utf8",
            "「%s」的字节不是合法的 UTF-8 文本（第 %d 个字节就解不出来），"
            "没法当成正文打开" % (asset.filename, exc.start + 1),
        )

    return _normalize_text_content(text)


def _contest_asset(session, contest_id: int, asset_id: int) -> Asset:
    """按「场次 + 资产」取一行，取不到就是 404。

    必须把 ``contest_id`` 一起查：只按 asset_id 取的话，拿别场的 id 来也能读到、
    还能改 —— 资产行本身不带权限信息，那等于跨场次越权。两个路由都走它，
    免得"GET 查了场次、PUT 忘了查"。
    """
    asset = session.get(Asset, asset_id)
    if asset is None or int(asset.contest_id) != int(contest_id):
        raise HTTPException(status_code=404, detail="资产不存在或不属于本场次")
    return asset


@router.get("/contests/{contest_id}/assets", response_model=Page[AssetOut])
def list_assets(
    contest_id: int,
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[AssetOut]:
    with ctx.db.session() as session:
        total = _count(session, Asset, Asset.contest_id == contest_id)
        rows = list(
            session.execute(
                select(Asset)
                .where(Asset.contest_id == contest_id)
                .order_by(Asset.id.desc())
                .limit(page.limit)
                .offset(page.offset)
            ).scalars()
        )
        pending = _pending_target_counts(session, [row.id for row in rows])
        return page_of(
            [_asset_out(row, pending.get(row.id, 0)) for row in rows], total, page
        )


def _asset_out(asset: Asset, pending_targets: int = 0) -> AssetOut:
    return AssetOut(
        id=asset.id,
        contest_id=asset.contest_id,
        sha256=asset.sha256,
        size=int(asset.size),
        filename=asset.filename,
        kind=asset.kind,
        created_at=_iso(asset.created_at) or "",
        pending_targets=int(pending_targets),
        # 逐行算，但**不读盘**（见 `_is_editable_text`）：列表页一屏几十行，
        # 为了这一个布尔逐个打开 blob 会把一次列表请求变成几十次磁盘读。
        editable=_is_editable_text(asset),
    )


def _pending_target_counts(session, asset_ids: List[int]) -> Dict[int, int]:
    """这一页的每个资产还有几个选手没下载完。

    一次分组查询，而不是逐行去数 —— 资产列表一屏几十行，
    N+1 会把一次列表请求变成几十次查询。只数传进来的这几个资产，不扫全场。
    """
    if not asset_ids:
        return {}
    rows = session.execute(
        select(DeployTask.asset_id, func.count(DeployTarget.id))
        .join(DeployTarget, DeployTarget.task_id == DeployTask.id)
        .where(
            DeployTask.asset_id.in_(asset_ids),
            DeployTarget.status.in_(ACTIVE_DEPLOY_STATUSES),
        )
        .group_by(DeployTask.asset_id)
    ).all()
    return {asset_id: int(count) for asset_id, count in rows}


def _pending_targets(session: Session, asset_id: int) -> int:
    """一个资产还有几个下发目标没落地（``pending`` / ``ready``）。

    与 :func:`_pending_target_counts` 是同一个判据的单资产版本：列表页用前者
    一次算完一屏，改内容/改名这类单资产动作要的就是这一个数。
    """
    pending = session.execute(
        select(func.count(DeployTarget.id))
        .join(DeployTask, DeployTarget.task_id == DeployTask.id)
        .where(
            DeployTask.asset_id == asset_id,
            DeployTarget.status.in_(ACTIVE_DEPLOY_STATUSES),
        )
    ).scalar_one()
    return int(pending or 0)


def _recipients(session: Session, *asset_ids: int) -> List[str]:
    """换了这些资产的内容，会（重新）发到哪些选手的机器：没取消的下发任务里的考号。"""
    return list(session.execute(
        select(Player.player_no)
        .join(DeployTarget, DeployTarget.player_id == Player.id)
        .join(DeployTask, DeployTarget.task_id == DeployTask.id)
        .where(
            DeployTask.asset_id.in_(asset_ids),
            DeployTask.cancelled_at.is_(None),
            DeployTarget.status != DeployStatus.CANCELLED,
        ).distinct().order_by(Player.player_no)
    ).scalars())


def _confirm_resend(
    admin: AdminIdentity, session: Session, title: str, contest_id: int, asset: Optional[Asset],
    password_file: bool = True,
) -> None:
    """换内容会重新下发到机器：访问令牌要先确认。``password_file`` = ``password.txt`` 也跟着换。"""
    affected = [] if asset is None else [asset]
    if password_file:
        affected += session.execute(
            select(Asset).where(Asset.contest_id == contest_id, Asset.filename == PASSWORD_FILENAME)
            .order_by(Asset.id.desc()).limit(1)
        ).scalars().all()
    players = _recipients(session, *[item.id for item in affected])
    if players:
        admin.confirm(
            title, players=players, changes=["重新下发「%s」" % item.filename for item in affected],
            state=[item.sha256 for item in affected],
        )


def _requeue_done_targets(session: Session, asset_id: int) -> int:
    """把已经 ``done`` 的下发目标改回 ``pending``，返回被重排的台数。

    "换了内容"必须重排：``services/deploy.py`` 的 tick 按**当前**的
    ``asset.sha256`` 组装 job、且只取 ``pending/ready`` 的目标，所以不重排的话
    选手页显示的是新内容、机器上躺着的还是旧文件，而界面上一切正常。

    重排时**必须把续传偏移一起清零**：拿旧文件的偏移去续新文件，拼出来的是一份
    永远校验不过的文件。还没落地（``pending``/``ready``）的目标不动 —— 它们本来
    就等着领作业，顺手清零等于让一台下到一半的机器从头发一遍。

    已取消的下发不重排：tick 不发它，排回去只会永远挂在 ``pending``，回执里的台数也虚高。

    这个函数被"在线改正文"与"zip 打密码/改密码"共用：两处各写一遍的话，
    迟早有一处忘了清零偏移，而那种坏文件要到选手解压时才会被发现。
    """
    requeued = 0
    for target in session.execute(
        select(DeployTarget)
        .join(DeployTask, DeployTarget.task_id == DeployTask.id)
        .where(
            DeployTask.asset_id == asset_id,
            DeployTask.cancelled_at.is_(None),
            # 失败过的也给一次新机会：失败的可能正是旧内容（比如旧 zip 坏了）
            DeployTarget.status.in_((DeployStatus.DONE, DeployStatus.FAILED)),
        )
    ).scalars():
        target.status = DeployStatus.PENDING
        target.bytes_done = 0
        target.failure_count = 0
        target.last_error = None
        target.updated_at = utcnow()
        requeued += 1
    # 任务状态是读时从目标聚合的（`_derive_task_status`），这里不用、也没有可改的
    return requeued


@router.get(
    "/contests/{contest_id}/assets/{asset_id}/text", response_model=AssetTextOut
)
def get_asset_text(
    contest_id: int,
    asset_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> AssetTextOut:
    """读出一个纯文本资产的正文，供界面在线上编辑。

    列表页那个 ``AssetOut.editable`` 只看元数据（不读盘）。这里是**真判**：
    扩展名、体积、以及最要紧的那一条 —— 字节必须能按 UTF-8 解出来。

    解不出来一律 400 而不是"尽力显示"：一份乱码在对话框里看起来也有内容，
    教师在上面改两笔再保存，就等于用半截正确的字节覆盖掉原来那份文件，
    而原始字节是拿不回来的。
    """
    with ctx.db.session() as session:
        asset = _contest_asset(session, contest_id, asset_id)
        return AssetTextOut(
            filename=asset.filename,
            content=_read_editable_text(ctx, asset),
        )


@router.put(
    "/contests/{contest_id}/assets/{asset_id}/text", response_model=AssetTextSavedOut
)
def save_asset_text(
    contest_id: int,
    asset_id: int,
    payload: AssetTextEditIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> AssetTextSavedOut:
    """用新正文换掉一个纯文本资产的内容，**同一个 asset id**。

    资产是内容寻址的（一行只有 ``sha256`` + ``size``），所以"改内容"就是换掉
    这两列，指向它的下发任务与目标一行都不用动。

    但只换这两列是不够的：``services/deploy.py`` 的 tick 按 ``pending/ready``
    取作业、并按**当前**的 ``asset.sha256`` 组装 job —— 已经 ``done`` 的目标
    不会再被下发。不重排的话，选手页显示的是新正文、机器上躺着的还是旧文件，
    而界面上一切正常，没人会发现。重排时**必须把续传偏移一起清零**：
    拿旧文件的偏移去续新文件，拼出来的是一份永远校验不过的文件。

    **审计**：这条路径改的是已经发出去的东西，事后必须查得到 —— 哪个场次、
    哪个文件、从哪一版改到哪一版、影响了多少台。所以每次都要写一条 info 事件。
    """
    with ctx.db.session() as session:
        asset = _contest_asset(session, contest_id, asset_id)
        # 先确认这一份**本来**就能改（同样过扩展名/体积/UTF-8 三道），再动手。
        # 反过来先写后验的话，一份不该被碰的资产会被改掉一半才发现不对。
        _read_editable_text(ctx, asset)

        old_sha = asset.sha256
        content = _normalize_text_content(payload.content)
        new_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if new_sha != old_sha:
            _refuse_twin(session, asset, sha256=new_sha, filename=asset.filename)
            _confirm_resend(admin, session, "修改已经下发的文本文件", contest_id, asset, password_file=False)
        try:
            sha256, size = ctx.blobs.put_bytes(content.encode("utf-8"))
        except BlobTooLarge as exc:  # pragma: no cover - 上限由 schema 兜着
            raise HTTPException(status_code=413, detail=str(exc))

        if sha256 == old_sha:
            # 正文没变：机器上已经是这一份，重排只会让全场白下一遍
            return AssetTextSavedOut(
                asset=_asset_out(asset, _pending_targets(session, asset_id)), requeued=0
            )

        asset.sha256 = sha256
        asset.size = size

        requeued = _requeue_done_targets(session, asset_id)

        session.add(
            EventLog(
                level="info",
                category="asset_text_edited",
                contest_id=contest_id,
                message="在线修改了场次 %d 的「%s」：正文 sha %s → %s，重新排队 %d 台机器"
                % (contest_id, asset.filename, old_sha[:8], sha256[:8], requeued),
            )
        )
        session.flush()

        pending = _pending_targets(session, asset_id)
        log.info(
            "在线改正文：场次 %d 的「%s」sha %s → %s，重排 %d 台",
            contest_id, asset.filename, old_sha[:8], sha256[:8], requeued,
        )
        saved = AssetTextSavedOut(asset=_asset_out(asset, pending), requeued=requeued)
    _reclaim_blobs(ctx, [old_sha])
    return saved


# --------------------------------------------------------------------------- #
# zip 打密码 / 改密码 / 生成随机密码（InfoZIP 传统加密）
#
# 为什么是 ZipCrypto 而不是 AES-256：学生机器上是 Archive Manager
# （GNOME file-roller），AES-256 的 zip 它打不开（除非另外装了 p7zip），
# 传统加密的 zip 会弹框要密码。**它是弱加密** —— 已知明文攻击可破，
# 测试数据又几乎全是已知结构。所以这里的定位是"挡得住随手翻看，挡不住有心人"，
# 页面上与错误文案里都不许写成"安全加密"。
# --------------------------------------------------------------------------- #

#: 密码文件的固定名字。**就叫 password.txt**（用户拍板的写法），不追加 zip 名字 ——
#: 一场考试可能有好几个 zip，多出来的 `题面.password.txt` 反而更难念给学生听。
PASSWORD_FILENAME = "password.txt"


def _is_password_file_name(filename: Optional[str]) -> bool:
    """这个名字是不是系统那份密码文件（大小写不敏感，只比基名）。

    只比基名是因为上传时教师可能写成 ``dir/password.txt`` —— 那仍然是同一份
    能自己滚下去的文件。
    """
    base = Path(filename or "").name
    return base.lower() == PASSWORD_FILENAME.lower()


def _reject_password_file_name(filename: Optional[str]) -> None:
    """打包成 zip 之前的闸门：给已有资产打密码、上传即打包两条路共用。"""
    if _is_password_file_name(filename):
        raise ApiError(400, "asset_is_password_file", ERROR_CODES["asset_is_password_file"])

#: 密码文件按哪个"用途"落地。它是一份给选手读的说明，所以走「须知」。
#: 这个字段在服务端只影响列表里显示的中文名，不影响落点（落点由下发任务的
#: `dest_dir` 决定）。
PASSWORD_ASSET_KIND = "须知"


def _password_created_at() -> str:
    """password.txt 里的"生成时间"（服务端本地时间，写给人看）。

    抽成函数是为了测试能钉住它：正文里带时间，而"同名同内容就复用"要求同一时刻
    的两次调用得到**逐字节一致**的正文 —— 测试不该靠"跑得快"去赌没跨过分钟边界。
    """
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _password_file_text(zip_filename: str, password: str, created_at: str) -> str:
    """password.txt 的正文，自解释到"捡到这张纸也知道它是哪来的"。

    三行都有用：哪份包的密码（一场考试可能有多个 zip）、密码本身、什么时候生成的
    （事后核对"这份是不是我最后改的那一版"）。
    """
    return (
        "文件：%s\n"
        "密码：%s\n"
        "生成时间：%s（服务端时间）\n"
        % (zip_filename, password, created_at)
    )


def _open_asset_blob(ctx: AppContext, asset: Asset):
    """打开资产内容；读不到就是 404（与在线改正文那条路同一个说法）。"""
    try:
        return ctx.blobs.open(asset.sha256)
    except OSError as exc:
        raise HTTPException(
            status_code=404,
            detail="「%s」的内容已经不在服务端存储里了（%s）" % (asset.filename, exc),
        )


def _probe_asset_zip_state(ctx: AppContext, asset: Asset) -> Optional[bool]:
    """``True`` 已加密 / ``False`` 明文 zip / ``None`` 不是 zip。

    只读 zip 的目录与标志位（见 ``zipcrypto.probe_encrypted``），**不解压、
    不解密任何成员**：教师点一下按钮，不该把几百 MB 的题面从磁盘上拖一遍。
    """
    with _open_asset_blob(ctx, asset) as handle:
        try:
            return zipcrypto.probe_encrypted(handle)
        except zipcrypto.NotAZipError:
            return None


def _probe_asset_zip(ctx: AppContext, asset: Asset) -> bool:
    """GET 的判据：不是 zip 就 400 ``asset_not_zip``。

    回 400 而不是 ``encrypted=false``：这一条 GET 回答的是"包里有没有密码"，
    对一份 pdf 它没有答案。界面拿到 ``asset_not_zip`` 会把动作切换成「打包成
    zip」（POST 那条路对非 zip 是打包，不是拒绝）—— 它由**内容**判定，
    比行上的扩展名可靠。
    """
    encrypted = _probe_asset_zip_state(ctx, asset)
    if encrypted is None:
        raise ApiError(
            400,
            "asset_not_zip",
            "「%s」不是能识别的 zip 压缩包，没有密码状态可读" % asset.filename,
        )
    return encrypted


def _repack_asset(
    ctx: AppContext,
    *,
    sha256: str,
    filename: str,
    new_password: str,
    old_password: Optional[str],
    pack: bool,
) -> Tuple[str, int]:
    """把一份内容打包成 zip（``pack``）或换个密码重新打包，返回新的 ``(sha256, size)``。

    打包时成员名就是资产现在的文件名（``题面.pdf``）：只改变"这是一个 zip"这件事，
    不改变包里那份文件叫什么。

    结果先写进临时文件，全部成功之后才交给内容寻址存储 —— 任何一步失败
    （旧密码不对、不是 zip、超过体积上限）都不会碰到原来那份 blob。"旧密码错时
    资产一个字节都没动"这条判据靠的就是这个顺序，不是靠调用方自觉。

    **可能要跑几分钟**：调用方不许在开着数据库会话时调它。
    """
    source = ctx.blobs.path_for(sha256)
    with tempfile.TemporaryDirectory(prefix="syncoj-zip-") as workdir:
        packed = Path(workdir) / "packed.zip"
        try:
            if pack:
                zip_process.pack_file(
                    source, packed, member_name=filename, password=new_password
                )
            else:
                zip_process.rewrite_file(
                    source, packed, new_password=new_password, old_password=old_password
                )
        except zipcrypto.PasswordRequiredError:
            # 这个分支只有"先探测时以为没加密、真读的时候发现成员是加密的"
            # 才走得到 —— 预先那条检查（见 set_asset_zip_password）会先给出一句
            # 更有用的提示（旧密码在 password.txt 里）。文案刻意与那句不同：
            # 两句一样的话，测试就分不清"预检查有没有生效"。
            raise ApiError(
                400,
                "zip_password_required",
                "「%s」里还有加密成员，但没给能解开它的旧密码" % filename,
            )
        except zipcrypto.BadPasswordError:
            raise ApiError(
                400,
                "zip_password_wrong",
                "旧密码不对，「%s」没有被改动" % filename,
            )
        except zipcrypto.NotAZipError:
            raise ApiError(
                400,
                "asset_not_zip",
                "「%s」不是能识别的 zip 压缩包" % filename,
            )
        except zipcrypto.UnsupportedCompressionError as exc:
            raise ApiError(
                400,
                "zip_password_failed",
                "「%s」里有不能重新打包的成员（%s）" % (filename, exc),
            )
        except zipcrypto.ZipCryptoError as exc:
            if pack:
                raise ApiError(
                    400, "zip_package_failed", "打包「%s」失败（%s）" % (filename, exc)
                )
            raise ApiError(
                400,
                "zip_password_failed",
                "重新打包「%s」失败（%s）" % (filename, exc),
            )
        with packed.open("rb") as handle:
            try:
                return ctx.blobs.put_stream(
                    handle, max_bytes=ctx.settings.max_asset_size
                )
            except BlobTooLarge as exc:  # pragma: no cover - 由 2 GB 上限兜着
                raise HTTPException(status_code=413, detail=str(exc))


def _upsert_password_asset(
    ctx: AppContext,
    session: Session,
    contest_id: int,
    *,
    zip_asset: Asset,
    password: str,
) -> Tuple[AssetOut, int, Optional[str]]:
    """写/更新那份 ``password.txt``，返回 ``(资产, 它自己被重排的台数, 换下来的旧内容)``。

    旧内容由调用方在**提交之后**回收；没有换内容时是 ``None``。

    同名但内容不同时**选"更新"而不是"新建一条"**，理由是这个文件名是**单件**
    语义：教室里要做的事永远是"把**当前**这份密码发下去"。走 ``_create_asset``
    的"内容不同就新建"那条路的话，每改一次密码就会多出一条 password.txt，
    列表上很快躺着三五条同名文件，而教师没有任何依据判断哪一条是最新的 ——
    发错的那一次，学生打开包时看到的是"密码不对"，现场没人能立刻反应过来。

    "更新"走的是与「在线改正文」**同一套**语义：同一个 asset id 换
    ``sha256``/``size``，并把已经下发完成（``done``）的目标重排回 ``pending``。
    这样"以前收过这份密码的机器"会在下一轮 tick 自动拿到新的那一份，而不是
    守着一份过期密码。同名同内容（sha256 相同）时直接复用，一个字节都不写。

    新造那一条时走 ``_create_asset``（「新建文本资产」的公共入口），
    不另发明一套下发机制。
    """
    content = _normalize_text_content(
        _password_file_text(zip_asset.filename, password, _password_created_at())
    )
    sha256, size = ctx.blobs.put_bytes(content.encode("utf-8"))

    existing = (
        session.execute(
            select(Asset)
            .where(Asset.contest_id == contest_id, Asset.filename == PASSWORD_FILENAME)
            # 去重是按「名字 + 内容」做的，手工上传过同名文件才可能出现不止一条。
            # 取 id 最大的那条当"当前这份"，至少是确定的、可解释的。
            .order_by(Asset.id.desc())
        )
        .scalars()
        .first()
    )

    if existing is None:
        return (
            _create_asset(
                ctx,
                contest_id,
                sha256=sha256,
                size=size,
                filename=PASSWORD_FILENAME,
                kind=PASSWORD_ASSET_KIND,
                session=session,
            ),
            0,
            None,
        )

    if existing.sha256 == sha256:
        return _asset_out(existing, _pending_targets(session, existing.id)), 0, None

    old_sha = existing.sha256
    existing.sha256 = sha256
    existing.size = size
    requeued = _requeue_done_targets(session, existing.id)
    session.flush()
    return _asset_out(existing, _pending_targets(session, existing.id)), requeued, old_sha


@router.get(
    "/contests/{contest_id}/assets/{asset_id}/zip-password",
    response_model=AssetZipPasswordOut,
)
def get_asset_zip_password(
    contest_id: int,
    asset_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> AssetZipPasswordOut:
    """这个 zip 现在有没有密码。

    判据是标志位（读 zip 目录，不读成员正文）。不是 zip 就 400 ``asset_not_zip``：
    这一条 GET 回答的是"包里有没有密码"，对一份 pdf 它没有答案。界面拿到这个
    错误码会把动作切成「打包成 zip」（POST 对非 zip 是打包，不是拒绝）——
    「是不是 zip」由**内容**判定，比列表行上的扩展名可靠。
    """
    with ctx.db.session() as session:
        asset = _contest_asset(session, contest_id, asset_id)
        return AssetZipPasswordOut(
            encrypted=_probe_asset_zip(ctx, asset), filename=asset.filename
        )


@router.post(
    "/contests/{contest_id}/assets/{asset_id}/zip-password",
    response_model=AssetZipPasswordSavedOut,
)
def set_asset_zip_password(
    contest_id: int,
    asset_id: int,
    payload: AssetZipPasswordIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> AssetZipPasswordSavedOut:
    """给 zip 打密码 / 改密码；不是 zip 时先把它打包成 zip，并同步写 ``password.txt``。

    **这个密码是弱加密**：InfoZIP 传统加密（ZipCrypto）只挡得住随手翻看，
    挡不住有心人 —— 选它是因为学生机上的 Archive Manager 只认这一种
    （AES-256 的 zip 它打不开）。界面文案与这里的口径必须一致，不许写"安全加密"。

    **服务端不另外保存密码明文**：密码只写进 ``password.txt`` 那份文本资产，
    没有新增的密码列/表。因此"密码丢了"的答案就是"去「文件下发」页读
    password.txt" —— 它是普通文本资产，教师随时能读回来、能看到、能再发一遍。
    审计事件里也刻意不写密码，否则等于多存了一份明文。

    改内容的语义与「在线改正文」完全一致（同一套 ``_requeue_done_targets``）：
    同一个 asset id 换 ``sha256``/``size``、把已经 ``done`` 的目标重排回
    ``pending`` 并清零续传偏移、写一条审计事件。区别只是"新内容"不是一段文本，
    而是"用新密码重新打包的 zip"。资产本来不是 zip 时，除了重新打包，文件名还会
    换成 ``<原基名>.zip``（zip 里的成员名仍是原文件名）—— 这是**同一个资产**的
    就地替换，不是新建一条；回执里的 ``packaged`` 说明这次走的是哪条路。
    """
    with ctx.db.session() as session:
        asset = _contest_asset(session, contest_id, asset_id)
        # 闸门只装在"要打包"的这条路上：`password.txt` 被打成 zip 之后会再生成一份
        # 新的 `password.txt`，能自己滚下去。**读它的正文不受影响**（教师要靠读正文
        # 把密码抄给学生），所以这道闸门不能放进两条路共用的 helper。
        _reject_password_file_name(asset.filename)
        state = _probe_asset_zip_state(ctx, asset)

        if payload.generate:
            # 服务端生成：字符集去掉易混字符，用 secrets（见 zipcrypto）。
            password = zipcrypto.generate_password()
        else:
            password = payload.password or ""
        if not password:
            raise ApiError(
                400,
                "zip_password_missing",
                "请给一个新密码，或者让服务端生成一个",
            )

        old_password = payload.old_password
        if state is True and not old_password:
            raise ApiError(
                400,
                "zip_password_required",
                "「%s」已经有密码了，改密码要先给旧密码（旧密码在之前那份 password.txt 里）"
                % asset.filename,
            )
        if state is not True:
            # 明文 zip 与"根本不是 zip"都不需要旧密码。教师顺手填了一个也只是
            # 习惯 —— 静默忽略比报错更符合意图，但绝不能让它参与任何判断。
            old_password = None

        _confirm_resend(admin, session, "给已经下发的文件打密码", contest_id, asset)
        old_sha = asset.sha256
        old_filename = asset.filename
        old_size = asset.size

    # 新包与原来那份差不多大，和上传一样要给选手代码留余量
    disk.ensure_room(ctx, old_size)
    # 会话在这里已经关掉：大包要算几分钟，不能一直占着一条数据库连接。
    packaged = state is None
    sha256, size = _repack_asset(
        ctx,
        sha256=old_sha,
        filename=old_filename,
        new_password=password,
        old_password=old_password,
        pack=packaged,
    )

    try:
        return _save_repacked_asset(
            ctx,
            contest_id,
            asset_id,
            old_sha=old_sha,
            old_filename=old_filename,
            sha256=sha256,
            size=size,
            password=password,
            packaged=packaged,
        )
    except (ApiError, HTTPException):
        # 没落库（文件被删或被改过）：刚打好的包没人引用，别留在磁盘上
        _reclaim_blobs(ctx, [sha256])
        raise


def _save_repacked_asset(
    ctx: AppContext,
    contest_id: int,
    asset_id: int,
    *,
    old_sha: str,
    old_filename: str,
    sha256: str,
    size: int,
    password: str,
    packaged: bool,
) -> AssetZipPasswordSavedOut:
    """``set_asset_zip_password`` 的后半段：新包已经在存储里，在一个事务里换上去。"""
    with ctx.db.session() as session:
        asset = _contest_asset(session, contest_id, asset_id)
        if asset.sha256 != old_sha or asset.filename != old_filename:
            # 打包期间有人改了同一个文件：以他的为准，不拿旧内容盖掉
            raise ApiError(409, "asset_changed", ERROR_CODES["asset_changed"])
        if packaged:
            # 不是 zip：就地打包成 zip。成员名仍是原文件名（不然包里那份 pdf
            # 会改名叫 .zip），资产文件名换成 <原基名>.zip —— 名字变了，教师
            # 在列表里一眼能看出这是一个包。
            asset.filename = _packaged_filename(old_filename)
        asset.sha256 = sha256
        asset.size = size

        requeued = _requeue_done_targets(session, asset.id)
        password_asset, password_requeued, old_password_sha = _upsert_password_asset(
            ctx, session, contest_id, zip_asset=asset, password=password
        )

        if packaged:
            message = (
                "给场次 %d 的「%s」打包成 zip（成员名 %s，文件名改为「%s」，"
                "sha %s → %s），重新排队 %d 台机器；同步写好密码文件 password.txt"
                "（资产 #%d，重排 %d 台）"
                % (
                    contest_id,
                    old_filename,
                    old_filename,
                    asset.filename,
                    old_sha[:8],
                    sha256[:8],
                    requeued,
                    password_asset.id,
                    password_requeued,
                )
            )
        else:
            message = (
                "给场次 %d 的「%s」重新打包了 zip（sha %s → %s），"
                "重新排队 %d 台机器；同步写好密码文件 password.txt"
                "（资产 #%d，重排 %d 台）"
                % (
                    contest_id,
                    asset.filename,
                    old_sha[:8],
                    sha256[:8],
                    requeued,
                    password_asset.id,
                    password_requeued,
                )
            )
        session.add(
            EventLog(
                level="info",
                category="asset_zip_password",
                contest_id=contest_id,
                message=message,
            )
        )
        session.flush()

        pending = _pending_targets(session, asset.id)
        log.info(
            "zip %s：场次 %d 的「%s」sha %s → %s（重排 %d 台），password.txt=#%d",
            "打包" if packaged else "打密码",
            contest_id,
            asset.filename,
            old_sha[:8],
            sha256[:8],
            requeued,
            password_asset.id,
        )
        saved = AssetZipPasswordSavedOut(
            asset=_asset_out(asset, pending),
            password=password,
            password_asset=password_asset,
            requeued=requeued,
            packaged=packaged,
        )
    _reclaim_blobs(ctx, [old_sha, old_password_sha])
    return saved


@router.patch("/assets/{asset_id}", response_model=AssetOut)
def rename_asset(
    asset_id: int,
    payload: AssetRenameIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> AssetOut:
    """给资产改个显示名。

    上传时文件名打错了（`题面(1).pdf`、`样例 最终版.zip`）在考场上是常态，
    而这个名字会变成学生桌面上的文件名 —— 改它比重新上传省事。

    **内容不改**：资产是按 sha256 存的内容寻址对象，改名只是换标签，
    已经下发给选手的文件不受影响（它们早就落地了），但**未完成**的下发任务
    会按新名字落地 —— 这一点要说清楚，否则教师会以为改名能修正已经发出去的文件。
    """
    name = _validate_asset_filename(payload.filename)

    with ctx.db.session() as session:
        asset = session.get(Asset, asset_id)
        if asset is None:
            raise HTTPException(status_code=404, detail="资产不存在")
        old = asset.filename
        _refuse_twin(session, asset, sha256=asset.sha256, filename=name)
        asset.filename = name
        # 还没落地的下发目标会按**新名字**落地，已经落地的文件不受影响。
        # 这个数字要跟着响应回去，界面才能说清"这次改名会对谁生效" ——
        # 算了不报出去，等于教师只能靠猜。
        pending = _pending_targets(session, asset_id)
        log.info("资产改名：%s -> %s（还有 %d 个目标未完成）", old, name, pending)
        return _asset_out(asset, pending)


@router.delete("/assets/{asset_id}", response_model=SimpleAck)
def delete_asset(
    asset_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """删掉一个下发用的资产（题面、样例、测试点包…）。

    会连带删掉引用它的下发任务与逐选手进度（外键级联）。**已经落到选手机器上的
    文件不会被撤回** —— 客户端那边的文件不归服务端管，删了这个动作只影响
    "以后还能不能发"。界面上要把这句说清楚，否则教师会以为删了就能收回题面。

    内容本身（blob）是内容寻址的：如果还有别的资产或代码文件引用同一份内容，
    它不会被删。
    """
    with ctx.db.session() as session:
        asset = session.get(Asset, asset_id)
        if asset is None:
            return SimpleAck(ok=True, detail="资产不存在")
        filename = asset.filename
        sha256 = asset.sha256
        tasks = session.execute(
            select(func.count(DeployTask.id)).where(DeployTask.asset_id == asset_id)
        ).scalar_one()
        admin.confirm(
            "删除下发文件", players=_recipients(session, asset_id), counts={"下发任务": int(tasks)},
            changes=["删除「%s」" % filename], state=sha256,
        )
        session.delete(asset)
    # 曾经不回收：删掉的资产内容永远留在 blobs/ 里
    _reclaim_blobs(ctx, [sha256])

    return SimpleAck(
        ok=True,
        detail="已删除资源「%s」%s。已经落到选手机器上的文件不会撤回"
        % (filename, "（含 %d 个下发任务）" % tasks if tasks else ""),
    )
