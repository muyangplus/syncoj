"""自更新的签名清单、更新通道与诊断信息（§7.5、§7.6）。"""

from __future__ import annotations

import hashlib
import json
import subprocess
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
from test_self_update import LIST, NEW, _api, _release_script, _settings, _Web

BASE = "https://github.com/muyangplus/syncoj/releases"
LATEST = BASE + "/latest/download/release.signed.json"
BETA = "99.1.0-beta2"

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


def _manifest(pem: Path, version: str = NEW, sign=None, **changes) -> bytes:
    payload = json.dumps({
        "version": version, "sha256": "a" * 64, "published_at": "2027-01-02",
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
    mirror = self_update.MIRROR_PRESETS[1] + LATEST
    web = _Web(monkeypatch, {self_update.MIRROR_PRESETS[0] + LATEST: b"<html>", mirror: _manifest(pem)})
    release = self_update.fetch_latest(_settings())
    assert web.seen == [LATEST, self_update.MIRROR_PRESETS[0] + LATEST, mirror]
    assert release.version == NEW and release.sha256 == "a" * 64
    assert release.package_url == "%s/download/v%s/syncoj-%s.tar.gz" % (BASE, NEW, NEW)
    # 正式版通道看不到测试版的说明；装过的也不列
    assert [entry.version for entry in release.changelog] == [NEW]


def test_签名不对或没有签名就拒绝_不退回未签名的列表(keys, pem: Path, monkeypatch) -> None:
    pages = {LIST: [_api()], LATEST: _manifest(pem, sign="别的内容")}
    web = _Web(monkeypatch, pages)
    with pytest.raises(UpdateError, match="签名不对"):
        self_update.fetch_latest(_settings(proxy_mode="direct"))
    del pages[LATEST]
    with pytest.raises(UpdateError):
        self_update.fetch_latest(_settings(proxy_mode="direct"))
    assert LIST not in web.seen


def test_别的私钥签的不认(keys, tmp_path: Path, monkeypatch) -> None:
    generate_keypair(tmp_path / "other.pem")
    _Web(monkeypatch, {LATEST: _manifest(tmp_path / "other.pem")})
    with pytest.raises(UpdateError, match="签名不对"):
        self_update.fetch_latest(_settings(proxy_mode="direct"))


def test_别的仓库没有公钥可验_仍直连(keys, monkeypatch) -> None:
    url = LIST.replace("muyangplus/syncoj", "school/fork")
    web = _Web(monkeypatch, {url: [_api()]})
    assert self_update.fetch_latest(_settings(source="school/fork")).version == NEW
    assert web.seen == [url]


def test_测试通道_按列表选版本_仍验清单(keys, pem: Path, monkeypatch) -> None:
    url = "%s/download/v%s/release.signed.json" % (BASE, BETA)
    listed = [_api(), _api("99.1.0-beta10", draft=True), _api("99.1.0-beta1", prerelease=True),
              _api(BETA, prerelease=True)]
    pages = {LIST: listed, url: _manifest(pem, BETA)}
    _Web(monkeypatch, pages)
    release = self_update.fetch_latest(_settings(channel="beta", proxy_mode="direct"))
    assert release.version == BETA
    assert [entry.version for entry in release.changelog] == [BETA, "98.0.0-rc1"]
    # 拿一个签过名的别的版本顶替
    pages[url] = _manifest(pem, NEW)
    with pytest.raises(UpdateError, match="不是要找的"):
        self_update.fetch_latest(_settings(channel="beta", proxy_mode="direct"))


def test_正式通道不收测试版的清单(keys, pem: Path, monkeypatch) -> None:
    _Web(monkeypatch, {LATEST: _manifest(pem, BETA)})
    with pytest.raises(UpdateError):
        self_update.fetch_latest(_settings(proxy_mode="direct"))


@pytest.mark.parametrize("channel,expected", [("stable", NEW), ("beta", BETA)])
def test_未签名的来源也分通道(monkeypatch, channel: str, expected: str) -> None:
    url = LIST.replace("muyangplus/syncoj", "school/fork")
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
    package = tmp_path / "p.tar.gz"
    package.write_bytes(b"package")
    trusted = [load_signing_key(pem).public_key_dict()]
    raw = script.signed_manifest(package, __version__, pem.read_text(), trusted)
    manifest = self_update.read_manifest(raw, trusted)
    assert manifest["version"] == __version__ and manifest["published_at"]
    assert manifest["sha256"] == hashlib.sha256(b"package").hexdigest()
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
    assert "SyncOJ：%s\n" % __version__ in text
    assert "running 1" in text and "some_error" in text and "来源 自定义" in text
    for hidden in ("机密", "jimi", "张三", "secret", "10.1.2.3", "pass", str(ctx.settings.data_root)):
        assert hidden not in text
