"""服务端自更新（§7.6，ADR-0020）：检查新版本、下载校验、空闲时安装并重启。

默认 ``auto``：每天检查一次（失败 6 小时后重试），发现新版本先下载好，空闲时安装并重启。
``download`` 只下载、等管理员点安装。场次进行中（``during_contest`` 为假，
默认）既不检查也不安装；``mode = off`` 时只有管理员点「立即检查」才会联网。

谁负责可信
----------
更新包里是服务端自己的代码，而服务端持有整间机房的发布签名私钥，所以"包是真的"只能
落在来源本身，不能落在搬运它的人身上：

* **官方来源**（``release_keys.json`` 里有公钥）：每个发布带一份签名清单
  ``release.signed.json``，里面有版本号、安装包 sha256 与更新内容。验过签名的东西从哪条
  线路来都一样，所以检查更新也能走加速镜像和官网（:data:`SITE_URL`）。没有签名、签名不对
  一律拒绝，不退回下面那种。
* **其他来源**：没有公钥可验，**版本信息与 sha256 一律从来源用 HTTPS 直接取**，镜像只搬安装包。

从哪条线路下
------------
「来源」（``source``）是从哪取包：GitHub、官网，或别的仓库 / 接口。「镜像」（``proxy_mode``）只管
GitHub，来源为自动或官网时不看。能走的线路不止一条时，下载前比一次速度，从快到慢依次试，断了
换一条接着下。清单与规则在 ``update_routes.py``。

HTTP 代理走 CONNECT 隧道，TLS 仍是端到端的，两种都能用。

怎么装
------
下载、校验、解包都在服务运行时做完（``<程序目录>/.syncoj-update/new``）。真正换文件发生在
**uvicorn 退出之后**（``cli._cmd_serve`` 调 :func:`apply_update`）：边跑边换的话，后面才
import 的模块会是新版的，新旧代码混在一个进程里。换完起一个子进程确认新版本能 import，
不行就把旧文件换回去；最后用同样的命令行参数重启自己。
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .. import __version__, keys, lines
from ..models import Contest, ContestStatus, EventLog, JudgeTask, RuntimeSetting, iso_utc, utcnow
from .signing import b64url_decode, validate_release_version, verify_signature
from .update_routes import Routes, Way, host_of

__all__ = [
    "DEFAULTS",
    "PendingUpdate",
    "Release",
    "UpdateError",
    "Updater",
    "apply_update",
    "auto_blocker",
    "bundled_changelog",
    "busy_reason",
    "contest_reason",
    "load_settings",
    "restart_argv",
    "save_settings",
]

log = logging.getLogger(__name__)

SETTING_KEY = "self_update"
DEFAULTS: Dict[str, Any] = {
    "mode": "auto",
    "channel": "stable",
    "during_contest": False,
    "source": "auto",
    "proxy_mode": "auto",
    "proxy_url": "",
}
MODES = ("off", "download", "auto")
CHANNELS = ("stable", "beta")
PROXY_MODES = ("auto", "direct", "mirror", "http")
#: 官网上的官方正式版（没有测试版）。每条连接限 128 KB/s。
#: 0.16.0 及以前写死的是 ``/dl/syncoj/release/``，官网同时提供同一份文件，停了它们就收不到官网的更新
SITE_URL = "https://www.muyangplus.top/dl/algogauge/release/"

CHECK_INTERVAL = timedelta(hours=24)
#: 上次检查或下载失败时
RETRY_INTERVAL = timedelta(hours=6)
#: 草稿场次在开考时间前后这么久之内，也不自动重启。
CONTEST_LEAD = timedelta(hours=2)

HTTP_TIMEOUT = 30
MAX_METADATA_BYTES = 4 * 1024 * 1024
MAX_PACKAGE_BYTES = 300 * 1024 * 1024
MAX_UNPACKED_BYTES = 1024 * 1024 * 1024
MAX_NOTES_CHARS = 20000
PIP_TIMEOUT = 900
VERIFY_TIMEOUT = 120
#: 重启前最多等在途请求这么久
GRACEFUL_SECONDS = 30

WORK_DIR = ".syncoj-update"
RESULT_NAME = "result.json"
RESUME_NAME = "resume.json"
PACKAGE_NAME = "package.tar.gz"
#: 程序目录里属于这台服务端自己的东西：包里出现同名项一律拒装。
PROTECTED = {".key", ".git", ".venv", "venv", "runtime", "data", WORK_DIR}

#: 官方来源：只有它的发布用 ``release_keys.json`` 里的私钥签过
OFFICIAL_SOURCE = "muyangplus/algogauge"
#: 仓库改名（ADR-0025）前的官方来源。0.14.0 之前的默认设置里存的就是它，要继续当官方来源
FORMER_SOURCE = "muyangplus/syncoj"
#: 官网。既是 ``source`` 的一个值，也是线路的代号
SITE = "site"
#: ``source`` 里表示官方发布的值。``auto`` = 官网与 GitHub 哪个快用哪个
OFFICIAL_NAMES = ("auto", "github", SITE)
MANIFEST_NAME = "release.signed.json"
#: 安装包文件名，也是包内顶层目录名。0.14.0 及以前的自更新只认旧名字，所以每次发布都另附一个旧名的包
PACKAGE_FILE = "algogauge-%s.tar.gz"
FORMER_PACKAGE_FILE = "syncoj-%s.tar.gz"
#: 签名对象 = 这一行 + 清单原文。与 Agent 安装包的签名格式不同名，互相冒充不了
MANIFEST_TAG = b"syncoj-server-release-v1\n"

_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
#: 发布说明里"更新内容"与"部署步骤"的分界，与 ``.github/workflows/release.yml`` 一致
DEPLOY_MARKER = "<!-- syncoj:deploy -->"
_CHANGELOG_HEADING = re.compile(r"(?m)^## (\S+?)(?:（(\d{4}-\d{2}-\d{2})）)?[ \t]*$")
_STABLE_VERSION = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,3}")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_VERSION = re.compile(r"^([0-9]+(?:\.[0-9]+)*)(?:-(alpha|beta|rc)([0-9]+))?(?:\+.*)?$")


class UpdateError(RuntimeError):
    """``detail`` 是一句能直接显示给管理员的中文。"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


