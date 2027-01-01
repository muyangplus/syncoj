"""评测支持的语言（§12.19）：后缀 → 语言，以及 Python / Java / Kotlin 怎么编译、怎么运行。

C / C++ 编成本机程序，流程在 :mod:`.runner`；这里的三种语言要评测机另装环境，统一产出一个
:class:`Program`（一份产物 + 运行它的命令），后面放进工作目录、运行、比对与 C / C++ 走同一条路。

服务端也导入本模块（只用后缀表），所以这里不在导入时探测环境。
"""

from __future__ import annotations

import functools
import io
import os
import re
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple, Union

from . import sandbox as sb
from .buildcache import BuildCache, fingerprint

__all__ = [
    "LANGUAGES", "OPTIONAL_LANGUAGES", "FEATURE_PREFIX", "Program", "ToolchainMissing", "language_of",
    "optional_language_of", "suffixes_of", "find_tool", "kotlin_home", "compile_optional", "run_limits",
    "runtime_error", "java_entry",
]

#: 源文件后缀 → 语言（结果里的 ``language``）
LANGUAGES: Dict[str, str] = {
    ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".c": "c",
    ".py": "python", ".java": "java", ".kt": "kotlin",
}
#: 要另装环境的语言 → 显示名。评测机自检通过才报 ``lang:<语言>``；题目的代码路径明确写了后缀才收
OPTIONAL_LANGUAGES: Dict[str, str] = {"python": "Python", "java": "Java", "kotlin": "Kotlin"}
FEATURE_PREFIX = "lang:"

#: 选手程序的标准错误写到这里，用来说明运行错误（C / C++ 的照旧丢弃）
RUN_STDERR = "run.err"
#: JVM 预留的地址空间远大于实际用量，按地址空间限会起不来；内存照样按峰值常驻集判
JVM_ADDRESS_SLACK = 4 * 1024 * 1024 * 1024
#: 解释器 / JVM 自己要起线程，选手也会用线程加大递归栈；进程数仍由后端限制
RUNTIME_THREADS = 64
MAX_JVM_STACK_MB = 1024
_JVM_FLAGS = ["-XX:+UseSerialGC", "-XX:-UsePerfData"]
_JVM_COMPILER_FLAGS = _JVM_FLAGS + ["-XX:TieredStopAtLevel=1", "-Xmx768m"]
_UTF8_FLAGS = ["-Dfile.encoding=UTF-8", "-Dstdout.encoding=UTF-8", "-Dstderr.encoding=UTF-8"]

PYTHON_LIMITS = sb.Limits(
    cpu_seconds=10.0, wall_seconds=30.0, memory_bytes=1024 * 1024 * 1024,
    output_bytes=64 * 1024 * 1024, processes=None,
)
JVM_LIMITS = sb.Limits(
    cpu_seconds=30.0, wall_seconds=60.0, memory_bytes=1024 * 1024 * 1024,
    output_bytes=64 * 1024 * 1024, processes=None, address_slack=JVM_ADDRESS_SLACK,
)
#: 只查语法，不运行；出错时只留错误本身，不带这段脚本的调用栈
_PYTHON_CHECK = (
    "import sys, traceback\n"
    "try:\n"
    "    compile(open('main.py', 'rb').read(), 'main.py', 'exec')\n"
    "except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:\n"
    "    traceback.print_exception(type(exc), exc, None)\n"
    "    sys.exit(1)\n"
)
#: class 文件总量上限（选手的源码不到 2 MB，正常只有几十 KB）
MAX_CLASS_BYTES = 64 * 1024 * 1024


class ToolchainMissing(sb.SandboxError):
    """这台评测机没装这种语言的环境：记 SE（换一台能评），不算选手的编译错误。"""


@dataclass
class Program:
    """编译产物：``file`` 放进空的工作目录后，用 ``argv`` 运行。"""

    data: bytes
    file: str
    argv: List[str]
    message: str = ""
    language: str = ""

    @property
    def stderr(self) -> Optional[str]:
        return RUN_STDERR if self.language in OPTIONAL_LANGUAGES else None


