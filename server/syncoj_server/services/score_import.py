"""导入其他评测系统的成绩表（§4.19）。

外部评测系统大多不会按 ``judge_result/<场次>/<选手>/<题目>/`` 逐题写结果，但几乎都能导出
一张"一人一行、一题一列"的表。这里读表、认出考号列与题目列，由教师核对后写进
``judge_result/``，与其他成绩走同一套扫描（手工录入照样不会被覆盖）。

认得的文件：

* CSV / TSV（UTF-8、UTF-16、GB18030）—— Arbiter、LemonLime、CCR-Plus、Hydro 等
* HTML 表格，以及扩展名是 ``.xls`` 的 HTML —— LemonLime、HUSTOJ 等
* ``.xlsx``
* LemonLime 的比赛文件 ``.cdf``（JSON）：评完直接保存的那份，不用另外导出

与 ``services/judge.py`` 同一条原则：**宁可漏，不能错**。读不懂的格子（用时、罚时、小数分……）
原样报给教师，不写成绩；空格子与 ``-`` 当作没有成绩，不当作 0 分。
"""

from __future__ import annotations

import csv
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .judge import MAX_ABS_SCORE

__all__ = [
    "Analysis", "Cell", "Column", "MAX_TABLE_BYTES", "ScoreTableError",
    "Table", "analyze", "parse_cell", "read_tables",
]

#: 上传的成绩表大小上限
MAX_TABLE_BYTES = 16 * 1024 * 1024
#: ``.xlsx`` 解压后的总大小上限（防压缩炸弹）
MAX_XLSX_BYTES = 64 * 1024 * 1024
MAX_ROWS = 5000
MAX_COLUMNS = 300
MAX_TABLES = 2000
#: 展示给教师看的单元格长度
MAX_TEXT = 200


class ScoreTableError(ValueError):
    """文件读不成表；文字直接给教师看。"""


@dataclass
class Table:
    rows: List[List[str]]
    #: 列号 → 该列满分（只有 ``.cdf`` 自带）
    max_scores: Dict[int, int] = field(default_factory=dict)
    #: 列号 → 这一列还可能叫什么（``.cdf`` 的源文件名）
    aliases: Dict[int, List[str]] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# 读文件
# --------------------------------------------------------------------------- #


def read_tables(payload: bytes) -> Tuple[str, List[Table]]:
    """返回 ``(格式名, 表)``。按内容认格式，不看扩展名。"""
    if not payload.strip():
        raise ScoreTableError("文件是空的")
    if payload[:4] == b"PK\x03\x04":
        return "Excel", _read_xlsx(payload)
    if payload[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ScoreTableError("旧版 Excel（.xls）读不了，请另存为 .xlsx 或 CSV")
    text = _decode(payload)
    head = text.lstrip()[:1]
    if head == "{":
        return "LemonLime 比赛文件", [_read_cdf(text)]
    if re.search(r"<(table|html|!doctype)\b", text[:65536], re.I):
        return "网页表格", _read_html(text)
    return "CSV", [_read_csv(text)]


def _decode(payload: bytes) -> str:
    if payload[:2] in (b"\xff\xfe", b"\xfe\xff"):
        encodings = ("utf-16",)  # type: Tuple[str, ...]
    elif b"\x00" in payload[:2000]:
        # 没写 BOM 的 UTF-16：英文与逗号的高字节是 0，看 0 多落在前一个字节还是后一个
        head = payload[:2000]
        encodings = ("utf-16-be",) if head[::2].count(0) > head[1::2].count(0) else ("utf-16-le",)
    else:
        encodings = ("utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            text = payload.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\x00" not in text:
            return text.lstrip("\ufeff")
    raise ScoreTableError("认不出文件编码，请另存为 UTF-8 的 CSV")


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value).replace("\u00a0", " ")).strip()[:MAX_TEXT]


def _read_csv(text: str) -> Table:
    lines = [line for line in text.splitlines()[:50] if line.strip()]
    # 分隔符取"在最多行里出现过"的那个；一样多时逗号优先
    delimiter = max(",\t;", key=lambda mark: sum(mark in line for line in lines))
    rows: List[List[str]] = []
    try:
        for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter):
            _guard_size(len(rows), len(row))
            rows.append([_clean(cell) for cell in row])
    except csv.Error as exc:
        raise ScoreTableError("CSV 读不下去：%s" % exc)
    return Table(rows=rows)


