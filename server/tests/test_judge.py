"""成绩解析与回写测试。

成绩算错是教师最不能容忍的故障（比功能缺失严重得多，因为它会直接改变排名）。
所以这里的重点不是"能解析多少格式"，而是**看不懂时必须如实报告**。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from conftest import ADMIN_PASSWORD, ADMIN_USER
from syncoj_server.models import Contest, JudgeRun, Player
from syncoj_server.tasks.judge import scan_all_contests
from syncoj_server.services.judge import (
    ParsedScore,
    parse_json_text,
    parse_keyvalue_text,
    parse_result_file,
    parse_xml_text,
    scan_contest_results,
)


# --------------------------------------------------------------------------- #
# JSON
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text,expected",
    [
        ('{"score": 100}', 100),
        ('{"Score": 100}', 100),
        ('{"SCORE": 100}', 100),
        ('{"total_score": 88}', 88),
        ('{"totalScore": 88}', 88),
        ('{"总分": 77}', 77),
        ('{"得分": 66}', 66),
        ('{"score": "100"}', 100),
        ('{"score": "100/100"}', 100),
        ('{"score": "100分"}', 100),
        ('{"points": 30, "max_score": 50}', 30),
    ],
)
def test_json_direct_score(text: str, expected: int) -> None:
    parsed = parse_json_text(text)
    assert parsed is not None
    assert parsed.score == expected


def test_json_array_of_cases_is_summed() -> None:
    text = json.dumps([{"score": 10}, {"score": 20}, {"score": 30}])
    parsed = parse_json_text(text)
    assert parsed is not None
    assert parsed.score == 60
    assert "3 项" in parsed.detail


def test_json_nested_cases_container_is_summed() -> None:
    text = json.dumps({"cases": [{"score": 10, "max_score": 10}, {"score": 5, "max_score": 10}]})
    parsed = parse_json_text(text)
    assert parsed is not None
    assert parsed.score == 15
    assert parsed.max_score == 20


def test_json_partial_cases_are_refused() -> None:
    """三个测试点里有两个解析不出分数 —— 不能把剩下那个当总分。

    这是最危险的一类错误：静默给出一个偏低的分数，教师会以为是选手挂了测试点。
    """
    text = json.dumps([{"score": 10}, {"verdict": "WA"}, {"score": 30}])
    assert parse_json_text(text) is None


def test_json_without_score_returns_none() -> None:
    for text in ('{"time_limit": 1000}', '{"memory_limit": 256}', "[]", "{}", "42", '"text"'):
        assert parse_json_text(text) is None


def test_json_bool_is_not_a_score() -> None:
    """Python 里 True 是 int 的子类，不显式排除的话会被当成 1 分。"""
    assert parse_json_text('{"score": true}') is None


def test_json_float_non_integer_is_refused() -> None:
    assert parse_json_text('{"score": 88.5}') is None
    assert parse_json_text('{"score": 88.0}').score == 88


def test_json_does_not_blindly_search_nested_dicts() -> None:
    """盲目全树搜索会把评测配置里的数字当成分数。"""
    text = json.dumps({"meta": {"time_limit": 1000}, "config": {"score": 999}})
    # config.score 在已知容器键之外，不该被采纳
    assert parse_json_text(text) is None


def test_worst_status_wins() -> None:
    """["AC","AC","WA"] 的整题状态必须是 WA，否则一个错点被后面的正确掩盖。"""
    text = json.dumps([{"score": 10, "status": "AC"}, {"score": 0, "status": "WA"}])
    parsed = parse_json_text(text)
    assert parsed is not None
    assert parsed.status == "WA"


def test_unknown_status_ranks_as_most_severe() -> None:
    text = json.dumps([{"score": 10, "status": "AC"}, {"score": 0, "status": "奇妙状态"}])
    parsed = parse_json_text(text)
    assert parsed.status == "奇妙状态"


# --------------------------------------------------------------------------- #
# XML
# --------------------------------------------------------------------------- #


def test_xml_single_result() -> None:
    parsed = parse_xml_text('<result score="100" max_score="100" status="AC"/>')
    assert parsed is not None
    assert parsed.score == 100
    assert parsed.max_score == 100
    assert parsed.status == "AC"


def test_xml_multiple_cases_are_summed() -> None:
    parsed = parse_xml_text(
        '<tests><test score="10" status="AC"/><test score="0" status="WA"/></tests>'
    )
    assert parsed is not None
    assert parsed.score == 10
    assert parsed.status == "WA"


def test_总分与得分同时存在时取得分() -> None:
    """``total`` 可能是满分：有明确的得分键时只认得分键，不看谁写在前面。"""
    assert parse_json_text('{"total": 100, "score": 30}').score == 30
    assert parse_json_text('{"score": 30, "total": 100}').score == 30
    assert parse_keyvalue_text("总分: 100\n得分: 70\n").score == 70
    assert parse_xml_text('<result total="100" score="30"/>').score == 30
    # 只有 total 时照旧当得分
    assert parse_json_text('{"total": 80}').score == 80


def test_得分键的值看不懂时不拿总分顶替() -> None:
    assert parse_json_text('{"total": 100, "score": "N/A"}') is None


def test_xml_总分自带明细时不重复加() -> None:
    parsed = parse_xml_text(
        '<result score="80" max_score="100"><case score="50" status="AC"/><case score="30" status="WA"/></result>'
    )
    assert (parsed.score, parsed.max_score, parsed.status) == (80, 100, "WA")

    nested = parse_xml_text(
        '<report><subtask score="40"><case score="20"/><case score="20"/></subtask><subtask score="10"/></report>'
    )
    assert nested.score == 50


def test_xml_并排两种元素都带分数时不猜() -> None:
    assert parse_xml_text('<r><summary score="100"/><case score="50"/><case score="50"/></r>') is None


def test_xml_without_score_returns_none() -> None:
    assert parse_xml_text("<config><time_limit>1000</time_limit></config>") is None


def test_xml_malformed_returns_none() -> None:
    assert parse_xml_text("<result score='100'") is None


# --------------------------------------------------------------------------- #
# key=value 文本
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text,expected",
    [
        ("score = 100\n", 100),
        ("score: 100\n", 100),
        ("Score: 100\nMax Score: 100\n", 100),
        ("总分 = 77\n", 77),
        ("得分: 66\n满分: 100\n", 66),
    ],
)
def test_keyvalue_text(text: str, expected: int) -> None:
    parsed = parse_keyvalue_text(text)
    assert parsed is not None
    assert parsed.score == expected


def test_keyvalue_without_score_returns_none() -> None:
    assert parse_keyvalue_text("time_limit = 1000\nmemory = 256\n") is None
    assert parse_keyvalue_text("这不是键值对格式的文本\n") is None


# --------------------------------------------------------------------------- #
# 文件级解析
# --------------------------------------------------------------------------- #


def test_parse_file_prefers_json(workdir: Path) -> None:
    target = workdir / "result.json"
    target.write_text('{"score": 42}', encoding="utf-8")
    parsed, parser_name, _reason = parse_result_file(target)
    assert parsed is not None and parsed.score == 42
    assert parser_name == "json"


def test_parse_file_strips_bom(workdir: Path) -> None:
    """某些 Windows 工具导出的文件带 BOM，会让 json.loads 直接失败。"""
    target = workdir / "result.json"
    target.write_bytes("\ufeff".encode("utf-8") + b'{"score": 42}')
    parsed, _name, _reason = parse_result_file(target)
    assert parsed is not None and parsed.score == 42


def test_parse_file_handles_gb18030(workdir: Path) -> None:
    target = workdir / "result.txt"
    target.write_bytes("得分: 88\n".encode("gb18030"))
    parsed, _name, _reason = parse_result_file(target)
    assert parsed is not None and parsed.score == 88


def test_parse_file_rejects_binary(workdir: Path) -> None:
    target = workdir / "a.out"
    target.write_bytes(b"\x7fELF\x02\x01\x00\x00\x00")
    parsed, name, reason = parse_result_file(target)
    assert parsed is None
    assert "二进制" in reason


def test_parse_file_rejects_empty(workdir: Path) -> None:
    target = workdir / "empty.txt"
    target.write_bytes(b"")
    parsed, _name, reason = parse_result_file(target)
    assert parsed is None
    assert "空" in reason


def test_parse_file_reports_unrecognised_format(workdir: Path) -> None:
    """看不懂必须说"看不懂"，而不是返回一个 None 让人以为文件不存在。"""
    target = workdir / "weird.dat"
    target.write_text("这是评测器自定义的二进制表格\n没有键值也没有 JSON\n", encoding="utf-8")
    parsed, _name, reason = parse_result_file(target)
    assert parsed is None
    assert "没有解析器认得" in reason


# --------------------------------------------------------------------------- #
# 扫描
# --------------------------------------------------------------------------- #


@pytest.fixture()
def judge_setup(app, client: TestClient, admin_headers: dict, contest: dict, player: dict):
    """准备一个带结果目录的场次。"""
    ctx = app.state.ctx
    root = ctx.settings.judge_result_root / contest["slug"]

    with ctx.db.session() as session:
        db_contest = session.get(Contest, contest["id"])
        db_player = session.get(Player, player["id"])

    return {
        "ctx": ctx,
        "root": root,
        "contest_id": contest["id"],
        "player_no": db_player.player_no,
        "player_id": db_player.id,
        "slug": contest["slug"],
    }


def write_result(setup, player_no: str, problem: str, filename: str, content: str) -> Path:
    target = setup["root"] / player_no / problem / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def do_scan(setup, force: bool = True):
    with setup["ctx"].db.session() as session:
        contest = session.get(Contest, setup["contest_id"])
        return scan_contest_results(session, setup["ctx"].settings, contest, force=force)


def test_scan_creates_judge_run(judge_setup) -> None:
    write_result(judge_setup, judge_setup["player_no"], "p1", "result.json", '{"score": 100, "max_score": 100, "status": "AC"}')
    report = do_scan(judge_setup)

    assert report.parsed == 1
    with judge_setup["ctx"].db.session() as session:
        runs = list(session.execute(select(JudgeRun)).scalars())
    assert len(runs) == 1
    assert runs[0].score == 100
    assert runs[0].status == "AC"
    assert runs[0].parse_status == "ok"
    assert runs[0].problem == "p1"


def test_一个大得离谱的分数不影响其他成绩(judge_setup) -> None:
    write_result(judge_setup, judge_setup["player_no"], "p0", "result.json", '{"score": 9%s}' % ("9" * 30))
    write_result(judge_setup, judge_setup["player_no"], "p1", "result.json", '{"score": 60}')

    report = do_scan(judge_setup)

    assert (report.parsed, report.unparsed) == (1, 1)
    with judge_setup["ctx"].db.session() as session:
        runs = {run.problem: run for run in session.execute(select(JudgeRun)).scalars()}
        assert runs["p1"].score == 60
        assert runs["p0"].score is None and runs["p0"].parse_status == "unparsed"


def test_写到一半的结果在同一秒写完也会重新读(judge_setup) -> None:
    path = write_result(judge_setup, judge_setup["player_no"], "p1", "result.json", '{"score": 1')
    stamp = path.stat().st_mtime
    first = do_scan(judge_setup, force=False)
    assert (first.unparsed, first.unsettled) == (1, 1)

    path.write_text('{"score": 100}', encoding="utf-8")
    os.utime(str(path), (stamp, stamp))  # 整秒（连同小数）都没变
    second = do_scan(judge_setup, force=False)

    assert (second.parsed, second.unchanged) == (1, 0)


def test_已结束的场次里刚写过的结果会再扫一次(judge_setup) -> None:
    ctx = judge_setup["ctx"]
    write_result(judge_setup, judge_setup["player_no"], "p1", "result.json", '{"score": 1')
    ctx.judge_dirty_contests.clear()
    scan_all_contests(ctx)
    assert judge_setup["contest_id"] in ctx.judge_dirty_contests


def test_scan_skips_unchanged_files(judge_setup) -> None:
    path = write_result(judge_setup, judge_setup["player_no"], "p1", "result.json", '{"score": 100}')
    os.utime(str(path), (path.stat().st_mtime - 60,) * 2)  # 早就写完了，不是"刚写过"
    do_scan(judge_setup)
    report = do_scan(judge_setup, force=False)

    assert report.unchanged == 1
    assert report.parsed == 0


def test_force_scan_reparses(judge_setup) -> None:
    write_result(judge_setup, judge_setup["player_no"], "p1", "result.json", '{"score": 100}')
    do_scan(judge_setup, force=False)
    report = do_scan(judge_setup, force=True)
    assert report.parsed == 1


def test_scan_picks_up_changed_score(judge_setup) -> None:
    path = write_result(judge_setup, judge_setup["player_no"], "p1", "result.json", '{"score": 40}')
    do_scan(judge_setup)
    path.write_text('{"score": 100}', encoding="utf-8")
    do_scan(judge_setup)

    with judge_setup["ctx"].db.session() as session:
        run = session.execute(select(JudgeRun)).scalar_one()
    assert run.score == 100


def test_unparsed_file_preserves_previous_score(judge_setup) -> None:
    """评测器重新导出一个看不懂的文件，不该把已有成绩抹掉。"""
    path = write_result(judge_setup, judge_setup["player_no"], "p1", "result.json", '{"score": 100}')
    do_scan(judge_setup)

    path.write_text("这是损坏的内容 {", encoding="utf-8")
    report = do_scan(judge_setup)

    assert report.unparsed == 1
    with judge_setup["ctx"].db.session() as session:
        run = session.execute(select(JudgeRun)).scalar_one()
    assert run.score == 100, "解析失败时不该清空已有成绩"
    assert run.parse_status == "unparsed", "但必须标记出来让教师看到"


def test_scan_reports_unknown_player_directory(judge_setup) -> None:
    write_result(judge_setup, "查无此人", "p1", "result.json", '{"score": 100}')
    report = do_scan(judge_setup)

    assert report.skipped == 1
    assert any("查无此人" in e for e in report.errors), report.errors


def test_scan_ignores_hidden_directories(judge_setup) -> None:
    write_result(judge_setup, ".cache", "p1", "result.json", '{"score": 100}')
    report = do_scan(judge_setup)
    assert report.parsed == 0


def test_scan_handles_missing_root(judge_setup) -> None:
    report = do_scan(judge_setup)
    assert report.parsed == 0
    assert report.errors == []


def test_scan_prefers_json_over_plain_text(judge_setup) -> None:
    """题目目录里常有多种文件，要挑最像结果的那个。"""
    problem_dir = judge_setup["root"] / judge_setup["player_no"] / "p1"
    problem_dir.mkdir(parents=True, exist_ok=True)
    (problem_dir / "notes.txt").write_text("随便写的笔记", encoding="utf-8")
    (problem_dir / "result.json").write_text('{"score": 77}', encoding="utf-8")

    do_scan(judge_setup)
    with judge_setup["ctx"].db.session() as session:
        run = session.execute(select(JudgeRun)).scalar_one()
    assert run.score == 77


def test_multiple_problems_are_tracked_separately(judge_setup) -> None:
    write_result(judge_setup, judge_setup["player_no"], "p1", "r.json", '{"score": 100}')
    write_result(judge_setup, judge_setup["player_no"], "p2", "r.json", '{"score": 50}')
    do_scan(judge_setup)

    with judge_setup["ctx"].db.session() as session:
        runs = {r.problem: r.score for r in session.execute(select(JudgeRun)).scalars()}
    assert runs == {"p1": 100, "p2": 50}


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #


def test_score_matrix_endpoint(judge_setup, client: TestClient, admin_headers: dict) -> None:
    write_result(judge_setup, judge_setup["player_no"], "p1", "r.json", '{"score": 100, "max_score": 100}')
    do_scan(judge_setup)

    matrix = client.get(
        "/api/v1/admin/contests/%d/scores" % judge_setup["contest_id"], headers=admin_headers
    ).json()

    # 没登记题目清单时，列从评测结果里推导出来，并标注为"未登记"
    assert [c["ident"] for c in matrix["columns"]] == ["p1"]
    assert matrix["columns"][0]["declared"] is False
    assert len(matrix["rows"]) == 1
    assert matrix["rows"][0]["total"] == 100
    assert matrix["rows"][0]["cells"][0]["parse_status"] == "ok"
    assert matrix["complete"] is True


def test_matrix_distinguishes_missing_from_zero(judge_setup, client: TestClient,
                                                admin_headers: dict) -> None:
    """0 分和"没有成绩"必须能区分 —— 都显示成 0 会让教师以为选手考砸了。"""
    write_result(judge_setup, judge_setup["player_no"], "p1", "r.json", '{"score": 0}')
    do_scan(judge_setup)

    matrix = client.get(
        "/api/v1/admin/contests/%d/scores" % judge_setup["contest_id"], headers=admin_headers
    ).json()
    cell = matrix["rows"][0]["cells"][0]
    assert cell["score"] == 0
    assert cell["parse_status"] == "ok"


def test_manual_score_entry(judge_setup, client: TestClient, admin_headers: dict) -> None:
    response = client.put(
        "/api/v1/admin/contests/%d/judge/score" % judge_setup["contest_id"],
        json={
            "player_id": judge_setup["player_id"],
            "problem": "p1",
            "score": 60,
            "max_score": 100,
            "status": "手工",
        },
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["parse_status"] == "manual"
    assert body["score"] == 60


def test_manual_score_is_not_overwritten_by_scan(judge_setup, client: TestClient,
                                                admin_headers: dict) -> None:
    """教师既然亲手改了，就该由教师负责 —— 自动扫描不能在下一轮把它覆盖掉。"""
    client.put(
        "/api/v1/admin/contests/%d/judge/score" % judge_setup["contest_id"],
        json={"player_id": judge_setup["player_id"], "problem": "p1", "score": 60},
        headers=admin_headers,
    )
    write_result(judge_setup, judge_setup["player_no"], "p1", "r.json", '{"score": 100}')
    report = do_scan(judge_setup)

    assert report.manual == 1
    with judge_setup["ctx"].db.session() as session:
        run = session.execute(select(JudgeRun)).scalar_one()
    assert run.score == 60, "手工录入的成绩不该被自动扫描覆盖"
    assert run.parse_status == "manual"


def test_manual_score_survives_forced_rescan(judge_setup, client: TestClient,
                                             admin_headers: dict) -> None:
    """点一下"重新扫描"在教师看来只是刷新，不该有破坏性 —— force 也不能覆盖手工值。"""
    client.put(
        "/api/v1/admin/contests/%d/judge/score" % judge_setup["contest_id"],
        json={"player_id": judge_setup["player_id"], "problem": "p1", "score": 60},
        headers=admin_headers,
    )
    write_result(judge_setup, judge_setup["player_no"], "p1", "r.json", '{"score": 100}')

    response = client.post(
        "/api/v1/admin/contests/%d/judge/rescan" % judge_setup["contest_id"],
        headers=admin_headers,
    )
    assert response.json()["manual"] == 1

    with judge_setup["ctx"].db.session() as session:
        run = session.execute(select(JudgeRun)).scalar_one()
    assert run.score == 60


def test_clearing_manual_score_re_enables_auto_scan(judge_setup, client: TestClient,
                                                    admin_headers: dict) -> None:
    """手工值只能由教师显式清除 —— 清除之后自动扫描恢复接管。"""
    client.put(
        "/api/v1/admin/contests/%d/judge/score" % judge_setup["contest_id"],
        json={"player_id": judge_setup["player_id"], "problem": "p1", "score": 60},
        headers=admin_headers,
    )
    clear = client.delete(
        "/api/v1/admin/contests/%d/judge/score" % judge_setup["contest_id"],
        params={
            "player_id": judge_setup["player_id"],
            "problem": "p1",
            "confirm": judge_setup["player_no"],
        },
        headers=admin_headers,
    )
    assert clear.status_code == 200, clear.text

    write_result(judge_setup, judge_setup["player_no"], "p1", "r.json", '{"score": 100}')
    do_scan(judge_setup)

    with judge_setup["ctx"].db.session() as session:
        run = session.execute(select(JudgeRun)).scalar_one()
    assert run.score == 100
    assert run.parse_status == "ok"


def test_manual_score_requires_valid_player(judge_setup, client: TestClient,
                                            admin_headers: dict) -> None:
    response = client.put(
        "/api/v1/admin/contests/%d/judge/score" % judge_setup["contest_id"],
        json={"player_id": 99999, "problem": "p1", "score": 60},
        headers=admin_headers,
    )
    assert response.status_code == 404


def test_rescan_endpoint(judge_setup, client: TestClient, admin_headers: dict) -> None:
    write_result(judge_setup, judge_setup["player_no"], "p1", "r.json", '{"score": 100}')
    response = client.post(
        "/api/v1/admin/contests/%d/judge/rescan" % judge_setup["contest_id"],
        headers=admin_headers,
    )
    assert response.status_code == 200
    assert response.json()["parsed"] == 1


def test_list_judge_runs_filter_by_status(judge_setup, client: TestClient,
                                          admin_headers: dict) -> None:
    problem_dir = judge_setup["root"] / judge_setup["player_no"] / "p1"
    problem_dir.mkdir(parents=True, exist_ok=True)
    (problem_dir / "r.json").write_text("坏掉的内容 {", encoding="utf-8")
    do_scan(judge_setup)

    runs = client.get(
        "/api/v1/admin/contests/%d/judge/runs?parse_status=unparsed" % judge_setup["contest_id"],
        headers=admin_headers,
    ).json()
    assert runs["total"] == 1
    assert len(runs["items"]) == 1
    assert runs["items"][0]["parse_status"] == "unparsed"

    runs = client.get(
        "/api/v1/admin/contests/%d/judge/runs?parse_status=ok" % judge_setup["contest_id"],
        headers=admin_headers,
    ).json()
    # total 必须**跟着筛选条件走** —— 拿不过滤的总数充数会让分页器显示
    # "共 1 条"却一条都看不到
    assert runs["total"] == 0
    assert runs["items"] == []


def test_scores_require_admin(judge_setup, client: TestClient) -> None:
    response = client.get(
        "/api/v1/admin/contests/%d/scores" % judge_setup["contest_id"]
    )
    assert response.status_code == 401


# --------------------------------------------------------------------------- #
# 手工成绩与并发扫描
# --------------------------------------------------------------------------- #


def test_扫描途中教师录入的手工成绩不会被覆盖(client, admin_headers, contest, player, app, monkeypatch) -> None:
    """审计 S1：扫描器先把已有成绩读进内存、解析文件、再赋值 flush。教师恰好在这中间
    录了手工分，扫描器的 UPDATE 只写"相对加载时变了的列" —— 分数被改写成文件里的，
    ``parse_status`` 没变不写，于是这一格显示"20 / 教师手工录入"。

    现在写入带 ``WHERE parse_status != 'manual'``：解析期间被改成手工的，写不进去。
    """
    import json as json_module
    import os

    from syncoj_server.services import judge as judge_module
    from syncoj_server.tasks.judge import scan_all_contests

    ctx = app.state.ctx
    folder = Path(ctx.settings.judge_result_root) / contest["slug"] / player["player_no"] / "p1"
    folder.mkdir(parents=True)
    result = folder / "result.json"
    result.write_text(json_module.dumps({"score": 10}), encoding="utf-8")
    scan_all_contests(ctx)

    result.write_text(json_module.dumps({"score": 20}), encoding="utf-8")
    later = result.stat().st_mtime + 5
    os.utime(str(result), (later, later))

    original = judge_module.parse_result_file

    def teacher_enters_a_score_meanwhile(path):
        response = client.put(
            "/api/v1/admin/contests/%d/judge/score" % contest["id"],
            json={"player_id": player["id"], "problem": "p1", "score": 99},
            headers=admin_headers,
        )
        assert response.status_code == 200, response.text
        return original(path)

    monkeypatch.setattr(judge_module, "parse_result_file", teacher_enters_a_score_meanwhile)
    scan_all_contests(ctx)

    matrix = client.get(
        "/api/v1/admin/contests/%d/scores" % contest["id"], headers=admin_headers
    ).json()
    cell = matrix["rows"][0]["cells"][0]
    assert (cell["score"], cell["parse_status"]) == (99, "manual")


def test_已结束场次_自带评测交回结果后照扫一次(app, client, admin_headers, contest, player) -> None:
    """后台扫描跳过 closed 场次；考后评测（智能模式「已结束」、手动重测）交回的结果仍要进矩阵。"""
    import json as json_module

    from syncoj_server.models import Contest, ContestStatus
    from syncoj_server.tasks.judge import scan_all_contests

    ctx = app.state.ctx
    with ctx.db.session() as session:
        session.get(Contest, contest["id"]).status = ContestStatus.CLOSED
    folder = Path(ctx.settings.judge_result_root) / contest["slug"] / player["player_no"] / "p1"
    folder.mkdir(parents=True)
    result = folder / "result.json"
    result.write_text(json_module.dumps({"score": 42}), encoding="utf-8")
    os.utime(str(result), (result.stat().st_mtime - 60,) * 2)  # 早就写完了，不必再读一遍

    def cell():
        matrix = client.get("/api/v1/admin/contests/%d/scores" % contest["id"], headers=admin_headers).json()
        return matrix["rows"][0]["cells"][0] if matrix["rows"][0]["cells"] else {}

    scan_all_contests(ctx)
    assert cell().get("score") != 42  # 平时不扫已结束的场次
    ctx.judge_dirty_contests.add(contest["id"])  # builtin_judge.apply_result 写结果时会这样标记
    scan_all_contests(ctx)
    assert cell().get("score") == 42
    assert not ctx.judge_dirty_contests


def test_已结束场次_扫描出错时标记不丢(app, contest, monkeypatch) -> None:
    """标记开头就被取走：这一轮出错不放回去的话，考后重评的成绩再也进不了矩阵。"""
    from syncoj_server.models import Contest, ContestStatus
    from syncoj_server.tasks import judge as judge_task

    ctx = app.state.ctx
    with ctx.db.session() as session:
        session.get(Contest, contest["id"]).status = ContestStatus.CLOSED
    ctx.judge_dirty_contests.add(contest["id"])

    def broken(*_args, **_kwargs):
        raise OSError("磁盘读错误")

    monkeypatch.setattr(judge_task, "scan_contest_results", broken)
    scan_all_contests(ctx)
    assert ctx.judge_dirty_contests == {contest["id"]}
