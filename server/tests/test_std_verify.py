"""标程验题（§12.18）：用标程跑数据，结果只给验题看。评测机是真的（同 test_builtin_judge）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import inspect, select, text

from syncoj_server import migrations
from test_migrations import make_engine
from syncoj_server.models import JudgeRun, JudgeTask, Problem
from test_builtin_judge import (  # noqa: F401 - 夹具
    AB, AB_DATA, make_worker, needs_gcc, problem, scores, set_builtin, submit, upload, worker_token, zip_bytes,
)

ADMIN = "/api/v1/admin"


@pytest.fixture(autouse=True)
def _not_started(request, client, admin_headers, contest) -> None:
    """考前：场次还在筹备。机器要在场次进行中才注册得进来，用到它的先走完。"""
    if "enrolled" in request.fixturenames:
        request.getfixturevalue("enrolled")
    set_status(client, admin_headers, contest, "draft")


def set_status(client, headers, contest, status: str) -> None:
    response = client.patch("%s/contests/%d" % (ADMIN, contest["id"]), json={"status": status}, headers=headers)
    assert response.status_code == 200, response.text


def upload_std(client, headers, problem, code: bytes = AB, name: str = "标程 1.cpp"):
    return client.post("%s/problems/%d/std" % (ADMIN, problem["id"]),
                       files={"file": (name, code, "text/plain")}, headers=headers)


def results(client, headers, contest) -> dict:
    body = client.get("%s/contests/%d/judge/verify" % (ADMIN, contest["id"]), headers=headers).json()
    return {row["ident"]: row for row in body["items"]}


def verify(client, headers, contest, **body):
    return client.post("%s/contests/%d/judge/verify" % (ADMIN, contest["id"]), json=body, headers=headers)


@pytest.fixture()
def ready(client, admin_headers, problem) -> dict:
    assert set_builtin(client, admin_headers, problem).status_code == 200
    assert upload(client, admin_headers, problem).status_code == 200
    return problem


@needs_gcc
def test_上传标程就自动验_结果不进成绩与评测记录(
    app, client, admin_headers, contest, ready, worker_token, tmp_path
) -> None:
    assert results(client, admin_headers, contest)["ab"]["state"] == "none"
    body = upload_std(client, admin_headers, ready).json()
    assert body["std"]["name"] == "标程 1.cpp" and body["std"]["size"] == len(AB)
    row = results(client, admin_headers, contest)["ab"]
    assert row["state"] == "queued" and row["unservable"] == "traditional"

    assert make_worker(client, worker_token, tmp_path).run_once()
    row = results(client, admin_headers, contest)["ab"]
    assert (row["state"], row["score"], row["max_score"], row["outcome"]) == ("passed", 100, 100, "AC")
    assert row["max_time_ms"] is not None and row["time_limit_ms"] == 1000

    base = "%s/contests/%d/judge" % (ADMIN, contest["id"])
    detail = client.get("%s/tasks/%d" % (base, row["task_id"]), headers=admin_headers).json()
    assert detail["player_no"] == "标程" and detail["player_id"] is None and len(detail["cases"]) == 2
    source = client.get("%s/tasks/%d/source" % (base, row["task_id"]), headers=admin_headers).json()
    assert source["content"].encode() == AB

    # 选手那一侧什么都看不到
    assert client.get(base + "/tasks", headers=admin_headers).json()["total"] == 0
    assert client.get(base + "/builtin", headers=admin_headers).json()["total"] == 0
    assert client.post("%s/tasks/%d/adopt" % (base, row["task_id"]), headers=admin_headers).status_code == 404
    assert not any(app.state.ctx.settings.judge_result_root.rglob("result.json"))
    with app.state.ctx.db.session() as session:
        assert session.execute(select(JudgeRun)).first() is None


@needs_gcc
def test_数据错了标程得不到满分(client, admin_headers, contest, ready, worker_token, tmp_path) -> None:
    upload(client, admin_headers, ready, zip_bytes({"1.in": "1 2\n", "1.ans": "3\n", "2.in": "5 7\n", "2.ans": "13\n"}))
    upload_std(client, admin_headers, ready)
    make_worker(client, worker_token, tmp_path).run_once()
    row = results(client, admin_headers, contest)["ab"]
    assert (row["state"], row["outcome"], row["score"]) == ("failed", "WA", 50)


@needs_gcc
def test_改了题就过期并自动重验_比赛中不自动排(
    client, admin_headers, contest, ready, worker_token, tmp_path
) -> None:
    upload_std(client, admin_headers, ready)
    judge = make_worker(client, worker_token, tmp_path)
    judge.run_once()
    task_id = results(client, admin_headers, contest)["ab"]["task_id"]

    # 原样保存不重验
    set_builtin(client, admin_headers, ready)
    assert results(client, admin_headers, contest)["ab"]["task_id"] == task_id
    # 改时限：自动重验
    set_builtin(client, admin_headers, ready, time_limit_ms=2000)
    assert results(client, admin_headers, contest)["ab"]["state"] == "queued"
    judge.run_once()
    assert results(client, admin_headers, contest)["ab"]["state"] == "passed"

    set_status(client, admin_headers, contest, "running")
    set_builtin(client, admin_headers, ready, time_limit_ms=3000)
    assert results(client, admin_headers, contest)["ab"]["state"] == "stale"
    assert not judge.run_once()
    # 手动照样能验
    assert verify(client, admin_headers, contest, problem="ab").json() == {"queued": 1, "problems": ["ab"]}
    judge.run_once()
    assert results(client, admin_headers, contest)["ab"]["state"] == "passed"


@needs_gcc
def test_选手交了同一份代码也不抄验题的结果(
    app, client, admin_headers, contest, ready, enrolled, worker_token, tmp_path
) -> None:
    upload_std(client, admin_headers, ready)
    judge = make_worker(client, worker_token, tmp_path)
    judge.run_once()
    set_status(client, admin_headers, contest, "running")
    submit(client, enrolled, {"ab/ab.cpp": AB})
    client.post("%s/contests/%d/judge/builtin" % (ADMIN, contest["id"]), json={"force": True}, headers=admin_headers)
    judge.run_once()
    [task] = client.get("%s/contests/%d/judge/tasks" % (ADMIN, contest["id"]), headers=admin_headers).json()["items"]
    assert task["status"] == "done" and task["reused_from"] is None
    assert scores(client, admin_headers, contest)[("S001", "ab")]["score"] == 100


@pytest.mark.parametrize("time_ms, state", [(500, "passed"), (501, "tight")])
def test_最慢的点超过时限一半算偏紧(app, client, admin_headers, contest, ready, worker_token, time_ms, state) -> None:
    upload_std(client, admin_headers, ready)
    headers = {"Authorization": "Bearer " + worker_token}
    task = client.post("/api/v1/judge/lease", headers=headers).json()
    # 文件名按题目标识给：教师起的名字不进沙箱
    assert (task["player_no"], task["source"]["path"]) == ("标程", "ab.cpp")
    cases = [{"name": "1", "status": "AC", "time_ms": 3, "memory_kb": 2048},
             {"name": "2", "status": "AC", "time_ms": time_ms, "memory_kb": 1024}]
    assert client.post("/api/v1/judge/tasks/%d/result" % task["id"], headers=headers, json={
        "score": 100, "max_score": 100, "status": "AC", "detail": {"cases": cases}}).status_code == 200
    row = results(client, admin_headers, contest)["ab"]
    assert (row["state"], row["max_time_ms"], row["max_memory_kb"]) == (state, time_ms, 2048)

    listed = client.get("%s/contests/%d/preflight" % (ADMIN, contest["id"]), headers=admin_headers).json()["stds"]
    assert [item["state"] for item in listed] == ([] if state == "passed" else ["tight"])


def test_全场取消评测不动验题_评测机列表显示标程(client, admin_headers, contest, ready, worker_token) -> None:
    upload_std(client, admin_headers, ready)
    client.post("/api/v1/judge/lease", headers={"Authorization": "Bearer " + worker_token})
    cancelled = client.post("%s/contests/%d/judge/builtin/cancel" % (ADMIN, contest["id"]), json={}, headers=admin_headers)
    assert cancelled.json()["cancelled"] == 0
    assert results(client, admin_headers, contest)["ab"]["state"] == "running"
    [machine] = client.get(ADMIN + "/judge-workers", headers=admin_headers).json()["items"]
    assert machine["running"][0]["player_no"] == "标程"


def test_在评时改了题_旧任务的结果交不进来(client, admin_headers, contest, ready, worker_token) -> None:
    headers = {"Authorization": "Bearer " + worker_token}
    upload_std(client, admin_headers, ready)
    old = client.post("/api/v1/judge/lease", headers=headers).json()
    set_builtin(client, admin_headers, ready, time_limit_ms=2000)
    new = client.post("/api/v1/judge/lease", headers=headers).json()
    assert new["id"] != old["id"] and new["problem"]["time_limit_ms"] == 2000
    body = {"score": 0, "max_score": 100, "status": "TLE", "detail": {}}
    assert client.post("/api/v1/judge/tasks/%d/result" % old["id"], headers=headers, json=body).status_code == 404
    assert results(client, admin_headers, contest)["ab"]["state"] == "running"


def test_标程只收源文件_删掉后内容回收(app, client, admin_headers, contest, ready) -> None:
    assert upload_std(client, admin_headers, ready, name="std.pas").status_code == 400
    assert upload_std(client, admin_headers, ready, code=b"").status_code == 400
    assert upload_std(client, admin_headers, ready, code=b"x" * (1024 * 1024 + 1)).status_code == 413
    first = upload_std(client, admin_headers, ready).json()["std"]["sha256"]
    second = upload_std(client, admin_headers, ready, code=AB + b"\n").json()["std"]["sha256"]
    blobs = app.state.ctx.blobs
    assert not blobs.has(first) and blobs.has(second)

    body = client.delete("%s/problems/%d/std" % (ADMIN, ready["id"]), headers=admin_headers).json()
    assert body["std"] is None and not blobs.has(second)
    assert results(client, admin_headers, contest)["ab"]["state"] == "none"
    assert verify(client, admin_headers, contest).status_code == 400


def test_删题目连标程一起回收(app, client, admin_headers, contest, ready) -> None:
    sha = upload_std(client, admin_headers, ready).json()["std"]["sha256"]
    client.delete("%s/problems/%d" % (ADMIN, ready["id"]), params={"confirm": "ab"}, headers=admin_headers)
    assert not app.state.ctx.blobs.has(sha)
    with app.state.ctx.db.session() as session:
        assert session.execute(select(JudgeTask)).first() is None


def test_改标识后重新验(client, admin_headers, contest, ready) -> None:
    upload_std(client, admin_headers, ready)
    client.patch("%s/problems/%d" % (ADMIN, ready["id"]), json={"ident": "sum"}, headers=admin_headers)
    assert {k: v["state"] for k, v in results(client, admin_headers, contest).items()} == {"sum": "queued"}


def test_032_评测任务可以没有选手_老任务保留(workdir: Path) -> None:
    engine = make_engine(workdir / "v31.db")
    migrations.migrate(engine)
    with engine.begin() as conn:
        for name in ("std_sha256", "std_name", "std_size"):
            conn.execute(text("ALTER TABLE problem DROP COLUMN %s" % name))
        # 造回 player_id NOT NULL 的老表
        ddl = conn.execute(text("SELECT sql FROM sqlite_master WHERE name = 'judge_task'")).scalar_one()
        conn.execute(text("DROP TABLE judge_task"))
        conn.execute(text(ddl.replace("player_id INTEGER", "player_id INTEGER NOT NULL", 1)))
        conn.execute(text("INSERT INTO contest (id, slug, name, status, created_at) VALUES (1, 'a', 'a', 'draft', '2026-01-01')"))
        conn.execute(text("INSERT INTO player (id, contest_id, player_no, created_at) VALUES (5, 1, 'S1', '2026-01-01')"))
        conn.execute(text("INSERT INTO judge_task (id, contest_id, player_id, problem, status, attempt, created_at) "
                          "VALUES (7, 1, 5, 'p1', 'done', 1, '2026-01-01')"))
        conn.execute(text("PRAGMA user_version = 31"))
    migrations.migrate(engine)
    columns = {c["name"]: c for c in inspect(engine).get_columns("judge_task")}
    indexes = {i["name"] for i in inspect(engine).get_indexes("judge_task")}
    with engine.connect() as conn:
        kept = conn.execute(text("SELECT id, player_id FROM judge_task")).fetchall()
    engine.dispose()
    assert columns["player_id"]["nullable"] and "ix_judge_task_pair" in indexes
    assert [tuple(row) for row in kept] == [(7, 5)]
