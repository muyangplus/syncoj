"""云控配置：管理端存一份，随心跳发给全部机器；机器那边逐键重新校验后套用。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from syncoj_server.models import EventLog, RuntimeSetting
from syncoj_server.services import machine_config, tick

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent"))

from syncoj_agent import cloudconfig  # noqa: E402
from syncoj_agent.config import AgentConfig  # noqa: E402

URL = "/api/v1/admin/settings/machine"

FULL = {
    "scan_roots": ["{desktop}/{player_no}", "/data/{contest_slug}"],
    "scan_prefix": "none",
    "deploy_root": "{desktop}/题目",
    "pairing_show_on_desktop": False,
    "pairing_file_name": "座位配对码.txt",
    "log_level": "DEBUG",
    "upgrade_mode": "stage",
}


def test_要管理员(client: TestClient) -> None:
    assert client.get(URL).status_code == 401
    assert client.put(URL, json={}).status_code == 401


def test_默认全空_机器用自己的(app, client: TestClient, admin_headers: dict) -> None:
    assert set(client.get(URL, headers=admin_headers).json().values()) == {None}
    assert tick.agent_config(app.state.ctx)["machine"] == {}


def test_保存后下一次心跳就带上_清掉就不再带(app, client: TestClient, admin_headers: dict) -> None:
    response = client.put(URL, json=FULL, headers=admin_headers)
    assert response.status_code == 200, response.text
    assert response.json() == FULL
    assert client.get(URL, headers=admin_headers).json() == FULL
    assert tick.agent_config(app.state.ctx)["machine"] == FULL

    # 整份替换：只留一项，其余还给机器自己
    client.put(URL, json={"log_level": "INFO"}, headers=admin_headers)
    assert tick.agent_config(app.state.ctx)["machine"] == {"log_level": "INFO"}


@pytest.mark.parametrize("bad", [
    {"scan_roots": []},
    {"scan_roots": ["相对/路径"]},
    {"scan_roots": ["{desktop}/../../etc"]},
    {"scan_roots": ["/"]},
    {"scan_roots": ["{desktop}/{unknown}"]},
    {"scan_roots": ["{desktop}/a", "{desktop}/a/"]},
    {"scan_roots": ["/a/x", "/b/x"], "scan_prefix": "auto"},
    {"scan_prefix": "../x"},
    {"scan_roots": ["D:/"]},
    {"scan_roots": ["D:\\..\\x"]},
    {"deploy_root": "D:/考试"},
    {"deploy_root": "/etc"},
    {"deploy_root": "{desktop}/{player_no}"},
    {"pairing_file_name": "a/b.txt"},
])
def test_不合法的值被拒_原值不动(client: TestClient, admin_headers: dict, bad: dict) -> None:
    client.put(URL, json={"log_level": "DEBUG"}, headers=admin_headers)
    response = client.put(URL, json=bad, headers=admin_headers)
    assert response.status_code == 400, response.text
    assert client.get(URL, headers=admin_headers).json()["log_level"] == "DEBUG"


def test_回收目录可以在别的盘_统一存成正斜杠(client: TestClient, admin_headers: dict) -> None:
    response = client.put(URL, json={"scan_roots": ["D:\\{player_no}"]}, headers=admin_headers)
    assert response.status_code == 200, response.text
    assert response.json()["scan_roots"] == ["D:/{player_no}"]


def test_改动记审计_没变不记(app, client: TestClient, admin_headers: dict) -> None:
    for _ in range(2):
        client.put(URL, json={"upgrade_mode": "off"}, headers=admin_headers)
    with app.state.ctx.db.session() as session:
        rows = session.execute(
            select(EventLog).where(EventLog.category == "machine_config")
        ).scalars().all()
        assert [row.message.split("：", 1)[1] for row in rows] == ['upgrade_mode：（机器自己的） → "off"']


def test_库里那格坏了不影响心跳(app) -> None:
    ctx = app.state.ctx
    with ctx.db.session() as session:
        session.add(RuntimeSetting(key=machine_config.SETTING_KEY, value='{"log_level": 3, "scan_prefix": "none"}'))
    assert tick.agent_config(ctx)["machine"] == {"scan_prefix": "none"}


def test_两端认得的键一致_服务端放行的值机器也接受(tmp_path: Path) -> None:
    assert set(cloudconfig.FIELDS) == set(machine_config.KEYS)
    config = AgentConfig(state_dir=tmp_path / "state", release_public_key=tmp_path / "key")
    _values, problems = cloudconfig.CloudConfig(config).resolve(FULL)
    assert problems == []
