"""换机恢复代码（§4.11）：换了机器自动把已回收的代码发过去，且绝不盖掉选手新写的内容。"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from syncoj_server.models import Contest, SourceFile, utcnow

from conftest import (
    agent_headers,
    bind_by_code,
    do_tick,
    enroll_machine,
    new_machine_id,
    scan_entry,
    sha256_of,
)
from test_e2e_agent import build_agent_config, live_server, provision, seeded  # noqa: F401

ADMIN = "/api/v1/admin"
V1, V2, OTHER = b"int main(){}\n", b"int main(){return 0;}\n", b"// new\n"


class Machine:
    def __init__(self, client, admin_headers, key, entry_id) -> None:
        self.client, self.id = client, new_machine_id()
        data = enroll_machine(client, key, machine_id=self.id)
        self.token, self.agent_id = data["token"], data["agent_id"]
        self.admin_headers = admin_headers
        bind_by_code(client, admin_headers, data["pair_code"], entry_id)

    def tick(self, files=None, **kwargs) -> dict:
        entries = [scan_entry(path, data) for path, data in (files or {}).items()]
        return do_tick(self.client, self.token, entries, machine_id=self.id, **kwargs)

    def submit(self, files) -> None:
        for path in self.tick(files)["need_upload"]:
            response = self.client.post(
                "/api/v1/agent/files", headers=agent_headers(self.token),
                data={"path": path, "sha256": sha256_of(files[path])},
                files={"file": (path.rsplit("/", 1)[-1], files[path])},
            )
            assert response.status_code == 200, response.text

    def fetch(self, data: bytes):
        return self.client.get(
            "/api/v1/agent/code/" + sha256_of(data), headers=agent_headers(self.token)
        )

    def unbind(self) -> None:
        response = self.client.delete(
            "%s/agents/%d/bind" % (ADMIN, self.agent_id), headers=self.admin_headers
        )
        assert response.status_code == 200, response.text


@pytest.fixture()
def swap(client, admin_headers, bootstrap_key, player, roster_entry):
    """返回 ``new()``：解绑上一台（如果有），配上一台新的。"""
    machines = []

    def new() -> Machine:
        if machines:
            machines[-1].unbind()
        machines.append(Machine(client, admin_headers, bootstrap_key, roster_entry["id"]))
        return machines[-1]

    return new


def state_of(client, admin_headers, player) -> dict:
    page = client.get(
        "%s/contests/%d/players" % (ADMIN, player["contest_id"]), headers=admin_headers
    ).json()
    return next(p for p in page["items"] if p["id"] == player["id"])["code_restore"]


def live_files(app, player) -> dict:
    with app.state.ctx.db.session() as session:
        return {
            f.rel_path: f.sha256
            for f in session.execute(
                select(SourceFile).where(
                    SourceFile.player_id == player["id"], SourceFile.deleted_at.is_(None)
                )
            ).scalars()
        }


def job(path: str, data: bytes, replaces=None) -> dict:
    return {
        "path": path, "sha256": sha256_of(data), "size": len(data),
        "replaces": sha256_of(replaces) if replaces is not None else None,
    }


def test_换机后自动派发且不把代码判成已删除(app, client, admin_headers, player, swap) -> None:
    old = swap()
    old.submit({"a/a.cpp": V1, "b/b.cpp": V2})
    assert old.tick({"a/a.cpp": V1, "b/b.cpp": V2})["code_restore"] == [], "没换机不该恢复"

    new = swap()
    got = new.tick({}, scan_complete=True)
    assert got["code_restore"] == [job("a/a.cpp", V1), job("b/b.cpp", V2)]
    assert set(live_files(app, player)) == {"a/a.cpp", "b/b.cpp"}, "新机器的空目录被当成选手删光了"
    assert new.fetch(V1).content == V1

    got = new.tick({"a/a.cpp": V1})
    assert got["code_restore"] == [job("b/b.cpp", V2)]
    assert state_of(client, admin_headers, player)["restored"] == 1

    assert new.tick({"a/a.cpp": V1, "b/b.cpp": V2})["code_restore"] == []
    state = state_of(client, admin_headers, player)
    assert (state["status"], state["trigger"], state["restored"]) == ("done", "auto", 2)
    assert new.fetch(V1).status_code == 403, "恢复完就不再给取"

    # 恢复结束之后，选手自己删掉的照常算删除
    new.tick({"a/a.cpp": V1})
    assert set(live_files(app, player)) == {"a/a.cpp"}


def test_新机器上已写的内容保留并照常回收(client, admin_headers, player, swap) -> None:
    swap().submit({"a/a.cpp": V1, "b/b.cpp": V2})
    got = swap().tick({"a/a.cpp": OTHER})
    assert got["code_restore"] == [job("b/b.cpp", V2)]
    assert got["need_upload"] == ["a/a.cpp"]
    assert state_of(client, admin_headers, player)["kept"] == 1


def test_新机器上同名文件超过大小上限算保留(app, client, admin_headers, player, swap) -> None:
    swap().submit({"a/a.cpp": V1})
    got = swap().tick({}, stats={"scan_oversize": ["a/a.cpp"]})
    assert got["code_restore"] == []
    assert state_of(client, admin_headers, player)["kept"] == 1
    assert "a/a.cpp" in live_files(app, player)


def test_换回原来那台时旧版本会被更新(app, client, admin_headers, bootstrap_key, player, swap, roster_entry) -> None:
    first = swap()
    first.submit({"a/a.cpp": V1})
    second = swap()
    second.tick({"a/a.cpp": V1})
    second.submit({"a/a.cpp": V2})
    second.unbind()
    # 原机修好了：重新配回同一个人，它的磁盘上还是 V1
    code = first.tick({})["pair_code"]
    bind_by_code(client, admin_headers, code, roster_entry["id"])

    got = first.tick({"a/a.cpp": V1})
    assert got["code_restore"] == [job("a/a.cpp", V2, replaces=V1)]
    assert got["need_upload"] == [], "旧版本不该再收回来盖掉新版本"
    assert live_files(app, player) == {"a/a.cpp": sha256_of(V2)}


def test_回执(app, client, admin_headers, player, swap) -> None:
    swap().submit({"a/a.cpp": V1, "b/b.cpp": V2})
    new = swap()
    new.tick({})
    ok = {"path": "a/a.cpp", "sha256": sha256_of(V1), "ok": True, "reason": ""}
    bad = {"path": "b/b.cpp", "sha256": sha256_of(V2), "ok": False, "reason": "磁盘已满"}
    # a 写完马上又被改了：回执说到位过，不算"保留本机内容"
    got = new.tick({"a/a.cpp": OTHER}, restore_report=[ok, bad])
    assert got["need_upload"] == ["a/a.cpp"]
    for _ in range(4):
        got = new.tick({"a/a.cpp": OTHER}, restore_report=[bad])
    assert got["code_restore"] == [], "连续失败 5 次后不再派发"
    state = state_of(client, admin_headers, player)
    assert (state["status"], state["restored"], state["kept"], state["failed"], state["error"]) == (
        "failed", 1, 0, 1, "磁盘已满")
    assert "b/b.cpp" in live_files(app, player), "没恢复成的代码不能因此算作没交"


def test_不认识恢复作业的旧机器不会一直催(client, admin_headers, player, swap) -> None:
    swap().submit({"a/a.cpp": V1})
    new = swap()
    first = new.tick({})
    for _ in range(25):
        last = new.tick({})
    assert last["next_tick_seconds"] > first["next_tick_seconds"]
    assert last["code_restore"], "升级之后还要能接着恢复"
    assert "升级" in state_of(client, admin_headers, player)["error"]
    assert new.tick({"a/a.cpp": V1})["code_restore"] == []
    assert state_of(client, admin_headers, player)["error"] is None


def test_手动恢复(app, client, admin_headers, player, swap) -> None:
    url = "%s/players/%d/restore-code" % (ADMIN, player["id"])

    def post(**body):
        return client.post(url, headers=admin_headers, json=body)

    assert client.post(url, json={}).status_code == 401
    assert post().json()["code"] == "player_no_machine"
    machine = swap()
    assert post().json()["code"] == "nothing_to_restore"
    machine.submit({"a/a.cpp": V1, "b/b.cpp": V2})
    machine.tick({"a/a.cpp": V1})  # 选手删了 b
    assert post().json()["total"] == 1
    assert post(include_deleted=True).json()["total"] == 2
    assert machine.tick({"a/a.cpp": V1})["code_restore"] == [job("b/b.cpp", V2)]
    machine.tick({"a/a.cpp": V1, "b/b.cpp": V2})
    assert set(live_files(app, player)) == {"a/a.cpp", "b/b.cpp"}

    with app.state.ctx.db.session() as session:
        session.get(Contest, player["contest_id"]).ends_at = utcnow() - timedelta(minutes=1)
    assert post().json()["code"] == "contest_ended"


def test_别人的代码取不到(client, admin_headers, bootstrap_key, contest, player, swap) -> None:
    from conftest import make_roster

    swap().submit({"a/a.cpp": V1})
    swap().tick({})  # 正在恢复给 S001 的新机器
    client.post(
        "%s/contests/%d/players" % (ADMIN, contest["id"]), headers=admin_headers,
        json=[{"player_no": "X999"}],
    )
    entry = make_roster(client, admin_headers, "别的班", entries=[{"player_no": "X999"}])["entries"][0]
    other = Machine(client, admin_headers, bootstrap_key, entry["id"])
    other.tick({})
    assert other.fetch(V1).status_code == 403


def test_真实Agent换机(workdir: Path, live_server: str, seeded: dict, client, admin_headers) -> None:  # noqa: F811
    """真 Agent + 真 HTTP：第二台机器空着开机，跑两轮之后代码在磁盘上，选手目录也建好了。"""
    from syncoj_agent.main import Agent
    from syncoj_agent.state import load_credential

    agents = []
    for name in ("old", "new"):
        base = workdir / name
        base.mkdir()
        code_dir = base / "S"
        config = build_agent_config(base, live_server, seeded, code_dir, machine_id="machine-" + name)
        config.machine_uuid_file = base / "machine_uuid"
        if name == "old":
            (code_dir / "a").mkdir(parents=True)
            (code_dir / "a" / "a.cpp").write_bytes(V1)
        else:
            old_id = agents[0]._credential.agent_id
            gone = client.delete("%s/agents/%d/bind" % (ADMIN, old_id), headers=admin_headers)
            assert gone.status_code == 200, gone.text
        provision(config)
        agent = Agent(config)
        agents.append(agent)
        bind_by_code(
            client, admin_headers, load_credential(config.credential_path).pair_code, seeded["entry"]["id"]
        )
        agent.cycle()
        agent.cycle()
        agent.client.close()
        assert (code_dir / "a" / "a.cpp").read_bytes() == V1
        assert not list(code_dir.rglob(".syncoj-restore-*"))
    state = state_of(client, admin_headers, seeded["player"])
    assert (state["status"], state["restored"]) == ("done", 1)
