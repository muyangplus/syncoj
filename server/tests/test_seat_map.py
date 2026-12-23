"""座位图（§4.14）：座位号怎么拆成位置，以及每个座位上的机器状态。"""

from __future__ import annotations

import time
from datetime import timedelta

import pytest
from conftest import do_tick

from syncoj_server.models import Agent, utcnow
from syncoj_server.services.seat_map import Spot, parse_seat

ADMIN = "/api/v1/admin"


@pytest.mark.parametrize("raw,expected", [
    ("A12", Spot("", "A", 12)),
    ("a-03", Spot("", "A", 3)),
    ("Ａ１２", Spot("", "A", 12)),
    ("3-5", Spot("", "3", 5)),
    ("03-05", Spot("", "3", 5)),
    ("3排5座", Spot("", "3", 5)),
    ("第3排 第5列", Spot("", "3", 5)),
    ("机房2 A排7号", Spot("机房2", "A", 7)),
    ("12", Spot("", "", 12)),
    ("12号", Spot("", "", 12)),
    ("12A", Spot("", "12", 1)),
    ("机房1-A12", Spot("机房1", "A", 12)),
    ("机房A12", Spot("机房", "A", 12)),
    ("机房1-12", Spot("机房1", "", 12)),
    ("机房12", Spot("机房", "", 12)),
    ("一机房-3-5", Spot("一机房", "3", 5)),
    ("1-3-5", Spot("1", "3", 5)),
    (None, None), ("", None), ("  ", None), ("靠窗", None), ("20261223001", None),
])
def test_座位号拆成位置(raw, expected) -> None:
    assert parse_seat(raw) == expected


def seats(client, headers, contest) -> dict:
    response = client.get("%s/contests/%d/seats" % (ADMIN, contest["id"]), headers=headers)
    assert response.status_code == 200, response.text
    return {row["player_no"]: row for row in response.json()["seats"]}


def beat(client, machine, **kwargs) -> None:
    kwargs.setdefault("ts", int(time.time()))
    do_tick(client, machine["token"], [], machine_id=machine["machine_id"], **kwargs)


def test_座位带上机器状态(app, client, admin_headers, contest, enrolled) -> None:
    added = client.post(
        "%s/contests/%d/players" % (ADMIN, contest["id"]), headers=admin_headers,
        json=[
            {"player_no": "S002", "seat": "靠窗"}, {"player_no": "S003"},
            {"player_no": "S004", "seat": "B2"}, {"player_no": "S005", "seat": "b-02"},
        ],
    )
    assert added.status_code == 200, added.text
    client.post(
        "%s/contests/%d/problems" % (ADMIN, contest["id"]), headers=admin_headers,
        json=[{"ident": "t1", "title": "求和"}],
    ).raise_for_status()
    beat(client, enrolled)
    rows = seats(client, admin_headers, contest)
    assert (rows["S001"]["row"], rows["S001"]["number"], rows["S001"]["issues"]) == ("A", 1, [])
    assert rows["S001"]["online"] is True
    assert (rows["S001"]["submitted"], rows["S001"]["problems"]) == (0, 1)
    assert rows["S002"]["issues"] == ["no_machine"]
    assert [rows[no]["seat_issue"] for no in ("S001", "S002", "S003", "S004", "S005")] == [
        None, "unreadable", "empty", "duplicate", "duplicate",
    ]

    beat(client, enrolled, ts=int(time.time()) - 300, stats={"disk_free": 1, "last_error": "写不进去"})
    row = seats(client, admin_headers, contest)["S001"]
    assert row["issues"] == ["error", "low_disk", "clock"] and row["last_error"] == "写不进去"

    beat(client, enrolled)
    with app.state.ctx.db.session() as session:
        session.query(Agent).one().last_seen_at = utcnow() - timedelta(minutes=10)
    assert seats(client, admin_headers, contest)["S001"]["issues"] == ["offline"]


def test_场次不存在(client, admin_headers) -> None:
    assert client.get("%s/contests/999/seats" % ADMIN, headers=admin_headers).status_code == 404
