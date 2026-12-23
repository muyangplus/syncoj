"""管理端：复制场次（§4.12）。

沿用题目（含评测设置与数据包）、自动评测设置、名单与选手；**不带过去**的是一切
"这一场自己发生的事"与会自己动的东西：代码、成绩、下发文件与下发任务、定时下发、
考试时间、考生页密码。新场次一律从「筹备中」开始，机器不会因为复制而进到新场次。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from fastapi import APIRouter, Depends
from sqlalchemy import select

from ..config import Settings
from ..context import AppContext
from ..errors import ApiError
from ..models import Contest, ContestStatus, EventLog, Player, Problem, ProblemFile, Roster
from ..paths import slugify
from ..schemas import ContestCloneIn, ContestOut
from .admin import AdminIdentity, _parse_iso, require_admin, _require_valid_window
from .admin_contests import _contest_out
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

#: 场次上沿用的列。**白名单**：以后给场次加的列默认不带过去，要沿用得在这里写明 ——
#: 漏带一项设置能在新场次里看见并补上，误带一个时间点或密码则没人会发现。
_CONTEST_FIELDS = (
    "note",
    "default_roster_id",
    "auto_judge",
    "auto_judge_delay",
    "smart_stable_seconds",
    "smart_idle_seconds",
    "smart_near_end_seconds",
    "smart_cooldown_seconds",
    "smart_queue_factor",
)
_PLAYER_FIELDS = ("player_no", "name", "seat", "group_name")
#: 题目反过来是**黑名单**：题目的列全是题目设置，新加的列理应一起复制。
_PROBLEM_SKIP = frozenset(("id", "contest_id", "created_at"))

_SLUG_MAX = 64


def _pick(row: Any, fields) -> Dict[str, Any]:
    return {name: getattr(row, name) for name in fields}


def _free_slug(session, settings: Settings, source_slug: str) -> str:
    """``<原标识>-copy``，被占用就 ``-copy-2``、``-copy-3``…

    磁盘上还留着同名目录的也算占用：删场次不删 ``source/`` 与 ``judge_result/``，
    复用那个标识会让成绩扫描把上一场的旧成绩读进新场次。
    """
    taken = set(session.execute(select(Contest.slug)).scalars())
    roots = (Path(settings.source_root), Path(settings.judge_result_root))
    number = 1
    while True:
        suffix = "-copy" if number == 1 else "-copy-%d" % number
        slug = source_slug[: _SLUG_MAX - len(suffix)] + suffix
        if slug not in taken and not any((root / slug).exists() for root in roots):
            return slug
        number += 1


@router.post("/contests/{contest_id}/clone", response_model=ContestOut)
def clone_contest(
    contest_id: int,
    payload: ContestCloneIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ContestOut:
    """复制场次：题目、评测设置、数据包、名单与选手。新场次是「筹备中」。"""
    starts_at = _parse_iso(payload.starts_at, "开考时间")
    ends_at = _parse_iso(payload.ends_at, "结束时间")
    _require_valid_window(starts_at, ends_at)

    with ctx.db.session() as session:
        source = session.get(Contest, contest_id)
        if source is None:
            raise ApiError(404, "not_found", "场次不存在")

        if (payload.slug or "").strip():
            slug = slugify(payload.slug, fallback="contest")
            if session.execute(select(Contest.id).where(Contest.slug == slug)).first():
                raise ApiError(409, "conflict", "场次标识已存在: %s" % slug)
        else:
            slug = _free_slug(session, ctx.settings, source.slug)

        contest = Contest(
            slug=slug,
            name=payload.name,
            status=ContestStatus.DRAFT,
            starts_at=starts_at,
            ends_at=ends_at,
            **_pick(source, _CONTEST_FIELDS),
        )
        session.add(contest)
        session.flush()

        problem_fields = [
            column.name for column in Problem.__table__.columns if column.name not in _PROBLEM_SKIP
        ]
        problems = list(
            session.execute(
                select(Problem).where(Problem.contest_id == source.id).order_by(Problem.id)
            ).scalars()
        )
        # 数据包按内容寻址：两场的题指向同一份 blob，回收时按引用判断，删掉哪一场都不影响另一场
        copies = {row.id: Problem(contest_id=contest.id, **_pick(row, problem_fields)) for row in problems}
        session.add_all(copies.values())
        session.flush()
        # 题面与附件（ADR-0021）同样只抄引用
        session.add_all(
            ProblemFile(
                problem_id=copies[item.problem_id].id, kind=item.kind, path=item.path,
                sha256=item.sha256, size=item.size,
            )
            for item in session.execute(
                select(ProblemFile).join(Problem, ProblemFile.problem_id == Problem.id)
                .where(Problem.contest_id == source.id)
            ).scalars()
        )

        players = []
        if payload.copy_players:
            players = list(
                session.execute(
                    select(Player).where(Player.contest_id == source.id).order_by(Player.id)
                ).scalars()
            )
            session.add_all(
                Player(contest_id=contest.id, **_pick(row, _PLAYER_FIELDS)) for row in players
            )

        session.add(
            EventLog(
                level="info",
                category="contest_clone",
                contest_id=contest.id,
                message="从场次「%s」（%s）复制：题目 %d 道，选手 %d 名"
                % (source.name, source.slug, len(problems), len(players)),
            )
        )
        session.flush()
        roster = (
            session.get(Roster, contest.default_roster_id) if contest.default_roster_id else None
        )
        return _contest_out(contest, player_count=len(players), online_count=0, roster=roster)
