"""云控配置：在管理端集中设置、随心跳下发给全部机器的那几项。

存在 ``runtime_setting`` 表的一格 JSON 里，只存教师**设过**的键；没设的键机器照用自己
``agent.ini`` 里的值，清掉一项就等于"还给机器自己定"。

能云控的只有"行为"类配置。**连接与信任**类（服务端地址、证书、公钥、密钥路径、运行账号、
状态目录、安装目录）刻意不在其中：填错一次整间机房失联、再也收不到更正；公钥能远程换掉的话，
升级验签就形同虚设。
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, Mapping, Optional

from sqlalchemy.orm import Session

from ..models import RuntimeSetting

__all__ = ["KEYS", "MachineConfigError", "load", "save"]

SETTING_KEY = "machine_config"

MAX_ROOTS = 10
MAX_PATH_LENGTH = 256
MAX_NAME_LENGTH = 64

_PLACEHOLDER = re.compile(r"\{[^{}]*\}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class MachineConfigError(ValueError):
    """取值不合法。``detail`` 是一句能直接显示给教师的中文。"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _text(label: str, raw: Any, limit: int) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise MachineConfigError("%s不能为空" % label)
    text = raw.strip()
    if len(text) > limit:
        raise MachineConfigError("%s不能超过 %d 个字符" % (label, limit))
    if _CONTROL.search(text) or "\\" in text:
        raise MachineConfigError("%s里有不允许的字符：%r" % (label, text))
    return text


def _placeholders(label: str, text: str, allowed: tuple) -> None:
    rest = _PLACEHOLDER.sub("", text)
    unknown = [item for item in _PLACEHOLDER.findall(text) if item not in allowed]
    if unknown or "{" in rest or "}" in rest:
        raise MachineConfigError(
            "%s里只能用这些占位符：%s" % (label, "、".join(allowed))
        )


#: Windows 的绝对路径：``D:/`` 或 ``D:\``
_DRIVE_PATH = re.compile(r"[A-Za-z]:[/\\]")


def _path(label: str, raw: Any, starts: tuple, placeholders: tuple) -> str:
    if "/" in starts and isinstance(raw, str) and _DRIVE_PATH.match(raw.strip()):
        # Windows 考试机：代码常放在 D 盘。统一存成正斜杠，两边都认
        raw = raw.strip().replace("\\", "/")
        starts = starts + (raw[:3],)
    text = _text(label, raw, MAX_PATH_LENGTH)
    _placeholders(label, text, placeholders)
    if not any(text == start or text.startswith(start.rstrip("/") + "/") for start in starts):
        raise MachineConfigError("%s必须以 %s 开头：%s" % (label, " 或 ".join(starts), text))
    if ".." in text.split("/"):
        raise MachineConfigError("%s里不能有 ..：%s" % (label, text))
    text = text.rstrip("/")
    if not text:
        raise MachineConfigError("%s不能是根目录" % label)
    if _DRIVE_PATH.match(text + "/") and len(text) == 2:
        raise MachineConfigError("%s不能是整个盘" % label)
    return text


def _scan_roots(raw: Any) -> List[str]:
    if not isinstance(raw, (list, tuple)) or not raw:
        raise MachineConfigError("回收目录至少要有一个")
    if len(raw) > MAX_ROOTS:
        raise MachineConfigError("回收目录最多 %d 个" % MAX_ROOTS)
    roots = [
        _path("回收目录", item, ("{desktop}", "{home}", "/"),
              ("{desktop}", "{home}", "{player_no}", "{contest_slug}"))
        for item in raw
    ]
    if len(set(roots)) != len(roots):
        raise MachineConfigError("回收目录有重复")
    return roots


def _scan_prefix(raw: Any) -> str:
    text = _text("上报前缀", raw, MAX_NAME_LENGTH)
    _placeholders("上报前缀", text, ("{player_no}", "{contest_slug}"))
    if any(part in ("", ".", "..") for part in text.split("/")):
        raise MachineConfigError("上报前缀必须是相对路径：%s" % text)
    return text


def _file_name(raw: Any) -> str:
    text = _text("配对码文件名", raw, MAX_NAME_LENGTH)
    if "/" in text or text in (".", ".."):
        raise MachineConfigError("配对码文件名不能带路径：%s" % text)
    return text


def _flag(raw: Any) -> bool:
    if not isinstance(raw, bool):
        raise MachineConfigError("「配对码写到桌面」只能是开或关")
    return raw


def _choice(label: str, allowed: tuple) -> Callable[[Any], str]:
    def check(raw: Any) -> str:
        if raw not in allowed:
            raise MachineConfigError("%s只能是 %s" % (label, " / ".join(allowed)))
        return raw

    return check


#: ``键 -> 校验函数``。键名就是下发报文里的字段名，与 ``agent/syncoj_agent/cloudconfig.py``
#: 的 ``FIELDS`` 逐项对应（``test_machine_config.py`` 对账）。
KEYS: Dict[str, Callable[[Any], Any]] = {
    "scan_roots": _scan_roots,
    "scan_prefix": _scan_prefix,
    "deploy_root": lambda raw: _path(
        "下发目录", raw, ("{desktop}", "{home}"), ("{desktop}", "{home}")
    ),
    "pairing_show_on_desktop": _flag,
    "pairing_file_name": _file_name,
    "log_level": _choice("日志级别", ("DEBUG", "INFO", "WARNING", "ERROR")),
    "upgrade_mode": _choice("自动升级", ("apply", "stage", "off")),
}


def _check_prefix_conflict(values: Dict[str, Any]) -> None:
    """多个回收目录必须能靠前缀区分，否则机器算不出扫描目录、一个文件都收不上来。"""
    roots, prefix = values.get("scan_roots"), values.get("scan_prefix")
    if not roots or len(roots) < 2 or prefix is None or prefix == "none":
        return
    if prefix == "auto" and len({root.rsplit("/", 1)[-1] for root in roots}) == len(roots):
        return
    raise MachineConfigError("这个上报前缀会让多个回收目录重名，请用 none，或用 auto 且目录名各不相同")


def load(session: Session, settings: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """当前设过的键。坏掉的键当作没设，**不让心跳 500**。

    ``settings`` 是同一轮里刚取回的 ``runtime_settings.stored_values``，给了就不再查。
    """
    if settings is None:
        row = session.get(RuntimeSetting, SETTING_KEY)
        raw = row.value if row is not None else None
    else:
        raw = settings.get(SETTING_KEY)
    if raw is None:
        return {}
    try:
        stored = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(stored, dict):
        return {}
    values: Dict[str, Any] = {}
    for key, check in KEYS.items():
        if key in stored:
            try:
                values[key] = check(stored[key])
            except MachineConfigError:
                continue
    return values


def save(session: Session, values: Dict[str, Any]) -> Dict[str, Any]:
    """整份替换：值为 ``None`` 或没给的键 = 机器用自己的。返回存下来的那份。"""
    resolved = {
        key: check(values[key]) for key, check in KEYS.items() if values.get(key) is not None
    }
    _check_prefix_conflict(resolved)
    text = json.dumps(resolved, ensure_ascii=False, sort_keys=True)
    row = session.get(RuntimeSetting, SETTING_KEY)
    if row is None:
        session.add(RuntimeSetting(key=SETTING_KEY, value=text))
    elif row.value != text:
        row.value = text
    session.flush()
    return resolved
