"""线路清单与挑线路（§7.6）。``lines_cases.json`` 是几个项目共用的例子。"""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path

import pytest

from syncoj_server import lines
from syncoj_server.services import self_update, update_routes
from syncoj_server.services.self_update import UpdateError
from syncoj_server.services.update_routes import LINES_URL, Routes

CASES = json.loads((Path(__file__).parent / "lines_cases.json").read_text(encoding="utf-8"))
URLS = {"site": "https://www.muyangplus.top/dl/algogauge/release/p", "github": "https://github.com/a/b/p"}


def _lines(version: int = 1, *mirrors: str) -> str:
    return json.dumps({"schema": 1, "version": version, "sources": [
        {"id": "site", "name": "官网", "bases": {"file": "https://www.muyangplus.top/dl/"}, "mirrors": []},
        {"id": "github", "name": "GitHub", "bases": {"release": "https://github.com/"}, "mirrors": [
            {"id": name, "name": name, "urls": {"release": "https://%s/{url}" % name}} for name in mirrors
        ]},
    ]})


def _settings(**changes) -> dict:
    return {**self_update.DEFAULTS, **changes}


def _ids(routes: Routes, **changes) -> list:
    return [way["id"] for way in routes.ways(_settings(**changes), URLS)]


def test_内置的清单能用() -> None:
    builtin = Routes().lines()
    assert {"site", "github"} <= {source["id"] for source in builtin["sources"]}
    assert self_update.SITE_URL.startswith(builtin["sources"][0]["bases"]["file"])


def _case_lines(some: dict) -> dict:
    return lines.read(json.dumps(some))


@pytest.mark.parametrize("case", CASES["ways"], ids=lambda case: case["说明"])
def test_共用例子_拼地址(case: dict) -> None:
    found = lines.ways(_case_lines(case["list"]), case["urls"])
    assert [{"id": way["id"], "url": way["url"]} for way in found] == case["ways"]


@pytest.mark.parametrize("case", CASES["choose"], ids=lambda case: "%(source)s-%(mirror)s" % case)
def test_共用例子_按两项设置留下(case: dict) -> None:
    found = [{"id": name} for name in ("site", "github", "github/a.example.cn")]
    if case["ids"] is None:
        with pytest.raises(LookupError):
            lines.choose(found, case["source"], case["mirror"])
    else:
        assert [way["id"] for way in lines.choose(found, case["source"], case["mirror"])] == case["ids"]


@pytest.mark.parametrize("bad", CASES["refuse"], ids=str)
def test_共用例子_不认得的清单(bad) -> None:
    with pytest.raises(ValueError):
        lines.read(json.dumps(bad))


@pytest.mark.parametrize("case", CASES["order"], ids=lambda case: case["说明"])
def test_共用例子_排先后(case: dict) -> None:
    found = [{"id": name} for name in case["speeds"]]
    assert [way["id"] for way in lines.order(found, case["speeds"])] == case["order"]


# ---- 设置 ----


def test_按设置留下能走的线路() -> None:
    routes = Routes(builtin=_lines(1, "a.cn", "b.cn"))
    every = ["site", "github", "github/a.cn", "github/b.cn"]
    assert _ids(routes) == every
    # 来源自动或官网时不看镜像
    assert _ids(routes, proxy_mode="mirror", proxy_url="a.cn") == every
    assert _ids(routes, source="site", proxy_mode="direct") == ["site"]
    assert _ids(routes, source="github") == every[1:]
    assert _ids(routes, source="github", proxy_mode="direct") == ["github"]
    assert _ids(routes, source="github", proxy_mode="mirror", proxy_url="b.cn") == ["github/b.cn"]
    # 自己有代理就不绕公共镜像
    assert _ids(routes, proxy_mode="http", proxy_url="http://127.0.0.1:1") == ["site", "github"]


def test_自己填的镜像地址优先() -> None:
    way, = Routes(builtin=_lines()).ways(
        _settings(source="github", proxy_mode="mirror", proxy_url="https://mirror.test"), URLS)
    assert way["url"] == "https://mirror.test/https://github.com/a/b/p"


def test_选定的镜像不在清单里了_报错并提示改回自动() -> None:
    settings = _settings(source="github", proxy_mode="mirror", proxy_url="gone.cn")
    with pytest.raises(UpdateError, match="改回自动"):
        self_update.fetch_latest(settings, Routes(builtin=_lines(1, "a.cn")))


@pytest.mark.parametrize("given,stored", [
    ({"source": "auto", "proxy_mode": "mirror", "proxy_url": "a.cn"}, ("auto", "")),
    ({"source": "site", "proxy_mode": "direct"}, ("auto", "")),
    ({"source": "auto", "proxy_mode": "http", "proxy_url": "http://127.0.0.1:1"}, ("http", "http://127.0.0.1:1")),
    ({"source": "github", "proxy_mode": "mirror", "proxy_url": "a.cn"}, ("mirror", "a.cn")),
])
def test_用不上的镜像设置不留着(given: dict, stored: tuple) -> None:
    saved = self_update._validate(_settings(**given))
    assert (saved["proxy_mode"], saved["proxy_url"]) == stored


