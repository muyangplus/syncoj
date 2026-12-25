"""服务端换 IP 之后：评测机找回服务端（§12.24），以及服务端用新地址通告（§11）。"""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from syncoj_server.judging import lan, relocate
from syncoj_server.judging import worker as worker_module
from syncoj_server.security import hash_token
from syncoj_server.services import announce, discovery

NONCE = "0123456789abcdef0123456789abcdef"
TOKEN = "t" * 43


@pytest.fixture()
def token(client: TestClient, admin_headers: dict) -> str:
    response = client.post("/api/v1/admin/judge-workers", json={"name": "机房评测机"}, headers=admin_headers)
    assert response.status_code == 200, response.text
    return response.json()["token"]


class FakeServer:
    """一台会应答 ``/judge/whoami`` 的服务端；``digest`` 是它手里那份令牌哈希，``url`` 是它自称的地址。"""

    def __init__(self, digest: str, url: str = "") -> None:
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.requests.append((self.path, dict(self.headers)))
                nonce = parse_qs(urlsplit(self.path).query)["nonce"][0]
                claimed = url or outer.address
                body = json.dumps({"url": claimed, "nonce": nonce,
                                   "mac": relocate.whoami_mac(digest, nonce, claimed)}).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.address = "http://127.0.0.1:%d" % self.port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture()
def fake():
    servers = []

    def make(*args, **kwargs):
        servers.append(FakeServer(*args, **kwargs))
        return servers[-1]

    yield make
    for server in servers:
        server.close()


# ---- 两边对账 ----


def test_令牌哈希与探测报文和服务端一致() -> None:
    assert relocate.token_digest(TOKEN) == hash_token(TOKEN)
    assert relocate.DISCOVERY_PORT == discovery.DEFAULT_DISCOVERY_PORT
    assert relocate.MIN_PROBE_BYTES == discovery.MIN_PROBE_BYTES
    probe = relocate.build_probe(NONCE)
    assert len(probe) >= discovery.MIN_PROBE_BYTES
    assert discovery.parse_probe(probe)["nonce"] == NONCE


# ---- 服务端的挑战应答 ----


def test_whoami_证明自己签发过这个令牌(client: TestClient, app, token: str) -> None:
    app.state.ctx.settings.public_url = "http://10.9.8.7:8000"
    digest = relocate.token_digest(token)
    response = client.get("/api/v1/judge/whoami", params={"nonce": NONCE, "worker": relocate.worker_key(digest)})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["url"] == "http://10.9.8.7:8000"
    assert body["mac"] == relocate.whoami_mac(digest, NONCE, body["url"])
    assert digest not in response.text and token not in response.text


def test_whoami_别的服务端签发的令牌_404(client: TestClient, token: str) -> None:
    params = {"nonce": NONCE, "worker": relocate.worker_key(relocate.token_digest(TOKEN))}
    assert client.get("/api/v1/judge/whoami", params=params).status_code == 404
    assert client.get("/api/v1/judge/whoami", params={"nonce": "x", "worker": "y"}).status_code == 422


def test_whoami_本机来的请求答本机地址(app, token: str) -> None:
    app.state.ctx.settings.public_url = "http://10.9.8.7:8000"
    params = {"nonce": NONCE, "worker": relocate.worker_key(relocate.token_digest(token))}
    with TestClient(app, client=("127.0.0.1", 5000)) as local:
        assert local.get("/api/v1/judge/whoami", params=params).json()["url"] == "http://127.0.0.1:8000"


# ---- 评测机这边 ----


def test_核实时不带令牌_通过才返回地址(fake) -> None:
    server = fake(relocate.token_digest(TOKEN))
    assert relocate.verify(server.address, relocate.token_digest(TOKEN)) == server.address
    (path, headers), = server.requests
    assert "Authorization" not in headers and TOKEN not in path and relocate.token_digest(TOKEN) not in path


def test_冒充的服务端不认(fake) -> None:
    server = fake(relocate.token_digest("别的令牌"))
    assert relocate.verify(server.address, relocate.token_digest(TOKEN)) is None


def test_别处答出来的本机地址不认(fake, monkeypatch) -> None:
    server = fake(relocate.token_digest(TOKEN), url="http://127.0.0.1:8000")
    monkeypatch.setattr(relocate, "is_loopback", lambda url: url == "http://127.0.0.1:8000")
    assert relocate.verify(server.address, relocate.token_digest(TOKEN)) is None


def test_切到应答里的地址_而不是问的那个(fake, monkeypatch) -> None:
    relay = fake(relocate.token_digest(TOKEN), url="http://10.0.0.77:8000")
    monkeypatch.setattr(relocate, "ask_lan", lambda port: [relay.address])
    assert relocate.find_server("http://10.0.0.5:1", TOKEN) == "http://10.0.0.77:8000"
    assert relocate.find_server("http://10.0.0.77:1", TOKEN) == "http://10.0.0.77:8000"
    assert relocate.find_server("https://10.0.0.5:1", TOKEN) is None, "加密的不能悄悄换成不加密的"


def test_服务端在本机时改用回环地址(fake, monkeypatch) -> None:
    server = fake(relocate.token_digest(TOKEN))
    monkeypatch.setattr(relocate, "ask_lan", lambda port: pytest.fail("本机找到了就不用广播"))
    assert relocate.find_server("http://10.0.0.5:%d" % server.port, TOKEN) == server.address
    assert relocate.find_server(server.address, TOKEN) is None


