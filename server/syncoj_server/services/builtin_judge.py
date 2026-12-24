"""自带评测的任务队列（§12）：排任务、领任务（租约）、选代码、写 ``result.json``。

worker 经 HTTP 来领（``api/judge.py``），与 Agent 同一种形状：服务端持有全部状态，worker
碰不到数据库、私钥与 ``source/`` 目录本身，只拿得到"这个任务要用的两份内容"。

成绩**不直接写表**：写进 ``judge_result/<场次>/<选手>/<题目>/result.json``，由现有的扫描器
收进矩阵。手工录入的成绩照旧不会被覆盖，外部评测器与自带评测可以在同一场里混用。

按版本记（§12.9）：任务即历史，每个任务记下评的是哪一版代码（``source_version``）与结果；
同一 (数据包, 评测配置, 代码) 评过就直接抄结果、不占评测机；场次开了自动入队时，收到某题的
新版本就排一个带去抖的任务。评历史版本（``rejudge``）的结果只进历史，教师「采用」才写
``result.json``。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import delete, func, select, update

from ..judging.languages import FEATURE_PREFIX, LANGUAGES, OPTIONAL_LANGUAGES, optional_language_of, suffixes_of
from ..judging.precheck import count_flags
from ..models import Contest, ContestStatus, JudgeTask, Player, Problem, SourceFile, SourceVersion, utcnow
from ..paths import safe_join
from . import matching, problem_rules, time_factors

LEASE_SECONDS = 15 * 60
#: 评测机没报在评的任务，派出去（或上次续租）超过这么多秒才退回队列。评测机交结果（含断网
#: 重试）期间仍把它报在 ``running`` 里，所以这里只要盖住一次请求的往返
LOST_LEASE_GRACE_SECONDS = 60
MAX_ATTEMPTS = 3
DEFAULT_TIME_LIMIT_MS = 1000
DEFAULT_MEMORY_LIMIT_MB = 256
#: 领到的评测机评不了这种语言时，过这么多秒再发
LANGUAGE_RETRY_SECONDS = 30
RESULT_FILE_NAME = "result.json"
MAX_RESULT_BYTES = 2 * 1024 * 1024

QUEUED, RUNNING, DONE, FAILED, CANCELLED = "queued", "running", "done", "failed", "cancelled"
#: 失败任务的两类（§12.5 状态词）：选代码 / 题目配置失败 = SF（重新评测即可），评测机连续出错 = SE
SUBMIT_FAILED, SYSTEM_ERROR = "SF", "SE"
#: 被教师取消的任务（§12.5）：不写 result.json；正在评的评测机交结果时 404 丢掉
CANCELLED_OUTCOME = "CA"
#: 在评任务的阶段（评测机上报）
PHASES = ("compiling", "judging")

#: 题型（§12.13）。没声明能力的评测机（旧评测机、/lease）只领传统题
TRADITIONAL = "traditional"
PROBLEM_TYPES = ("traditional", "grader", "answer_only", "interactive")
#: 评测机在 features 里用 ``type:<题型>`` 报它能评的题型
TYPE_FEATURE_PREFIX = "type:"
#: 子任务依赖与计分方式：旧评测机不认数据包里的这两个键、会按捆绑算错分，所以只派给报了这项能力的。
#: 数据包用到时摘要（``testdata_info``）里有同名的键
SUBTASK_RULES = "subtask_rules"
#: 单独的栈限制：旧评测机会当没有，爆栈的程序也能过
STACK_LIMIT = "stack_limit"

#: 略微超时自动重测：默认开启，超过时限不到这个百分比才重测（§12.23）
DEFAULT_RETEST_PERCENT, MAX_RETEST_PERCENT = 10, 50

#: 触发方式：收到新版本自动排 / 智能模式判断"可能写完了"才排（§12.12）/ 教师排（评最新版）/
#: 教师指定历史版本重测
AUTO, SMART, MANUAL, REJUDGE = "auto", "smart", "manual", "rejudge"
#: 标程验题（§12.18，``services/std_verify.py``）：没有选手，不进评测记录与成绩
VERIFY = "verify"
#: 验题任务报给评测机、显示在界面上的"考号"
STD_LABEL = "标程"
TRIGGERS = (AUTO, SMART, MANUAL, REJUDGE)

#: 领任务的优先级（大的先领，§12.12）。智能模式各信号的优先级在 ``smart_judge.PRIORITY``，
#: 都落在手动与收到新版本即评之间
PRIORITY_MANUAL = 100
PRIORITY_AUTO = 10

#: 场次的自动入队开关：关闭 / 收到新版本即评 / 智能（§12.12）
AUTO_OFF, AUTO_ON_CHANGE, AUTO_SMART = "off", "on_change", "smart"
AUTO_MODES = (AUTO_OFF, AUTO_ON_CHANGE, AUTO_SMART)
DEFAULT_AUTO_DELAY = 60
MAX_AUTO_DELAY = 3600

#: 不复用的结果：评测系统自己的错（SE）不该被抄给下一次
_NOT_REUSABLE = ("SE",)


def problem_type_of(row: Problem) -> str:
    return row.problem_type or TRADITIONAL


def testdata_info(row: Problem) -> Dict[str, Any]:
    try:
        info = json.loads(row.testdata_info or "{}")
    except ValueError:
        return {}
    return info if isinstance(info, dict) else {}


def answer_names(row: Problem) -> Dict[str, str]:
    """提交答案题：测试点 → 答案文件名（``{ident}`` 已展开）。没有数据包为空。"""
    names = testdata_info(row).get("answer_names") or {}
    if not isinstance(names, dict):
        return {}
    return {str(case): str(name).replace("{ident}", row.ident) for case, name in names.items()}


def retest_percent_of(row: Problem) -> int:
    """略微超时自动重测的幅度（§12.23）：没设过就是默认值，0 = 不重测。"""
    return DEFAULT_RETEST_PERCENT if row.retest_percent is None else int(row.retest_percent)


def store_retest_percent(value: Optional[int]) -> Optional[int]:
    """存进库的写法：默认值存 NULL。"""
    return None if value == DEFAULT_RETEST_PERCENT else value


def problem_config(row: Problem, source_name: Optional[str] = None) -> Dict[str, Any]:
    """发给评测机的题目配置。时限按 ``source_name`` 的语言乘好倍数（§12.21）。"""
    return {
        "ident": row.ident,
        "time_limit_ms": time_factors.limit_for(
            int(row.time_limit_ms or DEFAULT_TIME_LIMIT_MS), row.time_factors, source_name),
        "memory_limit_mb": int(row.memory_limit_mb or DEFAULT_MEMORY_LIMIT_MB),
        "io_mode": row.io_mode or "stdio",
        "input_file": row.input_file or None,
        "output_file": row.output_file or None,
        "compile_flags": row.compile_flags or None,
        "problem_type": problem_type_of(row),
        "compare_mode": row.compare_mode or "both",
        "stack_limit_mb": row.stack_limit_mb or None,
        "retest_percent": retest_percent_of(row),
    }


#: checker 判定口径的版本：0.5 起 checker 按 stderr 前缀判（部分分、格式错），之前评过的
#: 有 checker 的结果不能再复用
CHECKER_REVISION = 2


def judge_key(problem: Problem, source_sha256: str, source_name: Optional[str] = None) -> str:
    """(数据包 sha, 评测配置, 代码 sha) 的指纹：三者都相同的两次评测，结果没有理由不同。

    题型、比较方式、栈限制与重测幅度是默认值（传统题、两种空白都忽略、不限、10%）时不进指纹，老题目的指纹与以前相同；
    有 checker 的题带上判定口径的版本。``source_name`` 是 Python / Java / Kotlin 时带上语言：
    先存成 ``a.py`` 再改名 ``a.cpp`` 的同一份内容，不能复用按 Python 评出来的编译错误。"""
    config = problem_config(problem, source_name)
    if config["problem_type"] == TRADITIONAL:
        config.pop("problem_type")
    if config["compare_mode"] == "both":
        config.pop("compare_mode")
    if config["stack_limit_mb"] is None:
        config.pop("stack_limit_mb")
    if config["retest_percent"] == DEFAULT_RETEST_PERCENT:
        config.pop("retest_percent")
    if testdata_info(problem).get("has_checker"):
        config["checker_revision"] = CHECKER_REVISION
    language = optional_language_of(source_name or "")
    if language:
        config["language"] = language
    raw = json.dumps(
        {"config": config, "testdata": problem.testdata_sha256, "source": source_sha256},
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def judgeable_path(problem: Problem, rel_path: str, settings) -> bool:
    """归到这道题的这个文件能不能当评测对象：提交答案题是答案文件，其余是认得的源文件。"""
    name = PurePosixPath(rel_path).name
    if problem_type_of(problem) == "answer_only":
        return name in set(answer_names(problem).values())
    if name in grader_names(problem):
        return False
    return accepts_source(rel_path, problem_rules.rules_of([problem], settings)[0])


def accepts_source(rel_path: str, rule: matching.ProblemRule) -> bool:
    """这个文件的语言这道题收不收。C / C++ 一直收；Python / Java / Kotlin 要代码路径里有一条
    **写明了后缀**的模式命中它（``{ident}/{ident}.py``）。

    只靠 ``{ident}/**`` 不算：那种题的目录里常有选手自己的 ``.py`` 对拍脚本，与 ``.cpp`` 同名时
    会变成"分不清评哪一份"，而教师并没有打算收 Python。"""
    if PurePosixPath(rel_path).suffix.lower() not in LANGUAGES:
        return False
    language = optional_language_of(rel_path)
    if language is None:
        return True
    explicit = [pattern for pattern in rule.patterns if pattern.lower().endswith(suffixes_of(language))]
    if not explicit:
        return False
    narrowed = matching.ProblemRule(ident=rule.ident, title=rule.title, patterns=explicit)
    return matching.match_problem(rel_path, [narrowed]) == rule.ident


def grader_names(problem: Problem) -> set:
    """函数交互题数据包里出题人的文件名（grader 与附带文件）：选手目录里同名的文件不当作选手代码。"""
    if problem_type_of(problem) != "grader":
        return set()
    info = testdata_info(problem)
    return {str(n) for n in (info.get("grader_names") or []) + (info.get("grader_files") or [])}


def is_builtin(row: Problem) -> bool:
    return (row.judge_mode or "external") == "builtin"


def trigger_of(task: JudgeTask) -> str:
    return task.trigger or MANUAL


def is_verify(task: JudgeTask) -> bool:
    return task.trigger == VERIFY


def is_pinned(task: JudgeTask) -> bool:
    """钉死了版本的任务（评历史版本）：结果只进历史，不自动写 ``result.json``。"""
    return trigger_of(task) == REJUDGE


def auto_mode(contest: Contest) -> str:
    return contest.auto_judge or AUTO_OFF


def auto_delay(contest: Contest) -> int:
    value = contest.auto_judge_delay
    return DEFAULT_AUTO_DELAY if value is None else max(0, min(int(value), MAX_AUTO_DELAY))


def contest_in_progress(contest: Contest, now: datetime) -> bool:
    """还在考：状态是进行中 / 封榜，或者结束时间还没到。此时评测拿到的是考到一半的代码。"""
    if contest.is_active:
        return True
    return contest.ends_at is not None and now < contest.ends_at


def latest_target():
    """评最新版的任务（auto / manual，含迁移前 trigger 为空的老任务）。"""
    return JudgeTask.trigger.is_(None) | (JudgeTask.trigger != REJUDGE)


def enqueue(
    session,
    contest_id: int,
    idents: Iterable[str],
    player_ids: Iterable[int],
    *,
    trigger: str = MANUAL,
    requested_by: Optional[str] = None,
    rerun: bool = False,
) -> int:
    """为 (选手 × 题目) 排"评最新版"的任务，代码在领任务时才选定。

    同一对**还在排队**的最新版任务先删掉（它们领到时选的也是同一份最新代码，留着只是重复）；
    正在跑的、已完成的留着 —— 任务即历史。正在跑的那条交回结果时，若已有更新版本的结果写进了
    ``result.json``，它只进历史（见 :func:`_should_apply`）。
    """
    idents = list(idents)
    player_ids = list(player_ids)
    if not idents or not player_ids:
        return 0
    session.execute(
        delete(JudgeTask).where(
            JudgeTask.contest_id == contest_id,
            JudgeTask.problem.in_(idents),
            JudgeTask.player_id.in_(player_ids),
            JudgeTask.status == QUEUED,
            latest_target(),
        ).execution_options(synchronize_session=False)
    )
    count = 0
    for player_id in player_ids:
        for ident in idents:
            session.add(JudgeTask(
                contest_id=contest_id, player_id=player_id, problem=ident, status=QUEUED,
                trigger=trigger, requested_by=requested_by, rerun=bool(rerun),
                priority=PRIORITY_AUTO if trigger == AUTO else PRIORITY_MANUAL,
            ))
            count += 1
    return count


def enqueue_version(
    session,
    contest_id: int,
    version: SourceVersion,
    ident: str,
    *,
    requested_by: Optional[str] = None,
    rerun: bool = False,
) -> JudgeTask:
    """重测某个历史版本（``rejudge``）：版本在排任务时钉死，结果只进历史。"""
    session.execute(
        delete(JudgeTask).where(
            JudgeTask.source_version_id == version.id,
            JudgeTask.problem == ident,
            JudgeTask.status == QUEUED,
            JudgeTask.trigger == REJUDGE,
        ).execution_options(synchronize_session=False)
    )
    task = JudgeTask(
        contest_id=contest_id, player_id=version.player_id, problem=ident, status=QUEUED,
        trigger=REJUDGE, requested_by=requested_by, rerun=bool(rerun), priority=PRIORITY_MANUAL,
        source_version_id=version.id, source_path=version.rel_path, source_sha256=version.sha256,
    )
    session.add(task)
    session.flush()
    return task


def classify(session, contest_id: int, rel_paths: Iterable[str], settings) -> Dict[str, Optional[str]]:
    """按**当前**题目模式给一批路径归题。"""
    rules = problem_rules.rules_for(session, contest_id, settings)
    return {path: (matching.match_problem(path, rules) or None) for path in set(rel_paths)}


def judgeable_ident(session, contest_id: int, rel_path: str, settings) -> Optional[str]:
    """这个路径归到的、能自带评测的题（自带评测、有数据包、是这道题的评测对象）；否则 None。"""
    ident = classify(session, contest_id, [rel_path], settings)[rel_path]
    if not ident:
        return None
    problem = session.execute(
        select(Problem).where(Problem.contest_id == contest_id, Problem.ident == ident)
    ).scalar_one_or_none()
    if problem is None or not is_builtin(problem) or not problem.testdata_sha256:
        return None
    if not judgeable_path(problem, rel_path, settings):
        return None
    return ident


def record_version(
    session, contest_id: int, player_id: int, rel_path: str, sha256: str, size: int, now: datetime, settings
) -> SourceVersion:
    """Agent 传上来一份新内容：记一条版本。归题出错不影响收代码，题目留空。"""
    try:
        ident = classify(session, contest_id, [rel_path], settings)[rel_path]
    except Exception:  # pragma: no cover - 归题出错不该挡住收代码
        ident = None
    version = SourceVersion(
        player_id=player_id, rel_path=rel_path, sha256=sha256, size=int(size or 0),
        received_at=now, problem=ident,
    )
    session.add(version)
    session.flush()
    return version


def auto_enqueue(session, contest: Contest, player_id: int, rel_path: str, now: datetime, settings) -> Optional[str]:
    """场次开了自动入队时，为收到新版本的 (选手, 题目) 排一个带去抖的任务；返回题目标识。

    去抖：任务带 ``not_before``，到点前不发给评测机。同一对已有排队中的自动任务时只把它往后推，
    不新增 —— 领任务时才选代码，所以评的总是最后一版。已有排队中的手动任务时不动它（它领到时
    同样评最新版）。场次进行中也排：这是自动入队的意义，与手动排任务的 409 不同。
    """
    if auto_mode(contest) != AUTO_ON_CHANGE or contest.status == ContestStatus.ARCHIVED:
        return None
    ident = judgeable_ident(session, contest.id, rel_path, settings)
    if ident is None:
        return None
    due = now + timedelta(seconds=auto_delay(contest))
    waiting = session.execute(
        select(JudgeTask).where(
            JudgeTask.contest_id == contest.id,
            JudgeTask.player_id == player_id,
            JudgeTask.problem == ident,
            JudgeTask.status == QUEUED,
            latest_target(),
        ).order_by(JudgeTask.id.desc())
    ).scalars().first()
    if waiting is not None:
        if trigger_of(waiting) == AUTO:
            waiting.not_before = due
        return ident
    session.add(JudgeTask(
        contest_id=contest.id, player_id=player_id, problem=ident, status=QUEUED,
        trigger=AUTO, not_before=due, priority=PRIORITY_AUTO,
    ))
    return ident


def _live_files(session, player_id: int) -> List[SourceFile]:
    return list(session.execute(
        select(SourceFile).where(
            SourceFile.player_id == player_id,
            SourceFile.deleted_at.is_(None),
            SourceFile.content_stored.is_(True),
        )
    ).scalars().all())


def pick_answers(
    session, player_id: int, ident: str, rules: List[matching.ProblemRule], names: Dict[str, str],
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """提交答案题：按文件名找这位选手每个测试点的答案文件。返回 ``(清单, 错误)``。

    只看归到这道题的、还在机器上且内容已存下的文件；同名的取路径最浅的，深度也相同就如实报错。
    一个都没有 = 没交（清单为空）；缺几个照常评，缺的点判错。"""
    by_name: Dict[str, List[SourceFile]] = {}
    wanted = set(names.values())
    for row in _live_files(session, player_id):
        name = PurePosixPath(row.rel_path).name
        if name in wanted and matching.match_problem(row.rel_path, rules) == ident:
            by_name.setdefault(name, []).append(row)
    picked: Dict[str, SourceFile] = {}
    for name, rows in by_name.items():
        rows.sort(key=lambda r: (r.rel_path.count("/"), r.rel_path))
        if len(rows) > 1 and rows[0].rel_path.count("/") == rows[1].rel_path.count("/"):
            return [], "答案文件 %s 有多份，无法确定评哪一份：%s" % (
                name, ", ".join(r.rel_path for r in rows[:5]))
        picked[name] = rows[0]
    if not picked:
        return [], None
    manifest = []
    for case, name in names.items():
        row = picked.get(name)
        manifest.append({"case": case, "name": name, "path": row.rel_path if row else None,
                         "sha256": row.sha256 if row else None})
    return manifest, None


def manifest_sha(manifest: List[Dict[str, Any]]) -> str:
    raw = json.dumps(manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def task_sources(task: JudgeTask) -> List[Dict[str, Any]]:
    try:
        items = json.loads(task.sources_json or "[]")
    except ValueError:
        return []
    return items if isinstance(items, list) else []


def pick_source(
    session, player_id: int, ident: str, rules: List[matching.ProblemRule], problem: Optional[Problem] = None,
) -> Tuple[Optional[SourceFile], Optional[str]]:
    """选出这位选手这道题要评的那份代码。返回 ``(行, 错误)``：都为 None = 没交。

    只看**还在机器上**（没被扫描对账标成已消失）且**内容已存下**的文件，按题目的认领模式
    归题，再按语言后缀过滤。多份候选时优先文件名与题目同名的；还分不出来就如实报错，
    不猜 —— 评错一份代码比"请教师看一眼"代价大得多。
    """
    excluded = grader_names(problem) if problem is not None else set()
    rule = next((item for item in rules if item.ident == ident), None)
    if rule is None:
        return None, None
    candidates = [
        row for row in _live_files(session, player_id)
        if matching.match_problem(row.rel_path, rules) == ident
        and accepts_source(row.rel_path, rule)
        and PurePosixPath(row.rel_path).name not in excluded
    ]
    if len(candidates) > 1:
        named = [row for row in candidates if PurePosixPath(row.rel_path).stem == ident]
        candidates = named or candidates
    if not candidates:
        return None, None
    if len(candidates) > 1:
        return None, "有多份可评测的源文件，无法确定评哪一份：%s" % ", ".join(
            sorted(row.rel_path for row in candidates)[:5]
        )
    return candidates[0], None


@dataclass
class Lease:
    task: JudgeTask
    contest: Contest
    #: 标程验题没有选手
    player: Optional[Player]
    problem: Problem

    def to_payload(self) -> Dict[str, Any]:
        return {
            "id": self.task.id,
            "contest_slug": self.contest.slug,
            "player_no": self.player.player_no if self.player is not None else STD_LABEL,
            "problem": problem_config(self.problem, self.task.source_path),
            "source": {"path": self._source_name(), "sha256": self.task.source_sha256},
            "testdata": {"sha256": self.problem.testdata_sha256, "name": self.problem.testdata_name},
            "attempt": self.task.attempt,
            "sources": task_sources(self.task),
        }

    def _source_name(self) -> Optional[str]:
        """标程换成选手代码的文件名：教师起的名字可能带空格，也可能和 grader 的文件重名。"""
        if not is_verify(self.task):
            return self.task.source_path
        return self.problem.ident + PurePosixPath(self.task.source_path).suffix.lower()


#: 领任务串行化：几台评测机同时来领时，"先查后改"会在 SQLite 上撞旧快照（database is
#: locked）或把同一个任务发给两台。服务端是单进程，进程内一把锁就够。
_LEASE_LOCK = threading.Lock()

#: 一次领任务最多花这么多秒就地了结不用评的任务（评测机的请求超时是 60 秒）
SETTLE_SECONDS = 10.0


def worker_types(features: Optional[Iterable[str]]) -> Tuple[str, ...]:
    """评测机报的能力 → 它能评的题型。传统题人人能评；没报能力（旧评测机）只评传统题。"""
    types = [TRADITIONAL]
    for item in features or ():
        if item.startswith(TYPE_FEATURE_PREFIX) and item[len(TYPE_FEATURE_PREFIX):] in PROBLEM_TYPES:
            name = item[len(TYPE_FEATURE_PREFIX):]
            if name not in types:
                types.append(name)
    return tuple(types)


def worker_languages(features: Optional[Iterable[str]]) -> List[str]:
    """评测机报的能力 → C / C++ 之外它能评的语言。"""
    reported = set(features or ())
    return [name for name in OPTIONAL_LANGUAGES if FEATURE_PREFIX + name in reported]


def needs_subtask_rules(problem: Problem) -> bool:
    return bool(testdata_info(problem).get(SUBTASK_RULES))


def needed_features(problem: Problem) -> List[str]:
    """题型之外，评测机要报哪些能力才能评这道题（与 ``_lease_one`` 的筛选一致）。"""
    needed = [SUBTASK_RULES] if needs_subtask_rules(problem) else []
    if problem.stack_limit_mb:
        needed.append(STACK_LIMIT)
    return needed + [FEATURE_PREFIX + name for name in needed_languages(problem)]


def needed_languages(problem: Problem) -> List[str]:
    """这道题收的、要评测机另装环境的语言（代码路径写明了后缀，或标程是这种语言）。

    按题算而不是按选手交的语言算：领任务时才选代码，评到一半才发现评不了就得退回队列。"""
    if problem_type_of(problem) == "answer_only":
        return []
    patterns, std = (problem.file_patterns or "").lower(), (problem.std_name or "").lower()
    return [name for name in OPTIONAL_LANGUAGES
            if any('%s"' % suffix in patterns or std.endswith(suffix) for suffix in suffixes_of(name))]


def lease_next(ctx, worker_id: int, now: Optional[datetime] = None,
               types: Iterable[str] = (TRADITIONAL,), features: Iterable[str] = ()) -> Optional[Lease]:
    """领下一个任务（只领 ``types`` 里的题型、``features`` 够用的题；不能评的任务留在队列里、不消耗次数）。
    没交代码的、题目配置不对的、能复用已有结果的就地了结，接着找下一个。

    **每个任务一个短事务，锁也逐个取放。** 重评全场时可能连着了结上千个，放在一个事务里会一直
    占着写锁，心跳与上传等过 ``busy_timeout`` 就报错。单次最多了结 ``SETTLE_SECONDS`` 秒，剩下的
    留给下一次 poll，免得评测机等到请求超时。"""
    able, needed = tuple(types), frozenset(features)
    deadline = time.monotonic() + SETTLE_SECONDS
    while True:
        with _LEASE_LOCK:
            lease, settled = _lease_one(ctx, worker_id, now or utcnow(), able, needed)
        if lease is not None or not settled or time.monotonic() >= deadline:
            return lease


def version_for(session, source: SourceFile) -> SourceVersion:
    """台账当前版本对应的那条版本记录；没有（极老的数据）就补一条。"""
    version = session.execute(
        select(SourceVersion)
        .where(
            SourceVersion.player_id == source.player_id,
            SourceVersion.rel_path == source.rel_path,
            SourceVersion.sha256 == source.sha256,
        )
        .order_by(SourceVersion.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if version is None:
        version = SourceVersion(
            player_id=source.player_id, rel_path=source.rel_path, sha256=source.sha256,
            size=int(source.size or 0), received_at=source.last_seen_at or utcnow(),
        )
        session.add(version)
        session.flush()
    return version


def _reusable(session, task: JudgeTask) -> Optional[JudgeTask]:
    if task.rerun or not task.judge_key:
        return None
    return session.execute(
        select(JudgeTask)
        .where(
            JudgeTask.judge_key == task.judge_key,
            JudgeTask.status == DONE,
            JudgeTask.result_json.isnot(None),
            JudgeTask.player_id.isnot(None),
            JudgeTask.id != task.id,
            JudgeTask.outcome.notin_(_NOT_REUSABLE),
        )
        .order_by(JudgeTask.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def _lease_one(ctx, worker_id: int, now: datetime, types: Tuple[str, ...],
               features: FrozenSet[str]) -> Tuple[Optional[Lease], bool]:
    """取队首一个任务处理，一个事务。返回 ``(领到的, 是否就地了结了一个)``；都没有 = 队列里没有能领的。"""
    able = func.coalesce(Problem.problem_type, TRADITIONAL).in_(types)
    if SUBTASK_RULES not in features:
        # 摘要是服务端自己写的 JSON，这个键只在用到时才写
        able = able & (func.instr(func.coalesce(Problem.testdata_info, ""), '"%s"' % SUBTASK_RULES) == 0)
    if STACK_LIMIT not in features:
        able = able & Problem.stack_limit_mb.is_(None)
    missing = [name for name in OPTIONAL_LANGUAGES if FEATURE_PREFIX + name not in features]
    for suffix in (suffix for name in missing for suffix in suffixes_of(name)):
        # 与 needed_languages 同一口径：file_patterns 是 JSON 数组，以这个后缀结尾的模式后面紧跟引号
        able = able & ((func.coalesce(Problem.problem_type, TRADITIONAL) == "answer_only") | (
            (func.instr(func.lower(func.coalesce(Problem.file_patterns, "")), '%s"' % suffix) == 0)
            & ~func.lower(func.coalesce(Problem.std_name, "")).endswith(suffix)))
    with ctx.db.session() as session:
        task = session.execute(
            select(JudgeTask)
            .outerjoin(Problem, (Problem.contest_id == JudgeTask.contest_id) & (Problem.ident == JudgeTask.problem))
            .where(
                ((JudgeTask.status == QUEUED)
                 & (JudgeTask.not_before.is_(None) | (JudgeTask.not_before <= now)))
                | ((JudgeTask.status == RUNNING) & (JudgeTask.lease_until < now))
            )
            # 题目已删的任务照样领出来就地了结；其余只领这台评测机能评的
            .where(Problem.id.is_(None) | able)
            # 优先级高的先领（§12.12），同级先排先领
            .order_by(JudgeTask.priority.desc(), JudgeTask.id)
            .limit(1)
        ).scalar_one_or_none()
        if task is None:
            return None, False
        task.attempt = int(task.attempt or 0) + 1
        if task.attempt > MAX_ATTEMPTS:
            _finish(task, FAILED, now, outcome=SYSTEM_ERROR,
                    error=task.error or "评测机连续 %d 次没有交回结果" % MAX_ATTEMPTS)
            return None, True
        contest = session.get(Contest, task.contest_id)
        verify = is_verify(task)
        player = None if verify else session.get(Player, task.player_id)
        problem = session.execute(
            select(Problem).where(Problem.contest_id == task.contest_id, Problem.ident == task.problem)
        ).scalar_one_or_none()
        if contest is None or (player is None and not verify) or problem is None or not is_builtin(problem):
            _finish(task, FAILED, now, outcome=SUBMIT_FAILED, error="题目已删除或不再使用自带评测")
            return None, True
        if not problem.testdata_sha256 or not ctx.blobs.has(problem.testdata_sha256):
            _finish(task, FAILED, now, outcome=SUBMIT_FAILED, error="题目没有数据包")
            return None, True
        task.phase = None
        if verify:
            if problem_type_of(problem) == "answer_only":
                _finish(task, FAILED, now, outcome=SUBMIT_FAILED, error="提交答案题没有标程可跑")
                return None, True
            if not problem.std_sha256 or not ctx.blobs.has(problem.std_sha256):
                _finish(task, FAILED, now, outcome=SUBMIT_FAILED, error="标程不在了，重新上传")
                return None, True
            task.source_path = problem.std_name
            task.source_sha256 = problem.std_sha256
        elif is_pinned(task) and problem_type_of(problem) == "answer_only":
            _finish(task, FAILED, now, outcome=SUBMIT_FAILED, error="提交答案题不能单独重测一个文件的历史版本")
            return None, True
        elif problem_type_of(problem) == "answer_only":
            rules = problem_rules.rules_for(session, task.contest_id, ctx.settings)
            manifest, error = pick_answers(session, task.player_id, task.problem, rules, answer_names(problem))
            if error:
                _finish(task, FAILED, now, outcome=SUBMIT_FAILED, error=error)
                return None, True
            present = [item for item in manifest if item["sha256"]]
            if not present or not all(ctx.blobs.has(item["sha256"]) for item in present):
                _finish(task, DONE, now, outcome="missing")
                return None, True
            newest = None
            for item in present:
                row = session.execute(select(SourceFile).where(
                    SourceFile.player_id == task.player_id, SourceFile.rel_path == item["path"])).scalar_one()
                version = version_for(session, row)
                newest = version.id if newest is None else max(newest, version.id)
            task.source_version_id = newest
            task.source_path = "%s/*" % task.problem
            task.sources_json = json.dumps(manifest, ensure_ascii=False)
            task.source_sha256 = manifest_sha(manifest)
        elif is_pinned(task):
            version = session.get(SourceVersion, task.source_version_id) if task.source_version_id else None
            if version is None or not ctx.blobs.has(version.sha256):
                _finish(task, FAILED, now, outcome=SUBMIT_FAILED, error="这一版代码已被删除")
                return None, True
            task.source_path = version.rel_path
            task.source_sha256 = version.sha256
        else:
            rules = problem_rules.rules_for(session, task.contest_id, ctx.settings)
            source, error = pick_source(session, task.player_id, task.problem, rules, problem)
            if error:
                _finish(task, FAILED, now, outcome=SUBMIT_FAILED, error=error)
                return None, True
            if source is None or not ctx.blobs.has(source.sha256):
                # 没交：不写 result.json，矩阵照旧显示"未交"
                _finish(task, DONE, now, outcome="missing")
                return None, True
            task.source_version_id = version_for(session, source).id
            task.source_path = source.rel_path
            task.source_sha256 = source.sha256
        language = optional_language_of(task.source_path or "")
        if language and FEATURE_PREFIX + language not in features:
            # 题目现在不收这种语言、评的是以前收的版本（或默认模式就是它）：上面按题筛不出来。
            # 交给这台只会得到"不支持的语言"，放回去等能评的来领
            task.attempt -= 1
            task.status, task.worker_id, task.lease_until = QUEUED, None, None
            task.not_before = now + timedelta(seconds=LANGUAGE_RETRY_SECONDS)
            return None, True
        task.judge_key = judge_key(problem, task.source_sha256, task.source_path)
        earlier = _reusable(session, task)
        if earlier is not None:
            # 同一 (数据包, 评测配置, 代码) 评过：抄结果，不占评测机
            root = earlier.reused_from or earlier.id
            document = json.loads(earlier.result_json)
            document["reused_from"] = root
            task.reused_from = root
            _store_result(ctx, session, task, contest, player, document, now,
                          judged_at=document.get("judged_at"))
            return None, True
        task.status = RUNNING
        task.worker_id = worker_id
        task.lease_until = now + timedelta(seconds=LEASE_SECONDS)
        session.flush()
        session.expunge_all()
        return Lease(task, contest, player, problem), False


def _finish(task: JudgeTask, status: str, now: datetime, *, outcome: Optional[str] = None,
            error: Optional[str] = None) -> None:
    task.status = status
    task.phase = None
    task.finished_at = now
    task.lease_until = None
    task.outcome = outcome
    task.error = (error or "")[:2000] or None


def leased_task(session, task_id: int, worker_id: int) -> Optional[JudgeTask]:
    task = session.get(JudgeTask, task_id)
    if task is None or task.status != RUNNING or task.worker_id != worker_id:
        return None
    return task


def renew_leases(session, worker_id: int, task_ids: Iterable[int], now: Optional[datetime] = None) -> None:
    """评测机报告这些任务还在评：把租约延到从现在起的一整段。

    数据点多的任务会超过一段租约，不续的话会被派给另一台重评、先评完的那份反而交不进去。
    只续仍在它名下的（已被取消、重测替换或改派的不动）；用一条带条件的 UPDATE，和领任务并发时
    不会把别人刚领走的抢回来。
    """
    ids = sorted({int(item) for item in task_ids})
    if not ids:
        return
    session.execute(
        update(JudgeTask)
        .where(JudgeTask.id.in_(ids), JudgeTask.status == RUNNING, JudgeTask.worker_id == worker_id)
        .values(lease_until=(now or utcnow()) + timedelta(seconds=LEASE_SECONDS))
        .execution_options(synchronize_session=False)
    )


def release_lost_leases(session, worker_id: int, held: Iterable[int], now: Optional[datetime] = None) -> int:
    """评测机名下、但它没报在评的任务退回队列，返回退回的个数。

    领任务的响应在路上丢了，评测机不知道自己领过，任务要白等一整段租约。只对会报
    ``running`` 的评测机做；刚派出去不到 ``LOST_LEASE_GRACE_SECONDS`` 的不动。
    """
    now = now or utcnow()
    leased_before = now + timedelta(seconds=LEASE_SECONDS - LOST_LEASE_GRACE_SECONDS)
    conditions = [
        JudgeTask.status == RUNNING,
        JudgeTask.worker_id == worker_id,
        JudgeTask.lease_until < leased_before,
    ]
    ids = sorted({int(item) for item in held})
    if ids:
        conditions.append(JudgeTask.id.notin_(ids))
    return session.execute(
        update(JudgeTask)
        .where(*conditions)
        .values(status=QUEUED, phase=None, worker_id=None, lease_until=None)
        .execution_options(synchronize_session=False)
    ).rowcount


def result_path(ctx, contest_slug: str, player_no: str, ident: str) -> Path:
    return safe_join(ctx.settings.judge_result_root, "/".join((contest_slug, player_no, ident, RESULT_FILE_NAME)))


def _encode(document: Dict[str, Any]) -> bytes:
    raw = json.dumps(document, ensure_ascii=False, indent=1).encode("utf-8")
    if len(raw) > MAX_RESULT_BYTES:
        document = dict(document, cases=[], truncated=True)
        raw = json.dumps(document, ensure_ascii=False).encode("utf-8")
    return raw


def write_result(path: Path, document: Dict[str, Any]) -> None:
    """原子写 ``result.json``（临时名 + rename），扫描器不会读到半截。

    扫描器按**整秒** mtime 判"没变"：同一秒里写两次（复用结果是瞬间完成的），第二次会被
    当成没变而漏收。所以新文件的整秒 mtime 不大于旧文件时，把它拨到旧值 + 1 秒。
    """
    raw = _encode(document)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        previous = int(path.stat().st_mtime)  # type: Optional[int]
    except OSError:
        previous = None
    tmp = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    tmp.write_bytes(raw)
    os.replace(str(tmp), str(path))
    if previous is not None and int(path.stat().st_mtime) <= previous:
        os.utime(str(path), (previous + 1, previous + 1))


def _should_apply(session, task: JudgeTask) -> bool:
    """评最新版的任务交回结果时，写不写 ``result.json``。

    已写进去的结果来自**更新的**版本时不写（乱序：旧版本的任务比新版本的晚交回），这份结果
    只进历史。同一版本重评照写（数据包改了、教师要求重跑）。标程验题没有选手，从不写。
    """
    if is_pinned(task) or is_verify(task):
        return False
    newest = session.execute(
        select(func.max(JudgeTask.source_version_id)).where(
            JudgeTask.contest_id == task.contest_id,
            JudgeTask.player_id == task.player_id,
            JudgeTask.problem == task.problem,
            JudgeTask.applied_at.isnot(None),
            JudgeTask.id != task.id,
        )
    ).scalar_one_or_none()
    return newest is None or (task.source_version_id or 0) >= newest


def apply_result(ctx, task: JudgeTask, contest: Contest, player: Player, now: datetime) -> None:
    """把任务的结果写成当前 ``result.json``，并让后台扫描扫一次这个场次。

    已结束的场次平时不扫；标记放在这里而不是交结果那一处，抄来的结果（复用，不经过评测机）
    才不会漏在矩阵外面。
    """
    document = json.loads(task.result_json)
    write_result(result_path(ctx, contest.slug, player.player_no, task.problem), document)
    task.applied_at = now
    dirty = getattr(ctx, "judge_dirty_contests", None)
    if dirty is not None:
        dirty.add(contest.id)


def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _store_result(ctx, session, task: JudgeTask, contest: Contest, player: Optional[Player],
                  document: Dict[str, Any], now: datetime, *, judged_at: Optional[str] = None) -> None:
    """记下任务的结果（连同明细）；评最新版且没被更新的版本抢先时写 ``result.json``。"""
    document = dict(document)
    document["source_path"] = task.source_path
    document["source_sha256"] = task.source_sha256
    document["judged_at"] = judged_at or now.strftime("%Y-%m-%dT%H:%M:%SZ")
    document["task_id"] = task.id
    if task.source_version_id:
        document["source_version_id"] = task.source_version_id
    task.result_json = _encode(document).decode("utf-8")
    task.score = _int_or_none(document.get("score"))
    task.max_score = _int_or_none(document.get("max_score"))
    task.warning_count, task.risk_count = count_flags(document)
    _finish(task, DONE, now, outcome=str(document.get("status") or "")[:16])
    if _should_apply(session, task):
        apply_result(ctx, task, contest, player, now)


def complete(ctx, task_id: int, worker_id: int, document: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    now = now or utcnow()
    with ctx.db.session() as session:
        task = leased_task(session, task_id, worker_id)
        if task is None:
            return False
        contest = session.get(Contest, task.contest_id)
        player = session.get(Player, task.player_id) if task.player_id is not None else None
        _store_result(ctx, session, task, contest, player, document, now)
    return True


def adopt(ctx, session, task: JudgeTask, now: Optional[datetime] = None) -> None:
    """教师「采用此版本成绩」：把这个任务的结果写成当前 ``result.json``。"""
    contest = session.get(Contest, task.contest_id)
    player = session.get(Player, task.player_id)
    apply_result(ctx, task, contest, player, now or utcnow())


def fail(ctx, task_id: int, worker_id: int, message: str, now: Optional[datetime] = None) -> bool:
    """worker 自己出错（沙箱起不来之类，SE）：退回队列，次数用完就记失败。"""
    now = now or utcnow()
    with ctx.db.session() as session:
        task = leased_task(session, task_id, worker_id)
        if task is None:
            return False
        task.error = (message or "评测机出错")[:2000]
        if int(task.attempt or 0) >= MAX_ATTEMPTS:
            _finish(task, FAILED, now, outcome=SYSTEM_ERROR, error=task.error)
        else:
            task.status = QUEUED
            task.worker_id = None
            task.lease_until = None
            task.phase = None
    return True


def set_phase(ctx, task_id: int, worker_id: int, phase: str) -> bool:
    """评测机报告在评任务的阶段（编译中 / 评测中）。"""
    with ctx.db.session() as session:
        task = leased_task(session, task_id, worker_id)
        if task is None:
            return False
        task.phase = phase
    return True


def cancel(session, contest_id: int, problem: Optional[str] = None, player_id: Optional[int] = None,
           task_id: Optional[int] = None, now: Optional[datetime] = None) -> int:
    """取消排队中 / 在评的任务（状态 CA）：不写 result.json，在评的评测机交结果时被丢掉（404）。
    返回取消的条数。被取消的任务不算"评过"：智能模式照样会为同一版本再排。标程验题不在内。"""
    now = now or utcnow()
    query = select(JudgeTask).where(JudgeTask.contest_id == contest_id, JudgeTask.player_id.isnot(None),
                                    JudgeTask.status.in_((QUEUED, RUNNING)))
    if problem:
        query = query.where(JudgeTask.problem == problem)
    if player_id is not None:
        query = query.where(JudgeTask.player_id == player_id)
    if task_id is not None:
        query = query.where(JudgeTask.id == task_id)
    count = 0
    for task in session.execute(query).scalars():
        _finish(task, CANCELLED, now, outcome=CANCELLED_OUTCOME)
        task.worker_id = None
        task.phase = None
        count += 1
    session.flush()
    return count


def progress(session, contest_id: int, now: Optional[datetime] = None) -> Dict[str, Any]:
    """排队 / 在评的全数；完成 / 失败只数每 (选手, 题目) **最新的那条**（任务即历史，
    旧的完成任务不该让进度条越涨越长），标程验题不算。``delayed`` 是排队里还在去抖、没到点的。"""
    now = now or utcnow()
    # 任务只增不减，这个接口又是 3 秒一轮询：分组交给库做，只取"还没完"与"失败"的明细
    active = session.execute(
        select(JudgeTask.problem, JudgeTask.status, JudgeTask.not_before, JudgeTask.phase)
        .where(JudgeTask.contest_id == contest_id, JudgeTask.player_id.isnot(None),
               JudgeTask.status.in_((QUEUED, RUNNING)))
    ).all()
    latest = (
        select(func.max(JudgeTask.id))
        .where(JudgeTask.contest_id == contest_id, JudgeTask.player_id.isnot(None))
        .group_by(JudgeTask.player_id, JudgeTask.problem)
    )
    finished = session.execute(
        select(JudgeTask.status, func.count(JudgeTask.id))
        .where(JudgeTask.id.in_(latest), JudgeTask.status.in_((DONE, FAILED, CANCELLED)))
        .group_by(JudgeTask.status)
    ).all()
    failed = session.execute(
        select(JudgeTask.problem, JudgeTask.error, JudgeTask.outcome, JudgeTask.player_id, Player.player_no)
        .join(Player, JudgeTask.player_id == Player.id)
        .where(JudgeTask.id.in_(latest), JudgeTask.status == FAILED)
    ).all()
    problems = session.execute(select(Problem).where(Problem.contest_id == contest_id)).scalars()
    abilities = online_abilities(session, now)
    lacking_of = {row.ident: lacking(row, abilities) for row in problems}
    counts = {QUEUED: 0, RUNNING: 0, DONE: 0, FAILED: 0, CANCELLED: 0}
    phases = {"compiling": 0, "judging": 0}
    delayed = 0
    unservable: Dict[str, int] = {}
    for row in active:
        counts[row.status] += 1
        if row.status == QUEUED and row.not_before is not None and row.not_before > now:
            delayed += 1
        if row.status == RUNNING and row.phase in phases:
            phases[row.phase] += 1
        kind = lacking_of.get(row.problem)
        if row.status == QUEUED and kind:
            unservable[kind] = unservable.get(kind, 0) + 1
    for status, count in finished:
        counts[status] = int(count)
    failures = []
    submit_failed = 0
    for row in failed:
        code = SYSTEM_ERROR if row.outcome == SYSTEM_ERROR else SUBMIT_FAILED
        submit_failed += code == SUBMIT_FAILED
        failures.append({"player_id": row.player_id, "player_no": row.player_no,
                         "problem": row.problem, "error": row.error or "", "code": code})
    failures.sort(key=lambda item: (item["player_no"], item["problem"]))
    return {"total": sum(counts.values()), **counts, "delayed": delayed, "failures": failures[:50],
            "compiling": phases["compiling"], "judging": phases["judging"],
            "submit_failed": submit_failed, "system_error": counts[FAILED] - submit_failed,
            "unservable": unservable}


def online_abilities(session, now: datetime) -> List[Tuple[Tuple[str, ...], FrozenSet[str]]]:
    """在线、没暂停的评测机各自的 (能评的题型, 报的能力)（全局评测服务关着时照算，那是另一回事）。"""
    from ..models import JudgeWorker
    from . import judge_workers

    abilities = []
    for worker in session.execute(select(JudgeWorker)).scalars():
        if worker.enabled is False or not judge_workers.is_online(worker, now):
            continue
        features = (worker.features or "").split(",")
        abilities.append((worker_types(features), frozenset(features)))
    return abilities


def lacking(problem: Problem, abilities: Sequence[Tuple[Tuple[str, ...], FrozenSet[str]]]) -> Optional[str]:
    """没有在线评测机能评这道题时，缺的是什么：题型，或 ``needed_features`` 里的一项。能评为 None。

    要**同一台**评测机样样都行：两台各会一半，谁也领不走这道题。"""
    kind = problem_type_of(problem)
    capable = [features for types, features in abilities if kind in types]
    if not capable:
        return kind
    needed = needed_features(problem)
    if any(features.issuperset(needed) for features in capable):
        return None
    missing = [name for name in needed if not any(name in features for features in capable)]
    return (missing or needed)[0]
