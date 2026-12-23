"""异常通知（§7.9）：什么时候发、发什么、发不出去怎么办。真的群机器人没有接，见设计文档。"""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from collections import namedtuple
from datetime import timedelta

import pytest
from sqlalchemy import select

from syncoj_server.context import AppContext
from syncoj_server.models import Contest, EventLog, Player, utcnow
from syncoj_server.services import backup, disk, notify

URL = "/api/v1/admin/settings/notify"
WECOM = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom-secret-1234"
DING = "https://oapi.dingtalk.com/robot/send?access_token=ding-secret-5678"
GIB = 1024 ** 3


@pytest.fixture()
def site(settings):
    ctx = AppContext.create(settings)
    ctx.db.create_all()
    yield ctx
    ctx.notifier.stop()
    ctx.db.dispose()


@pytest.fixture()
def sent(monkeypatch):
    """换掉真正的发送，收下 ``(渠道, 正文)``。"""
    messages = []
    monkeypatch.setattr(notify, "post", lambda channel, _settings, text: messages.append((channel, text)))
    return messages


def configure(ctx, **values) -> None:
    with ctx.db.session() as session:
        notify.save_settings(session, {"wecom_url": WECOM, **values})


def drain(ctx) -> None:
    ctx.notifier._sender.submit(lambda: None).result(timeout=10)


# --------------------------------------------------------------------------- #
# 大量掉线
# --------------------------------------------------------------------------- #


def running_contest(ctx, count: int, **fields) -> int:
    with ctx.db.session() as session:
        contest = Contest(name="期末考试", slug="final", status="running", **fields)
        session.add(contest)
        session.flush()
        for index in range(1, count + 1):
            player = Player(
                contest_id=contest.id, player_no="S%03d" % index, name="张三",
                seat="A%02d" % index if index > 1 else None,
            )
            session.add(player)
            session.flush()
            ctx.registry.upsert_identity(
                index, player.id, contest.id, player.player_no, player.name, contest.slug, "m%d" % index
            )
            ctx.registry.note_tick(index)
        return contest.id


def test_大量掉线只报一次_全部回来报恢复(site, sent) -> None:
    configure(site, offline_count=3)
    running_contest(site, 6)
    for agent in (1, 2):
        site.registry.mark_offline(agent)
    site.notifier.check_offline(site)
    drain(site)
    assert sent == []  # 没到台数

    site.registry.mark_offline(3)
    site.notifier.check_offline(site)
    site.notifier.check_offline(site)
    drain(site)
    [(channel, text)] = sent
    assert channel == "wecom" and text.startswith("【SyncOJ】")
    assert "场次「期末考试」有 3 台机器掉线，座位 A02、A03 等（在线 3 / 6）" in text
    assert "张三" not in text and "S00" not in text  # 消息离开机房，不带姓名与考号

    for agent in (1, 2):
        site.registry.note_tick(agent)
    site.notifier.check_offline(site)
    drain(site)
    assert len(sent) == 1
    site.registry.note_tick(3)
    site.notifier.check_offline(site)
    site.notifier.check_offline(site)
    drain(site)
    assert [text for _, text in sent[1:]] == [sent[1][1]] and "已全部恢复" in sent[1][1]


def test_陆续关机与考完关机不报(site, sent) -> None:
    configure(site, offline_count=3)
    contest_id = running_contest(site, 4)
    now = utcnow()
    for agent in (1, 2, 3):
        site.registry.mark_offline(agent)
        site.registry.get(agent).offline_at = now - timedelta(minutes=9 * agent)
    site.notifier.check_offline(site, now)

    for agent in (1, 2, 3, 4):
        site.registry.mark_offline(agent)
        site.registry.get(agent).offline_at = now
    # 有人延时：场次还是进行中，但其他人已经到点
    with site.db.session() as session:
        session.get(Contest, contest_id).ends_at = now - timedelta(minutes=1)
    site.notifier.check_offline(site, now)
    with site.db.session() as session:
        contest = session.get(Contest, contest_id)
        contest.ends_at, contest.status = None, "closed"
    site.notifier.check_offline(site, now)
    drain(site)
    assert sent == []


def test_又掉一批时隔开十分钟再报(site, sent) -> None:
    configure(site, offline_count=2)
    running_contest(site, 6)
    now = utcnow()

    def drop(*agents, at) -> None:
        for agent in agents:
            site.registry.mark_offline(agent)
            site.registry.get(agent).offline_at = at
        site.notifier.check_offline(site, at)
        drain(site)

    drop(1, 2, at=now)
    drop(3, 4, at=now + timedelta(minutes=5))
    assert len(sent) == 1
    site.notifier.check_offline(site, now + timedelta(minutes=11))
    drain(site)
    assert len(sent) == 2 and "有 2 台机器掉线，座位 A03、A04（在线 2 / 6）" in sent[1][1]


# --------------------------------------------------------------------------- #
# 磁盘与备份
# --------------------------------------------------------------------------- #


def fake_disk(monkeypatch, free: float) -> None:
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(
        disk.shutil, "disk_usage", lambda _p: usage(100 * GIB, 0, int(free * GIB))
    )


def test_磁盘每个级别报一次_来回抖动不刷屏(site, sent, monkeypatch) -> None:
    configure(site)
    for free in (50, 4, 4, 6, 4, 0.5):
        fake_disk(monkeypatch, free)
        site.disk_watch.check(site)
    drain(site)
    assert ["偏低" in text or "即将写满" in text for _, text in sent] == [True, True]
    assert "数据目录所在磁盘空间偏低：剩余 4.0 GB / 100.0 GB" in sent[0][1]

    # 冷却过后仍然正常，才报恢复
    site.notifier.disk(site, "数据目录", "ok", "数据目录所在磁盘空间已恢复")
    site.notifier.disk(
        site, "数据目录", "ok", "数据目录所在磁盘空间已恢复", utcnow() + timedelta(hours=2)
    )
    drain(site)
    assert len(sent) == 3 and "已恢复" in sent[2][1]


