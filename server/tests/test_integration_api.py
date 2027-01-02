"""对外稳定接口与访问令牌（docs/reference/integration-api.md）。"""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from syncoj_server.models import AccessToken, Admin, Contest, ContestStatus, EventLog, utcnow
from syncoj_server.security import hash_token

from problem_io_fixtures import make_native_zip, native_problem
from test_builtin_judge import submit

ADMIN = "/api/v1/admin"
DOC = Path(__file__).resolve().parents[2] / "docs" / "reference" / "integration-api.md"


def issue(client: TestClient, headers: dict, contest_ids: Optional[List[int]] = None, days: Optional[int] = 30,
          name: str = "工作台", **extra) -> dict:
    response = client.post("%s/access-tokens" % ADMIN, headers=headers,
                           json=dict({"name": name, "contest_ids": contest_ids, "expires_days": days}, **extra))
    assert response.status_code == 200, response.text
    return response.json()


def bearer(token: str) -> dict:
    return {"Authorization": "Bearer " + token}


def make_contest(client: TestClient, headers: dict, slug: str, **extra) -> dict:
    response = client.post("%s/contests" % ADMIN, json=dict({"name": slug, "slug": slug}, **extra), headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def preview(client: TestClient, contest_id: int, headers: dict, *idents: str):
    return client.post("%s/contests/%d/judge-import/preview" % (ADMIN, contest_id), headers=headers,
                       files={"file": ("p.zip", make_native_zip([native_problem(i) for i in idents]))})


def apply(client: TestClient, contest_id: int, headers: dict, body: dict, **extra):
    items = [{"key": p["key"], "ident": p["ident"], "action": p["action"]} for p in body["problems"]]
    return client.post("%s/contests/%d/judge-import/apply" % (ADMIN, contest_id), headers=headers,
                       json=dict({"token": body["token"], "items": items}, **extra))


def events(app, category: str) -> List[Tuple[str, str, Optional[int]]]:
    with app.state.ctx.db.session() as session:
        rows = session.execute(select(EventLog).where(EventLog.category == category).order_by(EventLog.id)).scalars()
        return [(row.level, row.message, row.contest_id) for row in rows]


# ------------------------------------------------------------- 令牌 -------- #


def test_令牌走完一键发布_明文只出现一次_留审计(client, admin_headers, contest, app) -> None:
    issued = issue(client, admin_headers, [contest["id"]])
    token = issued["token"]
    assert token.startswith("algogauge_") and issued["contest_ids"] == [contest["id"]] and issued["status"] == "active"
    headers = bearer(token)

    listed = client.get("%s/contests" % ADMIN, headers=headers).json()
    assert [item["id"] for item in listed["items"]] == [contest["id"]]
    body = preview(client, contest["id"], headers, "sum").json()
    result = apply(client, contest["id"], headers, body)
    assert result.status_code == 200 and result.json()["created"] == 1, result.text

    listing = client.get("%s/access-tokens" % ADMIN, headers=admin_headers)
    assert token not in listing.text
    (row,) = listing.json()["items"]
    assert row["use_count"] == 3 and row["last_used_at"] and "token" not in row
    with app.state.ctx.db.session() as session:
        stored = session.execute(select(AccessToken)).scalar_one()
        assert stored.token_hash == hash_token(token)
    log = events(app, "access_token")
    assert [any(word in message for word in ("签发", "列出场次", "预览导入", "确认导入")) for _, message, _ in log] == [True] * 4
    assert [contest_id for _, _, contest_id in log] == [None, None, contest["id"], contest["id"]]
    assert not any(token in message for _, message, _ in log)
    assert "访问令牌「工作台」" in events(app, "judge_import")[0][1]


def test_令牌只认限定的场次(client, admin_headers, contest, app) -> None:
    other = make_contest(client, admin_headers, "other")
    headers = bearer(issue(client, admin_headers, [other["id"]])["token"])
    listed = client.get("%s/contests" % ADMIN, headers=headers).json()
    assert ([item["id"] for item in listed["items"]], listed["total"]) == ([other["id"]], 1)
    for response in (preview(client, contest["id"], headers, "sum"),
                     apply(client, contest["id"], headers, {"token": "0" * 32, "problems": []})):
        assert (response.status_code, response.json()["code"]) == (403, "access_token_scope")
    assert events(app, "access_token")[-1][0] == "warning" and "被拒" in events(app, "access_token")[-1][1]

    everything = bearer(issue(client, admin_headers, None)["token"])
    assert client.get("%s/contests" % ADMIN, headers=everything).json()["total"] == 2
    assert preview(client, contest["id"], everything, "sum").status_code == 200


def test_限定的场次删掉后_令牌不会变成全部可用_也不会放行到复用id的新场次(client, admin_headers, contest) -> None:
    other = make_contest(client, admin_headers, "gone")
    headers = bearer(issue(client, admin_headers, [other["id"]])["token"])
    assert client.delete("%s/contests/%d?confirm=gone" % (ADMIN, other["id"]), headers=admin_headers).status_code == 200
    reborn = make_contest(client, admin_headers, "reborn")
    assert reborn["id"] == other["id"]  # SQLite 复用了 id：这条用例守的正是这种情况
    assert client.get("%s/contests" % ADMIN, headers=headers).json()["total"] == 0
    assert preview(client, reborn["id"], headers, "sum").status_code == 403


def test_吊销_过期_签发人停用后都不能用(client, admin_headers, contest, app) -> None:
    def status(token: str) -> Tuple[int, str]:
        response = client.get("%s/contests" % ADMIN, headers=bearer(token))
        return response.status_code, response.json().get("code", "")

    revoked = issue(client, admin_headers)
    assert status(revoked["token"])[0] == 200
    for _ in range(2):  # 重复吊销不报错
        response = client.post("%s/access-tokens/%d/revoke" % (ADMIN, revoked["id"]), headers=admin_headers)
        assert response.json()["status"] == "revoked"
    assert status(revoked["token"]) == (401, "access_token_invalid")
    assert client.post("%s/access-tokens/999/revoke" % ADMIN, headers=admin_headers).status_code == 404

    expired = issue(client, admin_headers)
    with app.state.ctx.db.session() as session:
        session.get(AccessToken, expired["id"]).expires_at = utcnow() - timedelta(seconds=1)
    assert status(expired["token"]) == (401, "access_token_expired")
    assert status("algogauge_nope") == (401, "access_token_invalid")

    live = issue(client, admin_headers, days=None)
    assert live["expires_at"] is None and status(live["token"])[0] == 200
    with app.state.ctx.db.session() as session:
        session.execute(select(Admin)).scalar_one().is_active = False
    assert status(live["token"]) == (401, "access_token_invalid")


def test_旧前缀的令牌照常能用(client, admin_headers, contest, app) -> None:
    """0.17.0 换了前缀（ADR-0026）。库里只有哈希，已经发出去的改不了名。"""
    issued = issue(client, admin_headers)
    old = "syncoj_" + "x" * 43
    with app.state.ctx.db.session() as session:
        session.get(AccessToken, issued["id"]).token_hash = hash_token(old)
    assert client.get("%s/contests" % ADMIN, headers=bearer(old)).status_code == 200
    assert client.get("%s/contests" % ADMIN, headers=bearer(issued["token"])).status_code == 401
    assert client.get("%s/contests" % ADMIN, headers=bearer("syncoj_nope")).json()["code"] == "access_token_invalid"


def test_签发要明说范围和有效期(client, admin_headers, contest) -> None:
    for body in ({"name": "a", "expires_days": 1}, {"name": "a", "contest_ids": None},
                 {"name": "a", "contest_ids": [], "expires_days": 1},
                 {"name": "a", "contest_ids": None, "expires_days": 0},
                 {"name": "a", "contest_ids": None, "expires_days": 1, "permissions": []},
                 {"name": "a", "contest_ids": None, "expires_days": 1, "permissions": ["admin"]}):
        assert client.post("%s/access-tokens" % ADMIN, json=body, headers=admin_headers).status_code == 422, body
    response = client.post("%s/access-tokens" % ADMIN, headers=admin_headers,
                           json={"name": "a", "contest_ids": [contest["id"], 999], "expires_days": 1})
    assert (response.status_code, response.json()["details"]) == (404, {"contest_ids": [999]})


def _admin_routes(app) -> Iterator[Tuple[str, str]]:
    for path, item in app.openapi()["paths"].items():
        if path.startswith(ADMIN):
            for method in item:
                yield method.upper(), path


#: 要 ``read_results`` 权限的接口
READ_ROUTES = {
    ("GET", ADMIN + "/contests/{contest_id}/scores"),
    ("GET", ADMIN + "/contests/{contest_id}/players"),
    ("GET", ADMIN + "/contests/{contest_id}/judge/versions"),
    ("GET", ADMIN + "/contests/{contest_id}/judge/versions/{version_id}/content"),
}
#: 令牌能用的接口。加一个就是扩大令牌的权限：先改文档，再改这里
TOKEN_ROUTES = READ_ROUTES | {
    ("GET", ADMIN + "/contests"),
    ("GET", ADMIN + "/access-tokens/self"),
    ("POST", ADMIN + "/contests/{contest_id}/judge-import/preview"),
    ("POST", ADMIN + "/contests/{contest_id}/judge-import/apply"),
}
#: 本来就不要登录的管理端接口
OPEN_ROUTES = {("POST", ADMIN + "/login"), ("POST", ADMIN + "/logout"), ("GET", ADMIN + "/health"),
               ("GET", ADMIN + "/login/key"), ("POST", ADMIN + "/login/sealed")}


def test_管理端其余接口一律不认令牌(client, admin_headers, app) -> None:
    """逐个接口真的发请求：以后新加的管理接口也自动在内。"""
    headers = bearer(issue(client, admin_headers, permissions=["import", "read_results"])["token"])
    leaked, checked = [], 0
    for method, path in _admin_routes(app):
        if (method, path) in TOKEN_ROUTES | OPEN_ROUTES:
            continue
        response = client.request(method, re.sub(r"\{[^}]+\}", "1", path), headers=headers)
        checked += 1
        if (response.status_code, response.json().get("code")) != (403, "forbidden"):
            leaked.append((method, path, response.status_code))
    assert checked > 80 and not leaked, leaked


# ------------------------------------------------------- 读成绩和代码 ------ #


def read_urls(contest_id: int, player_id: int, version_id: int) -> List[str]:
    base = "%s/contests/%d" % (ADMIN, contest_id)
    return [base + "/scores", base + "/players", base + "/judge/versions?player_id=%d" % player_id,
            base + "/judge/versions/%d/content" % version_id]


def test_读权限_成绩_名单_版本_原文都能读_不能导入(client, admin_headers, contest, enrolled, player, app) -> None:
    created = client.post("%s/contests/%d/problems" % (ADMIN, contest["id"]), headers=admin_headers, json=[{"ident": "sum"}])
    assert created.status_code == 200, created.text
    old, new = "// 旧版 注释\r\n".encode("gbk"), b"int main(){}\n"
    for data in (old, new):
        submit(client, enrolled, {"sum/sum.cpp": data})
    score = client.put("%s/contests/%d/judge/score" % (ADMIN, contest["id"]), headers=admin_headers,
                       json={"player_id": player["id"], "problem": "sum", "score": 70, "max_score": 100})
    assert score.status_code == 200, score.text

    issued = issue(client, admin_headers, [contest["id"]], permissions=["read_results"])
    assert issued["permissions"] == ["read_results"]
    headers = bearer(issued["token"])
    assert client.get("%s/contests" % ADMIN, headers=headers).json()["total"] == 1

    scores_url, players_url, versions_url, _ = read_urls(contest["id"], player["id"], 0)
    (row,) = [r for r in client.get(scores_url, headers=headers).json()["rows"] if r["player_id"] == player["id"]]
    assert (row["total"], row["cells"][0]["problem"], row["cells"][0]["score"]) == (70, "sum", 70)
    assert player["id"] in [p["id"] for p in client.get(players_url, headers=headers).json()["items"]]
    versions = client.get(versions_url, headers=headers).json()["items"]
    assert [(v["problem"], v["current"], v["judge"]) for v in versions] == [("sum", False, None), ("sum", True, None)]
    for version, data in zip(versions, (old, new)):
        got = client.get(read_urls(contest["id"], player["id"], version["id"])[3], headers=headers)
        assert got.status_code == 200 and got.content == data  # 逐字节原样，不转码
    with app.state.ctx.db.session() as session:
        assert session.get(AccessToken, issued["id"]).use_count == 6

    for refused in (preview(client, contest["id"], headers, "a"),
                    apply(client, contest["id"], headers, {"token": "0" * 32, "problems": []})):
        assert (refused.status_code, refused.json()["code"]) == (403, "forbidden")


def test_没有读权限的令牌_行为不变(client, admin_headers, contest, player, app) -> None:
    """不带 permissions 签发 = 加权限之前的令牌。"""
    issued = issue(client, admin_headers)
    assert issued["permissions"] == ["import"]
    headers = bearer(issued["token"])
    for url in read_urls(contest["id"], player["id"], 1):
        response = client.get(url, headers=headers)
        assert (response.status_code, response.json()["code"]) == (403, "forbidden"), url
    assert events(app, "access_token")[-1][0] == "warning"
    assert preview(client, contest["id"], headers, "sum").status_code == 200


def test_读权限也只认限定的场次_不能拿本场次的地址取别场的代码(client, admin_headers, contest, enrolled, player) -> None:
    submit(client, enrolled, {"sum/sum.cpp": b"int main(){}\n"})
    other = make_contest(client, admin_headers, "other")
    headers = bearer(issue(client, admin_headers, [other["id"]], permissions=["read_results"])["token"])
    (version,) = client.get(read_urls(contest["id"], player["id"], 0)[2], headers=admin_headers).json()["items"]
    for url in read_urls(contest["id"], player["id"], version["id"]):
        response = client.get(url, headers=headers)
        assert (response.status_code, response.json()["code"]) == (403, "access_token_scope"), url
    for url in read_urls(other["id"], player["id"], version["id"])[2:]:
        response = client.get(url, headers=headers)
        assert (response.status_code, response.json()["code"]) == (404, "not_found"), url


def test_代码内容已不在服务端时_410(client, admin_headers, contest, enrolled, player, app) -> None:
    submit(client, enrolled, {"sum/sum.cpp": b"int main(){}\n"})
    (version,) = client.get(read_urls(contest["id"], player["id"], 0)[2], headers=admin_headers).json()["items"]
    app.state.ctx.blobs.path_for(version["sha256"]).unlink()
    response = client.get(read_urls(contest["id"], player["id"], version["id"])[3], headers=admin_headers)
    assert (response.status_code, response.json()["code"]) == (410, "gone")


# --------------------------------------------------------- 进行中覆盖 ------ #


def test_进行中覆盖要确认_新建不用(client, admin_headers, contest, app) -> None:
    body = preview(client, contest["id"], admin_headers, "sum").json()
    assert body["contest_in_progress"] is True
    assert apply(client, contest["id"], admin_headers, body).json()["created"] == 1

    body = preview(client, contest["id"], admin_headers, "sum", "new").json()
    refused = apply(client, contest["id"], admin_headers, body)
    assert (refused.status_code, refused.json()["code"]) == (409, "contest_in_progress")
    assert refused.json()["details"] == {"idents": ["sum"], "confirm": "confirm_overwrite"}
    problems = client.get("%s/contests/%d/problems" % (ADMIN, contest["id"]), headers=admin_headers).json()
    assert problems["total"] == 1  # 整批都没落库
    # 暂存还在：同一个 token 带上确认重发即可，不用重新上传
    done = apply(client, contest["id"], admin_headers, body, confirm_overwrite=True)
    assert done.status_code == 200 and (done.json()["created"], done.json()["updated"]) == (1, 1), done.text
    assert "覆盖 1 道（sum）" in events(app, "judge_import")[-1][1]


@pytest.mark.parametrize("status, starts, ends, blocked", [
    ("draft", None, None, False),
    ("draft", 1, 5, False),      # 备赛：时间定好了、还没开考
    ("draft", -1, 1, True),      # 已经在时间窗里
    ("closed", -5, -1, False),
    ("frozen", None, None, True),
])
def test_什么算进行中(client, admin_headers, app, status, starts, ends, blocked) -> None:
    row = make_contest(client, admin_headers, "c")
    assert apply(client, row["id"], admin_headers, preview(client, row["id"], admin_headers, "a").json()).status_code == 200
    with app.state.ctx.db.session() as session:
        contest = session.get(Contest, row["id"])
        contest.status = status
        contest.starts_at = None if starts is None else utcnow() + timedelta(hours=starts)
        contest.ends_at = None if ends is None else utcnow() + timedelta(hours=ends)
    body = preview(client, row["id"], admin_headers, "a").json()
    assert body["contest_in_progress"] is blocked
    assert apply(client, row["id"], admin_headers, body).status_code == (409 if blocked else 200)


# ----------------------------------------------------------- 接口契约 ------ #

#: 对外承诺的字段。**只能加不能删改**；动到这里就要同步 docs/reference/integration-api.md，
#: 并在 CHANGELOG.md 的「对外接口」里说明；不兼容的改动还要给 INTEGRATION_API_VERSION 加 1
STABLE: Dict[str, Dict[str, set]] = {
    "ContestOut": {"fields": {"id", "slug", "name", "status", "starts_at", "ends_at"}},
    "JudgeImportPreviewOut": {"fields": {
        "token", "format", "problems", "warnings", "existing_idents", "contest_in_progress"}},
    "JudgeImportItemOut": {"fields": {
        "key", "source_name", "ident", "title", "exists", "action", "judge_mode", "problem_type", "time_limit_ms",
        "memory_limit_mb", "io_mode", "cases", "subtasks", "total_score", "has_checker", "warnings", "errors"}},
    "JudgeImportApplyIn": {"fields": {"token", "items", "set_builtin", "confirm_overwrite"},
                           "required": {"token"}},
    "JudgeImportApplyItem": {"fields": {"key", "ident", "action"}, "required": {"key", "ident", "action"}},
    "JudgeImportOut": {"fields": {"created", "updated", "skipped", "problems"}},
    "NoticeOut": {"fields": {"code", "message"}},
    "AccessTokenIn": {"fields": {"name", "contest_ids", "expires_days", "permissions"},
                      "required": {"name", "contest_ids", "expires_days"}},
    "AccessTokenSelfOut": {"fields": {"name", "permissions", "contest_ids", "expires_at"}},
    "ScoreMatrixOut": {"fields": {"contest_id", "columns", "rows"}},
    "ProblemColumnOut": {"fields": {"ident", "title", "declared"}},
    "ScoreRowOut": {"fields": {"player_id", "player_no", "player_name", "total", "cells"}},
    "ScoreCellOut": {"fields": {
        "problem", "score", "max_score", "status", "parse_status", "submitted", "updated_at"}},
    "PlayerOut": {"fields": {"id", "player_no", "name", "seat", "group_name"}},
    "SourceVersionOut": {"fields": {
        "id", "player_id", "rel_path", "sha256", "size", "received_at", "problem", "current", "judge", "in_matrix",
        "manual"}},
    "VersionJudgeOut": {"fields": {"status", "score", "max_score", "outcome", "finished_at"}},
}


def test_对外接口的字段没有被删改(client, app) -> None:
    schemas: Dict[str, Any] = app.openapi()["components"]["schemas"]
    for name, expected in STABLE.items():
        have = schemas[name]
        missing = expected["fields"] - set(have["properties"])
        assert not missing, "%s 少了对外承诺的字段：%s" % (name, sorted(missing))
        if "required" in expected:
            assert set(have.get("required", [])) == expected["required"], "%s 的必填字段变了，旧的调用方会 422" % name
    health = client.get("/healthz").json()
    assert health["ok"] is True and health["version"] and health["integration_api"] == 1


def test_文档写全了对外接口(app) -> None:
    text = DOC.read_text(encoding="utf-8")
    for _method, path in TOKEN_ROUTES:
        assert path.replace("{contest_id}", "{id}") in text, path
    for name, expected in STABLE.items():
        for field in expected["fields"]:
            assert "`%s`" % field in text or '"%s"' % field in text, (name, field)
    for code in ("access_token_invalid", "access_token_expired", "access_token_scope", "forbidden",
                 "contest_in_progress", "confirmation_required", "confirmation_changed", "import_token_expired", "ident_conflict", "validation_error"):
        assert "`%s`" % code in text, code


def test_文档里的场次状态与代码一致() -> None:
    (line,) = [row for row in DOC.read_text(encoding="utf-8").splitlines() if row.startswith("- `status`：")]
    assert tuple(re.findall(r"`(\w+)`", line)[1:]) == ContestStatus.ALL


# ---------------------------------------------------------------- 工作台启动命令 ---- #


def test_工作台启动命令_能改_留空恢复默认_改动进审计日志(client: TestClient, admin_headers: dict) -> None:
    url = "%s/settings/workbench" % ADMIN
    default = client.get(url, headers=admin_headers).json()["command"]
    assert default == "npx @muyangplus/algohone panel"
    changed = client.put(url, json={"command": "  npx oi-workbench@next panel "}, headers=admin_headers)
    assert changed.json() == {"command": "npx oi-workbench@next panel"}
    assert client.get(url, headers=admin_headers).json() == changed.json()
    assert client.put(url, json={"command": ""}, headers=admin_headers).json()["command"] == default
    with client.app.state.ctx.db.session() as session:
        rows = session.execute(select(EventLog.message).where(EventLog.category == "workbench")).scalars().all()
    assert len(rows) == 2 and "npx oi-workbench@next panel" in rows[0]


@pytest.mark.parametrize("command", ["a\nb", "x" * 301, "npx w panel --token algogauge_abc"])
def test_工作台启动命令_多行_太长_带令牌都拒绝(client: TestClient, admin_headers: dict, command: str) -> None:
    response = client.put("%s/settings/workbench" % ADMIN, json={"command": command}, headers=admin_headers)
    assert response.status_code == 400, response.text


def test_工作台启动命令_访问令牌读不到也改不了(client: TestClient, admin_headers: dict) -> None:
    headers = bearer(issue(client, admin_headers)["token"])
    url = "%s/settings/workbench" % ADMIN
    assert client.get(url, headers=headers).status_code in (401, 403)
    assert client.put(url, json={"command": "x"}, headers=headers).status_code in (401, 403)
