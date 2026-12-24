"""代码台账："看到的"与"存下的"分开记（``SourceFile.scanned_sha256``）。

曾经只有一列 ``sha256``，tick 在上传**之前**就把它改成新扫描值、却不复位
``content_stored``。于是改过的文件只要那一轮没传上（断网、看门狗、Agent 重启、
need_upload 被截断、时间窗 409），下一轮就被判成"没变、已存"，再也不要求上传：
``source/`` 停在旧版本，台账却显示新指纹 —— 最后几次保存静默丢失，界面上看不出来。
"""

from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import create_engine, select, text

from conftest import agent_headers, do_tick as tick, scan_entry as entry, sha256_of
from syncoj_server.migrations import migrate
from syncoj_server.models import Player, SourceFile, SourceVersion
from syncoj_server.storage import materialize

V1 = b"int main(){return 1;}\n"
V2 = b"int main(){return 2;}\n"
V3 = b"int main(){return 3;}\n"
PATH = "p1/p1.cpp"


def upload(client, token: str, path: str, content: bytes):
    return client.post(
        "/api/v1/agent/files",
        data={"path": path, "sha256": sha256_of(content)},
        files={"file": (Path(path).name, content, "application/octet-stream")},
        headers=agent_headers(token),
    )


def source_file(settings, path: str = PATH) -> Path:
    return Path(settings.source_root) / "mock-1" / "S001" / path


def ledger_row(app, path: str = PATH) -> SourceFile:
    with app.state.ctx.db.session() as session:
        row = session.execute(select(SourceFile).where(SourceFile.rel_path == path)).scalar_one()
        session.expunge(row)
        return row


def test_没传上的新版本下一轮仍然要求上传(client, enrolled, settings, app) -> None:
    token, mid = enrolled["token"], enrolled["machine_id"]
    assert tick(client, token, [entry(PATH, V1)], machine_id=mid)["need_upload"] == [PATH]
    assert upload(client, token, PATH, V1).status_code == 200

    changed = [entry(PATH, V2, mtime=1767225600)]
    assert tick(client, token, changed, machine_id=mid)["need_upload"] == [PATH]
    # 这一轮没传上（断网 / 看门狗 / 进程被杀）……
    body = tick(client, token, changed, machine_id=mid)
    # ……下一轮必须照样要
    assert body["need_upload"] == [PATH], "新版本只因一轮没传上就再也不被要求 —— 代码丢失"

    row = ledger_row(app)
    assert row.sha256 == sha256_of(V1), "已存的那一版不该被扫描值改写"
    assert row.scanned_sha256 == sha256_of(V2)
    assert source_file(settings).read_bytes() == V1

    assert upload(client, token, PATH, V2).status_code == 200
    assert tick(client, token, changed, machine_id=mid)["need_upload"] == []
    assert source_file(settings).read_bytes() == V2
    assert ledger_row(app).revision == 2


def test_迟到的旧内容被拒_只收最近一次扫描到的那一版(client, enrolled, settings) -> None:
    token, mid = enrolled["token"], enrolled["machine_id"]
    tick(client, token, [entry(PATH, V1)], machine_id=mid)
    tick(client, token, [entry(PATH, V2, mtime=1767225600)], machine_id=mid)

    # V1 从来没存上过，但它已经不是"最近一次扫描到的"那一版了
    stale = upload(client, token, PATH, V1)
    assert stale.status_code == 409
    assert stale.json()["code"] == "stale_upload"
    assert stale.json()["details"]["expected"] == sha256_of(V2)
    assert not source_file(settings).exists(), "旧内容不该落到 source/"

    assert upload(client, token, PATH, V2).status_code == 200
    assert source_file(settings).read_bytes() == V2


def test_改回已存的那一版就不再要求上传(client, enrolled) -> None:
    """V1 已存 → 改成 V2（没传上）→ 又改回 V1：已存的就是当前的，不用再传。"""
    token, mid = enrolled["token"], enrolled["machine_id"]
    tick(client, token, [entry(PATH, V1)], machine_id=mid)
    assert upload(client, token, PATH, V1).status_code == 200
    tick(client, token, [entry(PATH, V2, mtime=1767225600)], machine_id=mid)

    body = tick(client, token, [entry(PATH, V1, mtime=1767225700)], machine_id=mid)

    assert body["need_upload"] == []


