"""考生查成绩（§13.3）与跨场次汇总（§13.4）。

考生查成绩最要紧的两条：默认什么都不给；考试中（含公布之后又重开的场次）绝不露出成绩。
"""

from __future__ import annotations

from datetime import timedelta

from syncoj_server.models import Contest, JudgeRun, Problem, SourceFile, utcnow

from conftest import make_roster
from test_player_login import CONTEXT, LOGIN, PASSWORD, PREVIEW, TOKEN_HEADER, add_players, make_contest, set_password


def publication(contest) -> str:
    return "/api/v1/admin/contests/%d/scores/publication" % contest["id"]


def patch(client, headers, contest, **body):
    response = client.patch("/api/v1/admin/contests/%d" % contest["id"], json=body, headers=headers)
    assert response.status_code == 200, response.text


def give_scores(app, contest, rows, idents=("apple", "banana", "cherry")):
    """``rows``：(player_id, 题目, 分数或 None)；每题满分 100。"""
    with app.state.ctx.db.session() as session:
        for index, ident in enumerate(idents):
            session.add(Problem(contest_id=contest["id"], ident=ident, order_index=index))
        for player_id, ident, score in rows:
            session.add(JudgeRun(
                contest_id=contest["id"], player_id=player_id, problem=ident, score=score,
                max_score=None if score is None else 100,
                parse_status="unparsed" if score is None else "ok",
            ))


