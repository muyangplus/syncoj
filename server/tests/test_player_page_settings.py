"""考生页设置（§5.6）：管理端关掉的内容，接口里就没有；顺序照管理端定的给。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from syncoj_server.models import EventLog, RuntimeSetting
from syncoj_server.services import player_page

from conftest import declared_upload
from test_player_page import (
    LOGIN_PATH,
    PLAYER_PASSWORD,
    PLAYER_PATH,
    TOKEN_HEADER,
    deploy_to,
    ensure_player_password,
    fetch,
    text_asset,
)
from test_score_publish import publication, seed

URL = "/api/v1/admin/settings/player-page"
PREVIEW = "/api/v1/player/preview"
ALL = ["contest", "notice", "scores", "assets", "files"]


def configure(client, headers, visible=None, **switches):
    """``visible`` = 要显示的几块，按顺序；其余的排在后面、不显示。"""
    body = dict(switches)
    if visible is not None:
        body["sections"] = [{"key": key, "visible": True} for key in visible] + [
            {"key": key, "visible": False} for key in ALL if key not in visible
        ]
    response = client.put(URL, json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture()
def notice(client, contest, admin_headers, player):
    """一份发给全场的公告：公告、下发清单、降级预览三处都会出现它。"""
    asset = text_asset(client, contest, admin_headers, "NOTICE.md", "带好准考证")
    response = client.post(
        "/api/v1/admin/contests/%d/deploys" % contest["id"],
        json={"asset_id": asset["id"], "target_kind": "all", "dest_dir": "", "mode": "overwrite"},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    return asset


def test_defaults_hide_received_code_only(client, contest, admin_headers, player, enrolled):
    assert declared_upload(client, enrolled, "p1/p1.cpp", b"int main(){}").status_code == 200
    settings = client.get(URL, headers=admin_headers).json()
    assert settings == {
        "enabled": True, "login": True, "download": True,
        "sections": [{"key": key, "visible": key != "files"} for key in ALL],
    }
    body = fetch(client).json()
    assert body["sections"] == ["contest", "notice", "scores", "assets"]
    assert body["files"] == [] and "p1.cpp" not in str(body)

    configure(client, admin_headers, ALL)
    assert [item["path"] for item in fetch(client).json()["files"]] == ["p1/p1.cpp"]


def test_order_and_hidden_sections_reach_the_page(client, contest, admin_headers, player, notice):
    configure(client, admin_headers, ["assets", "notice", "contest"])
    body = fetch(client).json()
    assert body["sections"] == ["assets", "notice", "contest"]
    assert body["notice"]["content"] == "带好准考证" and len(body["assets"]) == 1

    configure(client, admin_headers, ["scores"])
    body = fetch(client).json()
    assert body["sections"] == ["scores"]
    assert (body["notice"], body["assets"], body["player"]) == (None, [], None)
    assert body["contest"]["slug"] == contest["slug"]
    assert (body["contest"]["starts_at"], body["contest"]["ends_at"]) == (None, None)

    preview = client.get(PREVIEW).json()
    assert preview["sections"] == ["scores"]
    assert preview["contests"][0]["notice"] is None, "降级预览同样不给"


def test_download_switch_blocks_direct_requests(client, contest, admin_headers, player, notice):
    ensure_player_password(client, contest["slug"])
    login = client.post(LOGIN_PATH, json={
        "contest": contest["slug"], "player_no": "S001", "password": PLAYER_PASSWORD,
    }).json()
    me = {TOKEN_HEADER: login["token"]}
    url = "/api/v1/player/assets/%d" % notice["id"]
    assert client.get(url, headers=me).status_code == 200

    configure(client, admin_headers, download=False)
    body = client.get(PLAYER_PATH, headers=me).json()
    assert body["download_enabled"] is False and len(body["assets"]) == 1, "清单照样显示"
    assert client.get(url, headers=me).status_code == 403

    # 不显示清单时，知道资产 id 也下不了
    configure(client, admin_headers, ["contest"], download=True)
    assert client.get(url, headers=me).status_code == 403


def test_turning_login_off_also_ends_existing_sessions(client, contest, admin_headers, player):
    ensure_player_password(client, contest["slug"])
    credentials = {"contest": contest["slug"], "player_no": "S001", "password": PLAYER_PASSWORD}
    me = {TOKEN_HEADER: client.post(LOGIN_PATH, json=credentials).json()["token"]}

    configure(client, admin_headers, login=False)
    refused = client.post(LOGIN_PATH, json=credentials)
    assert (refused.status_code, refused.json()["code"]) == (409, "player_login_disabled")
    assert client.get(PLAYER_PATH, headers=me).json()["code"] == "player_token_invalid"
    assert client.get(PREVIEW).json()["contests"][0]["login_enabled"] is False

    configure(client, admin_headers, login=True)
    assert client.get(PLAYER_PATH, headers=me).status_code == 200


def test_closing_the_page_closes_every_player_endpoint(client, contest, admin_headers, player, notice):
    configure(client, admin_headers, enabled=False)
    answers = [
        client.get(PLAYER_PATH),
        client.get(PREVIEW),
        client.get("/api/v1/player/assets/%d" % notice["id"]),
        client.post(LOGIN_PATH, json={"contest": contest["slug"], "player_no": "S001", "password": "x"}),
    ]
    assert [(r.status_code, r.json()["code"]) for r in answers] == [(403, "player_page_closed")] * 4


def test_published_scores_warn_when_the_page_hides_them(app, client, admin_headers, contest):
    seed(app, client, admin_headers, contest)
    slug, url = contest["slug"], publication(contest)
    client.patch("/api/v1/admin/contests/%d" % contest["id"],
                 json={"status": "closed", "player_password": PLAYER_PASSWORD}, headers=admin_headers)
    assert client.put(url, headers=admin_headers).json()["player_page_hidden"] is False
    assert [row["slug"] for row in client.get(PREVIEW).json()["contests"]] == [slug]
    assert fetch(client).json()["scores"] is not None

    configure(client, admin_headers, ["contest"])
    assert client.get(url, headers=admin_headers).json()["player_page_hidden"] is True
    assert client.get(PREVIEW).json()["contests"] == [], "查不了成绩就不列"
    assert fetch(client).json()["scores"] is None


def test_bad_settings_are_refused_and_changes_are_audited(client, admin_headers):
    twice = [{"key": "files", "visible": True}] * 2
    response = client.put(URL, json={"sections": twice}, headers=admin_headers)
    assert response.status_code == 400 and "已收到的代码" in response.json()["detail"]
    unknown = client.put(URL, json={"sections": [{"key": "rank", "visible": True}]}, headers=admin_headers)
    assert unknown.status_code in (400, 422)
    assert client.put(URL, json={}).status_code == 401

    configure(client, admin_headers, ["files", "contest", "notice", "scores", "assets"], login=False)
    configure(client, admin_headers, ["files", "contest", "notice", "scores", "assets"], login=False)
    with client.app.state.ctx.db.session() as session:
        messages = session.execute(
            select(EventLog.message).where(EventLog.category == "player_page")
        ).scalars().all()
    assert len(messages) == 1, "没改动不记"
    assert "准考证号登录：关" in messages[0] and "已收到的代码：显示" in messages[0] and "顺序：" in messages[0]


@pytest.mark.parametrize("value", ["{坏", "[]", '{"enabled": 1}', '{"sections": [{"key": "files"}]}'])
def test_broken_row_falls_back_to_defaults(client, value):
    with client.app.state.ctx.db.session() as session:
        session.merge(RuntimeSetting(key=player_page.SETTING_KEY, value=value))
        session.flush()
        assert player_page.load(session) == player_page.PlayerPage()


def test_missing_sections_are_appended_with_their_defaults():
    """以后多出一块内容时，旧设置照用，新的一块排在最后。"""
    page = player_page._parse({"sections": [{"key": "assets", "visible": False}]})
    assert page.sections[0] == ("assets", False)
    assert dict(page.sections)["files"] is False and len(page.sections) == len(ALL)
