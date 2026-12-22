"""云控配置在机器这一侧：套用、还原、重启后先按上次的跑、不合法的那项用本机的。"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from syncoj_agent.cloudconfig import CloudConfig
from syncoj_agent.config import AgentConfig
from syncoj_agent.main import Agent


@pytest.fixture()
def config(tmp_path: Path, monkeypatch) -> AgentConfig:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    return AgentConfig(
        server_url="http://127.0.0.1:9",
        state_dir=tmp_path / "state",
        deploy_root=tmp_path / "desk",
        scan_roots=[tmp_path / "old"],
    )


def test_套用后清掉就还原成本机的(config: AgentConfig, tmp_path: Path) -> None:
    cloud = CloudConfig(config)
    changed, problems = cloud.apply({"scan_roots": ["{home}/new"], "deploy_root": "{home}/题目"})
    assert (sorted(changed), problems) == (["deploy_root", "scan_roots"], [])
    assert config.scan_roots == [tmp_path / "new"] and config.deploy_root == tmp_path / "题目"

    assert cloud.apply({"deploy_root": "{home}/题目"})[0] == ["scan_roots"]
    assert config.scan_roots == [tmp_path / "old"]


def test_不合法的那项用本机的_其余照套(config: AgentConfig, tmp_path: Path) -> None:
    changed, problems = CloudConfig(config).apply({
        "scan_roots": ["{home}"],                 # 状态目录在它下面
        "deploy_root": "/etc",                    # 不在家目录里
        "pairing_file_name": "../x",
        "upgrade_mode": "stage",                  # 没有公钥
        "log_level": "WARNING",
        "server_url": "http://evil",              # 不在可云控的清单里
        "release_public_key": "/tmp/evil.json",
    })
    assert changed == ["log_level"] and len(problems) == 4, problems
    assert config.server_url == "http://127.0.0.1:9" and config.release_public_key is None
    logging.getLogger("syncoj").setLevel(logging.NOTSET)


def test_前缀会让目录重名时_目录与前缀都用本机的(config: AgentConfig, tmp_path: Path) -> None:
    config.scan_roots = [tmp_path / "a", tmp_path / "b"]
    changed, problems = CloudConfig(config).apply({"scan_prefix": "code"})
    assert changed == [] and problems


def test_心跳改了目录就重算扫描根_重启后先按上次的跑(config: AgentConfig, tmp_path: Path) -> None:
    agent = Agent(config)
    agent._ensure_roots("S001", "c1")
    remote = {"machine": {"scan_roots": ["{home}/{player_no}"]}}
    assert agent._apply_cloud_config(remote) is True
    assert agent._apply_cloud_config(remote) is False, "没变就不该每轮重来"
    agent._ensure_roots("S001", "c1")
    assert [root for _name, root in agent._roots] == [tmp_path / "S001"]
    assert [event["category"] for event in agent._pending_events] == ["cloud_config_applied"]

    config.scan_roots = [tmp_path / "old"]  # 重启：重新从 agent.ini 读出来的
    assert Agent(config).config.scan_roots == [tmp_path / "{player_no}"]


def test_旧服务端不发这一段就维持现状(config: AgentConfig) -> None:
    agent = Agent(config)
    agent._apply_cloud_config({"machine": {"log_level": "ERROR"}})
    assert agent._apply_cloud_config({}) is False
    assert config.log_level == "ERROR"
    logging.getLogger("syncoj").setLevel(logging.NOTSET)


def test_提示文件跟着换位置(config: AgentConfig, tmp_path: Path) -> None:
    config.deploy_root.mkdir()
    agent = Agent(config)
    agent._show_pair_code("123456")
    assert (tmp_path / "desk" / "配对码.txt").is_file()
    agent._apply_cloud_config({"machine": {"pairing_file_name": "座位码.txt"}})
    assert not (tmp_path / "desk" / "配对码.txt").exists()
    agent._show_pair_code("123456")
    assert (tmp_path / "desk" / "座位码.txt").is_file()