def language_of(path: str) -> Optional[str]:
    return LANGUAGES.get(os.path.splitext(path)[1].lower())


def optional_language_of(path: str) -> Optional[str]:
    """``path`` 是要另装环境的语言时返回它，否则 None。"""
    language = language_of(path)
    return language if language in OPTIONAL_LANGUAGES else None


def suffixes_of(language: str) -> Tuple[str, ...]:
    return tuple(suffix for suffix, name in LANGUAGES.items() if name == language)


# --------------------------------------------------------------------------- #
# 找环境
# --------------------------------------------------------------------------- #


def find_tool(name: str, windows: bool = sys.platform == "win32") -> str:
    """评测机上这个程序的完整路径；没有抛 :class:`ToolchainMissing`。

    Linux 上只在沙箱的 PATH 里找：评测机自己的 PATH 里有、沙箱里没有的用不了。"""
    path = shutil.which(name, path=None if windows else os.pathsep.join(sb.SANDBOX_PATH))
    if path is None:
        raise ToolchainMissing("评测机上没有 %s" % name)
    return path


def _python() -> str:
    # Windows 的官方安装包只有 python.exe；带 ``/`` 的路径 isolate 会原样用，所以 Linux 上给名字
    if sys.platform == "win32":
        return find_tool("python")
    find_tool("python3")
    return "python3"


def _java(name: str) -> str:
    if sys.platform != "win32":
        find_tool(name)
        return name
    # java 与 javac 取自同一份 JDK：装过几个版本时，PATH 里先找到的 java 可能更旧，运行不了 javac 编出来的类
    javac = Path(real_javac(find_tool("javac")))
    program = javac.with_name(name + ".exe")
    if not program.is_file():
        raise ToolchainMissing("%s 下没有 %s" % (javac.parent, program.name))
    return str(program)


