"""安装策略：``bootstrap_key_policy`` / ``upgrade_mode``。

发布包（顶层 ``install_policy.json``）与服务端装机台账都可以带这两样 —— 键名是
**冻结的接口**。机器侧在**装机**时按它们行动：

* ``bootstrap_key_policy``：包内带了注册密钥时，机器上已有的那把要不要被覆盖
  （默认 ``replace``，**先备份旧的**）。现场就是被"旧的已吊销密钥挡住新的"坑到的。
* ``upgrade_mode``：写进 ``agent.ini`` 的自更新模式，默认 ``apply``。

**永不改**：机器上已有的 ``agent.ini``（除非 ``--force-config``）与状态、凭据文件。
"""

from __future__ import annotations

import configparser
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
AGENT_ROOT = REPO_ROOT / "agent"
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))

PORT = "0.1.0"


@pytest.fixture()
def installer(installer_module, workdir: Path):
    """造一个只为测策略而存在的 Installer（不碰 systemd、不联网）。"""

    def factory(argv=()):
        options = installer_module.build_parser().parse_args(
            ["--user", "noi", "--server", "https://10.0.0.1:8443"] + list(argv)
        )
        options.config_dir = str(workdir / "etc")
        options.state_dir = str(workdir / "state")
        options.prefix = str(workdir / "opt")
        options.unit_dir = str(workdir / "units")
        instance = installer_module.Installer(
            options, installer_module.Reporter(quiet=True)
        )
        # 模块级常量（文件名等）挂在实例上，测试里少传一个参数
        instance.agent_module = installer_module
        return instance

    return factory


def collect(instance):
    collected = []
    for kind in ("warn", "note", "action", "plan", "skip"):
        setattr(
            instance.report,
            kind,
            lambda message, k=kind: collected.append((k, message)),
        )
    return collected


def texts(collected, kind: str) -> str:
    return "\n".join(message for tag, message in collected if tag == kind)


def seed_release(instance, version: str = PORT, public_key: bool = True) -> None:
    """铺一个版本目录；``public_key=True`` 时带上发布公钥（可升级的信任锚）。"""
    release = instance.prefix / "releases" / version
    release.mkdir(parents=True, exist_ok=True)
    if public_key:
        (release / instance.agent_module.PUBLIC_KEY_FILENAME).write_text(
            '{"kty": "RSA"}\n', encoding="utf-8"
        )


def read_values(path: Path) -> dict:
    parser = configparser.ConfigParser()
    parser.optionxform = str.lower
    parser.read_string(path.read_text(encoding="utf-8"))
    return {section: dict(parser.items(section)) for section in parser.sections()}


def seed_config(instance, text: str) -> Path:
    """在配置目录里放一份"机器上已有的 agent.ini"。"""
    instance.config_dir.mkdir(parents=True, exist_ok=True)
    path = instance.config_dir / instance.agent_module.CONFIG_FILENAME
    _write_text(path, text)
    return path


def _write_text(path: Path, text: str) -> None:
    """``write_text(newline=)`` 是 3.10 才有的；目标机是 3.8（check_py38 会挡）。"""
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


OLD_CONFIG = """\
[server]
url = https://10.0.0.1:8443

[scan]
; 教师手工改过这一行
interval = 30
"""


# --------------------------------------------------------------------------- #
# 策略从哪儿来、怎么解析
# --------------------------------------------------------------------------- #


def test_包内策略文件会被读到(installer, workdir: Path) -> None:
    source = workdir / "bundle"
    source.mkdir(parents=True)
    (source / "install_policy.json").write_text(
        json.dumps(
            {
                "upgrade_mode": "stage",
                "bootstrap_key_policy": "keep",
            }
        ),
        encoding="utf-8",
    )

    policy = installer().load_install_policy(source)

    assert policy.upgrade_mode == "stage"
    assert policy.bootstrap_key_policy == "keep"
    assert policy.origin == "包内策略"


