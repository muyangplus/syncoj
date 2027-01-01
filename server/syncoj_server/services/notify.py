"""异常通知（§7.9）：磁盘不足、备份失败、机器大量掉线时发到企业微信 / 钉钉的群机器人。

消息会离开机房，所以只写场次名与座位号，不写考号与姓名。机器人地址等同密码：接口不回显、不进日志与审计。
发送在自己的一条线程里排队，外网不通时不拖慢维护循环与备份。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, quote, urlsplit

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..models import Contest, ContestStatus, EventLog, Player, RuntimeSetting, local_clock, utcnow

__all__ = ["CHANNELS", "DEFAULTS", "Notifier", "NotifyError", "load_settings", "save_settings"]

log = logging.getLogger(__name__)

SETTING_KEY = "notify"
DEFAULTS: Dict[str, Any] = {
    "wecom_url": "", "dingtalk_url": "", "dingtalk_secret": "",
    "disk": True, "backup": True, "offline": True, "offline_count": 5,
}

#: 渠道 → (名称, 群机器人地址的开头, 地址里装着凭据的参数)。只认官方域名：服务端不替人往任意地址发请求
CHANNELS: Dict[str, Tuple[str, str, str]] = {
    "wecom": ("企业微信", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send", "key"),
    "dingtalk": ("钉钉", "https://oapi.dingtalk.com/robot/send", "access_token"),
}

#: 每条消息的开头。钉钉的带着旧名：改名（ADR-0025）前界面教人把自定义关键词设成 SyncOJ，消息里没有它就被拒收
PREFIX = {"wecom": "【算衡】", "dingtalk": "【算衡 SyncOJ】"}

#: 只算最近这么久之内掉的线：一台一台陆续关机不是「大量掉线」
OFFLINE_WINDOW = timedelta(minutes=10)
#: 同一场次两条掉线通知至少隔这么久
OFFLINE_COOLDOWN = timedelta(minutes=10)
#: 磁盘余量在阈值上下来回时，同一级别不重复发
DISK_COOLDOWN = timedelta(hours=1)
#: 一条消息最多列几个座位
MAX_LISTED = 10

HTTP_TIMEOUT = 10.0
#: 发送失败后各隔多久再试（秒）
RETRY_DELAYS = (5.0, 30.0, 120.0)
#: 排队上限：外网一直不通时不无限积压
MAX_QUEUED = 20


class NotifyError(RuntimeError):
    """``detail`` 是一句能直接显示给管理员的中文，不含机器人地址。"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


# --------------------------------------------------------------------------- #
# 设置
# --------------------------------------------------------------------------- #


