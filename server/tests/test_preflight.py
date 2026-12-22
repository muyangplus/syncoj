"""开考前检查（§4.13）：离线、未配对、磁盘不足、版本落后的机器，没有机器的选手，缺数据包的题。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from conftest import do_tick, enroll_machine

from syncoj_server.models import Agent, AgentRelease, Problem, utcnow
from syncoj_server.services.preflight import is_outdated

ADMIN = "/api/v1/admin"
GB = 1024 ** 3


def check(client, headers, contest) -> dict:
    response = client.get("%s/contests/%d/preflight" % (ADMIN, contest["id"]), headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def beat(client, machine, **kwargs) -> dict:
    return do_tick(client, machine["token"], [], machine_id=machine["machine_id"], **kwargs)


def add_release(app, version: str, **fields) -> None:
    with app.state.ctx.db.session() as session:
        session.add(AgentRelease(
            version=version, sha256="0" * 64, size=1, signature="x",
            **{"published_at": utcnow(), **fields},
        ))


def test_一切正常时三个列表都空(client, admin_headers, contest, enrolled) -> None:
    beat(client, enrolled)
    body = check(client, admin_headers, contest)
    assert (body["player_count"], body["machine_count"]) == (1, 1)
    assert body["machines"] == body["players_without_machine"] == body["problems"] == []
    assert body["latest_agent_version"] is None


def test_场次还是草稿也能看出在线与磁盘(client, admin_headers, contest, enrolled) -> None:
    client.patch("%s/contests/%d" % (ADMIN, contest["id"]), json={"status": "draft"}, headers=admin_headers)
    assert beat(client, enrolled, stats={"disk_free": GB // 2})["bound"] is False

    body = check(client, admin_headers, contest)
    [row] = body["machines"]
    assert row["online"] is True and row["player_no"] == "S001"
    assert row["issues"] == ["low_disk"] and row["disk_free"] == GB // 2

    # 清理出空间后下一次心跳就消失
    beat(client, enrolled, stats={"disk_free": 2 * GB})
    assert check(client, admin_headers, contest)["machines"] == []


def test_心跳停了算离线(app, client, admin_headers, contest, enrolled) -> None:
    beat(client, enrolled)
    with app.state.ctx.db.session() as session:
        session.query(Agent).one().last_seen_at = utcnow() - timedelta(minutes=10)
    body = check(client, admin_headers, contest)
    assert body["offline_count"] == 1
    assert body["machines"][0]["issues"] == ["offline"]

    # 正在下载大文件：没有心跳，但不算离线
    app.state.ctx.registry.note_download(body["machines"][0]["agent_id"])
    assert check(client, admin_headers, contest)["machines"] == []


def test_未配对只列在线的_并列出没有机器的选手(
    app, client, admin_headers, contest, player, bootstrap_key
) -> None:
    here = enroll_machine(client, bootstrap_key, hostname="pc-here")
    gone = enroll_machine(client, bootstrap_key, hostname="pc-gone")
    beat(client, here)
    with app.state.ctx.db.session() as session:
        row = session.query(Agent).filter_by(machine_id=gone["machine_id"]).one()
        row.last_seen_at = utcnow() - timedelta(days=30)

    body = check(client, admin_headers, contest)
    assert [(m["hostname"], m["issues"]) for m in body["machines"]] == [("pc-here", ["unpaired"])]
    assert body["unpaired_count"] == 1 and body["machine_count"] == 0
    assert [p["player_no"] for p in body["players_without_machine"]] == ["S001"]


def test_版本落后按已铺开且未撤回的版本算(app, client, admin_headers, contest, enrolled) -> None:
    beat(client, enrolled, agent_version="0.9.0")
    add_release(app, "0.10.0")
    add_release(app, "0.11.0", yanked_at=utcnow())
    add_release(app, "0.12.0", published_at=None)

    body = check(client, admin_headers, contest)
    assert body["latest_agent_version"] == "0.10.0"
    assert body["outdated_count"] == 1 and body["machines"][0]["issues"] == ["outdated"]

    beat(client, enrolled, agent_version="0.10.0")
    assert check(client, admin_headers, contest)["machines"] == []


@pytest.mark.parametrize("version,latest,expected", [
    ("0.9.0", "0.10.0", True), ("0.10.0", "0.10.0", False), ("0.11.0", "0.10.0", False),
    (None, "0.10.0", False), ("0.9.0", None, False),
])
def test_版本比较(version, latest, expected) -> None:
    assert is_outdated(version, latest) is expected


def test_缺数据包只看自带评测的题(app, client, admin_headers, contest) -> None:
    with app.state.ctx.db.session() as session:
        for index, (ident, mode, sha) in enumerate([
            ("outer", "external", None), ("empty", "builtin", None), ("lost", "builtin", "f" * 64),
        ]):
            session.add(Problem(contest_id=contest["id"], ident=ident, order_index=index,
                                judge_mode=mode, testdata_sha256=sha))
    body = check(client, admin_headers, contest)
    assert [(p["ident"], p["issue"]) for p in body["problems"]] == [("empty", "missing"), ("lost", "lost")]
    assert body["problem_count"] == 3


def test_场次不存在与未登录(client, admin_headers) -> None:
    assert client.get("%s/contests/999/preflight" % ADMIN, headers=admin_headers).status_code == 404
    assert client.get("%s/contests/999/preflight" % ADMIN).status_code == 401
