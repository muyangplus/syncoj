"""教师手工补交代码（§4.14）：机器断网、损坏时，把拷出来的文件补进这名选手的代码台账。

落盘、版本历史与评测排队走收代码的同一条路（:func:`upload.save_version`），不受场次时间窗
限制 —— 收卷之后才拷出代码正是它的用途。

**补交的那一版不能被随后的心跳抹掉。** 机器重新联网时，上面可能没有这个文件，也可能还是
补交之前的旧内容；照常对账会把补交的判成"已消失"，或者换回旧版本。:func:`observe` 在对账
之前挑出这些路径，这一轮不动它们。机器上出现**没见过的新内容**说明选手又改了，照常回收。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import bindparam, select
from sqlalchemy.orm import Session

from ..context import AppContext
from ..models import Contest, ContestStatus, EventLog, ManualVersion, Player, SourceFile, SourceVersion
from ..paths import PathValidationError, safe_join, validate_relpath
from ..storage import BlobTooLarge
from . import builtin_judge, matching, problem_rules, upload

__all__ = ["ManualView", "Submitted", "manual_shas", "observe", "submit", "suggest_path"]

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# 路径建议
# --------------------------------------------------------------------------- #


def suggest_path(
    name: str, player_no: str, rules: Sequence[matching.ProblemRule]
) -> Tuple[str, Optional[str]]:
    """拷出来的文件该放在选手目录的哪里。返回 ``(路径, 题目)``，归不到题时题目为 ``None``。

    认得三种拷法：选手目录里的相对路径、外面多套了几层目录（``U盘/S001/a/a.cpp``）、
    单独一个文件（``a.cpp``）。归到哪题有歧义时不猜。
    """
    parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".")]
    for index in range(len(parts) - 2, -1, -1):
        if parts[index].lower() == player_no.lower():
            parts = parts[index + 1:]
            break
    path = "/".join(parts)
    if not rules or not parts:
        return path, None
    for start in range(len(parts)):
        candidate = "/".join(parts[start:])
        ident = matching.match_problem(candidate, rules)
        if ident:
            return candidate, ident
    filename = parts[-1]
    guesses = [
        rule.ident for rule in rules
        if matching.match_problem("%s/%s" % (rule.ident, filename), rules) == rule.ident
    ]
    named = [ident for ident in guesses if ident == filename.rsplit(".", 1)[0]]
    guesses = named or guesses
    if len(guesses) == 1:
        return "%s/%s" % (guesses[0], filename), guesses[0]
    return path, None


# --------------------------------------------------------------------------- #
# 补交
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Submitted:
    path: str
    sha256: str
    size: int
    revision: int
    problem: Optional[str]
    #: 与已收到的当前版本相同，什么都没改
    unchanged: bool
    #: 这道题有一条自动排的评测在等
    judge_queued: bool


def _load(session: Session, contest_id: int, player_id: int) -> Tuple[Contest, Player]:
    contest = session.get(Contest, contest_id)
    player = session.get(Player, player_id)
    if contest is None or player is None or player.contest_id != contest_id:
        raise upload.UploadRejected(404, "not_found", "选手不在本场次")
    if contest.status == ContestStatus.ARCHIVED:
        raise upload.UploadRejected(409, "contest_archived", "场次已归档，取消归档后再补交")
    return contest, player


def _classify(session: Session, ctx: AppContext, contest_id: int, path: str) -> Optional[str]:
    """归题；配了题目却归不到任何一题的不收（与心跳回收同一条规矩，收了也没人评）。"""
    rules = problem_rules.rules_for(session, contest_id, ctx.settings)
    ident = matching.match_problem(path, rules)
    if rules and ident is None:
        raise upload.UploadRejected(400, "path_unmatched", "%s 不属于任何题目" % path)
    return ident


def _replaced_scan(session: Session, row: Optional[SourceFile]) -> Optional[str]:
    """机器最近一次报的内容指纹。连着补交两次时沿用第一次记下的 —— 台账上的已经被补交改写了。"""
    if row is None:
        return None
    earlier = session.execute(
        select(ManualVersion)
        .join(SourceVersion, SourceVersion.id == ManualVersion.version_id)
        .where(
            ManualVersion.player_id == row.player_id, ManualVersion.settled_at.is_(None),
            SourceVersion.rel_path == row.rel_path,
        )
        .order_by(ManualVersion.version_id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return earlier.replaced_scan if earlier is not None else row.scanned_sha256


def submit(
    ctx: AppContext, contest_id: int, player_id: int, path: str, stream: BinaryIO, operator: str, now: datetime,
    confirm: Callable[[str, str, Optional[str], Optional[str]], None] = lambda *_: None,
) -> Submitted:
    """补交一个文件。不收时抛 :class:`upload.UploadRejected`。

    ``confirm(考号, 路径, 题目, 会被替换的内容的 sha256)`` 在写任何东西之前调一次，它抛错就不收。
    """
    try:
        rel_path = validate_relpath(path, max_length=ctx.settings.max_relpath_length)
    except PathValidationError as exc:
        raise upload.UploadRejected(400, None, "路径不合法: %s" % exc)
    # 先查再写 blobs/：不收的内容一个字节都不落盘
    with ctx.db.session() as session:
        _, player = _load(session, contest_id, player_id)
        ident = _classify(session, ctx, contest_id, rel_path)
        confirm(player.player_no, rel_path, ident, session.execute(
            select(SourceFile.sha256).where(SourceFile.player_id == player_id, SourceFile.rel_path == rel_path)
        ).scalar())
    try:
        sha256, size = ctx.blobs.put_stream(stream, max_bytes=ctx.settings.max_file_size)
    except BlobTooLarge as exc:
        raise upload.UploadRejected(413, None, str(exc))

    with ctx.db.session() as session:
        contest, player = _load(session, contest_id, player_id)
        ident = _classify(session, ctx, contest_id, rel_path)
        row = session.execute(
            select(SourceFile).where(SourceFile.player_id == player_id, SourceFile.rel_path == rel_path)
        ).scalar_one_or_none()
        if row is not None and row.content_stored and row.sha256 == sha256 and row.deleted_at is None:
            return Submitted(rel_path, sha256, size, row.revision, ident, True, False)
        try:
            dest = safe_join(
                Path(ctx.settings.source_root) / contest.slug / player.player_no, rel_path,
                max_length=ctx.settings.max_relpath_length,
            )
        except PathValidationError as exc:
            raise upload.UploadRejected(400, None, "落盘路径不合法: %s" % exc)

        replaced_scan = _replaced_scan(session, row)
        if row is None:
            row = SourceFile(
                player_id=player_id, rel_path=rel_path, sha256=sha256, size=size,
                mtime=0, revision=0, content_stored=False, first_seen_at=now, last_seen_at=now,
            )
            session.add(row)
        try:
            version, queued = upload.save_version(ctx, session, contest, player_id, row, dest, sha256, size, now)
        except OSError as exc:
            log.exception("补交的代码落盘失败: %s", rel_path)
            raise upload.UploadRejected(500, None, "落盘失败: %s" % exc)
        session.add(ManualVersion(
            version_id=version.id, player_id=player_id, operator=operator,
            replaced_scan=replaced_scan, created_at=now,
        ))
        if builtin_judge.auto_mode(contest) == builtin_judge.AUTO_SMART:
            # 智能评测在场次结束后只统一评一遍；评过了才补交的，要它再看一遍
            contest.smart_end_done_at = None
        session.add(EventLog(
            level="info", category="code_manual", contest_id=contest_id, player_id=player_id,
            message="%s 补交 %s 的 %s（%d 字节，%s）" % (operator, player.player_no, rel_path, size, sha256[:8]),
        ))
        return Submitted(rel_path, sha256, size, row.revision, ident, False, queued is not None)


# --------------------------------------------------------------------------- #
# 心跳
# --------------------------------------------------------------------------- #


@dataclass
class ManualView:
    #: 不参与对账的路径
    held: Set[str] = field(default_factory=set)
    #: 待写入的审计事件 (level, category, message, meta)
    events: List[Tuple[str, str, str, dict]] = field(default_factory=list)


#: 心跳每轮都要跑的语句只构造一次：SQLAlchemy 拼一条语句比 SQLite 跑它还贵
_UNSETTLED = (
    select(ManualVersion, SourceVersion)
    .join(SourceVersion, SourceVersion.id == ManualVersion.version_id)
    .where(ManualVersion.player_id == bindparam("player_id"), ManualVersion.settled_at.is_(None))
)


def observe(session: Session, player_id: int, scan: Sequence[Any], now: datetime) -> ManualView:
    """一轮心跳：哪些补交过的路径这一轮不对账。必须在对账之前调用。"""
    view = ManualView()
    pending = session.execute(_UNSETTLED, {"player_id": player_id}).all()
    if not pending:
        return view
    known: Dict[str, Set[str]] = {}
    newest: Dict[str, int] = {}
    for version_id, path, sha in session.execute(
        select(SourceVersion.id, SourceVersion.rel_path, SourceVersion.sha256)
        .where(
            SourceVersion.player_id == player_id,
            SourceVersion.rel_path.in_({version.rel_path for _, version in pending}),
        )
        .order_by(SourceVersion.id)
    ):
        known.setdefault(path, set()).add(sha)
        newest[path] = version_id
    scanned = {entry.path: entry.sha256 for entry in scan}
    for manual, version in pending:
        path, local = version.rel_path, scanned.get(version.rel_path)
        if newest[path] != version.id or local == version.sha256:
            # 之后又收到了更新的版本，或者机器上已经是这一版：从此照常对账
            manual.settled_at = now
        elif local is None or local in known[path] or local == manual.replaced_scan:
            view.held.add(path)
        else:
            manual.settled_at = now
            view.events.append((
                "warning", "code_manual",
                "%s 补交之后，机器上又有了新内容，改收机器上的（补交的那一版在版本历史里）" % path,
                {"path": path, "manual": version.sha256, "scanned": local},
            ))
    return view


def manual_shas(session: Session, player_ids: Iterable[int]) -> Set[Tuple[int, str, str]]:
    """这些选手手工补交过的 ``(选手, 路径, sha256)``，给列表打标记用。"""
    return {
        tuple(row) for row in session.execute(
            select(SourceVersion.player_id, SourceVersion.rel_path, SourceVersion.sha256)
            .join(ManualVersion, ManualVersion.version_id == SourceVersion.id)
            .where(ManualVersion.player_id.in_(set(player_ids)))
        )
    }
