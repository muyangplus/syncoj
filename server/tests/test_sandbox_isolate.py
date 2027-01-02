"""真 isolate 后端：真编译、真隔离、真运行（docs/design/10-builtin-judge.md §12.4、§12.15）。

要装好 IOI isolate（setuid root 或以 root 跑）和 g++。本地没有就跳过；CI 的 isolate 那一路设
``ALGOGAUGE_REQUIRE_ISOLATE=1``，这时条件不满足直接失败，不会悄悄跳过。
``ALGOGAUGE_ISOLATE_CGROUPS=1`` 时再带 ``--cg`` 跑一遍（要 isolate 的 cgroup 服务在跑）。

假 isolate 查不出的问题都在这里：沙箱里没有 ``/etc``、``execve`` 不查 PATH、box 换账号后的文件权限。
"""

from __future__ import annotations

import os
import shutil
import sys
import time
import zipfile
from pathlib import Path

import pytest

from syncoj_server.judging import runner, sandbox
from syncoj_server.judging.buildcache import BuildCache
from test_judging_interactive import ORDER_CASES, order_sources, order_statuses
from test_judging_runner import LIMIT_CASES, limit_program

REQUIRED = os.environ.get("ALGOGAUGE_REQUIRE_ISOLATE") == "1"
CGROUPS = os.environ.get("ALGOGAUGE_ISOLATE_CGROUPS") == "1"
AVAILABLE = sys.platform.startswith("linux") and bool(shutil.which("isolate")) and bool(shutil.which("g++"))

pytestmark = pytest.mark.skipif(not AVAILABLE and not REQUIRED, reason="需要 Linux + isolate + g++")

AB = "#include <cstdio>\nint main(){long long a,b;scanf(\"%lld%lld\",&a,&b);printf(\"%lld\\n\",a+b);}\n"
CASES = {"1.in": "1 2\n", "1.ans": "3\n", "2.in": "5 7\n", "2.ans": "12\n"}
CHECKER = r'''#include "testlib.h"
int main(int argc,char**argv){registerTestlibCmd(argc,argv);
if(ouf.readInt()!=ans.readInt())quitf(_wa,"differ");quitf(_ok,"checked");}
'''
INTERACTOR = r'''#include "testlib.h"
#include <iostream>
int main(int argc,char**argv){registerInteraction(argc,argv);int a=inf.readInt(),b=inf.readInt();
std::cout<<a<<" "<<b<<std::endl;if(ouf.readInt()!=a+b)quitf(_wa,"wrong sum");quitf(_ok,"interacted");}
'''
GRADER = r'''#include <cstdio>
#include "sum.h"
int main(){int a,b;scanf("%d%d",&a,&b);printf("%d\n",add(a,b));}
'''


@pytest.fixture(params=[False, True] if CGROUPS else [False], ids=lambda on: "cg" if on else "plain")
def judge(request, tmp_path: Path):
    def run(code: str, extra: dict = None, name: str = "ab.cpp", builds=None, **config) -> runner.JudgeOutcome:
        data = tmp_path / "data.zip"
        with zipfile.ZipFile(str(data), "w") as archive:
            for member, text in dict(CASES, **(extra or {})).items():
                archive.writestr(member, text)
        source = tmp_path / name
        source.write_text(code, encoding="utf-8")
        return runner.judge(source, name, data, runner.ProblemConfig(ident="ab", **config),
                            lambda: sandbox.IsolateSandbox(box_id=7, cgroups=request.param), builds=builds)

    return run


def show(outcome: runner.JudgeOutcome) -> str:
    return "%s\n%s" % (outcome.compile_message, [case.to_dict() for case in outcome.cases])


def test_cpp与c都能编译并评测(judge) -> None:
    outcome = judge(AB)
    assert (outcome.status, outcome.score) == ("AC", 100), show(outcome)
    assert outcome.isolated
    outcome = judge(AB.replace("<cstdio>", "<stdio.h>"), name="ab.c")
    assert (outcome.status, outcome.score) == ("AC", 100), show(outcome)


