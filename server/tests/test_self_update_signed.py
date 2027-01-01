"""自更新的签名清单、更新通道与诊断信息（§7.5、§7.6）。"""

from __future__ import annotations

import hashlib
import json
import subprocess
import urllib.error
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from syncoj_server import __version__
from syncoj_server.models import Contest, EventLog
from syncoj_server.services import self_update
from syncoj_server.services.self_update import UpdateError, version_key
from syncoj_server.services.signing import (
    b64url_decode,
    b64url_encode,
    generate_keypair,
    load_signing_key,
    openssl_available,
    parse_version,
    validate_release_version,
    verify_signature,
)
from syncoj_server.services.update_routes import LINES_URL, Routes
from test_self_update import LINES, LIST, MIRRORS, NEW, _api, _release_script, _settings, _Web

BASE = "https://github.com/muyangplus/algogauge/releases"
LATEST = BASE + "/latest/download/release.signed.json"
BETA = "99.1.0-beta2"
SITE = self_update.SITE_URL
SITE_VERSION = SITE + "version.json"
SITE_MANIFEST = "%ssyncoj-%s.release.signed.json" % (SITE, NEW)
PACKAGE_NAME = "algogauge-%s.tar.gz" % NEW
SITE_PACKAGE = SITE + PACKAGE_NAME

pytestmark = pytest.mark.skipif(not openssl_available(), reason="要 openssl 生成密钥")


@pytest.fixture(scope="module")
def pem(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("key") / "key.pem"
    generate_keypair(path)
    return path


@pytest.fixture()
def keys(pem: Path, monkeypatch) -> list:
    found = [load_signing_key(pem).public_key_dict()]
    monkeypatch.setattr(self_update, "release_keys", lambda: found)
    return found


def _manifest(pem: Path, version: str = NEW, sign=None, package: str = "a" * 64, **changes) -> bytes:
    payload = json.dumps({
        "version": version, "sha256": "b" * 64, "published_at": "2027-01-02",
        "packages": {"algogauge-%s.tar.gz" % version: package},
        "changelog": [
            {"version": version, "notes": "新的", "published_at": "2027-01-02"},
            {"version": "98.0.0-rc1", "notes": "测试", "published_at": None},
            {"version": "0.1.0", "notes": "旧的", "published_at": None},
        ],
        **changes,
    })
    message = self_update.MANIFEST_TAG + (payload if sign is None else sign).encode()
    signature = load_signing_key(pem).sign(message)

    return json.dumps({"key_id": "x", "payload": payload, "signature": b64url_encode(signature)}).encode()


def test_验签与_openssl_一致(pem: Path, tmp_path: Path) -> None:
    message = tmp_path / "m"
    message.write_bytes("内容".encode())
    signature = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(pem), str(message)], check=True, stdout=subprocess.PIPE
    ).stdout
    public = load_signing_key(pem).public_key_dict()
    assert verify_signature(public, message.read_bytes(), signature)
    assert not verify_signature(public, b"other", signature)
    assert not verify_signature(public, message.read_bytes(), signature[:-1] + bytes([signature[-1] ^ 1]))
    assert not verify_signature(public, message.read_bytes(), b"\0" + signature)


def test_检查更新也走镜像(keys, pem: Path, monkeypatch) -> None:
    mirror = MIRRORS[1] + LATEST
    web = _Web(monkeypatch, {MIRRORS[0] + LATEST: b"<html>", mirror: _manifest(pem)})
    release = self_update.fetch_latest(_settings(), Routes(builtin=LINES))
    assert web.seen == [SITE_VERSION, LATEST, MIRRORS[0] + LATEST, mirror]
    assert release.version == NEW and release.sha256 == "a" * 64
    assert release.package_url == "%s/download/v%s/%s" % (BASE, NEW, PACKAGE_NAME)
    # 正式版通道看不到测试版的说明；装过的也不列
    assert [entry.version for entry in release.changelog] == [NEW]


def test_清单里没有新名的包_按旧名找(keys, pem: Path, monkeypatch) -> None:
    _Web(monkeypatch, {LATEST: _manifest(pem, packages={})})
    release = self_update.fetch_latest(_settings(source="github", proxy_mode="direct"))
    assert release.package_url.endswith("/syncoj-%s.tar.gz" % NEW) and release.sha256 == "b" * 64


