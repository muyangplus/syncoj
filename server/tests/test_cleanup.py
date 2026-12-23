"""考后清理考试机（§4.17）：结束后才能清、机器核对过才删、没收齐的等教师决定。"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from syncoj_server.models import Agent, MachineCleanup, SourceFile

from conftest import sha256_of
from test_code_restore import ADMIN, OTHER, V1, V2, Machine, live_files, swap  # noqa: F401
from test_e2e_agent import live_server, seeded, start_agent  # noqa: F401


class Admin:
    def __init__(self, client, headers, contest) -> None:
        self.client, self.headers, self.contest = client, headers, contest
        self.base = "%s/contests/%d" % (ADMIN, contest["id"])

    def status(self, value: str) -> None:
        response = self.client.patch(self.base, json={"status": value}, headers=self.headers)
        assert response.status_code == 200, response.text

    def post(self, path: str, body=None):
        return self.client.post(ADMIN + path, json=body or {}, headers=self.headers)

    def start(self, **body):
        body.setdefault("confirm", self.contest["name"])
        return self.post("/contests/%d/cleanup" % self.contest["id"], body)

    def rows(self) -> list:
        response = self.client.get(self.base + "/cleanup", headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()["machines"]

    def problem(self, ident: str) -> None:
        response = self.client.post(self.base + "/problems", json=[{"ident": ident}], headers=self.headers)
        assert response.status_code in (200, 201), response.text


@pytest.fixture()
def admin(client, admin_headers, contest) -> Admin:
    return Admin(client, admin_headers, contest)


def blocked(job: dict, *files) -> list:
    return [{
        "id": job["id"], "state": "blocked", "unsaved_total": len(files),
        "unsaved": [
            {"path": path, "sha256": sha256_of(data), "size": len(data), "kind": kind}
            for path, data, kind in files
        ],
    }]


def test_结束后才能清理且要输入场次名称(admin: Admin, swap) -> None:
    machine = swap()
    machine.submit({"a/a.cpp": V1})
    assert admin.start().json()["code"] == "contest_not_finished"
    admin.status("closed")
    assert admin.start(confirm="别的").status_code == 400
    [row] = admin.rows()
    assert (row["state"], row["stored_files"], row["missing_files"], row["online"]) == ("none", 1, 0, True)
    assert machine.tick()["cleanup_jobs"] == []

    assert admin.start().status_code == 200
    reply = machine.tick()
    [job] = reply["cleanup_jobs"]
    assert (job["player_no"], job["contest_slug"]) == ("S001", admin.contest["slug"])
    assert job["saved"] == [sha256_of(V1)] and ".cpp" in job["extensions"]
    assert reply["next_tick_seconds"] == 2

    done = [{"id": job["id"], "state": "done", "removed_files": 3, "removed_bytes": 99}]
    assert machine.tick(cleanup_report=done)["cleanup_jobs"] == []
    [row] = admin.rows()
    assert (row["state"], row["removed_files"], row["removed_bytes"]) == ("done", 3, 99)
    assert admin.start().json()["code"] == "nothing_to_clean", "已清理的不会再清一次"
    assert admin.start(agent_ids=[machine.agent_id]).status_code == 200, "点名的可以"


def test_没回收的代码要逐台同意且只放行那几份(admin: Admin, swap) -> None:
    admin.problem("a")
    machine = swap()
    machine.submit({"a/a.cpp": V1})
    admin.status("closed")
    admin.start()
    [job] = machine.tick()["cleanup_jobs"]
    report = blocked(job, ("a/a.cpp", V2, "code"), ("gen.cpp", OTHER, "code"))
    assert machine.tick(cleanup_report=report)["cleanup_jobs"] == []
    [row] = admin.rows()
    assert row["state"] == "blocked"
    assert [(f["path"], f["extra"]) for f in row["unsaved"]] == [("a/a.cpp", False), ("gen.cpp", True)]

    path = "/cleanups/%d/allow" % row["id"]
    assert admin.post(path, {"confirm": "S002"}).status_code == 400
    assert admin.post(path, {"confirm": "S001"}).status_code == 200
    assert admin.post(path, {"confirm": "S001"}).json()["code"] == "cleanup_not_blocked"
    [job] = machine.tick()["cleanup_jobs"]
    assert set(job["saved"]) == {sha256_of(V1), sha256_of(V2), sha256_of(OTHER)}


def test_勾选其他文件一并删除时只拦符合题目预设的代码(admin: Admin, swap) -> None:
    admin.problem("a")
    machine = swap()
    machine.submit({"a/a.cpp": V1})
    admin.status("closed")
    admin.start(discard_extras=True)
    [job] = machine.tick()["cleanup_jobs"]
    extras = [("gen.cpp", OTHER, "code"), ("题面.zip", b"edited", "deploy")]
    # 只有其他文件：同一轮就放行、重新派发
    [job] = machine.tick(cleanup_report=blocked(job, *extras))["cleanup_jobs"]
    assert {sha256_of(OTHER), sha256_of(b"edited")} <= set(job["saved"])
    machine.tick(cleanup_report=blocked(job, ("a/a.cpp", V2, "code")))
    [row] = admin.rows()
    assert row["state"] == "blocked" and [f["path"] for f in row["unsaved"]] == ["a/a.cpp"]


def test_场次没配题目时所有代码都要紧(admin: Admin, swap) -> None:
    machine = swap()
    machine.submit({"a/a.cpp": V1})
    admin.status("closed")
    admin.start(discard_extras=True)
    [job] = machine.tick()["cleanup_jobs"]
    machine.tick(cleanup_report=blocked(job, ("gen.cpp", OTHER, "code")))
    assert admin.rows()[0]["state"] == "blocked"


def test_服务端内容丢了就不算收齐(app, admin: Admin, swap) -> None:
    machine = swap()
    machine.submit({"a/a.cpp": V1})
    admin.status("closed")
    admin.start()
    app.state.ctx.blobs.path_for(sha256_of(V1)).unlink()
    assert machine.tick()["cleanup_jobs"][0]["saved"] == []


def test_换下来的旧机器也能清理(admin: Admin, swap) -> None:
    old = swap()
    old.submit({"a/a.cpp": V1})
    new = swap()
    new.tick({"a/a.cpp": V1})
    admin.status("closed")
    assert {row["agent_id"] for row in admin.rows()} == {old.agent_id, new.agent_id}
    admin.start()
    assert old.tick()["cleanup_jobs"] and new.tick()["cleanup_jobs"]


def test_机器进入场次后没执行的清理作废(admin: Admin, swap) -> None:
    machine = swap()
    machine.submit({"a/a.cpp": V1})
    admin.status("closed")
    admin.start()
    admin.status("running")
    assert machine.tick({"a/a.cpp": V1})["cleanup_jobs"] == []
    [row] = admin.rows()
    assert row["state"] == "cancelled" and "已进入场次" in row["error"]
    admin.status("closed")
    assert machine.tick()["cleanup_jobs"] == []


def test_同一考号正在另一场里考时先不清理(admin: Admin, client, admin_headers, swap) -> None:
    """机器同时落在两场里、需要指定场次：它没有身份，但选手目录里是正在写的代码。"""
    machine = swap()
    machine.submit({"a/a.cpp": V1})
    admin.status("closed")
    admin.start()
    others = []
    for slug in ("b", "c"):
        made = client.post(ADMIN + "/contests", json={"slug": slug, "name": slug}, headers=admin_headers).json()
        client.post("%s/contests/%d/players" % (ADMIN, made["id"]), json=[{"player_no": "S001"}], headers=admin_headers)
        client.patch("%s/contests/%d" % (ADMIN, made["id"]), json={"status": "running"}, headers=admin_headers)
        others.append(made)
    reply = machine.tick()
    assert reply["bound"] is False and reply["cleanup_jobs"] == []
    assert "进行中" in admin.rows()[0]["error"]
    for made in others:
        client.patch("%s/contests/%d" % (ADMIN, made["id"]), json={"status": "closed"}, headers=admin_headers)
    assert machine.tick()["cleanup_jobs"]


def test_取消与别的机器的回执(app, admin: Admin, swap) -> None:
    machine = swap()
    machine.submit({"a/a.cpp": V1})
    admin.status("closed")
    admin.start()
    [job] = machine.tick()["cleanup_jobs"]
    assert admin.post("/contests/%d/cleanup/cancel" % admin.contest["id"]).status_code == 200
    assert machine.tick()["cleanup_jobs"] == []
    machine.tick(cleanup_report=[{"id": job["id"] + 99, "state": "done"}])
    assert admin.rows()[0]["state"] == "cancelled"
    # 取消晚了一步：已经删掉的要如实显示
    machine.tick(cleanup_report=[{"id": job["id"], "state": "done", "removed_files": 1}])
    assert admin.rows()[0]["state"] == "done"


def test_旧版机器没有回音时提示升级(admin: Admin, swap) -> None:
    machine = swap()
    machine.submit({"a/a.cpp": V1})
    admin.status("closed")
    admin.start()
    for _ in range(10):
        assert machine.tick()["next_tick_seconds"] == 2
    assert machine.tick()["next_tick_seconds"] == 30
    assert "升级" in admin.rows()[0]["error"]


def test_删了一半失败后重新打开也不算选手删除(app, admin: Admin, swap) -> None:
    machine = swap()
    machine.submit({"a/a.cpp": V1, "b/b.cpp": V2})
    player = {"id": admin.rows()[0]["player_id"]}
    admin.status("closed")
    admin.start()
    [job] = machine.tick()["cleanup_jobs"]
    machine.tick(cleanup_report=[{"id": job["id"], "state": "failed", "removed_files": 1, "reason": "占用"}])
    assert admin.rows()[0]["state"] == "failed"
    admin.status("running")
    reply = machine.tick({"b/b.cpp": V2})
    assert [item["path"] for item in reply["code_restore"]] == ["a/a.cpp"]
    assert set(live_files(app, player)) == {"a/a.cpp", "b/b.cpp"}


def test_清理后重开同一考号的另一场也会恢复(app, admin: Admin, client, admin_headers, swap) -> None:
    """两场用的是同一个选手目录，清理后一场时前一场的代码也没了。"""
    machine = swap()
    machine.submit({"a/a.cpp": V1})
    first = {"id": admin.rows()[0]["player_id"]}
    admin.status("closed")
    made = client.post(ADMIN + "/contests", json={"slug": "pm", "name": "下午"}, headers=admin_headers).json()
    client.post("%s/contests/%d/players" % (ADMIN, made["id"]), json=[{"player_no": "S001"}], headers=admin_headers)
    second = Admin(client, admin_headers, made)
    second.status("running")
    machine.submit({"a/a.cpp": V1})
    second.status("closed")
    second.start()
    [job] = machine.tick()["cleanup_jobs"]
    machine.tick(cleanup_report=[{"id": job["id"], "state": "done", "removed_files": 1}])
    admin.status("running")
    assert [item["path"] for item in machine.tick({})["code_restore"]] == ["a/a.cpp"]
    assert set(live_files(app, first)) == {"a/a.cpp"}


def test_真实Agent清理后重新打开场次会恢复(
    app, admin: Admin, workdir: Path, live_server, seeded, client, admin_headers,
) -> None:
    from syncoj_agent.main import Agent as RealAgent

    code = workdir / "deploy" / "S001"
    (code / "a").mkdir(parents=True)
    (code / "a" / "a.cpp").write_bytes(V1)
    config, agent = start_agent(
        workdir, live_server, seeded, client, admin_headers, code,
        scan_root=workdir / "deploy" / "{player_no}",
    )
    asset = client.post(
        admin.base + "/assets", headers=admin_headers, files={"file": ("题面.txt", b"statement")},
        data={"kind": "statement"},
    )
    assert asset.status_code in (200, 201), asset.text
    made = client.post(
        admin.base + "/deploys", headers=admin_headers,
        json={"asset_id": asset.json()["id"], "target_kind": "all", "dest_dir": ""},
    )
    assert made.status_code in (200, 201), made.text
    for _ in range(3):
        agent.cycle()
    statement = workdir / "deploy" / "题面.txt"
    assert statement.read_bytes() == b"statement"

    admin.status("closed")
    (code / "late.cpp").write_bytes(OTHER)  # 结束之后才写的：没有回收
    admin.start()
    for _ in range(3):
        agent.cycle()
    assert admin.rows()[0]["state"] == "blocked" and statement.exists() and (code / "a" / "a.cpp").exists()

    admin.post("/cleanups/%d/allow" % admin.rows()[0]["id"], {"confirm": "S001"})
    for _ in range(3):
        agent.cycle()
    [row] = admin.rows()
    assert row["state"] == "done" and row["removed_files"] == 3, row
    assert not code.exists() and not statement.exists()

    # 重新打开：不判成选手删除，代码与题面都回来
    admin.status("running")
    for _ in range(4):
        agent.cycle()
    agent.client.close()
    assert (code / "a" / "a.cpp").read_bytes() == V1 and statement.exists()
    assert set(live_files(app, seeded["player"])) == {"a/a.cpp"}
