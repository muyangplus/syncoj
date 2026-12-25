"""部署到公网（§7.11）：反向代理后的地址、整间机房共用一个出口 IP。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from conftest import enroll_machine, do_tick as tick
from syncoj_server import cli
from syncoj_server.models import Agent, utcnow
from syncoj_server.services.ratelimit import RateLimiter, RateLimitExceeded
from test_player_login import CONTEXT, login, set_password
from test_player_page import client_from
from test_public_port import make_app

BOOTSTRAP = "/api/v1/agent/install/bootstrap.sh"
EXAM = "exam.example.com"
HTTPS = {"host": EXAM, "x-forwarded-proto": "https"}


def behind_proxy(app, peer: str = "127.0.0.1") -> TestClient:
    """按 uvicorn 的默认设置套上代理头处理：只信来自 127.0.0.1 的。"""
    return TestClient(ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1"), client=(peer, 50000))


@pytest.mark.parametrize("path, line", [
    (BOOTSTRAP, 'EMBEDDED_SERVER="https://exam.example.com"'),
    ("/api/v1/agent/install/bootstrap.ps1", "$EmbeddedServer = 'https://exam.example.com'"),
    ("/judge/install.sh", 'EMBEDDED_SERVER="https://exam.example.com"'),
])
def test_反向代理转来的_https_请求_脚本里嵌_https_地址(app, client, path, line) -> None:
    assert line in behind_proxy(app).get(path, headers=HTTPS).text


def test_不是可信代理转来的_proto_不算数(app, client) -> None:
    text = behind_proxy(app, peer="10.0.0.66").get(BOOTSTRAP, headers=HTTPS).text
    assert 'EMBEDDED_SERVER="http://exam.example.com"' in text


def test_代理没带_proto_时按配置的对外地址(app, client) -> None:
    app.state.ctx.settings.public_url = "https://exam.example.com"
    assert 'EMBEDDED_SERVER="https://exam.example.com"' in client.get(BOOTSTRAP, headers={"host": EXAM}).text
    # 从别的地址进来的不套用
    assert 'EMBEDDED_SERVER="http://10.0.0.5:8000"' in client.get(
        BOOTSTRAP, headers={"host": "10.0.0.5:8000"}).text


def test_经代理打开管理界面_学到的是_https_地址(app, client, admin_headers) -> None:
    behind_proxy(app).get("/api/v1/admin/me", headers=dict(admin_headers, **HTTPS))
    assert app.state.ctx.public_url_hint == "https://exam.example.com"


def test_配置的对外地址注入到两个端口的页面(workdir) -> None:
    app = make_app(workdir, public_port=8080)
    app.state.ctx.settings.public_url = "https://exam.example.com/"
    flag = '"serverUrl":"https://exam.example.com"'
    with TestClient(app, base_url="http://testserver:8080") as public:
        text = public.get("/install").text
        assert flag in text and '"publicOnly":true' in text
    text = TestClient(app, base_url="http://testserver:8000").get("/login").text
    assert flag in text and "publicOnly" not in text
    app.state.ctx.settings.public_url = "https://x/</script>"
    assert "x/</script>" not in TestClient(app, base_url="http://testserver:8000").get("/login").text


def _two_machines(app, bootstrap_key, ip):
    """两台机器从同一个 IP 注册并心跳过。"""
    nat = client_from(app, ip)
    for _ in range(2):
        machine = enroll_machine(nat, bootstrap_key)
        tick(nat, machine["token"], [], machine_id=machine["machine_id"])
    return nat


@pytest.mark.parametrize("ip", ["8.8.4.4", "10.9.3.1"])
def test_两台机器共用一个出口_IP_时不猜是哪一台(app, client, bootstrap_key, ip) -> None:
    nat = _two_machines(app, bootstrap_key, ip)
    response = nat.get(CONTEXT)
    assert (response.status_code, response.json()["code"]) == (409, "machine_ambiguous")
    assert "准考证号" in response.json()["detail"]
    assert nat.get("/api/v1/player/assets/1").status_code == 403


@pytest.mark.parametrize("ip, ambiguous", [("8.8.4.4", True), ("10.9.3.1", False)])
def test_另一台很久没说话时_公网地址仍然不猜_内网地址照常认(app, client, bootstrap_key, ip, ambiguous) -> None:
    nat = _two_machines(app, bootstrap_key, ip)
    with app.state.ctx.db.session() as session:
        rows = session.query(Agent).order_by(Agent.id).all()
        rows[0].last_seen_at = utcnow() - timedelta(hours=20)
        rows[1].last_seen_at = utcnow()
    code = nat.get(CONTEXT).json()["code"]
    assert code == ("machine_ambiguous" if ambiguous else "pairing_required")


def test_作废了凭据的机器不算(app, client, bootstrap_key) -> None:
    nat = _two_machines(app, bootstrap_key, "8.8.4.4")
    with app.state.ctx.db.session() as session:
        session.query(Agent).order_by(Agent.id).first().revoked_at = utcnow()
    assert nat.get(CONTEXT).json()["code"] == "pairing_required"


def test_同一出口的考生都能登录_登录失败仍然限速(app, client, contest, admin_headers, player) -> None:
    set_password(client, admin_headers, contest)
    app.state.ctx.player_lookup_limiter.limit = 2
    assert [login(client).status_code for _ in range(5)] == [200] * 5
    assert [login(client, password="x" * 6).status_code for _ in range(3)] == [403, 403, 429]


def test_成功的登录也有总数上限(app, client, contest, admin_headers, player) -> None:
    set_password(client, admin_headers, contest)
    app.state.ctx.player_login_total_limiter.limit = 3
    assert [login(client).status_code for _ in range(4)] == [200, 200, 200, 429]


def test_退回名额不会变成负数() -> None:
    limiter = RateLimiter(limit=1, window=60.0)
    limiter.refund("a")
    limiter.check("a", 0.0)
    with pytest.raises(RateLimitExceeded):
        limiter.check("a", 1.0)


@pytest.mark.parametrize("url, host, warned", [
    ("https://exam.example.com", "127.0.0.1", False),
    ("https://exam.example.com", "0.0.0.0", True),
    ("http://8.8.4.4:8000", "0.0.0.0", True),
    ("http://10.0.0.5:8000", "0.0.0.0", False),
    ("http://syncoj.lan:8000", "0.0.0.0", False),
])
def test_明文暴露到公网时启动会提醒(url, host, warned) -> None:
    assert bool(cli._online_warnings(url, host, 8000)) is warned