# --------------------------------------------------------------------------- #
# 设置
# --------------------------------------------------------------------------- #


def _url(label: str, raw: str, schemes: tuple) -> str:
    text = raw.strip()
    try:
        parts = urlsplit(text)
        host, _port = parts.hostname, parts.port
    except ValueError:
        raise UpdateError("%s不是合法的地址：%s" % (label, text))
    if parts.scheme not in schemes or not host or re.search(r"[\s\x00-\x1f\x7f]", text):
        raise UpdateError("%s必须以 %s 开头" % (label, " 或 ".join(s + "://" for s in schemes)))
    return text


def _validate(values: Dict[str, Any]) -> Dict[str, Any]:
    mode, channel, proxy_mode = values["mode"], values["channel"], values["proxy_mode"]
    if mode not in MODES:
        raise UpdateError("更新方式只能是：%s" % "、".join(MODES))
    if channel not in CHANNELS:
        raise UpdateError("更新通道只能是：%s" % "、".join(CHANNELS))
    if proxy_mode not in PROXY_MODES:
        raise UpdateError("代理方式只能是：%s" % "、".join(PROXY_MODES))
    source = str(values["source"] or "").strip()
    if source.lower() in (OFFICIAL_SOURCE, FORMER_SOURCE):
        # 0.14.0 之前的写法，也是当时的默认值：没指定过线路的改用自动，指定过的照旧只走那一条
        source = "auto" if proxy_mode == "auto" else "github"
    elif source not in OFFICIAL_NAMES and not _REPO.match(source):
        if "://" not in source:
            raise UpdateError("更新来源要填 GitHub 仓库（所有者/仓库名）或 https:// 开头的发布接口地址")
        # sha256 也从这里来：明文 HTTP 的来源等于让同网段的人决定服务端装什么
        source = _url("更新来源", source, ("https",))
    proxy_url = str(values["proxy_url"] or "").strip()
    if source in ("auto", SITE) and proxy_mode != "http":
        proxy_mode, proxy_url = "auto", ""
    if proxy_mode == "mirror":
        # 线路清单里的代号，或自己填的地址
        if not lines.CODE.fullmatch(proxy_url) or proxy_url in ("auto", "direct"):
            proxy_url = _url("镜像", proxy_url, ("https", "http"))
    elif proxy_mode == "http":
        proxy_url = _url("HTTP 代理", proxy_url, ("http",))
    if source == SITE and channel != "stable":
        raise UpdateError("官网上只有正式版，要收测试版请换一个来源")
    return {
        "mode": mode, "channel": channel, "during_contest": bool(values["during_contest"]),
        "source": source, "proxy_mode": proxy_mode, "proxy_url": proxy_url,
    }


def load_settings(session: Session) -> Dict[str, Any]:
    row = session.get(RuntimeSetting, SETTING_KEY)
    if row is None:
        return dict(DEFAULTS)
    try:
        return _validate({**DEFAULTS, **json.loads(row.value)})
    except (UpdateError, ValueError, TypeError):
        # 设过却读不出来：不能替管理员决定"自动重启"，按关闭处理
        log.warning("库里的更新设置读不出来，按关闭处理")
        return {**DEFAULTS, "mode": "off"}


def save_settings(session: Session, values: Dict[str, Any]) -> Dict[str, Any]:
    """整份替换；不合法抛 :class:`UpdateError`。"""
    resolved = _validate({**DEFAULTS, **values})
    text = json.dumps(resolved, ensure_ascii=False, sort_keys=True)
    row = session.get(RuntimeSetting, SETTING_KEY)
    if row is None:
        session.add(RuntimeSetting(key=SETTING_KEY, value=text))
    else:
        row.value = text
    session.flush()
    return resolved


def contest_reason(session: Session) -> Optional[str]:
    """有没有场次在进行（或马上开始）；``None`` = 没有。"""
    now = utcnow()
    running = session.execute(
        select(Contest.name)
        .where(Contest.status.in_((ContestStatus.RUNNING, ContestStatus.FROZEN)))
        .limit(1)
    ).scalar_one_or_none()
    if running is not None:
        return "场次「%s」进行中" % running
    soon = session.execute(
        select(Contest.name)
        .where(
            Contest.status == ContestStatus.DRAFT,
            Contest.starts_at <= now + CONTEST_LEAD,
            # 过了开考时间还是草稿：多半是忘了点「进行中」，随时会点；指定了场次的机器已经在交代码
            or_(Contest.ends_at > now, Contest.starts_at >= now - CONTEST_LEAD),
        )
        .limit(1)
    ).scalar_one_or_none()
    return "场次「%s」到了考试时间或即将开始" % soon if soon is not None else None


def judging_reason(session: Session) -> Optional[str]:
    """有没有评测任务正跑着（租约还有效）。"""
    task = session.execute(
        select(JudgeTask.id)
        .where(JudgeTask.status == "running", JudgeTask.lease_until > utcnow())
        .limit(1)
    ).scalar_one_or_none()
    return "有评测任务在运行" if task is not None else None


def busy_reason(session: Session) -> Optional[str]:
    """现在重启会打断什么；``None`` = 空闲。"""
    return contest_reason(session) or judging_reason(session)


def auto_blocker(session: Session, settings: Dict[str, Any]) -> Optional[str]:
    """自动安装现在为什么不能动手。"""
    contest = None if settings["during_contest"] else contest_reason(session)
    return contest or judging_reason(session)


# --------------------------------------------------------------------------- #
# 取版本信息与安装包
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ChangelogEntry:
    version: str
    notes: str
    published_at: Optional[str] = None


