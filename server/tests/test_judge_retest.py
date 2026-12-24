"""略微超时自动重测（docs/design/10-builtin-judge.md §12.23）。"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from syncoj_server.judging import runner, sandbox, worker
from syncoj_server.judging import sandbox_win as sw
from syncoj_server.models import Problem
from syncoj_server.services import builtin_judge
from test_builtin_judge import AB, problem, set_builtin, submit, upload, worker_token  # noqa: F401
from test_judging_runner import AB as AB_CODE, ab_data, factory, judge, make_zip
from test_problem_types_api import poll, queue

needs_gcc = pytest.mark.skipif(shutil.which("g++") is None or sys.platform == "win32", reason="需要 Linux + g++")
OK, TLE = sandbox.OK, sandbox.TLE


@pytest.fixture
def timings(monkeypatch):
    """按脚本改写选手程序每次运行的结果：``(CPU 秒, 是不是自己跑完)``；程序仍真的运行。"""
    script = []
    calls = []
    real = sandbox.RlimitSandbox.run

    def run(self, argv, limits, **kwargs):
        result = real(self, argv, limits, **kwargs)
        if argv[0] == "./prog":
            calls.append(limits)
            if script:
                cpu, finished = script.pop(0)
                result.cpu_seconds, result.finished = cpu, finished
                result.status = TLE if cpu > limits.cpu_seconds or not finished else result.status
        return result

    monkeypatch.setattr(sandbox.RlimitSandbox, "run", run)
    return script, calls


def one_case(tmp_path: Path, code: str = AB_CODE, **config) -> runner.CaseResult:
    data = make_zip(tmp_path / "one.zip", {"1.in": "1 2\n", "1.ans": "3\n"})
    config.setdefault("retest_percent", 10)
    outcome = judge(tmp_path, code, data, **config)
    return outcome.cases[0]


@needs_gcc
def test_略微超时_重测到不超时为止_采用那次(tmp_path, timings) -> None:
    script, calls = timings
    script += [(1.05, True), (1.02, True), (0.98, True)]
    case = one_case(tmp_path)
    assert (case.status, case.score, case.time_ms) == ("AC", 100, 980)
    assert case.to_dict()["retests"] == 2 and case.to_dict()["first_time_ms"] == 1050
    assert len(calls) == 3


@needs_gcc
def test_十次都超时_按第一次的算(tmp_path, timings) -> None:
    script, calls = timings
    script += [(1.05, True)] + [(1.01, True)] * 20
    case = one_case(tmp_path)
    assert (case.status, case.score, case.time_ms, case.extra["retests"]) == ("TLE", 0, 1050, 10)
    assert len(calls) == 11


@needs_gcc
def test_重测没超时但答案错_记答案错(tmp_path, timings) -> None:
    timings[0].extend([(1.05, True), (0.9, True)])
    case = one_case(tmp_path, AB_CODE.replace("a+b", "a-b"))
    assert (case.status, case.extra["retests"]) == ("WA", 1)


@needs_gcc
@pytest.mark.parametrize("first, percent", [
    ((1.2, True), 10),    # 超得多
    ((1.05, False), 10),  # 被杀掉的：可能是死循环
    ((0.1, False), 10),   # 空等到墙钟
    ((1.05, True), 0),    # 关掉了
])
def test_不该重测的只跑一次(tmp_path, timings, first, percent) -> None:
    timings[0].append(first)
    case = one_case(tmp_path, retest_percent=percent)
    assert case.status == "TLE" and "retests" not in case.to_dict()
    assert len(timings[1]) == 1


@needs_gcc
def test_没超时的点不带重测字段(tmp_path, timings) -> None:
    outcome = judge(tmp_path, AB_CODE, ab_data(tmp_path), retest_percent=10)
    assert outcome.status == "AC" and all("retests" not in item for item in outcome.to_result_json()["cases"])
    assert len(timings[1]) == 3


@needs_gcc
def test_交互题也重测(tmp_path, monkeypatch) -> None:
    interactor = ('#include "testlib.h"\n#include <iostream>\nint main(int c,char**v){registerInteraction(c,v);'
                  'int a=inf.readInt(),b=inf.readInt();std::cout<<a<<" "<<b<<std::endl;'
                  'if(ouf.readInt()!=a+b)quitf(_wa,"no");quitf(_ok,"ok");}\n')
    data = make_zip(tmp_path / "i.zip", {"1.in": "1 2\n", "1.ans": "3\n", "interactor.cpp": interactor})
    real, count = runner.interact.run_pair, []

    def run_pair(*args, **kwargs):
        pair = real(*args, **kwargs)
        count.append(1)
        if len(count) == 1:
            pair.user.status, pair.user.cpu_seconds, pair.user.finished = TLE, 1.05, True
        return pair

    monkeypatch.setattr(runner.interact, "run_pair", run_pair)
    outcome = judge(tmp_path, AB_CODE, data, problem_type="interactive", retest_percent=10)
    assert outcome.status == "AC" and outcome.cases[0].extra["retests"] == 1


@needs_gcc
def test_真的超一点点_跑得完也量得出用时(tmp_path) -> None:
    """不改写结果：时限 1.9 秒、程序用 2.05 秒左右，rlimit 不能在 2 秒整就把它杀掉。"""
    code = ("#include <ctime>\n#include <cstdio>\nint main(){int a,b;scanf(\"%d%d\",&a,&b);"
            "while(clock()<2.05*CLOCKS_PER_SEC);printf(\"%d\\n\",a+b);}\n")
    calls = []
    source = tmp_path / "ab.cpp"
    source.write_text(code, encoding="utf-8")
    box = factory(tmp_path)()
    try:
        built = runner._compile(box, source, ".cpp", runner.ProblemConfig(ident="ab"))
        box.put("prog", built.data, 0o755)
        box.put("in", b"1 2\n")
        for percent in (0, 10):
            limits = runner._user_limits(runner.ProblemConfig("ab", time_limit_ms=1900, retest_percent=percent))
            calls.append(box.run(["./prog"], limits, stdin="in"))
    finally:
        box.close()
    assert [item.status for item in calls] == [TLE, TLE]
    assert [item.finished for item in calls] == [False, True]
    assert 1.9 < calls[1].cpu_seconds < 2.4


def test_isolate_区分跑完的超时与被杀的() -> None:
    box = sandbox.IsolateSandbox.__new__(sandbox.IsolateSandbox)
    box._base, box.cgroups = ["isolate"], False
    limits = sandbox.Limits(cpu_seconds=2, wall_seconds=5, memory_bytes=64 << 20, cpu_grace=0.2)
    meta = {"time": "2.100", "time-wall": "2.2", "status": "TO"}
    over = box._result_from_meta(meta, limits)
    assert (over.status, over.finished) == (TLE, True)
    assert not box._result_from_meta({**meta, "killed": "1"}, limits).finished
    # isolate 拿 --extra-time 与总用时比
    assert "--extra-time=2.200" in box._command(["/bin/true"], limits, None, None, None, Path("m"))


def test_windows_时限留出宽限() -> None:
    limits = sandbox.Limits(cpu_seconds=30, wall_seconds=61, memory_bytes=64 << 20, cpu_grace=3)
    assert sw.job_settings(limits)["process_time"] == 33 * 10000000


# ---------------------------------------------------------------- 设置 ---- #


def test_默认开启_可关可改_不传不动(client, admin_headers, problem) -> None:
    def save(**body):
        return set_builtin(client, admin_headers, problem, **body)

    assert save().json()["retest_percent"] == 10
    assert save(retest_percent=0).json()["retest_percent"] == 0
    assert save().json()["retest_percent"] == 0
    for bad in (-1, 51):
        assert save(retest_percent=bad).status_code == 422
    assert save(retest_percent=10).json()["retest_percent"] == 10
    with client.app.state.ctx.db.session() as session:
        assert session.get(Problem, problem["id"]).retest_percent is None


def test_默认值不改变指纹_改了才变(client, admin_headers, problem) -> None:
    set_builtin(client, admin_headers, problem)
    with client.app.state.ctx.db.session() as session:
        row = session.get(Problem, problem["id"])
        default = builtin_judge.judge_key(row, "0" * 64, "a.cpp")
        row.retest_percent = 10
        assert builtin_judge.judge_key(row, "0" * 64, "a.cpp") == default
        row.retest_percent = 0
        assert builtin_judge.judge_key(row, "0" * 64, "a.cpp") != default


def test_派任务时带上幅度(client, admin_headers, contest, problem, enrolled, worker_token) -> None:
    set_builtin(client, admin_headers, problem)
    upload(client, admin_headers, problem)
    submit(client, enrolled, {"ab/ab.cpp": AB})
    queue(client, admin_headers, contest)
    assert poll(client, worker_token, worker.features_for("rlimit"))["problem"]["retest_percent"] == 10


def test_明细里读得出重测次数() -> None:
    from syncoj_server.api.admin_scores import _result_details

    raw = json.dumps({"cases": [{"name": "1", "status": "AC", "retests": 2, "first_time_ms": 1050}, {"name": "2"}]})
    cases = _result_details(raw)["cases"]
    assert [(c["retests"], c["first_time_ms"]) for c in cases] == [(2, 1050), (None, None)]


def test_原生格式往返_写坏的按默认(client, admin_headers, contest, problem) -> None:
    from test_problem_io_types import ADMIN, _zip, accept_all, apply, export_zip, make_contest, preview

    export = "%s/contests/%d/judge-export?format=syncoj" % (ADMIN, contest["id"])
    upload(client, admin_headers, problem)
    set_builtin(client, admin_headers, problem, retest_percent=0)
    archive = export_zip(client, export, admin_headers)
    manifest = json.loads(archive.read("syncoj-problems.json"))
    assert manifest["problems"][0]["retest_percent"] == 0

    def load(slug, value):
        manifest["problems"][0]["retest_percent"] = value
        files = {name: archive.read(name) for name in archive.namelist()}
        files["syncoj-problems.json"] = json.dumps(manifest)
        target = make_contest(client, admin_headers, slug)
        body = preview(client, target, admin_headers, _zip(files)).json()
        apply(client, target, admin_headers, body["token"], accept_all(body))
        [row] = client.get("%s/contests/%d/problems" % (ADMIN, target["id"]), headers=admin_headers).json()["items"]
        return row["retest_percent"], [item["code"] for item in body["problems"][0]["warnings"]]

    assert load("same", 0) == (0, [])
    assert load("bad", 99) == (10, ["retest_percent_ignored"])
