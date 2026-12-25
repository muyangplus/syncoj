#!/usr/bin/env python3
"""更新从哪条线路下：读线路清单、列出能走的路、挑最快的。只用 Python 自带的库，3.8 以上，抄进项目就能用。

    python3 lines.py --from https://www.example.com/dl/lines.json 内置的那份.json          # 发版前把内置的换成最新的
    python3 lines.py --from https://www.example.com/dl/lines.json 内置的那份.json --check  # 只看是不是最新的，旧了退出 1

别的语言照这里写，拿 lines_cases.json 对一遍。清单只管从哪下：下完照旧验签名、核对 SHA-256，校验值不能从镜像拿。
"""
import argparse
import concurrent.futures
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

HOST = re.compile(r"(?=.{4,100}$)([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")
FRONT = r"https://([^/?#@:]+)/([A-Za-z0-9._~%/-]{0,200}/)?"
BASE, MIRROR = re.compile(FRONT), re.compile(FRONT + r"(\{url\}|\{path\})")
CODE = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}")
# 探测的几个数和它们能取的范围，超出的用这里的
PROBE = {"bytes": (262144, 65536, 1048576), "timeout_ms": (5000, 1000, 20000), "ttl_hours": (24, 1, 168),
         "min_bytes_per_second": (20480, 1024, 1048576), "slow_seconds": (15, 5, 60), "rest_minutes": (60, 5, 1440)}
MOST = 64 << 10


def whole(x):
    return isinstance(x, int) and not isinstance(x, bool)


def code(x, seen):
    return isinstance(x, str) and bool(CODE.fullmatch(x)) and x not in seen


def addresses(some, shape):
    """{类型: 地址} 里写得对的那些：https，正经域名，不带账号、端口、参数。"""
    good = lambda v: isinstance(v, str) and shape.fullmatch(v) and HOST.fullmatch(shape.fullmatch(v).group(1))
    return {k: v for k, v in some.items() if good(v)} if isinstance(some, dict) else {}


def read(text):
    """认得的清单整理一遍返回，不认得就抛 ValueError，换下一份。多出来的键不管，坏的镜像只跳过它自己。"""
    if len(text) > MOST:
        raise ValueError("清单太大了")
    raw = json.loads(text)
    if not isinstance(raw, dict) or raw.get("schema") != 1 or not whole(raw.get("version")) or not isinstance(raw.get("sources"), list):
        raise ValueError("不认得这份清单")
    sources, seen = [], {"auto"}
    for s in raw["sources"]:
        if not isinstance(s, dict) or not code(s.get("id"), seen):
            continue
        bases = addresses(s.get("bases"), BASE)
        if not bases:
            continue
        seen.add(s["id"])
        mirrors, ids = [], {"auto", "direct"}
        for m in s["mirrors"] if isinstance(s.get("mirrors"), list) else []:
            urls = {k: v for k, v in addresses(m.get("urls"), MIRROR).items() if k in bases} if isinstance(m, dict) and code(m.get("id"), ids) else {}
            if urls:
                ids.add(m["id"])
                mirrors.append({"id": m["id"], "name": str(m.get("name") or m["id"])[:40], "urls": urls})
        sources.append({"id": s["id"], "name": str(s.get("name") or s["id"])[:40], "bases": bases, "mirrors": mirrors[:20]})
    told = raw["probe"] if isinstance(raw.get("probe"), dict) else {}
    probe = {k: told[k] if whole(told.get(k)) and least <= told[k] <= most else usual for k, (usual, least, most) in PROBE.items()}
    return {"schema": 1, "version": raw["version"], "updated": str(raw.get("updated", "")), "sources": sources, "probe": probe}


def best(fetched, *kept):
    """用哪一份：刚取到的最先；取不到，就在上次存的和内置的里挑版本大的。都是文本，坏的跳过。"""
    for some in ([fetched], kept):
        good = []
        for text in some:
            try:
                good.append(read(text))
            except (TypeError, ValueError):
                continue
        if good:
            return max(good, key=lambda x: x["version"])
    raise ValueError("一份能用的清单都没有")


def ways(lines, urls):
    """能走的路，按清单里的先后。urls 是同一个文件在各个来源的原地址，例如 {"site": …, "github": …}。

    原地址自己永远算一条，编号是来源的代号；镜像的编号是「来源/镜像」。{url} 换成整个原地址，{path} 换成去掉原地址开头 base 剩下的。
    清单里没有的来源、base 对不上的地址，只有它自己。"""
    listed = [s for s in lines["sources"] if s["id"] in urls]
    listed += [{"id": k, "name": k, "bases": {}, "mirrors": []} for k in urls if k not in {s["id"] for s in listed}]
    out = []
    for s in listed:
        url = urls[s["id"]]
        out.append({"id": s["id"], "name": s["name"], "url": url})
        kind = max((k for k, base in s["bases"].items() if url.startswith(base)), key=lambda k: len(s["bases"][k]), default=None)
        out += [{"id": s["id"] + "/" + m["id"], "name": s["name"] + "，" + m["name"], "url": m["urls"][kind].replace("{path}", url[len(s["bases"][kind]):]).replace("{url}", url)}
                for m in s["mirrors"] if kind in m["urls"]]
    return out