def test_签名不对或没有签名就拒绝_不退回未签名的列表(keys, pem: Path, monkeypatch) -> None:
    pages = {LIST: [_api()], LATEST: _manifest(pem, sign="别的内容")}
    web = _Web(monkeypatch, pages)
    with pytest.raises(UpdateError, match="签名不对"):
        self_update.fetch_latest(_settings(source="github", proxy_mode="direct"))
    del pages[LATEST]
    with pytest.raises(UpdateError):
        self_update.fetch_latest(_settings(source="github", proxy_mode="direct"))
    assert LIST not in web.seen


def test_别的私钥签的不认(keys, tmp_path: Path, monkeypatch) -> None:
    generate_keypair(tmp_path / "other.pem")
    _Web(monkeypatch, {LATEST: _manifest(tmp_path / "other.pem")})
    with pytest.raises(UpdateError, match="签名不对"):
        self_update.fetch_latest(_settings(source="github", proxy_mode="direct"))


def test_别的仓库没有公钥可验_仍直连(keys, monkeypatch) -> None:
    url = LIST.replace("muyangplus/algogauge", "school/fork")
    web = _Web(monkeypatch, {url: [_api()]})
    assert self_update.fetch_latest(_settings(source="school/fork")).version == NEW
    assert web.seen == [url]


PACKAGE = b"\x1f\x8bpackage"


def _site(pem: Path, package: bytes = PACKAGE) -> dict:
    sha256 = hashlib.sha256(package).hexdigest()
    return {SITE_VERSION: {"version": NEW, "sha256": "f" * 64, "url": "https://evil.test/x"},
            SITE_MANIFEST: _manifest(pem, package=sha256), SITE_PACKAGE: package}


def test_官网上有新版_查到就不问_GitHub(keys, pem: Path, monkeypatch, tmp_path: Path) -> None:
    web = _Web(monkeypatch, _site(pem))
    release = self_update.fetch_latest(_settings())
    assert release.version == NEW and [entry.version for entry in release.changelog] == [NEW]
    # version.json 里只信版本号：sha256 与地址都来自签名清单和写死的目录
    assert release.sha256 == hashlib.sha256(PACKAGE).hexdigest()
    assert self_update.download_package(release, _settings(), tmp_path / "p") == "www.muyangplus.top"
    assert web.seen[:2] == [SITE_VERSION, SITE_MANIFEST] and web.seen[-1] == SITE_PACKAGE


@pytest.mark.parametrize("changes", [
    {"source": "github"},
    {"source": "github", "proxy_mode": "mirror", "proxy_url": "https://mirror.test/"},
    {"channel": "beta"},
    {"source": "school/fork"},
])
def test_来源选了别的_或收测试版时_不走官网(keys, pem: Path, monkeypatch, changes: dict) -> None:
    web = _Web(monkeypatch, _site(pem))
    with pytest.raises(UpdateError):
        self_update.fetch_latest(_settings(**changes))
    assert web.seen and not [url for url in web.seen if url.startswith(SITE)]


@pytest.mark.parametrize("current", [__version__, "0.0.1"])
def test_官网说没有新版_再问一次_GitHub(keys, pem: Path, monkeypatch, current: str) -> None:
    web = _Web(monkeypatch, {SITE_VERSION: {"version": current}, LATEST: _manifest(pem)})
    release = self_update.fetch_latest(_settings())
    assert release.version == NEW
    assert web.seen == [SITE_VERSION, LATEST]


def test_来源选了官网_只走官网_没有新版也不问_GitHub(keys, pem: Path, monkeypatch, tmp_path: Path) -> None:
    settings = _settings(source="site")
    web = _Web(monkeypatch, _site(pem))
    release = self_update.fetch_latest(settings)
    assert self_update.download_package(release, settings, tmp_path / "p") == "www.muyangplus.top"
    old = "%ssyncoj-0.0.1.release.signed.json" % SITE
    web.pages.update({SITE_VERSION: {"version": "0.0.1"}, old: _manifest(pem, "0.0.1")})
    updater = self_update.Updater(root=None)
    updater.check(settings)
    assert updater.error is None and updater.available() is None
    web.pages.clear()
    updater.check(settings)
    assert updater.error and all(url.startswith(SITE) for url in web.seen)


