#!/usr/bin/env python3
"""把一版推到网站上。发版以后在 GitHub Actions 或自己的电脑上跑，只用 Python 3.9 以上自带的库。

    DOWNLOADS_TOKEN=dl_... python3 site_push.py --to https://后台的网址/接口前缀 --channel release dist/

文件夹里要有 version.signed.json 和清单里的每个安装包。没有签名的小文件，例如预设：文件夹里放 version.json，再写上
--files snapshot/presets-0.3.0.json。断了会接着传，跑几遍都行；已经有这一版的直接结束，比网站上旧的不会换，算没推成。
"""

import argparse
import base64
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PIECE = 1 << 20  # 一段 1 MB，断了最多重传这么多
TRIES = 8


class Refused(Exception):
    """对方明确说不行，再试也没用。"""


def ask(url, token, data, kind="application/json", tries=TRIES):
    """连不上、对方忙的时候等一等再试。"""
    for n in range(tries):
        request = urllib.request.Request(url, data, {"Authorization": f"Bearer {token}", "Content-Type": kind, "User-Agent": "eavekit-downloads"})
        try:
            with urllib.request.urlopen(request, timeout=120) as res:
                return json.load(res)
        except urllib.error.HTTPError as e:
            try:
                why = json.load(e).get("detail")
            except (ValueError, AttributeError, OSError):
                why = ""
            if e.code < 500 and e.code not in (408, 429) or e.code == 507:
                raise Refused(f"{why or '出错了'}（{e.code}）") from None
            why = f"对方回了 {e.code}"
        except (OSError, ValueError) as e:
            why = f"没连上：{type(e).__name__}"
        if n < tries - 1:
            print(f"{why}，{2 ** n} 秒后再试", flush=True)
            time.sleep(2 ** n)
    raise Refused(why)


def send(to, token, folder, id, file):
    """传一个文件。丢了回信、不知道收没收到的，重新问一次收了多少，从那里接着传。"""
    have, begin, again = file["have"], time.monotonic(), 0
    first = have
    with open(folder / file["name"], "rb") as f:
        while have < file["size"]:
            f.seek(have)
            query = urllib.parse.urlencode({"id": id, "sha256": file["sha256"], "at": have})
            try:
                have = ask(f"{to}/downloads/push/part?{query}", token, f.read(PIECE), "application/octet-stream", 1)["have"]
                again = 0
            except Refused as e:
                again += 1
                if again >= TRIES:
                    raise
                print(f"{file['name']}：{e}，{2 ** again} 秒后接着传", flush=True)
                time.sleep(2 ** again)
                have = ask(f"{to}/downloads/push/have?{query}", token, b"")["have"]
    took = max(time.monotonic() - begin, 0.001)
    print(f"{file['name']} 传好了，每秒 {(have - first) / took / 1024:.0f} KB", flush=True)


def main():
    want = argparse.ArgumentParser(description="把一版推到网站上")
    want.add_argument("folder", type=Path)
    want.add_argument("--to", required=True, help="后台接口的网址，后面会接 /downloads/push")
    want.add_argument("--channel", required=True)
    want.add_argument("--files", nargs="*", default=[], help="没有签名的渠道才写：除了 version.json 还有哪些文件")
    a = want.parse_args()
    token, to = os.environ.get("DOWNLOADS_TOKEN", ""), a.to.rstrip("/")
    if not token:
        sys.exit("环境变量 DOWNLOADS_TOKEN 是空的")

    body = {"channel": a.channel}
    if a.files:
        body["plain"] = (a.folder / "version.json").read_text("utf-8")
        body["files"] = [{"name": n, "size": (a.folder / n).stat().st_size, "sha256": hashlib.sha256((a.folder / n).read_bytes()).hexdigest()} for n in a.files]
    else:
        body["signed"] = (a.folder / "version.signed.json").read_text("utf-8")
        told = json.loads(base64.b64decode(json.loads(body["signed"])["payload"]))["files"].values()
        if lost := [f["name"] for f in told if not (a.folder / f["name"]).is_file()]:
            sys.exit(f"文件夹里少了 {'、'.join(lost)}")
    try:
        got = ask(f"{to}/downloads/push", token, json.dumps(body).encode())
        if not got["id"]:
            if got["version"] == got["now"]:
                print(f"不用传，网站上已经是 {got['now']}")
                return
            more = f"。站长退回过，要比 {got['skip']} 新才会换，或者在后台点“不跳过了”" if got["skip"] else ""
            sys.exit(f"没有换：这次是 {got['version']}，网站上是 {got['now'] or '空的'}{more}")
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda f: send(to, token, a.folder, got["id"], f), got["files"]))
        print(f"{ask(to + '/downloads/push/' + str(got['id']) + '/done', token, b'')['version']} 已经公开")
    except Refused as e:
        sys.exit(f"没推成：{e}")


if __name__ == "__main__":
    main()