@dataclass(frozen=True)
class Release:
    version: str
    package_url: str
    sha256: str
    #: 安装包文件名：官网上按它找
    package_name: str = ""
    page_url: Optional[str] = None
    published_at: Optional[str] = None
    #: 比当前新的各版（新的在前），给界面逐版本显示更新内容
    changelog: Tuple["ChangelogEntry", ...] = ()


def version_key(version: str) -> Tuple[Any, ...]:
    """比新旧用。``0.7.0-beta2 < 0.7.0-beta10 < 0.7.0-rc1 < 0.7.0``；认不出的后缀排在正式版前。

    ``signing.parse_version`` 不看后缀（与 Agent 约定一致），这里要分得清测试版与正式版。
    """
    match = _VERSION.match(version)
    if match is None:
        return (tuple(int(part) for part in re.findall(r"[0-9]+", re.split("[-+]", version)[0])), 0, "", 0)
    numbers = tuple(int(part) for part in match.group(1).split("."))
    if match.group(2) is None:
        return (numbers, 1, "", 0)
    return (numbers, 0, match.group(2), int(match.group(3)))


def is_prerelease(version: str) -> bool:
    return version_key(version)[1] == 0


class _HttpsStaysHttps(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if req.full_url.startswith("https://") and not newurl.startswith("https://"):
            raise UpdateError("更新来源把 HTTPS 请求转到了明文地址，已中止")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(
    url: str, settings: Dict[str, Any], headers: Optional[Dict[str, str]] = None, timeout: float = HTTP_TIMEOUT
):
    handlers: List[Any] = [_HttpsStaysHttps()]
    if settings["proxy_mode"] == "http":
        proxy = settings["proxy_url"]
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    # 其余情况由 urllib 按环境变量（HTTPS_PROXY 等）处理
    request = urllib.request.Request(
        url, headers={"User-Agent": "SyncOJ-Updater", "Accept": "application/json, */*", **(headers or {})}
    )
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)


def _network_error(what: str, exc: Exception) -> UpdateError:
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 404:
            return UpdateError("%s失败：地址不存在（404）" % what)
        if exc.code in (403, 429):
            return UpdateError("%s失败：被拒绝或请求过于频繁（%d），稍后再试" % (what, exc.code))
        return UpdateError("%s失败：HTTP %d" % (what, exc.code))
    reason = getattr(exc, "reason", None) or exc
    return UpdateError("%s失败：%s" % (what, reason))


def _get(url: str, settings: Dict[str, Any], what: str) -> bytes:
    try:
        with _open(url, settings) as response:
            data = response.read(MAX_METADATA_BYTES + 1)
    except (OSError, ValueError) as exc:  # URLError / HTTPError / 超时都是 OSError
        raise _network_error(what, exc)
    if len(data) > MAX_METADATA_BYTES:
        raise UpdateError("%s失败：响应过大" % what)
    return data


def _notes(body: Any) -> str:
    """发布说明里给人看的那一段（部署步骤在 ``DEPLOY_MARKER`` 之后，由发布工作流附上）。"""
    return str(body or "").split(DEPLOY_MARKER, 1)[0].strip()[:MAX_NOTES_CHARS]


def _listed(data: Any, channel: str) -> List[Tuple[str, Dict[str, Any]]]:
    """发布列表（或单个发布）里这个通道看得到的版本，新的在前。认不出的标签跳过。"""
    found = []
    for item in data if isinstance(data, list) else [data]:
        if item.get("draft"):
            continue
        tag = str(item["tag_name"])
        version = tag[1:] if tag.startswith("v") else tag
        try:
            validate_release_version(version)
        except ValueError:
            continue
        if channel == "stable" and (item.get("prerelease") or is_prerelease(version)):
            continue
        found.append((version, item))
    return sorted(found, key=lambda pair: version_key(pair[0]), reverse=True)


def release_keys() -> List[Dict[str, Any]]:
    """官方发布的签名公钥。可以有多把：换私钥时新旧并存一个版本。"""
    return json.loads((Path(__file__).resolve().parents[1] / "release_keys.json").read_text(encoding="utf-8"))


def _list_url(source: str) -> str:
    return "https://api.github.com/repos/%s/releases?per_page=30" % source


def is_official(settings: Dict[str, Any]) -> bool:
    return settings["source"] in OFFICIAL_NAMES


def _repository(settings: Dict[str, Any]) -> str:
    return OFFICIAL_SOURCE if is_official(settings) else settings["source"]


def fetch_latest(settings: Dict[str, Any], routes: Optional[Routes] = None) -> Release:
    """这个通道上的最新版。"""
    if is_official(settings) and release_keys():
        return _fetch_signed(settings, routes or Routes())
    return _fetch_unsigned(settings)


def _fetch_signed(settings: Dict[str, Any], routes: Routes) -> Release:
    base = "https://github.com/%s/releases" % OFFICIAL_SOURCE
    channel = settings["channel"]
    if channel == "stable":
        wanted, url = None, "%s/latest/download/%s" % (base, MANIFEST_NAME)
    else:
        # 列表没有签名，只用来知道有哪些标签；定下来的那一版仍要验清单
        listed = _by_route(
            settings, _ways(settings, routes, _list_url(OFFICIAL_SOURCE)),
            lambda way: _parsed(_get(way["url"], settings, "检查更新"), lambda data: _listed(data, channel)),
        )[0]
        if not listed:
            raise UpdateError("更新来源上还没有发布")
        wanted = listed[0][0]
        url = "%s/download/v%s/%s" % (base, wanted, MANIFEST_NAME)
    ways = _ways(settings, routes, url, SITE_URL + "version.json")

    def attempt(way: Way) -> Optional[Dict[str, Any]]:
        if way["id"] == SITE:
            return _site_manifest(settings, only_newer=len(ways) > 1)
        return read_manifest(_get(way["url"], settings, "检查更新"))

    manifest = _by_route(settings, ways, attempt)[0]
    version = manifest["version"]
    if (wanted is not None and version != wanted) or (channel == "stable" and is_prerelease(version)):
        raise UpdateError("更新来源返回的清单不是要找的那个版本（%s）" % version)
    return Release(
        version=version,
        package_url="%s/download/v%s/%s" % (base, version, manifest["package"]),
        sha256=manifest["sha256"],
        package_name=manifest["package"],
        page_url="%s/tag/v%s" % (base, version),
        published_at=manifest["published_at"],
        changelog=tuple(
            entry for entry in manifest["changelog"]
            if version_key(entry.version) > version_key(__version__)
            and (channel == "beta" or not is_prerelease(entry.version))
        ),
    )


