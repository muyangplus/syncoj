"""自带评测的核心（§12）：数据包解析、沙箱、编译比对计分。

用 rlimit 后端真编译、真运行（需要 g++）；以 root 跑测试时换成 nobody 账号运行选手程序。
isolate 后端在这里用一个假的 isolate 脚本覆盖命令行与 meta 解析；真 isolate 见 ``test_sandbox_isolate.py``。
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

from syncoj_server.judging import runner, sandbox, testdata

needs_gcc = pytest.mark.skipif(
    shutil.which("g++") is None or sys.platform == "win32", reason="需要 Linux + g++"
)

AB = "#include <cstdio>\nint main(){long long a,b;scanf(\"%lld%lld\",&a,&b);printf(\"%lld\\n\",a+b);}\n"


def make_zip(path: Path, files: dict) -> Path:
    with zipfile.ZipFile(str(path), "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return path


def ab_data(tmp_path: Path, extra: dict = None) -> Path:
    files = {"1.in": "1 2\n", "1.ans": "3\n", "2.in": "5 7\n", "2.ans": "12\n",
             "10.in": "0 0\n", "10.ans": "0\n"}
    files.update(extra or {})
    return make_zip(tmp_path / "data.zip", files)


def factory(tmp_path: Path):
    run_as = "nobody" if hasattr(os, "geteuid") and os.geteuid() == 0 else None

    def make():
        return sandbox.RlimitSandbox(base=tmp_path, run_as=run_as)

    if run_as:
        os.chmod(str(tmp_path), 0o755)
    return make


def judge(tmp_path: Path, code: str, data: Path, name="ab.cpp", **config):
    source = tmp_path / name
    source.write_text(code, encoding="utf-8")
    cfg = runner.ProblemConfig(ident="ab", **config)
    return runner.judge(source, name, data, cfg, factory(tmp_path))


# ---------------------------------------------------------------- 数据包 ---- #


def test_数据包按自然序_平均分配分值(tmp_path) -> None:
    with zipfile.ZipFile(str(ab_data(tmp_path))) as archive:
        data = testdata.parse_testdata(archive)
    assert [c.name for c in data.cases] == ["1", "2", "10"]
    assert [c.score for c in data.cases] == [33, 33, 34] and data.total_score == 100


def test_数据包_单层目录去掉前缀_配置分值与子任务(tmp_path) -> None:
    config = {"cases": [{"name": "1", "score": 10}, {"name": "2", "score": 20}, {"name": "3", "score": 30}],
              "subtasks": [{"score": 40, "cases": ["2", "3"]}]}
    path = make_zip(tmp_path / "d.zip", {"data/1.in": "", "data/1.ans": "", "data/2.in": "", "data/2.out": "",
                                          "data/3.in": "", "data/3.ans": "", "data/config.json": json.dumps(config)})
    with zipfile.ZipFile(str(path)) as archive:
        data = testdata.parse_testdata(archive)
    assert [c.name for c in data.cases] == ["1", "2", "3"]
    assert data.total_score == 10 + 40


@pytest.mark.parametrize("files, message", [
    ({"1.in": ""}, "没有对应的答案"),
    ({"a.txt": ""}, "没有测试点"),
    ({"../x.in": "", "../x.ans": ""}, "不安全"),
    ({"1.in": "", "1.ans": "", "config.json": "{"}, "JSON"),
    ({"1.in": "", "1.ans": "", "config.json": '{"subtasks":[{"score":1,"cases":["9"]}]}'}, "不存在"),
])
def test_数据包结构不对当场报出来(tmp_path, files, message) -> None:
    with zipfile.ZipFile(str(make_zip(tmp_path / "bad.zip", files))) as archive:
        with pytest.raises(testdata.TestdataError, match=message):
            testdata.parse_testdata(archive)


def test_比对忽略行末空白与文末空行() -> None:
    assert runner.compare_text(b"1 2 \r\n3\n\n\n", b"1 2\n3")
    assert not runner.compare_text(b"1 2\n3\n", b"1 2\n4\n")
    assert not runner.compare_text(b"12\n", b"1 2\n")


# ---------------------------------------------------------------- 评测 ------ #


@needs_gcc
def test_正确的程序满分(tmp_path) -> None:
    outcome = judge(tmp_path, AB, ab_data(tmp_path))
    assert (outcome.score, outcome.max_score, outcome.status) == (100, 100, "AC")
    assert [c.status for c in outcome.cases] == ["AC"] * 3


@needs_gcc
def test_错误超时运行错误超内存编译错误(tmp_path) -> None:
    data = ab_data(tmp_path)
    wrong = AB.replace("a+b", "a-b")
    assert judge(tmp_path, wrong, data).status == "WA"
    tle = judge(tmp_path, "int main(){volatile long x=0;for(;;)x++;}", data, time_limit_ms=300)
    assert tle.status == "TLE" and tle.score == 0
    re_ = judge(tmp_path, "int main(){int*p=0;*p=1;}", data)
    assert re_.status == "RE"
    # volatile：否则 GCC 会把"分配了只读一个字节"整段优化掉
    mle = judge(tmp_path, "#include <cstdlib>\nint main(){volatile char*p=(volatile char*)malloc(200<<20);"
                          "for(long i=0;i<(200<<20);i+=4096)p[i]=1;return 0;}", data, memory_limit_mb=64)
    assert mle.status in ("MLE", "RE"), mle.status
    ce = judge(tmp_path, "int main( {", data)
    assert ce.status == "CE" and "error" in ce.compile_message


#: 递归吃掉约 40 MB 栈再算 a+b；每层写满一页，编译器优化不掉
DEEP = ("#include <cstdio>\nint f(int d){volatile char b[4096];for(int i=0;i<4096;i+=64)b[i]=d;"
        "return d?f(d-1)+b[0]-b[0]:0;}\n"
        "int main(){long long a,b;scanf(\"%lld%lld\",&a,&b);printf(\"%lld\\n\",a+b+f(10000));}\n")


@needs_gcc
def test_栈限制_设了才限_超出是RE(tmp_path) -> None:
    data = ab_data(tmp_path)
    assert judge(tmp_path, DEEP, data).status == "AC"
    assert judge(tmp_path, DEEP, data, stack_limit_mb=128).status == "AC"
    assert judge(tmp_path, DEEP, data, stack_limit_mb=8).status == "RE"


def test_栈限制_Windows链接时的栈大小() -> None:
    assert runner.ProblemConfig(ident="ab", memory_limit_mb=512).windows_stack_bytes == 512 << 20
    assert runner.ProblemConfig(ident="ab", memory_limit_mb=512, stack_limit_mb=8).windows_stack_bytes == 8 << 20


@needs_gcc
def test_文件IO忘了freopen判错并说明原因(tmp_path) -> None:
    outcome = judge(tmp_path, AB, ab_data(tmp_path), io_mode="file")
    assert outcome.status == "WA" and "freopen" in outcome.cases[0].message
    with_freopen = AB.replace("int main(){", "int main(){freopen(\"ab.in\",\"r\",stdin);freopen(\"ab.out\",\"w\",stdout);")
    assert judge(tmp_path, with_freopen, ab_data(tmp_path), io_mode="file").status == "AC"


@needs_gcc
def test_文件IO用自定义文件名(tmp_path) -> None:
    custom = AB.replace("int main(){", "int main(){freopen(\"sum.in\",\"r\",stdin);freopen(\"sum.txt\",\"w\",stdout);")
    names = {"io_mode": "file", "input_file": "sum.in", "output_file": "sum.txt"}
    assert judge(tmp_path, custom, ab_data(tmp_path), **names).status == "AC"
    # 还按 ident 读写的程序读不到输入、也写不出指定的输出文件
    by_ident = AB.replace("int main(){", "int main(){freopen(\"ab.in\",\"r\",stdin);freopen(\"ab.out\",\"w\",stdout);")
    outcome = judge(tmp_path, by_ident, ab_data(tmp_path), **names)
    assert outcome.status != "AC" and outcome.score == 0


@needs_gcc
def test_文件IO可以用input_txt与output_txt(tmp_path) -> None:
    code = AB.replace("int main(){", "int main(){freopen(\"input.txt\",\"r\",stdin);freopen(\"output.txt\",\"w\",stdout);")
    names = {"io_mode": "file", "input_file": "input.txt", "output_file": "output.txt"}
    assert judge(tmp_path, code, ab_data(tmp_path), **names).status == "AC"
    checker = ("#include <cstdio>\nint main(int c,char**v){FILE*o=fopen(v[2],\"r\"),*a=fopen(v[3],\"r\");"
               "long long x,y;fscanf(o,\"%lld\",&x);fscanf(a,\"%lld\",&y);return x==y?0:1;}")
    assert judge(tmp_path, code, ab_data(tmp_path, {"checker.cpp": checker}), **names).status == "AC"


@needs_gcc
def test_程序不能跨测试点留东西(tmp_path) -> None:
    sneaky = ("#include <cstdio>\nint main(){FILE*f=fopen(\"mark\",\"r\");if(f){puts(\"0\");return 0;}"
              "fopen(\"mark\",\"w\");long long a,b;scanf(\"%lld%lld\",&a,&b);printf(\"%lld\\n\",a+b);}")
    # 源码预检会拦下打开 "mark"：这里要的是沙箱本身的行为，关掉这条规则
    data = ab_data(tmp_path, {"config.json": json.dumps({"precheck": {"disabled": ["file_access"]}})})
    assert judge(tmp_path, sneaky, data).status == "AC"


@needs_gcc
def test_选手程序改写checker不影响判分(tmp_path) -> None:
    """选手程序能写工作目录：把 chk 换成"永远通过"的脚本、再输出错答案，仍要判 WA。"""
    checker = ("#include <cstdio>\nint main(int c,char**v){FILE*o=fopen(v[2],\"r\"),*a=fopen(v[3],\"r\");"
               "long long x,y;fscanf(o,\"%lld\",&x);fscanf(a,\"%lld\",&y);return x==y?0:1;}")
    tamper = ("#include <cstdio>\nint main(){FILE*f=fopen(\"chk\",\"w\");"
              "if(f){fputs(\"#!/bin/sh\\nexit 0\\n\",f);fclose(f);}puts(\"-1\");}")
    config = {"precheck": {"disabled": ["file_access"]}}
    data = ab_data(tmp_path, {"checker.cpp": checker, "config.json": json.dumps(config)})
    outcome = judge(tmp_path, tamper, data)
    assert [item.status for item in outcome.cases] == ["WA", "WA", "WA"], outcome
    assert outcome.score == 0


@needs_gcc
def test_checker与子任务(tmp_path) -> None:
    checker = ("#include <cstdio>\nint main(int c,char**v){FILE*o=fopen(v[2],\"r\"),*a=fopen(v[3],\"r\");"
               "long long x,y;fscanf(o,\"%lld\",&x);fscanf(a,\"%lld\",&y);if(x==y)return 0;"
               "fprintf(stderr,\"expected %lld\",y);return 1;}")
    config = {"subtasks": [{"score": 60, "cases": ["1", "2"]}, {"score": 40, "cases": ["10"]}]}
    data = ab_data(tmp_path, {"checker.cpp": checker, "config.json": json.dumps(config)})
    good = judge(tmp_path, AB.replace("\\n", "  \\n"), data)
    assert good.score == 100 and good.status == "AC"
    half = judge(tmp_path, AB.replace("printf", "if(a==5)a=0;printf"), data)
    assert half.score == 40 and half.status == "WA"
    assert "expected 12" in half.cases[1].message


def test_rlimit后端以root运行必须换账号(tmp_path) -> None:
    if not (hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("只在 root 下有意义")
    with pytest.raises(sandbox.SandboxError, match="run-as"):
        sandbox.RlimitSandbox(base=tmp_path)


# ---------------------------------------------------------------- isolate --- #

FAKE_ISOLATE = r'''#!/usr/bin/env python3
import os, subprocess, sys, time, resource
root = os.environ["FAKE_ISOLATE_ROOT"]
args = sys.argv[1:]
box = os.path.join(root, [a for a in args if a.startswith("--box-id=")][0].split("=")[1])
if "--init" in args:
    os.makedirs(os.path.join(box, "box"), exist_ok=True); print(box); sys.exit(0)
if "--cleanup" in args:
    sys.exit(0)
opts = dict(a[2:].split("=", 1) for a in args[:args.index("--")] if a.startswith("--") and "=" in a)
with open(os.path.join(root, "last-command"), "w") as f: f.write(" ".join(args))
cmd = args[args.index("--") + 1:]
cwd = os.path.join(box, "box")
if "/" not in cmd[0]:  # 真 isolate 用 execve，不查 PATH
    with open(os.path.join(cwd, opts["stderr"]), "w") as f: f.write('execve("%s"): No such file or directory' % cmd[0])
    with open(opts["meta"], "w") as m: m.write("time:0\ntime-wall:0\nstatus:RE\nexitcode:127\n")
    sys.exit(1)
def o(name, mode):
    return open(os.path.join(cwd, opts[name]), mode) if name in opts else None  # 没给就继承（交互题的管道）
start = time.time()
try:
    p = subprocess.run(cmd, cwd=cwd, stdin=o("stdin", "rb"), stdout=o("stdout", "wb"), stderr=o("stderr", "wb"),
                       timeout=float(opts["wall-time"]))
    status = None if p.returncode == 0 else ("SG" if p.returncode < 0 else "RE")
    code = p.returncode
except subprocess.TimeoutExpired:
    status, code = "TO", None
usage = resource.getrusage(resource.RUSAGE_CHILDREN)
with open(opts["meta"], "w") as m:
    m.write("time:%.3f\ntime-wall:%.3f\nmax-rss:%d\n" % (usage.ru_utime, time.time() - start, usage.ru_maxrss))
    if status == "SG": m.write("exitsig:%d\nstatus:SG\n" % -code)
    elif status: m.write("status:%s\n" % status)
    if code is not None and code >= 0: m.write("exitcode:%d\n" % code)
'''


@needs_gcc
def test_isolate后端_命令行与meta(tmp_path, monkeypatch) -> None:
    fake = tmp_path / "isolate"
    fake.write_text(FAKE_ISOLATE, encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("FAKE_ISOLATE_ROOT", str(tmp_path / "boxes"))
    source = tmp_path / "ab.cpp"
    source.write_text(AB, encoding="utf-8")
    outcome = runner.judge(source, "ab.cpp", ab_data(tmp_path), runner.ProblemConfig(ident="ab"),
                           lambda: sandbox.IsolateSandbox(box_id=3, binary=str(fake)))
    assert outcome.status == "AC" and outcome.isolated
    last = (tmp_path / "boxes" / "last-command").read_text(encoding="utf-8")
    assert "--box-id=3" in last and "--time=1.000" in last and "--processes=1" in last
    assert "--stack" not in last
    runner.judge(source, "ab.cpp", tmp_path / "data.zip", runner.ProblemConfig(ident="ab", stack_limit_mb=8),
                 lambda: sandbox.IsolateSandbox(box_id=3, binary=str(fake)))
    assert "--stack=8192" in (tmp_path / "boxes" / "last-command").read_text(encoding="utf-8").split()


def _tool(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _link(path: Path, target) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    return path


@pytest.mark.skipif(sys.platform == "win32", reason="要符号链接")
def test_isolate_编译器解析成沙箱里看得见的完整路径(tmp_path) -> None:
    root = Path(os.path.realpath(str(tmp_path)))
    usr, etc, opt = root / "usr", root / "etc", root / "opt"
    find = lambda name: sandbox.resolve_program(  # noqa: E731
        name, search=[str(usr / "local/bin"), str(usr / "bin")], visible=[str(usr)])

    # Ubuntu：/usr/bin/g++ → /etc/alternatives/g++ → /usr/bin/g++-13 → x86_64-linux-gnu-g++-13
    _tool(usr / "bin/x86_64-linux-gnu-g++-13")
    _link(usr / "bin/g++-13", "x86_64-linux-gnu-g++-13")
    _link(etc / "alternatives/g++", usr / "bin/g++-13")
    _link(usr / "bin/g++", etc / "alternatives/g++")
    assert find("g++") == str(usr / "bin/g++-13")
    # 普通文件、全程看得见的链接：原样用（ccache / clang 靠自己的名字决定行为）
    _tool(usr / "bin/ccache")
    _link(usr / "bin/gcc", "ccache")
    assert find("gcc") == str(usr / "bin/gcc")
    # 前面的目录里那份在沙箱里看不见：用后面看得见的
    _link(usr / "local/bin/gcc", _tool(opt / "gcc/bin/gcc"))
    assert find("gcc") == str(usr / "bin/gcc")
    # 带路径的不动
    assert find("./prog") == "./prog"
    # 没装、装在看不见的地方、断链、死循环：评测机的问题，不能判选手 CE
    _link(usr / "bin/only-opt", opt / "gcc/bin/gcc")
    _link(usr / "bin/dangling", "nowhere")
    _link(usr / "bin/loop", "loop")
    for name, words in (("nope", "没有 nope"), ("only-opt", "用不了"), ("dangling", "用不了"), ("loop", "用不了")):
        with pytest.raises(sandbox.SandboxError, match=words):
            find(name)


@needs_gcc
def test_isolate后端_checker_interactor_grader也用完整路径编译(tmp_path, monkeypatch) -> None:
    """四处编译（选手、checker、interactor、grader 与链接）交给 isolate 的都要是完整路径。"""
    fake = tmp_path / "isolate"
    fake.write_text(FAKE_ISOLATE, encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("FAKE_ISOLATE_ROOT", str(tmp_path / "boxes"))
    programs = []
    original = sandbox.IsolateSandbox._command

    def spy(self, argv, *args):
        command = original(self, argv, *args)
        if argv[0] in ("g++", "gcc"):
            programs.append(command[command.index("--") + 1])
        return command

    monkeypatch.setattr(sandbox.IsolateSandbox, "_command", spy)
    checker = '#include "testlib.h"\nint main(int c,char**v){registerTestlibCmd(c,v);ouf.readInt();quitf(_ok,"ok");}\n'
    interactor = ('#include "testlib.h"\n#include <iostream>\nint main(int c,char**v){registerInteraction(c,v);'
                  'int a=inf.readInt(),b=inf.readInt();std::cout<<a<<" "<<b<<std::endl;ouf.readInt();quitf(_ok,"ok");}\n')
    grader = '#include <cstdio>\nint add(int,int);int main(){int a,b;scanf("%d%d",&a,&b);printf("%d\\n",add(a,b));}\n'
    for kind, extra, code, builds in (
        ("traditional", {"checker.cpp": checker}, AB, 2),
        ("interactive", {"interactor.cpp": interactor}, AB, 2),
        ("grader", {"grader.cpp": grader}, "int add(int a,int b){return a+b;}\n", 3),
    ):
        del programs[:]
        source = tmp_path / "ab.cpp"
        source.write_text(code, encoding="utf-8")
        outcome = runner.judge(source, "ab.cpp", ab_data(tmp_path, extra),
                               runner.ProblemConfig(ident="ab", problem_type=kind),
                               lambda: sandbox.IsolateSandbox(box_id=3, binary=str(fake)))
        assert outcome.status == "AC", (kind, outcome.compile_message, outcome.cases)
        assert len(programs) == builds and all(os.path.isabs(item) for item in programs), (kind, programs)


def test_isolate_meta解析() -> None:
    box = sandbox.IsolateSandbox.__new__(sandbox.IsolateSandbox)
    limits = sandbox.Limits(cpu_seconds=1, wall_seconds=3, memory_bytes=64 << 20)
    meta = sandbox.parse_isolate_meta("time:1.2\ntime-wall:1.3\nmax-rss:1000\nstatus:TO\n")
    assert box._result_from_meta(meta, limits).status == "TLE"
    assert box._result_from_meta({"status": "XX", "message": "x"}, limits).status == "SE"
    assert box._result_from_meta({"cg-oom-killed": "1", "status": "SG", "exitsig": "9"}, limits).status == "MLE"
    assert box._result_from_meta({"status": "SG", "exitsig": "25"}, limits).status == "OLE"
    # 输出超限先于超时；忽略信号的程序看文件大小，自己正常跑完的不算
    late = {"status": "SG", "exitsig": "25", "time": "1.2"}
    assert box._result_from_meta(late, limits).status == "OLE"
    assert box._result_from_meta({"status": "TO", "killed": "1", "time": "1.2"}, limits, True).status == "OLE"
    assert box._result_from_meta({"status": "RE", "exitcode": "1"}, limits, True).status == "OLE"
    assert box._result_from_meta({"exitcode": "0"}, limits, True).status == "OK"
    # 内存申请失败要有证据：只说"接近限制"的崩溃还是 RE
    crash = {"status": "SG", "exitsig": "6", "max-rss": str(63 << 10)}
    assert box._result_from_meta(crash, limits).status == "RE"
    found = box._result_from_meta(crash, limits, False, sandbox.BAD_ALLOC + b"\n  what():  std::bad_alloc\n")
    assert (found.status, found.message) == ("MLE", "内存分配失败（std::bad_alloc）")


LIMIT_CASES = [
    ("单次大申请", "std::vector<int>v(1<<28);printf(\"%d\",v[5]);", "MLE"),
    ("vector翻倍", "std::vector<long long>v;for(long long i=0;;i++)v.push_back(i);", "MLE"),
    ("用满后崩溃", "size_t n=60u<<20;char*p=(char*)malloc(n);memset(p,1,n);abort();", "RE"),
    ("一直输出", "for(;;)puts(\"0123456789012345678901234567890123456789\");", "OLE"),
    ("超时后输出", "while(clock()<CLOCKS_PER_SEC*35/100);for(;;)puts(\"0123456789012345678901234567890123456789\");", "OLE"),
    ("忽略信号", "signal(SIGXFSZ,SIG_IGN);for(;;)puts(\"0123456789012345678901234567890123456789\");", "OLE"),
    ("大量调试输出", "std::string s(1<<20,'x');for(int i=0;i<80;i++)fwrite(s.data(),1,s.size(),stderr);"
                     "int a,b;scanf(\"%d%d\",&a,&b);printf(\"%d\\n\",a+b);", "AC"),
    ("调试输出后申请失败", "std::string s(1<<20,'x');for(int i=0;i<80;i++)fwrite(s.data(),1,s.size(),stderr);"
                           "std::vector<int>v(1<<28);printf(\"%d\",v[5]);", "MLE"),
]


def limit_program(body: str) -> str:
    return ("#include <cstdio>\n#include <cstdlib>\n#include <cstring>\n#include <csignal>\n#include <ctime>\n"
            "#include <string>\n#include <vector>\nint main(){%s}\n" % body)


@needs_gcc
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="rlimit 后端")
@pytest.mark.parametrize("body, expected", [item[1:] for item in LIMIT_CASES], ids=[item[0] for item in LIMIT_CASES])
def test_输出超限与内存申请失败(tmp_path, body, expected) -> None:
    """调试输出 80 MB，超过 1 MB 的输出上限也不算：标准错误走管道，不受文件大小限制。"""
    outcome = judge(tmp_path, limit_program(body), ab_data(tmp_path), time_limit_ms=300,
                    memory_limit_mb=64, output_limit_mb=1, compile_flags="-O0")
    assert {case.status for case in outcome.cases} == {expected}, outcome.cases


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="rlimit 后端")
def test_python输出超限() -> None:
    # 不放在 tmp_path 下：它的上级目录 nobody 进不去，Python 找不到脚本
    box = sandbox.RlimitSandbox(run_as="nobody" if os.geteuid() == 0 else None)
    try:
        box.put("a.py", b"while True: print('0123456789' * 1000)\n")
        limits = sandbox.Limits(2.0, 5.0, 256 << 20, 1 << 20)
        assert box.run(["python3", "a.py"], limits, stdout="out.txt").status == "OLE"
        # 输入比输出上限大不算；标准错误写满也不算输出
        box.put("in.txt", b"x" * (2 << 20))
        box.put("b.py", b"import sys\nsys.stderr.write('x' * (2 << 20))\n")
        assert box.run(["python3", "b.py"], limits, stdin="in.txt", stdout="out.txt", stderr="err.txt").status != "OLE"
    finally:
        box.close()


@needs_gcc
def test_checker报告自身失败不能当成选手错(tmp_path) -> None:
    """testlib 的退出码 3（FAIL）是 checker / 答案文件坏了：交给评测机记 SE，不判 WA。"""
    data = ab_data(tmp_path, {"checker.cpp": "int main(){return 3;}"})
    with pytest.raises(sandbox.SandboxError, match="退出码 3"):
        judge(tmp_path, AB, data)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 符号链接")
def test_工作目录里的符号链接不会被跟着写(tmp_path) -> None:
    """选手程序把 prog / out.txt 换成指向别处的链接：评测机放文件、读输出都不能跟过去。"""
    box = factory(tmp_path)()
    try:
        victim = tmp_path / "victim"
        victim.write_bytes(b"keep")
        os.symlink(str(victim), str(box.workdir / "prog"))
        box.put("prog", b"new", 0o755)
        assert victim.read_bytes() == b"keep"
        assert not (box.workdir / "prog").is_symlink() and (box.workdir / "prog").read_bytes() == b"new"
        os.symlink(str(victim), str(box.workdir / "out.txt"))
        assert runner._read(box, "out.txt") is None
        os.mkfifo(str(box.workdir / "fifo"))
        assert runner._read(box, "fifo") is None  # 不会卡住
    finally:
        box.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc")
def test_逃出进程组的子进程按账号与启动时刻清掉(tmp_path) -> None:
    import subprocess
    import time as _time

    old = subprocess.Popen(["sleep", "30"], start_new_session=True)
    young = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        # 伪造 /proc：只放这两个进程，启动时刻一早一晚
        for proc, start in ((old, 100), (young, 1000)):
            entry = tmp_path / str(proc.pid)
            entry.mkdir()
            (entry / "stat").write_text("%d (sleep) S %s %d\n" % (proc.pid, " ".join(["0"] * 18), start))
        assert sandbox.kill_processes_since(os.getuid(), 500, proc_root=str(tmp_path)) == 1
        young.wait(timeout=5)
        _time.sleep(0.1)
        assert old.poll() is None
    finally:
        for proc in (old, young):
            proc.kill()
            proc.wait()


# ---------------------------------------------------- 子任务依赖与计分方式 ---- #


def _rules(subtasks: list, statuses: dict) -> list:
    """用给定的各点结果直接算分：``statuses`` 是 测试点 → 得分比例（0 = WA，1 = AC，其余 PA）。"""
    cases = [testdata.Case(name=name, input="", answer=None) for name in statuses]
    subs = testdata._parse_subtasks(cases, {"subtasks": subtasks})
    results = []
    for name, ratio in statuses.items():
        status = "AC" if ratio == 1 else "WA" if ratio == 0 else "PA"
        results.append(runner.CaseResult(name, status, 0, 0, 0, ratio=ratio))
    outcome = runner._score(testdata.Testdata(cases=cases, subtasks=subs), results, True, [])
    assert outcome.score == sum(item["score"] for item in outcome.subtasks)
    return outcome.subtasks


@pytest.mark.parametrize("scoring, expected", [("min", 0), ("max", 90), ("sum", 45)])
def test_子任务计分方式(scoring, expected) -> None:
    (result,) = _rules([{"score": 90, "cases": ["1", "2", "3"], "scoring": scoring}], {"1": 1, "2": 0.5, "3": 0})
    assert result["score"] == expected and result.get("scoring", "min") == scoring


def test_三个点平均都满分时不因浮点少一分() -> None:
    (result,) = _rules([{"score": 100, "cases": ["1", "2", "3"], "scoring": "sum"}], {"1": 1, "2": 1, "3": 1})
    assert result["score"] == 100


def test_依赖没得满就记0分_并沿依赖传下去() -> None:
    # 3 依赖 2、2 依赖 1：1 只得一半时后面全 0；写在前面的子任务也可以依赖后面的
    chain = [{"score": 20, "cases": ["1"]}, {"score": 30, "cases": ["2"], "depends": [1]},
             {"score": 50, "cases": ["3"], "depends": [2, 2]}]
    half = _rules(chain, {"1": 0.5, "2": 1, "3": 1})
    assert [item["score"] for item in half] == [10, 0, 0] and half[2]["blocked"] and half[2]["depends"] == [2]
    assert [item["score"] for item in _rules(chain, {"1": 1, "2": 1, "3": 1})] == [20, 30, 50]
    later = [{"score": 40, "cases": ["1"], "depends": [2]}, {"score": 0, "cases": ["2"]}]
    assert [item["score"] for item in _rules(later, {"1": 1, "2": 1})] == [40, 0]
    assert [item["score"] for item in _rules(later, {"1": 1, "2": 0})] == [0, 0]


@pytest.mark.parametrize("extra, message", [
    ({"depends": [1]}, "是它自己"),
    ({"depends": [3]}, "不存在"),
    ({"depends": [0]}, "不存在"),
    ({"depends": ["2"]}, "序号数组"),
    ({"depends": [True]}, "序号数组"),
    ({"depends": [2]}, "成环"),
    ({"scoring": "avg"}, "scoring"),
])
def test_子任务规则写错当场报出来(extra, message) -> None:
    subtasks = [dict({"score": 1, "cases": ["1"]}, **extra), {"score": 1, "cases": ["2"], "depends": [1]}]
    with pytest.raises(testdata.TestdataError, match=message):
        _rules(subtasks, {"1": 1, "2": 1})


def test_不写新键时摘要与结果都和以前一样(tmp_path) -> None:
    (result,) = _rules([{"score": 5, "cases": ["1"]}], {"1": 1})
    assert result == {"index": 1, "score": 5, "max_score": 5, "cases": ["1"]}
    with zipfile.ZipFile(str(ab_data(tmp_path))) as archive:
        assert "subtask_rules" not in testdata.parse_testdata(archive).summary()


@needs_gcc
def test_isolate后端_选手往stderr写很多不进评测机内存(tmp_path, monkeypatch) -> None:
    """没给 ``--stderr`` 时程序直接继承：写几百 MB、不是 UTF-8 都不能影响评测机。"""
    import resource

    fake = tmp_path / "isolate"
    fake.write_text(FAKE_ISOLATE, encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("FAKE_ISOLATE_ROOT", str(tmp_path / "boxes"))
    source = tmp_path / "ab.cpp"
    source.write_text(
        '#include <cstdio>\n#include <cstring>\nstatic char s[1<<20];\nint main(){int a,b;scanf("%d%d",&a,&b);'
        'memset(s,0xff,sizeof s);for(int i=0;i<300;i++)fwrite(s,1,sizeof s,stderr);printf("%d\\n",a+b);}\n',
        encoding="utf-8")
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    outcome = runner.judge(source, "ab.cpp", ab_data(tmp_path), runner.ProblemConfig(ident="ab", time_limit_ms=5000),
                           lambda: sandbox.IsolateSandbox(box_id=3, binary=str(fake)))
    assert outcome.status == "AC", (outcome.compile_message, outcome.cases)
    assert resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before < 100 * 1024


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 脚本")
def test_isolate后端_没写meta时带上它自己的报错(tmp_path) -> None:
    fake = tmp_path / "isolate"
    fake.write_text('#!/bin/sh\ncase "$*" in *--init*) mkdir -p "$0.d/box"; echo "$0.d";; '
                    '*--run*) echo "Cannot run proxy" >&2; exit 2;; esac\n', encoding="utf-8")
    fake.chmod(0o755)
    box = sandbox.IsolateSandbox(box_id=3, binary=str(fake))
    try:
        with pytest.raises(sandbox.SandboxError, match="Cannot run proxy"):
            box.run(["/bin/true"], sandbox.Limits(cpu_seconds=1, wall_seconds=1, memory_bytes=1 << 20))
    finally:
        box.close()
