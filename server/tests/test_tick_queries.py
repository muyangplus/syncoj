"""心跳的查询开销：平稳时一轮发多少条 SQL、场次攒多了会不会变多。

全部机器的心跳排在同一条线程上（``AppContext.tick_executor``），一轮多几条查询，
300 台同时活跃时就会排起队来。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator, List

from fastapi.testclient import TestClient
from sqlalchemy import event

from conftest import declared_upload, do_tick, scan_entry
from syncoj_server.models import Contest, ContestStatus, Player
from syncoj_server.services import bindings

#: 平稳的一轮（没有新文件、没有下发、没有换机）的上限。要加查询，先想能不能并进已有的
#: 一条里；真的省不掉再改这个数
STEADY_STATEMENTS = 15


@contextmanager
def _recorded(app) -> Iterator[List[str]]:
    statements: List[str] = []

    def record(conn, cursor, statement, *args) -> None:
        statements.append(statement)

    engine = app.state.ctx.db.engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _steady_tick(app, client: TestClient, enrolled: dict) -> List[str]:
    code = b"int main(){}"
    declared_upload(client, enrolled, "p1/p1.cpp", code)  # 先建好台账、认下机器
    entries = [scan_entry("p1/p1.cpp", code)]
    with _recorded(app) as statements:
        do_tick(client, enrolled["token"], entries, machine_id=enrolled["machine_id"])
    return statements


def test_平稳的一轮心跳查询不超过上限(app, client: TestClient, enrolled: dict) -> None:
    statements = _steady_tick(app, client, enrolled)
    assert len(statements) <= STEADY_STATEMENTS, "\n".join(statements)


def test_结束的场次攒多了心跳查询不变多(
    app, client: TestClient, enrolled: dict, contest: dict
) -> None:
    before = len(_steady_tick(app, client, enrolled))
    with app.state.ctx.db.session() as session:
        number = session.query(Player).filter_by(contest_id=contest["id"]).first().player_no
        for i in range(10):
            old = Contest(slug="old%d" % i, name="旧场次 %d" % i, status=ContestStatus.CLOSED)
            session.add(old)
            session.flush()
            if i % 2:
                session.add(Player(contest_id=old.id, player_no=number))
    after = len(_steady_tick(app, client, enrolled))
    assert after <= before + 1  # 旧场次没指定名单时要多数一次考号被几台机器占着


def test_只取回含有这些考号的场次(app, contest: dict) -> None:
    with app.state.ctx.db.session() as session:
        for slug, status, numbers in (
            ("a", ContestStatus.RUNNING, ["X1", "X2", "X3"]),
            ("b", ContestStatus.RUNNING, ["X3"]),
            ("c", ContestStatus.DRAFT, ["X1"]),
        ):
            row = Contest(slug=slug, name=slug, status=status)
            session.add(row)
            session.flush()
            session.add_all(Player(contest_id=row.id, player_no=no) for no in numbers)
        session.flush()
        found = bindings.open_contests_with(session, [ContestStatus.RUNNING], {"X1", "X2"})
        assert [(row.slug, sorted(people)) for row, people in found] == [("a", ["X1", "X2"])]
        assert bindings.open_contests_with(session, [ContestStatus.RUNNING], set()) == []


def test_全场一起来的请求与心跳排在同一条线程(client, app, admin_headers, contest, enrolled, monkeypatch) -> None:
    """放默认线程池时，300 人同时刷新考生页会让心跳等 8 秒多（§4.3）。"""
    import threading

    ran_on = []
    monkeypatch.setattr(app.state.ctx.db, "session", _recording(app.state.ctx.db.session, ran_on, threading))
    client.get("/api/v1/player/context")
    client.get("/api/v1/player/preview")
    client.get("/api/v1/player/assets/1")
    client.get("/api/v1/agent/assets/1", headers={"Authorization": "Bearer " + enrolled["token"]})
    assert len(ran_on) >= 5
    assert {name.rsplit("_", 1)[0] for name in ran_on} == {"tick"}


def _recording(session, ran_on, threading):
    def wrapped(*args, **kwargs):
        name = threading.current_thread().name
        if name.startswith(("tick", "AnyIO")):  # 后台任务（落库、扫描）也开会话，不算
            ran_on.append(name)
        return session(*args, **kwargs)

    return wrapped
