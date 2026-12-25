"""远程操作考试机（§7.12）：派作业、收回执、比赛中要确认、只能启动清单里的程序。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from syncoj_server.models import EventLog, MachineAction, utcnow

from conftest import do_tick, enroll_machine, new_machine_id
from test_code_restore import Machine
from test_diagnostics import gzip_json, make_bundle, upload

URL = "/api/v1/admin/machine-actions"
APPS = [{"id": "code", "name": "编辑器"}, {"id": "gedit", "name": "gedit"}]


@pytest.fixture()
def act(client, admin_headers):
    def send(kind, *agent_ids, **extra):
        body = dict(kind=kind, agent_ids=list(agent_ids), **extra)
        return client.post(URL, json=body, headers=admin_headers)
    return send


@pytest.fixture()
def spare(client, bootstrap_key):
    """一台没配对的机器。"""
    machine_id = new_machine_id()
    data = enroll_machine(client, bootstrap_key, machine_id=machine_id)
    data["machine_id"] = machine_id
    return data


@pytest.fixture()
def seated(client, admin_headers, bootstrap_key, roster_entry, player):
    """正在比赛的选手的机器（conftest 的场次是 running）。"""
    return Machine(client, admin_headers, bootstrap_key, roster_entry["id"])


def tick(client, machine, **kwargs):
    return do_tick(client, machine["token"], [], machine_id=machine["machine_id"], **kwargs)


def row_of(client, admin_headers, agent_id):
    page = client.get(URL + "/machines", headers=admin_headers).json()
    return next(item for item in page["items"] if item["agent_id"] == agent_id)


def age(app, seconds):
    with app.state.ctx.db.session() as session:
        for row in session.execute(select(MachineAction)).scalars():
            row.expires_at = utcnow() - timedelta(seconds=seconds)


def test_没配对的机器也能打开考生页并收到回执(client, admin_headers, act, spare) -> None:
    assert tick(client, spare)["machine_actions"] == []
    response = act("open_player", spare["agent_id"])
    assert response.status_code == 200, response.text
    assert row_of(client, admin_headers, spare["agent_id"])["last_action"]["state"] == "pending"

    got = tick(client, spare)
    job = got["machine_actions"][0]
    assert set(job) == {"id", "kind", "app", "player_port"}, "加字段前先想清楚边界（§7.12）"
    assert (job["kind"], job["app"]) == ("open_player", None)
    # 没回执（那一轮响应丢了）就原样再派；有回执就不再派
    assert tick(client, spare)["machine_actions"] == [job]
    report = [{"id": job["id"], "ok": True, "detail": "http://10.0.0.1/player"}]
    assert tick(client, spare, action_report=report)["machine_actions"] == []
    last = row_of(client, admin_headers, spare["agent_id"])["last_action"]
    assert (last["state"], last["detail"]) == ("done", "http://10.0.0.1/player")


def test_失败的回执显示原因并记审计(app, client, admin_headers, act, spare) -> None:
    act("open_player", spare["agent_id"])
    job = tick(client, spare)["machine_actions"][0]
    tick(client, spare, action_report=[{"id": job["id"], "ok": False, "detail": "没有选手登录桌面"}])
    last = row_of(client, admin_headers, spare["agent_id"])["last_action"]
    assert (last["state"], last["detail"]) == ("failed", "没有选手登录桌面")
    with app.state.ctx.db.session() as session:
        events = session.execute(
            select(EventLog).where(EventLog.category == "machine_action").order_by(EventLog.id)
        ).scalars().all()
        assert [event.level for event in events] == ["info", "warning"]
        assert "admin" in events[0].message and "没有选手登录桌面" in events[1].message


def test_别的机器不能替它回执(client, admin_headers, bootstrap_key, act, spare) -> None:
    other = enroll_machine(client, bootstrap_key, machine_id="other-machine")
    act("open_player", spare["agent_id"])
    job = tick(client, spare)["machine_actions"][0]
    do_tick(client, other["token"], [], machine_id="other-machine",
            action_report=[{"id": job["id"], "ok": True, "detail": ""}])
    assert row_of(client, admin_headers, spare["agent_id"])["last_action"]["state"] == "pending"


def test_过期的不再派(app, client, admin_headers, act, spare) -> None:
    act("open_player", spare["agent_id"])
    age(app, 1)
    assert tick(client, spare)["machine_actions"] == [], "机器一小时后才开机，不该突然弹窗口"
    last = row_of(client, admin_headers, spare["agent_id"])["last_action"]
    assert (last["state"], last["detail"]) == ("expired", "机器一直没有上线")
    # 再点一次照常能用，旧的那条收掉
    act("open_player", spare["agent_id"])
    assert len(tick(client, spare)["machine_actions"]) == 1
    with app.state.ctx.db.session() as session:
        assert len(session.execute(select(MachineAction)).scalars().all()) == 1


def test_正在比赛的机器要确认(client, admin_headers, act, seated, spare) -> None:
    row = row_of(client, admin_headers, seated.agent_id)
    assert row["running_contest"] == "校内模拟赛" and row["player_no"]
    response = act("open_player", seated.agent_id, spare["agent_id"])
    assert response.status_code == 409
    assert response.json()["code"] == "machine_in_contest"
    assert response.json()["details"] == {"count": 1}
    assert tick(client, spare)["machine_actions"] == [], "没确认之前一台都不动"

    assert act("open_player", seated.agent_id, during_contest=True).status_code == 200
    assert [job["kind"] for job in seated.tick()["machine_actions"]] == ["open_player"]
    # 取调试信息不碰选手的屏幕，不用确认
    assert act("diagnostics", seated.agent_id).status_code == 200
    assert seated.tick()["diagnostics_request"] is True


def test_只能启动机器自己报过的程序(client, admin_headers, act, seated, spare) -> None:
    assert act("launch_app", spare["agent_id"], app_id="code").json()["code"] == "app_not_installed"
    upload(client, spare["token"], gzip_json(make_bundle(apps=APPS)))
    page = client.get(URL + "/apps", headers=admin_headers).json()
    assert page["items"] == [
        {"id": "gedit", "name": "gedit", "agent_ids": [spare["agent_id"]]},
        {"id": "code", "name": "编辑器", "agent_ids": [spare["agent_id"]]},
    ]
    for app_id in ("/bin/sh", "code; id", "firefox"):
        response = act("launch_app", spare["agent_id"], app_id=app_id)
        assert (response.status_code, response.json()["code"]) == (409, "app_not_installed")

    # 没装的那台跳过：它正在比赛也就不用确认
    response = act("launch_app", spare["agent_id"], seated.agent_id, app_id="code")
    assert response.status_code == 200 and "1 台" in response.json()["detail"]
    assert seated.tick()["machine_actions"] == []
    job = tick(client, spare)["machine_actions"][0]
    assert (job["kind"], job["app"], job["player_port"]) == ("launch_app", "code", None)


@pytest.mark.parametrize("apps", [
    None, "x", {"id": "a"}, [None, 1, {"id": 1, "name": "x"}, {"id": "", "name": "x"}, {"id": "x" * 201, "name": "x"}],
])
def test_清单形状不对就当没有(client, admin_headers, spare, apps) -> None:
    upload(client, spare["token"], gzip_json(make_bundle(apps=apps)))
    assert client.get(URL + "/apps", headers=admin_headers).json()["items"] == []


@pytest.mark.parametrize("body", [
    {"kind": "shell", "agent_ids": [1]},
    {"kind": "open_player", "agent_ids": []},
])
def test_请求不合法(client, admin_headers, body) -> None:
    assert client.post(URL, json=body, headers=admin_headers).status_code == 422


def test_要登录且机器要在台账里(client, act) -> None:
    assert client.post(URL, json={"kind": "open_player", "agent_ids": [1]}).status_code == 401
    assert client.get(URL + "/machines").status_code == 401
    assert act("open_player", 999).json()["code"] == "agent_not_found"


def test_公开端口开着才告诉机器(app, client, act, spare) -> None:
    app.state.public_port = 8080
    act("open_player", spare["agent_id"])
    assert tick(client, spare)["machine_actions"][0]["player_port"] == 8080
