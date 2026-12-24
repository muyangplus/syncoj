"""评测机重复用编译产物（docs/design/10-builtin-judge.md §12.20）：checker、C++ 预编译头、JVM 类归档。

要守住的是「快了但判分不变」：用不用缓存，产物、结论与给选手看的信息都一样。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from syncoj_server.judging import runner, sandbox, worker
from syncoj_server.judging.buildcache import BuildCache, fingerprint
from test_judging_runner import AB, ab_data, factory

LINUX = sys.platform.startswith("linux")
needs_gcc = pytest.mark.skipif(not LINUX or not shutil.which("g++"), reason="需要 Linux + g++")
needs_java = pytest.mark.skipif(not LINUX or not shutil.which("javac"), reason="需要 JDK")
needs_kotlin = pytest.mark.skipif(not LINUX or not shutil.which("javac") or not shutil.which("kotlinc"),
                                  reason="需要 JDK 与 kotlinc")

BITS = "#include <bits/stdc++.h>\n"


@pytest.fixture()
def tmp_path():
    """pytest 的临时目录上级是 0700，运行账号（nobody）进不去，JVM 会起不来。"""
    path = Path(tempfile.mkdtemp(prefix="syncoj-build-"))
    os.chmod(str(path), 0o755)
    yield path
    shutil.rmtree(str(path), ignore_errors=True)


@pytest.fixture()
def commands(monkeypatch) -> list:
    """记下每次在沙箱里跑的命令。"""
    seen: list = []
    run = sandbox.RlimitSandbox.run

    def spy(self, argv, *args, **kwargs):
        seen.append(list(argv))
        return run(self, argv, *args, **kwargs)

    monkeypatch.setattr(sandbox.RlimitSandbox, "run", spy)
    return seen


def judge(tmp_path: Path, code: str, builds, name: str = "ab.cpp", extra: dict = None, **config):
    source = tmp_path / name
    source.write_text(code, encoding="utf-8")
    return runner.judge(source, name, ab_data(tmp_path, extra), runner.ProblemConfig(ident="ab", **config),
                        factory(tmp_path), builds=builds)


# ---------------------------------------------------------------- 缓存本身 ---- #


def test_同一份只做一次_用不了的也记住_出错的不记(tmp_path) -> None:
    cache = BuildCache(tmp_path / "builds")
    made = []

    def make(result):
        def run():
            made.append(result)
            if isinstance(result, Exception):
                raise result
            return result
        return run

    assert [cache.read("a", make(b"1")) for _ in range(3)] == [b"1"] * 3
    assert [cache.read("b", make(None)) for _ in range(3)] == [None] * 3
    assert made == [b"1", None]
    for _ in range(2):
        with pytest.raises(ValueError):
            cache.read("c", make(ValueError("坏了")))
    assert len(made) == 4
    (tmp_path / "builds" / "a").unlink()  # 被人删了：重做，不报错
    assert cache.read("a", make(b"1")) == b"1" and len(made) == 5


def test_并发要同一份只做一次_不同的互不等(tmp_path) -> None:
    cache = BuildCache(tmp_path / "builds")
    made, results = [], []
    both = threading.Barrier(2, timeout=10)

    def slow():
        made.append(1)
        time.sleep(0.05)
        return b"x"

    threads = [threading.Thread(target=lambda: results.append(cache.read("same", slow))) for _ in range(4)]
    # 两份不同的产物要能同时做：有一把全局锁的话，栅栏等不齐会超时
    threads += [threading.Thread(target=lambda key=key: cache.read(key, lambda: b"%d" % both.wait()))
                for key in ("p", "q")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert made == [1] and results == [b"x"] * 4 and not both.broken


def test_超过上限先删最久没用的_启动时清空(tmp_path) -> None:
    cache = BuildCache(tmp_path / "builds", max_bytes=25)
    for key in ("a", "b"):
        cache.read(key, lambda: b"0" * 10)
    cache.read("a", lambda: b"")  # 刚用过 a
    cache.read("c", lambda: b"0" * 10)
    assert sorted(path.name for path in (tmp_path / "builds").iterdir()) == ["a", "c"]
    BuildCache(tmp_path / "builds")
    assert list((tmp_path / "builds").iterdir()) == []


def test_指纹不会因为拼接而相撞() -> None:
    assert fingerprint("ab", "c") != fingerprint("a", "bc")
    assert fingerprint(["a", "b"], "c") != fingerprint(["a"], "b", "c")
    assert fingerprint("a", b"b") == fingerprint("a", b"b")


# ---------------------------------------------------------------- checker ---- #

CHECKER = ("#include <cstdio>\nint main(int c,char**v){FILE*o=fopen(v[2],\"r\"),*a=fopen(v[3],\"r\");"
           "long long x,y;return !(fscanf(o,\"%lld\",&x)==1&&fscanf(a,\"%lld\",&y)==1&&x==y);}\n")


@needs_gcc
def test_checker只编一次_换了内容重编(tmp_path, commands) -> None:
    builds = BuildCache(tmp_path / "builds")

    def compiled() -> int:
        return sum(1 for argv in commands if "-std=gnu++17" in argv)

    assert judge(tmp_path, AB, builds, extra={"checker.cpp": CHECKER}).status == "AC"
    assert judge(tmp_path, AB.replace("a+b", "a-b"), builds, extra={"checker.cpp": CHECKER}).status != "AC"
    assert compiled() == 1
    reject = CHECKER.replace("return !(", "return 1|(")
    assert judge(tmp_path, AB, builds, extra={"checker.cpp": reject}).status == "WA"
    assert compiled() == 2
    judge(tmp_path, AB, builds, extra={"checker.cpp": CHECKER, "testlib.h": "// 换了头文件\n",
                                       "config.json": '{"testlib": "bundled"}'})
    assert compiled() == 3


@needs_gcc
def test_checker编译失败每次都报_不留在缓存里(tmp_path) -> None:
    builds = BuildCache(tmp_path / "builds")
    for _ in range(2):
        with pytest.raises(sandbox.SandboxError, match="checker 编译失败"):
            judge(tmp_path, AB, builds, extra={"checker.cpp": "int main({"})


# ---------------------------------------------------------------- C++ 预编译头 ---- #


@pytest.mark.parametrize("code, usable", [
    (BITS + "int main(){}", True),
    ("\n// 题解\n/* 作者 */\n#include<bits/stdc++.h>\r\nint main(){}", True),
    ("#include <bits/stdc++.h> // 万能头\n", True),
    ("#pragma GCC optimize(\"O3\")\n" + BITS, False),
    ("#define int long long\n" + BITS, False),
    ("#include <cstdio>\n" + BITS, False),
    ("/* " + BITS + "*/ int main(){}", False),
    ("#include <cstdio>\n", False),
])
def test_只有开头就是万能头的源码才用预编译头(code, usable) -> None:
    assert bool(runner._STARTS_WITH_BITS.match(code.encode("utf-8"))) is usable


def test_认开头的正则不会被构造的源码拖慢() -> None:
    started = time.monotonic()
    for code in (b"/*" + b"*" * 100000, b"//\n" * 40000, b" " * 100000, b"/**/" * 30000):
        assert not runner._STARTS_WITH_BITS.match(code)
    assert time.monotonic() - started < 2


@needs_gcc
def test_用不用预编译头_程序与编译信息都一样(tmp_path) -> None:
    builds = BuildCache(tmp_path / "builds")
    good = BITS + ("using namespace std;\nint main(){int a,b;cin>>a>>b;vector<int> v{a,b};map<string,int> m;"
                   "sort(v.begin(),v.end());m[to_string(a)]=a+b;cout<<m.begin()->second<<endl;}\n")
    source = tmp_path / "main.cpp"

    def compile_(code, cache, flags=None):
        source.write_text(code, encoding="utf-8")
        box = factory(tmp_path)()
        try:
            return runner._compile(box, source, ".cpp", runner.ProblemConfig(ident="ab", compile_flags=flags), cache)
        finally:
            box.close()

    for flags in (None, "-std=c++17 -O3"):
        plain, cached = compile_(good, None, flags), compile_(good, builds, flags)
        assert plain.data == cached.data and plain.message == cached.message
    assert [size for size in builds._entries.values() if size] and len(builds._entries) == 2  # 每组参数各一份
    bad = BITS + "int main(){return 没有;}\n"
    assert compile_(bad, None) == compile_(bad, builds)
    assert judge(tmp_path, good, builds).status == "AC"


@needs_gcc
def test_预编译头做不出来就照常编译(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(runner, "PCH_LIMITS", sandbox.Limits(10, 10, 1 << 30, output_bytes=1 << 20, processes=None))
    builds = BuildCache(tmp_path / "builds")
    code = BITS + "int main(){int a,b;std::cin>>a>>b;std::cout<<a+b;}\n"
    assert judge(tmp_path, code, builds).status == "AC"
    assert list(builds._entries.values()) == [None]


# ---------------------------------------------------------------- JVM 类归档 ---- #

JAVA = "public class Main { public static void main(String[] args) { %s } }\n"
JAVA_AB = "var in = new java.util.Scanner(System.in); System.out.println(in.nextLong() + in.nextLong());"
KOTLIN_AB = "fun main() { val (a, b) = readLine()!!.split(\" \").map { it.toLong() }; println(a + b) }\n"


def check_archive(tmp_path, commands, name, good, bad) -> None:
    builds = BuildCache(tmp_path / "builds")
    plain = judge(tmp_path, bad, None, name=name)
    # 编译器的警告随 JDK、Kotlin 版本不同，不能要求为空：与不用归档时的比
    expected = judge(tmp_path, good, None, name=name)
    assert expected.status == "AC"
    del commands[:]
    for _ in range(2):
        outcome = judge(tmp_path, good, builds, name=name)
        assert (outcome.status, outcome.compile_message) == ("AC", expected.compile_message)
    assert sum(1 for argv in commands if any("ArchiveClassesAtExit" in item for item in argv)) == 1
    [made] = builds._entries.values()  # JDK 13 之前做不出归档，照常编译
    assert sum(1 for argv in commands if any("SharedArchiveFile" in item for item in argv)) == (2 if made else 0)
    cached = judge(tmp_path, bad, builds, name=name)
    assert plain.status == cached.status == "CE" and plain.compile_message == cached.compile_message
    # 归档坏了（或 JDK 换了）只是不加速，JVM 的警告也不会混进编译信息
    for path in (tmp_path / "builds").iterdir():
        path.write_bytes(b"\0" * 4096)
    outcome = judge(tmp_path, good, builds, name=name)
    assert (outcome.status, outcome.compile_message) == ("AC", expected.compile_message)


@needs_java
def test_java编译器的类归档(tmp_path, commands) -> None:
    check_archive(tmp_path, commands, "ab.java", JAVA % JAVA_AB, JAVA % "int x = \"\";")


@needs_kotlin
def test_kotlin编译器的类归档(tmp_path, commands) -> None:
    check_archive(tmp_path, commands, "ab.kt", KOTLIN_AB, "fun main() { val x: Int = \"\" }\n")


# ---------------------------------------------------------------- 评测机 ---- #


class FakeTransport:
    """两个任务，第二个之后没有了；记下每次领任务的时刻。"""

    def __init__(self, tasks: int) -> None:
        self.left = tasks
        self.judge = None

    def request(self, method, path, body=None):
        if path.endswith("/poll"):
            task = None
            if body["want"] and self.left:
                self.left -= 1
                task = {"id": 10 - self.left, "player_no": "S1", "problem": {"ident": "ab"}}
            elif body["want"]:
                self.judge.stop()
            return 200, json.dumps({"task": task, "command": "run"}).encode()
        return 200, b"{}"


def test_评完马上领下一个_不等轮询间隔(tmp_path, monkeypatch) -> None:
    transport = FakeTransport(tasks=5)
    judge_ = worker.Worker(transport, None, tmp_path / "cache", poll_seconds=30)
    transport.judge = judge_
    monkeypatch.setattr(judge_, "_run_task", lambda task, slot: None)
    # 把「已叫醒主循环、线程还没退」这一步拉长，复现白等一个间隔的情形
    wake = judge_._wake.set

    def slow_exit():
        wake()
        time.sleep(0.05)

    monkeypatch.setattr(judge_._wake, "set", slow_exit)
    started = time.monotonic()
    assert judge_.run_forever() == 0
    assert time.monotonic() - started < 5 and transport.left == 0


def test_数据包没变就不重算摘要_变了重新下载(tmp_path, monkeypatch) -> None:
    content = b"data" * 100
    sha = worker.hashlib.sha256(content).hexdigest()
    downloads, hashed = [], []

    class Transport:
        def download(self, path, target):
            downloads.append(path)
            target.write_bytes(content)
            return 200

    judge_ = worker.Worker(Transport(), None, tmp_path / "cache")
    real = worker._sha256_of
    monkeypatch.setattr(worker, "_sha256_of", lambda path: hashed.append(path) or real(path))
    pack = judge_._testdata(1, sha, 0)
    count = len(hashed)
    assert judge_._testdata(2, sha, 0) == pack and len(hashed) == count and len(downloads) == 1
    pack.write_bytes(b"tampered")
    assert judge_._testdata(3, sha, 0).read_bytes() == content and len(downloads) == 2