def test_物化失败时台账不记成已存_下一轮还会再要(client, enrolled, settings, app) -> None:
    """先物化、后改台账：物化失败（这里是 source/ 里同名路径是个目录）不能让台账
    以为"已存下"—— 否则下一轮不再要求上传，source/ 永远缺这个文件。"""
    token, mid = enrolled["token"], enrolled["machine_id"]
    tick(client, token, [entry(PATH, V1)], machine_id=mid)
    blocker = source_file(settings)
    blocker.mkdir(parents=True)
    (blocker / "occupied").write_text("x", encoding="utf-8")

    failed = upload(client, token, PATH, V1)
    assert failed.status_code == 500

    row = ledger_row(app)
    assert row.content_stored is False
    assert row.revision == 0
    assert tick(client, token, [entry(PATH, V1)], machine_id=mid)["need_upload"] == [PATH]

    (blocker / "occupied").unlink()
    blocker.rmdir()
    assert upload(client, token, PATH, V1).status_code == 200
    assert source_file(settings).read_bytes() == V1


def test_迁移_013_用_sha256_回填最近一次扫描(workdir: Path) -> None:
    path = workdir / "v12.db"
    engine = create_engine("sqlite:///%s" % path.as_posix())
    migrate(engine)
    with engine.begin() as conn:
        # 退回"迁移 013 之前"的结构：没有 scanned_sha256 这一列
        conn.execute(text("ALTER TABLE source_file DROP COLUMN scanned_sha256"))
        conn.execute(text("PRAGMA user_version = 12"))
        conn.execute(text(
            "INSERT INTO contest (id, slug, name, status, created_at) "
            "VALUES (1, 'c', 'c', 'running', '2026-01-01 00:00:00')"
        ))
        conn.execute(text(
            "INSERT INTO player (id, contest_id, player_no, name, created_at) "
            "VALUES (1, 1, 'S001', 'n', '2026-01-01 00:00:00')"
        ))
        conn.execute(text(
            "INSERT INTO source_file (player_id, rel_path, sha256, size, mtime, revision,"
            " first_seen_at, last_seen_at, content_stored) VALUES"
            " (1, 'a.cpp', :a, 1, 0, 1, '2026-01-01', '2026-01-01', 1),"
            " (1, 'b.cpp', :b, 1, 0, 0, '2026-01-01', '2026-01-01', 0)"
        ), {"a": "a" * 64, "b": "b" * 64})

    migrate(engine)

    with engine.connect() as conn:
        version = conn.execute(text("PRAGMA user_version")).scalar()
        rows = conn.execute(text(
            "SELECT rel_path, sha256, scanned_sha256 FROM source_file ORDER BY rel_path"
        )).fetchall()
    engine.dispose()
    assert version >= 13
    assert [(r[0], r[2]) for r in rows] == [("a.cpp", "a" * 64), ("b.cpp", "b" * 64)]


# --------------------------------------------------------------------------- #
# 扫描是按别人的身份展开的（机器刚被改派）：整份不对账
# --------------------------------------------------------------------------- #


def test_按别人的身份展开的扫描整份拒收(client, enrolled, app) -> None:
    """机器刚从 S001 改派到 S002 的那一轮，Agent 送来的还是 S001 目录的扫描。

    服务端此刻解析出的身份是新的那个人；把这份扫描记进来，就是把上一个人的代码
    写进新身份的台账并要求上传。这一轮必须整份拒收，响应照常带回新身份。
    """
    token, mid = enrolled["token"], enrolled["machine_id"]

    body = tick(
        client, token, [entry(PATH, V1)], machine_id=mid,
        scanned_for={"player_no": "S999", "contest_slug": "mock-1"},
    )

    assert body["need_upload"] == []
    assert body["player_no"] == "S001"
    with app.state.ctx.db.session() as session:
        assert session.execute(select(SourceFile)).first() is None, "上一个人的文件进了台账"
        categories = [
            row[0] for row in session.execute(text("SELECT category FROM event_log"))
        ]
    assert "scan_identity_mismatch" in categories


def test_身份一致的扫描照常对账(client, enrolled) -> None:
    token, mid = enrolled["token"], enrolled["machine_id"]

    body = tick(
        client, token, [entry(PATH, V1)], machine_id=mid,
        scanned_for={"player_no": "S001", "contest_slug": "mock-1"},
    )

    assert body["need_upload"] == [PATH]


def test_服务端截断扫描时不把截掉的文件判成删除(client, enrolled, app) -> None:
    """扫描超过 max_files_per_scan 被截断时，截掉的那部分服务端根本没看见。

    曾经仍按 Agent 报的 scan_complete=true 做删除判定 —— 被截掉的文件全被标成
    "选手删除了"（审计已复现：上限 3、上报 6 个，f3..f5 全被标删）。
    """
    token, mid = enrolled["token"], enrolled["machine_id"]
    ctx = app.state.ctx
    files = [entry("d/f%d.cpp" % i, b"x%d" % i) for i in range(6)]
    tick(client, token, files, machine_id=mid)

    ctx.settings.max_files_per_scan = 3
    tick(client, token, files, machine_id=mid, scan_complete=True)

    with ctx.db.session() as session:
        deleted = [
            row.rel_path for row in session.execute(select(SourceFile)).scalars()
            if row.deleted_at is not None
        ]
    assert deleted == []


