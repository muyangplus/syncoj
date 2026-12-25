"""更新从哪条线路下（§7.6）：取线路清单、按设置列出线路、比速度、记住哪条刚出过错。

清单的格式与挑线路的规则在 ``lines.py``（与官网及其他项目共用，不在这里改）。清单只决定从哪下，
不决定装什么：安装包照旧核对签名清单与 SHA-256。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple
from urllib.parse import urlsplit

from .. import lines

__all__ = ["LINES_URL", "Routes", "Way", "host_of"]

log = logging.getLogger(__name__)

LINES_URL = "https://www.muyangplus.top/dl/lines.json"
#: 取到以后这么久不再取
LINES_TTL = 6 * 3600
LINES_TIMEOUT = 3
BUILTIN = Path(__file__).resolve().parents[1] / "lines.json"

#: 一条线路：``id``（``site`` / ``github`` / ``github/<镜像代号>``）、``name``、``url``
Way = Dict[str, str]
#: ``(地址, 设置, 请求头, 超时秒数) -> 响应``，即 ``self_update._open``
Opener = Callable[..., Any]


def host_of(way: Way) -> str:
    return urlsplit(way["url"]).hostname or ""


def uses_list(settings: Dict[str, Any]) -> bool:
    """这份设置要不要看线路清单。只走固定一条的不看，也就不连官网。"""
    if settings["source"] == "site" or "://" in settings["source"] or settings["proxy_mode"] == "http":
        return False
    if settings["source"] == "auto" or settings["proxy_mode"] == "auto":
        return True
    return settings["proxy_mode"] == "mirror" and "://" not in settings["proxy_url"]


class Routes:
    """一个进程一份，挂在 ``Updater`` 上。清单存一份在 ``cache``，其余只在内存里。"""

    def __init__(self, cache: Optional[Path] = None, builtin: Optional[str] = None) -> None:
        self._cache = cache
        self._builtin = builtin if builtin is not None else BUILTIN.read_text(encoding="utf-8")
        self._lock = threading.Lock()
        self._fetched: Optional[str] = None
        self._fetched_at: Optional[float] = None
        #: 比过速度的线路、从快到慢的结果、什么时候比的
        self._tested: FrozenSet[str] = frozenset()
        self._ranked: List[str] = []
        self._ranked_at = 0.0
        #: 出过错的线路歇到什么时候
        self._resting: Dict[str, float] = {}

    # ---- 清单 ----

    def _stored(self) -> Tuple[str, str]:
        """上次存的（ETag，清单原文）。"""
        try:
            assert self._cache is not None
            value = json.loads(self._cache.read_text(encoding="utf-8"))
            return str(value["etag"]), str(value["text"])
        except (AssertionError, OSError, ValueError, KeyError, TypeError):
            return "", ""

    def lines(self) -> Dict[str, Any]:
        return lines.best(self._fetched, self._stored()[1], self._builtin)

    def refresh(self, settings: Dict[str, Any], open_url: Opener) -> None:
        """从官网取最新的清单。取不到、读不懂只记日志，接着用存的或内置的。"""
        if not uses_list(settings):
            return
        if self._fetched_at is not None and time.monotonic() - self._fetched_at < LINES_TTL:
            return
        etag, text = self._stored()
        try:
            with open_url(LINES_URL, settings, {"If-None-Match": etag} if etag else {}, LINES_TIMEOUT) as response:
                raw = response.read(lines.MOST + 1).decode("utf-8")
                etag = response.headers.get("ETag") or ""
            lines.read(raw)
        except Exception as exc:  # 网络、解码、格式：哪种都不该挡住更新
            if getattr(exc, "code", None) != 304 or not text:
                self._fetched = self._fetched_at = None
                log.info("没取到线路清单：%s", exc)
                return
            raw = text
        else:
            self._store(etag, raw)
        self._fetched, self._fetched_at = raw, time.monotonic()

    def _store(self, etag: str, text: str) -> None:
        if self._cache is None:
            return
        temporary = self._cache.with_name(self._cache.name + ".tmp")
        try:
            temporary.write_text(json.dumps({"etag": etag, "text": text}, ensure_ascii=False), encoding="utf-8")
            os.replace(str(temporary), str(self._cache))
        except OSError as exc:
            log.warning("线路清单存不下来：%s", exc)

    def mirrors(self) -> List[Dict[str, str]]:
        """能搬 GitHub 安装包的镜像，给界面列选项。"""
        return [
            {"id": mirror["id"], "name": mirror["name"]}
            for source in self.lines()["sources"] if source["id"] == "github"
            for mirror in source["mirrors"] if "release" in mirror["urls"]
        ]

    # ---- 线路 ----

    def ways(self, settings: Dict[str, Any], urls: Dict[str, str]) -> List[Way]:
        """按设置能走的线路。``urls`` 是同一个文件在各来源的原地址；选定的那条不在了抛 ``LookupError``。"""
        source, mode, custom = settings["source"], settings["proxy_mode"], settings["proxy_url"]
        if "://" in source:
            # 镜像只认 GitHub 的地址；自建来源的地址也不该交给公共站点
            return [{"id": "custom", "name": "自定义", "url": urls["github"]}]
        if source not in ("auto", "site"):
            source = "github"
            if mode == "mirror" and "://" in custom:
                return [{"id": "github/custom", "name": "自定义", "url": custom.rstrip("/") + "/" + urls["github"]}]
        found = lines.ways(self.lines(), urls)
        if mode == "http":
            # 自己有代理，不必再绕公共镜像
            found = [way for way in found if "/" not in way["id"]]
            mode = "auto"
        found = lines.choose(found, source, custom if mode == "mirror" else mode)
        now = time.monotonic()
        with self._lock:
            awake = [way for way in found if self._resting.get(way["id"], 0.0) <= now]
            ranked = list(self._ranked) if self._is_fresh(found) else []
        if ranked:
            awake = [way for name in ranked for way in awake if way["id"] == name]
        return awake or found

    def _is_fresh(self, found: List[Way]) -> bool:
        ttl = self.lines()["probe"]["ttl_hours"] * 3600
        return bool(self._ranked) and time.monotonic() - self._ranked_at < ttl and (
            {way["id"] for way in found} <= self._tested
        )

    def rank(self, found: List[Way], measure: Callable[[str, Optional[int], Dict[str, int], int], float]) -> List[Way]:
        """从快到慢排。只有一条、或者一天内比过就不再比。"""
        if len(found) < 2 or self._is_fresh(found):
            return found
        speeds: Dict[str, float] = {}

        def noted(url: str, size: Optional[int], probe: Dict[str, int], many: int) -> float:
            speeds[url] = measure(url, size, probe, many)
            return speeds[url]

        result = lines.fastest(found, None, self.lines()["probe"], noted)
        log.info("线路：%s", "、".join(
            "%s %d KB/s" % (way["id"], speeds.get(way["url"], 0) / 1024) for way in found
        ))
        with self._lock:
            self._tested = frozenset(way["id"] for way in found)
            self._ranked, self._ranked_at = [way["id"] for way in result], time.monotonic()
        return result

    def rest(self, way: Way) -> None:
        """这条刚出过错：别的能走时先不用它。"""
        with self._lock:
            self._resting[way["id"]] = time.monotonic() + self.lines()["probe"]["rest_minutes"] * 60

    def forget_ranking(self) -> None:
        with self._lock:
            self._ranked = []
