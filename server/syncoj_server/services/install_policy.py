"""安装策略：随包 / 随台账带下去的两条规则。

为什么要有它
------------
同一个包发给不同机器，要求可能不同 —— "这次是重装，包里那把密钥必须覆盖机器上
已经吊销的旧钥" vs "这台机器是教师手工配过的，别动它"。把答案写进包与台账，
装机与升级时就有一个**明确、可复现**的结果，而不是靠人记着在命令行上补参数。

两条策略的字段名是**冻结的接口**，机器侧（``agent/packaging/install.py``）按
同样的名字读：

``bootstrap_key_policy``
    机器上已有的注册密钥要不要被包内那把覆盖（``keep`` / ``replace``）。
``upgrade_mode``
    自更新模式（``apply`` / ``stage`` / ``off``）。

**同一份真相只能有一个出口**
----------------------------
这两条要出现在两个地方：装机台账、以及离线包根目录下的 ``install_policy.json``。
各写一遍必然漂 —— 同一个包联网装与离线装行为不同，很难查。所以这里只提供
:func:`build_install_policy` 一个出口，两处都调它；测试也会核对逐字相同。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

__all__ = [
    "BOOTSTRAP_KEY_POLICIES",
    "BOOTSTRAP_KEY_POLICY_KEEP",
    "BOOTSTRAP_KEY_POLICY_REPLACE",
    "POLICY_JSON_NAME",
    "UPGRADE_MODES",
    "UpgradePolicyError",
    "ResolvedPolicy",
    "build_install_policy",
    "resolve_policy",
]

#: 包内策略文件名（tar 根目录）。机器侧 ``POLICY_JSON_FILENAME`` 就是它 ——
#: 名字猜错的表现是"策略静默不生效"，所以两边写同一个字面量，并由测试盯住。
POLICY_JSON_NAME = "install_policy.json"

BOOTSTRAP_KEY_POLICY_KEEP = "keep"
BOOTSTRAP_KEY_POLICY_REPLACE = "replace"
BOOTSTRAP_KEY_POLICIES = (BOOTSTRAP_KEY_POLICY_KEEP, BOOTSTRAP_KEY_POLICY_REPLACE)

UPGRADE_MODES = ("apply", "stage", "off")

#: 机器侧（``agent/packaging/install.py``）对这两个的默认值，**必须一致**。
#: 不一致的表现是"服务端说 apply、机器按 off 做"。
DEFAULT_BOOTSTRAP_KEY_POLICY = BOOTSTRAP_KEY_POLICY_KEEP
DEFAULT_UPGRADE_MODE = "apply"


class UpgradePolicyError(ValueError):
    """策略不合法。``detail`` 是一句能直接显示给教师的中文。"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _default_bootstrap_key_policy(has_bundled_key: bool) -> str:
    """"教师没明确选"时的默认值 —— 唯一一处判据。

    ``build_install_policy`` 与 :func:`resolve_policy` 都走它：两处各写一遍迟早
    会在某一次改动里分叉，而分叉的那天表现是"构建时算的是 replace、事后从库里
    读回来的是 keep"。
    """
    return BOOTSTRAP_KEY_POLICY_REPLACE if has_bundled_key else DEFAULT_BOOTSTRAP_KEY_POLICY


def build_install_policy(
    *,
    bootstrap_key_policy: Optional[str],
    upgrade_mode: Optional[str],
    has_bundled_key: bool = False,
) -> Dict[str, Any]:
    """生成下发给机器的那份策略 —— **两处共用的唯一出口**。

    ``None`` 一律按默认值补，而且**默认值本身要看这一版有没有夹带密钥**：

    * 夹带了 → ``replace``（用户拍板的默认：包内那把是权威）；
    * 没夹带 → ``keep``。

    **不能只写成一个常量。** 迁移之前建的发布记录没有策略列，可它当时**确实**
    往包里塞过统一注册密钥 —— 拿一个固定的 ``keep`` 去补，就等于把那批"包里明明
    有新钥、机器上却留着旧的已吊销钥"的坑重新埋回去，而这正是这个功能要修的现场。
    判据用 ``bootstrap_key_id``（服务端自己记的"这个包有没有夹带"），不是猜。
    """
    return {
        "bootstrap_key_policy": (
            bootstrap_key_policy
            if bootstrap_key_policy
            else _default_bootstrap_key_policy(has_bundled_key)
        ),
        "upgrade_mode": upgrade_mode or DEFAULT_UPGRADE_MODE,
    }


@dataclass
class ResolvedPolicy:
    """构建请求校验之后的形态。

    ``install_policy`` 是下发给机器的完整字典（同一份真相），另外两个是入库形态：
    查询、回执、审计各自要的是不同粒度，分开存免得每次从字典里反推。
    """

    bootstrap_key_policy: str
    upgrade_mode: str
    install_policy: Dict[str, Any]


def resolve_policy(
    *,
    include_bootstrap_key: bool,
    bootstrap_key_policy: Optional[str],
    upgrade_mode: Optional[str],
) -> ResolvedPolicy:
    """校验「发布当前版本」提交的两条策略，返回可入库、可下发的那一份。

    默认值是两条规矩：

    * ``bootstrap_key_policy``：**跟着"附带密钥"走** —— 勾了就默认 ``replace``
      （包内那把是权威）。现场踩过一次：机器上躺着一把已吊销的旧钥，安装器按
      "已有一份就不动"跳过，而那把新钥因此永远用不上，机器永远注册不上。
    * ``upgrade_mode``：默认 ``apply``。

    显式给了值就听显式的。``keep`` 尤其重要：把它当成"没给"，教师就没法在勾了
    附带密钥的同时**保住**机器上那把旧钥。
    """
    if bootstrap_key_policy is None:
        # 与 build_install_policy 用**同一条**规矩（夹带了就 replace），
        # 免得"构建时算出来的"与"后来从库里读回来的"各有一套默认值。
        resolved_bootstrap = _default_bootstrap_key_policy(include_bootstrap_key)
    else:
        candidate = str(bootstrap_key_policy).strip().lower()
        if candidate not in BOOTSTRAP_KEY_POLICIES:
            raise UpgradePolicyError(
                "bootstrap_key_policy 只能是 %s 之一，实际是 %r"
                % (" / ".join(BOOTSTRAP_KEY_POLICIES), bootstrap_key_policy)
            )
        resolved_bootstrap = candidate
        if not include_bootstrap_key:
            # "不附带密钥"时写 replace 是自相矛盾的：包里压根没有那把钥。
            # 静默当成 keep 会让教师以为他的选择生效了 —— 直接拒。
            raise UpgradePolicyError(
                "没有勾选「附带统一注册密钥」时 bootstrap_key_policy 只能是 keep"
                "（包里没有那把钥匙，replace 无从谈起）"
            )

    if upgrade_mode is None:
        resolved_upgrade = DEFAULT_UPGRADE_MODE
    else:
        candidate_mode = str(upgrade_mode).strip().lower()
        if candidate_mode not in UPGRADE_MODES:
            raise UpgradePolicyError(
                "upgrade_mode 只能是 %s 之一，实际是 %r"
                % (" / ".join(UPGRADE_MODES), upgrade_mode)
            )
        resolved_upgrade = candidate_mode

    return ResolvedPolicy(
        bootstrap_key_policy=resolved_bootstrap,
        upgrade_mode=resolved_upgrade,
        install_policy=build_install_policy(
            bootstrap_key_policy=resolved_bootstrap,
            upgrade_mode=resolved_upgrade,
            has_bundled_key=include_bootstrap_key,
        ),
    )