def test_scan_complete_是必填字段(client, enrolled) -> None:
    """它曾缺省为 true —— 漏写字段的报文被当成"完整扫描"，恰好是会误删的那一边。"""
    token, mid = enrolled["token"], enrolled["machine_id"]
    response = client.post(
        "/api/v1/agent/tick",
        json={"protocol_version": 2, "machine_id": mid, "ts": 1, "scan": [], "stats": {}},
        headers=agent_headers(token),
    )
    assert response.status_code == 422


# --------------------------------------------------------------------------- #
# source/ 与 blobs/ 互不影响
# --------------------------------------------------------------------------- #


def test_就地改_source_里的文件不影响存档(client, enrolled, settings, app) -> None:
    """曾经是硬链接：评测器改一份，存档与内容相同的其他选手一起变。"""
    token, mid = enrolled["token"], enrolled["machine_id"]
    tick(client, token, [entry(PATH, V1)], machine_id=mid)
    assert upload(client, token, PATH, V1).status_code == 200

    with source_file(settings).open("ab") as handle:
        handle.write(b"// changed\n")

    blob = app.state.ctx.blobs.path_for(sha256_of(V1))
    assert blob.read_bytes() == V1
    assert not list(source_file(settings).parent.glob("*.syncoj-tmp"))


def test_损坏的存档在重新收到同一份内容时修好(app, tmp_path: Path) -> None:
    blobs = app.state.ctx.blobs
    sha, _ = blobs.put_bytes(V1)
    blobs.path_for(sha).write_bytes(b"broken")

    blobs.put_bytes(V1)

    assert blobs.path_for(sha).read_bytes() == V1


def test_老版本留下的硬链接换成独立副本(tmp_path: Path) -> None:
    blob, dest = tmp_path / "blob", tmp_path / "src" / "a.cpp"
    blob.write_bytes(V1)
    dest.parent.mkdir()
    os.link(str(blob), str(dest))

    materialize(blob, dest)

    assert not os.path.samefile(str(blob), str(dest))
    assert dest.read_bytes() == V1


# --------------------------------------------------------------------------- #
# 超过大小上限 ≠ 被删了
# --------------------------------------------------------------------------- #


def test_涨过大小上限的文件不算已消失(client, enrolled, settings, app) -> None:
    token, mid = enrolled["token"], enrolled["machine_id"]
    tick(client, token, [entry(PATH, V1)], machine_id=mid)
    assert upload(client, token, PATH, V1).status_code == 200

    tick(client, token, [], machine_id=mid, stats={"scan_oversize": [PATH]})
    assert ledger_row(app).deleted_at is None, "还在磁盘上，只是太大没收"

    tick(client, token, [], machine_id=mid)
    assert ledger_row(app).deleted_at is not None, "真的不见了才算消失"


def test_改回以前交过的版本不用再传(client, enrolled, settings, app) -> None:
    token, mid = enrolled["token"], enrolled["machine_id"]
    for content in (V1, V2):
        tick(client, token, [entry(PATH, content)], machine_id=mid)
        assert upload(client, token, PATH, content).status_code == 200

    assert tick(client, token, [entry(PATH, V1)], machine_id=mid)["need_upload"] == []
    assert source_file(settings).read_bytes() == V1
    row = ledger_row(app)
    assert (row.sha256, row.size, row.revision) == (sha256_of(V1), len(V1), 3)
    with app.state.ctx.db.session() as session:
        history = session.execute(select(SourceVersion.sha256).order_by(SourceVersion.id)).scalars().all()
    assert history == [sha256_of(V1), sha256_of(V2), sha256_of(V1)]


def test_改名后不用再传(client, enrolled, settings) -> None:
    token, mid = enrolled["token"], enrolled["machine_id"]
    tick(client, token, [entry("p1/a.cpp", V1)], machine_id=mid)
    assert upload(client, token, "p1/a.cpp", V1).status_code == 200

    assert tick(client, token, [entry(PATH, V1)], machine_id=mid)["need_upload"] == []
    assert source_file(settings).read_bytes() == V1


def test_服务端有但不是本人交过的内容照常要求上传(client, enrolled, settings, app) -> None:
    """选手报一个别人代码的 sha256，不能把那份代码变成自己的提交。"""
    token, mid = enrolled["token"], enrolled["machine_id"]
    ctx = app.state.ctx
    ctx.blobs.put_bytes(V2)
    with ctx.db.session() as session:
        mine = session.execute(select(Player)).scalars().first()
        other = Player(contest_id=mine.contest_id, player_no="S999", name="别人")
        session.add(other)
        session.flush()
        session.add(SourceVersion(player_id=other.id, rel_path=PATH, sha256=sha256_of(V2), size=len(V2)))

    assert tick(client, token, [entry(PATH, V2)], machine_id=mid)["need_upload"] == [PATH]
    assert not source_file(settings).exists()


