"""在线状态的内存真身。

为什么状态放内存而不是每次 tick 写库
------------------------------------
50 台机器 × 每 20s 一次 tick = 2.5 次写/秒。听起来不多，但若每个 tick 都开事务，
SQLite 的单写锁会在 Web 查询与 Agent 上报之间来回争抢。在线状态是"此刻的
事实"，放内存就够了。

内存 dict 是**唯一读源**，Web 查询走内存，不查库。曾经还每 5 秒把它刷进
``agent_status`` 表当"持久化快照"，但从来没有代码读那张表 —— 2026-11 连表一起
删了（迁移 017）。服务端重启后在线列表由各机器的下一次 tick 重新填上。

线程安全
--------
FastAPI 的同步端点跑在线程池里，多个请求可能并发修改注册表。全部变更走
``threading.Lock``。临界区里只有 dict 操作，没有 IO，锁竞争可忽略。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from .models import unix_seconds, utcnow

__all__ = ["AgentRuntime", "AgentRegistry"]

log = logging.getLogger(__name__)


@dataclass
class AgentRuntime:
    """一台考试机的实时状态。"""

    agent_id: int
    player_id: int
    contest_id: int
    player_no: str
    player_name: Optional[str] = None
    contest_slug: str = ""

    machine_id: str = ""
    hostname: Optional[str] = None
    agent_version: Optional[str] = None
    scan_root: Optional[str] = None

    online: bool = False
    last_tick_at: Optional[datetime] = None
    #: 什么时候判的离线；在线时为空
    offline_at: Optional[datetime] = None
    #: 正在从这里下载：到这个时刻之前不判离线。Agent 下载一轮最长 5 分钟、期间没有心跳，
    #: 但它明明在线。下载完成时改成当时的时刻，等于那一刻有过一次联系
    busy_until: Optional[datetime] = None
    last_seen_ip: Optional[str] = None
    file_count: int = 0
    disk_free: Optional[int] = None
    last_error: Optional[str] = None
    #: 机器时钟减服务端时钟（秒），含一次网络往返的误差。只给人看，不参与任何判定
    clock_offset: Optional[int] = None
    #: 本机上当前不存在的扫描根（最近一次心跳报的）。页面写一句"选手目录还没建"。
    scan_missing: List[str] = field(default_factory=list)
    #: 最近一次心跳里被题目预设挡掉的文件数（0 = 没有被挡掉的）。
    scan_skipped: int = 0

    #: 边沿触发的审计事件：类别 → 上一轮的"特征"（见 services/tick._edge_triggered）。
    #: 只在内存里：服务端重启后同一状态会再记一次，可以接受。
    edge_state: Dict[str, str] = field(default_factory=dict)

    #: 供 Web 展示的累计 tick 次数
    tick_count: int = 0

    def seconds_since_tick(self, now: Optional[datetime] = None) -> Optional[float]:
        if self.last_tick_at is None:
            return None
        return ((now or utcnow()) - self.last_tick_at).total_seconds()

    def to_public_dict(self) -> dict:
        return {
            "agent_id": self.agent_id,
            "player_id": self.player_id,
            "contest_id": self.contest_id,
            "contest_slug": self.contest_slug,
            "player_no": self.player_no,
            "player_name": self.player_name,
            "machine_id": self.machine_id,
            "hostname": self.hostname,
            "agent_version": self.agent_version,
            "scan_root": self.scan_root,
            "online": self.online,
            "last_tick_at": self.last_tick_at.isoformat() + "Z" if self.last_tick_at else None,
            "seconds_since_tick": self.seconds_since_tick(),
            "last_seen_ip": self.last_seen_ip,
            "file_count": self.file_count,
            "disk_free": self.disk_free,
            "last_error": self.last_error,
            "clock_offset": self.clock_offset,
            "scan_missing": list(self.scan_missing),
            "scan_skipped": int(self.scan_skipped),
            "tick_count": self.tick_count,
        }


#: 一次下载最多按多久算"还在线"。比 Agent 一轮下载的上限（300 秒）略长
DOWNLOAD_BUSY_SECONDS = 330


class AgentRegistry:
    def __init__(self, offline_after_seconds: int = 180) -> None:
        self._lock = threading.Lock()
        self._agents: Dict[int, AgentRuntime] = {}
        #: 各机器最近一次心跳报的磁盘余量。单独放：还干不了活的机器（未配对、场次没开）
        #: 不在 ``_agents`` 里，而开考前检查恰好要看它们（§4.13）
        self._disk_free: Dict[int, int] = {}
        self._offline_after = offline_after_seconds

    # ---------------------------------------------------------------- #
    # 写入
    # ---------------------------------------------------------------- #

    def upsert_identity(
        self,
        agent_id: int,
        player_id: int,
        contest_id: int,
        player_no: str,
        player_name: Optional[str],
        contest_slug: str,
        machine_id: str,
        hostname: Optional[str] = None,
        ip: Optional[str] = None,
    ) -> AgentRuntime:
        """注册或刷新一台机器的静态身份信息（每个带凭据的请求都会走）。

        ``ip`` 是这次请求的来源地址。它和 ``note_tick`` 里那个是同一个字段，
        谁后写谁生效 —— 两边都要写，因为**不是只有心跳才知道这台机器在哪**：
        上传、下载、事件上报都带着凭据，而选手页自己不会触发心跳。
        选手页的"自动匹配本机"就是按这个地址找机器的。
        """
        with self._lock:
            runtime = self._agents.get(agent_id)
            if runtime is None:
                runtime = AgentRuntime(
                    agent_id=agent_id,
                    player_id=player_id,
                    contest_id=contest_id,
                    player_no=player_no,
                    contest_slug=contest_slug,
                )
                self._agents[agent_id] = runtime
            # 身份随**这一次**的解析结果走：机器被改派、或者换了场次，player_id /
            # contest_id 曾经停在第一次的值上 —— 按场次过滤的在线列表里，它还挂在
            # 上一场下面，新场次里却一直显示"没有机器"。
            runtime.player_id = player_id
            runtime.contest_id = contest_id
            runtime.player_no = player_no
            runtime.player_name = player_name
            runtime.contest_slug = contest_slug
            runtime.machine_id = machine_id
            runtime.hostname = hostname
            if ip:
                runtime.last_seen_ip = ip
            return runtime

    def note_tick(
        self,
        agent_id: int,
        *,
        ip: Optional[str] = None,
        agent_version: Optional[str] = None,
        scan_root: Optional[str] = None,
        file_count: int = 0,
        disk_free: Optional[int] = None,
        last_error: Optional[str] = None,
        client_ts: Optional[int] = None,
        scan_missing: Optional[List[str]] = None,
        scan_skipped: Optional[int] = None,
    ) -> Optional[AgentRuntime]:
        """记录一次心跳。返回运行时对象；未知 agent_id 返回 None。"""
        now = utcnow()
        with self._lock:
            runtime = self._agents.get(agent_id)
            if runtime is None:
                return None
            was_offline = not runtime.online
            runtime.online = True
            runtime.offline_at = None
            runtime.last_tick_at = now
            runtime.tick_count += 1
            if ip:
                runtime.last_seen_ip = ip
            if agent_version:
                runtime.agent_version = agent_version
            if scan_root:
                runtime.scan_root = scan_root
            runtime.file_count = file_count
            runtime.disk_free = disk_free
            self._set_disk(agent_id, disk_free)
            runtime.last_error = last_error
            if client_ts is not None:
                runtime.clock_offset = client_ts - unix_seconds(now)
            if scan_missing is not None:
                # 每一轮都覆盖：缺失是"此刻的事实"，不是累积的告警 ——
                # 目录建好之后它必须自己从列表上消失
                runtime.scan_missing = list(scan_missing)
            if scan_skipped is not None:
                # 同上：它是"本轮"的数字，不是累计值
                runtime.scan_skipped = int(scan_skipped)
            if was_offline:
                log.info("agent %s (%s) 恢复在线", agent_id, runtime.player_no)
            return runtime

    def _set_disk(self, agent_id: int, disk_free: Optional[int]) -> None:
        if disk_free is None:
            self._disk_free.pop(agent_id, None)
        else:
            self._disk_free[agent_id] = disk_free

    def note_disk(self, agent_id: int, disk_free: Optional[int]) -> None:
        """还干不了活的机器的心跳：只记磁盘余量，不进在线列表。"""
        with self._lock:
            self._set_disk(agent_id, disk_free)

    def note_download(self, agent_id: int, *, done: bool = False) -> None:
        """这台机器开始 / 完成一次下载（见 ``AgentRuntime.busy_until``）。中途断开的不会有
        "完成"，最多多等 ``DOWNLOAD_BUSY_SECONDS`` 才判离线。"""
        with self._lock:
            runtime = self._agents.get(agent_id)
            if runtime is not None:
                runtime.busy_until = utcnow() + timedelta(seconds=0 if done else DOWNLOAD_BUSY_SECONDS)

    def mark_offline(self, agent_id: int, reason: str = "tick 超时") -> Optional[AgentRuntime]:
        with self._lock:
            runtime = self._agents.get(agent_id)
            if runtime is None or not runtime.online:
                return None
            runtime.online = False
            runtime.offline_at = utcnow()
            log.info("agent %s (%s) 判定离线：%s", agent_id, runtime.player_no, reason)
            return runtime

    def forget(self, agent_id: int) -> None:
        with self._lock:
            self._agents.pop(agent_id, None)

    # ---------------------------------------------------------------- #
    # 读取
    # ---------------------------------------------------------------- #

    def get(self, agent_id: int) -> Optional[AgentRuntime]:
        with self._lock:
            return self._agents.get(agent_id)

    def disk_free(self, agent_id: int) -> Optional[int]:
        """最近一次心跳报的磁盘余量；服务端重启后还没心跳过则为 ``None``。"""
        with self._lock:
            return self._disk_free.get(agent_id)

    def all(self, contest_id: Optional[int] = None) -> List[AgentRuntime]:
        with self._lock:
            items = list(self._agents.values())
        if contest_id is not None:
            items = [a for a in items if a.contest_id == contest_id]
        items.sort(key=lambda a: (not a.online, a.player_no))
        return items

    # ---------------------------------------------------------------- #
    # 后台任务接口
    # ---------------------------------------------------------------- #

    def sweep_offline(self, offline_after_seconds: Optional[int] = None) -> List[AgentRuntime]:
        """把超时未 tick 的机器标记为离线。返回本次刚转为离线的集合。

        由后台任务周期调用 —— 不能只在 tick 时判断，因为"不再 tick"这件事
        本身没有任何事件可以触发。

        ``offline_after_seconds`` 由调用方**现读**运行参数传进来（缺省用构造时的
        值）：这个阈值是可以在管理端改的，而"改完立即生效"就体现在这里 ——
        缓存到注册表里的话，教师改完得重启服务端才管用。
        """
        threshold = (
            int(offline_after_seconds)
            if offline_after_seconds is not None
            else self._offline_after
        )
        now = utcnow()
        deadline = now - timedelta(seconds=threshold)
        flipped: List[AgentRuntime] = []
        with self._lock:
            for runtime in self._agents.values():
                if not runtime.online:
                    continue
                last = max(
                    (t for t in (runtime.last_tick_at, runtime.busy_until) if t is not None),
                    default=None,
                )
                if last is None or last < deadline:
                    runtime.online = False
                    runtime.offline_at = now
                    flipped.append(runtime)
        for runtime in flipped:
            log.info("agent %s (%s) 判定离线（超过 %ds 无 tick）",
                     runtime.agent_id, runtime.player_no, threshold)
        return flipped

