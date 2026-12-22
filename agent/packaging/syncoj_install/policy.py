"""随包的安装策略 ``install_policy.json``。"""

from __future__ import annotations

from typing import Dict, Optional

from .constants import (
    BOOTSTRAP_KEY_POLICY_KEEP, BOOTSTRAP_KEY_POLICY_REPLACE, CONFIG_POLICY_KEEP,
    CONFIG_POLICY_VALUES, DEFAULT_BOOTSTRAP_KEY_POLICY_WITH_BUNDLE, DEFAULT_UPGRADE_MODE,
    POLICY_KEY_BOOTSTRAP_KEY, POLICY_KEY_CONFIG, POLICY_KEY_UPGRADE_MODE, UPGRADE_MODES,
)


class InstallPolicy:
    """发布包 / 装机台账带下来的安装策略（见上面那一组常量的说明）。

    空串表示"这一项没指定"，由调用方按各自的默认值补上 —— 这样"包没说话"和
    "包明确说 off"是两个不同的东西，而它们的行为确实不同。

    刻意**不用 dataclass**：安装器是一个会被"按路径 import"（``spec_from_file_location``）
    的单文件，而 dataclass 在处理字符串注解时会去 ``sys.modules`` 里找所属模块 ——
    模块没登记进 ``sys.modules`` 时它会直接崩。一个只装三个值的类不值得冒这个险。
    """

    def __init__(
        self,
        bootstrap_key_policy: str = "",
        config_policy: Optional[Dict[str, str]] = None,
        upgrade_mode: str = "",
        origin: str = "",
    ) -> None:
        #: keep / replace；"" = 没指定 → 包内带密钥时默认 replace
        self.bootstrap_key_policy = bootstrap_key_policy
        #: "section.key" -> keep / default / force；没提到的键按 keep
        self.config_policy: Dict[str, str] = dict(config_policy or {})
        #: apply / stage / off；"" = 没指定 → 默认 apply
        self.upgrade_mode = upgrade_mode
        #: 策略从哪儿来的（回执里要写清，否则现场问"这行为是谁定的"没法回答）
        self.origin = origin

    def key_policy_with_bundle(self, has_bundled: bool) -> str:
        """包内**有**密钥时实际用哪条；没有密钥时这个策略无意义。"""
        if not has_bundled:
            return BOOTSTRAP_KEY_POLICY_KEEP
        return self.bootstrap_key_policy or DEFAULT_BOOTSTRAP_KEY_POLICY_WITH_BUNDLE

    def effective_upgrade_mode(self) -> str:
        return self.upgrade_mode or DEFAULT_UPGRADE_MODE

    def config_action(self, section: str, key: str) -> str:
        """某个键该按哪一档处理（没提到就是 keep）。"""
        return self.config_policy.get(
            "%s.%s" % (section.lower(), key.lower()), CONFIG_POLICY_KEEP
        )

    def describe(self) -> str:
        parts = []
        if self.bootstrap_key_policy:
            parts.append("%s=%s" % (POLICY_KEY_BOOTSTRAP_KEY, self.bootstrap_key_policy))
        if self.upgrade_mode:
            parts.append("%s=%s" % (POLICY_KEY_UPGRADE_MODE, self.upgrade_mode))
        if self.config_policy:
            parts.append(
                "%s={%s}"
                % (
                    POLICY_KEY_CONFIG,
                    ", ".join(
                        "%s=%s" % (k, v) for k, v in sorted(self.config_policy.items())
                    ),
                )
            )
        return "；".join(parts) if parts else "（包与台账都没带策略）"


def parse_install_policy(
    mapping: object, report=None, origin: str = ""
) -> InstallPolicy:
    """把一份映射（包内 JSON / 台账）解析成 :class:`InstallPolicy`。

    取值不认识时**不拦**：策略是"锦上添花"的东西，为它让整台机器装不上不值得。
    但要说出来 —— 静默忽略一条写错的策略，表现就是"我明明写了 replace 却没生效"。
    """
    policy = InstallPolicy(origin=origin)
    if not isinstance(mapping, dict):
        return policy

    def warn(message: str) -> None:
        if report is not None:
            report.warn(message)

    raw_key_policy = mapping.get(POLICY_KEY_BOOTSTRAP_KEY)
    if isinstance(raw_key_policy, str) and raw_key_policy.strip():
        value = raw_key_policy.strip().lower()
        if value in (BOOTSTRAP_KEY_POLICY_KEEP, BOOTSTRAP_KEY_POLICY_REPLACE):
            policy.bootstrap_key_policy = value
        else:
            warn("安装策略里的 %s 不认识：%r（按默认处理）" % (POLICY_KEY_BOOTSTRAP_KEY, raw_key_policy))

    raw_upgrade = mapping.get(POLICY_KEY_UPGRADE_MODE)
    if isinstance(raw_upgrade, str) and raw_upgrade.strip():
        value = raw_upgrade.strip().lower()
        if value in UPGRADE_MODES:
            policy.upgrade_mode = value
        else:
            warn("安装策略里的 %s 不认识：%r（按默认处理）" % (POLICY_KEY_UPGRADE_MODE, raw_upgrade))

    raw_config = mapping.get(POLICY_KEY_CONFIG)
    if isinstance(raw_config, dict):
        for key, value in raw_config.items():
            if not isinstance(value, str):
                warn("安装策略里的 %s[%r] 不是字符串，忽略" % (POLICY_KEY_CONFIG, key))
                continue
            action = value.strip().lower()
            if action not in CONFIG_POLICY_VALUES:
                warn(
                    "安装策略里的 %s[%r] 不认识：%r（该键按 keep 处理）"
                    % (POLICY_KEY_CONFIG, key, value)
                )
                continue
            text = str(key).strip().lower()
            if "." not in text:
                warn(
                    "安装策略里的 %s 键必须是 section.key 形式：%r（已忽略）"
                    % (POLICY_KEY_CONFIG, key)
                )
                continue
            policy.config_policy[text] = action
    elif raw_config is not None:
        warn("安装策略里的 %s 不是对象，忽略" % POLICY_KEY_CONFIG)

    return policy
