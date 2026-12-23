"""座位图（§4.14）：把选手的座位号拆成「考场 / 排 / 座」，并带上机器此刻的状态。

座位号是教师在名单里随手填的一格文字，没有单独的考场布局要维护：能拆出位置的就上图，
没填、拆不出（「靠窗」）与重复的由 ``seat_issue`` 标出来。只读、现算，不落库。
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional

from sqlalchemy import select

from ..context import AppContext
from ..models import Agent, Contest, Player, iso_utc, utcnow
from ..schemas import SeatMapOut, SeatOut
from . import bindings, preflight, runtime_settings, scan_missing, submissions

__all__ = ["Spot", "parse_seat", "report"]

#: 机器时钟差多少秒算异常；与「选手状态」页同一条线（``format.ts`` 的 ``clockOffsetLabel``）
CLOCK_SKEW_SECONDS = 30


@dataclass(frozen=True)
class Spot:
    #: 考场，如「机房1」；没写是空串
    room: str
    #: 排，如 ``A`` / ``3``；只有一个流水号时是空串
    row: str
    number: int


#: 「3排5座」「第 3 行 第 5 列」：写明了单位的，单位前面的就是排
_WITH_UNITS = re.compile(r"^(.*?)第?\s*([0-9]+|[A-Z]+)\s*[排行]\s*第?\s*([0-9]+)$")
#: 「12A」：排在前、座是字母（没有别的字）
_LETTER_LAST = re.compile(r"^([0-9]+)[\s\-_]*([A-Z])$")
_NUMBER_LAST = re.compile(r"^(.*?)([0-9]+)$", re.S)
_ROW_AT_END = re.compile(r"^(.*?)([A-Z]+|[0-9]+)$", re.S)
_SEPARATORS = " \t-_/\\.,:、，。·#第"


def parse_seat(raw: Optional[str]) -> Optional[Spot]:
    """``A12`` → A 排 12；``3-5`` → 3 排 5；``机房1-A12`` → 机房1 的 A 排 12；``12`` → 流水号。

    拆不出号码返回 ``None``。
    """
    text = unicodedata.normalize("NFKC", raw or "").strip().upper()
    text = re.sub(r"\s*[座号位列]+$", "", text)
    found = _WITH_UNITS.match(text)
    if found:
        return _spot(found.group(1), found.group(2), found.group(3))
    found = _LETTER_LAST.match(text)
    if found:
        return Spot("", _row(found.group(1)), ord(found.group(2)) - ord("A") + 1)
    found = _NUMBER_LAST.match(text)
    if not found:
        return None
    before, number = found.group(1), found.group(2)
    rest = before.rstrip(_SEPARATORS)
    if not rest:
        return _spot("", "", number)
    split = _ROW_AT_END.match(rest)
    if split is None:
        return _spot(rest, "", number)  # 「机房12」：前面全是字，后面是流水号
    room, row = split.groups()
    if row.isdigit() and room and room[-1] not in _SEPARATORS:
        return _spot(rest, "", number)  # 「机房1-12」：1 是考场名的一部分，不是排
    return _spot(room, row, number)


def _row(text: str) -> str:
    return text.lstrip("0") or "0" if text.isdigit() else text


def _spot(room: str, row: str, number: str) -> Optional[Spot]:
    if len(number) > 6:
        return None  # 准考证号一类，不是座位
    return Spot(room.strip(_SEPARATORS), _row(row) if row else "", int(number))


def report(ctx: AppContext, session, contest: Contest, now: Optional[datetime] = None) -> SeatMapOut:
    now = now or utcnow()
    offline_after = runtime_settings.load_offline_after_seconds(session)
    agents: Dict[int, Agent] = {
        player.id: agent for agent, _, player in bindings.agents_in_contest(session, contest)
    }
    players = list(
        session.execute(
            select(Player).where(Player.contest_id == contest.id).order_by(Player.player_no)
        ).scalars()
    )
    spots = [parse_seat(player.seat) for player in players]
    taken = Counter(spot for spot in spots if spot is not None)
    seats: List[SeatOut] = []
    for player, spot, done in zip(players, spots, submissions.progress(ctx, session, contest.id, players)):
        if spot is not None:
            seat_issue = "duplicate" if taken[spot] > 1 else None
        else:
            seat_issue = "unreadable" if (player.seat or "").strip() else "empty"
        seats.append(
            SeatOut(
                player_id=player.id,
                player_no=player.player_no,
                name=player.name,
                seat=player.seat,
                seat_issue=seat_issue,
                room=spot.room if spot else "",
                row=spot.row if spot else "",
                number=spot.number if spot else 0,
                submitted=done.submitted + done.pending,
                problems=done.total,
                **_machine(ctx, agents.get(player.id), contest, now, offline_after),
            )
        )
    return SeatMapOut(contest_id=contest.id, checked_at=iso_utc(now) or "", seats=seats)


def _machine(
    ctx: AppContext, agent: Optional[Agent], contest: Contest, now: datetime, offline_after: int
) -> dict:
    if agent is None:
        return {"online": False, "issues": ["no_machine"]}
    runtime = ctx.registry.get(agent.id)
    if runtime is not None and runtime.contest_id != contest.id:
        runtime = None  # 它正在别的场次里干活，那边的报错与本场无关
    online = preflight.is_online(ctx, agent, now, offline_after)
    disk = ctx.registry.disk_free(agent.id)
    missing = runtime.scan_missing if runtime else scan_missing.load_scan_missing(agent.scan_missing_json)
    offset = runtime.clock_offset if runtime else None
    issues: List[str] = []
    if not online:
        issues.append("offline")
    if runtime is not None and runtime.last_error:
        issues.append("error")
    if disk is not None and disk < preflight.DISK_MIN_BYTES:
        issues.append("low_disk")
    if missing:
        issues.append("scan_missing")
    if offset is not None and abs(offset) >= CLOCK_SKEW_SECONDS:
        issues.append("clock")
    return {
        "online": online,
        "issues": issues,
        "hostname": agent.hostname or agent.machine_id[:16],
        "last_seen_at": iso_utc(agent.last_seen_at),
        "last_seen_ip": runtime.last_seen_ip if runtime else None,
        "last_error": runtime.last_error if runtime else None,
        "disk_free": disk,
        "clock_offset": offset,
        "scan_missing": list(missing),
    }
