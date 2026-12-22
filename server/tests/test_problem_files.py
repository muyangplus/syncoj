"""题面与附件（ADR-0021）：随原生包导入、只在管理端下载、删除与回收、别的通道都看不到。"""

from __future__ import annotations

import hashlib
import json

import pytest

from test_builtin_judge import submit, worker_token  # noqa: F401  worker_token 是 fixture
from test_judge_export_api import export_zip
from test_judge_import_api import ADMIN, accept_all, apply, make_contest, preview
from test_problem_io_types import _zip

DATA = _zip({"1.in": "1 2\n", "1.ans": "3\n"})
STATEMENT = {"problem.md": "# 绝密题面".encode("utf-8"), "图/a.png": b"\x89PNG"}
ATTACHMENTS = {"sample/ab1.in": b"1 2\n"}


def package(version: int = 3, statement=STATEMENT, attachments=ATTACHMENTS, tweak=None) -> bytes:
    """一道题 ab 的原生包。``statement`` / ``attachments`` 为 None = 清单里不写这个键。"""
    files = {"ab/testdata.zip": DATA}
    problem = {"ident": "ab", "judge_mode": "builtin",
               "testdata": {"path": "ab/testdata.zip", "name": "ab.zip", "size": len(DATA),
                            "sha256": hashlib.sha256(DATA).hexdigest()}}
    for folder, contents in (("statement", statement), ("attachments", attachments)):
        if contents is None:
            continue
        problem[folder] = []
        for name, data in contents.items():
            path = "ab/%s/%s" % (folder, name)
            files[path] = data
            problem[folder].append({"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    if tweak:
        tweak(problem)
    manifest = {"format": "syncoj-judge", "version": version, "requires": ["problem_files"], "problems": [problem]}
    files["syncoj-problems.json"] = json.dumps(manifest)
    return _zip(files)


def load(client, contest, headers, data: bytes) -> dict:
    body = preview(client, contest, headers, data).json()
    response = apply(client, contest, headers, body["token"], accept_all(body), confirm_overwrite=True)
    assert response.status_code == 200, response.text
    return response.json()["problems"][0]


def listed(client, problem, headers) -> list:
    body = client.get("%s/problems/%d/files" % (ADMIN, problem["id"]), headers=headers).json()
    assert body["total"] == len(body["items"])
    return body["items"]


def names(items) -> list:
    return [(item["kind"], item["path"]) for item in items]


ALL = [("statement", "problem.md"), ("statement", "图/a.png"), ("attachment", "sample/ab1.in")]


def test_导入后能列出下载_再导出字节不变(client, contest, admin_headers) -> None:
    shown = preview(client, contest, admin_headers, package()).json()["problems"][0]
    assert (shown["statement_files"], shown["attachments"], shown["errors"]) == (2, 1, [])
    problem = load(client, contest, admin_headers, package())
    items = listed(client, problem, admin_headers)
    assert names(items) == ALL
    url = "%s/problems/%d/files/%d" % (ADMIN, problem["id"], items[0]["id"])
    response = client.get(url, headers=admin_headers)
    assert response.content == STATEMENT["problem.md"]
    assert response.headers["content-disposition"].startswith("attachment")
    assert client.get(url).status_code == 401

    archive = export_zip(client, "%s/contests/%d/judge-export?format=syncoj" % (ADMIN, contest["id"]), admin_headers)
    manifest = json.loads(archive.read("syncoj-problems.json"))
    assert (manifest["version"], manifest["requires"]) == (3, ["problem_files"])
    assert archive.read("ab/statement/图/a.png") == STATEMENT["图/a.png"]
    target = make_contest(client, admin_headers, "files-round-trip")
    again = load(client, target, admin_headers, _zip({n: archive.read(n) for n in archive.namelist()}))
    assert [(i["path"], i["sha256"]) for i in listed(client, again, admin_headers)] == [
        (i["path"], i["sha256"]) for i in items]
    # 别的题目的文件不能从这道题下面取
    assert client.get("%s/problems/%d/files/%d" % (ADMIN, again["id"], items[0]["id"]),
                      headers=admin_headers).status_code == 404
    for fmt in ("hoj", "lemonlime", "hydro"):
        report = client.get("%s/contests/%d/judge-export/preview?format=%s" % (ADMIN, contest["id"], fmt),
                            headers=admin_headers)
        assert "files_not_exported" in report.text, fmt


def test_覆盖导入_写了才换_没写不动_旧内容回收(client, contest, admin_headers) -> None:
    blobs = client.app.state.ctx.blobs
    problem = load(client, contest, admin_headers, package())
    old = {item["path"]: item["sha256"] for item in listed(client, problem, admin_headers)}
    load(client, contest, admin_headers, package(statement=None, attachments=None))
    load(client, contest, admin_headers, package(version=1))  # 旧版本没有这两个键：写了也不认
    assert names(listed(client, problem, admin_headers)) == ALL
    load(client, contest, admin_headers, package(statement={"problem.md": b"v2"}, attachments=None))
    assert names(listed(client, problem, admin_headers)) == [("statement", "problem.md")]
    assert not any(blobs.has(sha) for sha in old.values())
    load(client, contest, admin_headers, package(statement={}, attachments=None))
    assert listed(client, problem, admin_headers) == []


@pytest.mark.parametrize("how", ["file", "problem", "clear", "contest"])
def test_删除后内容一并回收(client, contest, admin_headers, how) -> None:
    problem = load(client, contest, admin_headers, package())
    items = listed(client, problem, admin_headers)
    blobs = client.app.state.ctx.blobs
    assert all(blobs.has(item["sha256"]) for item in items)
    if how == "file":
        for item in items:
            assert client.delete("%s/problems/%d/files/%d" % (ADMIN, problem["id"], item["id"]),
                                 headers=admin_headers).status_code == 200
        assert listed(client, problem, admin_headers) == []
    elif how == "problem":
        client.delete("%s/problems/%d?confirm=ab" % (ADMIN, problem["id"]), headers=admin_headers)
    elif how == "clear":
        client.post("%s/contests/%d/problems/clear" % (ADMIN, contest["id"]), json={"confirm": contest["slug"]},
                    headers=admin_headers)
    else:
        client.delete("%s/contests/%d?confirm=%s" % (ADMIN, contest["id"], contest["slug"]), headers=admin_headers)
    assert not any(blobs.has(item["sha256"]) for item in items)


def test_复制场次带上题面_删掉原场次不影响(client, contest, admin_headers) -> None:
    load(client, contest, admin_headers, package())
    copied = client.post("%s/contests/%d/clone" % (ADMIN, contest["id"]), json={"name": "第二场"},
                         headers=admin_headers).json()
    problem = client.get("%s/contests/%d/problems" % (ADMIN, copied["id"]), headers=admin_headers).json()["items"][0]
    client.delete("%s/contests/%d?confirm=%s" % (ADMIN, contest["id"], contest["slug"]), headers=admin_headers)
    items = listed(client, problem, admin_headers)
    assert names(items) == ALL
    url = "%s/problems/%d/files/%d" % (ADMIN, problem["id"], items[0]["id"])
    assert client.get(url, headers=admin_headers).content == STATEMENT["problem.md"]


def _outside(problem) -> None:
    problem["statement"][0]["path"] = "other/statement/problem.md"


def _dotdot(problem) -> None:
    problem["statement"][0]["path"] = "ab/statement/../testdata.zip"


def _twice(problem) -> None:
    problem["statement"].append(problem["statement"][0])


def _hash(problem) -> None:
    problem["attachments"][0]["sha256"] = "0" * 64


def _size(problem) -> None:
    problem["attachments"][0]["size"] += 1


def _gone(problem) -> None:
    problem["attachments"][0]["path"] = "ab/attachments/none"


@pytest.mark.parametrize("tweak, code", [
    (_outside, "bad_manifest"), (_dotdot, "bad_manifest"), (_twice, "bad_manifest"),
    (_hash, "sha_mismatch"), (_size, "sha_mismatch"), (_gone, "missing_file"),
])
def test_清单与内容对不上_这道题不能导入(client, contest, admin_headers, tweak, code) -> None:
    shown = preview(client, contest, admin_headers, package(tweak=tweak)).json()["problems"][0]
    assert [e["code"] for e in shown["errors"]] == [code] and shown["action"] == "skip"


def test_个数与合计大小有上限(client, contest, admin_headers, monkeypatch) -> None:
    from syncoj_server.services.problem_io import native

    many = {"%d.txt" % i: b"" for i in range(native.MAX_FILES)}
    shown = preview(client, contest, admin_headers, package(statement=many)).json()["problems"][0]
    assert [e["code"] for e in shown["errors"]] == ["files_too_many"]
    monkeypatch.setattr(native, "MAX_FILES_BYTES", 8)
    shown = preview(client, contest, admin_headers, package()).json()["problems"][0]
    assert [e["code"] for e in shown["errors"]] == ["files_too_large"]


def test_选手机与评测机都看不到题面(client, contest, admin_headers, enrolled, worker_token) -> None:  # noqa: F811
    load(client, contest, admin_headers, package())
    submit(client, enrolled, {"ab/ab.cpp": b"int main(){}"})
    client.post("%s/contests/%d/judge/builtin" % (ADMIN, contest["id"]), json={"force": True}, headers=admin_headers)
    task = client.post("/api/v1/judge/lease", headers={"Authorization": "Bearer " + worker_token})
    assert task.status_code == 200
    from conftest import do_tick as tick

    reply = tick(client, enrolled["token"], [], machine_id=enrolled["machine_id"])
    for text in (task.text, json.dumps(reply, ensure_ascii=False)):
        assert "problem.md" not in text and hashlib.sha256(STATEMENT["problem.md"]).hexdigest() not in text
