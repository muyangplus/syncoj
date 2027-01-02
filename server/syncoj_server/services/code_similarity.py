"""代码相似度的算法（§13.2）。只用标准库，在**单独的低优先级子进程**里跑：

    python -m syncoj_server.services.code_similarity < 输入.json > 输出.json

做法是 winnowing 指纹（MOSS 同类）：去掉注释与头文件，变量名、数字、字符串各归成一个记号，
每 ``K`` 个连续记号算一个哈希，每 ``WINDOW`` 个哈希留最小的一个。改名、改排版、挪动整段
代码不影响结果；相同片段不短于 ``K + WINDOW - 1`` 个记号时必定能发现。

一道题里过半的人都有的指纹不算数：读入循环、老师发的模板本来就会一样。

这里只算「有多像」。像不等于抄，结论由教师看过代码再下。
"""

from __future__ import annotations

import json
import os
import re
import sys
import zlib
from collections import Counter
from typing import Any, Dict, List, Sequence, Set, Tuple

from .code_text import decode

__all__ = [
    "LANGUAGE_OF", "MAX_CODE_BYTES", "MAX_PAIRS", "MIN_SIMILARITY",
    "compare_problem", "fingerprints", "matching_lines", "tokenize",
]

K = 15
WINDOW = 8
#: 记号太少的代码（A+B 之类）谁写都一样，不比
MIN_TOKENS = 50
#: 去掉公共片段后至少剩这么多指纹才比：剩一两个时，碰巧一处相同就是 100%
MIN_FINGERPRINTS = 4
#: 公共片段：出现在超过「一半且多于 10 份」代码里。人少时不去，免得把真相同的也去掉
COMMON_FLOOR = 10
#: 低于它的不列出；每题最多列这么多对（从高到低）
MIN_SIMILARITY = 30
MAX_PAIRS = 300
#: 单份代码上限。正常代码几十 KB 以内，再大的多半是打表
MAX_CODE_BYTES = 256 * 1024

C_LIKE, PASCAL, PYTHON = "c", "pascal", "python"
LANGUAGE_OF = {
    ".c": C_LIKE, ".cc": C_LIKE, ".cpp": C_LIKE, ".cxx": C_LIKE, ".java": C_LIKE, ".cs": C_LIKE,
    ".kt": C_LIKE, ".go": C_LIKE, ".rs": C_LIKE, ".js": C_LIKE, ".ts": C_LIKE,
    ".pas": PASCAL, ".pp": PASCAL, ".py": PYTHON, ".pyw": PYTHON,
}

_COMMON_RULES = r"""
  | (?P<num>\d(?:[\w.]|(?<=[eEpP])[+-])*)
  | (?P<id>[^\W\d]\w*)
  | (?P<op><<=|>>=|\*\*|//|->|\+\+|--|<<|>>|<=|>=|==|!=|<>|:=|&&|\|\||[-+*/%&|^]=|::|\S)
"""
_LEXERS = {
    C_LIKE: re.compile(
        r"(?P<skip>//[^\n]*|/\*.*?(?:\*/|\Z)|^[ \t]*\#[ \t]*(?:include|pragma)[^\n]*"
        r"|\busing\s+namespace\s+\w+\s*;)"
        r'|(?P<str>"(?:\\.|[^"\\\n])*"?|\'(?:\\.|[^\'\\\n])*\'?)' + _COMMON_RULES,
        re.S | re.M | re.X,
    ),
    PASCAL: re.compile(
        r"(?P<skip>//[^\n]*|\{.*?(?:\}|\Z)|\(\*.*?(?:\*\)|\Z))|(?P<str>'[^'\n]*'?)" + _COMMON_RULES,
        re.S | re.M | re.X,
    ),
    PYTHON: re.compile(
        r"(?P<skip>\#[^\n]*|^[ \t]*(?:import|from)\b[^\n]*)"
        r'|(?P<str>""".*?(?:"""|\Z)|\'\'\'.*?(?:\'\'\'|\Z)|"(?:\\.|[^"\\\n])*"?|\'(?:\\.|[^\'\\\n])*\'?)'
        + _COMMON_RULES,
        re.S | re.M | re.X,
    ),
}

#: 原样保留的名字：关键字与常用库函数。其余名字都当成"某个变量"，所以改名没有用。
#: 按语言分开：Pascal 的 ``to`` / ``end`` 在 C++ 里只是普通变量名
_KEPT = {
    C_LIKE: frozenset("""
        if else for while do switch case default break continue return goto struct class union enum
        template typename typedef using operator new delete const static inline auto void bool true false
        float double string public private this sizeof try catch throw define ifdef ifndef endif
        main scanf printf getchar putchar puts gets freopen fopen cin cout endl sort stable_sort unique
        lower_bound upper_bound reverse swap max min abs memset memcpy vector queue deque stack set map
        multiset priority_queue pair make_pair first second push pop front back top push_back pop_back
        emplace_back insert erase find size empty clear resize bitset sqrt pow log strlen strcmp
    """.split()),
    PASCAL: frozenset("""
        begin end if then else for to downto do while repeat until case of var const type array record
        procedure function program div mod and or not xor in shl shr boolean true false real double string
        read readln write writeln assign reset rewrite close fillchar sqr sqrt abs odd inc dec length copy
        exit break continue halt
    """.split()),
    PYTHON: frozenset("""
        if elif else for while break continue return def class lambda in not and or is pass yield global
        with as try except finally raise None True False print input range len map list dict set tuple int
        str sorted sort append pop split join sum max min abs enumerate zip
    """.split()),
}
#: 整数类型互换（int ↔ long long）是最省事的"改一改"，归成一个
_INTEGERS = frozenset("int long short unsigned signed char longint integer int64 __int64 int32_t int64_t".split())

