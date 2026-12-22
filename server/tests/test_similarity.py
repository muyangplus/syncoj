"""代码相似度比对（§13.2）。

守三件事：改名改排版瞒不过、各写各的不会很像、考试期间不会不打招呼就开算。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from typing import Dict

import pytest

from syncoj_server.models import Contest, Player, Problem, SourceFile
from syncoj_server.services import code_similarity, similarity_jobs
from syncoj_server.services.code_similarity import compare_problem, matching_lines, tokenize

DIJKSTRA = """#include <bits/stdc++.h>
using namespace std;
const int N = 100005; // 点数
struct Edge { int to, w; };
vector<Edge> g[N];
int n, m, s;
long long dis[N];
bool vis[N];
int main() {
    scanf("%d%d%d", &n, &m, &s);
    for (int i = 1; i <= m; i++) { int u, v, w; scanf("%d%d%d", &u, &v, &w); g[u].push_back({v, w}); }
    memset(dis, 0x3f, sizeof(dis));
    dis[s] = 0;
    priority_queue<pair<long long, int>> q;
    q.push({0, s});
    while (!q.empty()) {
        int u = q.top().second; q.pop();
        if (vis[u]) continue;
        vis[u] = 1;
        for (auto e : g[u]) if (dis[e.to] > dis[u] + e.w) { dis[e.to] = dis[u] + e.w; q.push({-dis[e.to], e.to}); }
    }
    for (int i = 1; i <= n; i++) printf("%lld ", dis[i]);
    return 0;
}
"""
FLOYD = """#include <cstdio>
int a[505][505], n, m;
int main() {
    scanf("%d%d", &n, &m);
    for (int i = 1; i <= n; i++) for (int j = 1; j <= n; j++) a[i][j] = i == j ? 0 : 1e9;
    for (int i = 1; i <= m; i++) { int u, v, w; scanf("%d%d%d", &u, &v, &w); a[u][v] = w; }
    for (int k = 1; k <= n; k++)
        for (int i = 1; i <= n; i++)
            for (int j = 1; j <= n; j++)
                if (a[i][k] + a[k][j] < a[i][j]) a[i][j] = a[i][k] + a[k][j];
    for (int i = 1; i <= n; i++) { for (int j = 1; j <= n; j++) printf("%d ", a[i][j]); puts(""); }
}
"""
#: 改名、换整数类型、改注释、每条语句换行
RENAMED = (
    DIJKSTRA.replace("dis", "d").replace("vis", "used").replace("Edge", "node").replace("e.to", "e.y")
    .replace("int to, w", "int y, w").replace("long long", "int").replace("// 点数", "/* 最大\n点数 */")
    .replace("; ", ";\n")
)


def _files(**texts: str):
    return [{"id": key, "text": text, "suffix": ".cpp"} for key, text in texts.items()]


# ---- 算法 ----


def test_renaming_and_reformatting_do_not_hide_a_copy() -> None:
    result = compare_problem(_files(a=DIJKSTRA, b=RENAMED, c=FLOYD))
    assert [row[:3] for row in result["pairs"]] == [["a", "b", 100]], "各写各的那份不该出现在列表里"


def test_moving_functions_around_is_still_found() -> None:
    parts = DIJKSTRA.split("int main() {")
    helper = "int add(int a, int b) { int c = a; while (b) { c ^= b; b = (c & b) << 1; } return c; }\n"
    moved = parts[0] + helper + "int main() {" + parts[1]
    assert compare_problem(_files(a=DIJKSTRA, b=moved))["pairs"][0][2] >= 80


def test_fragments_most_people_share_do_not_count() -> None:
    template = DIJKSTRA
    own = [
        "int f%d(int x) { %s return x; }\n" % (i, " ".join(
            "x %s= %s;" % (op, name) for op, name in zip("+-*/%^&|" * 3, bin(1000 + i * 37)[2:].replace("0", "a ").replace("1", "b[i] ").split())
        ))
        for i in range(12)
    ]
    result = compare_problem(_files(**{"p%02d" % i: template + own[i] for i in range(12)}))
    assert result["common"], "12 份都有的模板要被认出来"
    assert not [row for row in result["pairs"] if row[2] == 100]


def test_short_code_is_reported_not_compared() -> None:
    tiny = "#include <cstdio>\nint main(){int a,b;scanf(\"%d%d\",&a,&b);printf(\"%d\",a+b);}\n"
    result = compare_problem(_files(a=tiny, b=tiny))
    assert result["pairs"] == [] and result["short"] == ["a", "b"]


def test_tokenizer_line_numbers_and_languages() -> None:
    assert tokenize("/* a\nb */ int x;\n\nx = 12;", ".cpp") == [
        ("int", 2), ("x", 2), (";", 2), ("x", 4), ("=", 4), ("0", 4), (";", 4),
    ]
    assert [t for t, _ in tokenize("{ 注释 } Begin A := 'it'; END. // x", ".pas")] == [
        "begin", "x", ":=", '"', ";", "end", ".",
    ]
    assert [t for t, _ in tokenize("import os\nn = 7 // 2  # 注释", ".py")] == ["x", "=", "0", "//", "0"]
    # 没闭合的注释、引号不能卡死或抛错
    for text in ("/* 没完", "\"没完\nint a;", "'", "\x00\xff", ""):
        tokenize(text, ".cpp")


def test_highlight_points_at_the_shared_lines() -> None:
    left, right = matching_lines(DIJKSTRA, ".cpp", FLOYD + "\n\n" + DIJKSTRA, ".cpp", set())
    assert 21 in left and 21 + FLOYD.count("\n") + 2 in right
    assert matching_lines(DIJKSTRA, ".cpp", "int x;", ".cpp", set()) == ([], [])


def test_worker_process_needs_only_the_standard_library() -> None:
    """子进程启动要快：不该顺带 import 整个 web 框架。"""
    code = (
        "import sys, syncoj_server.services.code_similarity;"
        "print([m for m in ('fastapi', 'sqlalchemy', 'pydantic') if m in sys.modules])"
    )
    out = subprocess.run([sys.executable, "-c", code], stdout=subprocess.PIPE, check=True)
    assert out.stdout.decode().strip() == "[]"


# ---- 接口 ----


def _seed(app, client, headers, cid: int, status: str = "closed") -> Dict[str, int]:
    imported = client.post(
        "/api/v1/admin/contests/%d/players" % cid,
        json=[{"player_no": "S%03d" % i, "name": "选手%d" % i, "group_name": "一班"} for i in range(1, 7)],
        headers=headers,
    )
    assert imported.status_code == 200, imported.text
    ids = {row["player_no"]: row["id"] for row in imported.json()["players"]}
    ctx = app.state.ctx
    with ctx.db.session() as session:
        session.get(Contest, cid).status = status
        session.add(Problem(contest_id=cid, ident="path", title="最短路", order_index=0))
        for no, path, text, deleted in (
            ("S001", "path/path.cpp", DIJKSTRA, False),
            ("S002", "path/path.cpp", RENAMED, False),
            ("S003", "path/path.cpp", FLOYD, False),
            ("S004", "path/path.cpp", "int main(){}", False),
            ("S005", "path/path.cpp", DIJKSTRA, True),  # 选手删掉的不比
        ):
            sha, size = ctx.blobs.put_bytes(text.encode("utf-8"))
            session.add(SourceFile(
                player_id=ids[no], rel_path=path, sha256=sha, size=size, content_stored=True,
                deleted_at=session.get(Contest, cid).created_at if deleted else None,
            ))
        session.add(SourceFile(player_id=ids["S006"], rel_path="path/path.cpp", sha256="0" * 64, size=9))
    return ids


def _run(client, headers, cid: int, **body) -> dict:
    url = "/api/v1/admin/contests/%d/similarity" % cid
    started = client.post(url, json=body, headers=headers)
    assert started.status_code == 200, started.text
    # 算得快时，这里拿到的可能已经是终态（done / failed）
    assert started.json()["state"] != "idle"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        status = client.get(url, headers=headers).json()
        if status["state"] != "running":
            return status
        time.sleep(0.05)
    raise AssertionError("30 秒没有算完")


def test_compare_list_and_view_a_pair(app, client, admin_headers, contest) -> None:
    cid = contest["id"]
    ids = _seed(app, client, admin_headers, cid)
    url = "/api/v1/admin/contests/%d/similarity" % cid
    assert client.get(url, headers=admin_headers).json()["state"] == "idle"
    assert client.get(url + "/pairs", headers=admin_headers).json()["items"] == []

    status = _run(client, admin_headers, cid)
    assert status["state"] == "done", status
    assert status["problems"] == [
        {"ident": "path", "title": "最短路", "compared": 3, "found": 1, "listed": 1}
    ]
    assert status["skipped"] == [{"player_no": "S004", "problem": "path", "reason": "too_short"}]

    page = client.get(url + "/pairs", headers=admin_headers).json()
    assert page["total"] == 1
    pair = page["items"][0]
    assert (pair["left"]["player_no"], pair["right"]["player_no"]) == ("S001", "S002")
    assert (pair["similarity"], pair["identical"]) == (100, False)
    for params, total in (
        ({"q": "s002"}, 1), ({"q": "选手3"}, 0), ({"problem": "other"}, 0), ({"min_similarity": 100}, 1),
    ):
        got = client.get(url + "/pairs", params=params, headers=admin_headers).json()
        assert got["total"] == total, params

    detail = client.get("%s/pairs/%d" % (url, pair["id"]), headers=admin_headers).json()
    assert detail["left_file"]["content"] == DIJKSTRA and detail["right_file"]["content"] == RENAMED
    assert 18 in detail["left_file"]["lines"] and 1 not in detail["left_file"]["lines"]
    assert client.get(url + "/pairs/999999", headers=admin_headers).status_code == 404

    # 重新比对之后，旧编号查不到，而不是指到别人
    _run(client, admin_headers, cid)
    assert client.get("%s/pairs/%d" % (url, pair["id"]), headers=admin_headers).status_code == 404

    # 选手删了，他的结果不再显示
    with app.state.ctx.db.session() as session:
        session.delete(session.get(Player, ids["S002"]))
    assert client.get(url + "/pairs", headers=admin_headers).json()["total"] == 0


def test_running_contest_needs_confirmation(app, client, admin_headers, contest) -> None:
    cid = contest["id"]
    _seed(app, client, admin_headers, cid, status="running")
    url = "/api/v1/admin/contests/%d/similarity" % cid
    refused = client.post(url, json={}, headers=admin_headers)
    assert (refused.status_code, refused.json()["code"]) == (409, "contest_in_progress")
    assert _run(client, admin_headers, cid, force=True)["state"] == "done"


def test_another_running_contest_blocks_too(app, client, admin_headers, contest) -> None:
    """占的是同一台服务器的 CPU：别的场次在考也要先问一句。"""
    cid = contest["id"]
    _seed(app, client, admin_headers, cid)
    with app.state.ctx.db.session() as session:
        session.add(Contest(slug="other", name="另一场", status="running"))
    refused = client.post("/api/v1/admin/contests/%d/similarity" % cid, json={}, headers=admin_headers)
    assert refused.status_code == 409 and "另一场" in refused.json()["detail"]


def test_only_one_at_a_time(app, client, admin_headers, contest) -> None:
    cid = contest["id"]
    _seed(app, client, admin_headers, cid)
    app.state.ctx.similarity._busy = 12345
    refused = client.post("/api/v1/admin/contests/%d/similarity" % cid, json={}, headers=admin_headers)
    assert (refused.status_code, refused.json()["code"]) == (409, "similarity_running")


def test_failure_is_shown_and_can_be_retried(
    app, client, admin_headers, contest, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid = contest["id"]
    _seed(app, client, admin_headers, cid)

    def broken(self, workload, blobs):
        raise RuntimeError("坏了")

    with monkeypatch.context() as patch:
        patch.setattr(similarity_jobs.SimilarityJobs, "_compute", broken)
        status = _run(client, admin_headers, cid)
    assert (status["state"], status["error"]) == ("failed", "坏了")
    assert _run(client, admin_headers, cid)["state"] == "done"


def test_nothing_to_compare_and_recycled_contest_id(app, client, admin_headers, contest) -> None:
    cid = contest["id"]
    url = "/api/v1/admin/contests/%d/similarity" % cid
    assert client.post(url, json={}, headers=admin_headers).status_code in (400, 409)
    _seed(app, client, admin_headers, cid)
    _run(client, admin_headers, cid)
    # 删场次后 id 会被新场次复用：旧结果不能显示到新场次上
    with app.state.ctx.db.session() as session:
        row = session.get(Contest, cid)
        row.created_at = row.created_at.replace(year=2020)
    assert client.get(url, headers=admin_headers).json()["state"] == "idle"


def test_ambiguous_sources_are_listed_not_guessed(app, client, admin_headers, contest) -> None:
    cid = contest["id"]
    ids = _seed(app, client, admin_headers, cid)
    ctx = app.state.ctx
    with ctx.db.session() as session:
        session.query(Problem).filter_by(contest_id=cid).one().file_patterns = json.dumps(["{ident}/**"])
        sha, size = ctx.blobs.put_bytes(FLOYD.encode())
        for path in ("path/a.cpp", "path/b.cpp"):
            session.add(SourceFile(
                player_id=ids["S006"], rel_path=path, sha256=sha, size=size, content_stored=True))
        # 有与题目同名的就用它，旁边的草稿不影响
        session.add(SourceFile(
            player_id=ids["S001"], rel_path="path/draft.cpp", sha256=sha, size=size, content_stored=True))
    with ctx.db.session() as session:
        workload = similarity_jobs.collect(session, cid, ctx.settings)
    assert (ids["S006"], "path", similarity_jobs.AMBIGUOUS) in workload.skipped
    assert workload.sources["path"][ids["S001"]].path == "path/path.cpp"


def test_huge_regex_inputs_stay_fast() -> None:
    """打表代码与乱七八糟的文件不能让词法分析退化成平方级。"""
    size = code_similarity.MAX_CODE_BYTES // 4
    for text in ("1," * (size // 2), "/*" * (size // 2), "\"" * size, "(" * size, " " * size, "#" * size):
        started = time.monotonic()
        for suffix in (".cpp", ".pas", ".py"):
            code_similarity.fingerprints(tokenize(text, suffix))
        assert time.monotonic() - started < 10, repr(text[:4])
