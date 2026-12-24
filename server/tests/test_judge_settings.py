"""按题可调的语言设置（docs/design/10-builtin-judge.md §12.21）：时限倍数、C++ 标准、优化级别。"""

from __future__ import annotations

import json
import shutil
import sys

import pytest

from syncoj_server.judging import runner, worker
from syncoj_server.models import Problem
from syncoj_server.services import builtin_judge, time_factors
from test_builtin_judge import AB, problem, set_builtin, submit, upload, worker_token  # noqa: F401
from test_judge_languages import PY, set_patterns
from test_judging_runner import ab_data, factory
from test_problem_types_api import poll, queue

needs_gcc = pytest.mark.skipif(shutil.which("g++") is None or not sys.platform.startswith("linux"),
                               reason="需要 Linux + g++")
ALL = worker.features_for("rlimit", ("python", "java", "kotlin"))


# ---------------------------------------------------------------- 时限倍数 ---- #


def test_默认倍数_单独改_不传不动_越界拒收(client, admin_headers, problem) -> None:
    default = {"python": 2.0, "java": 2.0, "kotlin": 2.0}
    assert set_builtin(client, admin_headers, problem).json()["time_factors"] == default
    changed = set_builtin(client, admin_headers, problem, time_factors={"python": 3.5}).json()["time_factors"]
    assert changed == {**default, "python": 3.5}
    assert set_builtin(client, admin_headers, problem).json()["time_factors"] == changed
    for bad in (0.5, 11, "x"):
        assert set_builtin(client, admin_headers, problem, time_factors={"java": bad}).status_code == 422
    assert set_builtin(client, admin_headers, problem, time_factors=default).json()["time_factors"] == default
    with client.app.state.ctx.db.session() as session:
        assert session.get(Problem, problem["id"]).time_factors is None  # 全是默认就不存


def test_派任务时按语言乘好时限(client, admin_headers, contest, problem, enrolled, worker_token) -> None:
    set_patterns(client, admin_headers, problem, "{ident}/{ident}.cpp", "{ident}/{ident}.py")
    set_builtin(client, admin_headers, problem, time_limit_ms=1500)
    upload(client, admin_headers, problem)
    submit(client, enrolled, {"ab/ab.py": PY.encode()})
    queue(client, admin_headers, contest)
    assert poll(client, worker_token, ALL)["problem"]["time_limit_ms"] == 3000


def test_cpp的时限不乘(client, admin_headers, contest, problem, enrolled, worker_token) -> None:
    set_builtin(client, admin_headers, problem, time_limit_ms=1500, time_factors={"python": 10})
    upload(client, admin_headers, problem)
    submit(client, enrolled, {"ab/ab.cpp": AB})
    queue(client, admin_headers, contest)
    assert poll(client, worker_token, ALL)["problem"]["time_limit_ms"] == 1500


def test_改倍数只让那种语言的旧结果不再复用(client, admin_headers, problem) -> None:
    def keys() -> dict:
        with client.app.state.ctx.db.session() as session:
            row = session.get(Problem, problem["id"])
            return {name: builtin_judge.judge_key(row, "0" * 64, name) for name in ("a.cpp", "a.c", "a.py", "a.java")}

    set_builtin(client, admin_headers, problem)
    before = keys()
    set_builtin(client, admin_headers, problem, time_factors={"python": 3})
    after = keys()
    assert [name for name in before if before[name] != after[name]] == ["a.py"]
    # C++ 标准、优化级别在编译参数里，改了就全部重评
    seen = [before["a.cpp"]]
    for flags in ("-std=c++17", "-std=c++17 -O3", "-O0"):
        set_builtin(client, admin_headers, problem, compile_flags=flags, time_factors={"python": 2})
        seen.append(keys()["a.cpp"])
    assert len(set(seen)) == 4


def test_库里或包里的倍数写坏了按默认() -> None:
    for raw in (None, "", "{", "[]", '{"python": "x", "pascal": 3}', '{"java": NaN}'):
        assert time_factors.load(raw) == time_factors.DEFAULT_TIME_FACTORS, raw
    assert time_factors.clean({"python": 99, "java": 1}) == ({"python": 10.0, "java": 1.0}, True)
    assert time_factors.clean({"kotlin": 3}) == ({"kotlin": 3.0}, False)
    assert time_factors.limit_for(1000, '{"python": 2.5}', "x/a.PY") == 2500