def choose(found, source="auto", mirror="auto"):
    """照用户的两项设置留下能走的。source 是 auto 或来源的代号，mirror 是 auto、direct（直连）或镜像的代号。

    来源是 auto 时全留，是官网时只有它自己，这两种都不看 mirror。选了哪条就只留那一条，它不在了就抛错，让用户改回自动，不替他换。
    只有一个来源的程序没有来源这一项，source 写死那个代号。"""
    if source in ("", "auto"):
        return found
    mine = [w for w in found if w["id"].partition("/")[0] == source]
    if source != "site" and mirror not in ("", "auto"):
        want = source if mirror == "direct" else source + "/" + mirror
        mine = [w for w in mine if w["id"] == want]
    if not mine:
        raise LookupError(f"选的下载线路（{source}，{mirror}）现在用不了，改回自动再试")
    return mine


def order(found, speeds):
    """先后。speeds 是每条测出来的每秒字节数，没测通的是 0。差不到两成的算一样快，照清单里的先后。

    没测通的放最后，直连和镜像都留着，照清单里的先后，真下载时各试一次。"""
    left, out = [w for w in found if speeds.get(w["id"])], []
    while left:
        top = max(speeds[w["id"]] for w in left)
        pick = next(w for w in left if speeds[w["id"]] >= top * 0.8)
        left.remove(pick)
        out.append(pick)
    return out + [w for w in found if not speeds.get(w["id"])]


class _Https(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise OSError("跳到了不是 https 的地方")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _part(url, first, last, size, late, timeout, whole_ok):
    """下 first 到 last 这一段，返回下到多少字节。到点了没下完也算，按下到的算；不通、不是这个文件是 0。"""
    want, have = last - first + 1, 0
    ask = urllib.request.Request(url, headers={"Range": f"bytes={first}-{last}", "Accept-Encoding": "identity", "User-Agent": "updater"})
    try:
        with urllib.request.build_opener(_Https()).open(ask, timeout=timeout) as res:
            if res.status != 206 and not whole_ok:  # 不认 Range，没法分几条下
                return 0
            told = res.headers.get("Content-Range", "").rpartition("/")[2] if res.status == 206 else res.headers.get("Content-Length", "")
            if size is not None and told != str(size):  # 多半是一页报错，不是文件
                return 0
            while have < want and time.monotonic() < late:
                block = res.read1(min(65536, want - have))
                if not block:
                    return have if size is None else 0
                have += len(block)
    except (OSError, ValueError, urllib.request.http.client.HTTPException):
        return 0
    return have


def speed(url, size, probe, many=1):
    """真的下这个文件的开头一小段，返回每秒字节数，不通、大小不对是 0。到点了没下完，按已经下到的算，慢的网络也比得出先后。

    many 是真下载时开几条连接，这一段平分给它们。size 是可信的清单里写的大小；索引页这种事先不知道的写 None，只开一条，读到完或者够一段为止。"""
    want, begin, timeout = min(probe["bytes"], size or probe["bytes"]), time.monotonic(), probe["timeout_ms"] / 1000
    many = 1 if size is None else max(1, min(many, 8, want))
    cuts = [want * i // many for i in range(many + 1)]
    with concurrent.futures.ThreadPoolExecutor(many) as pool:
        got = list(pool.map(lambda i: _part(url, cuts[i], cuts[i + 1] - 1, size, begin + timeout, timeout, many == 1), range(many)))
    return sum(got) / max(time.monotonic() - begin, 0.001) if all(got) else 0


def fastest(found, size, probe, measure=speed, many=1):
    """一起测，最多同时 4 条线路，返回该走的先后。文件比一段还小就不测，照清单来。many 是真下载时每条线路开几条连接。"""
    if (size is not None and size <= probe["bytes"]) or len(found) < 2:
        return found
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        got = list(pool.map(lambda w: measure(w["url"], size, probe, many), found))
    return order(found, {w["id"]: s for w, s in zip(found, got)})  # noqa: B905 要兼容 3.8


def main():
    p = argparse.ArgumentParser(description="把程序内置的线路清单换成官网上最新的")
    p.add_argument("--from", dest="url", required=True)
    p.add_argument("file", type=Path)
    p.add_argument("--check", action="store_true", help="只看，不写")
    a = p.parse_args()
    mine = read(a.file.read_text("utf-8")) if a.file.exists() else {"version": 0}
    try:
        with urllib.request.build_opener(_Https()).open(urllib.request.Request(a.url, headers={"User-Agent": "updater"}), timeout=15) as res:
            text = res.read(MOST + 1).decode("utf-8")
        new = read(text)
    except (OSError, ValueError) as e:
        print(f"没取到线路清单，先用内置的第 {mine['version']} 版：{e}", file=sys.stderr)  # 不为它挡住发版
        return 0
    if new["version"] <= mine["version"]:
        print(f"内置的第 {mine['version']} 版已经是新的")
        return 0
    if a.check:
        print(f"内置的是第 {mine['version']} 版，官网是第 {new['version']} 版", file=sys.stderr)
        return 1
    a.file.write_text(text, "utf-8")
    print(f"换成第 {new['version']} 版了，跟着这次发版提交")
    return 0


if __name__ == "__main__":
    sys.exit(main())