# ---- 取清单 ----


class _Site:
    def __init__(self, text: str = "", etag: str = "") -> None:
        self.text, self.etag, self.asked = text, etag, []

    def __call__(self, url, settings, headers=None, timeout=None):
        assert url == LINES_URL and timeout == 3
        self.asked.append(headers)
        if not self.text:
            raise OSError("连不上")
        if self.etag and headers.get("If-None-Match") == self.etag:
            raise urllib.error.HTTPError(url, 304, "", None, None)  # type: ignore[arg-type]
        response = io.BytesIO(self.text.encode())
        response.headers = {"ETag": self.etag}  # type: ignore[attr-defined]
        return response


def test_取到的先用_六小时内不再取_重启后带_ETag(tmp_path: Path, monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(update_routes.time, "monotonic", lambda: now[0])
    cache, site = tmp_path / "lines.json", _Site(_lines(2, "new.cn"), '"v2"')
    # 官网上的版本号比内置的小也用官网的
    routes = Routes(cache, _lines(9, "old.cn"))
    routes.refresh(_settings(), site)
    routes.refresh(_settings(), site)
    assert routes.mirrors() == [{"id": "new.cn", "name": "new.cn"}] and site.asked == [{}]
    now[0] += 6 * 3600
    routes.refresh(_settings(), site)
    assert site.asked[1:] == [{"If-None-Match": '"v2"'}] and routes.mirrors()[0]["id"] == "new.cn"
    again = Routes(cache, _lines(9, "old.cn"))
    again.refresh(_settings(), site)
    assert again.mirrors()[0]["id"] == "new.cn"


@pytest.mark.parametrize("bad", ["", "{坏", '{"schema": 2}', " " * 70000])
def test_取不到或读不懂_用存的和内置的里新的那份(tmp_path: Path, bad: str) -> None:
    cache = tmp_path / "lines.json"
    Routes(cache, _lines(0)).refresh(_settings(), _Site(_lines(3, "kept.cn")))
    for builtin, expected in ((_lines(2, "old.cn"), "kept.cn"), (_lines(4, "newer.cn"), "newer.cn")):
        routes = Routes(cache, builtin)
        routes.refresh(_settings(), _Site(bad))
        assert routes.mirrors()[0]["id"] == expected


@pytest.mark.parametrize("changes,wanted", [
    ({}, True),
    ({"source": "github"}, True),
    ({"source": "github", "proxy_mode": "mirror", "proxy_url": "a.cn"}, True),
    ({"source": "github", "proxy_mode": "direct"}, False),
    ({"source": "github", "proxy_mode": "mirror", "proxy_url": "https://mirror.test/"}, False),
    ({"source": "github", "proxy_mode": "http", "proxy_url": "http://127.0.0.1:1"}, False),
    ({"source": "https://school.test/r.json"}, False),
])
def test_用不上清单时不连官网(changes: dict, wanted: bool) -> None:
    site = _Site(_lines())
    Routes(builtin=_lines()).refresh(_settings(**changes), site)
    assert bool(site.asked) is wanted


# ---- 挑最快的 ----


def test_比一次留一天_出错的先歇着(monkeypatch) -> None:
    now, measured = [1000.0], []
    monkeypatch.setattr(update_routes.time, "monotonic", lambda: now[0])
    routes = Routes(builtin=_lines(1, "a.cn", "b.cn"))
    speeds = {"site": 128, "github": 0, "github/a.cn": 900, "github/b.cn": 0}
    by_url = {way["url"]: speeds[way["id"]] for way in routes.ways(_settings(), URLS)}

    def measure(url, size, probe, many):
        measured.append(url)
        return by_url[url]

    def go() -> list:
        return [way["id"] for way in routes.rank(routes.ways(_settings(), URLS), measure)]

    # 没测通的排最后，照清单先后
    ranked = ["github/a.cn", "site", "github", "github/b.cn"]
    assert go() == ranked and len(measured) == 4
    assert go() == _ids(routes) and len(measured) == 4
    routes.rest(routes.ways(_settings(), URLS)[0])
    assert _ids(routes) == ranked[1:]
    now[0] += 3601
    assert _ids(routes) == ranked
    now[0] += 24 * 3600
    go()
    assert len(measured) == 8
    routes.forget_ranking()
    go()
    assert len(measured) == 12


def test_全在歇着时照样试() -> None:
    routes = Routes(builtin=_lines())
    for way in routes.ways(_settings(), URLS):
        routes.rest(way)
    assert _ids(routes) == ["site", "github"]
