"""「复制诊断信息」（§7.6）：报问题时贴给别人看的一段纯文本。

它会被贴进公开的 issue，所以**只有版本、环境、设置与计数**：不含选手、场次与机器的名字，
不含地址、路径与密钥。审计消息里这些都可能出现，因此最近的错误只给时间与类别。
"""

from __future__ import annotations

import platform
import sqlite3
from typing import Any, Dict, List, Tuple

from sqlalchemy import func, select, text

from .. import __version__
from ..models import Agent, Contest, EventLog, JudgeTask, Player, iso_utc, utcnow
from . import self_update

__all__ = ["support_info"]

RECENT_ERRORS = 10


def _counts(rows: Any) -> str:
    return "、".join("%s %d" % (name or "未知", count) for name, count in rows) or "无"


def support_info(ctx) -> str:
    updater = ctx.updater
    with ctx.db.session() as session:
        settings: Dict[str, Any] = self_update.load_settings(session)
        schema = session.execute(text("PRAGMA user_version")).scalar()
        contests = session.execute(
            select(Contest.status, func.count()).group_by(Contest.status).order_by(Contest.status)
        ).all()
        players = session.execute(select(func.count(Player.id))).scalar()
        agents = session.execute(
            select(Agent.agent_version, func.count()).group_by(Agent.agent_version).order_by(Agent.agent_version)
        ).all()
        tasks = session.execute(
            select(JudgeTask.status, func.count()).group_by(JudgeTask.status).order_by(JudgeTask.status)
        ).all()
        errors = session.execute(
            select(EventLog.ts, EventLog.category)
            .where(EventLog.level == "error").order_by(EventLog.id.desc()).limit(RECENT_ERRORS)
        ).all()

    last = updater.last_result()
    blocker = updater.install_blocker(ctx)
    lines: List[Tuple[str, str]] = [
        ("SyncOJ", __version__),
        ("时间", iso_utc(utcnow()) or ""),
        ("系统", "%s %s %s" % (platform.system(), platform.release(), platform.machine())),
        ("Python", platform.python_version()),
        ("SQLite", "%s，库版本 %s" % (sqlite3.sqlite_version, schema)),
        ("更新", "%s，%s，来源 %s，代理 %s" % (
            settings["mode"], settings["channel"],
            "官方" if settings["source"].lower() == self_update.OFFICIAL_SOURCE else "自定义",
            settings["proxy_mode"],
        )),
        ("自动安装", "可用" if blocker is None else "不可用"),
        ("上次检查", "%s%s" % (
            iso_utc(updater.checked_at) if updater.checked_at else "从未", "（失败）" if updater.error else "",
        )),
        ("上次更新", "无" if last is None else "%s → %s %s" % (
            last.get("previous"), last.get("version"), "成功" if last.get("ok") else "失败，已换回",
        )),
        ("场次", _counts(contests)),
        ("选手", str(players)),
        ("机器", "%s；在线 %d" % (
            _counts(agents), sum(1 for runtime in ctx.registry.all() if runtime.online),
        )),
        ("评测任务", _counts(tasks)),
        ("本机评测机", "运行中" if ctx.local_judge.running() else "未运行"),
        ("最近的错误", "；".join("%s %s" % (iso_utc(ts), category) for ts, category in errors) or "无"),
    ]
    return "\n".join("%s：%s" % line for line in lines) + "\n"