def login(client, contest, player_no="S001"):
    response = client.post(
        LOGIN, json={"contest": contest["slug"], "player_no": player_no, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    return {TOKEN_HEADER: response.json()["token"]}


def seed(app, client, headers, contest):
    players = add_players(client, headers, contest, [
        {"player_no": "S001", "name": "甲"}, {"player_no": "S002", "name": "乙"},
    ])
    ids = {row["player_no"]: row["id"] for row in players}
    give_scores(app, contest, [
        (ids["S001"], "apple", 0), (ids["S001"], "banana", None),
        (ids["S002"], "apple", 77), (ids["S002"], "secret", 66),
    ])
    set_password(client, headers, contest)
    return ids


def test_default_is_hidden_and_publishing_shows_only_your_own(app, client, admin_headers, contest):
    seed(app, client, admin_headers, contest)
    me = login(client, contest)
    patch(client, admin_headers, contest, status="closed")
    assert client.get(CONTEXT, headers=me).json()["scores"] is None
    assert client.get(PREVIEW).json()["contests"] == []

    done = client.put(publication(contest), headers=admin_headers)
    assert done.status_code == 200, done.text
    body = done.json()
    assert body["published_at"] and body["over"] and body["has_player_password"]
    assert (body["players"], body["scored"], body["incomplete"]) == (2, 2, 1)

    response = client.get(CONTEXT, headers=me)
    scores = response.json()["scores"]
    assert (scores["total"], scores["full_score"]) == (0, None), "真的 0 分照给"
    assert [(p["problem"], p["state"], p["score"]) for p in scores["problems"]] == [
        ("apple", "scored", 0), ("banana", "pending", None), ("cherry", "missing", None),
    ]
    assert "77" not in str(scores) and "secret" not in response.text, "别人的成绩与题目不出现"

    # 考完之后机器不再对应场次：降级预览要列出它，考生才有地方登录
    preview = client.get(PREVIEW).json()["contests"]
    assert [(c["slug"], c["scores_published"], c["login_enabled"]) for c in preview] == [
        (contest["slug"], True, True)
    ]
    assert login(client, contest, "S002")

    assert client.delete(publication(contest), headers=admin_headers).json()["published_at"] is None
    assert client.get(CONTEXT, headers=me).json()["scores"] is None
    assert client.get(PREVIEW).json()["contests"] == []


def test_cannot_publish_before_everyone_is_done(app, client, admin_headers, contest):
    ids = seed(app, client, admin_headers, contest)

    def refused():
        response = client.put(publication(contest), headers=admin_headers)
        assert response.status_code == 409, response.text
        return response.json()["code"]

    assert refused() == "contest_in_progress"
    # 状态已结束、但有人延时还没到点
    with app.state.ctx.db.session() as session:
        row = session.get(Contest, contest["id"])
        row.status, row.ends_at = "closed", utcnow() - timedelta(minutes=5)
    extended = client.put(
        "/api/v1/admin/players/%d/extension" % ids["S002"], json={"extra_minutes": 30}, headers=admin_headers
    )
    assert extended.status_code == 200, extended.text
    patch(client, admin_headers, contest, status="closed")
    assert refused() == "contest_in_progress"

    client.put("/api/v1/admin/players/%d/extension" % ids["S002"], json={"extra_minutes": 0}, headers=admin_headers)
    patch(client, admin_headers, contest, clear_player_password=True)
    assert refused() == "player_password_required"


def test_reopening_withdraws_so_the_second_ending_does_not_leak(app, client, admin_headers, contest):
    ids = seed(app, client, admin_headers, contest)
    me = login(client, contest)
    patch(client, admin_headers, contest, status="closed")
    assert client.put(publication(contest), headers=admin_headers).status_code == 200

    patch(client, admin_headers, contest, status="running")
    assert client.get(CONTEXT, headers=me).json()["scores"] is None
    patch(client, admin_headers, contest, status="closed")
    assert client.get(CONTEXT, headers=me).json()["scores"] is None, "再次结束不会自己公布"

    # 给一名选手补时同样会重开场次
    with app.state.ctx.db.session() as session:
        session.get(Contest, contest["id"]).ends_at = utcnow() - timedelta(minutes=5)
    assert client.put(publication(contest), headers=admin_headers).status_code == 200
    client.put("/api/v1/admin/players/%d/extension" % ids["S002"], json={"extra_minutes": 30}, headers=admin_headers)
    assert client.get(publication(contest), headers=admin_headers).json()["published_at"] is None


def test_archived_contest_stops_showing_scores(app, client, admin_headers, contest):
    seed(app, client, admin_headers, contest)
    me = login(client, contest)
    patch(client, admin_headers, contest, status="closed")
    client.put(publication(contest), headers=admin_headers)
    patch(client, admin_headers, contest, status="archived")
    assert client.get(CONTEXT, headers=me).json()["scores"] is None
    assert client.get(PREVIEW).json()["contests"] == []


# --------------------------------------------------------------------------- #
# 跨场次汇总
# --------------------------------------------------------------------------- #


def test_roster_summary_totals_ranks_and_change(app, client, admin_headers):
    roster = make_roster(client, admin_headers, name="集训队", entries=[
        {"player_no": "S001", "name": "甲", "group_name": "一班"},
        {"player_no": "S002", "name": "乙"},
        {"player_no": "S003", "name": "丙"},
        {"player_no": "S004", "name": "丁"},
    ])
    first = make_contest(client, admin_headers, "m1", starts_at="2026-10-01T01:00:00Z", default_roster_id=roster["id"])
    second = make_contest(client, admin_headers, "m2", starts_at="2026-10-02T01:00:00Z", default_roster_id=roster["id"])
    other = make_contest(client, admin_headers, "other")

    people = [{"player_no": "S001", "name": "甲"}, {"player_no": "S002", "name": "乙"},
              {"player_no": "S003", "name": "丙"}, {"player_no": "X9", "name": "外来"}]
    a = {p["player_no"]: p["id"] for p in add_players(client, admin_headers, first, people)}
    people[2] = {"player_no": "S003", "name": "另一个人"}
    b = {p["player_no"]: p["id"] for p in add_players(client, admin_headers, second, people)}
    give_scores(app, first, [(a["S001"], "p", 50), (a["S002"], "p", 80), (a["S003"], "p", 10), (a["X9"], "p", 100)], ["p"])
    give_scores(app, second, [(b["S001"], "p", 90), (b["S002"], "p", 60), (b["S003"], "p", 99)], ["p", "q"])
    with app.state.ctx.db.session() as session:
        session.add(SourceFile(player_id=b["S001"], rel_path="q/q.cpp", sha256="0" * 64))

    url = "/api/v1/admin/rosters/%d/scores" % roster["id"]
    body = client.get(url, headers=admin_headers).json()
    assert [c["slug"] for c in body["contests"]] == ["m1", "m2"], "默认取这份名单的场次，按开考时间"
    assert [(c["scored"], c["name_mismatch"], c["outside"], c["incomplete"]) for c in body["contests"]] == [
        (3, 0, 1, 0), (2, 1, 1, 1),
    ]
    rows = {row["player_no"]: row for row in body["rows"]}
    assert [r["player_no"] for r in body["rows"]] == ["S001", "S002", "S003", "S004"]
    assert [(rows[n]["total"], rows[n]["rank"]) for n in ("S001", "S002", "S003", "S004")] == [
        (140, 1), (140, 1), (10, 3), (None, None),
    ]
    # 名次是名单内的：场外的 X9 考了 100 也不占名次
    assert [(c["rank"], c["change"]) for c in rows["S001"]["cells"]] == [(2, None), (1, 1)]
    assert [(c["rank"], c["change"]) for c in rows["S002"]["cells"]] == [(1, None), (2, -1)]
    mismatch = rows["S003"]["cells"][1]
    assert (mismatch["state"], mismatch["total"], mismatch["other_name"]) == ("name_mismatch", None, "另一个人")
    assert {c["state"] for c in rows["S004"]["cells"]} == {"absent"}

    picked = client.get(url, params={"contest_id": [other["id"], second["id"]]}, headers=admin_headers).json()
    assert {c["slug"] for c in picked["contests"]} == {"other", "m2"}
    elsewhere = make_roster(client, admin_headers, name="别的名单", entries=[{"player_no": "S001"}])
    foreign = make_contest(client, admin_headers, "foreign", default_roster_id=elsewhere["id"])
    refused = client.get(url, params={"contest_id": foreign["id"]}, headers=admin_headers)
    assert refused.status_code == 400, "考号各编各的，不跨名单猜"
    assert client.get(url, params={"contest_id": 999}, headers=admin_headers).status_code == 404
    assert client.get("/api/v1/admin/rosters/999/scores", headers=admin_headers).status_code == 404
