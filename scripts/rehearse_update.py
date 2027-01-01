#!/usr/bin/env python3
"""发版前的升级演练：用旧版本自己的「系统更新」升到刚打好的包。

    python scripts/rehearse_update.py --new dist/algogauge-0.15.0.tar.gz --old syncoj-0.14.0.tar.gz
    python scripts/rehearse_update.py --new dist/algogauge-0.15.0.tar.gz     # 没有旧包：自己升自己

负责安装的是**旧版本**的代码，新版本的测试测不到它；包的目录结构、依赖或迁移只要有一处
旧版本处理不了，发出去之后所有服务端都升不上来。所以这里真的装一份旧版本、建库、写数据，
让它从本机的 HTTPS 服务检查、下载、安装、重启，再确认版本号变了、数据还在。

没给旧包，或旧版本还没有自更新时，把新包改成 0.0.1 当旧版本用，日志里会写明。

要 openssl 与能装 Python 依赖的网络。只用标准库。
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import http.server
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

PASSWORD = "rehearse-1234"
WAIT_SECONDS = 300


class Failed(Exception):
    pass


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def package_version(package: Path) -> str:
    match = re.match(r"^(?:algogauge|syncoj)-([0-9].*)\.tar\.gz$", package.name)
    if match is None:
        raise Failed("文件名要是 algogauge-<版本>.tar.gz：%s" % package)
    return match.group(1)


def extract(package: Path, into: Path) -> Path:
    into.mkdir(parents=True)
    with tarfile.open(str(package), "r:gz") as archive:
        if hasattr(tarfile, "data_filter"):
            archive.extractall(str(into), filter="data")
        else:
            archive.extractall(str(into))
    return into / package.name[:-len(".tar.gz")]


def restamp(root: Path, before: str, after: str) -> None:
    for rel in ("server/pyproject.toml", "server/syncoj_server/__init__.py"):
        path = root / rel
        text = path.read_text(encoding="utf-8")
        if '"%s"' % before not in text:
            raise Failed("%s 里找不到版本号 %s" % (rel, before))
        path.write_text(text.replace('"%s"' % before, '"%s"' % after, 1), encoding="utf-8")


def serve_release(work: Path, package: Path) -> str:
    """起一个本机 HTTPS 更新来源，返回发布接口地址。要信任的证书写在 ``work/trusted.pem``。"""
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
         "-keyout", str(work / "cert.key"), "-out", str(work / "cert.pem")],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    # 服务端用 SSL_CERT_FILE 信任它，而 pip 可能也看这个变量：连同系统的根证书一起放进去
    system = os.environ.get("SSL_CERT_FILE") or ssl.get_default_verify_paths().cafile
    trusted = (work / "cert.pem").read_bytes()
    if system and Path(system).is_file():
        trusted += b"\n" + Path(system).read_bytes()
    (work / "trusted.pem").write_bytes(trusted)
    www = work / "www"
    www.mkdir()
    shutil.copyfile(str(package), str(www / package.name))

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Quiet, directory=str(www))
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(work / "cert.pem"), str(work / "cert.key"))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    base = "https://localhost:%d" % server.server_address[1]
    version = package_version(package)
    (www / "releases.json").write_text(json.dumps([{
        "tag_name": "v" + version, "draft": False, "prerelease": "-" in version,
        "html_url": base + "/", "published_at": None, "body": "升级演练",
        "assets": [{
            "name": package.name, "browser_download_url": "%s/%s" % (base, package.name),
            "digest": "sha256:" + hashlib.sha256(package.read_bytes()).hexdigest(),
        }],
    }]), encoding="utf-8")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return base + "/releases.json"


def server_command(scripts: Path) -> str:
    """装出来的服务端命令：0.15.0 起叫 ``algogauge-server``，以前叫 ``syncoj-server``。"""
    for name in ("algogauge-server", "syncoj-server"):
        if (scripts / (name + (".exe" if os.name == "nt" else ""))).is_file():
            return name
    raise Failed("%s 里没有服务端命令" % scripts)


class Api:
    def __init__(self, port: int) -> None:
        self.base = "http://127.0.0.1:%d" % port
        self.token = ""
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def __call__(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        request = urllib.request.Request(
            self.base + path, method=method, headers=headers,
            data=None if body is None else json.dumps(body).encode("utf-8"),
        )
        try:
            with self.opener.open(request, timeout=60) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise Failed("%s %s 返回 %d：%s" % (method, path, exc.code, exc.read().decode("utf-8", "replace")))

    def login(self) -> None:
        self.token = self("POST", "/api/v1/admin/login", {"username": "admin", "password": PASSWORD})["token"]

    def wait_version(self, version: str, process: "subprocess.Popen[bytes]") -> None:
        deadline = time.monotonic() + WAIT_SECONDS
        seen = "没有响应"
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise Failed("服务端退出了（%s），没有等到 %s" % (process.returncode, version))
            try:
                seen = self("GET", "/healthz")["version"]
                if seen == version:
                    return
            except (OSError, ValueError):
                pass
            if self.token:
                self._raise_if_failed()
            time.sleep(1)
        raise Failed("%d 秒内没有等到版本 %s（现在：%s）" % (WAIT_SECONDS, version, seen))

    def _raise_if_failed(self) -> None:
        try:
            status = self("GET", "/api/v1/admin/update")
        except (OSError, ValueError):
            return  # 正在重启
        result = status.get("last_result") or {}
        if status.get("error") or result.get("ok") is False:
            raise Failed("安装失败：%s" % (status.get("error") or result.get("error")))


def rehearse(new: Path, old: Optional[Path], work: Path) -> None:
    target = package_version(new)
    root = extract(old, work / "app") if old else None
    if root is None or not (root / "server/syncoj_server/services/self_update.py").is_file():
        print("%s，把新包改成 0.0.1 当旧版本" % ("旧版本没有自更新" if root else "没有旧包"), flush=True)
        shutil.rmtree(str(work / "app"), ignore_errors=True)
        root = extract(new, work / "app")
        restamp(root, target, "0.0.1")
        before = "0.0.1"
    else:
        assert old is not None
        before = package_version(old)

    print("安装 %s" % before, flush=True)
    subprocess.run([sys.executable, "-m", "venv", str(root / ".venv")], check=True)
    scripts = root / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    python = str(scripts / "python")
    subprocess.run([python, "-m", "pip", "install", "-q", "--disable-pip-version-check", "-e",
                    str(root / "server")], check=True)
    source = serve_release(work, new)
    port, public_port = free_port(), free_port()
    # 旧名字：被升级的旧版本只认它，新版本也要照样认（ADR-0026）
    env = {**os.environ, "SYNCOJ_PUBLIC_PORT": str(public_port), "NO_PROXY": "localhost,127.0.0.1",
           "no_proxy": "localhost,127.0.0.1"}
    # 像现场那样用命令启动：Windows 上更新时 pip 要换掉的就是正在运行的这个 exe
    command = server_command(scripts)
    cli = [str(scripts / command)]
    subprocess.run(cli + ["init", "--admin-password", PASSWORD], cwd=str(root), env=env, check=True,
                   stdout=subprocess.DEVNULL)
    log = work / "server.log"
    with log.open("wb") as handle:
        process = subprocess.Popen(
            cli + ["serve", "--port", str(port)], cwd=str(root), stdout=handle, stderr=subprocess.STDOUT,
            env={**env, "SSL_CERT_FILE": str(work / "trusted.pem")},
        )
    try:
        api = Api(port)
        api.wait_version(before, process)
        api.login()
        api("POST", "/api/v1/admin/contests", {"name": "升级演练", "slug": "rehearse"})
        settings = api("GET", "/api/v1/admin/update")["settings"]
        settings.update(mode="off", source=source)
        if "-" in target:
            settings["channel"] = "beta"
        api("PUT", "/api/v1/admin/settings/update", settings)
        status = api("POST", "/api/v1/admin/update/check")
        if status["latest_version"] != target:
            raise Failed("检查更新没有看到 %s：%s" % (target, status))
        print("%s → %s" % (before, target), flush=True)
        api("POST", "/api/v1/admin/update/install", {"version": target, "force": False})
        api.wait_version(target, process)
        result = api("GET", "/api/v1/admin/update")["last_result"]
        if not result or not result["ok"] or result["version"] != target:
            raise Failed("安装结果不对：%s" % result)
        api.login()
        slugs = [item["slug"] for item in api("GET", "/api/v1/admin/contests")["items"]]
        if "rehearse" not in slugs:
            raise Failed("升级后场次不见了：%s" % slugs)
        # 更新后新命令要在、要能跑（ADR-0025）
        subprocess.run([str(scripts / "algogauge-server"), "--help"], check=True, stdout=subprocess.DEVNULL)
        # 原来那个启动命令也还在：写着它的 systemd 单元、计划任务下次开机才起得来
        subprocess.run([str(scripts / command), "--help"], check=True, stdout=subprocess.DEVNULL)
    except BaseException:
        print(log.read_text(encoding="utf-8", errors="replace")[-6000:], file=sys.stderr)
        raise
    finally:
        if os.name == "nt":
            # 更新过的服务端是原进程的子进程，要连着整棵树结束
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], stdout=subprocess.DEVNULL)
        process.terminate()
        try:
            process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            process.kill()


def main() -> int:
    parser = argparse.ArgumentParser(description="用旧版本的「系统更新」升到新包")
    parser.add_argument("--new", required=True, type=Path)
    parser.add_argument("--old", type=Path, default=None)
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory(prefix="syncoj-rehearse-") as where:
            rehearse(args.new.resolve(), args.old.resolve() if args.old else None, Path(where))
    except (Failed, OSError, subprocess.CalledProcessError) as exc:
        print("升级演练失败：%s" % exc, file=sys.stderr)
        return 1
    print("升级演练通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
