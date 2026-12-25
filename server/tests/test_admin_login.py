"""管理端登录：加密后的口令、记住的设备、服务端电脑上免密登录、改密码（§6.3）。"""

from __future__ import annotations

import json
import secrets
from datetime import timedelta

import pytest
from sqlalchemy import select

from syncoj_server import cli
from syncoj_server.models import Admin, AdminDevice, AdminSession, EventLog, LoginTicket, utcnow
from syncoj_server.security import hash_token
from syncoj_server.services.login_seal import seal

API = "/api/v1/admin"
PASSWORD = "admin-password"


@pytest.fixture()
def admin(app, admin_headers):
    """建好的管理员（``admin_headers`` 顺带建了一个口令登录的会话）。"""
    from syncoj_server.security import hash_password

    app.state.ctx.whoami_limiter.limit = 0  # 一个用例里连发好几次；限速单独测

    with app.state.ctx.db.session() as session:
        row = session.execute(select(Admin)).scalar_one()
        row.password_hash = hash_password(PASSWORD)
        return row.username


def post_sealed(client, path, payload, headers=None):
    offer = client.get(API + "/login/key").json()
    return client.post(API + path, json=seal(offer, payload), headers=headers or {})


def login(client, admin, **extra):
    return post_sealed(client, "/login/sealed", dict(username=admin, password=PASSWORD, **extra))


def bearer(response):
    assert response.status_code == 200, response.text
    return {"Authorization": "Bearer " + response.json()["token"]}


def remember(client, admin):
    token = secrets.token_urlsafe(32)
    return token, bearer(login(client, admin, remember_token=token))


def add_ticket(app, seconds=300, active=True) -> str:
    raw = secrets.token_urlsafe(32)
    with app.state.ctx.db.session() as session:
        row = session.execute(select(Admin)).scalar_one()
        row.is_active = active
        session.add(LoginTicket(
            admin_id=row.id, token_hash=hash_token(raw), expires_at=utcnow() + timedelta(seconds=seconds)))
    return raw


def test_加密登录_口令不出现在请求里(client, admin) -> None:
    offer = client.get(API + "/login/key").json()
    body = seal(offer, {"username": admin, "password": PASSWORD})
    sent = json.dumps(body)
    assert PASSWORD not in sent and PASSWORD.encode().hex() not in sent
    headers = bearer(client.post(API + "/login/sealed", json=body))
    assert client.get(API + "/me", headers=headers).json()["username"] == admin


def test_录下来的登录请求重放没用(client, admin) -> None:
    offer = client.get(API + "/login/key").json()
    body = seal(offer, {"username": admin, "password": PASSWORD})
    assert client.post(API + "/login/sealed", json=body).status_code == 200
    assert client.post(API + "/login/sealed", json=body).status_code == 400


def test_口令错与账号不存在_回一样的错(client, admin) -> None:
    wrong = post_sealed(client, "/login/sealed", {"username": admin, "password": "nope"})
    missing = post_sealed(client, "/login/sealed", {"username": "ghost", "password": "nope"})
    empty = post_sealed(client, "/login/sealed", {})
    assert [r.status_code for r in (wrong, missing, empty)] == [401] * 3
    assert wrong.json() == missing.json() == empty.json()
    assert wrong.json()["code"] == "bad_credentials"


def test_加密登录也限速(client, app, admin) -> None:
    app.state.ctx.login_limiter.reset()
    app.state.ctx.login_limiter.limit = 2
    codes = [post_sealed(client, "/login/sealed", {"username": admin, "password": "x"}).status_code
             for _ in range(3)]
    assert codes == [401, 401, 429]


def test_解密按来源限速(client, app, admin) -> None:
    app.state.ctx.whoami_limiter.limit = 2
    codes = [post_sealed(client, "/login/sealed", {"device_token": "x"}).status_code for _ in range(3)]
    assert codes == [401, 401, 429]


