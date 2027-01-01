"""服务端自更新（§7.6）：设置、检查、校验、比赛期间暂停、换文件与回退。"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import sys
import tarfile
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from syncoj_server import __version__
from syncoj_server.models import Contest, EventLog, RuntimeSetting, utcnow
from syncoj_server.services import self_update
from syncoj_server.services.self_update import PendingUpdate, UpdateError, Updater
from syncoj_server.services.update_routes import LINES_URL, Routes

REPO_ROOT = Path(__file__).resolve().parents[2]
URL = "/api/v1/admin/update"
SETTINGS_URL = "/api/v1/admin/settings/update"
NEW = "99.0.0"


def _settings(**changes) -> dict:
    return {**self_update.DEFAULTS, **changes}


#: 用例自己的线路清单：内置的那份内容会变
MIRRORS = ("https://a.example.cn/", "https://b.example.cn/")
LINES = json.dumps({
    "schema": 1, "version": 5, "sources": [
        {"id": "site", "name": "官网", "bases": {"file": "https://www.muyangplus.top/dl/"}, "mirrors": []},
        {"id": "github", "name": "GitHub", "bases": {"release": "https://github.com/"}, "mirrors": [
            {"id": prefix[8:-1], "name": prefix[8], "urls": {"release": prefix + "{url}"}} for prefix in MIRRORS
        ]},
    ],
})
GITHUB_PACKAGE = "https://github.com/muyangplus/algogauge/releases/download/v%s/algogauge-%s.tar.gz" % (NEW, NEW)


def _package(version: str = NEW, extra=(), top: str = "") -> bytes:
    raw = io.BytesIO()
    files = {
        "server/syncoj_server/__init__.py": '__version__ = "%s"\n' % version,
        "server/pyproject.toml": 'version = "%s"\ndependencies = []\n' % version,
        "web/dist/index.html": "new",
        "README.md": "new",
    }
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for name, text in files.items():
            info = tarfile.TarInfo("%s/%s" % (top or "algogauge-%s" % version, name))
            info.size = len(text.encode())
            archive.addfile(info, io.BytesIO(text.encode()))
        for info in extra:
            archive.addfile(info, io.BytesIO(b"x" * info.size))
    return raw.getvalue()


def _api(version: str = NEW, sha256: str = "a" * 64, **changes) -> dict:
    return {
        "tag_name": "v" + version, "draft": False, "prerelease": False,
        "html_url": "https://example.test/r", "published_at": "2027-01-02T03:04:05Z",
        "body": "### 新功能\n\n- 甲\n\n<!-- syncoj:deploy -->\n## 部署",
        "assets": [{
            "name": "algogauge-%s.tar.gz" % version,
            "browser_download_url": GITHUB_PACKAGE.replace(NEW, version),
            "digest": "sha256:" + sha256,
        }],
        **changes,
    }


class _Web:
    """替掉 ``_open``：地址 -> 内容，并记下访问过哪些地址。"""

    def __init__(self, monkeypatch, pages: dict) -> None:
        self.pages, self.seen = pages, []
        monkeypatch.setattr(self_update, "_open", self)

    def __call__(self, url, settings, headers=None, timeout=None):
        if url == LINES_URL and url not in self.pages:
            raise OSError("没有清单")
        self.seen.append(url)
        if url not in self.pages:
            raise OSError("连不上 %s" % url)
        body = self.pages[url]
        response = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
        response.headers = {}  # type: ignore[attr-defined]
        return response


LIST = "https://api.github.com/repos/muyangplus/algogauge/releases?per_page=30"


@pytest.fixture(autouse=True)
def _no_release_keys(monkeypatch) -> None:
    """这里测没有公钥可验的来源；签名清单在 ``test_self_update_signed.py``。"""
    monkeypatch.setattr(self_update, "release_keys", lambda: [])


# ---- 设置 ----


def test_要管理员(client: TestClient) -> None:
    assert client.get(URL).status_code == 401
    assert client.get(URL + "/changelog").status_code == 401
    assert client.put(SETTINGS_URL, json={}).status_code == 401
    assert client.post(URL + "/check").status_code == 401
    assert client.post(URL + "/install", json={"version": NEW}).status_code == 401


def test_默认自动更新_比赛过程中暂停(client: TestClient, admin_headers: dict) -> None:
    body = client.get(URL, headers=admin_headers).json()
    assert body["settings"] == self_update.DEFAULTS
    assert body["settings"]["mode"] == "auto" and body["settings"]["during_contest"] is False
    assert body["current_version"] == __version__


def test_保存设置_审计不写代理地址(app, client: TestClient, admin_headers: dict) -> None:
    wanted = _settings(mode="download", source="school/fork", proxy_mode="http",
                       proxy_url="http://user:secret@10.0.0.1:7890")
    response = client.put(SETTINGS_URL, json=wanted, headers=admin_headers)
    assert response.status_code == 200, response.text
    assert client.get(URL, headers=admin_headers).json()["settings"] == wanted
    with app.state.ctx.db.session() as session:
        event = session.execute(
            select(EventLog).where(EventLog.category == "self_update_settings")
        ).scalar_one()
        assert "school/fork" in event.message
        assert "secret" not in event.message + event.meta_json


@pytest.mark.parametrize("bad", [
    {"source": "不是仓库"},
    {"source": "http://plain.test/releases"},
    {"source": "github", "proxy_mode": "mirror", "proxy_url": ""},
    {"source": "github", "proxy_mode": "mirror", "proxy_url": "ftp://x"},
    {"proxy_mode": "http", "proxy_url": "socks5://x:1"},
    {"source": "site", "channel": "beta"},
])
def test_不合法的设置被拒(client: TestClient, admin_headers: dict, bad: dict) -> None:
    assert client.put(SETTINGS_URL, json=_settings(**bad), headers=admin_headers).status_code == 400


@pytest.mark.parametrize("old", [
    {"proxy_mode": "auto", "proxy_url": ""},
    {"proxy_mode": "direct", "proxy_url": ""},
    {"proxy_mode": "mirror", "proxy_url": "https://gh-proxy.org/"},
    {"proxy_mode": "mirror", "proxy_url": "https://mirror.school.test/"},
    {"proxy_mode": "http", "proxy_url": "http://127.0.0.1:7890"},
])
def test_以前保存的设置_升级后照旧(app, old: dict) -> None:
    """0.14.0-beta1 及以前写进库里的样子：来源是写全的官方仓库。"""
    saved = {"mode": "download", "channel": "stable", "during_contest": True, **old}
    with app.state.ctx.db.session() as session:
        # 指定过线路的不会多出一条官网
        official = "auto" if old["proxy_mode"] == "auto" else "github"
        # muyangplus/syncoj 是仓库改名前的写法
        for source, expected in (
            ("muyangplus/algogauge", official), ("muyangplus/syncoj", official), ("school/fork", "school/fork"),
        ):
            session.merge(RuntimeSetting(
                key=self_update.SETTING_KEY, value=json.dumps({**saved, "source": source})))
            session.flush()
            assert self_update.load_settings(session) == {**saved, "source": expected}


def test_库里的设置坏了按关闭处理(app) -> None:
    with app.state.ctx.db.session() as session:
        session.add(RuntimeSetting(key=self_update.SETTING_KEY, value="{坏"))
        session.flush()
        assert self_update.load_settings(session)["mode"] == "off"


# ---- 检查 ----


def test_取最高的正式版_带回中间各版的更新内容(monkeypatch) -> None:
    _Web(monkeypatch, {LIST: [
        _api("98.0.0"), _api(NEW), _api("99.1.0", prerelease=True), _api("99.2.0", draft=True),
        _api("0.0.1"), {**_api("1"), "tag_name": "nightly"},
    ]})
    release = self_update.fetch_latest(_settings())
    assert release.version == NEW
    assert [entry.version for entry in release.changelog] == [NEW, "98.0.0"]
    assert release.changelog[0].notes == "### 新功能\n\n- 甲"


def test_没有_digest_时用_SHA256SUMS(monkeypatch) -> None:
    item = _api()
    del item["assets"][0]["digest"]
    item["assets"].append({"name": "SHA256SUMS", "browser_download_url": "https://example.test/sums"})
    _Web(monkeypatch, {LIST: [item], "https://example.test/sums":
         ("%s  install.py\n%s  algogauge-%s.tar.gz\n" % ("b" * 64, "c" * 64, NEW)).encode()})
    assert self_update.fetch_latest(_settings()).sha256 == "c" * 64


@pytest.mark.parametrize("page", [
    [], {"message": "x"}, ["x"], b"<html>", [_api(assets=[])], [_api(sha256="短")],
])
def test_来源回了别的东西_报错不崩(monkeypatch, page) -> None:
    _Web(monkeypatch, {LIST: page})
    updater = Updater(root=None)
    updater.check(_settings())
    assert updater.error and updater.phase == "idle" and updater.latest is None


def test_镜像只搬安装包_搬错会被挡下(monkeypatch, tmp_path: Path) -> None:
    package = _package()
    mirrored = "https://mirror.test/" + GITHUB_PACKAGE
    settings = _settings(source="github", proxy_mode="mirror", proxy_url="https://mirror.test/")
    web = _Web(monkeypatch, {
        LIST: [_api(sha256=hashlib.sha256(package).hexdigest())], mirrored: package,
    })
    release = self_update.fetch_latest(settings)
    self_update.download_package(release, settings, tmp_path / "p")
    assert web.seen == [LIST, mirrored]
    web.pages[mirrored] = package + b"!"
    with pytest.raises(UpdateError, match="sha256"):
        self_update.download_package(release, settings, tmp_path / "p")


def test_自动线路_不通就换镜像(monkeypatch, tmp_path: Path) -> None:
    package = _package()
    first, second = (prefix + GITHUB_PACKAGE for prefix in MIRRORS)
    web = _Web(monkeypatch, {
        LIST: [_api(sha256=hashlib.sha256(package).hexdigest())], first: b"<html>", second: package,
    })
    routes = Routes(builtin=LINES)
    release = self_update.fetch_latest(_settings(), routes)
    assert self_update.download_package(release, _settings(), tmp_path / "p", routes=routes) == "b.example.cn"
    assert (tmp_path / "p").read_bytes() == package
    # 回错误页的那条不算测通，排在后面，没轮到它下载
    assert web.seen.count(first) == 1


class _Response(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200, **headers) -> None:
        super().__init__(body)
        self.status = status
        self.headers = {key.replace("_", "-"): value for key, value in headers.items()}


def _release(package: bytes) -> self_update.Release:
    return self_update.Release(
        version=NEW, package_url=GITHUB_PACKAGE, sha256=hashlib.sha256(package).hexdigest())


@pytest.fixture()
def unranked(monkeypatch) -> Routes:
    """不比速度，照清单先后。"""
    routes = Routes(builtin=LINES)
    monkeypatch.setattr(routes, "rank", lambda ways, measure: ways)
    return routes


def test_断了换一条_从断的地方接着下(monkeypatch, tmp_path: Path, unranked: Routes) -> None:
    package, asked = _package(), []

    def fake(url, settings, headers=None, timeout=None):
        asked.append((url, headers))
        if len(asked) == 1:
            return _Response(package[:100], Content_Length=str(len(package)))
        return _Response(package[100:], 206, Content_Length=str(len(package) - 100),
                         Content_Range="bytes 100-%d/%d" % (len(package) - 1, len(package)))

    monkeypatch.setattr(self_update, "_open", fake)
    seen = []
    host = self_update.download_package(
        _release(package), _settings(), tmp_path / "p", lambda *args: seen.append(args), unranked)
    assert host == "a.example.cn" and (tmp_path / "p").read_bytes() == package
    assert asked == [(GITHUB_PACKAGE, {}), (MIRRORS[0] + GITHUB_PACKAGE, {"Range": "bytes=100-"})]
    assert seen[-1] == (len(package), len(package))
    # 断掉的那条先歇着
    assert [way["id"] for way in unranked.ways(_settings(), {"github": GITHUB_PACKAGE})] == [
        "github/a.example.cn", "github/b.example.cn"]


def test_前一条给的是假的_接上后校验不过就从头再下(monkeypatch, tmp_path: Path, unranked: Routes) -> None:
    package, asked = _package(), []

    def fake(url, settings, headers=None, timeout=None):
        asked.append(headers)
        if len(asked) == 1:
            return _Response(b"x" * 100, Content_Length=str(len(package)))
        if headers:
            return _Response(package[100:], 206, Content_Range="bytes 100-")
        return _Response(package)

    monkeypatch.setattr(self_update, "_open", fake)
    self_update.download_package(_release(package), _settings(), tmp_path / "p", routes=unranked)
    assert (tmp_path / "p").read_bytes() == package
    assert asked == [{}, {"Range": "bytes=100-"}, {}]


def test_镜像不认_Range_就从头写(monkeypatch, tmp_path: Path, unranked: Routes) -> None:
    package, asked = _package(), []

    def fake(url, settings, headers=None, timeout=None):
        asked.append(headers)
        return _Response(package[:100] if len(asked) == 1 else package, Content_Length=str(len(package)))

    monkeypatch.setattr(self_update, "_open", fake)
    self_update.download_package(_release(package), _settings(), tmp_path / "p", routes=unranked)
    assert (tmp_path / "p").read_bytes() == package and len(asked) == 2


class _Slow(_Response):
    """每读一次过 ``step`` 秒，一次给 ``size`` 字节。"""

    clock = 0.0
    step, size = 1.0, 1024

    def read1(self, _size=-1):
        _Slow.clock += self.step
        return super().read(self.size)


def test_太慢就换_只有一条时不嫌慢(monkeypatch, tmp_path: Path, unranked: Routes) -> None:
    package = b"\x1f\x8b" + b"x" * 30000
    monkeypatch.setattr(_Slow, "clock", 0.0)
    monkeypatch.setattr(self_update.time, "monotonic", lambda: _Slow.clock)
    monkeypatch.setattr(self_update, "_open", lambda url, *args: (
        _Slow if url == GITHUB_PACKAGE else _Response)(package))
    assert self_update.download_package(
        _release(package), _settings(), tmp_path / "p", routes=unranked) == "a.example.cn"
    direct = _settings(source="github", proxy_mode="direct")
    assert self_update.download_package(
        _release(package), direct, tmp_path / "p", routes=Routes(builtin=LINES)) == "github.com"


def test_别的都不通_回到最快的那条慢的下完(monkeypatch, tmp_path: Path, unranked: Routes) -> None:
    package, asked = b"\x1f\x8b" + b"x" * 200000, []
    speeds = {GITHUB_PACKAGE: 1024, MIRRORS[0] + GITHUB_PACKAGE: 4096}

    class Paced(_Slow):
        def __init__(self, url: str) -> None:
            super().__init__(package)
            self.size = speeds[url]

    def fake(url, settings, headers=None, timeout=None):
        asked.append(url)
        if url not in speeds:
            raise OSError("连不上")
        return Paced(url)

    monkeypatch.setattr(_Slow, "clock", 0.0)
    monkeypatch.setattr(self_update.time, "monotonic", lambda: _Slow.clock)
    monkeypatch.setattr(self_update, "_open", fake)
    settings = _settings(source="github")
    assert self_update.download_package(
        _release(package), settings, tmp_path / "p", routes=unranked) == "a.example.cn"
    assert [url.split("/")[2] for url in asked] == ["github.com", "a.example.cn", "b.example.cn", "a.example.cn"]
    assert (tmp_path / "p").read_bytes() == package


def test_测速_到点没下完按已下到的算(monkeypatch) -> None:
    probe = Routes(builtin=LINES).lines()["probe"]
    monkeypatch.setattr(_Slow, "clock", 0.0)
    monkeypatch.setattr(self_update.time, "monotonic", lambda: _Slow.clock)
    measure = self_update._measure(_settings())
    # 官网每条连接 128 KB/s：256 KB 用 2 秒，不能当成连不上
    monkeypatch.setattr(_Slow, "size", 128 * 1024)
    monkeypatch.setattr(self_update, "_open", lambda *args: _Slow(b"\x1f\x8b" + b"x" * 999999))
    assert measure("https://site.test/p", None, probe) == pytest.approx(128 * 1024)
    monkeypatch.setattr(_Slow, "size", 16 * 1024)
    assert measure("https://slow.test/p", None, probe) == pytest.approx(16 * 1024)
    monkeypatch.setattr(self_update, "_open", lambda *args: _Slow(b"<html>" + b"x" * 999999))
    assert measure("https://error.test/p", None, probe) == 0


def test_自建来源不走公共镜像(monkeypatch, tmp_path: Path) -> None:
    source = "https://mirror.example/latest.json"
    web = _Web(monkeypatch, {source: _api()})
    for extra in ({}, {"proxy_mode": "mirror", "proxy_url": "https://gh-proxy.com/"}):
        settings = _settings(source=source, **extra)
        release = self_update.fetch_latest(settings)
        with pytest.raises(UpdateError):
            self_update.download_package(release, settings, tmp_path / "p")
    assert not [url for url in web.seen if "gh-proxy" in url or url == LINES_URL]


def test_https_不许被转到明文地址() -> None:
    import urllib.request

    request = urllib.request.Request("https://example.test/a")
    with pytest.raises(UpdateError):
        self_update._HttpsStaysHttps().redirect_request(request, None, 302, "", {}, "http://example.test/b")


# ---- 解包 ----


def _member(name: str, **attrs) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    for key, value in attrs.items():
        setattr(info, key, value)
    return info


@pytest.mark.parametrize("extra", [
    _member("algogauge-%s/../x" % NEW, size=1),
    _member("/etc/x", size=1),
    _member("别处/x", size=1),
    _member("algogauge-%s/.key/release-key.pem" % NEW, size=1),
    _member("algogauge-%s/link" % NEW, type=tarfile.SYMTYPE, linkname="/etc"),
])
def test_不安全的包被拒(tmp_path: Path, extra: tarfile.TarInfo) -> None:
    (tmp_path / "p").write_bytes(_package(extra=[extra]))
    with pytest.raises(UpdateError):
        self_update.unpack(tmp_path / "p", NEW, tmp_path / "out")


@pytest.mark.parametrize("name", ["algogauge", "syncoj"])
def test_新旧两个名字的包都能解(tmp_path: Path, name: str) -> None:
    (tmp_path / "p").write_bytes(_package(top="%s-%s" % (name, NEW)))
    self_update.unpack(tmp_path / "p", NEW, tmp_path / "out")
    assert (tmp_path / "out" / "README.md").is_file()


def test_一个包里混着两个顶层目录被拒(tmp_path: Path) -> None:
    (tmp_path / "p").write_bytes(_package(extra=[_member("syncoj-%s/x" % NEW, size=1)]))
    with pytest.raises(UpdateError, match="不该出现"):
        self_update.unpack(tmp_path / "p", NEW, tmp_path / "out")


@pytest.mark.parametrize("names, used", [
    (["syncoj", "algogauge"], "algogauge"), (["syncoj"], "syncoj"),
])
def test_发布里有新名的包就用它_没有才用旧名的(monkeypatch, names, used) -> None:
    item = _api()
    item["assets"] = [
        {"name": "%s-%s.tar.gz" % (name, NEW), "browser_download_url": "https://example.test/" + name,
         "digest": "sha256:" + name[0].replace("s", "b") * 64} for name in names
    ]
    _Web(monkeypatch, {LIST: [item]})
    release = self_update.fetch_latest(_settings())
    assert release.package_url == "https://example.test/" + used
    assert release.sha256 == ("a" if used == "algogauge" else "b") * 64


def test_包里版本对不上被拒(tmp_path: Path) -> None:
    (tmp_path / "p").write_bytes(_package("1.0.0", top="algogauge-" + NEW))
    with pytest.raises(UpdateError, match="版本号"):
        self_update.unpack(tmp_path / "p", NEW, tmp_path / "out")


# ---- 换文件 ----


@pytest.fixture()
def tree(tmp_path: Path) -> PendingUpdate:
    root = tmp_path / "app"
    for name, text in {
        "server/syncoj_server/__init__.py": '__version__ = "1.0.0"\n',
        "server/pyproject.toml": 'version = "1.0.0"\ndependencies = []\n',
        "server/syncoj_server.egg-info/PKG-INFO": "x",
        "README.md": "old", ".key/release-key.pem": "私钥", "runtime/server/syncoj.db": "库",
    }.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    update = PendingUpdate(root=root, version=NEW, previous="1.0.0")
    update.work.mkdir()
    (update.work / "p").write_bytes(_package())
    self_update.unpack(update.work / "p", NEW, update.work / "new")
    return update


def _snapshot(root: Path) -> dict:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file() and self_update.WORK_DIR not in path.parts
    }


def test_换成新版本_自己的数据不动(tree: PendingUpdate, monkeypatch) -> None:
    monkeypatch.setattr(self_update, "_verify", lambda update: None)
    monkeypatch.setattr(self_update, "_pip_install", lambda update: pytest.fail("依赖没变不该重装"))
    assert self_update.apply_update(tree)
    after = _snapshot(tree.root)
    assert after["README.md"] == b"new" and NEW.encode() in after["server/syncoj_server/__init__.py"]
    assert after[".key/release-key.pem"].decode() == "私钥"
    assert after["runtime/server/syncoj.db"].decode() == "库"
    assert "server/syncoj_server.egg-info/PKG-INFO" in after
    assert Updater(root=tree.root).last_result()["ok"] is True


def test_新版本载入失败_原样换回(tree: PendingUpdate) -> None:
    """假包里没有 ``syncoj_server.main``，真的 ``_verify`` 必须不放行。"""
    before = _snapshot(tree.root)
    assert not self_update.apply_update(tree)
    assert _snapshot(tree.root) == before
    result = Updater(root=tree.root).last_result()
    assert result["ok"] is False and "载入失败" in result["error"]


def test_依赖变了才重装_装不上就换回并恢复依赖(tree: PendingUpdate, monkeypatch) -> None:
    (tree.work / "new/server/pyproject.toml").write_text("dependencies = ['x']\n", encoding="utf-8")
    before, seen = _snapshot(tree.root), []

    def pip(update):
        seen.append((update.root / "README.md").read_text())
        if len(seen) == 1:
            raise UpdateError("没有网络")

    monkeypatch.setattr(self_update, "_pip_install", pip)
    assert not self_update.apply_update(tree)
    assert seen == ["new", "old"] and _snapshot(tree.root) == before


def test_改名改到一半失败也能换回(tree: PendingUpdate, monkeypatch) -> None:
    before, rename, calls = _snapshot(tree.root), self_update.os.rename, []

    def flaky(source, target):
        calls.append(source)
        if len(calls) == 4:
            raise OSError("磁盘错误")
        rename(source, target)

    monkeypatch.setattr(self_update.os, "rename", flaky)
    assert not self_update.apply_update(tree)
    assert _snapshot(tree.root) == before


# ---- 自动 ----


PACKAGE_URL = GITHUB_PACKAGE


@pytest.fixture()
def web(monkeypatch) -> _Web:
    package = _package()
    return _Web(monkeypatch, {
        LIST: [_api(sha256=hashlib.sha256(package).hexdigest())], PACKAGE_URL: package,
    })


@pytest.fixture()
def updater(app, tmp_path: Path, web: _Web, monkeypatch) -> Updater:
    root = tmp_path / "app"
    root.mkdir()
    value = Updater(root=root)
    value.routes = Routes(builtin=LINES)
    # 比速度也会取安装包，这里数的是下载次数
    monkeypatch.setattr(value.routes, "rank", lambda ways, measure: ways)
    value.exits = []  # type: ignore[attr-defined]
    value.request_exit = lambda: value.exits.append(1)  # type: ignore[attr-defined]
    app.state.ctx.updater = value
    return value


def _wait() -> None:
    import threading

    for thread in threading.enumerate():
        if thread.name == "self-update":
            thread.join(20)


def _contest(ctx, **fields) -> None:
    with ctx.db.session() as session:
        session.add(Contest(slug="c", name="模拟赛", **fields))


def _save(ctx, **changes) -> None:
    with ctx.db.session() as session:
        self_update.save_settings(session, _settings(**changes))


def test_空闲时自动装_服务退出后才换文件(app, updater: Updater) -> None:
    updater.tick(app.state.ctx)
    _wait()
    assert updater.error is None
    assert updater.phase == "restarting" and updater.exits == [1]
    assert updater.pending is not None and updater.pending.version == NEW
    assert not (updater.pending.root / "server").exists()


@pytest.mark.parametrize("fields", [
    {"status": "running"}, {"status": "frozen"},
    {"status": "draft", "starts_at": utcnow() + timedelta(hours=1)},
    # 到点了还没点「进行中」
    {"status": "draft", "starts_at": utcnow() - timedelta(minutes=5)},
    {"status": "draft", "starts_at": utcnow() - timedelta(hours=3), "ends_at": utcnow() + timedelta(hours=1)},
])
def test_比赛过程中默认不检查也不装(app, updater: Updater, fields: dict) -> None:
    _contest(app.state.ctx, **fields)
    updater.tick(app.state.ctx)
    _wait()
    assert updater.checked_at is None and updater.pending is None
    _save(app.state.ctx, during_contest=True)
    updater.tick(app.state.ctx)
    _wait()
    assert updater.pending is not None


def test_早就过了时间的草稿不挡更新(app, updater: Updater) -> None:
    _contest(app.state.ctx, status="draft", starts_at=utcnow() - timedelta(days=3))
    updater.tick(app.state.ctx)
    _wait()
    assert updater.pending is not None


def test_下载期间开了场次_这次不装(app, updater: Updater, monkeypatch) -> None:
    unpack = self_update.unpack

    def slow(*args):
        unpack(*args)
        _contest(app.state.ctx, status="running")

    monkeypatch.setattr(self_update, "unpack", slow)
    updater.tick(app.state.ctx)
    _wait()
    assert updater.pending is None and updater.phase == "idle" and updater.exits == []


def test_关闭时不联网(app, updater: Updater, web: _Web) -> None:
    _save(app.state.ctx, mode="off")
    updater.tick(app.state.ctx)
    _wait()
    assert web.seen == [] and updater.checked_at is None


def test_只下载_不安装_点安装时不再重下(app, updater: Updater, web: _Web) -> None:
    ctx = app.state.ctx
    _save(ctx, mode="download")
    for _ in range(3):
        updater.tick(ctx)
        _wait()
    assert updater.ready == NEW and updater.route == "github.com"
    assert updater.pending is None and web.seen == [LIST, PACKAGE_URL]
    # 服务端重启过：内存里的状态没了，文件还在
    updater.ready = None
    assert updater.install(ctx, _settings(), "admin")
    _wait()
    assert updater.pending is not None and web.seen == [LIST, PACKAGE_URL]


def test_放着的安装包被改过就重下(app, updater: Updater, web: _Web) -> None:
    ctx = app.state.ctx
    _save(ctx, mode="download")
    updater.tick(ctx)
    _wait()
    (updater._root / self_update.WORK_DIR / self_update.PACKAGE_NAME).write_bytes(b"x")
    updater.install(ctx, _settings(), "admin")
    _wait()
    assert updater.pending is not None and web.seen.count(PACKAGE_URL) == 2


def test_下载失败不每分钟重试_六小时后再来(app, updater: Updater, web: _Web) -> None:
    ctx = app.state.ctx
    del web.pages[PACKAGE_URL]
    for _ in range(3):
        updater.tick(ctx)
        _wait()
    assert web.seen.count(PACKAGE_URL) == 1 and web.seen.count(LIST) == 1
    assert all(p.split("/")[2] in updater.error for p in MIRRORS)
    updater.checked_at -= timedelta(hours=7)
    updater.tick(ctx)
    _wait()
    assert web.seen.count(LIST) == 2


def test_有评测任务时先下好_跑完再装(app, updater: Updater, monkeypatch) -> None:
    ctx = app.state.ctx
    monkeypatch.setattr(self_update, "judging_reason", lambda session: "有评测任务在运行")
    updater.tick(ctx)
    _wait()
    assert updater.ready == NEW and updater.pending is None
    monkeypatch.setattr(self_update, "judging_reason", lambda session: None)
    updater.tick(ctx)
    _wait()
    assert updater.pending is not None


def test_装失败过的版本不自动重试(app, updater: Updater) -> None:
    work = updater._root / self_update.WORK_DIR
    work.mkdir()
    self_update._write_json(work / "result.json", {"version": NEW, "previous": "1", "ok": False, "error": "x"})
    updater.tick(app.state.ctx)
    _wait()
    assert updater.available() is not None and updater.pending is None


def test_重启后拉起本机评测机_失败记审计(app, updater: Updater, monkeypatch) -> None:
    ctx, started = app.state.ctx, []
    monkeypatch.setattr(ctx.local_judge, "start", started.append)
    work = updater._root / self_update.WORK_DIR
    work.mkdir()
    self_update._write_json(work / "resume.json", {"local_judge": True})
    self_update._write_json(work / "result.json", {"version": NEW, "previous": "1", "ok": False, "error": "坏了"})
    updater.resume(ctx)
    updater.resume(ctx)
    assert started == [ctx]
    with ctx.db.session() as session:
        assert "坏了" in session.execute(
            select(EventLog).where(EventLog.category == "self_update")
        ).scalar_one().message


# ---- 手动安装 ----


def test_手动安装(app, client: TestClient, admin_headers: dict, updater: Updater) -> None:
    ctx = app.state.ctx
    install = lambda **body: client.post(URL + "/install", json=body, headers=admin_headers)  # noqa: E731
    assert install(version=NEW).status_code == 409  # 还没检查过
    body = client.post(URL + "/check", headers=admin_headers).json()
    assert body["latest_version"] == NEW and body["install_blocker"] is None
    log = client.get(URL + "/changelog", headers=admin_headers).json()["entries"]
    assert log[0]["version"] == NEW and not log[0]["installed"]
    assert any(item["installed"] for item in log)

    assert install(version="98.0.0").json()["code"] == "version_mismatch"
    _contest(ctx, status="running")
    assert install(version=NEW).json()["code"] == "contest_in_progress"
    assert install(version=NEW, force=True).status_code == 200
    _wait()
    assert updater.pending is not None


def test_不能自己装的几种情况(app, updater: Updater) -> None:
    ctx, root = app.state.ctx, updater._root
    assert updater.install_blocker(ctx) is None
    ctx.settings.data_root = root / "server" / "data"
    assert "数据目录" in updater.install_blocker(ctx)
    ctx.settings.data_root = root / "runtime"
    ctx.settings.backup_dir = root / "server" / "backups"
    assert "备份目录" in updater.install_blocker(ctx)
    updater.request_exit = None
    assert "serve" in updater.install_blocker(ctx)
    (root / ".git").mkdir()
    assert "git" in updater.install_blocker(ctx)


# ---- 更新日志 ----


def _release_script():
    spec = importlib.util.spec_from_file_location("syncoj_release", str(REPO_ROOT / "scripts" / "release.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_当前版本在更新日志里_服务端与发版脚本读法一致() -> None:
    entries = {entry.version: entry for entry in self_update.bundled_changelog(REPO_ROOT)}
    assert __version__ in entries
    assert entries[__version__].published_at
    script = _release_script()
    for version, entry in entries.items():
        assert entry.notes == script.changelog_section(version)
    with pytest.raises(script.ReleaseError):
        script.changelog_section("99.99")


def test_分界线与发布工作流一致() -> None:
    workflow = (REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert self_update.DEPLOY_MARKER in workflow


def test_重启沿用原来的参数() -> None:
    assert self_update.restart_argv(["--data-root", "x", "serve"]) == [
        sys.executable, "-m", "syncoj_server.cli", "--data-root", "x", "serve",
    ]