def test_答案错与编译错分得清(judge) -> None:
    assert judge(AB.replace("a+b", "a-b")).status == "WA"
    outcome = judge("int main(){ return x; }\n")
    assert outcome.status == "CE" and "main.cpp" in outcome.compile_message, show(outcome)


def test_checker(judge) -> None:
    outcome = judge(AB, {"checker.cpp": CHECKER})
    assert outcome.status == "AC" and "checked" in outcome.cases[0].message, show(outcome)
    assert judge(AB.replace("a+b", "a-b"), {"checker.cpp": CHECKER}).status == "WA"


def test_交互题(judge) -> None:
    outcome = judge(AB, {"interactor.cpp": INTERACTOR}, problem_type="interactive")
    assert outcome.status == "AC" and "interacted" in outcome.cases[0].message, show(outcome)
    outcome = judge(AB.replace("a+b", "a-b"), {"interactor.cpp": INTERACTOR}, problem_type="interactive")
    assert outcome.status == "WA", show(outcome)


def test_函数交互题(judge) -> None:
    files = {"grader.cpp": GRADER, "sum.h": "int add(int a, int b);\n"}
    outcome = judge('#include "sum.h"\nint add(int a,int b){return a+b;}\n', files, problem_type="grader")
    assert outcome.status == "AC", show(outcome)


def test_超时_超内存_运行错误(judge) -> None:
    assert judge("int main(){volatile int x=0;for(;;)x=x+1;}\n", time_limit_ms=300).status == "TLE"
    big = ("#include <cstdlib>\n#include <cstring>\nint main(){for(int i=0;i<300;i++){char*p=(char*)malloc(1<<20);"
           "if(!p)return 1;memset(p,1,1<<20);}}\n")
    assert judge(big, memory_limit_mb=64).status in ("MLE", "RE")
    assert judge("int main(){return 3;}\n").status == "RE"


@pytest.mark.parametrize("body, expected", [item[1:] for item in LIMIT_CASES], ids=[item[0] for item in LIMIT_CASES])
def test_输出超限(judge, body, expected) -> None:
    # isolate 每秒查一次用时，超过 300 ms 就杀。机器忙时「超时后输出」可能还没开始输出就被杀，那样判 TLE 是对的；
    # 放宽到 450 ms 才杀，保证它一定写得到上限
    outcome = judge(limit_program(body), time_limit_ms=300, memory_limit_mb=64, output_limit_mb=1,
                    compile_flags="-O0", retest_percent=50)
    assert {case.status for case in outcome.cases} == {expected}, show(outcome)


def test_超时后输出写满_报告里看不出信号也判OLE(tmp_path) -> None:
    box = sandbox.IsolateSandbox(box_id=7)
    try:
        source = tmp_path / "late.cpp"
        source.write_text(limit_program(dict((item[0], item[1]) for item in LIMIT_CASES)["超时后输出"]), encoding="utf-8")
        built = runner._compile(box, source, ".cpp", runner.ProblemConfig(ident="ab"))
        box.clean()
        box.put("prog", built.data, 0o755)
        config = runner.ProblemConfig("ab", time_limit_ms=300, output_limit_mb=1, retest_percent=50)
        result = box.run(["./prog"], runner._user_limits(config), stdout="out.txt")
        print((box._meta_dir / "meta.txt").read_text(encoding="utf-8"))
        print("输出 %d 字节" % (box.workdir / "out.txt").stat().st_size)
        assert result.status == "OLE", result
    finally:
        box.close()


def test_python输出超限(judge) -> None:
    outcome = judge("while True: print('0123456789' * 1000)\n", name="ab.py", time_limit_ms=2000, output_limit_mb=1)
    assert outcome.status == "OLE", show(outcome)


