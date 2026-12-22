"""成绩统计与排名（§13.1）。

最要紧的一条：没有分数的格子（未交 / 待评测 / 未解析）不能当成 0 分混进均值。
"""

from __future__ import annotations

from typing import Dict

from fastapi.testclient import TestClient

from syncoj_server.models import JudgeRun, Problem, SourceFile
from syncoj_server.services.score_stats import BUCKETS, bucket_of

URL = "/api/v1/admin/contests/%d/scores/stats"


def _seed(app, client: TestClient, headers: dict, cid: int) -> Dict[str, int]:
    imported = client.post(
        "/api/v1/admin/contests/%d/players" % cid,
        json=[
            {"player_no": "S001", "name": "甲", "group_name": "一班"},
            {"player_no": "S002", "name": "乙", "group_name": "一班"},
            {"player_no": "S003", "name": "丙", "group_name": "二班"},
            {"player_no": "S004", "name": "丁", "group_name": "二班"},
            {"player_no": "S005", "name": "戊"},
        ],
        headers=headers,
    )
    assert imported.status_code == 200, imported.text
    ids = {row["player_no"]: row["id"] for row in imported.json()["players"]}
    with app.state.ctx.db.session() as session:
        for index, ident in enumerate(("apple", "banana")):
            session.add(Problem(contest_id=cid, ident=ident, order_index=index))
        for no, path in (("S003", "banana/banana.cpp"), ("S004", "apple/apple.cpp")):
            session.add(SourceFile(player_id=ids[no], rel_path=path, sha256="0" * 64))
        for no, ident, score, status in (
            ("S001", "apple", 100, "ok"),
            ("S001", "banana", 50, "manual"),
            ("S002", "apple", 0, "ok"),  # 真的 0 分：要算进均值
            ("S002", "banana", 150, "ok"),
            ("S003", "apple", 50, "ok"),  # banana 交了没评
            ("S004", "banana", None, "unparsed"),
        ):
            session.add(JudgeRun(
                contest_id=cid, player_id=ids[no], problem=ident, score=score,
                max_score=None if score is None else (100 if ident == "apple" else 200),
                parse_status=status,
            ))
    return ids


def _get(client: TestClient, headers: dict, cid: int, **params) -> dict:
    response = client.get(URL % cid, params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_cells_without_a_score_never_count_as_zero(app, client, admin_headers, contest) -> None:
    _seed(app, client, admin_headers, contest["id"])
    body = _get(client, admin_headers, contest["id"])

    apple, banana = body["problems"]
    assert (apple["count"], apple["mean"], apple["median"]) == (3, 50.0, 50.0)
    assert (apple["highest"], apple["lowest"], apple["full_score"]) == (100, 0, 100)
    assert (apple["pending"], apple["unparsed"], apple["missing"]) == (1, 0, 1)
    assert (banana["count"], banana["mean"]) == (2, 100.0)
    assert (banana["pending"], banana["unparsed"], banana["missing"]) == (1, 1, 1)

    assert body["players"] == 5
    assert body["full_score"] == 300
    assert body["total"]["count"] == 3
    assert body["total"]["mean"] == round((150 + 150 + 50) / 3, 2)
    assert body["incomplete"] == 2, "丙有一题待评测、丁一题待评测一题未解析"


def test_ranking_shares_ties_and_leaves_unscored_players_unranked(
    app, client, admin_headers, contest
) -> None:
    _seed(app, client, admin_headers, contest["id"])
    rows = _get(client, admin_headers, contest["id"])["ranking"]
    assert [(r["player_no"], r["total"], r["rank"], r["group_rank"]) for r in rows] == [
        ("S001", 150, 1, 1),
        ("S002", 150, 1, 1),
        ("S003", 50, 3, 1),
        ("S004", None, None, None),
        ("S005", None, None, None),
    ]


def test_group_filter_narrows_everything_but_the_group_table(
    app, client, admin_headers, contest
) -> None:
    _seed(app, client, admin_headers, contest["id"])
    whole = _get(client, admin_headers, contest["id"])
    second = _get(client, admin_headers, contest["id"], group="二班")
    assert second["players"] == 2
    assert [r["player_no"] for r in second["ranking"]] == ["S003", "S004"]
    assert second["ranking"][0]["rank"] == 3, "名次仍是全场名次"
    assert second["problems"][0]["mean"] == 50.0
    assert second["groups"] == whole["groups"]

    assert [g["name"] for g in whole["groups"]] == ["一班", "二班", ""], "没填分组的排最后"
    first = whole["groups"][0]
    assert (first["players"], first["count"], first["mean"]) == (2, 2, 150.0)
    assert [p["mean"] for p in first["problems"]] == [50.0, 100.0]
    ungrouped = _get(client, admin_headers, contest["id"], group="")
    assert [r["player_no"] for r in ungrouped["ranking"]] == ["S005"]


def test_buckets_keep_zero_and_full_apart() -> None:
    names = [BUCKETS[bucket_of(score, 100)] for score in (0, 1, 19, 20, 59, 60, 99, 100, 120)]
    assert names == ["0", "1–19", "1–19", "20–39", "40–59", "60–79", "80–99", "满分", "满分"]
    assert bucket_of(10, None) is None


def test_empty_contest_and_unknown_contest(client, admin_headers, contest) -> None:
    body = _get(client, admin_headers, contest["id"])
    assert body["total"] == {
        "count": 0, "mean": None, "median": None, "highest": None, "lowest": None, "stdev": None,
    }
    assert body["full_score"] is None and body["ranking"] == []
    assert client.get(URL % 9999, headers=admin_headers).status_code == 404
    assert client.get(URL % contest["id"]).status_code == 401