def _guard_size(rows: int, columns: int) -> None:
    if rows >= MAX_ROWS or columns > MAX_COLUMNS:
        raise ScoreTableError("表太大：最多 %d 行、%d 列" % (MAX_ROWS, MAX_COLUMNS))


class _HtmlTables(HTMLParser):
    """收集全部 ``<table>``；合并单元格按占位展开，后面的列不错位。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: List[Table] = []
        self._stack: List[Dict[str, Any]] = []
        self._mute = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("script", "style"):
            self._mute += 1
        elif tag == "table":
            if len(self.tables) + len(self._stack) >= MAX_TABLES:
                raise ScoreTableError("网页里的表格太多")
            self._stack.append({"rows": [], "row": None, "cell": None, "carry": {}, "span": (1, 1)})
        elif self._stack and tag == "tr":
            self._end_row()
            self._stack[-1]["row"] = []
        elif self._stack and tag in ("td", "th"):
            state = self._stack[-1]
            self._end_cell()
            if state["row"] is None:
                state["row"] = []
            values = dict(attrs)
            state["cell"] = []
            state["span"] = (_span(values.get("colspan"), MAX_COLUMNS), _span(values.get("rowspan"), MAX_ROWS))
        elif self._stack and tag == "br" and self._stack[-1]["cell"] is not None:
            self._stack[-1]["cell"].append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._mute = max(0, self._mute - 1)
        elif not self._stack:
            return
        elif tag in ("td", "th"):
            self._end_cell()
        elif tag == "tr":
            self._end_row()
        elif tag == "table":
            self._end_table()

    def handle_data(self, data: str) -> None:
        if not self._mute and self._stack and self._stack[-1]["cell"] is not None:
            self._stack[-1]["cell"].append(data)

    def close(self) -> None:
        super().close()
        while self._stack:
            self._end_table()

    def _fill_carry(self, state: Dict[str, Any]) -> None:
        """上一行 ``rowspan`` 占住的列补空。"""
        while state["carry"].get(len(state["row"]), 0) > 0:
            state["carry"][len(state["row"])] -= 1
            state["row"].append("")

    def _end_cell(self) -> None:
        state = self._stack[-1]
        if state["cell"] is None:
            return
        self._fill_carry(state)
        columns, rows = state["span"]
        text = _clean("".join(state["cell"]))
        state["cell"] = None
        _guard_size(len(state["rows"]), len(state["row"]) + columns)
        for index in range(columns):
            if rows > 1:
                state["carry"][len(state["row"])] = rows - 1
            state["row"].append(text if index == 0 else "")

    def _end_row(self) -> None:
        state = self._stack[-1]
        self._end_cell()
        if state["row"] is None:
            return
        self._fill_carry(state)
        _guard_size(len(state["rows"]), len(state["row"]))
        state["rows"].append(state["row"])
        state["row"] = None

    def _end_table(self) -> None:
        self._end_row()
        state = self._stack.pop()
        if state["rows"]:
            self.tables.append(Table(rows=state["rows"]))


def _span(raw: Optional[str], limit: int) -> int:
    try:
        return max(1, min(limit, int(raw or 1)))
    except ValueError:
        return 1


def _read_html(text: str) -> List[Table]:
    parser = _HtmlTables()
    parser.feed(text)
    parser.close()
    if not parser.tables:
        raise ScoreTableError("网页里没有表格")
    return parser.tables


def _xml(archive: zipfile.ZipFile, name: str) -> ET.Element:
    raw = archive.read(name)
    # Excel 不写 DTD；有就是拿实体膨胀来撑爆内存的
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise ScoreTableError("Excel 文件内容异常")
    return ET.fromstring(raw)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _texts(element: ET.Element) -> str:
    """单元格文字：各段 ``<t>`` 相接，注音（``rPh``）不算。"""
    parts = []
    for child in element:
        name = _local(child.tag)
        if name == "t":
            parts.append(child.text or "")
        elif name == "r":
            parts.append(_texts(child))
    return "".join(parts)


def _read_xlsx(payload: bytes) -> List[Table]:
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            if sum(info.file_size for info in archive.infolist()) > MAX_XLSX_BYTES:
                raise ScoreTableError("Excel 文件解压后太大")
            names = archive.namelist()
            shared: List[str] = []
            if "xl/sharedStrings.xml" in names:
                shared = [_texts(item) for item in _xml(archive, "xl/sharedStrings.xml")]
            sheets = sorted(
                (name for name in names if re.match(r"xl/worksheets/[^/]+\.xml$", name)),
                key=lambda name: (len(name), name),
            )
            tables = [Table(rows=_sheet_rows(_xml(archive, name), shared)) for name in sheets[:50]]
    except ScoreTableError:
        raise
    except (zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, IndexError,
            NotImplementedError, RuntimeError, OSError, EOFError, zlib.error) as exc:
        raise ScoreTableError("Excel 文件读不了（%s），请另存为 CSV" % exc)
    if not tables:
        raise ScoreTableError("这不是 Excel 表格（.xlsx）")
    return tables


def _sheet_rows(root: ET.Element, shared: Sequence[str]) -> List[List[str]]:
    rows: List[List[str]] = []
    for row in root.iter():
        if _local(row.tag) != "row":
            continue
        values: List[str] = []
        for cell in row:
            if _local(cell.tag) != "c":
                continue
            letters = re.match(r"[A-Z]+", cell.get("r") or "")
            position = len(values)
            if letters:
                position = 0
                for letter in letters.group()[:4]:
                    position = position * 26 + ord(letter) - 64
                position -= 1
            _guard_size(len(rows), position + 1)
            values.extend([""] * (position - len(values)))
            values.append(_clean(_cell_text(cell, shared)))
        _guard_size(len(rows), len(values))
        rows.append(values)
    return rows


def _cell_text(cell: ET.Element, shared: Sequence[str]) -> str:
    kind = cell.get("t")
    for child in cell:
        name = _local(child.tag)
        if name == "is":
            return _texts(child)
        if name == "v":
            text = child.text or ""
            return shared[int(text)] if kind == "s" else text
    return ""


def _read_cdf(text: str) -> Table:
    """LemonLime 的 ``.cdf``：``contestants[].score[题][测试点][文件对]``。

    每个测试点取各文件对的最低分（-1 是没评，不算），再求和 —— 与 LemonLime 自己算总分的
    口径一致。没评过的题（``checkJudged`` 为假）留空。
    """
    try:
        document = json.loads(text)
    except (ValueError, RecursionError):
        raise ScoreTableError("JSON 读不了：这里只认 LemonLime 的比赛文件（.cdf）")
    tasks = document.get("tasks")
    people = document.get("contestants")
    if not isinstance(tasks, list) or not isinstance(people, list):
        raise ScoreTableError("这份 JSON 不是 LemonLime 的比赛文件（.cdf）")
    if not people:
        raise ScoreTableError("这份比赛文件里没有选手成绩：在 LemonLime 里评完并保存后再导入")
    _guard_size(len(people), len(tasks) + 1)

    table = Table(rows=[["选手"]])
    for index, task in enumerate(tasks, start=1):
        task = task if isinstance(task, dict) else {}
        table.rows[0].append(_clean(task.get("problemTitle") or task.get("sourceFileName") or "第 %d 题" % index))
        table.aliases[index] = [_clean(task.get("sourceFileName") or "")]
        cases = task.get("testCases")
        full = [case.get("fullScore") if isinstance(case, dict) else None
                for case in (cases if isinstance(cases, list) else [])]
        if full and all(_is_int(value) and value >= 0 for value in full):
            table.max_scores[index] = sum(full)
    for person in people:
        if not isinstance(person, dict):
            continue
        row = [_clean(person.get("contestantName") or "")]
        judged, scores = person.get("checkJudged"), person.get("score")
        for index in range(len(tasks)):
            try:
                row.append(_cdf_score(scores[index]) if judged[index] is True else "")
            except (IndexError, TypeError, KeyError):
                row.append("读不出")
        table.rows.append(row)
    return table


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _cdf_score(cases: Any) -> str:
    total = 0
    for case in cases:
        values = case if isinstance(case, list) else [case]
        if not values or not all(_is_int(value) for value in values):
            return "读不出"
        counted = [value for value in values if value >= 0]
        if not counted:
            return "读不出"
        total += min(counted)
    return str(total)


# --------------------------------------------------------------------------- #
# 读格子
# --------------------------------------------------------------------------- #


@dataclass
class Cell:
    score: int
    max_score: Optional[int] = None


_EMPTY = {"", "-", "--", "—", "——", "/", "n/a", "null", "none", "无", "未交", "未提交", "未评测", "无效", "invalid"}
_NUMBER = r"([0-9]{1,10})(?:\.0+)?"
_SCORE = re.compile(r"^%s(?:\s*/\s*%s)?\s*分?$" % (_NUMBER, _NUMBER))


def is_empty(text: str) -> bool:
    return text.strip().lower() in _EMPTY


def parse_cell(text: str) -> Optional[Cell]:
    """``80`` / ``80.0`` / ``80/100`` / ``80 分``；别的（用时、小数、负数、附注）一律读不出。"""
    match = _SCORE.match(text.strip())
    if not match:
        return None
    score, full = int(match.group(1)), match.group(2)
    if score > MAX_ABS_SCORE or (full is not None and int(full) > MAX_ABS_SCORE):
        return None
    return Cell(score=score, max_score=int(full) if full is not None else None)


# --------------------------------------------------------------------------- #
# 认列
# --------------------------------------------------------------------------- #


@dataclass
class Column:
    index: int
    header: str
    #: 这一列有几格正好是本场次的考号（或唯一的姓名）
    matched: int = 0
    readable: int = 0
    unreadable: List[str] = field(default_factory=list)
    highest: Optional[int] = None
    max_score: Optional[int] = None
    samples: List[str] = field(default_factory=list)
    #: 列名正好是哪道题
    problem: Optional[str] = None


@dataclass
class Analysis:
    columns: List[Column]
    key_column: int
    #: ``no`` 按考号对人，``name`` 按姓名
    key_kind: str
    #: (选手 id, 这一行)
    rows: List[Tuple[int, List[str]]]
    #: 表里有、场次里没有的人
    unmatched: List[str]
    #: 表里出现不止一次的人：不知道以哪行为准，都不导
    duplicated: List[str]


_RANK_HEADERS = {"#", "rank", "ranking", "排名", "名次", "序号", "rk", "no", "no."}
_KNOWN_HEADERS = _RANK_HEADERS | {
    "选手", "选手编号", "编号", "考号", "准考证号", "姓名", "名称", "用户", "用户名", "昵称", "学号", "user", "username",
    "name", "nick", "userid", "user id", "student id", "contestant", "总分", "得分", "分数", "成绩", "总成绩", "total",
    "score", "total score", "总用时", "时间",
}


def _fold(text: str) -> str:
    return _clean(text).lower()


def _match_problem(names: Iterable[str], problems: Sequence[Tuple[str, Optional[str]]]) -> Optional[str]:
    """列名与题目标识或标题**完全相同**（不分大小写）才算；对上不止一题时不选。"""
    wanted: Set[str] = set()
    for name in names:
        folded = _fold(name)
        wanted.add(folded)
        # Hydro 导出的列名带序号：「#1 标题」
        wanted.add(re.sub(r"^#\d+\s+", "", folded))
        # 本系统「导出 CSV」的列名：「标题(标识)」
        tail = re.search(r"\(([^()]+)\)$", folded)
        if tail:
            wanted.add(tail.group(1).strip())
    wanted.discard("")
    by_ident = [ident for ident, _ in problems if _fold(ident) in wanted]
    if by_ident:
        return by_ident[0] if len(by_ident) == 1 else None
    by_title = [ident for ident, title in problems if title and _fold(title) in wanted]
    return by_title[0] if len(by_title) == 1 else None


def _header_index(rows: Sequence[Sequence[str]], first: int, problems) -> Optional[int]:
    """表头在第一个对上人的行之前：第一个有两格以上、又不像数据的行。没有表头返回 None。"""
    for index in range(first):
        filled = [cell for cell in rows[index] if cell]
        if len(filled) < 2:
            continue  # 表名、考试名称之类
        if any(_fold(cell) in _KNOWN_HEADERS or _match_problem([cell], problems) for cell in filled):
            return index
        numeric = sum(1 for cell in filled if parse_cell(cell))
        if numeric * 2 < len(filled):
            return index
        return None
    return None


def analyze(
    tables: Sequence[Table],
    players: Sequence[Tuple[int, str, Optional[str]]],
    problems: Sequence[Tuple[str, Optional[str]]],
    key_column: Optional[int] = None,
) -> Analysis:
    """挑出对得上选手的那张表，认出考号列、表头与题目列。

    ``players`` 是 ``(id, 考号, 姓名)``，``problems`` 是 ``(标识, 标题)``。先按考号对，一个都
    对不上才按姓名；重名的姓名不参与。``key_column`` 由教师指定时只看那一列。
    """
    by_no = {player_no: player_id for player_id, player_no, _ in players}
    by_name: Dict[str, int] = {}
    repeated: Set[str] = set()
    for player_id, _, name in players:
        folded = _clean(name or "")
        if not folded:
            continue
        if folded in by_name:
            repeated.add(folded)
        by_name[folded] = player_id
    for name in repeated:
        del by_name[name]

    for kind, lookup in (("no", by_no), ("name", by_name)):
        best = None  # type: Optional[Tuple[Tuple[int, int, int], Table, int, Dict[int, int]]]
        for table in tables:
            counts: Dict[int, int] = {}
            for row in table.rows:
                for index, cell in enumerate(row):
                    if cell in lookup:
                        counts[index] = counts.get(index, 0) + 1
            for index, count in counts.items():
                if key_column is not None and index != key_column:
                    continue
                # 考号是 1、2、3 时，「排名」列也全都对得上：排名列与能认成题目的列靠后
                heads = [row[index] for row in table.rows[:5] if index < len(row) and row[index]]
                demoted = any(_fold(cell) in _RANK_HEADERS for cell in heads) or any(
                    _match_problem([cell], problems) for cell in heads if cell not in lookup
                )
                rank = (0 if demoted else 1, count, -index)
                if best is None or rank > best[0]:
                    best = (rank, table, index, counts)
        if best is not None:
            _, table, index, counts = best
            return _analyze_table(table, index, kind, lookup, counts, problems)
    raise ScoreTableError("表里没有一行对得上本场次的考号或姓名")


def _analyze_table(
    table: Table, key: int, kind: str, lookup: Dict[str, int], counts: Dict[int, int],
    problems: Sequence[Tuple[str, Optional[str]]],
) -> Analysis:
    width = max(len(row) for row in table.rows)
    rows = [row + [""] * (width - len(row)) for row in table.rows]
    first = next(index for index, row in enumerate(rows) if row[key] in lookup)
    header = _header_index(rows, first, problems)
    body = rows[header + 1:] if header is not None else rows

    seen: Dict[str, int] = {}
    for row in body:
        if row[key] in lookup:
            seen[row[key]] = seen.get(row[key], 0) + 1
    matched, unmatched, duplicated = [], [], []
    for row in body:
        label = row[key]
        if label not in lookup:
            if label:
                unmatched.append(label)
        elif seen[label] == 1:
            matched.append((lookup[label], row))
        elif label not in duplicated:
            duplicated.append(label)

    columns = []
    taken: Dict[str, int] = {}
    for index in range(width):
        name = rows[header][index] if header is not None else ""
        column = Column(
            index=index, header=name or "第 %d 列" % (index + 1), matched=counts.get(index, 0),
            max_score=table.max_scores.get(index),
        )
        fulls: Set[int] = set()
        for _, row in matched:
            text = row[index]
            if len(column.samples) < 3 and text:
                column.samples.append(text)
            if is_empty(text):
                continue
            cell = parse_cell(text)
            if cell is None:
                column.unreadable.append(text)
                continue
            column.readable += 1
            column.highest = max(column.highest or 0, cell.score)
            if cell.max_score is not None:
                fulls.add(cell.max_score)
        if column.max_score is None and len(fulls) == 1:
            column.max_score = fulls.pop()
        if index != key and header is not None:
            column.problem = _match_problem([name] + table.aliases.get(index, []), problems)
            if column.problem:
                taken[column.problem] = taken.get(column.problem, 0) + 1
        columns.append(column)
    for column in columns:
        if column.problem and taken[column.problem] > 1:
            column.problem = None  # 两列都像同一题：由教师选
    return Analysis(
        columns=columns, key_column=key, key_kind=kind, rows=matched,
        unmatched=unmatched, duplicated=duplicated,
    )
