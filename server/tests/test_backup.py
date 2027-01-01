"""整站备份与恢复（§7.7）、磁盘余量（§7.8）。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from collections import namedtuple
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from syncoj_server import cli, keys
from syncoj_server.config import Settings
from syncoj_server.main import create_app
from syncoj_server.models import Contest, EventLog, utcnow
from syncoj_server.services import backup, disk
from syncoj_server.storage import materialize

CODE = b"int main() { return 0; }\n"
GIB = 1024 ** 3

posix_only = pytest.mark.skipif(os.name == "nt", reason="没有 POSIX 权限位")


@pytest.fixture()
def site(app, settings: Settings, isolated_key_dir: Path):
    """一台有代码、成绩、密钥的服务端。"""
    ctx = app.state.ctx
    sha, _ = ctx.blobs.put_bytes(CODE)
    code = settings.source_root / "mock-1" / "S001" / "a" / "a.cpp"
    materialize(ctx.blobs.path_for(sha), code)
    result = settings.judge_result_root / "mock-1" / "S001.json"
    result.parent.mkdir(parents=True)
    result.write_text('{"a": 100}', encoding="utf-8")
    with ctx.db.session() as session:
        session.add(Contest(slug="mock-1", name="模拟赛", status="closed"))
    isolated_key_dir.mkdir(parents=True)
    (isolated_key_dir / keys.BOOTSTRAP_KEY_NAME).write_text("bootstrap-secret\n", encoding="ascii")
    signing = isolated_key_dir / keys.RELEASE_SIGNING_KEY_NAME
    signing.write_text("signing-secret\n", encoding="ascii")
    settings.release_signing_key = signing
    return ctx


def make(settings: Settings, trigger: str = "manual", keep: int = 7, include_keys: bool = True) -> Path:
    summary = backup.create_backup(settings, trigger, keep, include_keys)
    return settings.backup_root / summary["name"]


def contests(path: Path) -> list:
    connection = sqlite3.connect(str(path))
    try:
        return [row[0] for row in connection.execute("SELECT slug FROM contest ORDER BY slug")]
    finally:
        connection.close()


def objects(settings: Settings) -> list:
    return sorted(p.name for p in (settings.backup_root / "objects").rglob("*") if p.is_file())


# --------------------------------------------------------------------------- #
# 备份
# --------------------------------------------------------------------------- #


def test_备份再恢复_代码成绩密钥与数据库都回到当时(site, settings, isolated_key_dir) -> None:
    server_id = (settings.data_root / "server-id").read_text()
    snapshot = make(settings)
    code = settings.source_root / "mock-1" / "S001" / "a" / "a.cpp"
    result = settings.judge_result_root / "mock-1" / "S001.json"

    with site.db.session() as session:
        session.add(Contest(slug="later", name="之后建的", status="draft"))
    site.db.dispose()
    shutil.rmtree(str(settings.blob_root))
    code.unlink()
    result.write_text("坏了", encoding="utf-8")
    (settings.data_root / "server-id").write_text("0" * 32 + "\n")
    (isolated_key_dir / keys.RELEASE_SIGNING_KEY_NAME).write_text("另一把", encoding="utf-8")
    (isolated_key_dir / keys.BOOTSTRAP_KEY_NAME).unlink()

    manifest, damaged = backup.verify(snapshot)
    assert damaged == []
    outcome = backup.restore(settings, snapshot, manifest)

    assert contests(settings.db_path) == ["mock-1"]
    assert code.read_bytes() == CODE
    assert json.loads(result.read_text(encoding="utf-8")) == {"a": 100}
    assert (settings.data_root / "server-id").read_text() == server_id
    assert (isolated_key_dir / keys.RELEASE_SIGNING_KEY_NAME).read_text() == "signing-secret\n"
    assert (isolated_key_dir / keys.BOOTSTRAP_KEY_NAME).read_text() == "bootstrap-secret\n"
    # 被换下来的一样不少
    previous = outcome["previous"]
    assert contests(previous / "syncoj.db") == ["later", "mock-1"]
    assert (previous / "judge_result" / "mock-1" / "S001.json").read_text(encoding="utf-8") == "坏了"
    assert (previous / "keys" / keys.RELEASE_SIGNING_KEY_NAME).read_text(encoding="utf-8") == "另一把"
    # 恢复出来的就是一台能启动的服务端
    revived = create_app(settings).state.ctx
    with revived.db.session() as session:
        assert session.execute(select(Contest.slug)).scalars().all() == ["mock-1"]
    revived.db.dispose()


def test_老版本硬链接到代码目录的内容要拷贝(site, settings) -> None:
    """就地改 source/ 会连带改坏 blob；备份不能也是同一份。"""
    blob = next(p for p in settings.blob_root.rglob("*") if p.is_file())
    code = settings.source_root / "mock-1" / "S001" / "a" / "a.cpp"
    code.unlink()
    os.link(str(blob), str(code))
    snapshot = make(settings)
    with code.open("r+b") as handle:
        handle.write(b"XXXX")
    assert backup.verify(snapshot)[1] == []


def test_恢复后就地改写代码与成绩不会改坏备份(site, settings) -> None:
    snapshot = make(settings)
    manifest, _ = backup.verify(snapshot)
    site.db.dispose()
    backup.restore(settings, snapshot, manifest)
    for path in (
        settings.judge_result_root / "mock-1" / "S001.json",
        settings.source_root / "mock-1" / "S001" / "a" / "a.cpp",
    ):
        with path.open("r+b") as handle:
            handle.write(b"XXXX")
    assert backup.verify(snapshot)[1] == []


def test_没有_source_removed_的老备份照样能恢复(site, settings) -> None:
    snapshot = make(settings)
    path = snapshot / "manifest.json"
    old = json.loads(path.read_text(encoding="utf-8"))
    del old["trees"]["source_removed"]
    path.write_text(json.dumps(old), encoding="utf-8")
    manifest, damaged = backup.verify(snapshot)
    assert damaged == []
    site.db.dispose()
    backup.restore(settings, snapshot, manifest)
    assert (settings.source_root / "mock-1" / "S001" / "a" / "a.cpp").read_bytes() == CODE


def test_同盘备份不重复占空间_第二份只加新内容(site, settings) -> None:
    make(settings)
    blob = next(p for p in settings.blob_root.rglob("*") if p.is_file())
    assert os.path.samefile(str(blob), str(settings.backup_root / "objects" / blob.parent.name / blob.name))
    second = backup.create_backup(settings, "manual", 7, True)
    assert second["added_bytes"] == 0


def test_不能硬链接时改用拷贝(site, settings, monkeypatch) -> None:
    def refuse(*_args) -> None:
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr(backup.os, "link", refuse)
    snapshot = make(settings)
    manifest, damaged = backup.verify(snapshot)
    assert damaged == []
    site.db.dispose()
    backup.restore(settings, snapshot, manifest)
    assert (settings.source_root / "mock-1" / "S001" / "a" / "a.cpp").read_bytes() == CODE


def test_保留份数按定时与手动分开算_没人引用的内容随之清掉(site, settings) -> None:
    result = settings.judge_result_root / "mock-1" / "S001.json"
    auto = make(settings, "auto", keep=2)
    for index in range(3):
        result.write_text('{"a": %d}' % index, encoding="utf-8")
        make(settings, "manual", keep=2)
    names = [item["name"] for item in backup.list_backups(settings.backup_root)]
    assert auto.name in names and len(names) == 3
    # 代码 1 份 + 定时那份的成绩 + 留下的两份手动各自的成绩
    assert len(objects(settings)) == 4


def test_清单读不出来时不清理内容(site, settings) -> None:
    first = make(settings)
    before = objects(settings)
    (first / "manifest.json").write_text("{", encoding="utf-8")
    (settings.judge_result_root / "mock-1" / "S001.json").write_text("{}", encoding="utf-8")
    make(settings)
    assert set(before) <= set(objects(settings))


@posix_only
def test_备份目录只有服务端账号能进(site, settings) -> None:
    snapshot = make(settings)
    assert settings.backup_root.stat().st_mode & 0o777 == 0o700
    for path in [snapshot / "syncoj.db", snapshot / "manifest.json"] + list((snapshot / "keys").iterdir()):
        assert path.stat().st_mode & 0o777 == 0o600, path


@posix_only
def test_权限收不紧的盘上不放密钥(site, settings, monkeypatch) -> None:
    monkeypatch.setattr(backup.os, "chmod", lambda *_args: None)
    settings.backup_root.mkdir(mode=0o755)
    snapshot = make(settings)
    assert not (snapshot / "keys").exists()
    summary = backup.list_backups(settings.backup_root)[0]
    assert summary["keys"] == [] and "没有放密钥" in summary["problems"][0]


def test_可以不带密钥(site, settings) -> None:
    assert not (make(settings, include_keys=False) / "keys").exists()


def test_环境变量指定备份目录_没挂上就报错(site, workdir, monkeypatch) -> None:
    where = workdir / "usb"
    monkeypatch.setenv("ALGOGAUGE_BACKUP_DIR", str(where))
    configured = Settings()
    configured.data_root = site.settings.data_root
    assert configured.backup_root == where / "algogauge-backups"
    with pytest.raises(backup.BackupError, match="有没有挂上"):
        make(configured)
    where.mkdir()
    assert make(configured).parent == where / "algogauge-backups"


def test_旧名字的备份目录照旧能读能恢复_下次备份时改名(site, settings, workdir) -> None:
    settings.backup_dir = workdir / "usb"
    settings.backup_dir.mkdir()
    old = make(settings)
    legacy, current = settings.backup_dir / "syncoj-backups", settings.backup_dir / "algogauge-backups"
    current.rename(legacy)
    assert settings.backup_root == legacy
    assert [item["name"] for item in backup.list_backups(settings.backup_root)] == [old.name]
    target = Settings(data_root=workdir / "restored")
    manifest, problems = backup.verify(legacy / old.name)
    assert problems == []
    backup.restore(target, legacy / old.name, manifest)
    assert contests(target.db_path) == ["mock-1"]

    new = make(settings)
    assert new.parent == settings.backup_root == current and not legacy.exists()
    assert {item["name"] for item in backup.list_backups(current)} == {old.name, new.name}


def test_两个备份目录都在时并成一个(site, settings, workdir) -> None:
    """升级后备份过、退回旧版本又备份过。"""
    settings.backup_dir = workdir / "usb"
    settings.backup_dir.mkdir()
    old = make(settings)
    legacy, current = settings.backup_dir / "syncoj-backups", settings.backup_dir / "algogauge-backups"
    current.rename(legacy)
    current.mkdir()
    new = make(settings)
    assert not legacy.exists()
    for name in (old.name, new.name):
        assert backup.verify(current / name)[1] == []


def test_备份目录不能放在代码目录里(site, settings) -> None:
    settings.backup_dir = settings.source_root
    with pytest.raises(backup.BackupError, match="不能放在"):
        make(settings)


def test_磁盘放不下时不留半份(site, settings, monkeypatch) -> None:
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(disk.shutil, "disk_usage", lambda _p: usage(100 * GIB, 100 * GIB, GIB // 2))
    with pytest.raises(backup.BackupError, match="放不下"):
        make(settings)
    assert [p.name for p in settings.backup_root.iterdir()] == ["objects"]


def test_数据库坏了不算备份成功(site, settings) -> None:
    good = make(settings, keep=1)
    site.db.dispose()
    settings.db_path.write_bytes(b"not a database" * 1000)
    with pytest.raises(backup.BackupError):
        make(settings, keep=1)
    assert good.is_dir()


# --------------------------------------------------------------------------- #
# 恢复的闸门
# --------------------------------------------------------------------------- #


def test_服务端在运行时不恢复(client, settings, site) -> None:
    snapshot = make(settings)
    manifest, _ = backup.verify(snapshot)
    with pytest.raises(backup.BackupError, match="还在运行"):
        backup.restore(settings, snapshot, manifest)
    assert not list(settings.data_root.glob("before-restore-*"))


def test_中途失败换回原样(site, settings, isolated_key_dir, monkeypatch) -> None:
    snapshot = make(settings)
    manifest, _ = backup.verify(snapshot)
    site.db.dispose()
    signing = isolated_key_dir / keys.RELEASE_SIGNING_KEY_NAME
    signing.write_text("现在这把", encoding="utf-8")
    real = os.rename

    def fail_late(source: str, target: str) -> None:
        if ".restore-new" in source and source.endswith("syncoj.db"):
            raise OSError("磁盘错误")
        real(source, target)

    monkeypatch.setattr(backup.os, "rename", fail_late)
    with pytest.raises(backup.BackupError, match="保持原样"):
        backup.restore(settings, snapshot, manifest)
    assert contests(settings.db_path) == ["mock-1"]
    assert (settings.source_root / "mock-1" / "S001" / "a" / "a.cpp").read_bytes() == CODE
    assert signing.read_text(encoding="utf-8") == "现在这把"
    assert not (settings.data_root / ".restore-new").exists()


def test_内容损坏能查出来_可以跳过(site, settings) -> None:
    snapshot = make(settings)
    result = settings.judge_result_root / "mock-1" / "S001.json"
    sha = backup._hash(result)
    (settings.backup_root / "objects" / sha[:2] / sha).write_text("烂了", encoding="utf-8")
    manifest, damaged = backup.verify(snapshot)
    assert damaged == [sha]
    site.db.dispose()
    backup.restore(settings, snapshot, manifest, skip=damaged)
    assert not result.exists()
    assert (settings.source_root / "mock-1" / "S001" / "a" / "a.cpp").read_bytes() == CODE


@pytest.mark.parametrize("change, message", [
    ({"schema": 9999}, "更新的算衡"),
    ({"format": 2}, "不认识"),
    ({"trees": {"source": [["../../evil", "0" * 64, 1, 0]], "judge_result": []}}, "不合法的路径"),
    ({"blobs": [["../../../etc/passwd", 1]]}, "不完整"),
])
def test_清单不可信时拒绝(site, settings, change, message) -> None:
    snapshot = make(settings)
    path = snapshot / "manifest.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **change}), encoding="utf-8")
    with pytest.raises(backup.BackupError, match=message):
        backup.verify(snapshot)


def test_命令行_备份_列出_校验_恢复到新机器(site, settings, workdir, monkeypatch, capsys) -> None:
    root = str(settings.data_root)
    assert cli.main(["--data-root", root, "backup", "create"]) == 0
    assert cli.main(["--data-root", root, "backup", "list"]) == 0
    assert "manual" in capsys.readouterr().out
    # 整个备份目录拷到另一台机器
    moved = workdir / "moved"
    shutil.copytree(str(settings.backup_root), str(moved))
    monkeypatch.setenv(keys.KEY_DIR_ENV, str(workdir / "new-keys"))
    target = workdir / "new-server"
    command = ["--data-root", str(target), "backup", "restore", "--from", str(moved)]
    assert cli.main(command) == 0
    assert not (target / "syncoj.db").exists()  # 不加 --yes 只校验
    assert cli.main(command + ["--yes"]) == 0
    assert contests(target / "syncoj.db") == ["mock-1"]
    assert (workdir / "new-keys" / keys.RELEASE_SIGNING_KEY_NAME).read_text() == "signing-secret\n"


# --------------------------------------------------------------------------- #
# 定时
# --------------------------------------------------------------------------- #


def set_status(ctx, status: str) -> None:
    with ctx.db.session() as session:
        session.execute(select(Contest)).scalar_one().status = status


def count(ctx) -> int:
    return len(backup.list_backups(ctx.settings.backup_root))


def test_到点才备份_失败一小时后重试(site, monkeypatch) -> None:
    runner = site.backup
    assert runner.tick(site) and count(site) == 1  # 从没备份过：马上做
    now = utcnow()
    assert not runner.tick(site, now)
    due = runner.next_run(site.settings, 3)
    assert now < due <= now + timedelta(days=1)

    with monkeypatch.context() as patch:
        patch.setattr(backup, "_create", lambda *_a: (_ for _ in ()).throw(OSError("只读")))
        assert runner.tick(site, due)
        assert "只读" in runner.error
    runner.failed_at = due
    assert not runner.tick(site, due + timedelta(minutes=59))
    assert runner.tick(site, due + timedelta(minutes=61))
    assert runner.error is None and count(site) == 2


def test_场次进行中推迟_结束后马上补_最多推迟一天(site) -> None:
    runner = site.backup
    set_status(site, "running")
    assert not runner.tick(site)
    assert "进行中" in runner.waiting
    set_status(site, "closed")
    assert runner.tick(site) and count(site) == 1

    # 还没到第二天的点，但刚结束一场
    set_status(site, "running")
    assert not runner.tick(site) and runner.waiting is None
    set_status(site, "closed")
    assert runner.tick(site) and count(site) == 2
    assert not runner.tick(site)

    # 忘了结束的场次不能让备份永远停着
    set_status(site, "running")
    due = runner.next_run(site.settings, 3)
    assert not runner.tick(site, due + timedelta(hours=23))
    assert runner.tick(site, due + timedelta(hours=25))


def test_场次刚结束就重启_补的那一份不丢(site, monkeypatch) -> None:
    assert site.backup.tick(site)
    set_status(site, "running")
    assert not site.backup.tick(site)
    set_status(site, "closed")
    # 自动更新请服务端退出，正在做的那一份中断
    site.backup._stop.set()
    assert not site.backup.tick(site) and count(site) == 1
    restarted = backup.BackupRunner()
    assert restarted.tick(site) and count(site) == 2
    assert not restarted.tick(site)


def test_关掉后不自动备份(site) -> None:
    with site.db.session() as session:
        backup.save_settings(session, {"enabled": False})
    assert not site.backup.tick(site)


# --------------------------------------------------------------------------- #
# 接口
# --------------------------------------------------------------------------- #


def test_接口_立即备份与改设置(client, admin_headers, site) -> None:
    assert client.get("/api/v1/admin/backups").status_code == 401
    body = client.get("/api/v1/admin/backups", headers=admin_headers).json()
    assert body["items"] == [] and body["same_disk"] and body["settings"]["enabled"]

    assert client.post("/api/v1/admin/backups", headers=admin_headers).status_code == 200
    deadline = time.monotonic() + 20
    while body["running"] or not body["items"]:
        assert time.monotonic() < deadline, body
        time.sleep(0.05)
        body = client.get("/api/v1/admin/backups", headers=admin_headers).json()
    assert body["items"][0]["trigger"] == "manual" and body["items"][0]["has_keys"]

    changed = {"enabled": True, "hour": 5, "keep": 3, "include_keys": False}
    saved = client.put("/api/v1/admin/settings/backup", json=changed, headers=admin_headers)
    assert saved.json()["settings"] == changed
    assert client.put(
        "/api/v1/admin/settings/backup", json={**changed, "hour": 24}, headers=admin_headers
    ).status_code == 422
    with site.db.session() as session:
        assert {"backup", "backup_settings"} <= set(session.execute(select(EventLog.category)).scalars())


# --------------------------------------------------------------------------- #
# 磁盘余量
# --------------------------------------------------------------------------- #


def fake_disk(monkeypatch, total: float, free: float) -> None:
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(
        disk.shutil, "disk_usage", lambda _p: usage(int(total), int(total - free), int(free))
    )


@pytest.mark.parametrize("total, free, level", [
    (2000 * GIB, 6 * GIB, "ok"),
    (2000 * GIB, 4 * GIB, "warning"),
    (2000 * GIB, 0.9 * GIB, "critical"),
    (20 * GIB, 3 * GIB, "ok"),
    (20 * GIB, 1.5 * GIB, "warning"),
    (20 * GIB, 0.5 * GIB, "critical"),
])
def test_阈值按盘的大小走(monkeypatch, total, free, level) -> None:
    fake_disk(monkeypatch, total, free)
    assert disk.usage(Path(".")).level == level


def test_级别变化才记审计(site, monkeypatch) -> None:
    for free in (50, 3, 3, 0.5, 50, 50):
        fake_disk(monkeypatch, 100 * GIB, free * GIB)
        site.disk_watch.check(site)
    with site.db.session() as session:
        levels = [row.level for row in session.execute(
            select(EventLog).where(EventLog.category == "disk_space").order_by(EventLog.id)
        ).scalars()]
    assert levels == ["warning", "error", "info"]


def test_快写满时拒收下发文件_探活带出余量(client, admin_headers, contest, monkeypatch) -> None:
    url = "/api/v1/admin/contests/%d/assets" % contest["id"]
    files = {"file": ("题面.pdf", b"x" * 100)}
    fake_disk(monkeypatch, 100 * GIB, 0.5 * GIB)
    refused = client.post(url, files=files, headers=admin_headers)
    assert (refused.status_code, refused.json()["code"]) == (507, "disk_full")
    imported = client.post("/api/v1/admin/contests/%d/judge-import/preview" % contest["id"],
                           files={"file": ("题目.zip", b"x" * 100)}, headers=admin_headers)
    assert (imported.status_code, imported.json()["code"]) == (507, "disk_full")
    disks = client.get("/api/v1/admin/health", headers=admin_headers).json()["disks"]
    assert [(d["label"], d["level"]) for d in disks] == [("数据目录", "critical")]
    fake_disk(monkeypatch, 100 * GIB, 50 * GIB)
    assert client.post(url, files=files, headers=admin_headers).status_code == 200