Token = Tuple[str, int]


def tokenize(text: str, suffix: str) -> List[Token]:
    """``[(记号, 行号)]``，行号从 1 开始。不认识的后缀按 C 类处理。"""
    language = LANGUAGE_OF.get(suffix.lower(), C_LIKE)
    tokens: List[Token] = []
    line, last = 1, 0
    for match in _LEXERS[language].finditer(text):
        line += text.count("\n", last, match.start())
        last = match.start()
        kind = match.lastgroup
        if kind == "skip":
            continue
        if kind == "num":
            value = "0"
        elif kind == "str":
            value = '"'
        elif kind == "id":
            value = match.group()
            if language == PASCAL:
                value = value.lower()
            if language != PYTHON and value in _INTEGERS:
                if tokens and tokens[-1][0] == "int":
                    continue
                value = "int"
            elif value not in _KEPT[language]:
                value = "x"
        else:
            value = match.group()
        tokens.append((value, line))
    return tokens


def fingerprints(tokens: Sequence[Token]) -> Dict[int, List[int]]:
    """``{哈希: [起始记号下标]}``。哈希跨进程稳定（不用内建 ``hash``，它每个进程加不同的盐）。"""
    words = [token.encode("utf-8", "replace") for token, _ in tokens]
    hashes = [
        zlib.crc32(b"\0".join(words[i:i + K])) << 32 | zlib.adler32(b"\1".join(words[i:i + K]))
        for i in range(len(words) - K + 1)
    ]
    picked: Dict[int, List[int]] = {}
    previous = -1
    for start in range(max(1, len(hashes) - WINDOW + 1) if hashes else 0):
        window = hashes[start:start + WINDOW]
        low = min(window)
        # 取最靠右的最小值：连续窗口尽量共用同一个，指纹更少
        at = start + len(window) - 1 - window[::-1].index(low)
        if at != previous:
            picked.setdefault(low, []).append(at)
            previous = at
    return picked


def compare_problem(files: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """两两比较一道题的全部代码。``files``：``[{"id", "text", "suffix"}]``。

    返回 ``pairs``（``[id, id, 相似度, 前者被覆盖比例, 后者被覆盖比例]``，百分数，从高到低）、
    ``short``（太短没比的 id）、``common``（没算进去的公共指纹，画高亮时也要排除）。
    """
    short: List[Any] = []
    prints: List[Tuple[Any, Set[int]]] = []
    for item in files:
        tokens = tokenize(item["text"], item["suffix"])
        if len(tokens) < MIN_TOKENS:
            short.append(item["id"])
        else:
            prints.append((item["id"], set(fingerprints(tokens))))

    limit = max(COMMON_FLOOR, len(prints) // 2)
    seen = Counter()  # type: Counter
    for _, marks in prints:
        seen.update(marks)
    common = {mark for mark, times in seen.items() if times > limit}

    kept: List[Tuple[Any, Set[int]]] = []
    for key, marks in prints:
        marks = marks - common
        if len(marks) < MIN_FINGERPRINTS:
            short.append(key)
        else:
            kept.append((key, marks))

    pairs = []
    for index, (left, a) in enumerate(kept):
        for right, b in kept[index + 1:]:
            shared = len(a & b)
            if shared and 200 * shared >= MIN_SIMILARITY * (len(a) + len(b)):
                pairs.append([
                    left, right, 200 * shared // (len(a) + len(b)),
                    100 * shared // len(a), 100 * shared // len(b),
                ])
    pairs.sort(key=lambda row: (-row[2], -max(row[3], row[4]), str(row[0]), str(row[1])))
    return {
        "compared": len(kept),
        "short": short,
        "found": len(pairs),
        "pairs": pairs[:MAX_PAIRS],
        "common": sorted(common),
    }


def matching_lines(
    left: str, left_suffix: str, right: str, right_suffix: str, common: Set[int],
) -> Tuple[List[int], List[int]]:
    """两份代码里相同片段各占哪些行。与算分用同一批指纹，所以高亮和百分数说的是一回事。"""
    sides = []
    for text, suffix in ((left, left_suffix), (right, right_suffix)):
        tokens = tokenize(text, suffix)
        sides.append((tokens, fingerprints(tokens)))
    shared = (set(sides[0][1]) & set(sides[1][1])) - common
    out = []
    for tokens, marks in sides:
        lines: Set[int] = set()
        for mark in shared:
            for start in marks[mark]:
                lines.update(line for _, line in tokens[start:start + K])
        out.append(sorted(lines))
    return out[0], out[1]


def _lower_priority() -> None:
    """让出 CPU：心跳与收代码随时能插到前面。做不到就算了，照常算。"""
    try:
        os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))  # type: ignore[attr-defined]
        return
    except (AttributeError, OSError):
        pass
    try:
        os.nice(19)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass


def main() -> int:
    _lower_priority()
    job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    out = []
    for problem in job["problems"]:
        files, unreadable = [], []
        for item in problem["files"]:
            try:
                with open(item["path"], "rb") as handle:
                    data = handle.read(MAX_CODE_BYTES)
            except OSError:
                unreadable.append(item["id"])
                continue
            # 显示时用同一个 decode，行号才对得上；认不出编码的照样比（算法只看记号）
            text = decode(data)
            if text is None:
                text = data.decode("utf-8", "replace")
            files.append({"id": item["id"], "text": text, "suffix": item["suffix"]})
        result = compare_problem(files)
        result.update(ident=problem["ident"], unreadable=unreadable)
        out.append(result)
    sys.stdout.write(json.dumps({"problems": out}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
