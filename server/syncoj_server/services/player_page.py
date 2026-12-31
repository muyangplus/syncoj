"""考生页显示什么、能用什么（§5.6）：全站一份，管理端改完，考生下一次请求就按新的来。

关掉的内容由接口直接不返回，不是让页面藏起来 —— 考生页免登录，页面上看不见挡不住直接调接口的人。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Tuple

from sqlalchemy.orm import Session

from ..models import RuntimeSetting

__all__ = ["DEFAULT_SECTIONS", "PlayerPage", "PlayerPageError", "SECTION_LABELS", "load", "save"]

log = logging.getLogger(__name__)

SETTING_KEY = "player_page"

SECTION_LABELS: Dict[str, str] = {
    "contest": "场次与倒计时",
    "notice": "考场公告",
    "scores": "我的成绩",
    "assets": "下发文件",
    "files": "已收到的代码",
}

#: 出厂的顺序与开关。「已收到的代码」默认不显示（2026-12 用户定）
DEFAULT_SECTIONS: Tuple[Tuple[str, bool], ...] = (
    ("contest", True),
    ("notice", True),
    ("scores", True),
    ("assets", True),
    ("files", False),
)


class PlayerPageError(ValueError):
    """``detail`` 是一句能直接显示给管理员的中文。"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@dataclass(frozen=True)
class PlayerPage:
    #: 整页开着没有
    enabled: bool = True
    #: 能不能用准考证号 + 考生页密码登录（场次还要设了密码）
    login: bool = True
    #: 能不能在网页上下载下发文件
    download: bool = True
    #: 每块内容 (标识, 显示没有)，按页面上的顺序，五块齐全
    sections: Tuple[Tuple[str, bool], ...] = DEFAULT_SECTIONS

    @property
    def visible(self) -> List[str]:
        """要显示的那几块，按顺序。"""
        return [key for key, shown in self.sections if shown]

    def shows(self, key: str) -> bool:
        return key in self.visible

    @property
    def can_download(self) -> bool:
        """不显示下发文件时，凭资产 id 直接下载也一并关掉。"""
        return self.download and self.shows("assets")

    @property
    def can_check_scores(self) -> bool:
        """公布成绩后考生查不查得到：考完只能靠登录，少一样都看不到。"""
        return self.enabled and self.login and self.shows("scores")

    def as_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "login": self.login,
            "download": self.download,
            "sections": [{"key": key, "visible": shown} for key, shown in self.sections],
        }


def _flag(values: Dict[str, Any], key: str) -> bool:
    value = values.get(key, True)
    if not isinstance(value, bool):
        raise PlayerPageError("%s 只能是 true 或 false" % key)
    return value


def _parse(values: Dict[str, Any]) -> PlayerPage:
    """库里或请求里的一份 → :class:`PlayerPage`。没提到的内容块按出厂开关补在后面。

    补在后面而不是报错：以后版本多出一块时，已经存下的设置要能接着用。
    """
    sections: List[Tuple[str, bool]] = []
    seen = set()
    for item in values.get("sections", []):
        key, shown = item["key"], item["visible"]
        if key not in SECTION_LABELS:
            raise PlayerPageError("不认识的内容：%s" % key)
        if key in seen:
            raise PlayerPageError("「%s」出现了两次" % SECTION_LABELS[key])
        if not isinstance(shown, bool):
            raise PlayerPageError("visible 只能是 true 或 false")
        seen.add(key)
        sections.append((key, shown))
    sections += [(key, shown) for key, shown in DEFAULT_SECTIONS if key not in seen]
    return PlayerPage(
        enabled=_flag(values, "enabled"),
        login=_flag(values, "login"),
        download=_flag(values, "download"),
        sections=tuple(sections),
    )


def load(session: Session) -> PlayerPage:
    """当前设置。每次现读，所以改完立即生效。"""
    row = session.get(RuntimeSetting, SETTING_KEY)
    if row is None:
        return PlayerPage()
    try:
        return _parse(json.loads(row.value))
    except (ValueError, TypeError, KeyError, AttributeError):
        log.warning("库里的考生页设置读不出来，按默认显示")
        return PlayerPage()


def save(session: Session, values: Dict[str, Any]) -> PlayerPage:
    """整份替换；不合法抛 :class:`PlayerPageError`。"""
    page = _parse(values)
    text = json.dumps(page.as_dict(), ensure_ascii=False, sort_keys=True)
    row = session.get(RuntimeSetting, SETTING_KEY)
    if row is None:
        session.add(RuntimeSetting(key=SETTING_KEY, value=text))
    else:
        row.value = text
    session.flush()
    return page