def test_连着两次连不上才去找_找到马上重连(tmp_path) -> None:
    class Transport:
        base_url = "old"
        calls = []

        def relocate(self):
            self.calls.append("find")
            self.base_url = "new"
            return True

        def request(self, method, path, body=None):
            self.calls.append(self.base_url)
            if self.base_url == "old":
                raise OSError("连不上")
            worker.stop()
            return 200, b'{"task": null, "command": "run"}'

    worker = worker_module.Worker(Transport(), lambda: None, tmp_path, poll_seconds=0.01)
    assert worker.run_forever() == 0
    assert Transport.calls == ["old", "old", "find", "new"]


def test_换地址后各线程的下一次请求都用新地址(monkeypatch) -> None:
    transport = worker_module.Transport("http://10.0.0.5:8000", TOKEN)
    monkeypatch.setattr(relocate, "find_server", lambda url, token: None)
    assert not transport.relocate() and transport.base_url == "http://10.0.0.5:8000"
    monkeypatch.setattr(relocate, "find_server", lambda url, token: "http://10.0.0.9:8000")
    assert transport.relocate() and transport.base_url == "http://10.0.0.9:8000"


# ---- 服务端用新地址通告 ----


def test_记下的地址是本机IP时_换了IP就作废(monkeypatch) -> None:
    ctx = SimpleNamespace(settings=SimpleNamespace(public_url=None, http_port=8000),
                          public_url_hint="http://10.0.0.5:8000", public_url_hint_own=True)
    monkeypatch.setattr(lan, "is_own_address", lambda host: host == "10.0.0.5")
    assert discovery.describe_advertised_url(ctx) == "http://10.0.0.5:8000"
    monkeypatch.setattr(lan, "is_own_address", lambda host: False)
    assert discovery.describe_advertised_url(ctx) is None
    ctx.public_url_hint_own = False  # 域名、端口映射前的地址：本来就不在本机网卡上，不受影响
    assert discovery.describe_advertised_url(ctx) == "http://10.0.0.5:8000"


def test_没人打开过管理界面也从各网卡通告自己的地址(app, monkeypatch) -> None:
    ctx = app.state.ctx
    ctx.public_url_hint = None
    ctx.settings.public_url = None
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.bind(("127.0.0.1", 0))
    receiver.settimeout(5)
    ctx.settings.announce_port = receiver.getsockname()[1]
    monkeypatch.setattr(lan, "routes", lambda: [lan.Route("127.0.0.1", ["127.0.0.1"])])
    try:
        ctx.settings.http_host = "0.0.0.0"
        assert announce.announce_once(ctx, ctx.announcer, None)
        payload = json.loads(receiver.recv(2048))
        assert payload["url"] == "http://127.0.0.1:8000" == ctx.announcer.last_url
        first = payload["boot_id"]
        ctx.announcer.renew()
        assert announce.announce_once(ctx, ctx.announcer, None)
        assert json.loads(receiver.recv(2048))["boot_id"] != first, "换了地址要换 boot_id，否则机器不理"
        ctx.settings.http_host = "10.0.0.5"
        assert not announce.announce_once(ctx, ctx.announcer, None), "没在听的地址不能通告"
    finally:
        receiver.close()


def test_枚举出来的都是本机局域网地址() -> None:
    for route in lan.routes():
        assert lan.is_own_address(route.address) and route.targets
    assert not lan.is_own_address("127.0.0.1") and not lan.is_own_address("oj.example.com")


def test_从每块网卡都发得出广播() -> None:
    for route in lan.routes():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind((route.address, 0))
            for target in route.targets:
                assert sock.sendto(b"syncoj-test", (target, 9)) == 11


# ---- 不带 --public-url、教师在服务端上用 localhost 打开 ----


def test_localhost打开时安装命令写局域网地址(app, admin_headers, monkeypatch) -> None:
    ctx = app.state.ctx
    ctx.settings.public_url = ctx.public_url_hint = None
    ctx.settings.http_host = "0.0.0.0"
    monkeypatch.setattr(lan, "default_address", lambda: "10.0.0.5")
    with TestClient(app, base_url="http://localhost:8000", client=("127.0.0.1", 5000)) as local:
        body = local.post("/api/v1/admin/judge-workers", json={"name": "甲"}, headers=admin_headers).json()
        assert "http://10.0.0.5:8000/judge/install.sh" in body["linux_command"]
        assert "http://10.0.0.5:8000/judge/install.ps1" in body["windows_command"]
        source = local.get("/api/v1/admin/releases/source", headers=admin_headers).json()
        assert source["public_url"] == "http://10.0.0.5:8000"
        ctx.settings.http_host = "127.0.0.1"  # 只听本机：没有别的机器连得上，不报局域网地址
        assert local.get("/api/v1/admin/releases/source", headers=admin_headers).json()["public_url"] is None


def test_别的机器打开时安装命令照旧用打开的地址(app, admin_headers) -> None:
    with TestClient(app, base_url="http://10.0.0.8:8000", client=("10.0.0.20", 5000)) as remote:
        body = remote.post("/api/v1/admin/judge-workers", json={"name": "乙"}, headers=admin_headers).json()
        assert "http://10.0.0.8:8000/judge/install.sh" in body["linux_command"]
