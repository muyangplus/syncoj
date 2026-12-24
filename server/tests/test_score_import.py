"""导入其他评测系统的成绩表（§4.19）：各种格式读得对，读不懂的不猜，手工录入不被覆盖。"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import select

from problem_io_fixtures import lemon_contestant, lemon_task

from syncoj_server.models import Contest, EventLog, Problem
from syncoj_server.services.score_import import (
    ScoreTableError,
    analyze,
    is_empty,
    parse_cell,
    read_tables,
)

PLAYERS = [(1, "S001", "张三"), (2, "S002", "李四"), (3, "S003", "王五")]
PROBLEMS = [("game", "游戏"), ("rect", "矩形")]


def look(payload: bytes, players=PLAYERS, problems=PROBLEMS, key=None):
    kind, tables = read_tables(payload)
    return kind, analyze(tables, players, problems, key)


def scores(found, column: int) -> dict:
    out = {}
    for player_id, row in found.rows:
        cell = parse_cell(row[column])
        out[player_id] = cell.score if cell else None
    return out


def xlsx(rows, extra=None) -> bytes:
    """最小的 .xlsx：文字走 sharedStrings，空格子不写（真实 Excel 也是这样）。"""
    shared, body = [], []
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, value in enumerate(row):
            ref = "%s%d" % (chr(65 + c), r)
            if value is None:
                continue
            if isinstance(value, str):
                shared.append(value)
                cells.append('<c r="%s" t="s"><v>%d</v></c>' % (ref, len(shared) - 1))
            else:
                cells.append('<c r="%s"><v>%s</v></c>' % (ref, value))
        body.append('<row r="%d">%s</row>' % (r, "".join(cells)))
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", (extra or "") + "<sst %s>%s</sst>" % (
            ns, "".join("<si><r><t>%s</t></r><rPh><t>注音</t></rPh></si>" % text for text in shared)))
        archive.writestr("xl/worksheets/sheet1.xml", "<worksheet %s><sheetData>%s</sheetData></worksheet>" % (
            ns, "".join(body)))
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# 格子
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("text, score, full", [
    ("80", 80, None), ("80.0", 80, None), ("80/100", 80, 100), ("80 / 100", 80, 100), ("80分", 80, None), ("0", 0, None),
])
def test_认得的分数(text, score, full) -> None:
    cell = parse_cell(text)
    assert (cell.score, cell.max_score) == (score, full)


@pytest.mark.parametrize("text", ["33.5", "-5", "1:20:33", "3分钟", "5ms", "80(-2)", "80+1", "AC", "1e3", "80 90", "9" * 30])
def test_不像分数的不猜(text) -> None:
    assert parse_cell(text) is None and not is_empty(text)


# --------------------------------------------------------------------------- #
# 格式
# --------------------------------------------------------------------------- #

CSV = "考试成绩,,,\n排名,选手,总分,game,rect\n1,S001,180,100,80\n2,S002,30,30,-\n3,X9,5,5,0\n"


@pytest.mark.parametrize("payload", [
    CSV.encode("utf-8"), CSV.encode("utf-8-sig"), CSV.encode("gb18030"), CSV.encode("utf-16"),
    CSV.encode("utf-16-le"), CSV.encode("utf-16-be"), CSV.replace(",", "\t").encode("utf-8"), CSV.replace(",", ";").encode("utf-8"),
], ids=["utf8", "bom", "gb18030", "utf16", "utf16le", "utf16be", "tab", "semicolon"])
def test_CSV_的编码与分隔符(payload) -> None:
    kind, found = look(payload)
    assert kind == "CSV"
    assert (found.key_column, found.key_kind) == (1, "no")
    assert [c.problem for c in found.columns] == [None, None, None, "game", "rect"]
    assert scores(found, 3) == {1: 100, 2: 30}
    assert found.unmatched == ["X9"]


def test_没有表头的表也能读_由教师选列() -> None:
    _, found = look("S001,张三,100,80\nS002,李四,30,0\n".encode())
    assert [c.header for c in found.columns] == ["第 1 列", "第 2 列", "第 3 列", "第 4 列"]
    assert len(found.rows) == 2 and all(c.problem is None for c in found.columns)


def test_没有表头且第一行是场外的人() -> None:
    _, found = look("std,100,100\nS001,60,80\n".encode())
    assert found.unmatched == ["std"] and scores(found, 1) == {1: 60}


def test_考号是流水号时不把排名列当考号() -> None:
    players = [(1, "1", "甲"), (2, "2", "乙"), (3, "3", "丙")]
    _, found = look("排名,用户,game\n1,3,100\n2,1,50\n3,2,0\n".encode(), players)
    assert found.key_column == 1 and scores(found, 2) == {3: 100, 1: 50, 2: 0}
    _, forced = look("排名,用户,game\n1,3,100\n2,1,50\n3,2,0\n".encode(), players, key=0)
    assert forced.key_column == 0


def test_按姓名对人_重名的不参与() -> None:
    players = PLAYERS + [(4, "S004", "张三")]
    _, found = look("姓名,game\n张三,10\n李四,20\n".encode(), players)
    assert found.key_kind == "name" and scores(found, 1) == {2: 20} and found.unmatched == ["张三"]


def test_同一人出现两次都不导() -> None:
    _, found = look("选手,game\nS001,10\nS001,20\nS002,30\n".encode())
    assert found.duplicated == ["S001"] and scores(found, 1) == {2: 30}


def test_Hydro_导出的列名() -> None:
    text = "#,用户,Email,学校,姓名,学号,总分,#1 游戏,#2 矩形\n1,S001,a@b,,,,150,100,50\n2,S002,c@d,,,,0,-,-\n"
    _, found = look(text.encode("utf-8-sig"))
    assert [c.problem for c in found.columns][-2:] == ["game", "rect"]
    assert scores(found, 7) == {1: 100, 2: None}


def test_本系统导出的_CSV_能原样导回() -> None:
    _, found = look("选手编号,姓名,总分,游戏(game),rect\nS001,张三,100,60,40\n".encode("utf-8-sig"))
    assert [c.problem for c in found.columns] == [None, None, None, "game", "rect"]


def test_两列都像同一题时不选() -> None:
    _, found = look("选手,game,game\nS001,1,2\n".encode())
    assert [c.problem for c in found.columns] == [None, None, None]


def test_网页表格_跳过无关的表并展开合并单元格() -> None:
    page = """<html><style>table{}</style><table><tr><td>菜单<td>别的</table>
    <table><tr><th rowspan=2>选手<th colspan=2>题目<th rowspan=2>总分</tr><tr><th>game<th>rect</tr>
    <tr><td><a href=x>S001</a><td>100<td>80<td>180</tr><tr><td>S002<td>&nbsp;<td>1:20:33<td>0</tr></table>"""
    kind, found = look(page.encode())
    assert kind == "网页表格"
    assert [row for _, row in found.rows] == [["S001", "100", "80", "180"], ["S002", "", "1:20:33", "0"]]
    assert found.columns[2].unreadable == ["1:20:33"]


def test_xlsx() -> None:
    kind, found = look(xlsx([["选手", "game", "rect"], ["S001", 100, 80], ["S002", None, 30]]))
    assert kind == "Excel" and [c.problem for c in found.columns] == [None, "game", "rect"]
    assert scores(found, 1) == {1: 100, 2: None} and scores(found, 2) == {1: 80, 2: 30}


def test_LemonLime_比赛文件() -> None:
    people = [lemon_contestant("S001", ["game", "rect"]), lemon_contestant("S002", ["game", "rect"])]
    # 每个测试点取各文件对最低的一个，-1 是没评
    people[0]["score"] = [[[10], [30, 0], [20, -1]], [[50], [50], [0]]]
    people[1]["checkJudged"] = [True, False]
    people[1]["score"] = [[[-1]], []]
    doc = {"contestTitle": "t", "contestants": people, "version": "1.0",
           "tasks": [lemon_task("game", 20), lemon_task("rect", 3, problemTitle="别的名字")]}
    kind, found = look(json.dumps(doc).encode())
    assert kind == "LemonLime 比赛文件"
    assert [(c.problem, c.max_score) for c in found.columns] == [(None, None), ("game", 100), ("rect", 100)]
    assert scores(found, 1) == {1: 30, 2: None} and scores(found, 2)[1] == 100
    assert found.columns[1].unreadable == ["读不出"] and not found.columns[2].unreadable


@pytest.mark.parametrize("payload, words", [
    (b"  \n", "空的"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"x" * 20, "另存为"),
    (b"PK\x03\x04broken", "Excel"),
    (b'{"a": 1}', "LemonLime"),
    (b"[" * 100, "考号"),
    ("<html>没有表</html>".encode(), "没有表格"),
    (b"a,b\nc,d\n", "考号"),
    (xlsx([["S001", 1]], extra='<!DOCTYPE x [<!ENTITY a "b">]>'), "异常"),
    (("S001," + "1," * 400).encode(), "太大"),
], ids=["空", "xls", "坏xlsx", "json", "嵌套", "无表", "无人", "实体", "太宽"])
def test_读不了的说明原因(payload, words) -> None:
    with pytest.raises(ScoreTableError) as info:
        look(payload)
    assert words in str(info.value)


# --------------------------------------------------------------------------- #
# 接口
# --------------------------------------------------------------------------- #


@pytest.fixture()
def base(client, admin_headers, contest) -> str:
    root = "/api/v1/admin/contests/%d" % contest["id"]
    client.post(root + "/players", headers=admin_headers,
                json=[{"player_no": no, "name": name} for _, no, name in PLAYERS])
    client.post(root + "/problems", headers=admin_headers, json=[{"ident": i, "title": t} for i, t in PROBLEMS])
    return root


@pytest.fixture()
def send(client, admin_headers, base):
    def run(text: str, mapping=None, key: int = 0):
        files = {"file": ("成绩.csv", text.encode())}
        if mapping is None:
            return client.post(base + "/scores/import/preview", headers=admin_headers, files=files)
        rows = [{"column": c, "problem": p, "max_score": m} for c, p, m in mapping]
        return client.post(base + "/scores/import", headers=admin_headers, files=files,
                           data={"mapping": json.dumps(rows), "key_column": key})
    return run


def matrix(client, admin_headers, base) -> dict:
    body = client.get(base + "/scores", headers=admin_headers).json()
    return {(row["player_no"], cell["problem"]): (cell["score"], cell["max_score"], cell["parse_status"])
            for row in body["rows"] for cell in row["cells"]}


TABLE = "选手,game,rect\nS001,100,80\nS002,-,1:20\nS003,0,50\n"


def test_导入后立刻进成绩矩阵_手工录入不变(app, client, admin_headers, base, send, settings) -> None:
    player_id = client.get(base + "/players", headers=admin_headers).json()["items"][0]["id"]
    client.put(base + "/judge/score", headers=admin_headers,
               json={"player_id": player_id, "problem": "game", "score": 7, "max_score": 100})

    preview = send(TABLE).json()
    assert (preview["matched"], preview["players"], preview["key_column"]) == (3, 3, 0)
    assert [(p["ident"], p["existing"], p["manual"]) for p in preview["problems"]] == [("game", 1, 1), ("rect", 0, 0)]
    assert not (Path(settings.judge_result_root) / "mock-1").exists()

    done = send(TABLE, [(1, "game", 100), (2, "rect", 80)])
    assert done.status_code == 200, done.text
    assert done.json() == {"imported": 3, "empty": 1, "manual": 1,
                           "unreadable": [{"player_no": "S002", "problem": "rect", "value": "1:20"}]}
    cells = matrix(client, admin_headers, base)
    assert cells[("S001", "game")] == (7, 100, "manual")
    assert cells[("S001", "rect")] == (80, 80, "ok")
    assert cells[("S003", "game")] == (0, 100, "ok")
    assert cells[("S002", "rect")][2] == "missing"
    with app.state.ctx.db.session() as session:
        logs = session.execute(select(EventLog.message).where(EventLog.category == "score_import")).scalars().all()
    assert len(logs) == 1 and "写入 3 条" in logs[0]

    # 改了表再导一次：同一秒里也要覆盖上一次的
    assert send(TABLE.replace("80", "60"), [(2, "rect", 80)]).status_code == 200
    assert matrix(client, admin_headers, base)[("S001", "rect")] == (60, 80, "ok")


def test_分数高于满分时一条都不写(client, admin_headers, base, send) -> None:
    refused = send(TABLE, [(2, "rect", 60)])
    assert (refused.status_code, refused.json()["code"]) == (400, "score_table_mapping")
    assert "S001" in refused.json()["detail"]
    assert all(status == "missing" for _, _, status in matrix(client, admin_headers, base).values())


@pytest.mark.parametrize("mapping", [
    [], [(0, "game", 100)], [(9, "game", 100)], [(1, "nope", 100)],
    [(1, "game", 100), (2, "game", 100)], [(1, "game", 100), (1, "rect", 100)], [(1, "game", 0)],
])
def test_不合理的对应关系(send, mapping) -> None:
    refused = send(TABLE, mapping)
    assert (refused.status_code, refused.json()["code"]) == (400, "score_table_mapping")


def test_自带评测的题与已归档的场次不收(app, contest, base, send) -> None:
    with app.state.ctx.db.session() as session:
        session.execute(select(Problem).where(Problem.ident == "game")).scalar_one().judge_mode = "builtin"
    assert [p["builtin"] for p in send(TABLE).json()["problems"]] == [True, False]
    assert send(TABLE, [(1, "game", 100)]).json()["code"] == "score_table_mapping"
    with app.state.ctx.db.session() as session:
        session.get(Contest, contest["id"]).status = "archived"
    assert send(TABLE).json()["code"] == "contest_archived"


def test_读不了的文件回_400(send) -> None:
    refused = send("甲,乙\n丙,丁\n")
    assert (refused.status_code, refused.json()["code"]) == (400, "score_table_invalid")
