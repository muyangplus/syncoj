"""两版代码对比（§12.17）。"""

from __future__ import annotations

import pytest

from conftest import sha256_of
from test_builtin_judge import submit
from test_manual_submit import PATH, player_of, url

from syncoj_server.services import code_diff

V1, V2 = b"int a;\nint b;\nint c;\n", b"int a;\nint x;\nint y;\nint c;\n"


@pytest.fixture()
def diff(client, admin_headers, contest):
    def run(base: int, target: int):
        return client.get(url(contest, "judge/versions/diff?base=%d&target=%d" % (base, target)), headers=admin_headers)
    return run


def version_ids(client, admin_headers, contest) -> dict:
    player = player_of(client, admin_headers, contest)
    items = client.get(
        url(contest, "judge/versions?player_id=%d" % player["id"]), headers=admin_headers
    ).json()["items"]
    return {v["sha256"]: v["id"] for v in items}


def test_给出全文与改动的行(client, admin_headers, contest, enrolled, diff) -> None:
    crlf = V2.replace(b"\n", b"\r\n")
    for data in (V1, V2, crlf):
        submit(client, enrolled, {PATH: data})
    ids = version_ids(client, admin_headers, contest)
    body = diff(ids[sha256_of(V1)], ids[sha256_of(V2)]).json()
    assert body["base_lines"] == ["int a;", "int b;", "int c;"]
    assert body["changes"] == [{"base_start": 1, "base_count": 1, "target_start": 1, "target_count": 2}]
    assert (body["added"], body["removed"], body["identical"]) == (2, 1, False)

    only_eol = diff(ids[sha256_of(V2)], ids[sha256_of(crlf)]).json()
    assert only_eol["changes"] == [] and only_eol["identical"] is False


def test_版本不存在或过大(client, admin_headers, contest, enrolled, diff) -> None:
    big = b"x\n" * (code_diff.MAX_LINES + 1)
    for data in (V1, big):
        submit(client, enrolled, {PATH: data})
    ids = version_ids(client, admin_headers, contest)
    assert diff(ids[sha256_of(V1)], 99999).status_code == 404
    assert diff(ids[sha256_of(V1)], ids[sha256_of(big)]).status_code == 413


def test_GBK代码正常显示_认不出编码就说明(client, admin_headers, contest, enrolled, diff) -> None:
    gbk, unknown = "int a; // 点数\n".encode("gbk"), b"int a; // \xff\xfe\n"
    for data in (V1, gbk, unknown):
        submit(client, enrolled, {PATH: data})
    ids = version_ids(client, admin_headers, contest)
    assert diff(ids[sha256_of(V1)], ids[sha256_of(gbk)]).json()["target_lines"] == ["int a; // 点数"]
    failed = diff(ids[sha256_of(V1)], ids[sha256_of(unknown)])
    assert (failed.status_code, failed.json()["code"]) == (422, "encoding_unknown")
    assert PATH in failed.json()["detail"]


def test_别的场次的版本拿不到(client, admin_headers, contest, enrolled) -> None:
    submit(client, enrolled, {PATH: V1})
    version = list(version_ids(client, admin_headers, contest).values())[0]
    other = client.post(
        "/api/v1/admin/contests", json={"slug": "other", "name": "另一场"}, headers=admin_headers
    ).json()
    response = client.get(
        url(other, "judge/versions/diff?base=%d&target=%d" % (version, version)), headers=admin_headers
    )
    assert response.status_code == 404


@pytest.mark.parametrize("base,target,expected", [
    ("", "a\nb\n", [(0, 0, 0, 2)]),
    ("a\nb\n", "", [(0, 2, 0, 0)]),
    ("a\na\n", "a\n", [(1, 1, 1, 0)]),
    ("a\nb\nc", "a\nb\nc\n", []),
])
def test_头尾裁剪(base, target, expected) -> None:
    assert code_diff.changes(
        code_diff.split_lines(base.encode()), code_diff.split_lines(target.encode())
    ) == expected