def test_提交答案题不存倍数(client, admin_headers, problem) -> None:
    set_builtin(client, admin_headers, problem, time_factors={"python": 3})
    set_builtin(client, admin_headers, problem, problem_type="answer_only", time_factors={"python": 3})
    with client.app.state.ctx.db.session() as session:
        assert session.get(Problem, problem["id"]).time_factors is None


def test_原生格式带上改过的倍数_往返不丢(client, admin_headers, contest, problem) -> None:
    from test_problem_io_types import ADMIN, _zip, accept_all, apply, export_zip, make_contest, preview

    export = "%s/contests/%d/judge-export?format=syncoj" % (ADMIN, contest["id"])
    set_builtin(client, admin_headers, problem)
    upload(client, admin_headers, problem)
    assert "time_factors" not in json.loads(export_zip(client, export, admin_headers).read("syncoj-problems.json"))["problems"][0]
    set_builtin(client, admin_headers, problem, time_factors={"python": 4})
    archive = export_zip(client, export, admin_headers)
    manifest = json.loads(archive.read("syncoj-problems.json"))
    assert manifest["problems"][0]["time_factors"] == {"python": 4.0}

    def load(slug, factors):
        manifest["problems"][0]["time_factors"] = factors
        files = {name: archive.read(name) for name in archive.namelist()}
        files["syncoj-problems.json"] = json.dumps(manifest)
        target = make_contest(client, admin_headers, slug)
        body = preview(client, target, admin_headers, _zip(files)).json()
        apply(client, target, admin_headers, body["token"], accept_all(body))
        [row] = client.get("%s/contests/%d/problems" % (ADMIN, target["id"]), headers=admin_headers).json()["items"]
        return row["time_factors"]["python"], [item["code"] for item in body["problems"][0]["warnings"]]

    assert load("same", {"python": 4}) == (4, [])
    assert load("clamped", {"python": 40, "pascal": 2}) == (10, ["time_factors_adjusted"])


# ---------------------------------------------------------------- 标准与优化级别 ---- #


def judge(tmp_path, code: str, name: str, flags: str) -> runner.JudgeOutcome:
    source = tmp_path / name
    source.write_text(code, encoding="utf-8")
    return runner.judge(source, name, ab_data(tmp_path), runner.ProblemConfig(ident="ab", compile_flags=flags),
                        factory(tmp_path))


@needs_gcc
def test_标准与优化级别真的生效(tmp_path) -> None:
    code = ("#include <cstdio>\n#if __cplusplus != %s || defined(__OPTIMIZE__) != %d\n#error 不对\n#endif\n"
            "int main(){int a,b;scanf(\"%%d%%d\",&a,&b);printf(\"%%d\",a+b);}\n")
    for flags, version, optimized in (("", "201402L", 1), ("-std=c++17 -O3", "201703L", 1), ("-O0", "201402L", 0)):
        outcome = judge(tmp_path, code % (version, optimized), "ab.cpp", flags)
        assert outcome.status == "AC", (flags, outcome.compile_message)


@needs_gcc
def test_cpp标准不影响C代码_反过来也是(tmp_path) -> None:
    c = ("#include <stdio.h>\n#if __STDC_VERSION__ != %s\n#error no\n#endif\n"
         "int main(){int a,b;scanf(\"%%d%%d\",&a,&b);printf(\"%%d\",a+b);return 0;}\n")
    for flags, version in (("-std=c++17 -O3", "199901L"), ("-std=gnu++17 -std=c11", "201112L")):
        outcome = judge(tmp_path, c % version, "ab.c", flags)
        assert outcome.status == "AC" and "-std" not in outcome.compile_message, (flags, outcome.compile_message)
    outcome = judge(tmp_path, AB.decode(), "ab.cpp", "-std=c11 -std=c++17")
    assert outcome.status == "AC" and "-std" not in outcome.compile_message, outcome.compile_message
