"""评测成绩：列表、矩阵、录入、清理、重新扫描。"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import defer

from ..context import AppContext
from ..judging.precheck import LEVEL_RISK, level_of
from ..models import Contest, EventLog, JudgeRun, Player, Problem, SourceFile, utcnow
from ..schemas import (
    JudgeRunClearIn,
    JudgeRunDetailOut,
    JudgeRunOut,
    JudgeScanOut,
    ManualScoreIn,
    Page,
    PlayerProgressOut,
    ProblemColumnOut,
    ScoreCellOut,
    ScoreMatrixOut,
    ScoreRowOut,
    SimpleAck,
    page_of,
)
from ..services import matching, problem_rules
from .admin import AdminIdentity, _bulk_delete, _count, _iso, require_admin, require_confirm
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


#: 「这条成绩有没有测试点明细」，在库里判。``raw_json`` 是结果文件原文，单份可以有
#: 2 MB：列表只要这一个是非，不该把整场的原文都读进内存（配 ``defer`` 一起用）。
HAS_CASES = func.instr(JudgeRun.raw_json, '"cases"') > 0


@router.get("/contests/{contest_id}/scores", response_model=ScoreMatrixOut)
def score_matrix(
    contest_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ScoreMatrixOut:
    """「选手 × 题目」成绩矩阵。

    **区分"0 分"和"没有成绩"**：``parse_status`` 为 ``missing`` 表示从未收到
    结果，``unparsed`` 表示收到了但看不懂。界面上这两者都不该显示成 0 ——
    那会让教师以为选手考砸了。

    再往下还分一层：``missing`` 里要看清是**交了但还没评测**（``submitted``
    为真）还是**压根没交**。前者等着就行，后者得去问人 —— 教师看矩阵主要
    就是想知道哪几个座位该去催。
    """
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise HTTPException(status_code=404, detail="场次不存在")

        players = list(
            session.execute(
                select(Player).where(Player.contest_id == contest_id).order_by(Player.player_no)
            ).scalars()
        )
        runs = list(
            session.execute(
                select(JudgeRun, HAS_CASES)
                .where(JudgeRun.contest_id == contest_id)
                .options(defer(JudgeRun.raw_json))
            )
        )
        # 列顺序：**先按教师的题目清单**（有稳定的人工顺序），再把只在评测结果里
        # 出现过的题目补在后面。补的那些要标出来 —— 它们可能是漏登记，
        # 也可能是历史遗留；无论哪种都不该被静默隐藏。
        declared = list(
            session.execute(
                select(Problem)
                .where(Problem.contest_id == contest_id)
                .order_by(Problem.order_index, Problem.ident)
            ).scalars()
        )
        rules = [
            matching.ProblemRule(
                ident=row.ident,
                title=row.title,
                patterns=problem_rules.patterns_for(row, ctx.settings),
            )
            for row in declared
        ]

        # "交没交"只看当前活着的文件（deleted_at 为空）。已删除的不算交 ——
        # 删除是 Agent 明确上报的事实，不该被当成"曾经交过"永久保留
        submitted_pairs = set()
        for player_id, rel_path in session.execute(
            select(SourceFile.player_id, SourceFile.rel_path)
            .join(Player, SourceFile.player_id == Player.id)
            .where(Player.contest_id == contest_id, SourceFile.deleted_at.is_(None))
        ):
            ident = matching.match_problem(rel_path, rules)
            if ident is not None:
                submitted_pairs.add((player_id, ident))

        problems = sorted({run.problem for run, _ in runs})
        declared_idents = [row.ident for row in declared]
        declared_set = set(declared_idents)
        undeclared = [name for name in problems if name not in declared_set]

        # 在会话内就把列构造好 —— 不要把 ORM 对象带出 with 块，
        # 那属于"现在能跑，改了 expire_on_commit 就炸"的写法
        columns = [
            ProblemColumnOut(ident=row.ident, title=row.title, declared=True) for row in declared
        ] + [ProblemColumnOut(ident=name, title=None, declared=False) for name in undeclared]

        by_key = {(run.player_id, run.problem): (run, has_cases) for run, has_cases in runs}

        rows: List[ScoreRowOut] = []
        unparsed = 0
        for player in players:
            cells: List[ScoreCellOut] = []
            total = 0
            for ident in declared_idents + undeclared:
                submitted = (player.id, ident) in submitted_pairs
                found = by_key.get((player.id, ident))
                if found is None:
                    cells.append(
                        ScoreCellOut(problem=ident, parse_status="missing", submitted=submitted)
                    )
                    continue
                run, has_cases = found
                if run.parse_status == "unparsed":
                    unparsed += 1
                if run.score:
                    total += run.score
                cells.append(
                    ScoreCellOut(
                        problem=ident,
                        score=run.score,
                        max_score=run.max_score,
                        status=run.status,
                        parse_status=run.parse_status,
                        submitted=submitted,
                        detail=run.detail,
                        updated_at=_iso(run.updated_at),
                        run_id=run.id,
                        has_cases=bool(has_cases),
                        warning_count=int(run.warning_count or 0),
                        risk_count=int(run.risk_count or 0),
                    )
                )
            rows.append(
                ScoreRowOut(
                    player_id=player.id,
                    player_no=player.player_no,
                    player_name=player.name,
                    total=total,
                    cells=cells,
                )
            )

    return ScoreMatrixOut(
        contest_id=contest_id,
        columns=columns,
        rows=rows,
        unparsed=unparsed,
        complete=unparsed == 0,
    )


@router.get("/contests/{contest_id}/scores/progress", response_model=Page[PlayerProgressOut])
def score_progress(
    contest_id: int,
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[PlayerProgressOut]:
    """每位选手交了几道、待评测几道、没交几道（只数登记过的题目）。

    概览页要的只是这几个数。排序与分页和选手列表一致（按考号），
    所以概览页拿同一组 ``limit/offset`` 取到的正好是同一页人；
    代码文件与评测记录也只查这一页，不扫全场。
    """
    with ctx.db.session() as session:
        if session.get(Contest, contest_id) is None:
            raise HTTPException(status_code=404, detail="场次不存在")
        total_players = _count(session, Player, Player.contest_id == contest_id)
        players = list(
            session.execute(
                select(Player)
                .where(Player.contest_id == contest_id)
                .order_by(Player.player_no)
                .limit(page.limit)
                .offset(page.offset)
            ).scalars()
        )
        declared = list(
            session.execute(
                select(Problem)
                .where(Problem.contest_id == contest_id)
                .order_by(Problem.order_index, Problem.ident)
            ).scalars()
        )
        idents = [row.ident for row in declared]
        page_ids = [player.id for player in players]

        judged = set()
        submitted_pairs = set()
        if page_ids and idents:
            judged = set(
                session.execute(
                    select(JudgeRun.player_id, JudgeRun.problem).where(
                        JudgeRun.contest_id == contest_id,
                        JudgeRun.player_id.in_(page_ids),
                        JudgeRun.problem.in_(idents),
                    )
                ).all()
            )
            rules = [
                matching.ProblemRule(
                    ident=row.ident,
                    title=row.title,
                    patterns=problem_rules.patterns_for(row, ctx.settings),
                )
                for row in declared
            ]
            # 与成绩矩阵同一口径：只看活着的文件
            for player_id, rel_path in session.execute(
                select(SourceFile.player_id, SourceFile.rel_path).where(
                    SourceFile.player_id.in_(page_ids), SourceFile.deleted_at.is_(None)
                )
            ):
                ident = matching.match_problem(rel_path, rules)
                if ident is not None:
                    submitted_pairs.add((player_id, ident))

        items = []
        for player in players:
            done = sum(1 for ident in idents if (player.id, ident) in judged)
            waiting = sum(
                1
                for ident in idents
                if (player.id, ident) not in judged and (player.id, ident) in submitted_pairs
            )
            items.append(
                PlayerProgressOut(
                    player_id=player.id,
                    player_no=player.player_no,
                    submitted=done,
                    pending=waiting,
                    missing=len(idents) - done - waiting,
                    total=len(idents),
                )
            )
        return page_of(items, total_players, page)


def flag_condition(warning_col, risk_col, flag: Optional[str]):
    """``flag`` 筛选（§12.11）：``risk`` = 有风险；``warning`` = 有疑似违规（不论有没有风险）；
    ``any`` = 两者之一。None = 不筛。"""
    if flag == "risk":
        return risk_col > 0
    if flag == "warning":
        return warning_col > 0
    if flag == "any":
        return (warning_col > 0) | (risk_col > 0)
    return None

#: 评测记录列表的 ``flag`` 参数
FlagFilter = Literal["any", "warning", "risk"]


@router.get("/contests/{contest_id}/judge/runs", response_model=Page[JudgeRunOut])
def list_judge_runs(
    contest_id: int,
    page: PageParams = Depends(),
    parse_status: Optional[str] = None,
    flag: Optional[FlagFilter] = Query(default=None, description="any / warning（有疑似违规）/ risk（有风险）"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[JudgeRunOut]:
    with ctx.db.session() as session:
        filters = [JudgeRun.contest_id == contest_id]
        if parse_status:
            filters.append(JudgeRun.parse_status == parse_status)
        flagged = flag_condition(JudgeRun.warning_count, JudgeRun.risk_count, flag)
        if flagged is not None:
            filters.append(flagged)

        total = session.execute(
            select(func.count(JudgeRun.id)).where(*filters)
        ).scalar_one()
        stmt = (
            select(JudgeRun, Player.player_no, HAS_CASES)
            .join(Player, JudgeRun.player_id == Player.id)
            .where(*filters)
            .options(defer(JudgeRun.raw_json))
            .order_by(Player.player_no, JudgeRun.problem)
            .limit(page.limit)
            .offset(page.offset)
        )

        items = [
            _judge_run_out(run, player_no, bool(has_cases))
            for run, player_no, has_cases in session.execute(stmt)
        ]
        return page_of(items, total, page)


def _has_cases(run: JudgeRun) -> bool:
    """单条成绩用；列表用 :data:`HAS_CASES`。"""
    return '"cases"' in (run.raw_json or "")


def _judge_run_out(run: JudgeRun, player_no: str, has_cases: bool) -> JudgeRunOut:
    return JudgeRunOut(
        id=run.id,
        player_id=run.player_id,
        player_no=player_no,
        problem=run.problem,
        score=run.score,
        max_score=run.max_score,
        status=run.status,
        parse_status=run.parse_status,
        detail=run.detail,
        source_path=run.source_path,
        updated_at=_iso(run.updated_at) or "",
        has_cases=has_cases,
        warning_count=int(run.warning_count or 0),
        risk_count=int(run.risk_count or 0),
    )


def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return None


def _result_details(raw: Optional[str]) -> Dict[str, Any]:
    """结果文档（``result.json`` 原文或评测任务记下的那份）里的明细字段。

    字段缺失或形状不对的项跳过，不报错。成绩矩阵的明细与评测任务的明细共用它。
    """
    try:
        document = json.loads(raw) if raw else None
    except ValueError:
        document = None
    if not isinstance(document, dict):
        return {}
    cases = []
    for item in document.get("cases") or []:
        if not isinstance(item, dict) or item.get("name") is None:
            continue
        cases.append(
            {
                "name": str(item.get("name"))[:128],
                "status": str(item.get("status") or "")[:16],
                "score": _int_or_none(item.get("score")) or 0,
                "time_ms": _int_or_none(item.get("time_ms")),
                "memory_kb": _int_or_none(item.get("memory_kb")),
                "message": str(item.get("message") or "")[:2000],
                "ratio": _ratio_or_none(item.get("ratio")),
                "max_score": _int_or_none(item.get("max_score")),
                "file": str(item["file"])[:255] if item.get("file") else None,
                "interactor_time_ms": _int_or_none(item.get("interactor_time_ms")),
            }
        )
    subtasks = []
    for item in document.get("subtasks") or []:
        if not isinstance(item, dict):
            continue
        subtasks.append(
            {
                "index": _int_or_none(item.get("index")) or len(subtasks) + 1,
                "score": _int_or_none(item.get("score")) or 0,
                "max_score": _int_or_none(item.get("max_score")) or 0,
                "cases": [str(name)[:128] for name in item.get("cases") or []][:1000],
                "scoring": item["scoring"] if item.get("scoring") in ("max", "sum") else "min",
                "depends": [n for n in map(_int_or_none, item.get("depends") or []) if n is not None][:500],
                "blocked": item.get("blocked") is True,
            }
        )
    precheck_warnings = []
    for item in document.get("precheck_warnings") or []:
        if not isinstance(item, dict) or not item.get("code"):
            continue
        code = str(item.get("code"))[:32]
        precheck_warnings.append(
            {
                "code": code,
                "line": _int_or_none(item.get("line")) or 0,
                "message": str(item.get("message") or "")[:500],
                "excerpt": str(item.get("excerpt") or "")[:200],
                "level": level_of(code),
            }
        )
    risk_events = []
    for item in document.get("risk_events") or []:
        if not isinstance(item, dict) or not item.get("code"):
            continue
        risk_events.append(
            {
                "code": str(item.get("code"))[:32],
                "case": str(item["case"])[:128] if item.get("case") is not None else None,
                "line": _int_or_none(item.get("line")) or 0,
                "message": str(item.get("message") or "")[:500],
                "rule": str(item.get("rule") or "")[:32],
                "excerpt": str(item.get("excerpt") or "")[:200],
                "level": LEVEL_RISK,
            }
        )
    isolated = document.get("isolated")
    return {
        "judge": str(document["judge"])[:64] if document.get("judge") else None,
        "language": str(document["language"])[:16] if document.get("language") else None,
        "isolated": isolated if isinstance(isolated, bool) else None,
        "compile_message": str(document.get("compile_message") or "")[:8000],
        "judged_at": str(document["judged_at"])[:32] if document.get("judged_at") else None,
        "source_sha256": str(document["source_sha256"])[:64] if document.get("source_sha256") else None,
        "judged_source": str(document["source_path"])[:1024] if document.get("source_path") else None,
        "cases": cases,
        "subtasks": subtasks,
        "precheck_warnings": precheck_warnings[:200],
        "risk_events": risk_events[:200],
        "truncated": bool(document.get("truncated")),
        "task_id": _int_or_none(document.get("task_id")),
        "problem_type": str(document["problem_type"])[:16] if document.get("problem_type") else None,
    }


def _ratio_or_none(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0.0, min(1.0, float(value)))


def _run_detail(run: JudgeRun, player_no: str) -> JudgeRunDetailOut:
    """结果文件原文里的测试点明细。"""
    base = _judge_run_out(run, player_no, _has_cases(run)).model_dump()
    return JudgeRunDetailOut(**base, **_result_details(run.raw_json))


@router.get("/contests/{contest_id}/judge/runs/{run_id}", response_model=JudgeRunDetailOut)
def get_judge_run(
    contest_id: int,
    run_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> JudgeRunDetailOut:
    """一条评测记录及其测试点明细。"""
    with ctx.db.session() as session:
        found = session.execute(
            select(JudgeRun, Player.player_no)
            .join(Player, JudgeRun.player_id == Player.id)
            .where(JudgeRun.id == run_id, JudgeRun.contest_id == contest_id)
        ).first()
        if found is None:
            raise HTTPException(status_code=404, detail="评测记录不存在")
        return _run_detail(found[0], found[1])


@router.post("/contests/{contest_id}/judge/rescan", response_model=JudgeScanOut)
def rescan_judge_results(
    contest_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> JudgeScanOut:
    """立即重扫成绩目录（忽略 mtime 缓存）。"""
    from ..services.judge import SCAN_LOCK, scan_contest_results

    # 与后台扫描循环共用一把锁：两边同时给同一格插新行会撞唯一约束
    with SCAN_LOCK, ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise HTTPException(status_code=404, detail="场次不存在")
        report = scan_contest_results(session, ctx.settings, contest, force=True)
        if report.unsettled:
            # 有结果文件刚写过、可能没写完：让后台下一轮再读一遍（已结束的场次平时不扫）
            ctx.judge_dirty_contests.add(contest_id)
        return JudgeScanOut(
            parsed=report.parsed,
            unparsed=report.unparsed,
            unchanged=report.unchanged,
            skipped=report.skipped,
            manual=report.manual,
            errors=report.errors[:50],
        )


@router.put("/contests/{contest_id}/judge/score", response_model=JudgeRunOut)
def set_judge_score(
    contest_id: int,
    payload: ManualScoreIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> JudgeRunOut:
    """教师手工录入或修正成绩。

    这是"解析器覆盖不到"的兜底出口。手工录入的记录会标记成 ``manual``，
    后续自动扫描**不会覆盖**它 —— 教师既然亲手改了，就该由教师负责。
    """
    problem = (payload.problem or "").strip()
    if not problem:
        raise HTTPException(status_code=400, detail="题目标识不能为空")

    with ctx.db.session() as session:
        player = session.get(Player, payload.player_id)
        if player is None or player.contest_id != contest_id:
            raise HTTPException(status_code=404, detail="选手不存在或不属于本场次")

        run = session.execute(
            select(JudgeRun).where(
                JudgeRun.contest_id == contest_id,
                JudgeRun.player_id == payload.player_id,
                JudgeRun.problem == problem,
            )
        ).scalar_one_or_none()

        if run is None:
            run = JudgeRun(
                contest_id=contest_id,
                player_id=payload.player_id,
                problem=problem,
                scanned_at=utcnow(),
            )
            session.add(run)

        run.score = payload.score
        run.max_score = payload.max_score
        run.status = payload.status
        run.parse_status = "manual"
        run.detail = "教师手工录入"
        run.updated_at = utcnow()
        session.flush()

        session.add(
            EventLog(
                level="info",
                category="judge_manual",
                contest_id=contest_id,
                player_id=payload.player_id,
                message="手工录入成绩：%s %s = %s"
                % (player.player_no, problem, payload.score),
            )
        )

        return _judge_run_out(run, player.player_no, _has_cases(run))


@router.delete("/contests/{contest_id}/judge/score", response_model=SimpleAck)
def clear_judge_score(
    contest_id: int,
    player_id: int,
    problem: str,
    confirm: str = Query(..., min_length=1, max_length=200, description="原样输入考号"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """抹掉一条成绩记录（某个选手的某道题）。

    标识用**考号**：教师是在成绩矩阵上指着那一行操作的，矩阵行首显示的就是考号；
    题目标识已经在这个请求的 `problem` 参数里了，再要求拼一遍只会让人打错。

    清掉之后恢复自动扫描；已结束的场次平时不扫，所以标记它补扫一次。
    """
    with ctx.db.session() as session:
        run = session.execute(
            select(JudgeRun).where(
                JudgeRun.contest_id == contest_id,
                JudgeRun.player_id == player_id,
                JudgeRun.problem == problem,
            )
        ).scalar_one_or_none()
        if run is None:
            return SimpleAck(ok=True, detail="没有该记录")
        player = session.get(Player, player_id)
        require_confirm(player.player_no if player else None, confirm, "考号")
        session.delete(run)
    ctx.judge_dirty_contests.add(contest_id)
    return SimpleAck(ok=True, detail="已清除")


@router.post("/contests/{contest_id}/judge/runs/clear", response_model=SimpleAck)
def clear_judge_runs(
    contest_id: int,
    payload: JudgeRunClearIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """清空评测成绩。

    ``keep_manual`` 默认 **True**：**教师手工录入的成绩不会被清掉**。

    这条默认值是有意的：手工录入意味着评测器给不出结果、教师看过代码之后
    亲自判的分。它是全场里最贵的那部分数据，而"重扫一遍"这种常见操作
    恰恰最容易顺手把它清掉。要连手工分一起清，得显式传 ``false``。

    确认内容是**场次 slug**（可选的 ``player_id`` 只是把范围缩小到一个人，
    范围本身仍然属于这场比赛）。
    """
    player_id = payload.player_id
    keep_manual = payload.keep_manual
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise HTTPException(status_code=404, detail="场次不存在")
        require_confirm(contest.slug, payload.confirm, "场次标识")

        conditions = [JudgeRun.contest_id == contest_id]
        if player_id is not None:
            conditions.append(JudgeRun.player_id == player_id)

        kept = 0
        if keep_manual:
            kept = _count(session, JudgeRun, *conditions, JudgeRun.parse_status == "manual")
            conditions.append(JudgeRun.parse_status != "manual")
        removed = _bulk_delete(session, JudgeRun, *conditions)

        session.add(
            EventLog(
                level="warning",
                category="scores_clear",
                contest_id=contest_id,
                message="清空成绩：删除 %d 条，保留手工录入 %d 条" % (removed, kept),
            )
        )

    detail = "已清除 %d 条成绩记录" % removed
    if kept:
        detail += "；保留 %d 条手工录入（要一起清就关掉「保留手工分」）" % kept
    return SimpleAck(ok=True, detail=detail)
