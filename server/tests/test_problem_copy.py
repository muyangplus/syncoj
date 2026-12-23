"""从其他场次选题（§4.16）。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from syncoj_server.models import Problem, ProblemFile
from test_builtin_judge import AB, AB_DATA  # noqa: F401
from test_contest_clone import API, seed


@pytest.fixture()
def other(client, admin_headers) -> dict:
    response = client.post(API + "/contests", json={"name": "新一场", "slug": "next"}, headers=admin_headers)
    assert response.status_code == 200, response.text
    return response.json()


def source_id(app) -> int:
    with app.state.ctx.db.session() as session:
        return session.execute(select(Problem.id).where(Problem.ident == "A")).scalars().first()


def copy(client, headers, contest, *items):
    return client.post("%s/contests/%d/problems/copy" % (API, contest["id"]), json={"items": list(items)}, headers=headers)


def test_设置与文件都带过来_排在已有题目之后(app, client, admin_headers, contest, other) -> None:
    seed(app, contest["id"])
    ctx = app.state.ctx
    statement, size = ctx.blobs.put_bytes(b"statement")
    std, std_size = ctx.blobs.put_bytes(b"int main(){}")
    with ctx.db.session() as session:
        row = session.execute(select(Problem)).scalar_one()
        row.std_sha256, row.std_name, row.std_size = std, "std.cpp", std_size
        session.add(ProblemFile(problem_id=row.id, kind="statement", path="a.pdf", sha256=statement, size=size))
    client.post("%s/contests/%d/problems" % (API, other["id"]), json=[{"ident": "x", "order_index": 7}], headers=admin_headers)

    response = copy(client, admin_headers, other, {"problem_id": source_id(app)})
    assert response.status_code == 200, response.text
    [out] = response.json()["problems"]
    assert (out["ident"], out["order_index"], out["contest_id"]) == ("A", 8, other["id"])
    with ctx.db.session() as session:
        old, new = (session.execute(select(Problem).where(Problem.contest_id == c["id"], Problem.ident == "A"))
                    .scalar_one() for c in (contest, other))
        for column in Problem.__table__.columns:
            if column.name not in ("id", "contest_id", "created_at", "order_index"):
                assert getattr(new, column.name) == getattr(old, column.name), column.name
        files = session.execute(select(ProblemFile).where(ProblemFile.problem_id == new.id)).scalars().all()
        assert [(f.kind, f.path, f.sha256) for f in files] == [("statement", "a.pdf", statement)]
        sha = new.testdata_sha256
    # 考前选进来的题带着标程和数据包：自动验一次
    [result] = client.get("%s/contests/%d/judge/verify" % (API, other["id"]), headers=admin_headers).json()["items"]
    assert result["state"] == "queued"

    # 删掉原场次，这一场的内容还在
    assert client.delete("%s/contests/%d" % (API, contest["id"]), params={"confirm": contest["slug"]},
                         headers=admin_headers).status_code == 200
    assert all(ctx.blobs.has(item) for item in (sha, std, statement))


def test_标识冲突整批不动_改名后可以(app, client, admin_headers, contest, other) -> None:
    seed(app, contest["id"])
    client.post("%s/contests/%d/problems" % (API, contest["id"]), json=[{"ident": "B"}], headers=admin_headers)
    client.post("%s/contests/%d/problems" % (API, other["id"]), json=[{"ident": "A"}], headers=admin_headers)
    listed = client.get("%s/contests/%d/problems" % (API, contest["id"]), headers=admin_headers).json()["items"]
    ids = {row["ident"]: row["id"] for row in listed}

    response = copy(client, admin_headers, other, {"problem_id": ids["B"]}, {"problem_id": ids["A"]})
    assert response.status_code == 409 and response.json()["code"] == "ident_conflict"
    assert response.json()["details"]["idents"] == ["A"]
    # 两道互相重名也算
    assert copy(client, admin_headers, other, {"problem_id": ids["B"], "ident": "C"},
                {"problem_id": ids["A"], "ident": "C"}).status_code == 409
    listed = client.get("%s/contests/%d/problems" % (API, other["id"]), headers=admin_headers).json()
    assert listed["total"] == 1

    assert copy(client, admin_headers, other, {"problem_id": ids["B"]},
                {"problem_id": ids["A"], "ident": "A2"}).status_code == 200


def test_不合法的请求(app, client, admin_headers, contest, other) -> None:
    seed(app, contest["id"])
    one = {"problem_id": source_id(app)}
    assert copy(client, admin_headers, other).status_code == 422
    assert copy(client, admin_headers, other, {"problem_id": 9999}).status_code == 404
    assert copy(client, admin_headers, other, one, dict(one, ident="B")).status_code == 400
    assert copy(client, admin_headers, other, dict(one, ident="a/b")).status_code == 400
