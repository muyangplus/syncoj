"""服务端换了地址时怎么找回来：局域网发现与主动通告。"""

from __future__ import annotations

import logging
from typing import Dict

from . import announce, discovery
from .client import AgentError
from .state import save_server_uuid, valid_server_uuid

log = logging.getLogger("syncoj.agent")


class RelocateSteps:
    """``Agent`` 的一部分（见 ``main.py``），不单独使用。"""

    def _note_server_uuid(self, tick: Dict[str, object]) -> None:
        """记住这台服务端的实例 ID（tick 成功时）。老服务端不带它就什么都不做。"""
        value = tick.get("server_uuid") if isinstance(tick, dict) else None
        if not valid_server_uuid(value) or value == self.server_uuid:
            return
        if self.server_uuid:
            log.warning(
                "服务端实例 ID 变了：%s → %s（换了一台服务端，或服务端数据目录重建过）",
                self.server_uuid, value,
            )
        else:
            log.info("记住服务端实例 ID %s", value)
        self.server_uuid = str(value)
        save_server_uuid(self.config.state_dir, self.server_uuid)

    def _try_rediscover(self) -> None:
        """连不上服务端时，去局域网里问一次：它是不是换地址了？

        **只在同一个地址连续失败若干轮之后**才做这一件事。理由是代价不对称：
        服务端重启一下、网线抖一下、Wi-Fi 重连都会连不上，而那些情况下地址并没有
        变 —— 每轮都广播一次会打扰整个局域网，而它换地址是很少见的事。

        问到的新地址**只在这个进程内生效**，不写回 ``agent.ini``：那是教师的文件，
        Agent 悄悄改它会让"配置文件里写的是什么"失去意义。代价是重启之后再发现
        一次，这可以接受（几秒钟，而且是机器自己的事）。

        **认的是签名，不是"谁先回答"**：见 ``syncoj_agent/discovery.py``。记着服务端
        实例 ID（``self.server_uuid``）时还要 ID 相同、且服务端认得本机（双向 UUID）。
        """
        if self._public_key is None:
            self._note_rediscover("连不上服务端，但机器上没有发布公钥 —— 无法验证应答来源，不做发现")
            return

        outcome = discovery.discover(
            self._public_key,
            machine_id=discovery.machine_id_hint(),
            machine_uuid=self.machine_uuid,
            server_uuid=self.server_uuid,
        )
        if not outcome.url:
            self._note_rediscover("局域网发现没结果：%s" % outcome.explain())
            return

        current = (self.config.server_url or "").rstrip("/")
        if outcome.url == current:
            # 最常见的结局：地址没变，是网络或服务端本身的问题。这条日志能省掉
            # 一次"是不是地址配错了"的怀疑。
            self._note_rediscover("局域网发现的地址与配置一致（%s）：问题不在地址上" % outcome.url)
            return
        self._last_rediscover_note = None

        self._switch_server(outcome.url, "局域网发现")

    def _note_rediscover(self, note: str) -> None:
        """发现的结论：与上一次相同就只记 DEBUG（失联期间每 N 轮问一次，别刷屏）。"""
        log.log(logging.DEBUG if note == self._last_rediscover_note else logging.WARNING, "%s", note)
        self._last_rediscover_note = note

    def _switch_server(self, new_url: str, how: str) -> None:
        """改用新的服务端地址（只在本进程内生效，不写回 ``agent.ini``）。"""
        current = (self.config.server_url or "").rstrip("/")
        log.warning(
            "服务端换地址了：%s → %s（%s；本次运行内生效，agent.ini 里仍是旧值）",
            current or "（空）",
            new_url,
            how,
        )
        self._emit(
            "warning",
            "server_address_changed",
            "服务端地址变了，已自动改用 %s（原 %s，经%s）" % (new_url, current or "（空）", how),
            {"from": current, "to": new_url, "via": how},
        )
        try:
            self.client.repoint(new_url)
        except AgentError as exc:
            log.error("改用新地址失败，继续用原地址：%s", exc)
            return
        self.config.server_url = new_url
        # 地址换了，之前那份凭据对应的服务端可能不是同一台 —— 不清凭据，
        # 但要让下一轮重新走一遍身份解析（服务端会自己判断这台机器是谁）。
        self._roots_ready = False
        self._backoff = 0.0

    def _start_announce_listener(self) -> None:
        """开始听服务端的主动通告（§11）。没有发布公钥就不听：验不了挑战应答。"""
        if self._public_key is None:
            return
        self._announce_slot = announce.CandidateSlot(getattr(self._public_key, "key_id", "") or "")
        self._announce_listener = announce.AnnounceListener(self._announce_slot)
        self._announce_listener.start()

    def _consider_announcement(self) -> None:
        """听到过通告就核实一下：挑战应答验过签、且地址确实变了才切换。"""
        if self._announce_slot is None or self._public_key is None:
            return
        candidate = self._announce_slot.take()
        if not candidate:
            return
        current = (self.config.server_url or "").rstrip("/")
        if candidate == current:
            return
        verified = announce.verify_announced(
            candidate,
            self._public_key,
            ssl_context=getattr(self.client, "_ssl_context", None),
            server_uuid=self.server_uuid,
        )
        if verified is None or verified == current:
            return
        self._switch_server(verified, "服务端通告")
