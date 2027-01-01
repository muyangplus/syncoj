"""访问令牌的重要操作：先预演，再带确认码执行（docs/reference/integration-api.md 第 4 节）。

处理函数照常做完检查和改动，在提交**之前**调一次 ``admin.confirm(...)``：没有有效的确认码就抛 409，
会话随之回滚，什么都没改。这样预演和真正执行走的是同一段代码，说的影响范围就是实际的影响范围。

确认码只在内存里：服务端重启后作废，重新预演一次即可。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from ..errors import ApiError
from ..models import iso_utc, utcnow

__all__ = ["HEADER", "MAX_LISTED", "Confirmations", "digest"]

#: 第二次请求把确认码放在这个请求头里
HEADER = "X-Confirm"
TTL = timedelta(hours=1)
#: 一枚令牌最多同时留这么多个确认码，再多就丢最早的
MAX_PER_TOKEN = 200
#: 预演里每类对象最多列这么多个，数量照实报
MAX_LISTED = 50


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


@dataclass(frozen=True)
class _Pending:
    token_id: int
    #: 请求本身（方法、路径、参数、正文）的指纹
    request: str
    #: 会被改动的内容的指纹
    state: str
    expires_at: datetime


@dataclass
class Confirmations:
    _pending: Dict[str, _Pending] = field(default_factory=dict)
    _lock: Any = field(default_factory=threading.Lock)

    def require(
        self, token_id: int, request: str, code: Optional[str], summary: Dict[str, Any], state: Any
    ) -> None:
        """``code`` 对得上就用掉它并返回；否则抛 409，带上预演和新的确认码。"""
        now = utcnow()
        current = digest([summary, state])
        with self._lock:
            for key in [key for key, item in self._pending.items() if item.expires_at <= now]:
                del self._pending[key]
            held = self._pending.get(code) if code else None
            if held is not None and held.token_id == token_id:
                # 对不对得上都作废：一个确认码只用一次
                del self._pending[code]
                if held.request == request and held.state == current:
                    return
            fresh = secrets.token_urlsafe(18)
            mine = [key for key, item in self._pending.items() if item.token_id == token_id]
            for key in mine[:max(0, len(mine) - MAX_PER_TOKEN + 1)]:
                del self._pending[key]
            expires_at = now + TTL
            self._pending[fresh] = _Pending(token_id, request, current, expires_at)
        details = {"confirm": fresh, "expires_at": iso_utc(expires_at), "summary": summary}
        if code:
            raise ApiError(409, "confirmation_changed", details=details)
        raise ApiError(409, "confirmation_required", details=details)
