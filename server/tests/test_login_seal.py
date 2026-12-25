"""登录加密（``services/login_seal.py``）：密钥轮换、篡改、重放，以及与浏览器那一半对账。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from syncoj_server.services.login_seal import (
    GENERATOR, KEY_LIFETIME, PRIME, LoginSealer, SealError, SealKeyExpired, seal,
)

WEB = Path(__file__).resolve().parents[2] / "web"


def _open(sealer, body, now=1.0):
    return sealer.open(body["key_id"], body["public"], body["sealed"], now=now)


def test_素数是_rfc3526_第14组() -> None:
    """按 RFC 3526 的定义式算一遍：2^2048 - 2^1984 - 1 + 2^64 * (floor(2^1918 * pi) + 124476)。"""
    # 整数版 Machin 公式算 pi，留 64 位保护
    unity = 1 << (1918 + 64)

    def arccot(x: int) -> int:
        total = term = unity // x
        n, sign = 3, -1
        while term:
            term //= x * x
            total += sign * (term // n)
            n, sign = n + 2, -sign
        return total

    pi = (4 * (4 * arccot(5) - arccot(239))) >> 64
    assert PRIME == 2 ** 2048 - 2 ** 1984 - 1 + 2 ** 64 * (pi + 124476)
    assert GENERATOR == 2


def test_加密后能解开_长度不透露内容() -> None:
    sealer = LoginSealer()
    offer = sealer.offer(now=0.0)
    short, long = seal(offer, {"password": "a"}), seal(offer, {"password": "密码" * 20})
    assert len(short["sealed"]) == len(long["sealed"])
    assert _open(sealer, long) == {"password": "密码" * 20}


def test_改过一个字节就不认() -> None:
    sealer = LoginSealer()
    body = seal(sealer.offer(now=0.0), {"password": "a"})
    first = "0" if body["sealed"][0] != "0" else "1"
    with pytest.raises(SealError):
        _open(sealer, dict(body, sealed=first + body["sealed"][1:]))
    assert _open(sealer, body) == {"password": "a"}, "被篡改的那份不该占掉真的这份"


def test_重放不认() -> None:
    sealer = LoginSealer()
    body = seal(sealer.offer(now=0.0), {"password": "a"})
    _open(sealer, body)
    with pytest.raises(SealError):
        _open(sealer, body)
    with pytest.raises(SealError):  # 同一个数换个写法也不行
        _open(sealer, dict(body, public="0" + body["public"].upper()))


@pytest.mark.parametrize("public", ["0", "1", "%x" % (PRIME - 1), "%x" % PRIME, "%x" % (PRIME + 2), "-2", "zz", ""])
def test_退化的公钥不认(public) -> None:
    sealer = LoginSealer()
    body = seal(sealer.offer(now=0.0), {"password": "a"})
    with pytest.raises(SealError):
        _open(sealer, dict(body, public=public))


def test_密钥轮换_上一把再认一段时间() -> None:
    sealer = LoginSealer()
    offer = sealer.offer(now=0.0)
    first, second = seal(offer, {"n": 1}), seal(offer, {"n": 2})
    assert sealer.offer(now=KEY_LIFETIME + 1)["key_id"] != offer["key_id"]
    assert _open(sealer, first, now=KEY_LIFETIME + 2) == {"n": 1}
    with pytest.raises(SealKeyExpired):
        _open(sealer, second, now=2 * KEY_LIFETIME + 1)


@pytest.mark.skipif(
    shutil.which("node") is None or not (WEB / "node_modules/@noble/hashes").is_dir()
    or not (WEB / "node_modules/typescript").is_dir(),
    reason="没有 node 或前端依赖",
)
def test_浏览器那一半加密的_服务端能解开() -> None:
    """跑真的 ``web/src/api/seal.ts``：协议改了一边忘了另一边时在这里红。"""
    sealer = LoginSealer()
    payload = {"username": "admin", "password": "口令 \" \\ 🔑" * 30}
    script = """
      import { readFileSync, writeFileSync, rmSync } from 'node:fs'
      import ts from 'typescript'
      const [offer, payload] = JSON.parse(readFileSync(0, 'utf8'))
      const source = ts.transpileModule(readFileSync('src/api/seal.ts', 'utf8'),
        { compilerOptions: { module: 'esnext', target: 'es2022' } }).outputText
      const file = `node_modules/.seal-${process.pid}.mjs`
      writeFileSync(file, source)
      try {
        const { seal } = await import(process.cwd() + '/' + file)
        console.log(JSON.stringify(seal(offer, payload)))
      } finally { rmSync(file) }
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script], cwd=str(WEB),
        input=json.dumps([sealer.offer(now=0.0), payload]).encode("utf-8"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    body = json.loads(result.stdout.decode("utf-8"))
    assert _open(sealer, body) == payload
    assert set(body) == {"key_id", "public", "sealed"}
