"""Python / Java / Kotlin 选手源码的文本预检（§12.19），规则 code 与 C / C++ 共用（:mod:`.precheck`）。

真正的边界是沙箱；这里只拦一眼可见的写法：执行命令、联网、动态加载、打开题目以外的文件、
Unicode 双向控制字符，再加上与语言无关的体积类预警。先去注释、把字面量换成占位符再匹配，
字符串里出现 ``os.system`` 不误报；插值字符串（f-string、``"${…}"``）里能写代码，内容保留。
"""

from __future__ import annotations

import re
from typing import FrozenSet, List

from .precheck import FILLER, _check_path, _Collector, _first_argument, _Literal, _Source

__all__ = ["ScriptSource", "check_script"]

_STRING_BODY = r"(?:[^\\]|\\.)*?"
_LEXERS = {
    "python": re.compile(
        r"(?P<comment>\#[^\n]*)"
        r"|(?P<prefix>\b[A-Za-z]{1,2})?(?P<quote>\"\"\"|'''|\"|')", re.S),
    "java": re.compile(
        r"(?P<comment>//[^\n]*|/\*.*?(?:\*/|\Z))|(?P<prefix>(?!))?(?P<quote>\"\"\"|\"|')", re.S),
}
_BODIES = {
    '"""': re.compile(r'(%s)(?:"""|\Z)' % _STRING_BODY, re.S),
    "'''": re.compile(r"(%s)(?:'''|\Z)" % _STRING_BODY, re.S),
    '"': re.compile(r'((?:[^"\\\n]|\\.)*)"?', re.S),
    "'": re.compile(r"((?:[^'\\\n]|\\.)*)'?", re.S),
}

#: 导入即拦的 Python 模块（顶层名）：建进程、联网、加载本机代码
PYTHON_MODULES = frozenset([
    "subprocess", "multiprocessing", "pty", "socket", "socketserver", "ssl", "http", "urllib", "ftplib",
    "smtplib", "requests", "ctypes", "cffi", "importlib",
])
_PYTHON_IMPORT = re.compile(r"(?:^|[;:\n])[ \t]*(?:from[ \t]+([\w.]+)[ \t]+import\b|import[ \t]+([^\n;]+))")
_OS_NAMES = r"\b(system|popen|fork\w*|exec[lv]\w*|spawn\w+|posix_spawn\w*|kill\w*)\b"
_PYTHON_OS = re.compile(r"\bos\s*\.\s*" + _OS_NAMES)
#: 整行吃掉再在里面找名字：写成一条带 ``.*?`` 的正则，遇到重复的 ``from os import`` 会按平方变慢
_PYTHON_OS_IMPORT = re.compile(r"\bfrom[ \t]+os[ \t]+import\b([^\n;]*)")
_PYTHON_OPEN = re.compile(r"(?:(?<![\w.])|\b(?:io|os|codecs)\s*\.\s*)open\s*\(")

_JVM_BLOCKED = (
    (re.compile(r"\bProcessBuilder\b"), "ProcessBuilder"),
    (re.compile(r"\bjava\s*\.\s*net\b"), "java.net"),
    (re.compile(r"\b(?:Server)?Socket(?:Channel)?\b"), "Socket"),
    (re.compile(r"\bUnsafe\b"), "Unsafe"),
    (re.compile(r"\bSystem\s*\.\s*load(?:Library)?\b"), "System.load"),
    (re.compile(r"\bClass\s*\.\s*forName\b"), "Class.forName"),
    (re.compile(r"\bClassLoader\b"), "ClassLoader"),
)
_JVM_FILE = re.compile(
    r"\b(File|FileReader|FileInputStream|FileWriter|FileOutputStream|RandomAccessFile|PrintWriter|PrintStream"
    r"|Paths\s*\.\s*get|Path\s*\.\s*of)\s*\(")
#: 第一个实参常常本来就不是文件名（``new PrintWriter(System.out)``），不是字面量时不预警
_JVM_STREAMS = ("PrintWriter", "PrintStream")
_JVM_NESTED = re.compile(r"\s*(?:new\s+)?(?:File|FileReader|FileInputStream|FileOutputStream)\s*\(")