@pytest.mark.parametrize("version", ["../x", "99.0.0/..", "99.0.0\n", "99.1.0-beta1", "99", "", 99, None])
def test_官网的版本号不合格式_不拿来拼地址(keys, pem: Path, monkeypatch, version) -> None:
    web = _Web(monkeypatch, {SITE_VERSION: {"version": version}, LATEST: _manifest(pem)})
    assert self_update.fetch_latest(_settings()).version == NEW
    assert web.seen == [SITE_VERSION, LATEST]


@pytest.mark.parametrize("broken", ["缺清单", "签名不对", "换了版本"])
def test_官网的清单不可信_改走_GitHub(keys, pem: Path, monkeypatch, broken: str) -> None:
    pages = {**_site(pem), LATEST: _manifest(pem)}
    if broken == "缺清单":
        del pages[SITE_MANIFEST]
    else:
        pages[SITE_MANIFEST] = _manifest(pem, sign="别的") if broken == "签名不对" else _manifest(pem, "98.0.0")
    _Web(monkeypatch, pages)
    release = self_update.fetch_latest(_settings())
    assert release.sha256 == "a" * 64


def test_官网的包下不来或不对_换原来的线路(keys, pem: Path, monkeypatch, tmp_path: Path) -> None:
    web = _Web(monkeypatch, _site(pem))
    release = self_update.fetch_latest(_settings())
    web.pages.update({SITE_PACKAGE: b"other", release.package_url: PACKAGE})
    assert self_update.download_package(release, _settings(), tmp_path / "p") == "github.com"
    del web.pages[SITE_PACKAGE]
    assert self_update.download_package(release, _settings(), tmp_path / "p") == "github.com"
    assert (tmp_path / "p").read_bytes() == PACKAGE


def test_全都失败时_报出每条线路的原因(keys, monkeypatch) -> None:
    def refuse(url, settings, headers=None, timeout=None):
        raise urllib.error.HTTPError(url, 429, "", None, None)  # type: ignore[arg-type]

    monkeypatch.setattr(self_update, "_open", refuse)
    with pytest.raises(UpdateError) as caught:
        self_update.fetch_latest(_settings())
    assert "www.muyangplus.top：" in caught.value.detail and "github.com：" in caught.value.detail
    assert "429" in caught.value.detail


def test_测试通道_按列表选版本_仍验清单(keys, pem: Path, monkeypatch) -> None:
    url = "%s/download/v%s/release.signed.json" % (BASE, BETA)
    listed = [_api(), _api("99.1.0-beta10", draft=True), _api("99.1.0-beta1", prerelease=True),
              _api(BETA, prerelease=True)]
    pages = {LIST: listed, url: _manifest(pem, BETA)}
    _Web(monkeypatch, pages)
    release = self_update.fetch_latest(_settings(channel="beta", source="github", proxy_mode="direct"))
    assert release.version == BETA
    assert [entry.version for entry in release.changelog] == [BETA, "98.0.0-rc1"]
    # 拿一个签过名的别的版本顶替
    pages[url] = _manifest(pem, NEW)
    with pytest.raises(UpdateError, match="不是要找的"):
        self_update.fetch_latest(_settings(channel="beta", source="github", proxy_mode="direct"))


def test_正式通道不收测试版的清单(keys, pem: Path, monkeypatch) -> None:
    _Web(monkeypatch, {LATEST: _manifest(pem, BETA)})
    with pytest.raises(UpdateError):
        self_update.fetch_latest(_settings(source="github", proxy_mode="direct"))


@pytest.mark.parametrize("channel,expected", [("stable", NEW), ("beta", BETA)])
def test_未签名的来源也分通道(monkeypatch, channel: str, expected: str) -> None:
    url = LIST.replace("muyangplus/algogauge", "school/fork")
    _Web(monkeypatch, {url: [_api(), _api(BETA, prerelease=True)]})
    assert self_update.fetch_latest(_settings(source="school/fork", channel=channel)).version == expected


def test_版本先后() -> None:
    ordered = ["0.6.9", "0.7.0-alpha1", "0.7.0-beta2", "0.7.0-beta10", "0.7.0-rc1", "0.7.0", "0.10.0"]
    assert sorted(reversed(ordered), key=version_key) == ordered


def test_仓库里的发布公钥能用() -> None:
    keys = self_update.release_keys()
    assert keys
    for key in keys:
        # 只有公开字段：私钥混进来就是泄露
        assert set(key) == {"alg", "key_id", "n", "e"}
        assert int.from_bytes(b64url_decode(key["n"]), "big").bit_length() >= 3072
        assert int.from_bytes(b64url_decode(key["e"]), "big") == 65537


