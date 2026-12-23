"""选手列表与代码台账的筛选、排序都在服务端做：结果覆盖全场，不是只看当前这一页。"""

from __future__ import annotations

import pytest

from conftest import declared_upload

ADMIN = "/api/v1/admin"


def listing(client, headers, contest, what: str, **params) -> dict:
    response = client.get(
        "%s/contests/%d/%s" % (ADMIN, contest["id"], what), params=params, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


def numbers(page: dict) -> list:
    return [item["player_no"] for item in page["items"]]


@pytest.fixture()
def crowd(client, admin_headers, contest, enrolled) -> dict:
    """S001 有在线的机器；另外三个人没有机器。"""
    response = client.post(
        "%s/contests/%d/players" % (ADMIN, contest["id"]),
        json=[
            {"player_no": "S002", "name": "李四", "seat": "A2"},
            {"player_no": "S003", "name": "王五", "seat": "B1"},
            {"player_no": "T_01", "name": "赵六", "seat": "B2"},
        ],
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    response = client.post(
        "%s/contests/%d/problems" % (ADMIN, contest["id"]),
        json=[{"ident": "p1", "title": "一"}, {"ident": "p2", "title": "二"}],
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    return enrolled


@pytest.mark.parametrize("q,expected", [
    ("s00", ["S001", "S002", "S003"]),
    ("五", ["S003"]),
    ("B", ["S003", "T_01"]),
    (" S002 ", ["S002"]),
    ("_", ["T_01"]),
    ("%", []),
])
def test_选手按考号姓名座位搜(client, admin_headers, contest, crowd, q, expected) -> None:
    page = listing(client, admin_headers, contest, "players", q=q)
    assert numbers(page) == expected
    assert page["total"] == len(expected)


def test_离线的人不论在第几页都筛得出排得前(client, admin_headers, contest, crowd) -> None:
    declared_upload(client, crowd, "p1/p1.cpp", b"int main(){}")

    offline = listing(client, admin_headers, contest, "players", online=False, limit=2)
    assert numbers(offline) == ["S002", "S003"] and offline["total"] == 3
    assert numbers(listing(client, admin_headers, contest, "players", online=True)) == ["S001"]

    first = listing(client, admin_headers, contest, "players", order="offline", limit=3)
    second = listing(client, admin_headers, contest, "players", order="offline", limit=3, offset=3)
    assert numbers(first) == ["S002", "S003", "T_01"] and numbers(second) == ["S001"]
    assert first["total"] == second["total"] == 4


def test_落后优先按没交的题数排全场(client, admin_headers, contest, crowd) -> None:
    declared_upload(client, crowd, "p1/p1.cpp", b"int main(){}")
    page = listing(client, admin_headers, contest, "players", order="behind", limit=3)
    assert numbers(page) == ["S002", "S003", "T_01"] and page["total"] == 4
    assert numbers(
        listing(client, admin_headers, contest, "players", order="behind", limit=3, offset=3)
    ) == ["S001"]


def test_台账按关键词与归题筛(client, admin_headers, contest, crowd) -> None:
    for path in ("p1/p1.cpp", "p2/p2.cpp"):
        assert declared_upload(client, crowd, path, path.encode()).status_code == 200

    def paths(**params) -> list:
        page = listing(client, admin_headers, contest, "files", **params)
        assert page["total"] >= len(page["items"])
        return [item["rel_path"] for item in page["items"]]

    assert paths(q="P1/") == ["p1/p1.cpp"]
    assert paths(q="张三") == ["p1/p1.cpp", "p2/p2.cpp"]
    assert paths(q="李四") == []
    assert paths(problem="p2") == ["p2/p2.cpp"]
    assert paths(matched=True, limit=1, offset=1) == ["p2/p2.cpp"]
    assert paths(matched=False) == []
    assert sorted(paths(order="recent")) == ["p1/p1.cpp", "p2/p2.cpp"]

    # 题目改名后，原来的文件立刻变成未归类
    [p2] = [
        item for item in listing(client, admin_headers, contest, "problems")["items"]
        if item["ident"] == "p2"
    ]
    client.patch("%s/problems/%d" % (ADMIN, p2["id"]), json={"ident": "p3"}, headers=admin_headers)
    assert paths(matched=False) == ["p2/p2.cpp"]


def test_参数不认得回422(client, admin_headers, contest) -> None:
    for what, params in (("players", {"order": "x"}), ("files", {"order": "x"})):
        response = client.get(
            "%s/contests/%d/%s" % (ADMIN, contest["id"], what), params=params, headers=admin_headers
        )
        assert response.status_code == 422, response.text