@functools.lru_cache(maxsize=None)
def real_javac(path: str) -> str:
    """JDK 里真正的 ``javac``。Windows 的 PATH 里可能只是转发程序（Oracle 安装包放在 ``javapath`` 下的那种）：
    旁边没有别的 JDK 程序，自己也只是另起一个进程，而选手程序只许有一个进程。问不出来时原样返回。"""
    program = Path(os.path.realpath(path))
    if (program.parent.parent / "release").is_file():
        return str(program)
    try:
        result = subprocess.run([path, "-J-XshowSettings:properties", "-version"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return path
    found = re.search(r"^\s*java\.home = (.+?)\s*$", result.stdout.decode(errors="replace"), re.M)
    if found:
        home = Path(found.group(1))
        # JDK 8 的 java.home 是 JDK 里的 jre 目录
        for folder in (home, home.parent):
            if (folder / "bin" / program.name).is_file():
                return str(folder / "bin" / program.name)
    return path


def kotlin_home() -> Path:
    """Kotlin 编译器的目录（``lib/kotlin-compiler.jar`` 所在的上级），从 ``kotlinc`` 往回找。"""
    home = Path(os.path.realpath(find_tool("kotlinc"))).parent.parent
    if not (home / "lib" / "kotlin-compiler.jar").is_file():
        raise ToolchainMissing("%s 下没有 lib/kotlin-compiler.jar" % home)
    return home


# --------------------------------------------------------------------------- #
# 编译
# --------------------------------------------------------------------------- #


def compile_optional(box: sb.Sandbox, language: str, source: bytes,
                     builds: Optional[BuildCache] = None) -> Union[Program, Tuple[sb.RunResult, str]]:
    """在选手 box 里编译（Python 只查语法）。失败返回 ``(运行结果, 编译信息)``，由调用方记 CE。"""
    if language == "python":
        return _compile_python(box, source)
    if language == "java":
        return _compile_java(box, source, builds)
    return _compile_kotlin(box, source, builds)


def _build(box: sb.Sandbox, argv: Sequence[str], limits: sb.Limits) -> Tuple[sb.RunResult, str]:
    result = box.run(list(argv), limits, stdout="compile.out", stderr="compile.err")
    text = b"".join(sb.read_regular(box.workdir / name, 1 << 20) or b"" for name in ("compile.err", "compile.out"))
    return result, text.decode("utf-8", "replace")


#: 编译器自己的类归档（JDK 13 起的动态 CDS）放进工作目录时的名字
CLASS_ARCHIVE = "compiler.jsa"
#: Kotlin 编译器的归档约 80 MB，做的时候要写得下
_ARCHIVE_LIMITS = replace(JVM_LIMITS, output_bytes=512 * 1024 * 1024)
#: 做归档时编译的样例：用到集合、字符串与 lambda，编译器常走的类大多会装载
_WARMUP_JAVA = """import java.util.*;
public class Main {
    static int[][] g = new int[3][3];
    public static void main(String[] args) {
        Scanner in = new Scanner(System.in);
        Map<String, List<Integer>> m = new TreeMap<>();
        for (int i = in.nextInt(); i > 0; i--) m.computeIfAbsent("k" + i, k -> new ArrayList<>()).add(i * g[0][1]);
        StringBuilder out = new StringBuilder();
        for (List<Integer> v : m.values()) { Collections.sort(v, (a, b) -> b - a); out.append(v).append('\\n'); }
        System.out.print(out);
    }
}
"""
_WARMUP_KOTLIN = """import java.util.*
data class P(val a: Int, val b: Long)
fun f(n: Int): Long = if (n < 2) 1L else f(n - 1) + f(n - 2)
fun main() {
    val br = System.`in`.bufferedReader()
    val (n, k) = br.readLine().trim().split(" ").map { it.toInt() }
    val g = Array(n) { IntArray(k) }
    val list = ArrayList<P>()
    for (i in 0 until n) { g[i][0] = i; list.add(P(i, f(i))) }
    val m = HashMap<String, Int>()
    list.sortedByDescending { it.b }.forEach { m["${it.a}"] = when { it.a > 1 -> 1; else -> 0 } }
    println(m.values.sum() + g.sumOf { it.sum() })
}
"""


def _class_archive(box: sb.Sandbox, builds: Optional[BuildCache], name: str, sample: str,
                   command: Callable[[str, Sequence[str]], List[str]]) -> List[str]:
    """把编译器的类归档放进工作目录，返回要加的 JVM 参数；没有缓存或 JDK 太旧时为空。

    归档省的是编译器每次启动装载、校验几千个类的时间。JVM 发现归档与自己不符会照常启动。"""
    if builds is None:
        return []

    def make() -> Optional[bytes]:
        peer = box.peer()
        try:
            peer.put(name, sample.encode("utf-8"))
            result, _ = _build(peer, command(name, ["-XX:ArchiveClassesAtExit=" + CLASS_ARCHIVE]), _ARCHIVE_LIMITS)
            if result.status != sb.OK:
                return None
            return sb.read_regular(peer.workdir / CLASS_ARCHIVE, _ARCHIVE_LIMITS.output_bytes)
        finally:
            peer.close()

    archive = builds.read(fingerprint("cds", command(name, [])), make)
    if archive is None:
        return []
    box.put(CLASS_ARCHIVE, archive)
    # 归档用不上时 JVM 会往标准输出写警告，混进给选手看的编译信息：关掉
    return ["-XX:SharedArchiveFile=" + CLASS_ARCHIVE, "-Xshare:auto", "-Xlog:disable"]


def _compile_python(box: sb.Sandbox, source: bytes):
    python = _python()
    box.put("main.py", source)
    result, message = _build(box, [python, "-I", "-B", "-X", "utf8", "-c", _PYTHON_CHECK], PYTHON_LIMITS)
    if result.status != sb.OK:
        return result, message
    # -I：不看环境变量与当前目录；-B：不写 __pycache__
    return Program(source, "main.py", [python, "-I", "-B", "-X", "utf8", "main.py"], message, "python")


def _run_argv(classpath: Sequence[str], main_class: str) -> List[str]:
    return [_java("java")] + _JVM_FLAGS + _UTF8_FLAGS + ["-cp", os.pathsep.join(classpath), main_class]


_JAVA_SKIP = re.compile(
    r'//[^\n]*|/\*.*?(?:\*/|\Z)|"""(?:[^\\]|\\.)*?(?:"""|\Z)|"(?:[^"\\\n]|\\.)*"?|\'(?:[^\'\\\n]|\\.)*\'?', re.S)
_JAVA_TOKEN = re.compile(r"[{};(]|[^\W\d]\w*")
_JAVA_TYPES = frozenset(["class", "interface", "enum", "record"])
# ``package`` 后只认一个空白，其余归进后面那段：两段都能吃空白的话，一大串空白会让回溯按平方变慢
_JAVA_PACKAGE = re.compile(r"\s*package\s([\w.\s]+);")


def java_entry(text: str) -> Tuple[str, Optional[str]]:
    """``(源文件名, 主类全名)``：文件名必须与 public 顶层类同名；主类优先取 public 的，
    没有就取第一个带 ``main`` 的顶层类。没有 ``main`` 时主类为 None。"""
    code = _JAVA_SKIP.sub(" ", text)
    package = _JAVA_PACKAGE.match(code)
    depth, current, public = 0, None, None  # type: int, Optional[str], Optional[str]
    mains = {}  # type: Dict[str, None]  # 按出现先后；类多时用列表查重会按平方变慢
    is_public = False  # 当前这条声明里出现过 public
    before, last = "", ""  # 前两个记号
    # 逐个记号走，不用一条正则认整个声明：源码是选手给的，重复的修饰符会让回溯按平方变慢
    for match in _JAVA_TOKEN.finditer(code):
        token = match.group(0)
        if token == "{":
            depth += 1
        elif token == "}":
            depth -= 1
        elif token == "(":
            if depth == 1 and current and (before, last) == ("void", "main"):
                mains.setdefault(current)
        elif depth == 0 and last in _JAVA_TYPES and token != ";":
            current = token
            if is_public:
                public = token
        if token in ("{", "}", ";"):
            is_public = False
        elif token == "public":
            is_public = True
        before, last = last, token
    first = next(iter(mains), None)
    name = public or first or "Main"
    entry = public if public in mains else first
    if entry and package:
        entry = re.sub(r"\s+", "", package.group(1)) + "." + entry
    return name + ".java", entry


def _pack_classes(root: Path) -> bytes:
    """把编译出来的 class 打成不压缩的 jar（在评测机里做，省掉再起一次 JVM 跑 ``jar``）。"""
    buffer = io.BytesIO()
    total = 0
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for folder, dirs, files in os.walk(str(root), followlinks=False):
            dirs.sort()
            for name in sorted(files):
                path = Path(folder) / name
                if not name.endswith(".class"):
                    continue
                data = sb.read_regular(path, MAX_CLASS_BYTES)
                if data is None:
                    raise sb.SandboxError("读不了编译产物 %s" % name)
                total += len(data)
                if total > MAX_CLASS_BYTES:
                    raise sb.SandboxError("编译产物过大")
                archive.writestr(path.relative_to(root).as_posix(), data)
    return buffer.getvalue()


def _failed(message: str) -> Tuple[sb.RunResult, str]:
    return sb.RunResult(sb.RE, 1), message


def _compile_java(box: sb.Sandbox, source: bytes, builds: Optional[BuildCache] = None):
    javac = _java("javac")
    file_name, entry = java_entry(source.decode("utf-8", "replace"))
    if any(ord(ch) > 127 for ch in file_name):
        return _failed("类名只能用英文字母、数字和下划线：%s" % file_name[:-len(".java")])
    box.put(file_name, source)

    def command(name: str, extra: Sequence[str]) -> List[str]:
        # 不跑注解处理器：编译时不执行任何选手能影响的代码
        return [javac] + ["-J" + flag for flag in _JVM_COMPILER_FLAGS + list(extra)] + [
            "-J-Dstderr.encoding=UTF-8", "-proc:none", "-encoding", "UTF-8", "-d", "classes", name]

    archive = _class_archive(box, builds, "Main.java", _WARMUP_JAVA, command)
    result, message = _build(box, command(file_name, archive), JVM_LIMITS)
    if result.status != sb.OK:
        return result, message
    if entry is None:
        return _failed((message + "\n没有找到 main 方法：要有 public static void main(String[] args)").strip())
    return Program(_pack_classes(box.workdir / "classes"), "prog.jar", _run_argv(["prog.jar"], entry), message, "java")


def _manifest_main(jar: bytes) -> Optional[str]:
    try:
        with zipfile.ZipFile(io.BytesIO(jar)) as archive:
            text = archive.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
    except (KeyError, zipfile.BadZipFile):
        return None
    # 一行最多 72 字节，超过的部分换行后以空格开头
    text = text.replace("\r\n", "\n").replace("\n ", "")
    match = re.search(r"^Main-Class:\s*(\S+)", text, re.M)
    return match.group(1) if match else None


def _compile_kotlin(box: sb.Sandbox, source: bytes, builds: Optional[BuildCache] = None):
    home = kotlin_home()
    lib = home / "lib"
    box.put("main.kt", source)

    def command(name: str, extra: Sequence[str]) -> List[str]:
        # 不用 kotlinc 脚本：它经 preloader 多装一层类加载器，慢约 0.7 秒
        return [_java("java")] + _JVM_COMPILER_FLAGS + list(extra) + _UTF8_FLAGS + [
            "-cp", str(lib / "kotlin-compiler.jar"), "org.jetbrains.kotlin.cli.jvm.K2JVMCompiler",
            "-kotlin-home", str(home), "-no-reflect", name, "-d", "prog.jar",
        ]

    archive = _class_archive(box, builds, "main.kt", _WARMUP_KOTLIN, command)
    result, message = _build(box, command("main.kt", archive), JVM_LIMITS)
    if result.status != sb.OK:
        return result, message
    jar = sb.read_regular(box.workdir / "prog.jar", MAX_CLASS_BYTES)
    if jar is None:
        return _failed((message + "\n没有编译产物").strip())
    entry = _manifest_main(jar)
    if entry is None:
        return _failed((message + "\n没有找到 main 函数").strip())
    return Program(jar, "prog.jar", _run_argv(["prog.jar", str(lib / "kotlin-stdlib.jar")], entry), message, "kotlin")


# --------------------------------------------------------------------------- #
# 运行
# --------------------------------------------------------------------------- #


def run_limits(program: Program, limits: sb.Limits) -> Tuple[List[str], sb.Limits]:
    """这个程序按题目限制运行时的命令与沙箱限制。时限不放宽；判 MLE 的口径也不变。"""
    if program.language not in OPTIONAL_LANGUAGES:
        return program.argv, limits
    limits = replace(limits, threads=RUNTIME_THREADS)
    if program.language == "python":
        return program.argv, limits
    memory_mb = limits.memory_bytes // (1024 * 1024)
    # 堆比内存限制小一截，留给 JVM 自己：否则堆涨到上限、还没来得及回收就被判超内存
    heap_mb = memory_mb - min(64, max(8, memory_mb // 4))
    stack_mb = min(MAX_JVM_STACK_MB, (limits.stack_bytes or limits.memory_bytes) // (1024 * 1024))
    argv = [program.argv[0], "-Xmx%dm" % heap_mb, "-Xss%dm" % stack_mb] + program.argv[1:]
    # -Xss 已经限了主线程；再按进程限栈会连带限住 JVM 自己的线程
    # 它对 JVM 自己的十来个 Java 线程同样生效（只是预留），地址空间的余量要跟着加
    slack = JVM_ADDRESS_SLACK + 32 * stack_mb * 1024 * 1024
    return argv, replace(limits, address_slack=slack, stack_bytes=None)


def runtime_error(program: Program, text: str) -> Tuple[Optional[str], str]:
    """从标准错误里取一行说明：``(改判的状态, 说明)``。内存分配失败抛的异常改判 MLE。"""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None, ""
    line = lines[-1]
    if program.language in ("java", "kotlin"):
        line = next((item for item in reversed(lines) if item.startswith("Exception in thread ")), lines[0])
        line = re.sub(r'^Exception in thread "[^"]*" ', "", line)
    memory = re.match(r"(?:MemoryError|java\.lang\.OutOfMemoryError)\b", line) is not None
    return (sb.MLE if memory else None), line[:300]

