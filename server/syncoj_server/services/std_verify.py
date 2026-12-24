"""标程验题（§12.18）：考前用标程跑一遍数据包，提前发现数据错误与时限过紧。

验题就是一条没有选手的评测任务（``judge_task.trigger = verify``、``player_id`` 为 NULL），和选手的任务
走同一个队列、同一台评测机、同一套判分 —— 换一条路径跑出来的用时没有参考价值。结果只在这里读，
不写 ``result.json``，不进评测记录、进度与成绩。每道题只留最近一次。

"验过之后又改了题" 按 ``judge_key``（数据包、评测配置、代码的指纹）判：和当前算出来的不同就是过期。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import select

from ..models import Contest, ContestStatus, JudgeTask, Problem, iso_utc, utcnow
from ..schemas import StdVerifyOut
from . import builtin_judge

#: 标程最慢的点超过时限的这个比例就算偏紧（时限至少留到标程的两倍，是出题的通行做法）
TIGHT_RATIO = 0.5


def verifiable(problem: Problem) -> bool:
    """这道题现在能不能验：自带评测、有数据包、有标程。提交答案题没有程序可跑。"""
    return bool(
        builtin_judge.is_builtin(problem)
        and problem.testdata_sha256
        and problem.std_sha256
        and builtin_judge.problem_type_of(problem) != "answer_only"
    )


def forget(session, contest_id: int, idents: Iterable[str]) -> None:
    """这些题的验题作废：在评的取消（评测机交结果时得到 404，丢掉那份结果），其余删掉。"""
    _discard(session, contest_id, idents, keep=())


def enqueue(session, contest_id: int, problems: Sequence[Problem], requested_by: Optional[str]) -> int:
    tasks = [
        JudgeTask(
            contest_id=contest_id, player_id=None, problem=row.ident, status=builtin_judge.QUEUED,
            trigger=builtin_judge.VERIFY, requested_by=requested_by,
            # 用时要现测，不能抄旧结果
            rerun=True, priority=builtin_judge.PRIORITY_MANUAL,
        )
        for row in problems
    ]
    session.add_all(tasks)
    session.flush()
    _discard(session, contest_id, [row.ident for row in problems], keep=[task.id for task in tasks])
    return len(tasks)


def _discard(session, contest_id: int, idents: Iterable[str], keep: Sequence[int]) -> None:
    """在评的只取消、不删行：SQLite 会把删掉的最大 id 发给下一个任务，同一台评测机并发评着两个时，
    旧任务的结果就会交到新任务头上。"""
    old = (
        JudgeTask.contest_id == contest_id,
        # 验题任务没有选手：写出来才用得上 (contest_id, player_id, problem) 索引，不扫全场的任务
        JudgeTask.player_id.is_(None),
        JudgeTask.problem.in_(list(idents)),
        JudgeTask.trigger == builtin_judge.VERIFY,
        JudgeTask.id.notin_(list(keep)),
    )
    for task in session.execute(select(JudgeTask).where(*old)).scalars().all():
        if task.status == builtin_judge.RUNNING:
            task.status = builtin_judge.CANCELLED
            task.outcome = builtin_judge.CANCELLED_OUTCOME
            task.finished_at = utcnow()
            task.worker_id = task.lease_until = task.phase = None
        else:
            session.delete(task)
    session.flush()


def refresh(session, problem: Problem, requested_by: Optional[str], now: Optional[datetime] = None) -> bool:
    """标程、数据包或评测设置改过之后调用：上一次验题对不上当前的题就自动重验。

    比赛进行中不自动排：评测机要留给选手的代码。教师仍可手动验。
    """
    contest = session.get(Contest, problem.contest_id)
    if contest.status == ContestStatus.ARCHIVED or builtin_judge.contest_in_progress(contest, now or utcnow()):
        return False
    if not verifiable(problem):
        return False
    task = _latest(session, contest.id).get(problem.ident)
    if task is not None and (task.status == builtin_judge.QUEUED or not _stale(problem, task)):
        return False
    enqueue(session, contest.id, [problem], requested_by)
    return True


def results(
    session, contest_id: int, problems: Iterable[Problem], now: Optional[datetime] = None,
) -> List[Tuple[Problem, StdVerifyOut]]:
    """各题的验题状态。只含自带评测、有程序可跑的题。"""
    tasks = _latest(session, contest_id)
    abilities = builtin_judge.online_abilities(session, now or utcnow())
    return [
        (row, _result(row, tasks.get(row.ident), abilities))
        for row in problems
        if builtin_judge.is_builtin(row) and builtin_judge.problem_type_of(row) != "answer_only"
    ]


def _latest(session, contest_id: int) -> Dict[str, JudgeTask]:
    rows = session.execute(
        select(JudgeTask)
        .where(JudgeTask.contest_id == contest_id, JudgeTask.player_id.is_(None),
               JudgeTask.trigger == builtin_judge.VERIFY,
               JudgeTask.status != builtin_judge.CANCELLED)
        # 不在库里排序：带 ORDER BY id 时规划器会为了省这次排序去扫全场的任务
    ).scalars()
    return {row.problem: row for row in sorted(rows, key=lambda row: row.id)}


def _stale(problem: Problem, task: JudgeTask) -> bool:
    """任务评的不是当前这道题。还没领走的任务没有指纹，领的时候才取当前的内容。"""
    return task.judge_key != builtin_judge.judge_key(
        problem, problem.std_sha256 or "", problem.std_name)


def _result(problem: Problem, task: Optional[JudgeTask], abilities) -> StdVerifyOut:
    config = builtin_judge.problem_config(problem, problem.std_name)
    out = StdVerifyOut(
        problem_id=problem.id,
        ident=problem.ident,
        state="none",
        time_limit_ms=config["time_limit_ms"],
        memory_limit_mb=config["memory_limit_mb"],
    )
    if not problem.std_sha256:
        return out
    if task is None:
        out.state = "unverified"
        return out
    if task.status == builtin_judge.QUEUED:
        out.state = "queued"
        out.unservable = builtin_judge.lacking(problem, abilities)
        return out
    out.task_id = task.id
    out.has_result = bool(task.result_json)
    out.score, out.max_score, out.outcome = task.score, task.max_score, task.outcome
    out.error = task.error
    out.finished_at = iso_utc(task.finished_at)
    out.max_time_ms, out.max_memory_kb = _peaks(task.result_json)
    if task.status == builtin_judge.RUNNING:
        out.state = "running"
    elif task.judge_key and _stale(problem, task):
        out.state = "stale"
    elif task.status != builtin_judge.DONE or task.outcome == builtin_judge.SYSTEM_ERROR:
        out.state = "error"
    elif task.outcome != "AC" or task.score != task.max_score:
        out.state = "failed"
    elif out.max_time_ms is not None and out.max_time_ms > config["time_limit_ms"] * TIGHT_RATIO:
        out.state = "tight"
    else:
        out.state = "passed"
    return out


def _peaks(raw: Optional[str]) -> Tuple[Optional[int], Optional[int]]:
    """测试点里最大的用时（ms）与内存（KB）。"""
    try:
        document = json.loads(raw or "{}")
    except ValueError:
        return None, None
    cases = [case for case in document.get("cases") or [] if isinstance(case, dict)]
    return _largest(cases, "time_ms"), _largest(cases, "memory_kb")


def _largest(cases: List[Dict[str, Any]], key: str) -> Optional[int]:
    values = [case[key] for case in cases if isinstance(case.get(key), (int, float))]
    return int(max(values)) if values else None