def test_备份连续失败只报一次_恢复后报一次(site, sent, monkeypatch) -> None:
    configure(site)
    real = backup.create_backup

    def broken(*_args):
        raise backup.BackupError("备份目录 /mnt/x 不存在")

    monkeypatch.setattr(backup, "create_backup", broken)
    settings = dict(backup.DEFAULTS)
    site.backup._run(site, settings, "auto", None)
    site.backup._run(site, settings, "auto", None)
    monkeypatch.setattr(backup, "create_backup", real)
    site.backup._run(site, settings, "auto", None)
    site.backup._run(site, settings, "auto", None)
    drain(site)
    assert [text.split(" ", 1)[1] for _, text in sent] == ["备份目录 /mnt/x 不存在", "备份已恢复正常"]


def test_关掉的类别与没配置时不发(site, sent, monkeypatch) -> None:
    fake_disk(monkeypatch, 4)
    site.disk_watch.check(site)
    configure(site, disk=False)
    site.disk_watch.check(site)
    drain(site)
    assert sent == []
    # 后来才打开：问题还在，就补上这一条
    configure(site, disk=True)
    site.disk_watch.check(site)
    drain(site)
    assert len(sent) == 1


# --------------------------------------------------------------------------- #
# 发送
# --------------------------------------------------------------------------- #


def test_发不出去重试后记审计_不带地址(site, monkeypatch) -> None:
    configure(site)
    tries = []

    def refuse(self, request, timeout=None):
        tries.append(request.full_url)
        raise urllib.error.URLError("连接超时")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)
    monkeypatch.setattr(notify, "RETRY_DELAYS", (0.01, 0.01))
    site.notifier.backup(site, "备份失败：磁盘满")
    drain(site)
    assert len(tries) == 3 and site.notifier.error == "企业微信发送失败：连接超时"
    with site.db.session() as session:
        [row] = session.execute(select(EventLog).where(EventLog.category == "notify")).scalars()
        assert "备份失败：磁盘满" in row.message and "wecom-secret" not in row.message


def test_请求体_加签与机器人拒收(monkeypatch) -> None:
    requests = []
    answers = [{"errcode": 0, "errmsg": "ok"}, {"errcode": 310000, "errmsg": "keywords not in content"}]

    def answer(self, request, timeout=None):
        requests.append(request)
        return io.BytesIO(json.dumps(answers[len(requests) - 1]).encode())

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", answer)
    monkeypatch.setattr(notify.time, "time", lambda: 1700000000.0)
    settings = {**notify.DEFAULTS, "dingtalk_url": DING, "dingtalk_secret": "SECabc"}
    notify.post("dingtalk", settings, "你好")
    assert json.loads(requests[0].data) == {"msgtype": "text", "text": {"content": "你好"}}
    # 期望值由 openssl dgst -sha256 -hmac 独立算出
    assert requests[0].full_url == DING + "&timestamp=1700000000000&sign=jcUpW0QmtKduN03n4JqQ0PBosVjqnM8gU7fIIvsDmCM%3D"
    with pytest.raises(notify.NotifyError, match="钉钉拒收：keywords not in content（310000）"):
        notify.post("dingtalk", settings, "你好")


# --------------------------------------------------------------------------- #
# 接口
# --------------------------------------------------------------------------- #


def test_接口_地址不回显_不进审计(app, client, admin_headers, sent) -> None:
    assert client.post(URL + "/test", headers=admin_headers).status_code == 400
    saved = client.put(
        URL, headers=admin_headers,
        json={"wecom_url": WECOM, "dingtalk_url": DING, "dingtalk_secret": "SECabc", "offline_count": 8},
    )
    assert saved.status_code == 200, saved.text
    body = client.get(URL, headers=admin_headers).json()
    assert (body["wecom"], body["dingtalk"], body["dingtalk_signed"]) == ("…1234", "…5678", True)
    assert body["offline_count"] == 8
    assert "secret" not in json.dumps(body)

    results = client.post(URL + "/test", headers=admin_headers).json()["results"]
    assert results == [{"channel": "wecom", "error": None}, {"channel": "dingtalk", "error": None}]
    assert [channel for channel, _ in sent] == ["wecom", "dingtalk"]

    # 没给的项不动；换了钉钉机器人，旧的加签密钥跟着失效；空串 = 清除
    body = client.put(URL, headers=admin_headers, json={"dingtalk_url": DING + "9"}).json()
    assert (body["wecom"], body["dingtalk"], body["dingtalk_signed"]) == ("…1234", "…6789", False)
    assert client.put(URL, headers=admin_headers, json={"wecom_url": ""}).json()["wecom"] is None
    with app.state.ctx.db.session() as session:
        logged = "".join(
            session.execute(select(EventLog.message).where(EventLog.category == "notify_settings")).scalars()
        )
    assert "企业微信机器人已设置" in logged and "secret" not in logged


@pytest.mark.parametrize("url", [
    "http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x",
    "https://qyapi.weixin.qq.com.evil.example/cgi-bin/webhook/send?key=x",
    "https://qyapi.weixin.qq.com@10.0.0.1/cgi-bin/webhook/send?key=x",
    "https://qyapi.weixin.qq.com/cgi-bin/webhook/send",
    "https://[/x", "随便",
])
def test_只认官方机器人地址(client, admin_headers, url) -> None:
    response = client.put(URL, headers=admin_headers, json={"wecom_url": url})
    assert response.status_code == 400 and "企业微信机器人地址应形如" in response.json()["detail"]