def _site_manifest(settings: Dict[str, Any], only_newer: bool) -> Optional[Dict[str, Any]]:
    """官网上那一版的签名清单。``only_newer`` 时没有更新的就返回 ``None``：官网可能还没跟上，
    由调用方再问 GitHub。

    ``version.json`` 没有我们的签名，只用里面的版本号拼文件名，其余都以签名清单为准。
    """
    version = _parsed(_get(SITE_URL + "version.json", settings, "检查更新"), lambda data: data["version"])
    if not isinstance(version, str) or not _STABLE_VERSION.fullmatch(version):
        raise UpdateError("更新来源返回的不是发布信息")
    if only_newer and version_key(version) <= version_key(__version__):
        return None
    manifest = read_manifest(
        _get("%ssyncoj-%s.%s" % (SITE_URL, version, MANIFEST_NAME), settings, "检查更新")
    )
    if manifest["version"] != version:
        raise UpdateError("更新来源返回的清单不是要找的那个版本（%s）" % manifest["version"])
    return manifest


def read_manifest(raw: bytes, trusted: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """验签并解析 ``release.signed.json``；验不过抛 :class:`UpdateError`。

    格式由 ``scripts/release.py sign`` 写：``{"key_id", "payload", "signature"}``，``payload`` 是
    清单原文（字符串）。签名与内容放在一个文件里，镜像缓存不会让两者对不上。
    """
    try:
        envelope = json.loads(raw.decode("utf-8"))
        payload = envelope["payload"].encode("utf-8")
        signature = b64url_decode(envelope["signature"])
        if not any(
            verify_signature(key, MANIFEST_TAG + payload, signature)
            for key in (release_keys() if trusted is None else trusted)
        ):
            raise UpdateError("发布清单的签名不对，已拒绝")
        data = json.loads(payload.decode("utf-8"))
        validate_release_version(data["version"])
        # ``sha256`` 是旧名那个包的，给 0.14.0 及以前用；新名的包记在 ``packages`` 里
        package, sha256 = FORMER_PACKAGE_FILE % data["version"], data["sha256"]
        renamed = PACKAGE_FILE % data["version"]
        if renamed in data.get("packages", {}):
            package, sha256 = renamed, data["packages"][renamed]
        if not _SHA256.match(sha256):
            raise ValueError("sha256")
        return {
            "version": data["version"],
            "package": package,
            "sha256": sha256,
            "published_at": data.get("published_at"),
            "changelog": [
                ChangelogEntry(str(item["version"]), _notes(item["notes"]), item.get("published_at"))
                for item in data["changelog"]
            ],
        }
    except (ValueError, KeyError, TypeError, AttributeError):
        raise UpdateError("更新来源返回的不是发布清单")


def _parsed(raw: bytes, use: Callable[[Any], Any]) -> Any:
    try:
        return use(json.loads(raw.decode("utf-8")))
    except (ValueError, KeyError, TypeError, AttributeError):
        raise UpdateError("更新来源返回的不是发布信息")


def _fetch_unsigned(settings: Dict[str, Any]) -> Release:
    """没有公钥可验的来源：版本信息与 sha256 都**不经过加速镜像**。"""
    source = _repository(settings)
    api = source if "://" in source else _list_url(source)
    try:
        releases = _listed(json.loads(_get(api, settings, "检查更新").decode("utf-8")), settings["channel"])
        if not releases:
            raise UpdateError("更新来源上还没有%s" % ("正式版" if settings["channel"] == "stable" else "发布"))
        version, data = releases[0]
        assets = {str(item["name"]): item for item in data["assets"]}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise UpdateError("更新来源返回的不是发布信息")

    name = PACKAGE_FILE % version
    if name not in assets and FORMER_PACKAGE_FILE % version in assets:
        name = FORMER_PACKAGE_FILE % version
    package = assets.get(name)
    if package is None:
        raise UpdateError("版本 %s 的发布里没有安装包 %s" % (version, name))
    try:
        package_url = _url("安装包地址", str(package["browser_download_url"]), ("https",))
        digest = str(package.get("digest") or "")
        sha256 = digest[len("sha256:"):].lower() if digest.startswith("sha256:") else ""
        if not sha256 and "SHA256SUMS" in assets:
            sums_url = _url("校验和地址", str(assets["SHA256SUMS"]["browser_download_url"]), ("https",))
            for line in _get(sums_url, settings, "下载校验和").decode("utf-8", "replace").splitlines():
                fields = line.split()
                if len(fields) == 2 and fields[1].lstrip("*") == name:
                    sha256 = fields[0].lower()
    except KeyError:
        raise UpdateError("更新来源返回的不是发布信息")
    if not _SHA256.match(sha256):
        raise UpdateError("版本 %s 没有提供 sha256，无法校验安装包" % version)

    page = str(data.get("html_url") or "")
    return Release(
        version=version,
        package_url=package_url,
        sha256=sha256,
        package_name=name,
        page_url=page if page.startswith("https://") else None,
        published_at=str(data.get("published_at") or "") or None,
        changelog=tuple(
            ChangelogEntry(v, _notes(item.get("body")), str(item.get("published_at") or "") or None)
            for v, item in releases
            if version_key(v) > version_key(__version__)
        ),
    )


def bundled_changelog(root: Optional[Path] = None) -> List[ChangelogEntry]:
    """随包的 ``CHANGELOG.md``：每个 ``## <版本>（<日期>）`` 一段；「未发布」那段不算。"""
    where = root if root is not None else keys.repo_root()
    if where is None:
        return []
    try:
        text = (where / "CHANGELOG.md").read_text(encoding="utf-8")
    except OSError:
        return []
    pieces = _CHANGELOG_HEADING.split(text)
    return [
        ChangelogEntry(version, body.strip(), date)
        for version, date, body in zip(pieces[1::3], pieces[2::3], pieces[3::3])
        if version[0].isdigit()
    ]


def _ways(settings: Dict[str, Any], routes: Routes, url: str, site_url: Optional[str] = None) -> List[Way]:
    """同一个文件能走的线路；``url`` 是它在 GitHub（或自建来源）上的地址。"""
    urls = {"github": url}
    # 官网只有签过名的正式版
    if site_url and is_official(settings) and settings["channel"] == "stable" and release_keys():
        urls[SITE] = site_url
    try:
        return routes.ways(settings, urls)
    except LookupError:
        raise UpdateError("选定的线路现在用不了，把来源和镜像改回自动再试")


def _by_route(
    settings: Dict[str, Any], ways: List[Way], attempt: Callable[[Way], Any]
) -> Tuple[Any, Way]:
    """逐条线路试，返回（结果，成功的那条）。

    ``attempt`` 返回 ``None`` 表示这条没有要的东西，接着试下一条。全部失败时把每条的原因合成一句。
    """
    failures = []
    for way in ways:
        try:
            result = attempt(way)
        except UpdateError as exc:
            log.warning("经 %s 失败：%s", way["id"], exc.detail)
            failures.append(exc.detail if len(ways) == 1 else "%s：%s" % (host_of(way), exc.detail))
            continue
        if result is not None:
            return result, way
    pinned = settings["source"] == SITE or (
        "://" not in settings["source"] and settings["proxy_mode"] in ("direct", "mirror")
    )
    raise UpdateError("；".join(failures) + ("。可以把来源和镜像改回自动再试" if pinned else ""))


def _measure(settings: Dict[str, Any]) -> Callable[[str, Optional[int], Dict[str, int], int], float]:
    """真的下安装包开头一小段，返回每秒字节数，不通是 0；到点没下完的按已经下到的算。

    下载只开一条连接，测的时候也只开一条。

    不用 ``lines.speed``：要走设置里的 HTTP 代理；签名清单里也没有大小，改看是不是 gzip ——
    镜像的错误页也可能是 200，还特别快。
    """

    def measure(url: str, _size: Optional[int], probe: Dict[str, int], _many: int = 1) -> float:
        want, seconds = probe["bytes"], probe["timeout_ms"] / 1000
        started, got = time.monotonic(), 0
        try:
            with _open(url, settings, {"Range": "bytes=0-%d" % (want - 1)}, seconds) as response:
                while got < want and time.monotonic() - started < seconds:
                    chunk = response.read1(min(64 * 1024, want - got))
                    if got == 0 and not chunk.startswith(b"\x1f\x8b"):
                        return 0
                    if not chunk:
                        break
                    got += len(chunk)
        except Exception as exc:  # 探测失败只影响先后
            log.info("探测 %s 失败：%s", urlsplit(url).hostname, exc)
            return 0
        return got / max(time.monotonic() - started, 0.001)

    return measure


def download_package(
    release: Release,
    settings: Dict[str, Any],
    target: Path,
    progress: Callable[[int, Optional[int]], None] = lambda done, total: None,
    routes: Optional[Routes] = None,
) -> str:
    """下载并校验安装包，返回成功那条线路的主机名。换线路时从断的地方接着下。"""
    routes = routes or Routes()
    _unlink(target)
    ways = routes.rank(
        _ways(settings, routes, release.package_url, SITE_URL + release.package_name),
        _measure(settings),
    )
    probe = routes.lines()["probe"]
    slow = (probe["min_bytes_per_second"], probe["slow_seconds"])
    crawling: List[Tuple[float, Way]] = []

    def attempt(way: Way) -> bool:
        try:
            # 只剩这一条没试过时，再慢也接着下
            _download(way["url"], release.sha256, settings, target, progress, None if way is ways[-1] else slow)
        except UpdateError as exc:
            if len(ways) > 1:
                routes.rest(way)
            if isinstance(exc, _TooSlow):
                crawling.append((exc.speed, way))
            raise
        return True

    try:
        return host_of(_by_route(settings, ways, attempt)[1])
    except UpdateError:
        if not crawling:
            raise
    # 别的都不通：回到因为慢换掉的里最快的那条，把它下完
    way = max(crawling, key=lambda item: item[0])[1]
    log.info("别的线路都不通，回到 %s", way["id"])
    _download(way["url"], release.sha256, settings, target, progress, None)
    return host_of(way)


class _TooSlow(UpdateError):
    def __init__(self, speed: float) -> None:
        super().__init__("下载太慢（%d KB/s）" % (speed / 1024))
        self.speed = speed


def _download(
    url: str,
    sha256: str,
    settings: Dict[str, Any],
    target: Path,
    progress: Callable[[int, Optional[int]], None],
    slow: Optional[Tuple[int, int]],
) -> None:
    """接着 ``target`` 里已有的下。``slow`` 是（每秒字节数，秒数）：连着这么久都不到这个速度就放弃。"""
    have = target.stat().st_size if target.exists() else 0
    asked = {"Range": "bytes=%d-" % have} if have else {}
    try:
        with _open(url, settings, asked, slow[1] if slow else HTTP_TIMEOUT) as response:
            resumed = have > 0 and getattr(response, "status", 200) == 206 and (
                (response.headers.get("Content-Range") or "").startswith("bytes %d-" % have)
            )
            done = have if resumed else 0
            length = response.headers.get("Content-Length") or ""
            total = done + int(length) if length.isdigit() else None
            since, before = time.monotonic(), done
            with target.open("ab" if resumed else "wb") as handle:
                while True:
                    chunk = response.read1(64 * 1024)
                    if not chunk:
                        break
                    done += len(chunk)
                    if done > MAX_PACKAGE_BYTES:
                        raise UpdateError("安装包超过大小上限")
                    handle.write(chunk)
                    progress(done, total)
                    now = time.monotonic()
                    if slow and now - since >= slow[1]:
                        speed = (done - before) / (now - since)
                        if speed < slow[0]:
                            raise _TooSlow(speed)
                        since, before = now, done
    except urllib.error.HTTPError as exc:
        if exc.code == 416:
            _unlink(target)  # 已有的比这条线路上的还长：不是同一个文件
        raise _network_error("下载安装包", exc)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise _network_error("下载安装包", exc)
    if total is not None and done < total:
        raise UpdateError("下载安装包失败：连接中断")
    if not _matches(target, sha256):
        _unlink(target)
        if resumed:
            # 分不清是前一条还是这一条给错了：这条从头再来一次
            return _download(url, sha256, settings, target, progress, slow)
        raise UpdateError("安装包校验不通过（sha256 不一致），没有安装")


def _matches(path: Path, sha256: str) -> bool:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return False
    return digest.hexdigest() == sha256


def unpack(package: Path, version: str, target: Path) -> None:
    """解到 ``target``（去掉顶层 ``algogauge-<版本>/`` 或 ``syncoj-<版本>/``），并确认它是这个版本的部署包。"""
    prefixes = tuple(name[:-len(".tar.gz")] % version + "/" for name in (PACKAGE_FILE, FORMER_PACKAGE_FILE))
    prefix = ""
    total = 0
    try:
        with tarfile.open(str(package), "r:gz") as archive:
            for member in archive:
                name = member.name.rstrip("/") + ("/" if member.isdir() else "")
                # 第一项定下顶层目录，后面的都得在它里面
                prefix = prefix or next((item for item in prefixes if name.startswith(item)), prefixes[0])
                if not name.startswith(prefix):
                    raise UpdateError("安装包里有不该出现的路径：%s" % member.name)
                relative = name[len(prefix):].rstrip("/")
                if not relative:
                    continue
                parts = relative.split("/")
                if any(part in ("", ".", "..") or "\\" in part or ":" in part for part in parts):
                    raise UpdateError("安装包里有不合法的路径：%s" % member.name)
                if parts[0].lower() in PROTECTED:
                    raise UpdateError("安装包里有不该出现的路径：%s" % member.name)
                path = target.joinpath(*parts)
                if member.isdir():
                    path.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isfile():
                    raise UpdateError("安装包里有链接或特殊文件：%s" % member.name)
                total += member.size
                if total > MAX_UNPACKED_BYTES:
                    raise UpdateError("安装包解开后超过大小上限")
                path.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                assert source is not None
                with source, path.open("wb") as handle:
                    shutil.copyfileobj(source, handle)
                os.chmod(str(path), 0o755 if member.mode & 0o100 else 0o644)
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise UpdateError("解开安装包失败：%s" % exc)
    if _tree_version(target) != version:
        raise UpdateError("安装包里的版本号与发布的版本 %s 对不上" % version)
    if not (target / "web" / "dist" / "index.html").is_file():
        raise UpdateError("安装包里没有构建好的前端")


def _tree_version(root: Path) -> Optional[str]:
    try:
        text = (root / "server" / "syncoj_server" / "__init__.py").read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else None


# --------------------------------------------------------------------------- #
# 换文件（uvicorn 已退出之后）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PendingUpdate:
    root: Path
    version: str
    previous: str
    #: 装新依赖时给 pip 用的代理；空 = 用环境变量
    http_proxy: str = ""

    @property
    def work(self) -> Path:
        return self.root / WORK_DIR


def _requirements(root: Path) -> str:
    """``pyproject.toml`` 里的依赖清单：没变就不必重装。

    别的（许可证、命令名、随包文件）改了都不用跑 pip：可编辑安装直接读程序目录，命令名由
    ``commands.py`` 补。0.14.0 及以前比的是除版本号外的全文。
    """
    text = (root / "server" / "pyproject.toml").read_text(encoding="utf-8")
    block = re.search(r"(?ms)^dependencies\s*=\s*\[.*?^\]", text)
    return block.group(0) if block else re.sub(r'(?m)^version\s*=.*$', "", text)


def _run(argv: List[str], cwd: Path, timeout: int, env: Optional[Dict[str, str]] = None) -> None:
    try:
        done = subprocess.run(
            argv, cwd=str(cwd), env=env, timeout=timeout,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
    except subprocess.TimeoutExpired:
        raise UpdateError("超过 %d 秒没有完成" % timeout)
    except OSError as exc:
        raise UpdateError(str(exc))
    if done.returncode != 0:
        output = done.stdout.decode("utf-8", "replace").strip()
        log.error("命令失败（%d）：%s\n%s", done.returncode, " ".join(argv), output)
        raise UpdateError(output.splitlines()[-1][:300] if output else "退出码 %d" % done.returncode)


def _pip_install(update: PendingUpdate) -> None:
    env = dict(os.environ)
    if update.http_proxy:
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[name] = update.http_proxy
    _run([sys.executable, "-m", "pip", "install", "-e", str(update.root / "server")],
         update.root, PIP_TIMEOUT, env)


def _verify(update: PendingUpdate) -> None:
    code = (
        "import sys, pathlib, syncoj_server, syncoj_server.main\n"
        "here = pathlib.Path(syncoj_server.__file__).resolve()\n"
        "root = pathlib.Path(sys.argv[2]).resolve()\n"
        "sys.exit(0 if syncoj_server.__version__ == sys.argv[1] and root in here.parents else '载入的不是新版本')\n"
    )
    _run([sys.executable, "-c", code, update.version, str(update.root)], update.work, VERIFY_TIMEOUT)


def apply_update(update: PendingUpdate) -> bool:
    """把 ``new/`` 换进程序目录；任何一步失败都换回旧文件。旧文件留在 ``old/``。"""
    root, new, old = update.root, update.work / "new", update.work / "old"
    swapped: List[str] = []
    pip_ran = False
    error: Optional[str] = None
    try:
        if old.exists():
            shutil.rmtree(str(old))
        old.mkdir()
        for name in sorted(item.name for item in new.iterdir()):
            # 先记下再动手：改名到一半失败时，这一项也要能换回去
            swapped.append(name)
            if (root / name).exists():
                os.rename(str(root / name), str(old / name))
            os.rename(str(new / name), str(root / name))
        # 旧式可编辑安装靠这个目录认包；它不在发布包里
        for info in (old / "server").glob("*.egg-info"):
            shutil.copytree(str(info), str(root / "server" / info.name))
        if _requirements(old) != _requirements(root):
            pip_ran = True
            try:
                _pip_install(update)
            except UpdateError as exc:
                raise UpdateError("安装依赖失败：%s" % exc.detail)
        try:
            _verify(update)
        except UpdateError as exc:
            raise UpdateError("新版本载入失败：%s" % exc.detail)
    except (UpdateError, OSError) as exc:
        error = getattr(exc, "detail", None) or str(exc)
        log.error("更新到 %s 失败，换回 %s：%s", update.version, update.previous, error)
        _roll_back(root, new, old, swapped)
        if pip_ran:
            try:
                _pip_install(update)
            except UpdateError as again:
                log.error("恢复旧依赖失败：%s", again.detail)
    _write_json(update.work / RESULT_NAME, {
        "version": update.version,
        "previous": update.previous,
        "ok": error is None,
        "error": error,
        "finished_at": iso_utc(utcnow()),
    })
    shutil.rmtree(str(new), ignore_errors=True)
    _unlink(update.work / PACKAGE_NAME)
    if error is None:
        log.warning("已更新到 %s（旧文件在 %s）", update.version, old)
    return error is None


def _roll_back(root: Path, new: Path, old: Path, swapped: List[str]) -> None:
    for name in reversed(swapped):
        if (old / name).exists():
            if (root / name).exists():
                os.rename(str(root / name), str(new / name))
            os.rename(str(old / name), str(root / name))
        elif not (new / name).exists() and (root / name).exists():
            # 旧版本里没有的新文件：拿走
            os.rename(str(root / name), str(new / name))


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def restart_argv(argv: List[str]) -> List[str]:
    return [sys.executable, "-m", "syncoj_server.cli"] + list(argv)


def _write_json(path: Path, value: Dict[str, Any]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(str(temporary), str(path))


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


# --------------------------------------------------------------------------- #
# 运行期状态
# --------------------------------------------------------------------------- #


class Updater:
    """一个进程一份，挂在 ``AppContext`` 上。检查与安装互斥。"""

    def __init__(self, root: Optional[Path] = None, lines_cache: Optional[Path] = None) -> None:
        self._root = root if root is not None else keys.repo_root()
        self._lock = threading.Lock()
        self.phase = "idle"
        self.downloaded = 0
        self.total: Optional[int] = None
        self.latest: Optional[Release] = None
        self.checked_at: Optional[datetime] = None
        self.error: Optional[str] = None
        #: 安装包已下载并校验过的那个版本，以及它是从哪条线路下的
        self.ready: Optional[str] = None
        self.route: Optional[str] = None
        #: ``cli serve`` 挂上来的"请 uvicorn 退出"。没有它就没人在退出后换文件
        self.request_exit: Optional[Callable[[], None]] = None
        #: 解好包、等 uvicorn 退出后安装的那一份
        self.pending: Optional[PendingUpdate] = None
        self._auto_tried_at: Optional[datetime] = None
        self.routes = Routes(lines_cache)

    # ---- 查询 ----

    def last_result(self) -> Optional[Dict[str, Any]]:
        return _read_json(self._root / WORK_DIR / RESULT_NAME) if self._root else None

    def available(self) -> Optional[Release]:
        """比当前新的那个版本；没有就是 ``None``。"""
        latest = self.latest
        if latest is not None and version_key(latest.version) > version_key(__version__):
            return latest
        return None

    def install_blocker(self, ctx) -> Optional[str]:
        """这台服务端为什么不能自己装更新；``None`` = 能装。"""
        root = self._root
        if root is None:
            return "服务端不是从部署包目录运行的"
        if (root / ".git").exists():
            return "程序目录是 git 检出，请用 git 更新"
        if self.request_exit is None:
            return "服务端不是用 algogauge-server serve 启动的"
        if not os.access(str(root), os.W_OK):
            return "服务端账号对程序目录没有写权限"
        # 整个子目录会被换掉：里面不能有这台服务端自己的数据
        for label, path in (("数据目录", ctx.settings.data_root), ("密钥目录", ctx.settings.key_dir),
                            ("备份目录", ctx.settings.backup_dir),
                            ("发布签名私钥", ctx.settings.release_signing_key),
                            ("Python 环境", Path(sys.prefix))):
            if path is None:
                continue
            try:
                inside = Path(path).resolve().relative_to(root.resolve()).parts
            except ValueError:
                continue
            if not inside or inside[0] in ("server", "agent", "web", "docs", "scripts", ".github"):
                return "%s在程序目录的 %s 里，会被更新覆盖" % (label, "/".join(inside) or ".")
        return None

    # ---- 动作 ----

    def forget(self) -> None:
        """更新来源换了：旧来源上看到的版本不作数。"""
        self.latest = self.checked_at = self.error = self.ready = self.route = None

    def check(self, settings: Dict[str, Any]) -> None:
        """问一次更新来源。失败记进 ``error``，不抛。"""
        with self._lock:
            if self.phase != "idle":
                return
            self.phase = "checking"
        try:
            self.routes.refresh(settings, _open)
            self.latest = fetch_latest(settings, self.routes)
            self.error = None
        except UpdateError as exc:
            self.error = exc.detail
            log.warning("%s", exc.detail)
        except Exception as exc:  # 畸形响应的兜底：不能让 phase 卡在 checking
            self.error = "检查更新失败：%s" % exc
            log.exception("检查更新失败")
        finally:
            self.checked_at = utcnow()
            self.phase = "idle"

    def install(self, ctx, settings: Dict[str, Any], by: Optional[str]) -> bool:
        """下载（下好了就跳过）、校验、解包，然后请服务端退出去安装。``False`` = 已经有一个在进行。"""
        return self._start(ctx, settings, by, install=True)

    def _start(self, ctx, settings: Dict[str, Any], by: Optional[str], install: bool) -> bool:
        release = self.available()
        blocker = self.install_blocker(ctx)
        if release is None or blocker is not None:
            raise UpdateError(blocker or "没有可安装的新版本")
        with self._lock:
            if self.phase != "idle":
                return False
            self.phase = "downloading"
            self.downloaded, self.total, self.error = 0, None, None
        threading.Thread(
            target=self._install, args=(ctx, settings, release, by, install), name="self-update", daemon=True
        ).start()
        return True

    def _install(self, ctx, settings: Dict[str, Any], release: Release, by: Optional[str],
                 install: bool) -> None:
        assert self._root is not None
        work = self._root / WORK_DIR
        package = work / PACKAGE_NAME
        try:
            work.mkdir(mode=0o700, exist_ok=True)
            # 服务端重启过也不必重下：同一个文件，sha256 对得上就能用
            if not _matches(package, release.sha256):
                self.ready = None
                self.routes.refresh(settings, _open)
                self.route = download_package(release, settings, package, self._progress, self.routes)
            self.ready = release.version
            if not install:
                self._auto_tried_at = None
                self.phase = "idle"
                return
            shutil.rmtree(str(work / "new"), ignore_errors=True)
            (work / "new").mkdir()
            unpack(package, release.version, work / "new")
            if by is None:
                with ctx.db.session() as session:
                    current = load_settings(session)
                    reason = auto_blocker(session, current)
                    still_auto = current["mode"] == "auto"
                if reason or not still_auto:
                    # 这期间开了场次，或者自动更新被关掉了：这次不装
                    log.info("暂不安装更新：%s", reason or "自动更新已关闭")
                    self._auto_tried_at = None
                    self.phase = "idle"
                    return
            with ctx.db.session() as session:
                session.add(EventLog(
                    level="warning",
                    category="self_update",
                    message="服务端更新：%s → %s（%s），正在重启" % (__version__, release.version, by or "自动"),
                    meta_json=json.dumps(
                        {"by": by, "from": __version__, "to": release.version, "sha256": release.sha256},
                        ensure_ascii=False,
                    ),
                ))
            _write_json(work / RESUME_NAME, {"local_judge": ctx.local_judge.running()})
            self.pending = PendingUpdate(
                root=self._root, version=release.version, previous=__version__,
                http_proxy=settings["proxy_url"] if settings["proxy_mode"] == "http" else "",
            )
            self.phase = "restarting"
            assert self.request_exit is not None
            self.request_exit()
        except Exception as exc:
            self.pending = None
            self.error = exc.detail if isinstance(exc, UpdateError) else "更新失败：%s" % exc
            log.error("更新到 %s 失败：%s", release.version, self.error)
            self.routes.forget_ranking()
            # 没下完的、解不开的都不留
            self.ready = None
            _unlink(package)
            self.phase = "idle"

    def _progress(self, done: int, total: Optional[int]) -> None:
        self.downloaded, self.total = done, total

    def resume(self, ctx) -> None:
        """重启之后：把更新前在跑的本机评测机拉起来，并把安装结果记进审计。"""
        if self._root is None:
            return
        path = self._root / WORK_DIR / RESUME_NAME
        state = _read_json(path)
        if state is None:
            return
        try:
            path.unlink()
        except OSError:
            log.exception("删不掉 %s", path)
            return
        result = self.last_result()
        if result is not None and not result.get("ok"):
            with ctx.db.session() as session:
                session.add(EventLog(
                    level="error",
                    category="self_update",
                    message="服务端更新到 %s 失败，已换回 %s：%s"
                            % (result.get("version"), result.get("previous"), result.get("error")),
                ))
        if state.get("local_judge"):
            ctx.local_judge.start(ctx)

    # ---- 自动 ----

    def tick(self, ctx) -> None:
        """后台循环的一轮：到点检查；有新版本就先下载好，``auto`` 且空闲时安装。场次进行中默认整轮跳过。"""
        with ctx.db.session() as session:
            settings = load_settings(session)
            paused = not settings["during_contest"] and contest_reason(session) is not None
            busy = auto_blocker(session, settings)
        if settings["mode"] == "off" or paused:
            return
        interval = RETRY_INTERVAL if self.error else CHECK_INTERVAL
        if self.checked_at is None or utcnow() - self.checked_at >= interval:
            self.check(settings)
        release = self.available()
        if release is None or self.install_blocker(ctx):
            return
        install = settings["mode"] == "auto" and not busy
        if not install and self.ready == release.version:
            return
        if self._auto_tried_at == self.checked_at:
            return  # 这次检查之后试过了：等下一次检查再试，不反复下载
        failed = self.last_result()
        if install and failed is not None and not failed.get("ok") and failed.get("version") == release.version:
            return  # 装过一次、换回来了：同一个版本不自动重试
        self._auto_tried_at = self.checked_at
        self._start(ctx, settings, None, install)
