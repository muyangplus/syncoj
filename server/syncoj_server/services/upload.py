"""收一个选手文件（``POST /api/v1/agent/files``）：时间窗、旧版本保护、落 blob、物化、记版本。

``services/`` 不 import FastAPI：不收的理由抛 :class:`UploadRejected`，由 ``api/agent.py`` 翻成错误体。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import bindparam, select
from sqlalchemy.orm import Session

from ..context import AppContext
from ..models import Contest, Player, SourceFile, SourceVersion, iso_utc, local_clock, utcnow
from ..paths import PathValidationError, safe_join, validate_relpath
from ..storage import BlobTooLarge, HashMismatch, materialize
from . import builtin_judge, contest_time

if TYPE_CHECKING:  # pragma: no cover - 只给类型标注用，services 不在运行时依赖 api
    from ..api.deps import AgentIdentity

log = logging.getLogger(__name__)

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

#: 一轮心跳里最多直接用存档几个文件。全部机器的心跳排在同一条线程上，落盘不能占太久；
#: 多出来的照常上传
MAX_REUSE_PER_TICK = 20


class UploadRejected(Exception):
    """这份内容不收。``code`` 为 ``None`` 时用状态码对应的兜底错误码。"""

    def __init__(
        self, status_code: int, code: Optional[str], detail: str, details: Optional[Dict[str, Any]] = None
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.details = details


@dataclass(frozen=True)
class StoredFile:
    path: str
    sha256: str
    revision: int


def window_violation(
    contest: Optional[Contest], now, player: Optional[Player]
) -> Optional[UploadRejected]:
    """这名选手的考试时间之外则返回那个要抛的 ``UploadRejected``，之内（或没设窗口）返回 ``None``。

    判据是服务端时间；窗口左闭右开 ``[starts_at, ends_at)``，``ends_at`` 是**他自己的**
    结束时间（含单独延时，见 ``services/contest_time.py``）。理由见
    :func:`reject_outside_window`。tick（只看在不在窗口里）与上传（抛出去）共用
    这一份判断。
    """
    if contest is None:  # pragma: no cover - 外键约束下不会发生
        return None
    starts_at = contest.starts_at
    ends_at = contest_time.player_ends_at(contest, player)
    if ends_at is not None and now >= ends_at:
        return UploadRejected(
            409,
            "contest_ended",
            "本场考试已于 %s 结束，代码不再接收" % local_clock(ends_at),
            {"reason": "ended", "starts_at": iso_utc(starts_at), "ends_at": iso_utc(ends_at)},
        )
    if starts_at is not None and now < starts_at:
        return UploadRejected(
            409,
            "contest_not_started",
            "本场考试还没开始（%s 开考），代码暂时不接收" % local_clock(starts_at),
            {"reason": "not_started", "starts_at": iso_utc(starts_at), "ends_at": iso_utc(ends_at)},
        )
    return None


def reject_outside_window(session: Session, identity: "AgentIdentity", now: datetime) -> None:
    """场次时间窗之外不收代码：还没开考、或者已经结束。

    **只挡上传这一个端点。** tick、下载 assets、事件上报都不走这里，因为到点之后
    机器还要活着：它还得拿题面、还得让教师看见它在线、还得把现场情况报上来。
    把门禁加到那些地方，效果是"到点那一刻整间机房失联"—— 而真正该停的只是收卷。

    **判据是服务端时间**（``utcnow()``）：考场机器的钟是最不可信的东西之一，
    让客户端报时间等于让选手自己决定还能不能交。到点那一刻（``now == ends_at``）
    按"已结束"处理，窗口是左闭右开的 ``[starts_at, ends_at)``。

    ``409`` 而不是 ``403``：凭据没问题、机器也没问题 —— 挡下来的是**这场现在的
    状态**不允许收文件，而不是"你是谁"或"你能不能碰这个资源"。同一个端点上的
    ``stale_upload`` 也是 409，403 在这个端点的语义已经被"该资源未下发给本选手"
    占着；两者混在一起，Agent 就分不清该重试还是该换人。附带的结构化字段让
    Agent 不必去解析上面那句中文（中文是给人看的）。
    """
    violation = window_violation(
        session.get(Contest, identity.contest_id), now, session.get(Player, identity.player_id)
    )
    if violation is not None:
        raise violation


_LEDGER_ROW = select(SourceFile).where(
    SourceFile.player_id == bindparam("player_id"), SourceFile.rel_path == bindparam("rel_path")
)


def _precheck(
    ctx: AppContext, identity: "AgentIdentity", rel_path: str, claimed: str, now: datetime
) -> None:
    """读文件内容**之前**能判的都在这里判：考试时间，以及这份内容是不是正要的那一版。"""
    with ctx.db.session() as session:
        reject_outside_window(session, identity, now)
        row = session.execute(
            _LEDGER_ROW, {"player_id": identity.player_id, "rel_path": rel_path}
        ).scalar_one_or_none()
        if row is None:
            raise UploadRejected(
                409,
                "upload_not_requested",
                "这个文件当前不在待上传列表里：%s" % rel_path,
                {"reason": "not_requested"},
            )
        expected = row.scanned_sha256 or row.sha256
        if expected != claimed:
            raise UploadRejected(
                409,
                "stale_upload",
                "该内容已不是当前版本，已在下一轮 tick 中请求最新版本",
                {"reason": "stale", "expected": expected},
            )


def receive(
    ctx: AppContext, identity: "AgentIdentity", path: str, sha256: str, stream: BinaryIO
) -> StoredFile:
    """接收一个文件内容。

    **旧版本保护**：若客户端送来的 ``sha256`` 与服务端台账当前记录的版本不一致，
    说明这是迟到的旧内容（断网补传、乱序重传），直接以 409 拒绝，让客户端在下一
    轮 tick 里拿到真正需要的版本。绝不覆盖更新的版本。
    """
    try:
        rel_path = validate_relpath(path, max_length=ctx.settings.max_relpath_length)
    except PathValidationError as exc:
        raise UploadRejected(400, None, "路径不合法: %s" % exc)

    if not SHA256_RE.match(sha256 or ""):
        raise UploadRejected(400, None, "sha256 格式不合法")

    # 场次时间窗的门禁放在**读文件内容之前**：结束之后不该再往 blobs/ 里落任何
    # 一个字节。放晚了（比如放到写台账那一步）虽然接口也返回 409，但磁盘上已经
    # 多了一份内容、而且会被后续的"内容寻址去重"当成合法版本。
    #
    # 同时先按**声称的** sha256 对一遍台账，再往 blobs/ 里写：不在待上传列表里的、
    # 过期的内容，一个字节都不该落盘（落了就是没有任何引用的孤儿 blob）。
    # 写完之后在事务里还会按**实际**内容再判一次 —— 这里只是省掉白写。
    _precheck(ctx, identity, rel_path, sha256.lower(), utcnow())

    try:
        actual_sha, size = ctx.blobs.put_stream(
            stream, max_bytes=ctx.settings.max_file_size, expected_sha256=sha256
        )
    except BlobTooLarge as exc:
        raise UploadRejected(413, None, str(exc))
    except HashMismatch as exc:
        raise UploadRejected(400, None, str(exc))

    now = utcnow()
    contest_dir = Path(ctx.settings.source_root) / identity.contest_slug / identity.player_no
    try:
        dest = safe_join(contest_dir, rel_path, max_length=ctx.settings.max_relpath_length)
    except PathValidationError as exc:
        raise UploadRejected(400, None, "落盘路径不合法: %s" % exc)

    with ctx.db.session() as session:
        row = session.execute(
            _LEDGER_ROW, {"player_id": identity.player_id, "rel_path": rel_path}
        ).scalar_one_or_none()

        if row is None:
            # 台账里没有 = tick 从没要过它（没被扫描上报过，或者不属于任何题目）。
            # 选手账号读得到 token；不挡的话，它可以绕过对账与题目规则往 source/
            # 里写任意路径。曾经这里直接建一条。
            raise UploadRejected(
                409,
                "upload_not_requested",
                "这个文件当前不在待上传列表里：%s" % rel_path,
                {"reason": "not_requested"},
            )
        if (
            row.content_stored
            and row.sha256 == actual_sha
            and (row.scanned_sha256 or row.sha256) == actual_sha
        ):
            # 已经存好的同一份内容（比如上一次提交成功、响应却丢了，Agent 重试）：
            # 幂等成功，不再落盘、不加版本号
            return StoredFile(path=rel_path, sha256=actual_sha, revision=row.revision)
        # 只收**最近一次扫描到的**那一版。送来的不是它 = 迟到的旧内容（断网补传、
        # 乱序重传）或者已经又改过了：409，下一轮 tick 会要真正的那一版。
        # 判据曾经是"已存的 sha256 ≠ 送来的"，而 sha256 在上传前就被 tick 改写，
        # 于是"那一轮没传上"的新内容永远不会再被要求（见 SourceFile.scanned_sha256）。
        expected = row.scanned_sha256 or row.sha256
        if expected != actual_sha:
            raise UploadRejected(
                409,
                "stale_upload",
                "该内容已不是当前版本，已在下一轮 tick 中请求最新版本",
                {"reason": "stale", "expected": expected},
            )

        try:
            save_version(
                ctx, session, session.get(Contest, identity.contest_id), identity.player_id,
                row, dest, actual_sha, size, now,
            )
        except OSError as exc:
            log.exception("物化到 source/ 失败: %s", rel_path)
            raise UploadRejected(500, None, "落盘失败: %s" % exc)
        revision = row.revision

    return StoredFile(path=rel_path, sha256=actual_sha, revision=revision)


def save_version(
    ctx: AppContext,
    session: Session,
    contest: Contest,
    player_id: int,
    row: SourceFile,
    dest: Path,
    sha256: str,
    size: int,
    now: datetime,
) -> Tuple[SourceVersion, Optional[str]]:
    """内容已在 ``blobs/`` 里：落到 ``source/``、更新台账、记版本、按需排评测。

    返回新版本与自动排了评测的题目（没排是 ``None``）。

    **先物化、后改台账**（提交由调用方做）。反过来的话，台账先记成"已存下"、物化却
    失败（磁盘满、source/ 里同名路径是个目录），下一轮就不会再要求上传 —— source/
    永远缺这个文件。现在物化失败抛 ``OSError``、台账不动，下一轮照常再要；物化成功而
    提交失败时，下一轮也照常再要（重复上传同一份内容是幂等的）。
    """
    materialize(ctx.blobs.path_for(sha256), dest)
    row.sha256 = sha256
    row.scanned_sha256 = sha256
    row.size = size
    row.revision += 1
    row.content_stored = True
    row.deleted_at = None
    row.last_seen_at = now
    session.flush()

    # 版本历史（§12.9）：每份新内容记一条；场次开了自动入队就为这道题排一个去抖任务
    version = builtin_judge.record_version(
        session, contest.id, player_id, row.rel_path, sha256, size, now, ctx.settings
    )
    queued = builtin_judge.auto_enqueue(session, contest, player_id, row.rel_path, now, ctx.settings)
    return version, queued


def reuse_stored(
    ctx: AppContext, session: Session, identity: "AgentIdentity", paths: Sequence[str], now: datetime
) -> List[str]:
    """待上传的文件里，内容**这名选手以前交过**的直接用存档，返回仍要上传的路径。

    改名、改回旧版本时就是这种情况：省掉一次上传，也不用等下一轮 —— 临近结束时这一轮
    可能就是最后一轮。

    **只认他本人的版本历史，不认"服务端有这份内容"。** 扫描索引是选手账号报上来的：
    放宽到全场的话，报一个别人代码的 sha256 就能把那份代码变成自己的提交。
    """
    if not paths:
        return []
    rows = {
        row.rel_path: row
        for row in session.execute(
            select(SourceFile).where(SourceFile.player_id == identity.player_id)
        ).scalars()
    }
    wanted = {rows[path].scanned_sha256 for path in paths if path in rows}
    sizes = dict(
        session.execute(
            select(SourceVersion.sha256, SourceVersion.size).where(
                SourceVersion.player_id == identity.player_id, SourceVersion.sha256.in_(wanted)
            )
        ).all()
    )
    contest_dir = Path(ctx.settings.source_root) / identity.contest_slug / identity.player_no
    contest = session.get(Contest, identity.contest_id)
    left: List[str] = []
    budget = MAX_REUSE_PER_TICK
    for path in paths:
        row = rows.get(path)
        sha256 = row.scanned_sha256 if row is not None else None
        if budget <= 0 or sha256 not in sizes:
            left.append(path)
            continue
        budget -= 1
        try:
            # 存档坏了就照常要一份：重新上传会把坏的那份换掉（见 BlobStore._commit）
            if not ctx.blobs.intact(sha256):
                left.append(path)
                continue
            dest = safe_join(contest_dir, path, max_length=ctx.settings.max_relpath_length)
            save_version(ctx, session, contest, identity.player_id, row, dest, sha256, sizes[sha256], now)
        except (OSError, PathValidationError):
            # 落不了盘不能拖垮这一轮心跳；走上传那条路，它会把原因报出来
            log.warning("直接使用存档失败，改为要求上传: %s", path, exc_info=True)
            left.append(path)
    return left
