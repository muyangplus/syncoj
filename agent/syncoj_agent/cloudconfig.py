"""云控配置：把服务端随心跳下发的几项配置套到运行中的 Agent 上。

* 服务端没设的键用 ``agent.ini`` 里的值；曾经设过又清掉的键同样还原成它。
* 上次收到的那份存在状态目录：重启后先按它跑。否则重启后的第一轮会按 ``agent.ini`` 的
  旧目录扫描，服务端把新目录里的文件当成"被删了"。
* **不信任服务端给的值**：逐键重新校验，不合法的那一项用本机的，其余照套。
* 连接与信任类配置（服务端地址、公钥、状态目录……）不在 :data:`FIELDS` 里，下发了也不认。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .config import (
    PREFIX_AUTO, PREFIX_NONE, AgentConfig, ConfigError, expand_placeholders, lookup_user_home,
)
from .state import atomic_write_text

__all__ = ["FIELDS", "CloudConfig"]

log = logging.getLogger("syncoj.agent")

STATE_FILENAME = "cloud_config.json"

#: 认得的键，同时就是 :class:`AgentConfig` 的属性名
FIELDS = (
    "scan_roots",
    "scan_prefix",
    "deploy_root",
    "pairing_show_on_desktop",
    "pairing_file_name",
    "log_level",
    "upgrade_mode",
)


class CloudConfig:
    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        #: ``agent.ini`` 里的值：清掉云控时还原成它
        self._base = {name: getattr(config, name) for name in FIELDS}
        self._path = config.state_dir / STATE_FILENAME

    def load_saved(self) -> List[str]:
        """启动时套用上次收到的那份；返回被拒的项。"""
        try:
            saved = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return self.apply(saved)[1] if isinstance(saved, dict) else []

    def save(self, remote: Dict[str, Any]) -> None:
        text = json.dumps(remote, ensure_ascii=False, sort_keys=True)
        try:
            if self._path.is_file() and self._path.read_text(encoding="utf-8") == text:
                return
            atomic_write_text(self._path, text)
        except (OSError, ValueError) as exc:
            log.warning("云控配置没能存下来（重启后要等第一次心跳才生效）：%s", exc)

    def resolve(self, remote: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
        """算出每个键该用的值，返回 ``(值, 被拒的项)``。不改动任何东西。"""
        values = dict(self._base)
        problems: List[str] = []
        for name in FIELDS:
            if remote.get(name) is None:
                continue
            try:
                values[name] = getattr(self, "_parse_" + name)(remote[name])
            except (ConfigError, TypeError, ValueError) as exc:
                problems.append("%s：%s" % (name, exc))
        if _prefix_conflict(values["scan_roots"], values["scan_prefix"]):
            problems.append("scan_prefix：会让多个扫描目录重名")
            values["scan_roots"] = self._base["scan_roots"]
            values["scan_prefix"] = self._base["scan_prefix"]
        return values, problems

    def apply(self, remote: Dict[str, Any]) -> Tuple[List[str], List[str]]:
        """套用，返回 ``(变了的键, 被拒的项)``。"""
        values, problems = self.resolve(remote)
        changed = [name for name in FIELDS if getattr(self.config, name) != values[name]]
        for name in changed:
            setattr(self.config, name, values[name])
        if "log_level" in changed:
            logging.getLogger("syncoj").setLevel(getattr(logging, self.config.log_level, logging.INFO))
        return changed, problems

    # ---- 逐键校验 ---- #

    def _expand(self, raw: Any) -> Path:
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
            raise ValueError("不是路径: %r" % (raw,))
        path = Path(expand_placeholders(raw.strip(), user=self.config.run_user or None))
        if not path.is_absolute() or ".." in path.parts or path == Path(path.anchor):
            raise ValueError("必须是不含 .. 的绝对路径: %s" % raw)
        return path

    def _parse_scan_roots(self, raw: Any) -> List[Path]:
        if not isinstance(raw, list) or not raw:
            raise ValueError("至少要有一个目录")
        roots = [self._expand(item) for item in raw]
        for root in roots:
            # 否则 Agent 会追着自己的日志传
            if root == self.config.state_dir or root in self.config.state_dir.parents:
                raise ValueError("状态目录不能位于扫描目录 %s 内" % root)
        return roots

    def _parse_scan_prefix(self, raw: Any) -> str:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("不能为空")
        text = raw.strip()
        if "\\" in text or any(part in ("", ".", "..") for part in text.split("/")):
            raise ValueError("必须是相对路径: %r" % text)
        return text

    def _parse_deploy_root(self, raw: Any) -> Path:
        path = self._expand(raw)
        home = lookup_user_home(self.config.run_user) or Path.home()
        desktop = Path(expand_placeholders("{desktop}", user=self.config.run_user or None))
        if not any(base == path or base in path.parents for base in (home, desktop)):
            raise ValueError("只能在运行账号的家目录里: %s" % path)
        return path

    def _parse_pairing_show_on_desktop(self, raw: Any) -> bool:
        if not isinstance(raw, bool):
            raise ValueError("只能是 true / false")
        return raw

    def _parse_pairing_file_name(self, raw: Any) -> str:
        if not isinstance(raw, str) or raw.strip() in ("", ".", "..") or set(raw) & set("/\\\x00"):
            raise ValueError("不是文件名: %r" % (raw,))
        return raw.strip()

    def _parse_log_level(self, raw: Any) -> str:
        if raw not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ValueError("不认识的级别: %r" % (raw,))
        return raw

    def _parse_upgrade_mode(self, raw: Any) -> str:
        if raw not in ("apply", "stage", "off"):
            raise ValueError("不认识的模式: %r" % (raw,))
        if raw != "off" and self.config.release_public_key is None:
            raise ValueError("本机没有发布公钥，不能设成 %s" % raw)
        return raw


def _prefix_conflict(roots: List[Path], prefix: str) -> bool:
    if len(roots) < 2 or prefix == PREFIX_NONE:
        return False
    if prefix == PREFIX_AUTO:
        return len({root.name for root in roots}) != len(roots)
    return True