def _robot_url(channel: str, raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    name, prefix, param = CHANNELS[channel]
    try:
        parts = urlsplit(text)
        address = "%s://%s%s" % (parts.scheme, parts.netloc, parts.path)
        token = parse_qs(parts.query).get(param, [""])[0]
    except ValueError:
        address = token = ""
    if address != prefix or not token:
        raise NotifyError("%s机器人地址应形如 %s?%s=…" % (name, prefix, param))
    return "%s?%s=%s" % (prefix, param, quote(token, safe=""))


def _validate(values: Dict[str, Any]) -> Dict[str, Any]:
    count = int(values["offline_count"])
    if not 1 <= count <= 1000:
        raise NotifyError("掉线台数必须在 1 到 1000 之间")
    return {
        "wecom_url": _robot_url("wecom", str(values["wecom_url"] or "")),
        "dingtalk_url": _robot_url("dingtalk", str(values["dingtalk_url"] or "")),
        "dingtalk_secret": str(values["dingtalk_secret"] or "").strip(),
        "disk": bool(values["disk"]), "backup": bool(values["backup"]),
        "offline": bool(values["offline"]), "offline_count": count,
    }


def load_settings(session: Session) -> Dict[str, Any]:
    row = session.get(RuntimeSetting, SETTING_KEY)
    if row is None:
        return dict(DEFAULTS)
    try:
        return _validate({**DEFAULTS, **json.loads(row.value)})
    except (NotifyError, ValueError, TypeError):
        log.warning("库里的通知设置读不出来，按未配置处理")
        return dict(DEFAULTS)


def save_settings(session: Session, values: Dict[str, Any]) -> Dict[str, Any]:
    """只改给出的项（``None`` = 不动，地址给空串 = 清除）；不合法抛 :class:`NotifyError`。"""
    changes = {key: value for key, value in values.items() if value is not None}
    if "dingtalk_url" in changes:
        changes.setdefault("dingtalk_secret", "")  # 加签密钥是跟着机器人走的
    resolved = _validate({**load_settings(session), **changes})
    text = json.dumps(resolved, ensure_ascii=False, sort_keys=True)
    row = session.get(RuntimeSetting, SETTING_KEY)
    if row is None:
        session.add(RuntimeSetting(key=SETTING_KEY, value=text))
    else:
        row.value = text
    session.flush()
    return resolved


def channels_of(settings: Dict[str, Any]) -> List[str]:
    return [channel for channel in CHANNELS if settings[channel + "_url"]]


# --------------------------------------------------------------------------- #
# 发送
# --------------------------------------------------------------------------- #


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None  # 官方接口不跳转；跳转多半是机房的上网认证页


def _signed(url: str, secret: str, now_ms: int) -> str:
    """钉钉「加签」：``HMAC-SHA256(secret, "<毫秒>\\n<secret>")``，Base64 后再做 URL 编码。"""
    digest = hmac.new(
        secret.encode("utf-8"), ("%d\n%s" % (now_ms, secret)).encode("utf-8"), hashlib.sha256
    ).digest()
    return "%s&timestamp=%d&sign=%s" % (url, now_ms, quote(base64.b64encode(digest), safe=""))


def post(channel: str, settings: Dict[str, Any], text: str) -> None:
    """发一条文本消息；失败抛 :class:`NotifyError`。"""
    name = CHANNELS[channel][0]
    url = settings[channel + "_url"]
    if channel == "dingtalk" and settings["dingtalk_secret"]:
        url = _signed(url, settings["dingtalk_secret"], int(time.time() * 1000))
    request = urllib.request.Request(
        url,
        data=json.dumps({"msgtype": "text", "text": {"content": PREFIX[channel] + text}}, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "SyncOJ"},
    )
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=HTTP_TIMEOUT) as response:
            answer = json.loads(response.read(64 * 1024).decode("utf-8"))
        code, message = answer.get("errcode"), answer.get("errmsg")
    except urllib.error.HTTPError as exc:
        raise NotifyError("%s发送失败：HTTP %d" % (name, exc.code))
    except (OSError, http.client.HTTPException) as exc:
        raise NotifyError("%s发送失败：%s" % (name, getattr(exc, "reason", None) or exc))
    except (ValueError, AttributeError):
        raise NotifyError("%s发送失败：返回的不是机器人接口的应答" % name)
    if code != 0:
        raise NotifyError("%s拒收：%s（%s）" % (name, str(message)[:200], code))


# --------------------------------------------------------------------------- #
# 运行期
# --------------------------------------------------------------------------- #


