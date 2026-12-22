"""回收的门：时间窗之外不对账、上传只收"正在等上传"的、请求体在读之前就限长。

审计 H5 / H7：

* 时间窗外 tick 照常对账、照样要上传，只在上传端点 409 —— 开考前每台机器每
  2 秒把全部文件整包传一遍再被拒（multipart 在进处理函数前已经整包收下），
  结束之后的修改还会改写台账；
* 上传端点不看台账：选手账号读得到 token，就能绕过对账与题目规则往 source/
  写任意路径；
* ``max_upload_request_bytes`` 只是配置里的一个数，没有任何代码读它。
"""

from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from conftest import agent_headers, do_tick as tick, scan_entry as entry, sha256_of
from syncoj_server.models import Contest, Player, SourceFile, utcnow
from syncoj_server.services import tick as tick_service
from syncoj_server.services import upload as upload_service

PATH = "p1/p1.cpp"
CODE = b"int main(){return 0;}\n"


def upload(client, token: str, path: str, content: bytes):
    return client.post(
        "/api/v1/agent/files",
        data={"path": path, "sha256": sha256_of(content)},
        files={"file": (Path(path).name, content, "application/octet-stream")},
        headers=agent_headers(token),
    )


def set_window(app, *, starts_in: timedelta) -> None:
    with app.state.ctx.db.session() as session:
        contest = session.execute(select(Contest)).scalars().first()
        contest.starts_at = utcnow() + starts_in
        contest.ends_at = None


def blob_count(settings) -> int:
    root = Path(settings.blob_root)
    return sum(1 for p in root.rglob("*") if p.is_file()) if root.exists() else 0


# --------------------------------------------------------------------------- #
# 时间窗之外：不对账、不要求上传、空闲节奏
# --------------------------------------------------------------------------- #


def test_开考前的_tick_不对账也不要求上传(client, enrolled, app) -> None:
    set_window(app, starts_in=timedelta(hours=1))

    body = tick(client, enrolled["token"], [entry(PATH, CODE)], machine_id=enrolled["machine_id"])

    assert body["need_upload"] == []
    with app.state.ctx.db.session() as session:
        assert session.execute(select(SourceFile)).first() is None
    # 没活干：走空闲节奏（出厂 30 秒），而不是"有活"的 2 秒
    assert body["next_tick_seconds"] == 30


def test_开考之后照常对账(client, enrolled, app) -> None:
    set_window(app, starts_in=timedelta(hours=-1))

    body = tick(client, enrolled["token"], [entry(PATH, CODE)], machine_id=enrolled["machine_id"])

    assert body["need_upload"] == [PATH]


# --------------------------------------------------------------------------- #
# 临近结束：心跳提前，最后保存的代码收得上来
# --------------------------------------------------------------------------- #


def test_临近结束时下一次心跳落在结束之前(client, enrolled, app) -> None:
    with app.state.ctx.db.session() as session:
        contest = session.execute(select(Contest)).scalars().first()
        contest.starts_at = utcnow() - timedelta(hours=1)
        contest.ends_at = utcnow() + timedelta(seconds=25)

    body = tick(client, enrolled["token"], [], machine_id=enrolled["machine_id"])

    assert 5 <= body["next_tick_seconds"] <= 19


def test_延时的选手按自己的结束时间提前心跳(client, enrolled, app) -> None:
    with app.state.ctx.db.session() as session:
        contest = session.execute(select(Contest)).scalars().first()
        contest.ends_at = utcnow() - timedelta(seconds=35)
        session.execute(select(Player)).scalars().first().extra_minutes = 1  # 还剩 25 秒

    body = tick(client, enrolled["token"], [entry(PATH, CODE)], machine_id=enrolled["machine_id"])
    assert body["need_upload"] == [PATH]
    body = tick(client, enrolled["token"], [], machine_id=enrolled["machine_id"], scan_complete=False)
    assert 5 <= body["next_tick_seconds"] <= 19


