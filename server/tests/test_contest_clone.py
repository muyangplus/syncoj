"""复制场次（§4.12）：带走设置，不带走这一场自己发生的事。"""

from __future__ import annotations

from sqlalchemy import func, select

from syncoj_server.models import (
    Asset,
    Contest,
    DeployTask,
    EventLog,
    Player,
    Problem,
)

API = "/api/v1/admin"


def clone(client, headers, contest_id, **body):
    payload = {"name": "第二场"}
    payload.update(body)
    return client.post("%s/contests/%d/clone" % (API, contest_id), json=payload, headers=headers)


def seed(app, contest_id: int) -> str:
    """把原场次配满；返回数据包的内容指纹（blob 真实存在）。"""
    ctx = app.state.ctx
    sha, size = ctx.blobs.put_bytes(b"testdata package")
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        contest.note = "机房 A"
        contest.auto_judge = "smart"
        contest.auto_judge_delay = 90
        contest.smart_idle_seconds = 77
        contest.smart_end_done_at = contest.created_at
        contest.player_password_hash = "secret-hash"
        contest.starts_at = contest.ends_at = contest.created_at
        session.add(
            Problem(
                contest_id=contest_id, ident="A", title="加法", order_index=3,
                file_patterns='["{ident}.cpp"]', judge_mode="builtin", time_limit_ms=1500,
                memory_limit_mb=256, io_mode="file", input_file="a.in", output_file="a.out",
                compile_flags="-O2", testdata_sha256=sha, testdata_name="a.zip",
                testdata_size=size, testdata_info="{}", problem_type="traditional",
                compare_mode="strict", stack_limit_mb=64, time_factors='{"python": 3.0}',
                retest_percent=0,
            )
        )
    return sha


def test_clone_copies_settings_problems_and_players(
    app, client, admin_headers, contest, player
) -> None:
    seed(app, contest["id"])
    response = clone(client, admin_headers, contest["id"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["slug"] == "mock-1-copy"
    assert body["name"] == "第二场"
    assert body["player_count"] == 1
    assert (body["note"], body["auto_judge"], body["auto_judge_delay"]) == ("机房 A", "smart", 90)

    with app.state.ctx.db.session() as session:
        rows = {
            row.contest_id: row for row in session.execute(select(Problem)).scalars()
        }
        old, new = rows[contest["id"]], rows[body["id"]]
        # 逐列比：以后给题目加了列而复制漏掉，这里会红
        for column in Problem.__table__.columns:
            if column.name not in ("id", "contest_id", "created_at"):
                assert getattr(new, column.name) == getattr(old, column.name), column.name
        copied = session.execute(
            select(Player).where(Player.contest_id == body["id"])
        ).scalar_one()
        assert (copied.player_no, copied.name, copied.seat) == ("S001", "张三", "A1")
        assert session.get(Contest, body["id"]).smart_idle_seconds == 77


def test_clone_starts_inert(app, client, admin_headers, contest, player) -> None:
    """状态、时间、密码、下发都不带过去 —— 复制出来的场次不该自己动。"""
    seed(app, contest["id"])
    asset = client.post(
        "%s/contests/%d/assets" % (API, contest["id"]),
        files={"file": ("a.zip", b"x", "application/zip")}, headers=admin_headers,
    ).json()
    assert client.post(
        "%s/contests/%d/deploys" % (API, contest["id"]),
        json={"asset_id": asset["id"]}, headers=admin_headers,
    ).status_code == 200

    body = clone(client, admin_headers, contest["id"]).json()
    assert body["status"] == "draft"
    assert body["starts_at"] is None and body["ends_at"] is None
    assert body["has_player_password"] is False
    with app.state.ctx.db.session() as session:
        assert session.get(Contest, body["id"]).smart_end_done_at is None
        for model in (Asset, DeployTask):
            count = session.execute(
                select(func.count(model.id)).where(model.contest_id == body["id"])
            ).scalar_one()
            assert count == 0, model.__name__


def test_testdata_survives_deleting_the_original(
    app, client, admin_headers, contest, player
) -> None:
    sha = seed(app, contest["id"])
    assert clone(client, admin_headers, contest["id"]).status_code == 200
    assert client.delete(
        "%s/contests/%d" % (API, contest["id"]), params={"confirm": "mock-1"}, headers=admin_headers
    ).status_code == 200
    assert app.state.ctx.blobs.path_for(sha).is_file()


def test_clone_without_players_and_with_times(client, admin_headers, contest, player) -> None:
    body = clone(
        client, admin_headers, contest["id"], copy_players=False, slug="next",
        starts_at="2030-01-01T01:00:00Z", ends_at="2030-01-01T05:00:00Z",
    ).json()
    assert body["slug"] == "next"
    assert body["player_count"] == 0
    assert body["starts_at"] == "2030-01-01T01:00:00Z"


def test_auto_slug_skips_taken_and_leftover_dirs(
    app, client, admin_headers, contest, settings
) -> None:
    """删场次不删磁盘目录：复用那个标识会把旧成绩扫进新场次。"""
    assert clone(client, admin_headers, contest["id"]).json()["slug"] == "mock-1-copy"
    (settings.judge_result_root / "mock-1-copy-2").mkdir(parents=True)
    assert clone(client, admin_headers, contest["id"]).json()["slug"] == "mock-1-copy-3"


def test_clone_rejections(app, client, admin_headers, contest) -> None:
    assert clone(client, admin_headers, contest["id"], slug="mock-1").status_code == 409
    assert clone(client, admin_headers, 9999).status_code == 404
    assert clone(
        client, admin_headers, contest["id"],
        starts_at="2030-01-02T00:00:00Z", ends_at="2030-01-01T00:00:00Z",
    ).status_code == 400
    with app.state.ctx.db.session() as session:
        assert session.execute(select(func.count(Contest.id))).scalar_one() == 1
        assert not session.execute(
            select(EventLog).where(EventLog.category == "contest_clone")
        ).first()
