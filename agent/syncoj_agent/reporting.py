"""诊断回传与事件上报。"""

from __future__ import annotations

import logging
import socket
from typing import Optional

from . import __version__, desktop, diagnostics
from .client import AgentError, AuthError, RateLimited
from .constants import (
    DIAGNOSTICS_MIN_INTERVAL_SECONDS,
    DIAGNOSTICS_PERIOD_SECONDS,
    DIAGNOSTICS_WARN_AFTER_FAILURES,
    MAX_PENDING_EVENTS,
)
from .payload import _current_user
from .state import STATE_UNCLAIMED, describe_os

log = logging.getLogger("syncoj.agent")


class ReportingSteps:
    """``Agent`` 的一部分（见 ``main.py``），不单独使用。"""

    def request_diagnostics(self, reason: str = "manual") -> None:
        """记下"下次有机会就补一份"。``manual``（管理端按钮）优先于 ``error``。"""
        if reason == "manual" or self._diag_pending is None:
            self._diag_pending = reason

    def _diagnostics_reason_now(self) -> Optional[str]:
        """现在该不该传、以什么理由。返回 ``None`` 表示还不到时候。"""
        now = self._monotonic()
        if self._diag_pending:
            # 立即补一份，但仍要守住 60 秒最小间隔（服务端也只允 60 秒一份）。
            # 守住的方式是**留着这个请求**，下一轮再看 —— 不是丢掉它。
            if now - self._diag_last_attempt >= DIAGNOSTICS_MIN_INTERVAL_SECONDS:
                return self._diag_pending
            return None
        if now - self._diag_last_attempt >= DIAGNOSTICS_PERIOD_SECONDS:
            return "periodic"
        return None

    def _build_diagnostics(self, reason: str) -> bytes:
        bundle = diagnostics.build_bundle(
            version=__version__,
            reason=reason,
            state=(
                self._credential.state if self._credential is not None else STATE_UNCLAIMED
            ),
            machine_id=self.machine_id,
            machine_uuid=self.machine_uuid,
            hostname=socket.gethostname(),
            run_user=self.config.run_user or _current_user(),
            os_info=describe_os(),
            tick={
                "count": self._diag_tick_count,
                "last_error": self._diag_last_error,
                "consecutive_failures": self._consecutive_failures,
                "next_tick_seconds": self._diag_next_tick,
            },
            policy=self.policy,
            config=self.config,
            log_path=self.config.resolved_log_file,
            desktop=desktop.session_ready(self.config.state_dir),
            apps=desktop.list_apps(),
        )
        blob, dropped = diagnostics.encode_bundle(bundle)
        if dropped:
            log.debug("诊断包超过上限，已丢掉日志尾部（其余字段照常上报）")
        return blob

    def _maybe_send_diagnostics(self) -> None:
        """一个"顺便"的动作：该传就传一份。

        **绝不抛异常、绝不影响心跳**：它失败只记 DEBUG（连续多次才 WARNING），
        而且超时只有 15 秒。做不成这件事的唯一后果就是"管理端少看到一份现场"。
        """
        try:
            reason = self._diagnostics_reason_now()
            if reason is None:
                return
            blob = self._build_diagnostics(reason)
            self._diag_last_attempt = self._monotonic()
            if self._diag_pending == reason:
                self._diag_pending = None
            self.client.upload_diagnostics(blob)
            self._diag_failures = 0
            log.debug("诊断包已上传（%s，%d 字节）", reason, len(blob))
        except RateLimited as exc:
            # 服务端限速 = "这次没传成"，不是错误：不重试、不报错，下一轮自然再来
            self._diag_last_attempt = self._monotonic()
            self._diag_failures = 0
            log.debug("诊断包被服务端限速，这次没传成（下一轮再试）：%s", exc)
        except Exception as exc:
            self._diag_last_attempt = self._monotonic()
            self._diag_failures += 1
            if self._diag_failures == DIAGNOSTICS_WARN_AFTER_FAILURES or (
                self._diag_failures > DIAGNOSTICS_WARN_AFTER_FAILURES
                and self._diag_failures % 10 == 0
            ):
                log.warning("诊断包连续 %d 次没传出去（不影响心跳）：%s", self._diag_failures, exc)
            else:
                log.debug("诊断包没传出去（不影响心跳）：%s", exc)

    def _emit(self, level: str, category: str, message: str, meta: Optional[dict] = None) -> None:
        if len(self._pending_events) >= MAX_PENDING_EVENTS:
            return
        self._pending_events.append(
            {
                "level": level,
                "category": category,
                "message": message[:2000],
                "meta": meta,
            }
        )

    def _emit_on_change(
        self, level: str, category: str, signature: Optional[str], message: str = "",
        meta: Optional[dict] = None,
    ) -> None:
        """状态类事件**只在状态变化时**上报（边沿触发）。

        ``signature`` 是这一轮的状态特征；``None`` 表示状态消失（清掉，下次出现时
        重新报）。曾经每轮都报：一个超限文件每 30 秒一条 oversize_skipped，一个缺
        公钥的升级每轮一条 upgrade_no_key —— 审计里全是同一句话。
        """
        if signature is None:
            self._edge_state.pop(category, None)
            return
        if self._edge_state.get(category) == signature:
            return
        self._edge_state[category] = signature
        self._emit(level, category, message, meta)

    def _flush_events(self) -> None:
        if not self._pending_events:
            return
        batch = self._pending_events[:]
        try:
            self.client.report_events(batch)
        except (AuthError, RateLimited):
            raise
        except AgentError as exc:
            log.debug("事件上报失败，继续积压：%s", exc)
            return
        # 成功后按数量弹出，防止上报期间又有新事件被丢掉
        del self._pending_events[: len(batch)]
