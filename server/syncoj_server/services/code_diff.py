"""两版代码逐行对比（§12.17）。只用标准库，输入有上限，算的时间有界。"""

from __future__ import annotations

from difflib import SequenceMatcher
from typing import List, Optional, Tuple

from .code_text import decode_or_fail

__all__ = ["MAX_BYTES", "MAX_LINES", "changes", "split_lines"]

#: 单个文件超过这两个上限就不比：选手代码远小于它，超过的多半不是代码
MAX_BYTES = 512 * 1024
MAX_LINES = 10000


def split_lines(data: bytes, name: Optional[str] = None) -> List[str]:
    """按行切开，不带行末。换行符统一：只差 CRLF / LF 的两版没有任何改动行。认不出编码时抛 422。"""
    text = decode_or_fail(data, name).replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def changes(base: List[str], target: List[str]) -> List[Tuple[int, int, int, int]]:
    """不同的片段 ``(旧起始, 旧行数, 新起始, 新行数)``，起始从 0 数。旧行数为 0 是新增，新行数为 0 是删除。"""
    # 两版通常只差几行：先去掉相同的头尾，剩下的才交给 difflib
    head = 0
    while head < min(len(base), len(target)) and base[head] == target[head]:
        head += 1
    tail = 0
    limit = min(len(base), len(target)) - head
    while tail < limit and base[-1 - tail] == target[-1 - tail]:
        tail += 1
    left, right = base[head:len(base) - tail], target[head:len(target) - tail]
    # autojunk 保持打开：满篇相同的短行（空行、"}"）会让匹配退化成平方级
    return [
        (head + i1, i2 - i1, head + j1, j2 - j1)
        for tag, i1, i2, j1, j2 in SequenceMatcher(None, left, right).get_opcodes()
        if tag != "equal"
    ]