class ScriptSource(_Source):
    """与 :class:`precheck._Source` 同样的形状：``code[i]`` 来自原文第 ``lines[i]`` 行。"""

    def __init__(self, text: str, language: str) -> None:
        self.text = text
        self.language = language
        self.src_lines = text.split("\n")
        self.trigraph_lines = []  # type: List[int]
        self.digraph_lines = []  # type: List[int]
        self.splice_ident_lines = []  # type: List[int]
        self.non_ascii_lines = []  # type: List[int]
        self.literals = []  # type: List[_Literal]
        out = []  # type: List[str]
        lines = []  # type: List[int]
        size = 0
        line = 1

        def emit(piece: str, multiline: bool) -> None:
            """``multiline`` 时按原文换行推进行号；占位符只占一处。"""
            nonlocal size, line
            out.append(piece)
            size += len(piece)
            for ch in piece:
                lines.append(line)
                if multiline and ch == "\n":
                    line += 1

        lexer = _LEXERS["python" if language == "python" else "java"]
        at = 0
        while True:
            match = lexer.search(text, at)
            emit(text[at:match.start() if match else len(text)], True)
            if match is None:
                break
            if match.group("comment") is not None:
                emit(" ", False)
                line += match.group(0).count("\n")
                at = match.end()
                continue
            quote = match.group("quote")
            body = _BODIES[quote].match(text, match.end())
            value = body.group(1)
            prefix = (match.group("prefix") or "").lower()
            self.literals.append(_Literal("string", value, line, size))
            if "f" in prefix or (language == "kotlin" and "${" in value):
                emit(" " + value + " ", True)
            else:
                emit('"' + FILLER + '"', False)
                line += value.count("\n")
            at = body.end()
        self.code = "".join(out)
        self.lines = lines
        self.literal_at = {item.pos: item for item in self.literals}


def _check_files(source: ScriptSource, out: _Collector, allowed: FrozenSet[str], pattern, label) -> None:
    code = source.code
    for match in pattern.finditer(code):
        name = label(match)
        kind, value = _first_argument(code, match.end() - 1, source)
        line = source.line_at(match.start())
        if kind == "literal":
            problem = _check_path(value, allowed)
            if problem:
                out.add(True, "file_access", line, problem)
        elif kind == "dynamic" and name not in _JVM_STREAMS and not _JVM_NESTED.match(code, match.end()):
            out.add(False, "file_dynamic", line, "%s 的文件名不是字面量" % name)


def check_script(source: ScriptSource, out: _Collector, allowed: FrozenSet[str]) -> None:
    code = source.code
    if source.language == "python":
        for match in _PYTHON_IMPORT.finditer(code):
            names = [match.group(1)] if match.group(1) else match.group(2).split(",")
            for name in names:
                top = name.strip().split(".")[0].split(" ")[0]
                if top in PYTHON_MODULES:
                    # 匹配从行首分隔符开始：行号按模块名所在处算
                    out.add(True, "syscall", source.line_at(match.end() - 1), "禁止导入 %s" % top)
        for match in _PYTHON_OS.finditer(code):
            out.add(True, "syscall", source.line_at(match.start()), "禁止调用 os.%s" % match.group(1))
        for match in _PYTHON_OS_IMPORT.finditer(code):
            for name in re.findall(_OS_NAMES, match.group(1)):
                out.add(True, "syscall", source.line_at(match.start()), "禁止调用 os.%s" % name)
        for match in re.finditer(r"\b__import__\b", code):
            out.add(True, "syscall", source.line_at(match.start()), "禁止调用 __import__")
        _check_files(source, out, allowed, _PYTHON_OPEN, lambda match: "open")
        return
    for pattern, name in _JVM_BLOCKED:
        for match in pattern.finditer(code):
            out.add(True, "syscall", source.line_at(match.start()), "禁止使用 %s" % name)
    runtime = re.search(r"\bgetRuntime\b", code)
    if runtime and re.search(r"\.\s*exec\s*\(", code):
        out.add(True, "syscall", source.line_at(runtime.start()), "禁止调用 Runtime.exec")
    if source.language == "java":
        for match in re.finditer(r"\bnative\b", code):
            out.add(True, "syscall", source.line_at(match.start()), "禁止使用 native 方法")
    _check_files(source, out, allowed, _JVM_FILE, lambda match: re.sub(r"\s+", "", match.group(1)))