@pytest.mark.parametrize("body, expected", [
    ("std::string s(1<<20,'x');for(int i=0;i<80;i++)fwrite(s.data(),1,s.size(),stderr);"
     "int a,b;scanf(\"%d%d\",&a,&b);printf(\"%d\\n\",a+b);fflush(stdout);", "AC"),
    ("std::string s(80<<20,'x');printf(\"%d\",s[5]);", "MLE"),
], ids=["大量调试输出", "超内存"])
def test_交互题_调试输出与超内存(judge, body, expected) -> None:
    outcome = judge(limit_program(body), {"interactor.cpp": INTERACTOR}, problem_type="interactive",
                    memory_limit_mb=64, output_limit_mb=1, compile_flags="-O0")
    assert outcome.status == expected, show(outcome)


def test_交互题_先给部分分再超内存_保留部分分(judge) -> None:
    partial = INTERACTOR.replace('quitf(_ok,"interacted")', 'quitp(0.5,"half")')
    body = ("int a,b;scanf(\"%d%d\",&a,&b);printf(\"%d\\n\",a+b);fflush(stdout);"
            "clock_t t=clock();while(clock()-t<CLOCKS_PER_SEC*6/10);std::string s(80<<20,'x');printf(\"%d\",s[5]);")
    outcome = judge(limit_program(body), {"interactor.cpp": partial}, problem_type="interactive",
                    time_limit_ms=2000, memory_limit_mb=64, compile_flags="-O0")
    assert (outcome.status, outcome.score) == ("PA", 50), show(outcome)


@pytest.mark.parametrize("user, inter, expected", [item[1:] for item in ORDER_CASES], ids=[item[0] for item in ORDER_CASES])
def test_交互_先发生的先判(judge, user, inter, expected) -> None:
    code, interactor = order_sources(user, inter)
    for _ in range(5):  # 谁先结束只差几毫秒，多跑几遍看稳不稳
        assert order_statuses(lambda: judge(code, {"interactor.cpp": interactor}, problem_type="interactive")) == {expected}


def test_栈限制_设了才限(judge) -> None:
    from test_judging_runner import DEEP

    outcome = judge(DEEP)
    assert outcome.status == "AC", show(outcome)
    assert judge(DEEP, stack_limit_mb=128).status == "AC"
    outcome = judge(DEEP, stack_limit_mb=8)
    assert outcome.status == "RE", show(outcome)


@pytest.mark.parametrize("cgroups", [False, True] if CGROUPS else [False])
def test_清空后不带上一次运行的时间与内存(cgroups: bool) -> None:
    box = sandbox.IsolateSandbox(box_id=7, cgroups=cgroups)
    try:
        limits = sandbox.Limits(cpu_seconds=5, wall_seconds=10, memory_bytes=256 << 20)
        burn = 'BEGIN{s="x";while(length(s)<50000000)s=s s;for(i=0;i<8000000;i++)n+=i}'
        first = box.run(["awk", burn], limits)
        assert first.status == "OK" and first.cpu_seconds > 0.2 and first.memory_bytes > 40 << 20, first
        box.clean()
        second = box.run(["true"], limits)
        assert second.status == "OK" and second.cpu_seconds < 0.1 and second.memory_bytes < 20 << 20, (first, second)
    finally:
        box.close()


def test_沙箱里看不到宿主目录(tmp_path) -> None:
    box = sandbox.IsolateSandbox(box_id=7)
    try:
        limits = sandbox.Limits(cpu_seconds=5, wall_seconds=10, memory_bytes=256 << 20)
        assert box.run(["ls", "/usr"], limits).status == "OK"
        assert box.run(["ls", str(Path(__file__).resolve().parent)], limits).status == "RE"
    finally:
        box.close()


LANGUAGE_PROGRAMS = {
    "ab.py": "a, b = map(int, input().split())\nprint(a + b)\n",
    "ab.java": "import java.util.*;\npublic class Solution { public static void main(String[] args) {\n"
               "Scanner in = new Scanner(System.in); System.out.println(in.nextLong() + in.nextLong()); } }\n",
    "ab.kt": "fun main() { val (a, b) = readLine()!!.split(\" \").map { it.toLong() }; println(a + b) }\n",
}