def test_台账里的策略优先于包内(installer, workdir: Path) -> None:
    """``--from-server`` 时台账是这台服务端**现在**的说法，包可能是几天前打的。"""
    source = workdir / "bundle"
    source.mkdir(parents=True)
    (source / "install_policy.json").write_text(
        json.dumps({"upgrade_mode": "off"}), encoding="utf-8"
    )
    instance = installer()
    instance.ledger = {"upgrade_mode": "apply"}

    policy = instance.load_install_policy(source)

    assert policy.upgrade_mode == "apply", "台账没有覆盖包内策略"
    assert policy.origin == "包内策略 + 服务端台账"


def test_策略名认不出来时警告并忽略(installer_module, installer) -> None:
    """策略是锦上添花的东西 —— 取值写错不能让整台机器装不上，但必须说出来。"""
    instance = installer()
    messages = collect(instance)

    policy = installer_module.parse_install_policy(
        {
            "upgrade_mode": "sometimes",
            "bootstrap_key_policy": "nope",
        },
        report=instance.report,
    )

    assert policy.upgrade_mode == ""
    assert policy.bootstrap_key_policy == ""
    warning = texts(messages, "warn")
    assert "upgrade_mode" in warning and "bootstrap_key_policy" in warning, warning


# --------------------------------------------------------------------------- #
# 1) bootstrap_key_policy
# --------------------------------------------------------------------------- #


def test_策略_keep_时不覆盖机器上那把(installer, workdir: Path, installer_module) -> None:
    """包内带密钥 + 显式 keep → 机器上那把不动（旧行为，仍然可用）。"""
    source = workdir / "bundle"
    source.mkdir(parents=True)
    (source / "bootstrap.key").write_text("BUNDLED\n", encoding="utf-8")
    (source / "install_policy.json").write_text(
        json.dumps({"bootstrap_key_policy": "keep"}), encoding="utf-8"
    )
    instance = installer()
    instance.install_policy = instance.load_install_policy(source)
    target = instance.config_dir / instance.agent_module.BOOTSTRAP_KEY_FILENAME
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("EXISTING\n", encoding="utf-8")

    instance.install_bootstrap_key(PORT, source)

    assert target.read_text(encoding="utf-8").strip() == "EXISTING"


def test_显式给密钥永远最优先(installer, workdir: Path) -> None:
    """``--bootstrap-key`` 是操作员明确说的，任何策略都不能把它压掉。"""
    source = workdir / "bundle"
    source.mkdir(parents=True)
    (source / "bootstrap.key").write_text("BUNDLED\n", encoding="utf-8")
    (source / "install_policy.json").write_text(
        json.dumps({"bootstrap_key_policy": "replace"}), encoding="utf-8"
    )
    instance = installer(["--bootstrap-key", "EXPLICIT"])
    instance.install_policy = instance.load_install_policy(source)

    assert instance.install_bootstrap_key(PORT, source) is True

    target = instance.config_dir / instance.agent_module.BOOTSTRAP_KEY_FILENAME
    assert target.read_text(encoding="utf-8").strip() == "EXPLICIT"


def test_包内不带密钥时机器上那把不动(
    installer, workdir: Path, installer_module
) -> None:
    source = workdir / "bundle"
    source.mkdir(parents=True)
    (source / "install_policy.json").write_text(
        json.dumps({"bootstrap_key_policy": "replace"}), encoding="utf-8"
    )
    instance = installer()
    instance.install_policy = instance.load_install_policy(source)
    target = instance.config_dir / instance.agent_module.BOOTSTRAP_KEY_FILENAME
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("EXISTING\n", encoding="utf-8")

    assert instance.install_bootstrap_key(PORT, source) is True

    assert target.read_text(encoding="utf-8").strip() == "EXISTING", (
        "包内没带密钥，策略不该有任何效果"
    )
    assert not list(target.parent.glob("bootstrap.key.replaced-*"))


# --------------------------------------------------------------------------- #
# 2) 已有的 agent.ini
# --------------------------------------------------------------------------- #


def policy_for(installer_module, mapping: dict):
    return installer_module.parse_install_policy(mapping)


