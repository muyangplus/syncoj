"""手工补交代码（§4.14）：时间窗外也收、归题、进版本历史与评测，且不被随后的心跳抹掉。"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from conftest import do_tick, scan_entry, sha256_of
from test_builtin_judge import AB, set_builtin, submit, upload

from syncoj_server.models import Contest, EventLog, JudgeTask, SourceFile, utcnow
from syncoj_server.services.manual_submit import suggest_path
from syncoj_server.services.matching import ProblemRule

ADMIN = "/api/v1/admin"
PATH = "ab/ab.cpp"
OLD, MANUAL, NEWER = AB, AB + b"// usb\n", AB + b"// newer\n"


def url(contest, tail: str) -> str:
    return "%s/contests/%d/%s" % (ADMIN, contest["id"], tail)


@pytest.fixture()
def problem(client, admin_headers, contest) -> dict:
    response = client.post(url(contest, "problems"), json=[{"ident": "ab"}], headers=admin_headers)
    return response.json()["problems"][0]


@pytest.fixture()
def give(client, admin_headers, contest, enrolled):
    def run(data: bytes, path: str = PATH, player_id=None):
        return client.post(
            url(contest, "manual-submit"), headers=admin_headers,
            data={"player_id": player_id or player_of(client, admin_headers, contest)["id"], "path": path},
            files={"file": ("x.cpp", data)},
        )
    return run


def player_of(client, admin_headers, contest) -> dict:
    return client.get(url(contest, "players"), headers=admin_headers).json()["items"][0]


def ledger(app) -> SourceFile:
    with app.state.ctx.db.session() as session:
        row = session.execute(select(SourceFile).where(SourceFile.rel_path == PATH)).scalar_one()
        session.expunge(row)
        return row


def tick(client, enrolled, files: dict) -> dict:
    return do_tick(
        client, enrolled["token"], [scan_entry(p, d) for p, d in files.items()],
        machine_id=enrolled["machine_id"],
    )


def set_contest(app, contest, **values) -> None:
    with app.state.ctx.db.session() as session:
        row = session.get(Contest, contest["id"])
        for key, value in values.items():
            setattr(row, key, value)


def test_考试结束后也能补交并成为当前版本(app, client, admin_headers, contest, problem, enrolled, give, settings) -> None:
    submit(client, enrolled, {PATH: OLD})
    set_contest(app, contest, ends_at=utcnow() - timedelta(minutes=5), status="closed")

    done = give(MANUAL)
    assert done.status_code == 200, done.text
    body = done.json()
    assert (body["path"], body["problem"], body["revision"], body["unchanged"]) == (PATH, "ab", 2, False)
    player = player_of(client, admin_headers, contest)
    on_disk = Path(settings.source_root) / contest["slug"] / player["player_no"] / PATH
    assert on_disk.read_bytes() == MANUAL

    row = client.get(url(contest, "files"), headers=admin_headers).json()["items"][0]
    assert row["manual"] is True and row["sha256"] == sha256_of(MANUAL)
    versions = client.get(
        url(contest, "judge/versions?player_id=%d" % player["id"]), headers=admin_headers
    ).json()["items"]
    assert [(v["sha256"], v["manual"], v["current"]) for v in versions] == [
        (sha256_of(OLD), False, False), (sha256_of(MANUAL), True, True),
    ]
    with app.state.ctx.db.session() as session:
        events = session.execute(select(EventLog).where(EventLog.category == "code_manual")).scalars().all()
        assert len(events) == 1 and PATH in events[0].message

    again = give(MANUAL).json()
    assert again["unchanged"] is True and again["revision"] == 2


def test_没有机器的选手也能补交(client, admin_headers, contest, problem, player, give) -> None:
    assert give(MANUAL, player_id=player["id"]).status_code == 200
    rows = client.get(url(contest, "files"), headers=admin_headers).json()["items"]
    assert [r["rel_path"] for r in rows if r["player_id"] == player["id"]] == [PATH]


@pytest.mark.parametrize("on_machine", [{}, {PATH: OLD}], ids=["空目录", "旧内容"])
def test_机器重新联网不抹掉补交的(app, client, problem, enrolled, give, on_machine) -> None:
    submit(client, enrolled, {PATH: OLD})
    assert give(MANUAL).status_code == 200
    for _ in range(2):
        assert tick(client, enrolled, on_machine)["need_upload"] == []
        row = ledger(app)
        assert row.sha256 == sha256_of(MANUAL) and row.deleted_at is None


def test_机器报过却没传上的旧内容也不抹掉补交的_连补两次同样(app, client, problem, enrolled, give) -> None:
    stuck = AB + b"// stuck\n"
    submit(client, enrolled, {PATH: OLD})
    assert tick(client, enrolled, {PATH: stuck})["need_upload"] == [PATH]
    give(MANUAL)
    give(MANUAL + b"//2\n")
    assert tick(client, enrolled, {PATH: stuck})["need_upload"] == []
    assert ledger(app).sha256 == sha256_of(MANUAL + b"//2\n")


def test_机器上又改了就收机器上的(app, client, problem, enrolled, give) -> None:
    submit(client, enrolled, {PATH: OLD})
    give(MANUAL)
    submit(client, enrolled, {PATH: NEWER})
    assert ledger(app).sha256 == sha256_of(NEWER)
    with app.state.ctx.db.session() as session:
        messages = [e.message for e in session.execute(
            select(EventLog).where(EventLog.category == "code_manual", EventLog.level == "warning")).scalars()]
    assert len(messages) == 1
    # 之后照常：改回旧版也收
    assert tick(client, enrolled, {PATH: OLD})["need_upload"] == []
    assert ledger(app).sha256 == sha256_of(OLD)


def test_机器上已经是补交的那一版之后照常判删除(app, client, problem, enrolled, give) -> None:
    submit(client, enrolled, {PATH: OLD})
    give(MANUAL)
    tick(client, enrolled, {PATH: MANUAL})
    tick(client, enrolled, {})
    assert ledger(app).deleted_at is not None
    # 已消失的再补交同一份：重新算数
    assert give(MANUAL).json()["unchanged"] is False
    tick(client, enrolled, {})
    assert ledger(app).deleted_at is None


def test_不收的(app, client, admin_headers, contest, problem, enrolled, give, settings) -> None:
    refused = give(MANUAL, path="readme.txt")
    assert (refused.status_code, refused.json()["code"]) == (400, "path_unmatched")
    assert give(MANUAL, path="../ab.cpp").status_code == 400
    assert give(b"x" * (settings.max_file_size + 1)).status_code == 413
    assert give(MANUAL, player_id=99999).status_code == 404
    set_contest(app, contest, status="archived")
    assert give(MANUAL).json()["code"] == "contest_archived"
    assert client.get(url(contest, "files"), headers=admin_headers).json()["total"] == 0


@pytest.mark.parametrize("mode", ["on_change", "smart"])
def test_自动评测会评补交的(app, client, admin_headers, contest, problem, enrolled, give, mode) -> None:
    from syncoj_server.services import smart_judge

    set_builtin(client, admin_headers, problem)
    upload(client, admin_headers, problem)
    submit(client, enrolled, {PATH: OLD})
    now = utcnow()
    set_contest(app, contest, ends_at=now - timedelta(minutes=5), status="closed", auto_judge=mode,
                smart_end_done_at=now)
    assert give(MANUAL).json()["judge_queued"] is (mode == "on_change")
    if mode == "smart":
        smart_judge.evaluate_contest(app.state.ctx, contest["id"])
    with app.state.ctx.db.session() as session:
        tasks = session.execute(select(JudgeTask).where(JudgeTask.status == "queued")).scalars().all()
        assert [t.problem for t in tasks] == ["ab"]


def test_预览给出位置与将被替换的版本(client, admin_headers, contest, problem, enrolled) -> None:
    submit(client, enrolled, {PATH: OLD})
    player = player_of(client, admin_headers, contest)
    response = client.post(url(contest, "manual-submit/preview"), headers=admin_headers, json={
        "player_id": player["id"], "names": ["ab.cpp", "readme.txt", "../x.cpp"],
    })
    first, second, third = response.json()["items"]
    assert (first["path"], first["problem"], first["error"], first["current_size"]) == (PATH, "ab", None, len(OLD))
    assert first["current_received_at"]
    assert second["error"] and second["current_size"] is None
    assert third["error"]


RULES = [ProblemRule("a", ["{ident}/{ident}.cpp"]), ProblemRule("b", ["{ident}/**"]), ProblemRule("c", ["{ident}/**"])]


@pytest.mark.parametrize("name,expected", [
    ("a/a.cpp", ("a/a.cpp", "a")),
    ("a.cpp", ("a/a.cpp", "a")),
    ("KINGSTON\\S001\\a\\a.cpp", ("a/a.cpp", "a")),
    ("copy/s001/b/src/main.cpp", ("b/src/main.cpp", "b")),
    ("backup/a/a.cpp", ("a/a.cpp", "a")),
    ("b.cpp", ("b/b.cpp", "b")),
    ("main.cpp", ("main.cpp", None)),
])
def test_路径建议(name, expected) -> None:
    assert suggest_path(name, "S001", RULES) == expected


def test_没配题目时原样收(client, admin_headers, contest, enrolled, give) -> None:
    assert suggest_path("S001/x/y.cpp", "S001", []) == ("x/y.cpp", None)
    assert give(MANUAL, path="x/y.cpp").status_code == 200