# ---- 发版脚本 ----


def test_发版脚本认的测试版号_服务端也认_且_Agent_不会当成更高的版本() -> None:
    script = _release_script()
    for good in ("0.7.0", "0.7.0-beta1", "0.7.0-rc12"):
        assert script.VERSION_PATTERN.match(good)
        validate_release_version(good)
        assert parse_version(good) == (0, 7, 0)
    for bad in ("0.7.0rc1", "0.7.0-rc.1", "0.7.0-dev"):
        assert not script.VERSION_PATTERN.match(bad)


def test_发版脚本签的清单服务端认(pem: Path, tmp_path: Path) -> None:
    script = _release_script()
    assert script.MANIFEST_NAME == self_update.MANIFEST_NAME
    package = tmp_path / ("algogauge-%s.tar.gz" % __version__)
    package.write_bytes(b"package")
    former = tmp_path / ("syncoj-%s.tar.gz" % __version__)
    former.write_bytes(b"former")
    trusted = [load_signing_key(pem).public_key_dict()]
    raw = script.signed_manifest(package, __version__, pem.read_text(), trusted, former)
    manifest = self_update.read_manifest(raw, trusted)
    assert manifest["version"] == __version__ and manifest["published_at"]
    assert manifest["package"] == package.name
    assert manifest["sha256"] == hashlib.sha256(b"package").hexdigest()
    # 0.14.0 及以前只看这一项，它们下的是旧名的包
    assert json.loads(json.loads(raw)["payload"])["sha256"] == hashlib.sha256(b"former").hexdigest()
    assert manifest["changelog"][0] == self_update.bundled_changelog(self_update.keys.repo_root())[0]
    with pytest.raises(script.ReleaseError, match="公钥不在"):
        script.signed_manifest(package, __version__, pem.read_text(), [])
    with pytest.raises(script.ReleaseError, match="不是能用的"):
        script.signed_manifest(package, __version__, "x", trusted)


def test_有公钥却没给私钥就不发(pem: Path, tmp_path: Path, monkeypatch) -> None:
    script = _release_script()
    monkeypatch.delenv(script.SIGNING_SECRET, raising=False)
    monkeypatch.setattr(script, "RELEASE_KEYS", tmp_path / "keys.json")
    script.RELEASE_KEYS.write_text("[]")
    assert script.sign(tmp_path) is None
    script.RELEASE_KEYS.write_text(json.dumps([load_signing_key(pem).public_key_dict()]))
    with pytest.raises(script.ReleaseError, match="没有"):
        script.sign(tmp_path)


def test_生成密钥_私钥不许进仓库(tmp_path: Path, monkeypatch) -> None:
    script = _release_script()
    with pytest.raises(script.ReleaseError, match="仓库里"):
        script.genkey(script.REPO_ROOT / "key.pem")
    monkeypatch.setattr(script, "REPO_ROOT", tmp_path / "repo")
    monkeypatch.setattr(script, "RELEASE_KEYS", tmp_path / "repo" / "keys.json")
    real = _release_script()._signing
    monkeypatch.setattr(script, "_signing", real)
    script.RELEASE_KEYS.parent.mkdir()
    script.RELEASE_KEYS.write_text("[]")
    script.genkey(tmp_path / "key.pem")
    assert json.loads(script.RELEASE_KEYS.read_text()) == [
        load_signing_key(tmp_path / "key.pem").public_key_dict()
    ]


# ---- 诊断信息 ----


def test_诊断信息不含人名场次名与地址(app, client: TestClient, admin_headers: dict) -> None:
    url = "/api/v1/admin/support-info"
    assert client.get(url).status_code == 401
    ctx = app.state.ctx
    with ctx.db.session() as session:
        self_update.save_settings(session, _settings(
            source="https://secret.example/r.json", proxy_mode="http", proxy_url="http://u:pass@10.1.2.3:1"))
        session.add(Contest(name="机密场次", slug="jimi", status="running"))
        session.add(EventLog(level="error", category="some_error", message="选手张三出错"))
    ctx.updater.error = "连不上 secret.example"
    text = client.get(url, headers=admin_headers).json()["text"]
    assert "算衡：%s\n" % __version__ in text
    assert "running 1" in text and "some_error" in text and "来源 自定义" in text
    for hidden in ("机密", "jimi", "张三", "secret", "10.1.2.3", "pass", str(ctx.settings.data_root)):
        assert hidden not in text
