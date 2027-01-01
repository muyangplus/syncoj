"""题目。"""

from __future__ import annotations

import json
from typing import Any, Iterable, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select

from ..config import Settings
from ..context import AppContext
from ..models import Contest, EventLog, Problem, utcnow
from ..paths import PathValidationError, validate_relpath
from ..schemas import (
    ConfirmIn,
    Page,
    ProblemImportOut,
    ProblemMatchIn,
    ProblemMatchOut,
    ProblemOut,
    ProblemStdOut,
    ProblemTestdataOut,
    ProblemUpsert,
    SimpleAck,
    TimeFactors,
    slice_page,
)
from ..services import builtin_judge, contest_time, matching, problem_rules, std_verify, time_factors
from .admin import (
    AdminIdentity,
    _problem_blob_hashes,
    _reclaim_blobs,
    require_admin,
    require_confirm,
)
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _validate_problem_ident(raw: str) -> str:
    """校验题目标识。

    它会同时成为目录名、代码文件名与成绩矩阵列名，所以必须能安全用作**单个**
    路径段。这里先按路径规则校验，再额外禁止斜杠（题目名不该带层级）。
    """
    text = (raw or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="题目标识不能为空")
    if "/" in text:
        raise HTTPException(
            status_code=400, detail="题目标识不能包含斜杠：%s（它应当是单个目录名）" % text
        )
    try:
        validate_relpath(text, max_length=64)
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail="题目标识不合法: %s" % exc)
    return text


def confirm_if_live(
    admin: AdminIdentity, session, title: str, contest_id: int, idents: Iterable[str],
    changes: Iterable[str] = (), state: Any = None,
) -> None:
    """比赛进行中改题目会影响正在考的人：访问令牌要先确认。"""
    contest = session.get(Contest, contest_id)
    if contest_time.in_progress(contest, utcnow()):
        admin.confirm("比赛进行中" + title, contests=[contest.slug], problems=idents, changes=changes, state=state)