def test_最后一次心跳离结束不到六秒_各台机器都一样() -> None:
    """从任意时刻开始按返回的间隔走下去，结束前最后一次心跳都贴着结束时间。"""
    ends_at = utcnow()
    for agent_id in range(1, 21):
        for start in range(1, 121):
            left = start
            while True:
                step = tick_service.tick_before_end(
                    30, ends_at, ends_at - timedelta(seconds=left), agent_id
                )
                assert 5 <= step <= 30
                if step >= left:
                    break
                left -= step
            assert left <= 5 or start <= 5, (agent_id, start, left)


def test_没设结束时间_已结束_有活时心跳不变() -> None:
    now = utcnow()
    assert tick_service.tick_before_end(30, None, now, 1) == 30
    assert tick_service.tick_before_end(30, now, now, 1) == 30
    assert tick_service.tick_before_end(30, now + timedelta(hours=1), now, 1) == 30
    assert tick_service.tick_before_end(2, now + timedelta(seconds=20), now, 1) == 2


# --------------------------------------------------------------------------- #
# 上传只收台账里正在等的
# --------------------------------------------------------------------------- #


def test_没被_tick_要过的路径拒收_而且一个字节都不落盘(client, enrolled, settings) -> None:
    before = blob_count(settings)

    response = upload(client, enrolled["token"], "../whatever/x.cpp".replace("../", ""), CODE)

    assert response.status_code == 409
    assert response.json()["code"] == "upload_not_requested"
    assert blob_count(settings) == before, "不该收的内容不该写进 blobs/"
    assert not (Path(settings.source_root) / "mock-1" / "S001" / "whatever").exists()


def test_同一份内容重传是幂等的(client, enrolled, app) -> None:
    """上一次提交成功、响应却丢了，Agent 重试：成功，不加版本号。"""
    tick(client, enrolled["token"], [entry(PATH, CODE)], machine_id=enrolled["machine_id"])
    first = upload(client, enrolled["token"], PATH, CODE)
    again = upload(client, enrolled["token"], PATH, CODE)

    assert first.status_code == 200 and again.status_code == 200
    assert again.json()["revision"] == first.json()["revision"] == 1


# --------------------------------------------------------------------------- #
# 请求体在读之前限长
# --------------------------------------------------------------------------- #


def test_上传请求体超过上限在读之前就被挡(client, enrolled, app) -> None:
    app.state.ctx.settings.max_upload_request_bytes = 1024
    response = client.post(
        "/api/v1/agent/files",
        content=b"x" * 4096,
        headers=dict(agent_headers(enrolled["token"]), **{"Content-Type": "multipart/form-data; boundary=b"}),
    )
    assert response.status_code == 413
    assert response.json()["code"] == "payload_too_large"


def test_tick_请求体超过上限在读之前就被挡(client, enrolled, app) -> None:
    app.state.ctx.settings.max_tick_request_bytes = 1024
    response = client.post(
        "/api/v1/agent/tick",
        content=b"{" + b" " * 4096 + b"}",
        headers=dict(agent_headers(enrolled["token"]), **{"Content-Type": "application/json"}),
    )
    assert response.status_code == 413


def test_不带_content_length_的上传拒收(client, enrolled) -> None:
    def chunks():
        yield b"--b\r\n"

    response = client.post(
        "/api/v1/agent/files",
        content=chunks(),
        headers=dict(agent_headers(enrolled["token"]), **{"Content-Type": "multipart/form-data; boundary=b"}),
    )
    assert response.status_code == 411


def test_心跳与上传各走各的专用线程(client, enrolled, monkeypatch) -> None:
    """挤进框架默认的线程池时，十几路并发会互相抢 GIL，吞吐只剩逐个处理的三分之一（§4.3）。"""
    seen = {}

    def spy(module, name: str) -> None:
        real = getattr(module, name)

        def wrapped(*args, **kwargs):
            seen[name] = threading.current_thread().name
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, wrapped)

    spy(tick_service, "run")
    spy(upload_service, "receive")
    content = b"int main() {}"
    tick(client, enrolled["token"], [entry("sum/sum.cpp", content)], machine_id=enrolled["machine_id"])
    assert upload(client, enrolled["token"], "sum/sum.cpp", content).status_code == 200
    assert seen["run"].startswith("tick")
    assert seen["receive"].startswith("upload")