def test_默认策略下老配置一个字节都不动(installer, installer_module) -> None:
    """**默认全部 keep** —— 教师改过的东西不许被悄悄改掉。"""
    instance = installer()
    instance.install_policy = policy_for(installer_module, {})
    path = seed_config(instance, OLD_CONFIG)
    before = path.read_bytes()

    instance.write_config(PORT)

    assert path.read_bytes() == before


def test_老包里的_config_policy_不再生效(installer, installer_module) -> None:
    """逐键更新已由云控取代（ADR-0019）；老包还带着它，不能再去改机器上的文件。"""
    instance = installer()
    seed_release(instance)
    instance.install_policy = policy_for(
        installer_module, {"config_policy": {"scan.interval": "force"}}
    )
    path = seed_config(instance, OLD_CONFIG)
    before = path.read_bytes()

    instance.write_config(PORT)

    assert path.read_bytes() == before


def test_force_config_仍然整份重建(installer, installer_module) -> None:
    """显式 ``--force-config`` 是操作员说的"覆盖它"。"""
    from syncoj_agent.config import AgentConfig

    instance = installer(["--force-config"])
    seed_release(instance)
    path = seed_config(instance, OLD_CONFIG)

    instance.write_config(PORT)

    after = path.read_text(encoding="utf-8")
    assert "教师手工改过这一行" not in after, "force-config 应当整份重建"
    assert read_values(path)["scan"]["interval"] == str(
        AgentConfig.load(None).scan_interval
    )


# --------------------------------------------------------------------------- #
# 3) upgrade_mode
# --------------------------------------------------------------------------- #


def test_默认升级模式是_apply(installer, installer_module) -> None:
    instance = installer()
    seed_release(instance)

    instance.write_config(PORT)

    assert read_values(instance.config_path)["upgrade"]["mode"] == "apply"


def test_包内策略能覆盖模板默认(installer, workdir: Path) -> None:
    source = workdir / "bundle"
    source.mkdir(parents=True)
    (source / "install_policy.json").write_text(
        json.dumps({"upgrade_mode": "stage"}), encoding="utf-8"
    )
    instance = installer()
    seed_release(instance)
    instance.install_policy = instance.load_install_policy(source)

    instance.write_config(PORT)

    assert read_values(instance.config_path)["upgrade"]["mode"] == "stage"


def test_显式_cli_优先于包内策略(installer, workdir: Path) -> None:
    source = workdir / "bundle"
    source.mkdir(parents=True)
    (source / "install_policy.json").write_text(
        json.dumps({"upgrade_mode": "apply"}), encoding="utf-8"
    )
    instance = installer(["--upgrade-mode", "off"])
    seed_release(instance)
    instance.install_policy = instance.load_install_policy(source)

    instance.write_config(PORT)

    assert read_values(instance.config_path)["upgrade"]["mode"] == "off"
    assert instance.resolve_upgrade_mode() == ("off", "--upgrade-mode")


def test_没有公钥时自动降级成_off(installer, installer_module) -> None:
    """没有信任锚就验不了签名 —— 写个升不了的模式只会让 Agent 起不来。"""
    instance = installer()
    seed_release(instance, public_key=False)
    messages = collect(instance)

    instance.write_config(PORT)

    assert read_values(instance.config_path)["upgrade"]["mode"] == "off"
    assert "没有信任锚" in texts(messages, "warn")


def test_老配置里的_mode_off_在默认策略下不会被改(installer, installer_module) -> None:
    """**这是用户特别点名的场景。**

    老机器上写死的 ``mode = off`` 属于"机器已有配置"：
    安装器不许把它悄悄改成 apply（想改用云控或 --force-config）。
    """
    instance = installer()
    seed_release(instance)
    old = "[upgrade]\nmode = off\ninstall_root = /opt/algogauge\n"
    path = seed_config(instance, old)
    # 包带了"apply"策略，但已有的配置不随包更新
    instance.install_policy = policy_for(
        installer_module, {"upgrade_mode": "apply"}
    )

    instance.write_config(PORT)

    assert read_values(path)["upgrade"]["mode"] == "off", "老配置被悄悄改了"
