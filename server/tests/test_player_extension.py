"""个别选手延时（``docs/design/04-server.md`` §4.10）。

围着一条规则转：延时**只**影响那一个人。他的上传、对账、倒计时、场次归属按他自己的
结束时间算；其他人到点照常停收，也不能因为场次还开着就进不了下一场。
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from conftest import (
    agent_headers,
    bind_by_code,
    declared_upload,
    do_tick,
    enroll_machine,
    make_roster,
    scan_entry,
)
from syncoj_server.models import Contest, ContestStatus, EventLog, Player, Roster, utcnow
from syncoj_server.services.smart_judge import CONTEST_END, ContestClock, PairState, Thresholds, decide
from syncoj_server.tasks import flush


def extend(client, admin_headers, player_id: int, minutes: int):
    return client.put(
        "/api/v1/admin/players/%d/extension" % player_id,
        json={"extra_minutes": minutes}, headers=admin_headers,
    )


def edit(app, contest_id: int, **fields) -> None:
    with app.state.ctx.db.session() as session:
        row = session.get(Contest, contest_id)
        for key, value in fields.items():
            setattr(row, key, value)


def status_of(app, contest_id: int) -> str:
    with app.state.ctx.db.session() as session:
        return session.get(Contest, contest_id).status


def close_due(app) -> list:
    return flush.close_finished_contests(app.state.ctx)


@pytest.fixture(autouse=True)
def no_background_loop(monkeypatch) -> None:
    """后台循环停掉，到点结束由测试自己调 :func:`close_due`，免得看谁先跑完。"""
    monkeypatch.setattr(flush, "flush_once", lambda ctx: 0)


@pytest.fixture()
def ended(app, contest):
    """场次十分钟前到点（状态还是进行中：后台循环要等延时的人）。"""
    def apply(minutes_ago: int = 10, **fields) -> None:
        edit(app, contest["id"], ends_at=utcnow() - timedelta(minutes=minutes_ago), **fields)
    return apply


@pytest.fixture()
def two_machines(client, app, admin_headers, bootstrap_key, contest):
    """同一场的两名选手，各有一台机器：S101 要延时，S102 不延。"""
    entries = [{"player_no": "S101", "name": "甲"}, {"player_no": "S102", "name": "乙"}]
    roster = make_roster(client, admin_headers, name="延时测试", entries=entries)
    edit(app, contest["id"], default_roster_id=roster["id"])
    result = client.post(
        "/api/v1/admin/contests/%d/players" % contest["id"], json=entries, headers=admin_headers
    ).json()
    ids = {row["player_no"]: row["id"] for row in result["players"]}
    machines = {}
    for entry in roster["entries"]:
        machine = enroll_machine(client, bootstrap_key, hostname="pc-" + entry["player_no"])
        bind_by_code(client, admin_headers, machine["pair_code"], entry["id"])
        machine["player_id"] = ids[entry["player_no"]]
        machines[entry["player_no"]] = machine
    return machines


def test_只有延时的人还能交_到点后场次才自动结束(client, app, admin_headers, contest, two_machines, ended):
    slow, other = two_machines["S101"], two_machines["S102"]
    assert extend(client, admin_headers, slow["player_id"], 5).status_code == 409  # 没设结束时间
    edit(app, contest["id"], ends_at=utcnow() + timedelta(minutes=1))
    assert extend(client, admin_headers, slow["player_id"], 30).json()["extra_minutes"] == 30
    ended()

    assert close_due(app) == []
    assert declared_upload(client, slow, "p1/p1.cpp", b"a").status_code == 200
    late = declared_upload(client, other, "p1/p1.cpp", b"b")
    assert (late.status_code, late.json()["code"]) == (409, "contest_ended")
    body = do_tick(client, other["token"], [scan_entry("p1/p1.cpp", b"b")], machine_id=other["machine_id"])
    assert body["need_upload"] == []

    listed = client.get("/api/v1/admin/contests", headers=admin_headers).json()["items"]
    row = next(item for item in listed if item["id"] == contest["id"])
    assert row["extended_count"] == 1 and row["last_ends_at"] > row["ends_at"]

    ended(minutes_ago=30)  # 延时的人也到点了
    assert close_due(app) == [contest["slug"]]
    assert declared_upload_status(client, slow) == 403


def declared_upload_status(client, machine) -> int:
    return client.post(
        "/api/v1/agent/files", data={"path": "p1/p1.cpp", "sha256": "0" * 64},
        files={"file": ("p1.cpp", b"x", "application/octet-stream")},
        headers=agent_headers(machine["token"]),
    ).status_code


def test_取消延时后到点就停(client, app, admin_headers, contest, two_machines, ended):
    slow = two_machines["S101"]
    ended()
    assert extend(client, admin_headers, slow["player_id"], 30).status_code == 200
    assert extend(client, admin_headers, slow["player_id"], 0).json()["extra_minutes"] == 0
    assert close_due(app) == [contest["slug"]]


def test_自动结束之后补时_重新打开_其他人仍不收(client, app, admin_headers, contest, two_machines, ended):
    slow, other = two_machines["S101"], two_machines["S102"]
    ended()
    assert close_due(app) == [contest["slug"]]

    short = extend(client, admin_headers, slow["player_id"], 5)
    assert short.status_code == 409 and "至少要 11 分钟" in short.json()["detail"]
    assert status_of(app, contest["id"]) == ContestStatus.CLOSED

    assert extend(client, admin_headers, slow["player_id"], 30).status_code == 200
    assert status_of(app, contest["id"]) == ContestStatus.RUNNING
    assert declared_upload(client, slow, "p1/p1.cpp", b"a").status_code == 200
    assert declared_upload(client, other, "p1/p1.cpp", b"b").status_code == 409
    with app.state.ctx.db.session() as session:
        events = session.execute(
            select(EventLog).where(EventLog.category == "player_extension")
        ).scalars().all()
        assert len(events) == 1 and "重新置为进行中" in events[0].message


def test_提前手动结束与已归档的场次不因延时重新打开(client, app, admin_headers, contest, two_machines):
    slow = two_machines["S101"]
    edit(app, contest["id"], ends_at=utcnow() + timedelta(hours=1), status=ContestStatus.CLOSED)
    assert extend(client, admin_headers, slow["player_id"], 30).status_code == 409
    assert status_of(app, contest["id"]) == ContestStatus.CLOSED
    edit(app, contest["id"], status=ContestStatus.ARCHIVED)
    assert extend(client, admin_headers, slow["player_id"], 30).json()["code"] == "contest_archived"


def test_延时不挡其他人进下一场(client, app, admin_headers, contest, two_machines, ended):
    slow, other = two_machines["S101"], two_machines["S102"]
    ended()
    assert extend(client, admin_headers, slow["player_id"], 30).status_code == 200
    with app.state.ctx.db.session() as session:
        roster_id = session.execute(select(Roster.id).where(Roster.name == "延时测试")).scalar_one()
        session.add(Contest(
            slug="next-1", name="下一场", status=ContestStatus.RUNNING, default_roster_id=roster_id,
            players=[Player(player_no="S101"), Player(player_no="S102")],
        ))

    def where(machine):
        return do_tick(client, machine["token"], [], machine_id=machine["machine_id"])["contest_slug"]

    assert where(other) == "next-1"
    assert where(slow) == contest["slug"]
    ended(minutes_ago=30)
    assert where(slow) == "next-1"


def test_考生页的结束时间是本人的(client, app, admin_headers, contest, two_machines, ended):
    slow = two_machines["S101"]
    ended()
    assert extend(client, admin_headers, slow["player_id"], 30).status_code == 200
    preview = client.get("/api/v1/player/preview").json()["contests"]
    assert [item["slug"] for item in preview] == [contest["slug"]]
    assert "extra_minutes" not in preview[0]  # 谁都能看的那一层不透露有人延时
    # 测试客户端都是同一个 IP：页面认的是最近说话的那台
    do_tick(client, slow["token"], [], machine_id=slow["machine_id"])
    page = client.get("/api/v1/player/context").json()
    assert page["player"]["player_no"] == "S101"
    assert page["contest"]["extra_minutes"] == 30
    assert page["contest"]["ends_at"] > preview[0]["ends_at"]


def test_分钟数有上下限(client, admin_headers, two_machines):
    player_id = two_machines["S101"]["player_id"]
    assert extend(client, admin_headers, player_id, -1).status_code == 422
    assert extend(client, admin_headers, player_id, 1441).status_code == 422
    assert extend(client, admin_headers, 999999, 5).status_code == 404


def test_智能评测_考完的人到点即评_延时的人按自己的结束时间():
    now = utcnow()
    common = dict(problem="a", received_at=now - timedelta(seconds=5))
    pairs = [
        PairState(player_id=1, version_id=1, ends_at=now - timedelta(seconds=1), **common),
        PairState(player_id=2, version_id=2, ends_at=now + timedelta(hours=1), **common),
    ]
    picks = decide(
        now=now, pairs=pairs, activity={}, offline=set(),
        clock=ContestClock(ends_at=now - timedelta(seconds=1)),
        thresholds=Thresholds(), queued=0, capacity=1,
    )
    assert [(pick.player_id, pick.reason) for pick in picks] == [(1, CONTEST_END)]
