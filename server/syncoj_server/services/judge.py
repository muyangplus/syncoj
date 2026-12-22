"""评测成绩解析与回写。

设计原则：**宁可漏解析，也不能错解析。**
------------------------------------------
我们无法预先覆盖所有评测器的输出格式（LemonLime / Arbiter 各自的格式还会随
版本变）。因此这里的解析器一律保守：

- 只在**明确认得**的结构里取分数。看不懂就返回 ``None``，绝不"猜一个最像的数字"。
- 解析不出来的文件会被记成 ``parse_status="unparsed"``，在界面上明示，等教师
  手工补录。静默丢弃会让人以为"评测还没跑"；静默猜分更糟 —— 教师会拿它当真。
- 新增一种评测器格式 = 往 ``PARSERS`` 里加一个函数，不需要动扫描逻辑。

成绩目录约定
------------
::

    judge_result/<场次 slug>/<选手编号>/<题目标识>/<评测器输出的任意文件>

评测器（LemonLime / Arbiter）只要把输出写到这个目录树下即可，
其余交给本模块。这也意味着**服务端不触发评测** —— 开考仍由教师在自己的
GUI 里点，SyncOJ 只负责把成绩汇总起来。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import Contest, JudgeRun, Player, utcnow
from ..judging.precheck import count_flags_json
from ..paths import PathValidationError, validate_relpath

__all__ = [
    "ParsedScore",
    "parse_result_file",
    "scan_contest_results",
    "ScanReport",
    "MAX_FILE_BYTES",
    "CANDIDATE_SUFFIXES",
]

log = logging.getLogger(__name__)

#: 单个结果文件解析上限。评测结果不该有多大，超过基本可以断定是别的文件
MAX_FILE_BYTES = 4 * 1024 * 1024
#: 结果文件最后一次修改距今不到这么多秒，就当它可能还没写完：照常解析，下一轮再读一遍
SETTLE_SECONDS = 2.0
#: 每个 (选手, 题目) 目录最多看多少个文件
MAX_FILES_PER_PROBLEM = 40

#: 优先尝试的后缀。不在这个列表里的文件仍然会尝试解析，只是排序靠后 ——
#: 因为我们无法预知评测器用什么扩展名。
CANDIDATE_SUFFIXES = (
    ".json", ".xml", ".txt", ".result", ".log", ".csv", ".ini", ".out", ".res",
)


# --------------------------------------------------------------------------- #
# 解析结果
# --------------------------------------------------------------------------- #


@dataclass
class ParsedScore:
    score: Optional[int] = None
    max_score: Optional[int] = None
    status: Optional[str] = None
    detail: str = ""
    #: JSON 结果文件的原文（带 ``cases`` 等测试点明细时界面展开用）；其他格式为 None
    raw: Optional[str] = None


# --------------------------------------------------------------------------- #
# 键名识别
# --------------------------------------------------------------------------- #


def _norm(key: Any) -> str:
    """把键名规范化后比较：``Total_Score`` / ``total score`` / ``totalscore`` 视为同一个。"""
    return re.sub(r"[\s_\-]+", "", str(key)).lower()


def _keyset(names: Sequence[str]) -> frozenset:
    return frozenset(_norm(n) for n in names)


#: 分数键，**按可信度分档**，覆盖英文与中文的常见写法。同一份结果里几档都有时只认
#: 最前面那一档：``total`` / ``总分`` 既可能是"得了多少"也可能是"满分多少"，只有它
#: 自己在场时才当得分用。曾经谁写在前面取谁，``{"total": 100, "score": 30}`` 记成 100。
SCORE_KEY_TIERS = (
    _keyset(["score", "got", "得分", "分数", "成绩"]),
    _keyset(["totalscore", "scoretotal", "scoresum", "points"]),
    _keyset(["total", "sum", "总分"]),
)

MAX_SCORE_KEYS = _keyset([
    "maxscore", "fullscore", "full", "max", "totalmax", "maxpoints",
    "满分", "总分上限",
])

STATUS_KEYS = _keyset([
    "status", "result", "verdict", "state", "outcome", "结果", "状态", "评测结果",
])

#: 用于在嵌套结构里寻找"逐测试点结果"的容器键
CASE_CONTAINER_KEYS = _keyset([
    "cases", "case", "tasks", "task", "results", "result",
    "testcases", "testcase", "tests", "subtasks", "subtask",
    "details", "case_results", "caseresults", "测试点", "子任务",
])

_STATUS_SEVERITY = {
    "ac": 0, "ok": 0, "passed": 0, "pass": 0, "correct": 0, "accepted": 0,
    "skipped": 0, "judging": 0, "pending": 0, "": 0,
    "pa": 1, "pc": 1, "partial": 1, "partiallycorrect": 1, "partialaccepted": 1, "partiallyaccepted": 1,
    "pe": 2, "presentationerror": 2, "format": 2,
    "wa": 3, "wrong": 3, "wronganswer": 3, "fail": 3, "failed": 3,
    "tle": 4, "timeout": 4, "timelimitexceeded": 4,
    "mle": 4, "memorylimitexceeded": 4,
    "ole": 4, "outputlimitexceeded": 4,
    "re": 5, "runtimeerror": 5, "crash": 5, "abort": 5,
    "ce": 6, "compileerror": 6, "compilefailed": 6,
    "se": 7, "systemerror": 7, "internalerror": 7,
}

#: 外部评测器的状态别名 → 本系统的状态词（§12.5）。只规整这几种：别的原样保留（教师认得自己评测器的词）
_STATUS_ALIASES = {
    "pc": "PA", "pa": "PA", "partial": "PA", "partiallycorrect": "PA", "partialaccepted": "PA",
    "partiallyaccepted": "PA",
    "presentationerror": "PE",
}


#: 分数绝对值的上限。再大的不是分数，而且会超出 SQLite 整数、让整场的成绩都写不进去
MAX_ABS_SCORE = 10 ** 9


def _as_int(value: Any) -> Optional[int]:
    """尽量把值转成整数，但**不做有歧义的猜测**；大得不可能是分数的也不认。"""
    number = _parse_int(value)
    return number if number is not None and abs(number) <= MAX_ABS_SCORE else None


def _parse_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None  # True/False 不是分数
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        number = float(text)
    except ValueError:
        pass
    else:
        return int(number) if number.is_integer() else None

    # "100/100" -> 100
    if "/" in text:
        head = text.split("/", 1)[0].strip()
        try:
            return int(head)
        except ValueError:
            return None
    # "100分" / "100 分" -> 100（评测器导出中文报表时很常见）
    match = re.match(r"^(-?\d+)\s*[^\d\s]+$", text)
    if match:
        return int(match.group(1))
    return None


def _as_status(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    # JSON 里可以写出落单的代理字符（"\ud800"），那种字符串存不进库
    text = text.encode("utf-8", "replace").decode("utf-8")
    return _STATUS_ALIASES.get(_norm(text), text[:32])


def _pick(mapping: Dict[str, Any], keys: frozenset) -> Any:
    for key, value in mapping.items():
        if _norm(key) in keys:
            return value
    return None


def _pick_score(mapping: Dict[str, Any]) -> Any:
    """分数那个键的原值；几档都有时取最可信的一档（它的值看不懂也**不**退到下一档）。"""
    for keys in SCORE_KEY_TIERS:
        value = _pick(mapping, keys)
        if value is not None:
            return value
    return None


def _score_from_mapping(mapping: Dict[str, Any]) -> Optional[int]:
    return _as_int(_pick_score(mapping))


def _status_from_mapping(mapping: Dict[str, Any]) -> Optional[str]:
    return _as_status(_pick(mapping, STATUS_KEYS))


def _worst_status(statuses: Iterable[str]) -> Optional[str]:
    """取最严重的状态。

    ``["AC","AC","WA"]`` 的整题状态应当是 WA 而不是 AC —— 否则一个错点会被
    后面的正确结果掩盖，教师在矩阵上看到全绿。
    """
    best: Optional[str] = None
    best_rank = -1
    for status in statuses:
        key = _norm(status)
        rank = _STATUS_SEVERITY.get(key, 8)  # 不认识的状态按"最严重"处理
        if rank > best_rank:
            best_rank = rank
            best = status
    return best


def _combine(parts: Sequence[ParsedScore]) -> Optional[ParsedScore]:
    """把逐测试点的结果合并成整题结果。"""
    if not parts:
        return None

    # 只要有一个测试点没解析出分数，就不敢求和 —— 那会得出一个偏低的假分数
    if any(part.score is None for part in parts):
        return None

    total = sum(part.score for part in parts if part.score is not None)
    maxes = [part.max_score for part in parts]
    max_total = sum(maxes) if all(m is not None for m in maxes) else None

    statuses = [part.status for part in parts if part.status]
    return ParsedScore(
        score=total,
        max_score=max_total,
        status=_worst_status(statuses) if statuses else None,
        detail=" %d 个测试点求和" % len(parts),
    )


# --------------------------------------------------------------------------- #
# 各格式解析器
# --------------------------------------------------------------------------- #


def parse_json_document(document: Any, depth: int = 0) -> Optional[ParsedScore]:
    """从已解析的 JSON 结构里提取成绩。

    递归只沿**已知的结果容器键**下降，不做全树盲搜 —— 盲搜会把评测信息里的
    ``time_limit`` 之类当成分数。
    """
    if depth > 6:
        return None

    if isinstance(document, dict):
        direct = _score_from_mapping(document)
        if direct is not None:
            return ParsedScore(
                score=direct,
                max_score=_as_int(_pick(document, MAX_SCORE_KEYS)),
                status=_status_from_mapping(document),
                detail="JSON 直接字段",
            )
        for key, value in document.items():
            if _norm(key) in CASE_CONTAINER_KEYS:
                nested = parse_json_document(value, depth + 1)
                if nested is not None:
                    return nested
        return None

    if isinstance(document, list):
        parts = []
        for item in document:
            parsed = parse_json_document(item, depth + 1)
            if parsed is None:
                return None  # 看不全就不合并，见 _combine 的说明
            parts.append(parsed)
        combined = _combine(parts)
        if combined is not None:
            combined.detail = "JSON 数组 %d 项求和" % len(parts)
        return combined

    return None


def parse_json_text(text: str) -> Optional[ParsedScore]:
    try:
        document = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return parse_json_document(document)


def parse_xml_text(text: str) -> Optional[ParsedScore]:
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None

    # 自上而下找带分数的元素；找到一个就**不再往它里面看** —— 里面的是它的明细，
    # 曾经连总分带明细一起求和，满分 100 记成 200
    found: List[Tuple[str, Dict[str, Any]]] = []

    def walk(element: ET.Element) -> None:
        mapping = dict(element.attrib)
        for child in element:
            if isinstance(child.text, str) and child.text.strip():
                mapping[child.tag] = child.text.strip()
        if _pick_score(mapping) is not None:
            if _status_from_mapping(mapping) is None:
                inner = [status for status in (_status_from_mapping(dict(e.attrib)) for e in element.iter()) if status]
                worst = _worst_status(inner)
                if worst is not None:
                    mapping["status"] = worst
            found.append((element.tag, mapping))
            return
        for child in element:
            walk(child)

    try:
        walk(root)
    except RecursionError:
        return None

    if not found:
        return None
    if len({tag for tag, _ in found}) > 1:
        # 并排的几种元素都带分数（比如 <summary> 与 <case>）：分不清谁是总分，不猜
        return None

    parts = [
        ParsedScore(
            score=_score_from_mapping(mapping),
            max_score=_as_int(_pick(mapping, MAX_SCORE_KEYS)),
            status=_status_from_mapping(mapping),
        )
        for _, mapping in found
    ]
    if len(parts) == 1:
        if parts[0].score is None:
            return None
        parts[0].detail = "XML"
        return parts[0]

    # 多个同名的带分数元素视为逐测试点结果
    combined = _combine(parts)
    if combined is not None:
        combined.detail = "XML %d 项求和" % len(parts)
    return combined


_KV_LINE = re.compile(r"^\s*([^:=]{1,64})\s*[:=]\s*(.*?)\s*$")


def parse_keyvalue_text(text: str) -> Optional[ParsedScore]:
    """解析 ``key = value`` / ``key: value`` 形式的文本。

    评测器导出的人读报表几乎都是这个形态（LemonLime 的 result、各种 .log）。
    """
    fields: Dict[str, str] = {}
    for line in text.splitlines()[:500]:
        match = _KV_LINE.match(line)
        if match:
            fields[match.group(1)] = match.group(2)

    if not fields:
        return None

    score = _score_from_mapping(fields)
    if score is None:
        return None
    return ParsedScore(
        score=score,
        max_score=_as_int(_pick(fields, MAX_SCORE_KEYS)),
        status=_as_status(_pick(fields, STATUS_KEYS)),
        detail="key=value 文本",
    )


#: 解析器链。新增评测器格式只需要往这里加一个函数。
PARSERS: Tuple[Tuple[str, Callable[[str], Optional[ParsedScore]]], ...] = (
    ("json", parse_json_text),
    ("xml", parse_xml_text),
    ("keyvalue", parse_keyvalue_text),
)


def _looks_binary(payload: bytes) -> bool:
    return b"\x00" in payload[:8192]


def parse_result_file(path: Path) -> Tuple[Optional[ParsedScore], str, str]:
    """解析一个候选结果文件。

    返回 ``(解析结果, 解析器名, 原因说明)``。解析失败时第一个元素为 ``None``，
    第二、三个元素说明为什么 —— 这个原因会原样出现在教师界面上。
    """
    try:
        size = path.stat().st_size
    except OSError as exc:
        return None, "", "无法读取文件信息: %s" % exc

    if size == 0:
        return None, "", "文件为空"
    if size > MAX_FILE_BYTES:
        return None, "", "文件过大（%d 字节），已跳过" % size

    try:
        payload = path.read_bytes()
    except OSError as exc:
        return None, "", "读取失败: %s" % exc

    if _looks_binary(payload):
        return None, "", "二进制文件，无法解析"

    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        for encoding in ("gb18030", "utf-16", "latin-1"):
            try:
                text = payload.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            return None, "", "编码无法识别"

    # 去掉 BOM：某些 Windows 工具导出的结果文件带 BOM，会让 json.loads 直接失败
    text = text.lstrip("\ufeff")

    for name, parser in PARSERS:
        try:
            parsed = parser(text)
        except Exception as exc:  # pragma: no cover - 解析器自身兜底
            log.debug("解析器 %s 处理 %s 时抛异常: %s", name, path, exc)
            continue
        if parsed is not None:
            if name == "json":
                parsed.raw = text
            return parsed, name, parsed.detail

    return None, "", "没有解析器认得这个格式"


# --------------------------------------------------------------------------- #
# 扫描
# --------------------------------------------------------------------------- #


@dataclass
class ScanReport:
    parsed: int = 0
    unparsed: int = 0
    unchanged: int = 0
    skipped: int = 0
    #: 因教师手工录入而被保留（未覆盖）的条目数
    manual: int = 0
    #: 刚写过、下一轮还要再读一遍的条目数（已结束的场次平时不扫，调用方据此补扫）
    unsettled: int = 0
    errors: List[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.parsed + self.unparsed


def _candidate_sort_key(path: Path) -> Tuple[int, float, str]:
    suffix = path.suffix.lower()
    try:
        rank = CANDIDATE_SUFFIXES.index(suffix)
    except ValueError:
        rank = len(CANDIDATE_SUFFIXES)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    # 先按"像结果文件"排序，再按新到旧
    return (rank, -mtime, path.name)


#: 后台扫描循环与管理端"重新扫描"共用的进程内锁：两边同时给同一个
#: (场次, 选手, 题目) 插新行会撞 uq_judge_run（曾经直接 500）。
SCAN_LOCK = threading.Lock()


def scan_contest_results(
    session: Session,
    settings: Settings,
    contest: Contest,
    *,
    force: bool = False,
) -> ScanReport:
    """扫描一个场次的结果目录并回写成绩。

    ``force=False`` 时，mtime 未变化的 (选手, 题目) 会被跳过 —— 默认每 10 秒跑
    一次，不能每次都把几百个文件重新解析一遍。

    **先读、后写，写的时候用条件语句**。曾经的做法是一开始把已有成绩整批读进
    ORM、读文件解析、再给内存里的行赋值 flush：教师在这中间手工录了分，扫描器的
    UPDATE 只写"相对加载时变了的列" —— 分数被改写、``parse_status`` 没变不写，
    于是库里留着 ``manual``，错误的分数还带着"教师手工录入"的标签（违反"手工
    录入永不被自动扫描覆盖"）。现在：

    * 解析阶段只读（已有成绩的快照只用来判"手工的跳过"与"mtime 没变跳过"）；
    * 写的时候每一条都带 ``WHERE parse_status != 'manual'``，新行用
      ``INSERT … ON CONFLICT DO UPDATE … WHERE parse_status != 'manual'`` ——
      解析期间被教师改成手工的，写不进去；同时插入同一行也不会撞唯一约束。
    """
    report = ScanReport()
    contest_root = Path(settings.judge_result_root) / contest.slug
    if not contest_root.is_dir():
        return report

    players = {
        player.player_no: player.id
        for player in session.execute(
            select(Player).where(Player.contest_id == contest.id)
        ).scalars()
    }
    if not players:
        return report

    snapshot = {
        (player_id, problem): (run_id, parse_status, source_mtime)
        for run_id, player_id, problem, parse_status, source_mtime in session.execute(
            select(
                JudgeRun.id, JudgeRun.player_id, JudgeRun.problem,
                JudgeRun.parse_status, JudgeRun.source_mtime,
            ).where(JudgeRun.contest_id == contest.id)
        )
    }

    # ---- 解析阶段：只读 ----
    pending: List[Tuple[int, str, Dict[str, Any], Optional[int]]] = []
    for result in _iter_problem_dirs(contest_root, report):
        player_no, problem, problem_dir = result

        player_id = players.get(player_no)
        if player_id is None:
            report.skipped += 1
            # 目录名对不上任何选手：可能是教师建错了目录名，也可能是导入了旧数据。
            # 明说出来，别让它静默消失。
            report.errors.append(
                "结果目录 %s 对应的选手 %r 不在本场次，已跳过"
                % (problem_dir.as_posix(), player_no)
            )
            continue

        try:
            problem = validate_relpath(problem, max_length=64)
        except PathValidationError:
            report.skipped += 1
            report.errors.append("题目标识不合法: %r" % problem)
            continue

        chosen, newest_mtime = _pick_result_file(problem_dir)
        if chosen is None:
            report.skipped += 1
            continue

        known = snapshot.get((player_id, problem))
        # 教师手工录入的成绩**永远优先**，连 force 重扫也不例外。
        # 否则教师点一下"重新扫描"，自己刚修正的分数就被静默改回去了。
        # 要清除手工值必须走显式的删除接口。
        if known is not None and known[1] == "manual":
            report.manual += 1
            continue
        if known is not None and not force and known[2] == int(newest_mtime):
            report.unchanged += 1
            continue

        fresh = abs(time.time() - newest_mtime) < SETTLE_SECONDS
        if fresh:
            report.unsettled += 1
        parsed, parser_name, reason = parse_result_file(chosen)
        try:
            relative = chosen.relative_to(Path(settings.judge_result_root)).as_posix()
        except ValueError:
            relative = chosen.as_posix()

        now = utcnow()
        values: Dict[str, Any] = {
            "source_path": relative[:1024],
            # 刚写过的文件可能只写了一半，而"没变"按整秒 mtime 判断，同一秒里写完就再也
            # 认不出来。这种先记 0（= 还没定下来），下一轮再读一遍
            "source_mtime": 0 if fresh else int(newest_mtime),
            "updated_at": now,
        }
        if parsed is None:
            # 保留上一次成功解析的分数，只更新"没解析出来"的标记 ——
            # 评测器重新导出一个损坏文件不该把已有成绩抹掉
            values.update(parse_status="unparsed", detail=(reason or "无法解析")[:512])
        else:
            values.update(
                score=parsed.score,
                max_score=parsed.max_score,
                status=parsed.status,
                parse_status="ok",
                detail=("%s：%s" % (parser_name, reason or ""))[:512],
                raw_json=parsed.raw,
            )
            values["warning_count"], values["risk_count"] = count_flags_json(parsed.raw)
        pending.append((player_id, problem, values, known[0] if known else None))

    # ---- 写入阶段：条件语句，手工成绩写不进去 ----
    not_manual = JudgeRun.__table__.c.parse_status != "manual"
    for player_id, problem, values, run_id in pending:
        written = 0
        try:
            if run_id is not None:
                written = session.execute(
                    update(JudgeRun)
                    .where(JudgeRun.id == run_id, JudgeRun.parse_status != "manual")
                    .values(**values)
                    .execution_options(synchronize_session=False)
                ).rowcount
            if not written:
                # 没有旧行、或旧行在解析期间被删了 / 改成了手工：走 upsert。行没了就
                # 插回去；行是手工的，ON CONFLICT 的 WHERE 挡住，written 仍为 0。
                row = dict(values, contest_id=contest.id, player_id=player_id, problem=problem,
                           scanned_at=values["updated_at"])
                row.setdefault("parse_status", "unparsed")
                statement = sqlite_insert(JudgeRun.__table__).values(**row)
                statement = statement.on_conflict_do_update(
                    index_elements=["contest_id", "player_id", "problem"],
                    set_=values,
                    where=not_manual,
                )
                written = session.execute(statement).rowcount
        except (OverflowError, UnicodeError) as exc:
            # 值在绑定参数时就被拒了，语句没有执行、事务也没坏：只丢这一条，
            # 别让一个坏文件把整场其他人的成绩一起带走
            report.skipped += 1
            report.errors.append("成绩写不进库（选手 %d 的 %r）：%s" % (player_id, problem, exc))
            continue
        if not written:
            # 解析期间被教师改成了手工成绩：保留手工的
            report.manual += 1
        elif values.get("parse_status") == "ok":
            report.parsed += 1
        else:
            report.unparsed += 1

    session.flush()
    return report


def _iter_problem_dirs(contest_root: Path, report: ScanReport):
    """遍历 ``<选手编号>/<题目标识>/`` 两级目录。"""
    try:
        player_dirs = sorted(p for p in contest_root.iterdir() if p.is_dir())
    except OSError as exc:
        report.errors.append("无法读取结果目录 %s: %s" % (contest_root, exc))
        return

    for player_dir in player_dirs:
        # 跳过隐藏目录（编辑器产生的 .cache 之类）
        if player_dir.name.startswith("."):
            continue
        try:
            problem_dirs = sorted(p for p in player_dir.iterdir() if p.is_dir())
        except OSError as exc:
            report.errors.append("无法读取 %s: %s" % (player_dir, exc))
            continue
        for problem_dir in problem_dirs:
            if problem_dir.name.startswith("."):
                continue
            yield player_dir.name, problem_dir.name, problem_dir


def _pick_result_file(problem_dir: Path) -> Tuple[Optional[Path], float]:
    """在题目目录里挑出最可能承载成绩的文件。"""
    files: List[Path] = []
    try:
        for entry in problem_dir.rglob("*"):
            if len(files) >= MAX_FILES_PER_PROBLEM:
                break
            try:
                if entry.is_file() and not entry.name.startswith("."):
                    files.append(entry)
            except OSError:
                continue
    except OSError:
        return None, 0.0

    if not files:
        return None, 0.0

    files.sort(key=_candidate_sort_key)
    chosen = files[0]
    try:
        return chosen, chosen.stat().st_mtime
    except OSError:
        return None, 0.0
