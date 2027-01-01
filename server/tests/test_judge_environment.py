"""环境管理（§12.22）：检测、下载核对、安装记录、标记文件、评测机流程与管理端接口。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from typing import get_args

from syncoj_server import schemas
from syncoj_server.judging import toolchain, uninstall, worker
from syncoj_server.services import self_update

from test_judge_workers import bearer, issued, poll, workers  # noqa: F401 - issued 是夹具

posix = pytest.mark.skipif(sys.platform == "win32", reason="Linux 上的装法")
READY = {"components": {"gxx": {"version": "13.3.0", "managed": False, "updatable": False}}}


def features(*extra):
    return ["slots", "uninstall"] + list(extra)


def manage(client, admin_headers, row, action, *components):
    return client.post("/api/v1/admin/judge-workers/%d/environment" % row["id"],
                       json={"action": action, "components": list(components)}, headers=admin_headers)


# --------------------------------------------------------------------------- #
# 下载、解压
# --------------------------------------------------------------------------- #


@pytest.fixture()
def package():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("kotlinc/bin/kotlinc", "#!/bin/sh\n")
        archive.writestr("kotlinc/build.txt", "2.4.21-release-1")
        archive.writestr("kotlinc/lib/kotlin-compiler.jar", "jar")
    return buffer.getvalue()


@pytest.fixture()
def site(package):
    """本地下载站：/bad 内容不对，/gone 404，其余给真包。"""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path.startswith("/gone"):
                self.send_error(404)
                return
            body = b"x" * len(package) if self.path.startswith("/bad") else package
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % server.server_port, hits
    server.shutdown()
    server.server_close()


def archive_at(base, package, *mirrors):
    return toolchain.Archive(base + "/ok/kotlin.zip", hashlib.sha256(package).hexdigest(), len(package), "kotlinc",
                             tuple(base + item for item in mirrors))


def test_下载_来源坏了或内容不对就换下一个(site, package, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(toolchain, "GITHUB_MIRRORS", ())
    base, hits = site
    found = toolchain.download(archive_at(base, package, "/gone/a.zip", "/bad/a.zip"), tmp_path)
    assert found.read_bytes() == package
    assert hits == ["/gone/a.zip", "/bad/a.zip", "/ok/kotlin.zip"]


def test_下载_全都不行时说明怎么手动装(site, package, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(toolchain, "GITHUB_MIRRORS", ())
    base, _hits = site
    archive = archive_at(base, package)._replace(url=base + "/bad/kotlin.zip")
    with pytest.raises(toolchain.SetupError, match="--from"):
        toolchain.download(archive, tmp_path)
    (tmp_path / "kotlin.zip").write_bytes(b"not it")
    with pytest.raises(toolchain.SetupError, match="sha256"):
        toolchain.download(archive, tmp_path, tmp_path)
    (tmp_path / "kotlin.zip").write_bytes(package)
    assert toolchain.download(archive, tmp_path / "x", tmp_path) == tmp_path / "kotlin.zip"


def test_压缩包来源都有国内镜像_sha256写死() -> None:
    for archive in (toolchain.KOTLIN, toolchain.WINDOWS_JDK, toolchain.WINDOWS_GXX):
        assert len(archive.sha256) == 64 and archive.url.startswith("https://github.com/")
        sources = toolchain._sources(archive)
        assert sources[-1] == archive.url and len(sources) > 1
        assert all(url.startswith("https://") for url in sources)


# --------------------------------------------------------------------------- #
# 装、更新、卸（Linux：Kotlin 从压缩包，其余用包管理器）
# --------------------------------------------------------------------------- #


@pytest.fixture()
def linux(tmp_path, monkeypatch, site, package):
    """假的 /usr/local 与包管理器：apt 装上就多两个包和对应的命令。"""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    installed = ["libc6"]
    calls = []

    def command(name):
        (bindir / name).write_text("#!/bin/sh\necho 21.0.1\n")
        os.chmod(str(bindir / name), 0o755)

    def fake_run(argv):
        calls.append(" ".join(argv))
        if "default-jdk-headless" in argv:
            installed.extend(["default-jdk-headless", "openjdk-21-jdk-headless"])
            command("java")
            command("javac")
        if argv[:2] == ["dpkg", "--remove"]:
            for item in argv[2:]:
                installed.remove(item)
            (bindir / "javac").unlink()

    monkeypatch.setattr(toolchain, "_run", fake_run)
    monkeypatch.setattr(toolchain, "_manager", lambda: "apt-get")
    monkeypatch.setattr(toolchain, "_packages_installed", lambda manager: sorted(installed))
    monkeypatch.setattr(toolchain, "SANDBOX_PATH", (str(bindir),))
    monkeypatch.setattr(toolchain, "GITHUB_MIRRORS", ())
    monkeypatch.setattr(toolchain, "KOTLIN", archive_at(site[0], package))
    monkeypatch.setattr(toolchain, "LINUX_KOTLIN", tmp_path / "lib" / "kotlinc")
    monkeypatch.setattr(toolchain, "LINUX_KOTLIN_LINK", bindir / "kotlinc")
    monkeypatch.setattr(toolchain, "LEGACY_LINUX_KOTLIN", tmp_path / "old-lib" / "kotlinc")
    command("gcc")
    command("g++")
    return bindir, state, calls


@posix
def test_只装勾选的_记下是谁装的_卸载只动自己的(linux) -> None:
    bindir, state, calls = linux
    path = toolchain.search_path(None)
    assert toolchain.missing(path) == ["python", "java", "kotlin"]
    assert toolchain.apply("install", ["kotlin", "java", "gxx"], None, state) == []
    assert not [call for call in calls if "python3" in call or "g++" in call]
    found = toolchain.inventory(path, state)
    assert found["gxx"] == {"version": "21.0.1", "managed": False, "updatable": False}
    assert found["java"]["managed"] and found["java"]["updatable"]
    assert found["kotlin"] == {"version": "2.4.21", "managed": True, "updatable": False}
    assert "python" not in found
    record = toolchain.read_record(state)
    assert record["java"]["packages"] == ["default-jdk-headless", "openjdk-21-jdk-headless"]
    assert os.access(str(bindir / "kotlinc"), os.X_OK)

    problems = toolchain.apply("remove", ["gxx", "java", "kotlin"], None, state)
    assert len(problems) == 1 and "系统里原有的" in problems[0]
    assert calls[-1] == "dpkg --remove default-jdk-headless openjdk-21-jdk-headless"
    assert calls[-2].startswith("dpkg --no-act --remove ")
    assert (bindir / "g++").exists() and not os.path.lexists(str(bindir / "kotlinc"))
    assert not toolchain.LINUX_KOTLIN.exists()
    assert toolchain.read_record(state) == {}


@posix
@pytest.mark.parametrize("action", ["update", "remove"])
def test_旧目录里的Kotlin_更新与卸载时收走(linux, action) -> None:
    """自动更新过、没重跑安装命令的评测机：Kotlin 还在旧名字的目录里（ADR-0027）。"""
    bindir, state, _calls = linux
    assert toolchain.apply("install", ["kotlin"], None, state) == []
    legacy = toolchain.LEGACY_LINUX_KOTLIN
    legacy.parent.mkdir()
    toolchain.LINUX_KOTLIN.rename(legacy)
    (bindir / "kotlinc").unlink()
    (bindir / "kotlinc").symlink_to(legacy / "bin" / "kotlinc")
    record = json.loads((state / toolchain.RECORD_NAME).read_text(encoding="utf-8"))
    record["kotlin"]["sha256"] = "0" * 64  # 旧版本
    (state / toolchain.RECORD_NAME).write_text(json.dumps(record), encoding="utf-8")
    assert toolchain.apply(action, ["kotlin"], None, state) == []
    assert not legacy.parent.exists()
    assert os.path.lexists(str(bindir / "kotlinc")) == (action == "update")
    assert toolchain.LINUX_KOTLIN.exists() == (action == "update")


@posix
def test_换了内置版本才能更新kotlin(linux) -> None:
    _bindir, state, _calls = linux
    assert toolchain.apply("install", ["kotlin"], None, state) == []
    record = toolchain.read_record(state)
    record["kotlin"]["sha256"] = "0" * 64
    toolchain.write_record(state, record)
    assert toolchain.inventory(toolchain.search_path(None), state)["kotlin"]["updatable"] is True
    assert toolchain.apply("update", ["kotlin"], None, state) == []
    assert toolchain.inventory(toolchain.search_path(None), state)["kotlin"]["updatable"] is False


@posix
def test_别的软件还依赖时不卸_记录留着(linux, monkeypatch) -> None:
    _bindir, state, _calls = linux
    assert toolchain.apply("install", ["java"], None, state) == []

    def refuse(argv):
        raise toolchain.SetupError("dpkg 失败")

    monkeypatch.setattr(toolchain, "_run", refuse)
    assert "别的软件还在用" in toolchain.apply("remove", ["java"], None, state)[0]
    assert "java" in toolchain.read_record(state)


@posix
def test_一项失败不影响别的(linux, monkeypatch) -> None:
    _bindir, state, _calls = linux
    monkeypatch.setattr(toolchain, "KOTLIN", toolchain.KOTLIN._replace(sha256="1" * 64))
    problems = toolchain.apply("install", ["java", "kotlin"], None, state)
    assert len(problems) == 1 and problems[0].startswith("安装 Kotlin 失败")
    assert set(toolchain.read_record(state)) == {"java"}


# --------------------------------------------------------------------------- #
# 标记与状态
# --------------------------------------------------------------------------- #


def test_标记只认已知的名字_用过就删(tmp_path) -> None:
    marker = tmp_path / ".setup-requested"
    assert toolchain.read_marker(str(marker)) is None
    marker.write_text("remove kotlin ../../etc $(id) java", encoding="ascii")
    assert toolchain.read_marker(str(marker)) == ("remove", ["java", "kotlin"])
    assert not marker.exists()
    marker.write_text("purge java", encoding="ascii")
    assert toolchain.read_marker(str(marker)) == ("install", [])


@posix
def test_标记是符号链接时不读它指向的文件(tmp_path) -> None:
    target = tmp_path / "secret"
    target.write_text("install java", encoding="ascii")
    marker = tmp_path / "marker"
    marker.symlink_to(target)
    assert toolchain.read_marker(str(marker)) == ("install", [])
    assert target.exists() and not os.path.lexists(str(marker))


def test_请求_写标记_跟进度_没人理时报失败(tmp_path) -> None:
    now = [0.0]
    marker = tmp_path / ".setup-requested"
    request = toolchain.Request("install", ["kotlin", "java"], tmp_path, marker, clock=lambda: now[0])
    request.start()
    assert marker.read_text(encoding="ascii").split() == ["install", "java", "kotlin"]
    assert request.poll() == ("running", "")
    toolchain.write_status(tmp_path, "running", "安装 JDK（1/2）")
    assert request.poll() == ("running", "安装 JDK（1/2）")
    toolchain.write_status(tmp_path, "done")
    assert request.poll() == ("done", "")

    # 上一次的 done 不能当成这一次的
    again = toolchain.Request("install", ["java"], tmp_path, marker, clock=lambda: now[0])
    again.start()
    assert again.poll() == ("running", "")
    now[0] += toolchain.Request.START_SECONDS + 1
    state, message = again.poll()
    assert state == "failed" and "安装命令" in message and not marker.exists()


@posix
def test_本机评测机不是root时只能查看(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert worker.setup_factory(uninstall.Manifest("local"), tmp_path)[1] is None
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert worker.setup_factory(uninstall.Manifest("local"), tmp_path)[1] is not None
    # 安装脚本装的旧版本没有 setup_marker：以 root 运行（rlimit）也不自己动手
    assert worker.setup_factory(uninstall.Manifest("systemd", "/x", tmp_path / "install.json"), tmp_path)[1] is None


# --------------------------------------------------------------------------- #
# 评测机：评完手上的才开始，期间不领任务，做完重启
# --------------------------------------------------------------------------- #


class FakeRequest:
    def __init__(self, states):
        self.states = states
        self.started = 0

    def start(self):
        self.started += 1

    def poll(self):
        return self.states.pop(0)


class ScriptedServer:
    def __init__(self):
        self.bodies = []

    def request(self, method, path, body=None):
        self.bodies.append(body)
        reply = {"task": None, "command": "setup", "setup": {"action": "install", "components": ["java"]}}
        return 200, json.dumps(reply).encode()


@pytest.mark.parametrize("final,failure", [(("done", ""), ""), (("failed", "没网"), "没网")])
def test_评测机做环境操作_报进度_做完重启(tmp_path, final, failure) -> None:
    server = ScriptedServer()
    request = FakeRequest([("running", "安装 JDK（1/1）"), final])
    asked = []

    def factory(action, names):
        asked.append((action, names))
        return request

    subject = worker.Worker(server, lambda: None, tmp_path, poll_seconds=0.01, setup=factory, environment=dict(READY))
    assert subject.run_forever() == 0
    assert asked == [("install", ["java"])] and request.started == 1
    assert "setup" in subject.status["features"]
    assert [body["want"] for body in server.bodies] == [1, 0]
    assert server.bodies[1]["environment"]["setup"] == "running"
    assert server.bodies[1]["environment"]["message"] == "安装 JDK（1/1）"
    assert subject.restart_requested and subject.setup_failure == failure
    worker.remember_failure(tmp_path, subject.setup_failure)
    assert (tmp_path / worker.FAILURE_NAME).exists() is bool(failure)


def test_没有gxx时不领任务(tmp_path) -> None:
    def make(environment):
        return worker.Worker(ScriptedServer(), lambda: None, tmp_path, environment=environment)._ready()

    assert make(None) and make(dict(READY))
    assert not make({"components": {"python": {"version": "3.12"}}})


# --------------------------------------------------------------------------- #
# 管理端
# --------------------------------------------------------------------------- #


def test_组件与操作的名字两边一致() -> None:
    assert list(get_args(schemas.EnvironmentComponent)) == list(toolchain.COMPONENTS)
    assert list(get_args(schemas.EnvironmentAction)) == list(toolchain.ACTIONS)


def test_下发环境操作_做的时候不能再下_换了进程就复位(client, admin_headers, issued) -> None:  # noqa: F811
    token = issued["token"]
    poll(client, token, boot_id="a", features=features())
    row = workers(client, admin_headers)["评测机1"]
    assert row["setup_control"] is False and row["environment"] is None
    assert manage(client, admin_headers, row, "install", "java").json()["code"] == "judge_worker_unsupported"

    poll(client, token, boot_id="a", features=features("setup"), environment=READY)
    row = workers(client, admin_headers)["评测机1"]
    assert row["setup_control"] and row["environment"]["components"]["gxx"]["version"] == "13.3.0"
    # 系统里原有的、没装的都不能更新或卸载
    for name in ("gxx", "java"):
        assert manage(client, admin_headers, row, "remove", name).json()["code"] == "judge_environment_system"
    assert manage(client, admin_headers, row, "install", "bash").status_code == 422

    response = manage(client, admin_headers, row, "install", "java", "kotlin")
    assert response.status_code == 200, response.text
    assert response.json()["desired"] == "setup"
    assert manage(client, admin_headers, row, "install", "java").json()["code"] == "judge_worker_setting_up"
    body = dict(boot_id="a", features=features("setup"), environment=READY, want=1)
    for _ in range(2):  # 响应丢了还会再送
        reply = poll(client, token, **body)
        assert reply["command"] == "setup" and reply["task"] is None
        assert reply["setup"] == {"action": "install", "components": ["java", "kotlin"]}
    body["boot_id"] = "b"
    reply = poll(client, token, **body)
    assert reply["command"] == "run" and reply["setup"] is None


def test_比赛中不动环境(client, admin_headers, issued, monkeypatch) -> None:  # noqa: F811
    token = issued["token"]
    body = dict(boot_id="a", features=features("setup"), environment=READY)
    poll(client, token, **body)
    row = workers(client, admin_headers)["评测机1"]
    reason = [None]
    from syncoj_server.api import admin_judge

    monkeypatch.setattr(self_update, "contest_reason", lambda session: reason[0])
    monkeypatch.setattr(admin_judge, "contest_reason", lambda session: reason[0])
    assert manage(client, admin_headers, row, "install", "java").status_code == 200
    reason[0] = "场次「A」进行中"
    # 下了命令、评测机还没取走就开考了：收回
    assert poll(client, token, **body)["command"] == "run"
    assert workers(client, admin_headers)["评测机1"]["desired"] == "run"
    response = manage(client, admin_headers, row, "install", "java")
    assert response.status_code == 409 and response.json()["code"] == "contest_in_progress"


def test_安装脚本带环境管理的单元与任务(client) -> None:
    shell = client.get("/judge/install.sh").content.decode("utf-8")
    assert "PathExists=$SETUP_MARKER" in shell and "setup-env --requested $SETUP_MARKER" in shell
    assert '"setup_marker": "$SETUP_MARKER"' in shell
    powershell = client.get("/judge/install.ps1").content.decode("utf-8-sig")
    assert "setup-env --requested" in powershell and "AlgoGauge Judge Setup" in powershell
    assert "O=Python Software Foundation" in powershell
    # SYSTEM 运行的那份 Python：不在 Program Files 下就用安装目录里的副本，不直接用原来的
    assert '`"$SetupPython`" -I' in powershell and '`"$PythonExe`" -I' not in powershell