class Notifier:
    """一个进程一份，挂在 ``AppContext`` 上。状态只在内存里：重启后仍异常的会再通知一次。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sender = ThreadPoolExecutor(max_workers=1, thread_name_prefix="notify")
        self._queued = 0
        #: 磁盘：标签 → (已通知的级别, 时刻)
        self._disk: Dict[str, Tuple[str, datetime]] = {}
        self._backup_failed = False
        #: 掉线：场次 → 已通知过、还没回来的机器；以及上次通知的时刻
        self._offline: Dict[int, Set[int]] = {}
        self._offline_at: Dict[int, datetime] = {}
        self.sent_at: Optional[datetime] = None
        self.error: Optional[str] = None

    # ---- 三类异常 ----

    def disk(self, ctx, label: str, level: str, message: str, now: Optional[datetime] = None) -> None:
        """``DiskWatch`` 每次检查都调，与上次通知的级别不同才发。没通知过偏低就不报恢复。"""
        now = now or utcnow()
        told, at = self._disk.get(label, ("ok", now - DISK_COOLDOWN))
        if level == told or (level != "critical" and now - at < DISK_COOLDOWN):
            return
        if self._push(ctx, "disk", "服务端" + message, now):
            self._disk[label] = (level, now)

    def backup(self, ctx, error: Optional[str]) -> None:
        """每次备份结束时调；连续失败只报第一次。"""
        if error is None:
            if self._backup_failed:
                self._push(ctx, "backup", "备份已恢复正常")
            self._backup_failed = False
        elif not self._backup_failed:
            text = error if "备份" in error else "备份失败：" + error
            self._backup_failed = self._push(ctx, "backup", text)

    def check_offline(self, ctx, now: Optional[datetime] = None) -> None:
        """维护循环每轮调。只看进行中、还没到结束时间的场次：考完关机不算掉线
        （有人延时的场次到点后仍是进行中，其他人这时会关机走人）。"""
        now = now or utcnow()
        with ctx.db.session() as session:
            settings = load_settings(session)
            if not settings["offline"] or not channels_of(settings):
                self._offline.clear()
                return
            contests = {
                contest_id: name
                for contest_id, name in session.execute(
                    select(Contest.id, Contest.name).where(
                        Contest.status.in_((ContestStatus.RUNNING, ContestStatus.FROZEN)),
                        or_(Contest.ends_at.is_(None), Contest.ends_at > now),
                    )
                ).all()
            }
        for gone in set(self._offline) - set(contests):
            del self._offline[gone]
        for contest_id, name in contests.items():
            self._check_contest(ctx, contest_id, name, settings["offline_count"], now)

    def _check_contest(self, ctx, contest_id: int, name: str, threshold: int, now: datetime) -> None:
        machines = ctx.registry.all(contest_id)
        offline = {row.agent_id: row for row in machines if not row.online}
        before = self._offline.get(contest_id, set())
        told = before & set(offline)
        if not told and any(row.online and row.agent_id in before for row in machines):
            self._push(ctx, "offline", "场次「%s」掉线的机器已全部恢复" % name, now)
        # 掉线时刻 = 判定离线的时刻，而不是最后一次心跳：「离线判定」可以配得比窗口还长
        fresh = {
            agent_id for agent_id, row in offline.items()
            if agent_id not in told and row.offline_at is not None and now - row.offline_at <= OFFLINE_WINDOW
        }
        last = self._offline_at.get(contest_id)
        if len(fresh) >= threshold and (last is None or now - last >= OFFLINE_COOLDOWN):
            text = "场次「%s」有 %d 台机器掉线%s（在线 %d / %d）" % (
                name, len(fresh), self._where(ctx, [offline[agent_id].player_id for agent_id in fresh]),
                len(machines) - len(offline), len(machines),
            )
            if self._push(ctx, "offline", text, now):
                told |= fresh
                self._offline_at[contest_id] = now
        if told:
            self._offline[contest_id] = told
        else:
            self._offline.pop(contest_id, None)

    @staticmethod
    def _where(ctx, player_ids: List[int]) -> str:
        with ctx.db.session() as session:
            seats = sorted(
                seat for seat in session.execute(
                    select(Player.seat).where(Player.id.in_(player_ids))
                ).scalars() if seat
            )
        if not seats:
            return ""
        more = " 等" if len(player_ids) > min(len(seats), MAX_LISTED) else ""
        return "，座位 %s%s" % ("、".join(seats[:MAX_LISTED]), more)

    # ---- 排队与发送 ----

    def _push(self, ctx, kind: str, message: str, now: Optional[datetime] = None) -> bool:
        """这一类开着、且配了机器人时排进队列。返回有没有排上。"""
        with ctx.db.session() as session:
            settings = load_settings(session)
        channels = channels_of(settings)
        if not settings[kind] or not channels:
            return False
        text = "%s %s" % (local_clock(now or utcnow()), message)
        with self._lock:
            if self._stop.is_set() or self._queued + len(channels) > MAX_QUEUED:
                log.warning("通知没有发出（排队已满或正在停止）：%s", message)
                return False
            for channel in channels:
                self._queued += 1
                self._sender.submit(self._deliver, ctx, channel, settings, text)
        return True

    def _deliver(self, ctx, channel: str, settings: Dict[str, Any], text: str) -> None:
        try:
            error = "服务端停止了"
            for delay in (0.0,) + RETRY_DELAYS:
                if self._stop.wait(delay):
                    break
                try:
                    post(channel, settings, text)
                    self.sent_at, self.error = utcnow(), None
                    return
                except NotifyError as exc:
                    error = self.error = exc.detail
            log.warning("通知没有发出：%s", error)
            with ctx.db.session() as session:
                session.add(EventLog(
                    level="warning", category="notify", message="通知没有发出：%s；内容：%s" % (error, text)
                ))
        except Exception:  # pragma: no cover - 线程池会吞掉异常，至少留下日志
            log.exception("发送通知时出错")
        finally:
            with self._lock:
                self._queued -= 1

    def test(self, settings: Dict[str, Any]) -> List[Dict[str, Any]]:
        """立刻往每个已配置的机器人发一条，不排队、不重试。"""
        results = []
        for channel in channels_of(settings):
            error: Optional[str] = None
            try:
                post(channel, settings, "%s 测试通知" % local_clock(utcnow()))
                self.sent_at, self.error = utcnow(), None
            except NotifyError as exc:
                error = exc.detail
            results.append({"channel": channel, "error": error})
        return results

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
        self._sender.shutdown(wait=True)
