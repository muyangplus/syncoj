"""把 zip 的打包 / 改密码放进子进程跑。

``zipcrypto`` 的加密是纯 Python 逐字节算的（约 1.9 MB/s），全程占着 GIL：在服务端进程里
处理一个 200 MB 的包，几分钟内所有心跳与上传都要和它抢。换线程没有用，只能换进程。

父进程只传路径与密码。密码走标准输入，**不进命令行** —— 命令行对本机所有用户可见。
子进程把结果写到父进程给的目标文件，标准输出只回一行 JSON：``{"error": 异常类名或 null, …}``。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from . import zipcrypto

__all__ = ["pack_file", "rewrite_file"]

log = logging.getLogger(__name__)

#: 子进程可能回的异常。按名字还原成同一个类，调用方的 except 不用区分是谁抛的
_ERRORS = {
    cls.__name__: cls
    for cls in (
        zipcrypto.ZipCryptoError,
        zipcrypto.NotAZipError,
        zipcrypto.PasswordRequiredError,
        zipcrypto.BadPasswordError,
        zipcrypto.UnsupportedCompressionError,
    )
}


def rewrite_file(
    source: Path, dest: Path, *, new_password: str, old_password: Optional[str] = None
) -> None:
    """``zipcrypto.rewrite_zip`` 的子进程版。"""
    _run(
        {
            "action": "rewrite",
            "source": str(source),
            "dest": str(dest),
            "password": new_password,
            "old_password": old_password,
        }
    )


def pack_file(source: Path, dest: Path, *, member_name: str, password: str) -> None:
    """``zipcrypto.pack_member`` 的子进程版。"""
    _run(
        {
            "action": "pack",
            "source": str(source),
            "dest": str(dest),
            "member_name": member_name,
            "password": password,
        }
    )


def _run(job: Dict[str, Any]) -> None:
    env = dict(os.environ)
    # 子进程要 import 到同一份 syncoj_server（开发检出、可编辑安装都一样）
    package_parent = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [package_parent, env.get("PYTHONPATH")]))
    done = subprocess.run(
        [sys.executable, "-m", "syncoj_server.services.zip_process"],
        input=json.dumps(job).encode("ascii"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        reply = json.loads(done.stdout.decode("ascii"))
    except ValueError:
        # 没有回执 = 子进程自己崩了（内存不足被杀、磁盘写满…）
        log.error(
            "zip 子进程异常退出（%s）：%s",
            done.returncode, done.stderr.decode("utf-8", "replace")[-2000:],
        )
        raise zipcrypto.ZipCryptoError("处理进程异常退出（%s）" % done.returncode)
    if reply["error"]:
        raise _ERRORS.get(reply["error"], zipcrypto.ZipCryptoError)(reply["message"])


def _child() -> None:
    job = json.loads(sys.stdin.buffer.read().decode("ascii"))
    if hasattr(os, "nice"):
        os.nice(10)  # 让着服务端：考试中收代码比改密码急
    reply: Dict[str, Any] = {"error": None}
    try:
        with open(job["source"], "rb") as source, open(job["dest"], "wb") as dest:
            password = job["password"].encode("utf-8")
            if job["action"] == "pack":
                zipcrypto.pack_member(
                    source, dest, member_name=job["member_name"], password=password
                )
            else:
                old = job["old_password"]
                zipcrypto.rewrite_zip(
                    source,
                    dest,
                    new_password=password,
                    old_password=old.encode("utf-8") if old else None,
                )
    except (zipcrypto.ZipCryptoError, OSError) as exc:
        reply = {"error": type(exc).__name__, "message": str(exc)}
    print(json.dumps(reply))


if __name__ == "__main__":
    _child()