def test_字段不合规时_错误里不带口令(client, admin) -> None:
    response = post_sealed(client, "/login/sealed", {"username": admin, "password": "s3cret" * 60})
    assert response.status_code == 422
    assert "s3cret" not in response.text


def test_密钥换过之后让前端重取(client, app, admin) -> None:
    from syncoj_server.services.login_seal import LoginSealer

    offer = client.get(API + "/login/key").json()
    app.state.ctx.login_sealer = LoginSealer()  # 相当于服务端重启
    response = client.post(API + "/login/sealed", json=seal(offer, {"username": admin, "password": PASSWORD}))
    assert (response.status_code, response.json()["code"]) == (409, "login_key_expired")


def test_记住的设备_不用密码再登录_库里只有哈希(client, app, admin) -> None:
    token, _ = remember(client, admin)
    headers = bearer(post_sealed(client, "/login/sealed", {"device_token": token}))
    items = client.get(API + "/devices", headers=headers).json()["items"]
    assert [item["current"] for item in items] == [True]
    with app.state.ctx.db.session() as session:
        assert session.execute(select(AdminDevice.token_hash)).scalar_one() == hash_token(token)


def test_不勾记住就不留设备(client, admin) -> None:
    headers = bearer(login(client, admin))
    assert client.get(API + "/devices", headers=headers).json()["items"] == []


@pytest.mark.parametrize("change", ["expired", "disabled"])
def test_设备过期或账号停用后要重新登录(client, app, admin, change) -> None:
    token, _ = remember(client, admin)
    with app.state.ctx.db.session() as session:
        if change == "expired":
            session.execute(select(AdminDevice)).scalar_one().expires_at = utcnow() - timedelta(seconds=1)
        else:
            session.execute(select(Admin)).scalar_one().is_active = False
    response = post_sealed(client, "/login/sealed", {"device_token": token})
    assert (response.status_code, response.json()["code"]) == (401, "device_login_expired")


def test_移除设备_它立即退出且不能再登录(client, admin, admin_headers) -> None:
    token, headers = remember(client, admin)
    device = client.get(API + "/devices", headers=admin_headers).json()["items"][0]
    assert client.delete("%s/devices/%d" % (API, device["id"]), headers=admin_headers).status_code == 200
    assert client.get(API + "/me", headers=headers).status_code == 401
    assert post_sealed(client, "/login/sealed", {"device_token": token}).status_code == 401
    assert client.get(API + "/me", headers=admin_headers).status_code == 200


def test_主动退出后这台设备不再自动登录(client, admin) -> None:
    token, headers = remember(client, admin)
    renewed = bearer(post_sealed(client, "/login/sealed", {"device_token": token}))
    client.post(API + "/logout", headers=headers)
    assert client.get(API + "/me", headers=renewed).status_code == 401
    assert post_sealed(client, "/login/sealed", {"device_token": token}).status_code == 401


def test_本机链接只能用一次_记审计(client, app, admin) -> None:
    raw = add_ticket(app)
    headers = bearer(post_sealed(client, "/login/sealed", {"ticket": raw}))
    assert client.get(API + "/me", headers=headers).status_code == 200
    again = post_sealed(client, "/login/sealed", {"ticket": raw})
    assert (again.status_code, again.json()["code"]) == (401, "login_ticket_invalid")
    with app.state.ctx.db.session() as session:
        assert session.execute(
            select(EventLog).where(EventLog.category == "admin_login_local")).scalar_one()


@pytest.mark.parametrize("kwargs", [{"seconds": -1}, {"active": False}])
def test_本机链接过期或账号停用时不认(client, app, admin, kwargs) -> None:
    raw = add_ticket(app, **kwargs)
    assert post_sealed(client, "/login/sealed", {"ticket": raw}).status_code == 401