@router.get("/contests/{contest_id}/problems", response_model=Page[ProblemOut])
def list_problems(
    contest_id: int,
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[ProblemOut]:
    with ctx.db.session() as session:
        rows = list(
            session.execute(
                select(Problem)
                .where(Problem.contest_id == contest_id)
                .order_by(Problem.order_index, Problem.ident)
            ).scalars()
        )
        return slice_page([_problem_out(row, ctx.settings) for row in rows], page)


@router.post("/contests/{contest_id}/problems", response_model=ProblemImportOut)
def import_problems(
    contest_id: int,
    payload: List[ProblemUpsert],
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ProblemImportOut:
    """批量登记/更新题目。按 ``ident`` 幂等 upsert —— 名单可以反复导。

    单条不合法只跳过那一条并在 ``errors`` 里说明，不让整批失败 ——
    教师一次粘贴十道题，不该因为其中一个名字打错就全部白填。
    """
    if not payload:
        return ProblemImportOut()
    if len(payload) > 200:
        raise HTTPException(status_code=413, detail="单次最多登记 200 道题")

    result = ProblemImportOut()
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise HTTPException(status_code=404, detail="场次不存在")

        existing = {
            row.ident: row
            for row in session.execute(
                select(Problem).where(Problem.contest_id == contest_id)
            ).scalars()
        }
        # 未指定顺序时按提交顺序自动编号，避免全部堆在 0
        auto_order = max([row.order_index for row in existing.values()] + [0])

        for item in payload:
            try:
                ident = _validate_problem_ident(item.ident)
            except HTTPException as exc:
                result.errors.append("%s：%s" % (item.ident, exc.detail))
                continue

            # 先校验模式再落库。顺序反过来的话，"新建一行 → 模式不合法 → continue"
            # 会留下一条只写了一半的题目（session 退出时照样提交）
            try:
                patterns = matching.validate_patterns(item.file_patterns)
            except matching.PatternError as exc:
                result.errors.append("%s：模式不合法（%s）" % (ident, exc))
                continue

            row = existing.get(ident)
            if row is None:
                auto_order += 1
                row = Problem(
                    contest_id=contest_id,
                    ident=ident,
                    order_index=item.order_index or auto_order,
                )
                session.add(row)
                existing[ident] = row
                result.created += 1
            else:
                result.updated += 1
                if item.order_index:
                    row.order_index = item.order_index

            row.title = item.title or row.title
            row.note = item.note or row.note
            # 传了非空模式列表就整体替换（不是追加）—— 编辑时"删掉一个模式"
            # 必须能生效，追加语义做不到这一点
            if patterns:
                row.file_patterns = json.dumps(patterns, ensure_ascii=False)
            session.flush()
            result.problems.append(_problem_out(row, ctx.settings))

        if result.created or result.updated:
            confirm_if_live(
                admin, session, "登记题目", contest_id, [row.ident for row in result.problems],
                changes=["新增 %d 道，更新 %d 道" % (result.created, result.updated)],
            )
            session.add(
                EventLog(
                    level="info",
                    category="problem_import",
                    contest_id=contest_id,
                    message="题目清单更新：新增 %d 道，更新 %d 道"
                    % (result.created, result.updated),
                )
            )

    return result


@router.post("/contests/{contest_id}/problems/match", response_model=ProblemMatchOut)
def match_problem_path(
    contest_id: int,
    payload: ProblemMatchIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ProblemMatchOut:
    """试算「这条相对路径会被算成哪道题」。

    排错专用：教师配完模式想知道对不对，总得有个地方能问。放在服务端是因为
    **匹配只有一份实现** —— 前端自己算一遍，迟早会出现"界面说归 p1、
    实际归了 p2"这种谁也说不清的场面。

    只做匹配，不碰文件系统；``path`` 按普通字符串处理，不需要是已存在的文件。
    """
    with ctx.db.session() as session:
        rules = problem_rules.rules_for(session, contest_id, ctx.settings)

    ident = matching.match_problem(payload.path, rules)
    hit = next((rule for rule in rules if rule.ident == ident), None)
    if hit is None:
        return ProblemMatchOut(path=payload.path, problem=None)

    return ProblemMatchOut(
        path=payload.path,
        problem=hit.ident,
        patterns=list(hit.patterns),
        # 模板和展开结果都回 —— 教师写了 {title}/**，得能看见它变成了 签到题/**
        expanded=[
            matching.expand_pattern(p, hit.ident, hit.title) for p in hit.patterns
        ],
    )


@router.patch("/problems/{problem_id}", response_model=ProblemOut)
def update_problem(
    problem_id: int,
    payload: ProblemUpsert,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ProblemOut:
    with ctx.db.session() as session:
        row = session.get(Problem, problem_id)
        if row is None:
            raise HTTPException(status_code=404, detail="题目不存在")

        ident = _validate_problem_ident(payload.ident)
        before = (row.ident, row.title, row.order_index, row.note, row.file_patterns)
        if ident != row.ident:
            clash = session.execute(
                select(Problem).where(
                    Problem.contest_id == row.contest_id,
                    Problem.ident == ident,
                    Problem.id != problem_id,
                )
            ).scalar_one_or_none()
            if clash is not None:
                raise HTTPException(status_code=409, detail="题目标识 %s 已被占用" % ident)
            # 验题记录按标识对题，标识又是评测配置的一部分：旧的作废、重新验
            std_verify.forget(session, row.contest_id, [row.ident])
            row.ident = ident
            std_verify.refresh(session, row, admin.username)

        row.title = payload.title
        row.note = payload.note
        if payload.order_index:
            row.order_index = payload.order_index

        # 同 import：传了就整体替换。传空列表 = 回到默认模式
        try:
            patterns = matching.validate_patterns(payload.file_patterns)
        except matching.PatternError as exc:
            raise HTTPException(status_code=400, detail="模式不合法: %s" % exc)
        row.file_patterns = json.dumps(patterns, ensure_ascii=False) if patterns else None

        session.flush()
        after = (row.ident, row.title, row.order_index, row.note, row.file_patterns)
        confirm_if_live(
            admin, session, "修改题目", row.contest_id, [before[0]], state=before,
            changes=[
                "%s：%s → %s" % (name, old or "无", new or "无")
                for name, old, new in zip(("标识", "标题", "顺序", "备注", "归题模式"), before, after) if old != new
            ],
        )
        return _problem_out(row, ctx.settings)


@router.delete("/problems/{problem_id}", response_model=SimpleAck)
def delete_problem(
    problem_id: int,
    confirm: str = Query(..., min_length=1, max_length=200, description="原样输入题目标识"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """删除题目登记。

    只删"清单里的一条"，**不动已有的成绩记录** —— 已经收到的评测结果不该因为
    清单调整而消失。那些成绩会以"未登记"的形式继续显示在矩阵里。
    """
    with ctx.db.session() as session:
        row = session.get(Problem, problem_id)
        if row is None:
            return SimpleAck(ok=True, detail="没有该题目")
        require_confirm(row.ident, confirm, "题目标识")
        ident = row.ident
        hashes = _problem_blob_hashes(session, [row.id])
        admin.confirm("删除题目", problems=[ident], typed=confirm, state=hashes)
        std_verify.forget(session, row.contest_id, [ident])
        session.delete(row)
    _reclaim_blobs(ctx, hashes)
    return SimpleAck(ok=True, detail="已删除题目 %s（已有成绩记录保留）" % ident)


@router.post("/contests/{contest_id}/problems/clear", response_model=SimpleAck)
def clear_problems(
    contest_id: int,
    payload: ConfirmIn,
    idents: Optional[str] = None,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """批量删除题目登记。

    ``idents`` 是逗号分隔的题目标识；**留空表示清空整份清单**。

    和单条删除一样，**不动已有成绩记录** —— 它们会以「未登记」继续出现在矩阵里。
    这一点必须说清楚：教师看到"清空清单"很容易以为成绩也一起没了，
    于是不敢动，或者反过来以为清干净了结果成绩还在。

    确认内容是**场次 slug**：即便只删其中几道题，范围也还是"这场比赛的题目清单"。
    """
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise HTTPException(status_code=404, detail="场次不存在")
        require_confirm(contest.slug, payload.confirm, "场次标识")

        stmt = select(Problem).where(Problem.contest_id == contest_id)
        wanted: Optional[List[str]] = None
        if idents is not None and idents.strip():
            wanted = [item.strip() for item in idents.split(",") if item.strip()]
            stmt = stmt.where(Problem.ident.in_(wanted))

        rows = list(session.execute(stmt).scalars())
        removed = [row.ident for row in rows]
        hashes = _problem_blob_hashes(session, [row.id for row in rows])
        admin.confirm("批量删除题目", contests=[contest.slug], problems=removed, typed=payload.confirm, state=hashes)
        std_verify.forget(session, contest_id, removed)
        for row in rows:
            session.delete(row)

        if removed:
            session.add(
                EventLog(
                    level="warning",
                    category="problem_clear",
                    contest_id=contest_id,
                    message="删除题目登记 %d 条：%s"
                    % (len(removed), "、".join(removed[:20])),
                )
            )

    _reclaim_blobs(ctx, hashes)
    detail = "已删除 %d 道题的登记" % len(removed)
    if removed:
        detail += "（已有成绩记录保留，会以「未登记」显示在矩阵里）"
    return SimpleAck(ok=True, detail=detail)


def _problem_out(row: Problem, settings: Settings) -> ProblemOut:
    return ProblemOut(
        id=row.id,
        contest_id=row.contest_id,
        ident=row.ident,
        title=row.title,
        order_index=int(row.order_index),
        note=row.note,
        # 把实际生效的模式一并给前端 —— 否则界面得自己推默认值，
        # 而默认值是可配置的（settings.default_file_pattern），前端推不出来
        file_patterns=problem_rules.patterns_for(row, settings),
        judge_mode=row.judge_mode or "external",
        time_limit_ms=row.time_limit_ms,
        memory_limit_mb=row.memory_limit_mb,
        stack_limit_mb=row.stack_limit_mb,
        io_mode=row.io_mode or "stdio",
        input_file=row.input_file or None,
        output_file=row.output_file or None,
        compile_flags=row.compile_flags,
        testdata=_testdata_out(row),
        problem_type=row.problem_type or "traditional",
        compare_mode=row.compare_mode or "both",
        time_factors=TimeFactors(**time_factors.load(row.time_factors)),
        retest_percent=builtin_judge.retest_percent_of(row),
        std=ProblemStdOut(name=row.std_name or "", size=int(row.std_size or 0), sha256=row.std_sha256)
        if row.std_sha256 else None,
    )


def _testdata_out(row: Problem) -> Optional[ProblemTestdataOut]:
    if not row.testdata_sha256:
        return None
    try:
        info = json.loads(row.testdata_info or "{}")
    except ValueError:
        info = {}
    return ProblemTestdataOut(
        name=row.testdata_name or "",
        size=int(row.testdata_size or 0),
        sha256=row.testdata_sha256,
        cases=int(info.get("cases") or 0),
        subtasks=int(info.get("subtasks") or 0),
        has_checker=bool(info.get("has_checker")),
        total_score=int(info.get("total_score") or 0),
        declared_type=info.get("declared_type") or None,
        detected_type=info.get("detected_type") or None,
        checker_protocol=info.get("checker_protocol") or None,
        checker_points=info.get("checker_points") or None,
        has_interactor=bool(info.get("has_interactor")),
        grader_files=[str(n) for n in info.get("grader_files") or []][:50],
        answer_count=len(info.get("answer_names") or {}),
        answer_exts=[str(n) for n in info.get("answer_exts") or []][:20],
        warnings=[
            {"code": str(w.get("code") or "")[:32], "message": str(w.get("message") or "")[:300]}
            for w in info.get("warnings") or [] if isinstance(w, dict)
        ][:50],
    )
