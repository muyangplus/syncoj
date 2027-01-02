"""Python 3 / Java / Kotlin（docs/design/10-builtin-judge.md §12.19）：编译运行、预检、按题收语言、按能力派任务。

真编译真运行的用例缺哪种环境就跳过哪种；isolate 下的在 ``test_sandbox_isolate.py``（CI 装齐了环境）。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

import pytest

from syncoj_server.judging import languages, precheck, runner, sandbox, worker
from syncoj_server.models import JudgeTask, Problem
from syncoj_server.services import builtin_judge, matching
from test_builtin_judge import AB, problem, set_builtin, submit, upload, worker_token  # noqa: F401
from test_judging_runner import ab_data, factory, judge
from test_problem_types_api import poll, progress, queue

LINUX = sys.platform.startswith("linux")
needs_python = pytest.mark.skipif(not LINUX, reason="需要 Linux")
needs_java = pytest.mark.skipif(not LINUX or not shutil.which("javac"), reason="需要 JDK")
needs_kotlin = pytest.mark.skipif(not LINUX or not shutil.which("javac") or not shutil.which("kotlinc"),
                                  reason="需要 JDK 与 kotlinc")

PY = "a, b = map(int, input().split())\nprint(a + b)\n"
JAVA = "%sclass %s { public static void main(String[] args) { %s } %s }\n"
JAVA_AB = "var in = new java.util.Scanner(System.in); System.out.println(in.nextLong() + in.nextLong());"
KT = "fun main() { val (a, b) = readLine()!!.split(\" \").map { it.toLong() }; println(a + b) }\n"


# ---------------------------------------------------------------- 编译运行 ---- #


@pytest.fixture()
def tmp_path():
    """解释器与 JVM 会按绝对路径找工作目录；pytest 的临时目录上级是 0700，运行账号（nobody）进不去。"""
    path = Path(tempfile.mkdtemp(prefix="syncoj-lang-"))
    os.chmod(str(path), 0o755)
    yield path
    shutil.rmtree(str(path), ignore_errors=True)


@needs_python
def test_javac是转发程序时找到真正的JDK(tmp_path) -> None:
    jdk = tmp_path / "jdk"
    (jdk / "bin").mkdir(parents=True)
    (jdk / "bin" / "javac").write_text("")
    shim = tmp_path / "javapath" / "javac"
    shim.parent.mkdir()
    shim.write_text("#!/bin/sh\necho '    java.home = %s' >&2\n" % jdk)
    shim.chmod(0o755)
    assert languages.real_javac(str(shim)) == str(jdk / "bin" / "javac")
    (jdk / "release").write_text("")
    assert languages.real_javac(str(jdk / "bin" / "javac")) == str(jdk / "bin" / "javac")
    broken = shim.with_name("broken")
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(0o755)
    assert languages.real_javac(str(broken)) == str(broken)


@needs_python
def test_python_各种结局(tmp_path) -> None:
    data = ab_data(tmp_path)

    def run(code, **config):
        return judge(tmp_path, code, data, name="ab.py", **config)

    outcome = run(PY)
    assert (outcome.status, outcome.score, outcome.language) == ("AC", 100, "python")
    outcome = run("def f(:\n    pass\n")
    assert outcome.status == "CE" and 'File "main.py", line 1' in outcome.compile_message
    assert "Traceback" not in outcome.compile_message
    outcome = run("print(1 / 0)\n")
    assert outcome.status == "RE" and outcome.cases[0].message == "ZeroDivisionError: division by zero"
    assert run("x = [0] * 10 ** 9\n").status == "MLE"
    assert run("while True: pass\n", time_limit_ms=100).status == "TLE"
    assert run("import sys\nsys.stdin = open('ab.in')\nsys.stdout = open('ab.out', 'w')\n" + PY,
               io_mode="file").status == "AC"
    # 开线程加大递归栈是 Python 选手的常用写法
    deep = ("import sys, threading\nsys.setrecursionlimit(10 ** 6)\nthreading.stack_size(1 << 26)\n"
            "def f(n): return 0 if n == 0 else 1 + f(n - 1)\n"
            "def main():\n    a, b = map(int, input().split())\n    print(a + b + f(20000) - 20000)\n"
            "t = threading.Thread(target=main); t.start(); t.join()\n")
    assert run(deep).status == "AC"


@needs_java
def test_java_各种结局(tmp_path) -> None:
    data = ab_data(tmp_path)

    def run(code, **config):
        return judge(tmp_path, code, data, name="ab.java", **config)

    outcome = run(JAVA % ("public ", "Main", JAVA_AB, ""))
    assert (outcome.status, outcome.score, outcome.language) == ("AC", 100, "java"), outcome.compile_message
    assert run("package a.b;\n" + JAVA % ("public ", "Any", JAVA_AB, "")).status == "AC"
    assert run(JAVA % ("", "ab", "f(100000); " + JAVA_AB, "static int f(int n) { return n == 0 ? 0 : 1 + f(n - 1); }")
               ).status == "AC"
    # 反复分配、及时能回收的程序不能因为堆涨到上限被判超内存
    garbage = "long t = 0; for (int i = 0; i < 100; i++) t += new byte[20 << 20].length; "
    assert run(JAVA % ("", "ab", garbage + JAVA_AB, ""), memory_limit_mb=128, time_limit_ms=5000).status == "AC"
    keep = "var all = new java.util.ArrayList<long[]>(); while (true) all.add(new long[1 << 17]);"
    assert run(JAVA % ("", "ab", keep, ""), memory_limit_mb=128, time_limit_ms=5000).status == "MLE"
    outcome = run(JAVA % ("", "ab", "int z = 0; System.out.println(1 / z);", ""))
    assert outcome.status == "RE" and outcome.cases[0].message == "java.lang.ArithmeticException: / by zero"
    outcome = run("class A { int x }\n")
    assert outcome.status == "CE" and "Main.java:1" in outcome.compile_message
    assert "main 方法" in run("class A {}\n").compile_message


@needs_kotlin
def test_kotlin_与自检(tmp_path) -> None:
    data = ab_data(tmp_path)
    outcome = judge(tmp_path, KT, data, name="ab.kt")
    assert (outcome.status, outcome.score, outcome.language) == ("AC", 100, "kotlin"), outcome.compile_message
    outcome = judge(tmp_path, "fun main() { val x: Int = \"\" }\n", data, name="ab.kt")
    assert outcome.status == "CE" and "main.kt:1" in outcome.compile_message
    assert runner.detect_languages(factory(tmp_path)) == {"python": "", "java": "", "kotlin": ""}


@needs_python
def test_没装环境记SE_自检不报(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sandbox, "SANDBOX_PATH", (str(tmp_path),))
    with pytest.raises(sandbox.SandboxError, match="没有 python3"):
        judge(tmp_path, PY, ab_data(tmp_path), name="ab.py")
    found = runner.detect_languages(factory(tmp_path))
    assert all("没有" in reason for reason in found.values()) and set(found) == {"python", "java", "kotlin"}
    assert worker.usable_languages(factory(tmp_path)) == []


@pytest.mark.parametrize("code, expected", [
    ("public class A { public static void main(String[] a) {} }", ("A.java", "A")),
    ("class A {} class B { static public void main(String... a) {} }", ("B.java", "B")),
    ("package x.y; public final class A {} class B { public static void main(String[] a) {} }", ("A.java", "x.y.B")),
    ("// public class X {\n/* class Y { */ class Z { String s = \"class Q {\"; static void main(String[] a) {} }",
     ("Z.java", "Z")),
    ("class A { class In { void main() {} } }", ("Main.java", None)),
])
def test_java的文件名与主类(code, expected) -> None:
    assert languages.java_entry(code) == expected


def test_jvm的限制只放宽地址空间_不放宽判定口径() -> None:
    limits = sandbox.Limits(cpu_seconds=1, wall_seconds=3, memory_bytes=256 << 20)
    program = languages.Program(b"", "prog.jar", ["java", "-cp", "prog.jar", "Main"], language="java")
    argv, changed = languages.run_limits(program, limits)
    assert argv[:3] == ["java", "-Xmx192m", "-Xss256m"]
    assert (changed.cpu_seconds, changed.wall_seconds, changed.memory_bytes) == (1, 3, 256 << 20)
    assert changed.address_slack > limits.address_slack and changed.processes == 1
    native = languages.Program(b"", "prog", ["./prog"])
    assert languages.run_limits(native, limits) == (["./prog"], limits)


def test_debian的jdk配置目录挂进isolate(tmp_path) -> None:
    (tmp_path / "java-17-openjdk").mkdir()
    (tmp_path / "javascript").mkdir()
    assert sandbox.runtime_dirs("java", str(tmp_path)) == [str(tmp_path / "java-17-openjdk")]
    assert sandbox.runtime_dirs("g++", str(tmp_path)) == []


# -------------------------------------------------------------------- 预检 ---- #


@pytest.mark.parametrize("language, code, found", [
    ("python", "import os\nos.system('ls')\n", [("syscall", 2)]),
    ("python", "x = 1\nimport sys, subprocess\n", [("syscall", 2)]),
    ("python", "from os import path, popen\n", [("syscall", 1)]),
    ("python", "s = 'os.system(1)'  # os.system(2)\n'''\nimport socket\n'''\n", []),
    ("python", "print(f\"{__import__('os')}\")\n", [("syscall", 1)]),
    ("python", "open('/etc/passwd')\n", [("file_access", 1)]),
    ("python", "open('ab.in'); open(0); a.open('x')\n", []),
    ("python", "import sys, threading, heapq\nfrom collections import deque\n", []),
    ("java", "class A {\n Object o = new ProcessBuilder(\"ls\"); }", [("syscall", 2)]),
    ("java", "class A { void f() { Runtime.getRuntime().exec(\"ls\"); } }", [("syscall", 1)]),
    ("java", "class A { long m = Runtime.getRuntime().totalMemory(); String s = \"java.net\"; }", []),
    ("java", "/* a\n b */ class A { Object o = new FileReader(\"../x\"); }", [("file_access", 2)]),
    ("java", "class A { Object o = new PrintWriter(System.out), p = new FileReader(\"ab.in\"); }", []),
    ("kotlin", "fun main() { println(\"${ProcessBuilder(\"ls\").start()}\") }", [("syscall", 1)]),
    ("kotlin", "fun main() { println(\"java.net\"); java.io.File(\"ab.in\").readText() }", []),
])
def test_脚本预检(language, code, found) -> None:
    report = precheck.check_source(code.encode("utf-8"), language=language, allowed_files=["ab.in", "ab.out"])
    assert [(item.code, item.line) for item in report.blocked] == found


def test_脚本预检_动态文件名只预警_构造的源码不拖慢() -> None:
    report = precheck.check_source(b"name = input()\nopen(name)\n", language="python")
    assert not report.blocked and [item.code for item in report.warnings] == ["file_dynamic"]
    import time

    for language in ("python", "java", "kotlin"):
        for piece in ("'", '"""', "/*", "\\", "import ", "from os import ", "new File(", "{", "final ",
                      "class A{void main(){}}"):
            started = time.monotonic()
            precheck.check_source((piece * (200000 // len(piece))).encode(), language=language)
            languages.java_entry(piece * (200000 // len(piece)))
            assert time.monotonic() - started < 5, (language, piece)

    # package 后面一大串空白、没有分号；很多个都带 main 的类
    started = time.monotonic()
    for blank in (" ", "\t", "\n"):
        assert languages.java_entry("package" + blank * 200000) == ("Main.java", None)
    many = "".join("class C%d{static void main(String[] a){}}" % i for i in range(20000))
    assert languages.java_entry("package  a . b ;" + many) == ("C0.java", "a.b.C0")
    assert time.monotonic() - started < 5


# ------------------------------------------------------------- 收哪些语言 ---- #


def test_代码路径写明后缀才收() -> None:
    def accepts(path, *patterns):
        return builtin_judge.accepts_source(path, matching.ProblemRule("ab", patterns))

    assert accepts("ab/ab.py", "{ident}/{ident}.cpp", "{ident}/{ident}.py")
    assert accepts("ab/x.java", "{ident}/*.java")
    assert not accepts("ab/ab.py", "{ident}/**")
    assert not accepts("ab/gen.py", "{ident}/**", "{ident}/{ident}.py")
    assert accepts("ab/ab.cpp", "{ident}/**") and not accepts("ab/ab.pas", "{ident}/**")


def set_patterns(client, admin_headers, row, *patterns) -> None:
    response = client.patch("/api/v1/admin/problems/%d" % row["id"], json={"ident": row["ident"], "file_patterns": list(patterns)},
                            headers=admin_headers)
    assert response.status_code == 200, response.text


def test_收整个目录的题_同名python脚本不影响评cpp(
    client, admin_headers, contest, problem, enrolled, worker_token  # noqa: F811
) -> None:
    set_patterns(client, admin_headers, problem, "{ident}/**")
    submit(client, enrolled, {"ab/ab.cpp": AB, "ab/ab.py": PY.encode()})
    set_builtin(client, admin_headers, problem)
    upload(client, admin_headers, problem)
    queue(client, admin_headers, contest)
    assert poll(client, worker_token, ["slots"])["source"]["path"] == "ab/ab.cpp"


def test_收了python的题只派给能评的评测机(
    client, admin_headers, contest, problem, enrolled, worker_token  # noqa: F811
) -> None:
    set_patterns(client, admin_headers, problem, "{ident}/{ident}.cpp", "{ident}/{ident}.py")
    submit(client, enrolled, {"ab/ab.py": PY.encode()})
    set_builtin(client, admin_headers, problem)
    upload(client, admin_headers, problem)
    queue(client, admin_headers, contest)
    assert poll(client, worker_token, worker.features_for("rlimit")) is None
    assert poll(client, worker_token, worker.features_for("rlimit", ["java", "kotlin"])) is None
    assert progress(client, admin_headers, contest)["unservable"] == {"lang:python": 1}
    task = poll(client, worker_token, worker.features_for("isolate", ["java", "kotlin", "python"]))
    assert task["source"]["path"] == "ab/ab.py" and task["attempt"] == 1
    row = client.get("/api/v1/admin/judge-workers", headers=admin_headers).json()["items"][0]
    assert row["languages"] == ["python", "java", "kotlin"] and row["uninstall_control"]  # 能力没被截断


def test_题目后来不收这种语言_评旧版本时放回队列(
    client, admin_headers, contest, problem, enrolled, worker_token  # noqa: F811
) -> None:
    set_patterns(client, admin_headers, problem, "{ident}/{ident}.py")
    submit(client, enrolled, {"ab/ab.py": PY.encode()})
    set_builtin(client, admin_headers, problem)
    upload(client, admin_headers, problem)
    versions = client.get("/api/v1/admin/contests/%d/judge/versions" % contest["id"],
                          params={"player_id": 1, "problem": "ab"}, headers=admin_headers).json()["items"]
    response = client.post("/api/v1/admin/contests/%d/judge/builtin" % contest["id"],
                           json={"version_id": versions[0]["id"]}, headers=admin_headers)
    assert response.status_code == 200, response.text
    set_patterns(client, admin_headers, problem, "{ident}/{ident}.cpp")
    assert poll(client, worker_token, ["slots"]) is None
    with client.app.state.ctx.db.session() as session:
        task = session.query(JudgeTask).one()
        assert (task.status, task.attempt, task.worker_id) == ("queued", 0, None) and task.not_before is not None
        task.not_before -= timedelta(minutes=5)
    assert poll(client, worker_token, ["slots", "lang:python"])["attempt"] == 1


def test_改名换了语言不复用旧结果(client, admin_headers, problem) -> None:  # noqa: F811
    with client.app.state.ctx.db.session() as session:
        row = session.get(Problem, problem["id"])
        plain = builtin_judge.judge_key(row, "0" * 64)
        assert builtin_judge.judge_key(row, "0" * 64, "ab/ab.cpp") == plain
        assert len({plain} | {builtin_judge.judge_key(row, "0" * 64, "a" + ext) for ext in (".py", ".java", ".kt")}) == 4