@pytest.mark.skipif(not REQUIRED and not (shutil.which("javac") and shutil.which("kotlinc")), reason="需要 JDK 与 kotlinc")
def test_python_java_kotlin_在沙箱里能编译运行(judge) -> None:
    for name, code in LANGUAGE_PROGRAMS.items():
        outcome = judge(code, name=name)
        assert (outcome.status, outcome.score) == ("AC", 100), (name, show(outcome))
    found = runner.detect_languages(lambda: sandbox.IsolateSandbox(box_id=8, cgroups=CGROUPS))
    assert found == {"python": "", "java": "", "kotlin": ""}


@pytest.mark.skipif(not REQUIRED and not (shutil.which("javac") and shutil.which("kotlinc")), reason="需要 JDK 与 kotlinc")
def test_重复用编译产物_判分不变(judge, tmp_path) -> None:
    """checker、预编译头、JVM 类归档（§12.20）在真 isolate 下都用得上；每种评两遍，打印耗时供对照。"""
    builds = BuildCache(tmp_path / "builds")
    bits = "#include <bits/stdc++.h>\nint main(){long long a,b;std::cin>>a>>b;std::cout<<a+b;}\n"
    programs = [("ab.cpp", bits, {"checker.cpp": CHECKER})] + [
        (name, code, None) for name, code in LANGUAGE_PROGRAMS.items() if name != "ab.py"]
    for name, code, extra in programs:
        seconds = []
        for cache in (None, builds, builds):
            started = time.monotonic()
            outcome = judge(code, extra, name=name, builds=cache)
            seconds.append(time.monotonic() - started)
            assert (outcome.status, outcome.score) == ("AC", 100), (name, show(outcome))
        print("%s：不用缓存 %.2f 秒，第一次 %.2f 秒，之后 %.2f 秒" % ((name,) + tuple(seconds)))
    # checker、预编译头、javac 与 kotlinc 的归档都真做出来了
    assert len(builds._entries) == 4 and all(builds._entries.values()), builds._entries


@pytest.mark.skipif(not REQUIRED and not shutil.which("javac"), reason="需要 JDK")
def test_java内存超限与运行错误(judge) -> None:
    code = "public class Main { public static void main(String[] a) { %s } }"
    grow = "java.util.List<long[]> all = new java.util.ArrayList<>(); while (true) all.add(new long[1 << 17]);"
    assert judge(code % grow, name="ab.java", time_limit_ms=5000).status == "MLE"
    outcome = judge(code % "int z = 0; System.out.println(1 / z);", name="ab.java")
    assert outcome.status == "RE" and "ArithmeticException" in outcome.cases[0].message, show(outcome)


def test_超时一点点能跑完_量得出用时_死循环照样杀(tmp_path) -> None:
    """§12.23：isolate 每秒查一次用时，宽限没给对的话，跨过整秒的程序会在时限处被杀、量不出超了多少。"""
    box = sandbox.IsolateSandbox(box_id=7)
    try:
        for name, body in (("over", "while(clock()<2.1*CLOCKS_PER_SEC);"), ("loop", "for(;;)clock();")):
            source = tmp_path / (name + ".cpp")
            source.write_text("#include <ctime>\nint main(){%s}\n" % body, encoding="utf-8")
            built = runner._compile(box, source, ".cpp", runner.ProblemConfig(ident="ab"))
            box.clean()
            box.put("prog", built.data, 0o755)
            limits = runner._user_limits(runner.ProblemConfig("ab", time_limit_ms=1950, retest_percent=20))
            result = box.run(["./prog"], limits)
            assert (result.status, result.finished) == ("TLE", name == "over"), (name, result)
            if name == "over":
                assert 1.95 < result.cpu_seconds < 2.34, result
            box.clean()
    finally:
        box.close()
