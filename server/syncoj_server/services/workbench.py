"""「用 OI 工作台出题」入口显示的启动命令。

工作台在出题人自己的电脑上运行，服务端只负责把命令显示出来：不启动、不嵌入、不分发它（见 docs/reference/integration-api.md）。
命令存在 ``runtime_setting`` 表里，工作台改了用法时在界面上改，不必等 SyncOJ 发版。
"""

from __future__ import annotations

import re

from sqlalchemy.orm import Session

from ..models import RuntimeSetting
from .access_tokens import PREFIX

__all__ = ["DEFAULT_COMMAND", "MAX_COMMAND", "WorkbenchError", "load", "save"]

SETTING_KEY = "workbench_command"
DEFAULT_COMMAND = "npx @muyangplus/oi-workbench panel"
MAX_COMMAND = 300

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class WorkbenchError(ValueError):
    """取值不合法。消息是一句能直接显示给教师的中文。"""


def load(session: Session) -> str:
    row = session.get(RuntimeSetting, SETTING_KEY)
    return row.value if row is not None and row.value else DEFAULT_COMMAND


def save(session: Session, command: str) -> str:
    """存启动命令，留空 = 恢复默认。命令会被人整行粘进终端，所以只许一行、不许带令牌。"""
    text = command.strip()
    if len(text) > MAX_COMMAND:
        raise WorkbenchError("启动命令不能超过 %d 个字符" % MAX_COMMAND)
    if _CONTROL.search(text):
        raise WorkbenchError("启动命令只能写一行")
    if PREFIX in text:
        raise WorkbenchError("启动命令里不要写令牌：会留在命令历史里")
    row = session.get(RuntimeSetting, SETTING_KEY)
    if not text or text == DEFAULT_COMMAND:
        if row is not None:
            session.delete(row)
    elif row is None:
        session.add(RuntimeSetting(key=SETTING_KEY, value=text))
    else:
        row.value = text
    session.flush()
    return text or DEFAULT_COMMAND
