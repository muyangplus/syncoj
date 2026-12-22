"""换机补发下发过的文件（§4.11）：该补的同一轮就补，取消的不补，也绝不盖掉选手的代码。"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from syncoj_server.models import Contest, DeployTarget, DeployTask, EventLog, utcnow
from syncoj_server.services.deploy_schedule import run_due

from conftest import bind_by_code, done_receipts
from test_code_restore import V1, V2, swap  # noqa: F401
from test_deploy import make_deploy, upload_asset
from test_e2e_agent import build_agent_config, live_server, provision, seeded  # noqa: F401

ADMIN = "/api/v1/admin"


@pytest.fixture()
def send(client, contest, player, admin_headers):
    """返回 ``send(文件名)``：建一条全员下发，返回 ``(asset, task)``。"""

    def make(name: str, data: bytes = b"PDF", **kwargs):
        asset = upload_asset(client, contest, admin_headers, name, data).json()
        response = make_deploy(client, contest, admin_headers, asset["id"], **kwargs)
        assert response.status_code == 200, response.text
        return asset, response.json()

    return make


def receive(client, machine, *assets, files=None) -> None:
    """机器领走作业并报完成。"""
    machine.tick(files or {})
    receipts = done_receipts(client, [a["id"] for a in assets])
    assert machine.tick(files or {}, deploy_done=receipts)["deploy_jobs"] == []


def names(response: dict) -> list:
    return [j["dest"] for j in response["deploy_jobs"]]


def events(app) -> list:
    with app.state.ctx.db.session() as session:
        return list(
            session.execute(
                select(EventLog.message).where(EventLog.category == "deploy_reissued")
            ).scalars()
        )


def test_换机后同一轮补发_补完不再发(app, client, swap, send) -> None:  # noqa: F811
    statement, _ = send("题面.pdf")
    old = swap()
    receive(client, old, statement)
    assert old.tick({})["deploy_jobs"] == [], "没换机不该重发"

    new = swap()
    got = new.tick({})
    assert names(got) == ["exam/题面.pdf"]
    assert len(events(app)) == 1
    receipts = done_receipts(client, [statement["id"]])
    assert new.tick({}, deploy_done=receipts)["deploy_jobs"] == []
    assert new.tick({})["deploy_jobs"] == []
    assert len(events(app)) == 1


def test_已取消的不补发(client, admin_headers, swap, send) -> None:  # noqa: F811
    keep, _ = send("题面.pdf")
    gone, task = send("作废.pdf", b"OLD")
    send("还没收到.pdf", b"NEW", target_kind="all")
    old = swap()
    old.tick({})
    old.tick({}, deploy_done=done_receipts(client, [keep["id"], gone["id"]]))
    # 接口不让取消全部完成的任务；有别人没收到时可以取消，这名选手的目标仍是 done
    with client.app.state.ctx.db.session() as session:
        session.get(DeployTask, task["id"]).cancelled_at = utcnow()
    assert sorted(names(swap().tick({}))) == ["exam/还没收到.pdf", "exam/题面.pdf"]


def test_开考前换机也补发(app, client, contest, swap, send) -> None:  # noqa: F811
    with app.state.ctx.db.session() as session:
        session.get(Contest, contest["id"]).starts_at = utcnow() + timedelta(hours=1)
    statement, _ = send("题面.zip")
    receive(client, swap(), statement)
    assert names(swap().tick({})) == ["exam/题面.zip"]


def test_没到点的定时下发不会因为换机提前发(app, client, admin_headers, contest, swap, send) -> None:  # noqa: F811
    start = utcnow().replace(microsecond=0) + timedelta(hours=1)
    with app.state.ctx.db.session() as session:
        session.get(Contest, contest["id"]).starts_at = start
    statement, _ = send("题面.zip")
    password = upload_asset(client, contest, admin_headers, "password.txt", b"open sesame").json()
    response = client.post(
        "%s/contests/%d/deploy-schedules" % (ADMIN, contest["id"]),
        json={"asset_id": password["id"], "anchor": "start"}, headers=admin_headers,
    )
    assert response.status_code < 300, response.text
    receive(client, swap(), statement)
    new = swap()
    assert names(new.tick({})) == ["exam/题面.zip"]
    assert len(run_due(app.state.ctx, start)) == 1
    assert "password.txt" in names(new.tick({})), "到点照常发给新机器"


def test_与选手代码同名的不补发(app, client, swap, send) -> None:  # noqa: F811
    template, _ = send("a.cpp", V1, dest_dir="{player_no}/a")
    statement, _ = send("题面.pdf")
    old = swap()
    receive(client, old, template, statement, files={"a/a.cpp": V1})
    old.submit({"a/a.cpp": V2})  # 选手在模板上写了代码

    new = swap()
    got = new.tick({})
    assert names(got) == ["exam/题面.pdf"]
    assert [f["path"] for f in got["code_restore"]] == ["a/a.cpp"]
    assert "1 个与选手代码同名" in events(app)[0]
    # 恢复好之后选手自己删掉：不会又冒出一份模板
    new.tick({"a/a.cpp": V2}, deploy_done=done_receipts(client, [statement["id"]]))
    assert new.tick({})["deploy_jobs"] == []


def test_新机器上刚写的同名文件也不盖(client, swap, send) -> None:  # noqa: F811
    template, _ = send("a.cpp", V1, dest_dir="{player_no}/a")
    receive(client, swap(), template)
    assert swap().tick({"a/a.cpp": V2})["deploy_jobs"] == []


def test_上一台失败的换机后重新来过(app, client, swap, send) -> None:  # noqa: F811
    send("题面.pdf")
    old = swap()
    target_id = old.tick({})["deploy_jobs"][0]["target_id"]
    for _ in range(5):
        got = old.tick({}, deploy_failed=[{"target_id": target_id, "reason": "磁盘已满"}])
    assert got["deploy_jobs"] == []
    assert names(swap().tick({})) == ["exam/题面.pdf"]
    with app.state.ctx.db.session() as session:
        target = session.get(DeployTarget, target_id)
        assert (target.failure_count, target.last_error) == (0, None)


def test_升级前收到的先认下当时的机器(app, client, swap, send) -> None:  # noqa: F811
    statement, _ = send("题面.pdf")
    old = swap()
    receive(client, old, statement)
    with app.state.ctx.db.session() as session:
        session.execute(select(DeployTarget)).scalar_one().machine_key = None
    assert old.tick({})["deploy_jobs"] == []
    assert names(swap().tick({})) == ["exam/题面.pdf"]


def test_真实Agent换机后文件落到新机器(workdir: Path, live_server: str, seeded: dict, client, admin_headers) -> None:  # noqa: F811
    from syncoj_agent.main import Agent
    from syncoj_agent.state import load_credential

    asset = upload_asset(client, seeded["contest"], admin_headers, "题面.pdf", b"PDF" * 1000).json()
    task = make_deploy(client, seeded["contest"], admin_headers, asset["id"]).json()
    previous = None
    for name in ("old", "new"):
        base = workdir / name
        base.mkdir()
        config = build_agent_config(base, live_server, seeded, base / "S", machine_id="machine-" + name)
        config.machine_uuid_file = base / "machine_uuid"
        config.deploy_root = base / "desktop"
        config.deploy_root.mkdir()
        if previous is not None:
            gone = client.delete("%s/agents/%d/bind" % (ADMIN, previous), headers=admin_headers)
            assert gone.status_code == 200, gone.text
        provision(config)
        agent = Agent(config)
        bind_by_code(
            client, admin_headers, load_credential(config.credential_path).pair_code, seeded["entry"]["id"]
        )
        agent.cycle()
        agent.cycle()
        agent.client.close()
        previous = agent._credential.agent_id
        assert (config.deploy_root / "exam" / "题面.pdf").read_bytes() == b"PDF" * 1000
        detail = client.get("%s/deploys/%d" % (ADMIN, task["id"]), headers=admin_headers).json()
        assert detail["status"] == "done"
