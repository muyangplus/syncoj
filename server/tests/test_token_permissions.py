"""访问令牌的权限、场次范围与先预演再确认（docs/reference/integration-api.md）。

接口归类写在 ``services/access_tokens.py``：新加一个管理端接口却没归类，这里第一条用例就不通过。
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select

from syncoj_server import models
from syncoj_server.api import admin as admin_api
from syncoj_server.errors import ApiError
from syncoj_server.models import (
    AccessToken, Agent, Asset, Contest, DeployTarget, EventLog, JudgeRun, JudgeTask, JudgeWorker, MachineCleanup,
    Player, Problem, ProblemFile, SourceFile, utcnow,
)
from syncoj_server.services import access_tokens, confirmations
from syncoj_server.services.access_tokens import ACTIONS, ALL_CONTESTS_ONLY, CLOSED, PERMISSIONS

from conftest import enroll_machine, make_roster
from problem_io_fixtures import make_testdata_zip
from test_builtin_judge import submit
from test_integration_api import ADMIN, bearer, events, issue, make_contest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

API_DIR = Path(admin_api.__file__).parent
ALL = list(PERMISSIONS)
#: 只打包一次：zip 里记着打包时间，每次现打的话两次请求的内容不一样
NEW_TESTDATA = make_testdata_zip(4)


def admin_routes(app) -> List[Tuple[str, str, str]]:
    """(处理函数名, 方法, 路径)。从模块里找，不依赖 FastAPI 怎么存路由。"""
    import importlib

    found = []
    for path in sorted(API_DIR.glob("admin*.py")):
        for route in importlib.import_module("syncoj_server.api." + path.stem).router.routes:
            assert isinstance(route, APIRoute)
            found += [(route.endpoint.__name__, method, route.path) for method in route.methods]
    return found


# ------------------------------------------------------------- 归类 -------- #


def test_每个管理端接口都归了类(app) -> None:
    routes = admin_routes(app)
    names = [name for name, _, _ in routes]
    assert len(names) == len(set(names)), "处理函数重名，归类就分不清是哪个"
    assert len(names) == sum(len(item) for path, item in app.openapi()["paths"].items() if path.startswith(ADMIN))
    missing = set(names) - set(ACTIONS) - set(CLOSED)
    assert not missing, "新接口要在 access_tokens.py 里归类（ACTIONS 或 CLOSED）：%s" % sorted(missing)
    assert not (set(ACTIONS) | set(CLOSED)) - set(names), "归类表里有不存在的接口"
    assert not set(ACTIONS) & set(CLOSED)
    for name, _, path in routes:
        action = ACTIONS.get(name)
        if action is None:
            continue
        assert action.permission is None or action.permission in PERMISSIONS, name
        if action.scope not in ("none", "all"):
            param = "contest_id" if action.scope == "contest" else action.scope
            assert "{%s}" % param in path, "%s 的路径里没有 %s，判断不了场次" % (name, param)
        elif "{contest_id}" in path:
            assert action.scope == "all", "%s 的路径里有场次，却没按场次判断" % name
        if action.permission in ALL_CONTESTS_ONLY:
            assert action.scope == "all", name
    assert {action.permission for action in ACTIONS.values()} - {None} == set(PERMISSIONS)


def test_要确认的接口都真的调了确认_不要确认的没有() -> None:
    calls = ("admin.confirm(", "confirm_if_live(", "_confirm_machines(", "_confirm_resend(")
    for path in API_DIR.glob("admin*.py"):
        text = path.read_text(encoding="utf-8")
        for node in ast.parse(text).body:
            if isinstance(node, ast.FunctionDef) and node.name in ACTIONS:
                source = ast.get_source_segment(text, node) or ""
                assert any(item in source for item in calls) == bool(ACTIONS[node.name].confirm), node.name


def test_权限名与接口类型一致() -> None:
    from typing import get_args

    from syncoj_server.schemas import AccessTokenPermission

    assert list(get_args(AccessTokenPermission)) == ALL


def test_旧权限的范围没有变大() -> None:
    """已经签发的令牌能做的事不能变多：往这两项里加接口要另起权限名。"""
    def of(permission: str) -> set:
        return {name for name, action in ACTIONS.items() if action.permission == permission}

    assert of("import") == {"judge_import_preview", "judge_import_apply"}
    assert of("read_results") == {
        "score_matrix", "list_players", "list_source_versions", "download_source_version"}


def test_文档与归类一致() -> None:
    import dump_token_endpoints

    text = dump_token_endpoints.TARGET.read_text(encoding="utf-8")
    assert text == dump_token_endpoints.render(), "重新生成：python server/tools/dump_token_endpoints.py"
    docs = dump_token_endpoints.TARGET.parent
    for path in (docs / "integration-api.md", docs.parent / "en" / "reference" / "integration-api.md"):
        rows = dict(re.findall(r"^\| `(\w+)` \| .+ \| (按场次|全部场次|Per contest|All contests) \|$",
                               path.read_text(encoding="utf-8"), re.M))
        assert list(rows) and set(rows) == set(PERMISSIONS), path
        whole = {name for name, where in rows.items() if where in ("全部场次", "All contests")}
        assert whole == ALL_CONTESTS_ONLY, path


# --------------------------------------------------------- 权限与场次 ------ #


class World:
    """一场什么都有的比赛，以及另一场。"""

    def __init__(self, client, app, headers: dict, contest: dict, enrolled: dict, roster: dict, key: str) -> None:
        self.client, self.app, self.headers = client, app, headers
        self.contest, self.roster, self.enrolled = contest, roster, enrolled
        self.id = contest["id"]
        self.base = "/contests/%d" % self.id
        self.other = make_contest(client, headers, "other")
        self.agent_id = enrolled["agent_id"]
        self.entry = {row["player_no"]: row["id"] for row in roster["entries"]}
        self.problem_id = self.ok("POST", self.base + "/problems", json=[{"ident": "sum"}])["problems"][0]["id"]
        self.other_problem_id = self.ok(
            "POST", "/contests/%d/problems" % self.other["id"], json=[{"ident": "old"}])["problems"][0]["id"]
        self.ok("POST", "/problems/%d/testdata" % self.problem_id, files={"file": ("d.zip", make_testdata_zip())})
        self.ok("POST", "/problems/%d/std" % self.problem_id, files={"file": ("std.cpp", b"int main(){}")})
        submit(client, enrolled, {"sum/sum.cpp": b"int main(){return 0;}\n"})
        self.asset_id = self.ok(
            "POST", self.base + "/assets/text", json={"filename": "note.txt", "content": "a"})["id"]
        self.task_id = self.ok("POST", self.base + "/deploys", json={"asset_id": self.asset_id})["id"]
        at = (utcnow() + timedelta(days=1)).isoformat()
        self.schedule_id = self.ok(
            "POST", self.base + "/deploy-schedules",
            json={"asset_id": self.asset_id, "anchor": "at", "release_at": at})["id"]
        pending = enroll_machine(client, key)
        self.pending_id = pending["agent_id"]
        statement, _ = app.state.ctx.blobs.put_bytes(b"statement")
        with app.state.ctx.db.session() as session:
            self.player_id = session.execute(select(Player.id).where(Player.contest_id == self.id)).scalar_one()
            self.file_id = session.execute(select(SourceFile.id)).scalar_one()
            for target in session.execute(select(DeployTarget)).scalars():
                target.status = "done"
            extra = ProblemFile(
                problem_id=self.problem_id, kind="statement", path="a.md", sha256=statement, size=9)
            score = JudgeRun(
                contest_id=self.id, player_id=self.player_id, problem="sum", score=30, max_score=100,
                parse_status="manual", updated_at=utcnow(), scanned_at=utcnow())
            task = JudgeTask(
                contest_id=self.id, player_id=self.player_id, problem="old", status="done", outcome="OK",
                score=50, max_score=100, result_json=json.dumps({"score": 50, "max_score": 100}))
            cleanup = session.execute(select(MachineCleanup)).scalar_one_or_none()
            if cleanup is None:
                cleanup = MachineCleanup(player_id=self.player_id, agent_id=self.agent_id)
                session.add(cleanup)
            cleanup.state, cleanup.unsaved_total = "blocked", 1
            cleanup.unsaved_json = json.dumps([{"path": "x.cpp", "sha256": "0" * 64, "size": 1, "kind": "code"}])
            worker = JudgeWorker(
                name="w1", token_hash="w" * 64, last_seen_at=utcnow(), version="1", features="slots,uninstall,setup",
                backend="isolate", poll_seconds=3600)
            session.add_all([extra, score, task, worker])
            agent = session.get(Agent, self.agent_id)
            agent.release_public_key_at = utcnow()
            self.hostname = agent.hostname or agent.machine_id
            waiting = session.get(Agent, self.pending_id)
            self.pending_name = waiting.hostname or waiting.machine_id
            session.flush()
            self.problem_file_id, self.judge_task_id, self.cleanup_id, self.worker_id = (
                extra.id, task.id, cleanup.id, worker.id)
        self.bound_roster_id = roster["id"]
        self.spare_roster = make_roster(client, headers, "备用", [{"player_no": "X1", "name": "张三"}])

    def call(self, method: str, path: str, headers: Optional[dict] = None, **kwargs):
        return self.client.request(method, ADMIN + path, headers=headers or self.headers, **kwargs)

    def ok(self, method: str, path: str, **kwargs) -> Any:
        response = self.call(method, path, **kwargs)
        assert response.status_code == 200, response.text
        return response.json()

    def token(self, *permissions: str, contest_ids: Optional[List[int]] = None, name: str = "算迹") -> dict:
        return bearer(issue(self.client, self.headers, contest_ids, name=name, permissions=list(permissions))["token"])

    def edit(self, **values) -> None:
        with self.app.state.ctx.db.session() as session:
            row = session.get(Contest, self.id)
            for key, value in values.items():
                setattr(row, key, value)

    def snapshot(self) -> Dict[str, Any]:
        """库里的全部内容与磁盘上的全部文件；日志、令牌的使用次数、心跳状态除外。"""
        skip = {"event_log", "access_token", "agent_status"}
        ctx = self.app.state.ctx
        with ctx.db.session() as session:
            found: Dict[str, Any] = {
                table.name: sorted(str(tuple(row)) for row in session.execute(table.select()))
                for table in models.Base.metadata.sorted_tables if table.name not in skip
            }
        for root in (ctx.settings.source_root, ctx.settings.judge_result_root, ctx.settings.blob_root):
            for path in sorted(Path(root).rglob("*")):
                if path.is_file():
                    found[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
        found["uninstalls"] = str(ctx.pending_uninstalls.items())
        return found


@pytest.fixture()
def world(client, app, admin_headers, contest, enrolled, roster, bootstrap_key) -> World:
    return World(client, app, admin_headers, contest, enrolled, roster, bootstrap_key)


def _params(world: World, path: str) -> Dict[str, str]:
    ids = {
        "contest_id": world.id, "problem_id": world.problem_id, "player_id": world.player_id,
        "file_id": world.file_id, "asset_id": world.asset_id, "task_id": world.task_id,
        "schedule_id": world.schedule_id, "cleanup_id": world.cleanup_id,
    }
    return {name: str(ids.get(name, 1)) for name in re.findall(r"\{(\w+)\}", path)}


def test_每个开放的接口_有权限才能用_场次不在范围不能用(world: World, app) -> None:
    ctx = app.state.ctx
    only = {name: world.token(name) for name in PERMISSIONS}
    without = {name: world.token(*[item for item in ALL if item != name]) for name in PERMISSIONS}
    limited = [name for name in ALL if name not in ALL_CONTESTS_ONLY]
    inside = world.token(*limited, contest_ids=[world.id])
    outside = world.token(*limited, contest_ids=[world.other["id"]])

    def outcome(headers: dict, name: str, params: Dict[str, str]) -> Any:
        try:
            access_tokens.authorize(ctx, headers["Authorization"][7:], name, params, None)
        except ApiError as exc:
            return exc.status_code, exc.code
        return "ok"

    for name, _, path in admin_routes(app):
        params = _params(world, path)
        action = ACTIONS.get(name)
        if action is None:
            assert outcome(world.token(*ALL) if name == "login" else only["import"], name, params) == (403, "forbidden")
            continue
        if action.permission is not None:
            assert outcome(only[action.permission], name, params) == "ok", name
            assert outcome(without[action.permission], name, params) == (403, "forbidden"), name
        if action.scope == "none":
            continue
        whole = action.scope == "all"
        expected = (403, "forbidden") if action.permission in ALL_CONTESTS_ONLY else (403, "access_token_scope")
        assert outcome(inside, name, params) == (expected if whole else "ok"), name
        assert outcome(outside, name, params) == expected, name


def test_不开放的接口_有全部权限也不行(world: World, app) -> None:
    headers = world.token(*ALL)
    public = {"login", "logout", "login_key", "sealed_login"}
    for name, method, path in admin_routes(app):
        if name in CLOSED and name not in public:
            response = world.client.request(method, re.sub(r"\{\w+\}", "1", path), headers=headers)
            assert (response.status_code, response.json()["code"]) == (403, "forbidden"), name


@pytest.mark.parametrize("written", ["+%d", "0%d", "%d.0", " %d", "%d "])
def test_换一种写法的编号绕不过场次范围(world: World, written: str) -> None:
    headers = world.token("read_contests", "manage_problems", contest_ids=[world.other["id"]])
    for path, value in (("/contests/%s/problems", world.id), ("/problems/%s/files", world.problem_id)):
        response = world.call("GET", path % (written % value).replace("+", "%2B"), headers=headers)
        assert response.status_code in (403, 404, 422), response.text


def test_请求里提到的别的场次也要在范围内(world: World) -> None:
    body = {"items": [{"problem_id": world.other_problem_id}]}
    path = world.base + "/problems/copy"
    refused = world.call("POST", path, headers=world.token("manage_problems", contest_ids=[world.id]), json=body)
    assert (refused.status_code, refused.json()["code"]) == (403, "access_token_scope")
    world.edit(status="draft")
    both = world.token("manage_problems", contest_ids=[world.id, world.other["id"]])
    assert world.call("POST", path, headers=both, json=body).status_code == 200


def test_限定场次的令牌不能动名单库(world: World) -> None:
    headers = world.token("manage_players", "manage_contests", contest_ids=[world.id])
    world.edit(status="draft", default_roster_id=world.bound_roster_id)
    for method, path, body in (
        ("POST", world.base + "/players/apply-roster", {"roster_id": world.spare_roster["id"]}),
        ("PATCH", world.base, {"default_roster_id": world.spare_roster["id"]}),
        ("POST", "/contests", {"name": "n", "default_roster_id": world.bound_roster_id}),
    ):
        refused = world.call(method, path, headers=headers, json=body)
        assert (refused.status_code, refused.json()["code"]) == (403, "access_token_scope"), path
    assert world.call("POST", world.base + "/players/apply-roster", headers=headers, json={}).status_code == 200


def test_新建和复制的场次自动进范围_别的令牌不变(world: World, app) -> None:
    permissions = ("manage_contests", "read_contests")
    mine = world.token(*permissions, contest_ids=[world.id], name="本人")
    others = world.token(*permissions, contest_ids=[world.id], name="别人")
    made = [
        world.call("POST", "/contests", headers=mine, json={"name": "新场", "slug": "fresh"}),
        world.call("POST", world.base + "/clone", headers=mine, json={"name": "复制的"}),
    ]
    ids = [response.json()["id"] for response in made]
    assert world.call("GET", "/access-tokens/self", headers=mine).json()["contest_ids"] == [world.id] + ids
    assert world.call("GET", "/access-tokens/self", headers=others).json()["contest_ids"] == [world.id]
    for contest_id in ids:
        path = "/contests/%d/problems" % contest_id
        assert world.call("GET", path, headers=mine).status_code == 200
        assert world.call("GET", path, headers=others).status_code == 403
    assert any("「本人」建了场次" in message and contest_id == ids[0]
               for _, message, contest_id in events(app, "access_token"))


def test_查自己(world: World) -> None:
    headers = world.token("import", "read_logs", contest_ids=[world.id])
    body = world.call("GET", "/access-tokens/self", headers=headers).json()
    assert (body["name"], body["permissions"], body["contest_ids"]) == ("算迹", ["import", "read_logs"], [world.id])
    assert body["expires_at"].endswith("Z")
    assert world.call("GET", "/access-tokens/self").status_code == 400  # 管理员会话没有“自己这枚令牌”


@pytest.mark.parametrize("permission", sorted(ALL_CONTESTS_ONLY))
def test_不分场次的权限不能签发给限定场次的令牌(client, admin_headers, contest, permission) -> None:
    body = {"name": "a", "contest_ids": [contest["id"]], "expires_days": 7, "permissions": ["import", permission]}
    refused = client.post(ADMIN + "/access-tokens", headers=admin_headers, json=body)
    assert (refused.status_code, refused.json()["code"]) == (400, "validation_error")
    assert refused.json()["details"] == {"permissions": [permission]}
    assert issue(client, admin_headers, None, permissions=ALL)["permissions"] == ALL


def test_代理地址里的账号密码不给令牌看(world: World, app) -> None:
    from syncoj_server.services import self_update

    with app.state.ctx.db.session() as session:
        settings = dict(self_update.load_settings(session), proxy_mode="http", proxy_url="http://me:pw@proxy:1")
        self_update.save_settings(session, settings)
    assert world.ok("GET", "/update")["settings"]["proxy_url"] == "http://me:pw@proxy:1"
    shown = world.call("GET", "/update", headers=world.token("read_system")).json()["settings"]["proxy_url"]
    assert shown == "http://***@proxy:1"


# --------------------------------------------------------------- 确认 ------ #


class Case(NamedTuple):
    #: (方法, 路径, 请求内容)。每次调用重新生成：上传的文件只能读一次
    request: Callable[[World], Tuple[str, str, dict]]
    #: 确认前先把场次摆成什么样
    before: Callable[[World], Any] = lambda w: None


def _json(method: str, path: Callable[[World], str], body: Any = None) -> Callable[[World], Tuple[str, str, dict]]:
    return lambda w: (method, path(w), {} if body is None else {"json": body(w) if callable(body) else body})


def _closed(w: World) -> None:
    w.edit(status="closed", ends_at=utcnow() - timedelta(hours=1), player_password_hash="x")


def _published(w: World) -> None:
    _closed(w)
    w.edit(scores_published_at=utcnow())


def _waiting(w: World) -> None:
    _closed(w)
    with w.app.state.ctx.db.session() as session:
        session.get(MachineCleanup, w.cleanup_id).state = "pending"


def _with_key(w: World) -> None:
    w.app.state.ctx.signing_key = object()


def _password_sent(w: World) -> None:
    """有一份 password.txt 已经发到机器上。"""
    made = w.ok("POST", w.base + "/assets/text", json={"filename": "password.txt", "content": "old"})
    w.ok("POST", w.base + "/deploys", json={"asset_id": made["id"]})


CASES: Dict[str, Case] = {
    "revoke_pending_machine": Case(
        _json("DELETE", lambda w: "/machines/pending/%d?confirm=%s" % (w.pending_id, w.pending_name))),
    "clear_pending_machines": Case(_json("POST", lambda w: "/machines/pending/clear", {"confirm": "all"})),
    "rebind_agent": Case(_json(
        "POST", lambda w: "/agents/%d/rebind" % w.agent_id, lambda w: {"roster_entry_id": w.entry["S002"]})),
    "set_agent_contest": Case(_json(
        "POST", lambda w: "/agents/%d/contest" % w.agent_id, lambda w: {"contest_id": w.other["id"]})),
    "unbind_agent": Case(_json("DELETE", lambda w: "/agents/%d/bind" % w.agent_id)),
    "revoke_agent": Case(_json("DELETE", lambda w: "/agents/%d?confirm=%s" % (w.agent_id, w.hostname))),
    "uninstall_agent": Case(
        _json("POST", lambda w: "/agents/%d/uninstall?confirm=%s" % (w.agent_id, w.hostname)), _with_key),
    "upload_asset": Case(
        lambda w: ("POST", w.base + "/assets", {
            "files": {"file": ("a.pdf", b"%PDF")}, "data": {"package_zip": "true", "zip_password": "pw123"}}),
        _password_sent),
    "save_asset_text": Case(_json(
        "PUT", lambda w: "%s/assets/%d/text" % (w.base, w.asset_id), {"content": "b"})),
    "set_asset_zip_password": Case(_json(
        "POST", lambda w: "%s/assets/%d/zip-password" % (w.base, w.asset_id), {"password": "pw123"})),
    "delete_asset": Case(_json("DELETE", lambda w: "/assets/%d" % w.asset_id)),
    "save_backup_settings": Case(_json("PUT", lambda w: "/settings/backup", {"enabled": False})),
    "apply_roster_match": Case(_json(
        "POST", lambda w: "/rosters/%d/match-machines/apply" % w.spare_roster["id"],
        lambda w: {"pairs": [{"agent_id": w.agent_id, "roster_entry_id": w.spare_roster["entries"][0]["id"]}]})),
    "start_cleanup": Case(_json("POST", lambda w: w.base + "/cleanup", lambda w: {"confirm": w.contest["name"]}), _closed),
    "cancel_cleanup": Case(_json("POST", lambda w: w.base + "/cleanup/cancel"), _waiting),
    "allow_cleanup": Case(_json("POST", lambda w: "/cleanups/%d/allow" % w.cleanup_id, {"confirm": "S001"}), _closed),
    "update_contest": Case(_json("PATCH", lambda w: w.base, {"name": "改名"})),
    "delete_contest": Case(_json("DELETE", lambda w: w.base + "?confirm=mock-1")),
    "create_deploy": Case(_json("POST", lambda w: w.base + "/deploys", lambda w: {"asset_id": w.asset_id})),
    "delete_deploy": Case(_json("DELETE", lambda w: "/deploys/%d" % w.task_id)),
    "delete_source_file": Case(_json("DELETE", lambda w: "/files/%d" % w.file_id)),
    "clear_source_files": Case(_json("POST", lambda w: w.base + "/files/clear", {"confirm": "mock-1", "purge": True})),
    "set_problem_judge": Case(_json(
        "PUT", lambda w: "/problems/%d/judge" % w.problem_id,
        {"judge_mode": "builtin", "time_limit_ms": 2000, "memory_limit_mb": 64, "io_mode": "stdio"})),
    "upload_testdata": Case(lambda w: (
        "POST", "/problems/%d/testdata" % w.problem_id, {"files": {"file": ("n.zip", NEW_TESTDATA)}})),
    "delete_testdata": Case(_json("DELETE", lambda w: "/problems/%d/testdata" % w.problem_id)),
    "adopt_judge_task": Case(_json("POST", lambda w: "%s/judge/tasks/%d/adopt" % (w.base, w.judge_task_id))),
    "manage_judge_environment": Case(
        _json("POST", lambda w: "/judge-workers/%d/environment" % w.worker_id,
              {"action": "install", "components": ["gxx"]}), _closed),
    "uninstall_judge_worker": Case(_json("POST", lambda w: "/judge-workers/%d/uninstall?confirm=w1" % w.worker_id)),
    "delete_judge_worker": Case(_json("DELETE", lambda w: "/judge-workers/%d?confirm=w1" % w.worker_id)),
    "request_machine_action": Case(_json(
        "POST", lambda w: "/machine-actions",
        lambda w: {"kind": "open_player", "agent_ids": [w.agent_id], "during_contest": True})),
    "submit_manual_code": Case(lambda w: ("POST", w.base + "/manual-submit", {
        "data": {"player_id": str(w.player_id), "path": "sum/sum.cpp"}, "files": {"file": ("sum.cpp", b"new")}})),
    "save_player_page": Case(_json("PUT", lambda w: "/settings/player-page", {"download": False})),
    "set_player_extension": Case(
        _json("PUT", lambda w: "/players/%d/extension" % w.player_id, {"extra_minutes": 90}), _published),
    "update_player": Case(_json("PATCH", lambda w: "/players/%d" % w.player_id, {"player_no": "S009"})),
    "delete_player": Case(_json("DELETE", lambda w: "/players/%d?confirm=S001" % w.player_id)),
    "clear_players": Case(_json(
        "POST", lambda w: w.base + "/players/clear", {"confirm": "mock-1", "keep_with_submissions": False})),
    "copy_problems_from": Case(_json(
        "POST", lambda w: w.base + "/problems/copy", lambda w: {"items": [{"problem_id": w.other_problem_id}]})),
    "delete_problem_file": Case(_json(
        "DELETE", lambda w: "/problems/%d/files/%d" % (w.problem_id, w.problem_file_id))),
    "import_problems": Case(_json("POST", lambda w: w.base + "/problems", [{"ident": "new"}])),
    "update_problem": Case(_json("PATCH", lambda w: "/problems/%d" % w.problem_id, {"ident": "sum", "title": "求和"})),
    "delete_problem": Case(_json("DELETE", lambda w: "/problems/%d?confirm=sum" % w.problem_id)),
    "clear_problems": Case(_json("POST", lambda w: w.base + "/problems/clear", {"confirm": "mock-1"})),
    "restore_code": Case(_json("POST", lambda w: "/players/%d/restore-code" % w.player_id, {})),
    "delete_roster": Case(_json("DELETE", lambda w: "/rosters/%d?confirm=备用" % w.spare_roster["id"])),
    "clear_roster_entries": Case(_json(
        "POST", lambda w: "/rosters/%d/entries/clear" % w.spare_roster["id"], {"confirm": "备用"})),
    "delete_roster_entry": Case(_json(
        "DELETE", lambda w: "/roster-entries/%d?confirm=X1" % w.spare_roster["entries"][0]["id"])),
    "apply_roster_to_contest": Case(_json(
        "POST", lambda w: w.base + "/players/apply-roster", lambda w: {"roster_id": w.spare_roster["id"]})),
    "create_deploy_schedule": Case(_json(
        "POST", lambda w: w.base + "/deploy-schedules",
        lambda w: {"asset_id": w.asset_id, "anchor": "at", "release_at": "2099-01-01T00:00:00Z"})),
    "delete_deploy_schedule": Case(_json("DELETE", lambda w: "/deploy-schedules/%d" % w.schedule_id)),
    "import_scores": Case(lambda w: ("POST", w.base + "/scores/import", {
        "files": {"file": ("s.csv", "考号,old\nS001,80\n".encode("utf-8"))},
        "data": {"key_column": "0", "mapping": json.dumps([{"column": 1, "problem": "old", "max_score": 100}])}}),
        lambda w: w.ok("POST", w.base + "/problems", json=[{"ident": "old"}])),
    "publish_scores": Case(_json("PUT", lambda w: w.base + "/scores/publication"), _closed),
    "withdraw_scores": Case(_json("DELETE", lambda w: w.base + "/scores/publication"), _published),
    "set_judge_score": Case(_json(
        "PUT", lambda w: w.base + "/judge/score",
        lambda w: {"player_id": w.player_id, "problem": "sum", "score": 99, "max_score": 100})),
    "clear_judge_score": Case(_json(
        "DELETE", lambda w: "%s/judge/score?player_id=%d&problem=sum&confirm=S001" % (w.base, w.player_id))),
    "clear_judge_runs": Case(_json(
        "POST", lambda w: w.base + "/judge/runs/clear", {"confirm": "mock-1", "keep_manual": False})),
    "update_machine_config": Case(_json("PUT", lambda w: "/settings/machine", {"log_level": "DEBUG"})),
    "upload_std": Case(lambda w: (
        "POST", "/problems/%d/std" % w.problem_id, {"files": {"file": ("n.cpp", b"int main(){return 1;}")}})),
    "delete_std": Case(_json("DELETE", lambda w: "/problems/%d/std" % w.problem_id)),
}


def test_每个要确认的接口都有用例() -> None:
    assert set(CASES) == {name for name, action in ACTIONS.items() if action.confirm}


def _send(world: World, name: str, headers: dict, code: Optional[str] = None):
    method, path, kwargs = CASES[name].request(world)
    return world.call(method, path, headers=dict(headers, **({"X-Confirm": code} if code else {})), **kwargs)


@pytest.mark.parametrize("name", sorted(CASES))
def test_先预演再确认(world: World, name: str) -> None:
    permission = ACTIONS[name].permission
    CASES[name].before(world)
    mine, other = world.token(permission), world.token(permission, name="另一枚")
    before = world.snapshot()

    asked = _send(world, name, mine)
    assert (asked.status_code, asked.json()["code"]) == (409, "confirmation_required"), asked.text
    details = asked.json()["details"]
    assert details["summary"]["title"] and details["expires_at"].endswith("Z")
    assert "张三" not in asked.text, "预演里给考号，不给姓名"
    assert world.snapshot() == before, "没带确认码就改了东西"

    stolen = _send(world, name, other, details["confirm"])
    assert (stolen.status_code, stolen.json()["code"]) == (409, "confirmation_changed")
    assert world.snapshot() == before, "别的令牌拿着确认码就能用"

    done = _send(world, name, mine, details["confirm"])
    assert done.status_code == 200, done.text
    after = world.snapshot()
    assert after != before

    again = _send(world, name, mine, details["confirm"])  # 同一个确认码不能用第二次
    assert again.status_code != 200 or world.snapshot() == after
    assert world.snapshot() == after


@pytest.mark.parametrize("name", ["update_contest", "set_problem_judge", "import_problems", "update_player", "upload_std"])
def test_没在比赛时不用确认(world: World, name: str) -> None:
    world.edit(status="draft")
    assert _send(world, name, world.token(ACTIONS[name].permission)).status_code == 200


def test_登录的管理员不用确认(world: World) -> None:
    assert _send(world, "set_judge_score", world.headers).status_code == 200


def _score(world: World, headers: dict, score: int, code: Optional[str] = None, **extra):
    body = dict({"player_id": world.player_id, "problem": "sum", "score": score, "max_score": 100}, **extra)
    return world.call("PUT", world.base + "/judge/score", json=body,
                      headers=dict(headers, **({"X-Confirm": code} if code else {})))


def test_请求变了_数据变了_过期了都要重新确认(world: World, monkeypatch) -> None:
    headers = world.token("edit_scores")
    code = _score(world, headers, 60).json()["details"]["confirm"]
    changed = _score(world, headers, 61, code)
    assert changed.json()["code"] == "confirmation_changed"
    assert "→ 61/100" in changed.json()["details"]["summary"]["changes"][0]
    assert _score(world, headers, 60, code).json()["code"] == "confirmation_changed"  # 对不上也作废

    code = _score(world, headers, 60).json()["details"]["confirm"]
    _score(world, world.headers, 10)  # 预演之后有人改了同一格
    changed = _score(world, headers, 60, code).json()
    assert changed["code"] == "confirmation_changed"
    assert changed["details"]["summary"]["changes"] == ["成绩：10/100 → 60/100"]
    assert changed["details"]["summary"]["changes_total"] == 1

    later = utcnow() + confirmations.TTL
    monkeypatch.setattr(confirmations, "utcnow", lambda: later)
    assert _score(world, headers, 60, changed["details"]["confirm"]).json()["code"] == "confirmation_changed"


def test_上传的文件按内容核对(world: World) -> None:
    headers = world.token("edit_scores")

    def send(content: bytes, code: Optional[str] = None):
        return world.call(
            "POST", world.base + "/manual-submit", files={"file": ("sum.cpp", content)},
            data={"player_id": str(world.player_id), "path": "sum/sum.cpp"},
            headers=dict(headers, **({"X-Confirm": code} if code else {})))

    code = send(b"one").json()["details"]["confirm"]
    assert send(b"two", code).json()["code"] == "confirmation_changed"
    code = send(b"two").json()["details"]["confirm"]
    done = send(b"two", code)
    assert done.status_code == 200 and done.json()["sha256"] == hashlib.sha256(b"two").hexdigest()


def test_原样输入名称照旧必填_写进预演(world: World) -> None:
    headers = world.token("delete_data")
    assert world.call("DELETE", world.base, headers=headers).status_code == 422
    assert world.call("DELETE", world.base + "?confirm=x", headers=headers).json()["code"] == "name_mismatch"
    summary = world.call("DELETE", world.base + "?confirm=mock-1", headers=headers).json()["details"]["summary"]
    assert summary["confirm_text"] == "mock-1" and summary["contests"] == {"total": 1, "items": ["mock-1"]}
    assert summary["counts"]["选手"] == 1


def test_确认码攒多了丢最早的() -> None:
    held = confirmations.Confirmations()
    codes = []
    for index in range(confirmations.MAX_PER_TOKEN + 1):
        with pytest.raises(ApiError) as caught:
            held.require(1, str(index), None, {}, None)
        codes.append(caught.value.details["confirm"])
    with pytest.raises(ApiError):
        held.require(1, "0", codes[0], {}, None)
    held.require(1, str(confirmations.MAX_PER_TOKEN), codes[-1], {}, None)


# --------------------------------------------------------------- 日志 ------ #


def test_每次调用都记日志_写令牌名_失败写结果(world: World, app) -> None:
    headers = world.token("edit_scores", contest_ids=[world.id])
    secret = headers["Authorization"][7:]
    code = _score(world, headers, 60).json()["details"]["confirm"]
    assert _score(world, headers, 60, code).status_code == 200
    assert _score(world, headers, 60, problem="").status_code == 422
    assert world.call("GET", world.base + "/scores", headers=headers).status_code == 403
    assert world.call("POST", "/access-tokens", headers=headers, json={}).status_code == 403
    log = [message for _, message, _ in events(app, "access_token")[-5:]]
    assert all("「算迹」" in message for message in log)
    assert "录入成绩" in log[0] and log[0].endswith("，等待确认")
    assert "，带确认码（来自" in log[1] and log[1].endswith("）")
    assert log[2].endswith("，未成功：422 validation_error")
    assert "被拒：访问令牌没有「读成绩和代码」权限" in log[3]
    assert "不开放的接口 issue_access_token" in log[4]
    with app.state.ctx.db.session() as session:
        everything = [row.message for row in session.execute(select(EventLog)).scalars()]
        run = session.execute(select(JudgeRun)).scalar_one()
        assert run.detail == "访问令牌「算迹」录入"  # 不冒用签发人
    assert any("访问令牌「算迹」录入成绩：S001 sum = 60" in message for message in everything)
    assert not any(secret in message or code in message for message in everything)


def test_排评测的人写令牌名称(world: World, app) -> None:
    world.edit(status="draft")
    headers = world.token("run_judge", "manage_problems")
    world.call("PUT", "/problems/%d/judge" % world.problem_id, headers=headers, json={
        "judge_mode": "builtin", "time_limit_ms": 2000, "memory_limit_mb": 64, "io_mode": "stdio"})
    response = world.call("POST", world.base + "/judge/builtin", headers=headers, json={})
    assert response.status_code == 200 and response.json()["queued"], response.text
    with app.state.ctx.db.session() as session:
        rows = session.execute(select(JudgeTask.requested_by).where(JudgeTask.status == "queued")).scalars().all()
        assert set(rows) == {"访问令牌「算迹」"}
        assert session.execute(select(AccessToken.use_count)).scalar_one() == 2
        assert session.get(Problem, world.problem_id) and session.get(Asset, world.asset_id)