def test_存档损坏时照常要求上传(client, enrolled, settings, app) -> None:
    token, mid = enrolled["token"], enrolled["machine_id"]
    for content in (V1, V2):
        tick(client, token, [entry(PATH, content)], machine_id=mid)
        assert upload(client, token, PATH, content).status_code == 200
    app.state.ctx.blobs.path_for(sha256_of(V1)).write_bytes(b"broken")

    assert tick(client, token, [entry(PATH, V1)], machine_id=mid)["need_upload"] == [PATH]
    assert source_file(settings).read_bytes() == V2
    assert upload(client, token, PATH, V1).status_code == 200
    assert source_file(settings).read_bytes() == V1


def test_落不了盘时改为要求上传而不是让心跳失败(client, enrolled, settings) -> None:
    token, mid = enrolled["token"], enrolled["machine_id"]
    tick(client, token, [entry("p1/a.cpp", V1)], machine_id=mid)
    assert upload(client, token, "p1/a.cpp", V1).status_code == 200
    source_file(settings).mkdir(parents=True)  # 同名路径是个目录

    assert tick(client, token, [entry(PATH, V1)], machine_id=mid)["need_upload"] == [PATH]


def test_一轮最多直接用存档二十个(client, enrolled) -> None:
    token, mid = enrolled["token"], enrolled["machine_id"]
    tick(client, token, [entry(PATH, V1)], machine_id=mid)
    assert upload(client, token, PATH, V1).status_code == 200

    copies = [entry("p1/c%02d.cpp" % i, V1) for i in range(25)]
    body = tick(client, token, [entry(PATH, V1)] + copies, machine_id=mid)
    assert len(body["need_upload"]) == 5


# --------------------------------------------------------------------------- #
# 选手删掉的文件移出 source/（§4.18）
# --------------------------------------------------------------------------- #


def removed_file(settings, path: str = PATH) -> Path:
    return Path(settings.source_removed_root) / "mock-1" / "S001" / path


def test_消失的文件移出_source_重新出现时放回(client, enrolled, settings, app) -> None:
    token, mid = enrolled["token"], enrolled["machine_id"]
    tick(client, token, [entry(PATH, V1)], machine_id=mid)
    assert upload(client, token, PATH, V1).status_code == 200

    tick(client, token, [], machine_id=mid, scan_complete=False)
    assert source_file(settings).exists(), "扫描不完整时说明不了文件没了"

    tick(client, token, [], machine_id=mid)
    assert not source_file(settings).exists(), "外部评测器会照评留下的旧文件"
    assert removed_file(settings).read_bytes() == V1

    body = tick(client, token, [entry(PATH, V1)], machine_id=mid)
    assert body["need_upload"] == [], "内容有存档，不用再传"
    assert source_file(settings).read_bytes() == V1
    assert not removed_file(settings).exists()


def test_改名后_source_里只剩新名字(client, enrolled, settings, app) -> None:
    token, mid = enrolled["token"], enrolled["machine_id"]
    tick(client, token, [entry(PATH, V1)], machine_id=mid)
    assert upload(client, token, PATH, V1).status_code == 200

    tick(client, token, [entry("p1/new.cpp", V1)], machine_id=mid)

    assert not source_file(settings).exists()
    assert source_file(settings, "p1/new.cpp").read_bytes() == V1


def test_存档坏了就让机器重传(client, enrolled, settings, app) -> None:
    token, mid = enrolled["token"], enrolled["machine_id"]
    tick(client, token, [entry(PATH, V1)], machine_id=mid)
    assert upload(client, token, PATH, V1).status_code == 200
    tick(client, token, [], machine_id=mid)
    app.state.ctx.blobs.path_for(sha256_of(V1)).write_bytes(b"broken")

    assert tick(client, token, [entry(PATH, V1)], machine_id=mid)["need_upload"] == [PATH]
    assert upload(client, token, PATH, V1).status_code == 200
    assert source_file(settings).read_bytes() == V1


def test_挪不动时心跳照常(client, enrolled, settings, app) -> None:
    token, mid = enrolled["token"], enrolled["machine_id"]
    tick(client, token, [entry(PATH, V1)], machine_id=mid)
    assert upload(client, token, PATH, V1).status_code == 200
    # 目标位置被一个同名目录占着
    (removed_file(settings) / "x").mkdir(parents=True)

    tick(client, token, [], machine_id=mid)

    assert ledger_row(app).deleted_at is not None
    assert source_file(settings).exists()
