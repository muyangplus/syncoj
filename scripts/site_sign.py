#!/usr/bin/env python3
"""给一版写清单并签名。只用 Python 3.9 以上自带的库和 openssl。

    openssl ecparam -name prime256v1 -genkey -noout -out key.pem     # 只做一次，私钥收好，不进仓库
    openssl ec -in key.pem -pubout                                   # 公钥，写进软件里，加渠道时也填它

    SIGNING_KEY="$(cat key.pem)" python3 site_sign.py --channel release --version 1.2.0 dist/

文件夹里除了清单以外的文件都算进去，写出 version.json 和 version.signed.json。
"""

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def sign(plain, key):
    """openssl 给的是 DER，换成 r、s 各 32 字节接在一起。"""
    with tempfile.NamedTemporaryFile("w", suffix=".pem") as f:  # 只有自己读得到，用完就删
        f.write(key.strip() + "\n")
        f.flush()
        done = subprocess.run(["openssl", "dgst", "-sha256", "-sign", f.name], input=plain, capture_output=True)
    if done.returncode:
        sys.exit("签不了，私钥不对")
    der = done.stdout
    if der[1] > 72 or der[2] != 2:
        sys.exit("私钥要 P-256 的")
    r = der[4:4 + der[3]]
    s = der[6 + der[3]:]
    return b"".join(x.lstrip(b"\0").rjust(32, b"\0") for x in (r, s))


def main():
    want = argparse.ArgumentParser(description="给一版写清单并签名")
    want.add_argument("folder", type=Path)
    want.add_argument("--channel", required=True)
    want.add_argument("--version", required=True)
    want.add_argument("--notes", default="", help="更新说明")
    a = want.parse_args()
    key = os.environ.get("SIGNING_KEY", "")
    if not key:
        sys.exit("环境变量 SIGNING_KEY 是空的")
    files = {}
    for path in sorted(a.folder.iterdir()):
        if path.is_file() and path.name not in ("version.json", "version.signed.json", "SHA256SUMS.txt"):
            files[path.name] = {"name": path.name, "size": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    if not files:
        sys.exit("文件夹里没有安装包")
    plain = json.dumps({"channel": a.channel, "version": a.version, "notes": a.notes, "files": files}, ensure_ascii=False, indent=2).encode()
    signed = {"schema": 1, "payload": base64.b64encode(plain).decode(), "signature": base64.b64encode(sign(plain, key)).decode()}
    (a.folder / "version.json").write_bytes(plain)
    (a.folder / "version.signed.json").write_text(json.dumps(signed))
    print(f"{a.version}：{len(files)} 个文件，签好了")


if __name__ == "__main__":
    main()