def test_改密码要当前密码_本机登录进来的不用(client, app, admin) -> None:
    headers = bearer(login(client, admin))
    assert client.get(API + "/me", headers=headers).json()["needs_current_password"] is True
    refused = post_sealed(client, "/password", {"new_password": "brand-new-1"}, headers)
    assert (refused.status_code, refused.json()["code"]) == (400, "current_password_wrong")
    assert post_sealed(client, "/password", {
        "new_password": "brand-new-1", "current_password": PASSWORD}, headers).status_code == 200

    local = bearer(post_sealed(client, "/login/sealed", {"ticket": add_ticket(app)}))
    assert client.get(API + "/me", headers=local).json()["needs_current_password"] is False
    assert post_sealed(client, "/password", {"new_password": "brand-new-2"}, local).status_code == 200
    assert post_sealed(client, "/login/sealed", {
        "username": admin, "password": "brand-new-2"}).status_code == 200


def test_改密码要登录_新密码至少八位(client, admin, admin_headers) -> None:
    assert post_sealed(client, "/password", {"new_password": "brand-new-1"}).status_code == 401
    assert post_sealed(client, "/password", {
        "new_password": "short", "current_password": PASSWORD}, admin_headers).status_code == 422


@pytest.mark.parametrize("sign_out", [True, False])
def test_改密码时退出其他设备(client, admin, admin_headers, sign_out) -> None:
    token, other = remember(client, admin)
    mine_token, mine = remember(client, admin)
    assert post_sealed(client, "/password", {
        "new_password": "brand-new-1", "current_password": PASSWORD, "sign_out_others": sign_out,
    }, mine).status_code == 200
    expected = 401 if sign_out else 200
    assert client.get(API + "/me", headers=mine).status_code == 200
    assert client.get(API + "/me", headers=other).status_code == expected
    assert client.get(API + "/me", headers=admin_headers).status_code == expected
    assert post_sealed(client, "/login/sealed", {"device_token": token}).status_code == expected
    assert post_sealed(client, "/login/sealed", {"device_token": mine_token}).status_code == 200


def test_访问令牌碰不到设备与密码(client, admin_headers) -> None:
    created = client.post(API + "/access-tokens", headers=admin_headers,
                          json={"name": "工作台", "contest_ids": None, "expires_days": 1}).json()
    headers = {"Authorization": "Bearer " + created["token"]}
    assert client.get(API + "/devices", headers=headers).status_code == 403
    assert post_sealed(client, "/password", {"new_password": "brand-new-1"}, headers).status_code == 403


def test_明文登录接口照常可用(client, app, admin) -> None:
    response = client.post(API + "/login", json={"username": admin, "password": PASSWORD})
    assert client.get(API + "/me", headers=bearer(response)).status_code == 200
    with app.state.ctx.db.session() as session:
        assert session.execute(select(AdminSession.via)).scalars().all()[-1] == "password"


def test_命令行生成的链接能登录(client, app, admin, settings, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "_server_running", lambda url: True)
    args = ["--data-root", str(settings.data_root), "login", "--user", admin,
            "--no-browser", "--url", "http://10.0.0.5:8000/"]
    assert cli.main(args) == 0
    link = next(line.strip() for line in capsys.readouterr().out.splitlines() if "#ticket=" in line)
    assert link.startswith("http://10.0.0.5:8000/login#ticket=")
    assert post_sealed(client, "/login/sealed", {"ticket": link.split("#ticket=")[1]}).status_code == 200


def test_命令行_服务端没起或账号不对时说清楚(app, admin, settings, monkeypatch, capsys) -> None:
    base = ["--data-root", str(settings.data_root), "login", "--no-browser"]
    monkeypatch.setattr(cli, "_server_running", lambda url: False)
    assert cli.main(base) == 1
    assert "没有运行中的服务端" in capsys.readouterr().err
    monkeypatch.setattr(cli, "_server_running", lambda url: True)
    assert cli.main(base + ["--user", "ghost"]) == 1
    with app.state.ctx.db.session() as session:
        assert session.execute(select(LoginTicket)).first() is None
