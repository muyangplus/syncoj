"""评测机的目录从 ``syncoj-judge`` 搬到 ``algogauge-judge``（ADR-0027）：真跑 install.sh，根目录与 systemctl 是假的。"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from syncoj_server.models import Contest

pytestmark = pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="需要 bash")

TOKEN = "n" * 43
#: 假的 systemctl：enable / disable 记在 enabled/ 下，active 与 pid 记在 state/ 下。
#: 新服务的表现由 behaviour 决定：ok / dead（起不来）/ flapping（起来了又重启）
SYSTEMCTL = r"""#!/bin/bash
S="{state}"; U="{root}/etc/systemd/system"
echo "systemctl $*" >> "$S/calls"
[ ! -e "$S/gone" ] || exit 1
verb="$1"; shift; now=0; names=()
while [ $# -gt 0 ]; do case "$1" in --now) now=1 ;; -p) shift ;; -*) ;; *) names+=("$1") ;; esac; shift; done
for n in "${{names[@]}}"; do
    case "$n" in *.*) ;; *) n="$n.service" ;; esac
    case "$verb" in
        is-enabled) [ -e "$S/enabled/$n" ]; exit ;;
        is-active) [ -e "$S/active/$n" ]; exit ;;
        show) [ "$(cat "$S/behaviour")" != flapping ] || echo x >> "$S/pid"
              echo "MainPID=$(wc -l < "$S/pid")"; exit ;;
        enable) [ -e "$U/$n" ] || exit 1; touch "$S/enabled/$n" ;;
        disable) rm -f "$S/enabled/$n"; [ "$now" -eq 0 ] || rm -f "$S/active/$n" ;;
        stop) rm -f "$S/active/$n" ;;
        start|restart)
            [ -e "$U/$n" ] || exit 1
            if [ "$n" = algogauge-judge.service ] && [ "$(cat "$S/behaviour")" = shutdown ]; then touch "$S/gone"; exit 1; fi
            if grep -q "{root}/opt/algogauge-judge/" "$U/$n" && [ "$(cat "$S/behaviour")" = dead ]; then
                rm -f "$S/active/$n"; continue; fi
            touch "$S/active/$n" ;;
    esac
done
exit 0
"""


class Host:
    """临时根目录里的一台旧评测机。``era`` 是 0.14.0（服务也叫 syncoj-judge）或 0.16.0。"""

    def __init__(self, client, tmp_path: Path, era: str = "0.16.0") -> None:
        self.root, self.state, self.client = tmp_path / "root", tmp_path / "state", client
        self.service = "syncoj-judge" if era == "0.14.0" else "algogauge-judge"
        for path in ("opt/syncoj-judge", "etc/syncoj-judge", "var/cache/syncoj-judge", "var/tmp", "usr/local/bin",
                     "usr/local/lib/syncoj-judge/kotlinc/bin", "etc/systemd/system"):
            (self.root / path).mkdir(parents=True)
        self.write("opt/syncoj-judge/%s.pyz" % self.service, "old")
        self.write("opt/syncoj-judge/env.json", '{"kotlin": {}}')
        self.write("opt/syncoj-judge/install.json", "{}")
        self.write("etc/syncoj-judge/token", "old-token")
        self.write("var/cache/syncoj-judge/abc.zip", "zip")
        self.write("usr/local/lib/syncoj-judge/kotlinc/bin/kotlinc", "kotlinc")
        (self.root / "usr/local/bin/kotlinc").symlink_to(
            self.root / "usr/local/lib/syncoj-judge/kotlinc/bin/kotlinc")
        for suffix in (".service", "-setup.path", "-setup.service"):
            self.write("etc/systemd/system/%s%s" % (self.service, suffix),
                       "[Service]\nExecStart=python3 %s/opt/syncoj-judge/%s.pyz\n" % (self.root, self.service))
        self.write("etc/systemd/system/%s.service.d/override.conf" % self.service,
                   "[Service]\nReadWritePaths=%s/var/cache/syncoj-judge\n" % self.root)
        for path in ("enabled", "active"):
            (self.state / path).mkdir(parents=True)
            for suffix in (".service", "-setup.path"):
                (self.state / path / (self.service + suffix)).touch()
        (self.state / "behaviour").write_text("ok", encoding="utf-8")
        (self.state / "pid").write_text("1\n", encoding="utf-8")
        self.pyz = tmp_path / "worker.pyz"
        self.pyz.write_bytes(client.get("/judge/worker.pyz").content)
        self.bindir = tmp_path / "bin"
        self.bindir.mkdir()
        self.tool("systemctl", SYSTEMCTL.format(state=self.state, root=self.root))
        self.tool("curl", '#!/bin/bash\nwhile [ "$1" != -o ]; do shift; done\ncp "%s" "$2"\n' % self.pyz)
        self.tool("sleep", "#!/bin/bash\n")
        self.tool("chown", "#!/bin/bash\n")
        self.tool("useradd", "#!/bin/bash\n")
        self.tool("g++", "#!/bin/bash\n")
        self.tool("id", "#!/bin/bash\n[ \"$1\" != -u ] || echo 0\n")
        self.before = self.snapshot()

    def write(self, path: str, text: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def tool(self, name: str, text: str) -> None:
        (self.bindir / name).write_text(text, encoding="utf-8")
        (self.bindir / name).chmod(0o755)

    def snapshot(self) -> dict:
        found = {}
        for path in sorted(self.root.rglob("*")):
            if path.is_symlink():
                found[str(path.relative_to(self.root))] = os.readlink(str(path))
            elif path.is_file():
                found[str(path.relative_to(self.root))] = path.read_text(encoding="utf-8", errors="replace")
        return found

    def running(self) -> set:
        return {path.name for path in (self.state / "active").iterdir()}

    def enabled(self) -> set:
        return {path.name for path in (self.state / "enabled").iterdir()}

    def install(self) -> subprocess.CompletedProcess:
        body = self.client.get("/judge/install.sh").content.decode("utf-8")
        for prefix in ("/opt/", "/etc/", "/var/cache/", "/var/tmp/", "/usr/local/"):
            body = body.replace("=" + prefix, "=%s%s" % (self.root, prefix)).replace(
                ' "' + prefix, ' "%s%s' % (self.root, prefix)).replace(" " + prefix, " %s%s" % (self.root, prefix))
        script = self.root.parent / "install.sh"
        script.write_text(body, encoding="utf-8")
        env = {"PATH": "%s:%s" % (self.bindir, os.environ["PATH"]), "LANG": "C.UTF-8"}
        return subprocess.run(["bash", str(script), TOKEN, "--backend", "rlimit", "--yes"], env=env, timeout=60,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)

    def old_dirs(self) -> list:
        return [path for path in ("opt/syncoj-judge", "etc/syncoj-judge", "var/cache/syncoj-judge",
                                  "usr/local/lib/syncoj-judge") if (self.root / path).exists()]


NEW_UNITS = {"algogauge-judge.service", "algogauge-judge-setup.path"}


@pytest.mark.parametrize("era", ["0.14.0", "0.16.0"])
def test_重跑安装命令_四个目录都搬走(client, tmp_path, era) -> None:
    host = Host(client, tmp_path, era)
    result = host.install()
    assert result.returncode == 0, result.stdout
    assert host.old_dirs() == [], result.stdout
    now = host.snapshot()
    assert now["opt/algogauge-judge/env.json"] == '{"kotlin": {}}'
    assert now["var/cache/algogauge-judge/abc.zip"] == "zip"
    assert now["etc/algogauge-judge/token"] == TOKEN + "\n"
    assert now["usr/local/bin/kotlinc"] == str(host.root / "usr/local/lib/algogauge-judge/kotlinc/bin/kotlinc")
    assert now["usr/local/lib/algogauge-judge/kotlinc/bin/kotlinc"] == "kotlinc"
    units = {path: text for path, text in now.items() if path.startswith("etc/systemd/system/")}
    assert len(units) == 4 and not [path for path, text in units.items() if "syncoj-judge/" in text
                                    or text.rstrip().endswith("/syncoj-judge")]
    assert "CacheDirectory=algogauge-judge\n" in units["etc/systemd/system/algogauge-judge.service"]
    assert host.running() == host.enabled() == NEW_UNITS
    assert not list((host.root / "var/tmp").iterdir())

    again = host.install()
    assert again.returncode == 0 and "搬到" not in again.stdout
    assert host.snapshot()["opt/algogauge-judge/env.json"] == '{"kotlin": {}}'


@pytest.mark.parametrize("era", ["0.14.0", "0.16.0"])
@pytest.mark.parametrize("behaviour", ["dead", "flapping", "copy"])
def test_新的没跑稳或复制失败_原样退回(client, tmp_path, era, behaviour) -> None:
    host = Host(client, tmp_path, era)
    if behaviour == "copy":
        host.tool("cp", '#!/bin/bash\ncase "$*" in *cache/syncoj-judge*) echo 磁盘满; exit 1 ;; esac\nexec /bin/cp "$@"\n')
    else:
        (host.state / "behaviour").write_text(behaviour, encoding="utf-8")
    units = host.enabled()
    result = host.install()
    assert result.returncode != 0 and "已退回旧目录" in result.stdout, result.stdout
    assert host.snapshot() == host.before
    assert host.running() == host.enabled() == units


@pytest.mark.parametrize("era", ["0.14.0", "0.16.0"])
def test_搬到一半关机_启用着的单元指着完整的目录(client, tmp_path, era) -> None:
    """systemd 先走了、安装脚本还活着一小会儿：这时退回只会拆掉唯一能开机启动的单元（真机上出过）。"""
    host = Host(client, tmp_path, era)
    (host.state / "behaviour").write_text("shutdown", encoding="utf-8")
    assert host.install().returncode != 0
    assert host.enabled() == NEW_UNITS
    unit = (host.root / "etc/systemd/system/algogauge-judge.service").read_text(encoding="utf-8")
    assert "/opt/algogauge-judge/algogauge-judge.pyz" in unit
    assert (host.root / "opt/algogauge-judge/algogauge-judge.pyz").is_file()
    (host.state / "gone").unlink()
    (host.state / "behaviour").write_text("ok", encoding="utf-8")
    result = host.install()
    assert result.returncode == 0 and host.old_dirs() == [], result.stdout
    assert host.snapshot()["opt/algogauge-judge/env.json"] == '{"kotlin": {}}'


def test_比赛中不搬_装在旧目录_赛后再搬(client, tmp_path) -> None:
    with client.app.state.ctx.db.session() as session:
        session.add(Contest(slug="live", name="正在考", status="running"))
    assert "\nCONTEST_RUNNING=1\n" in client.get("/judge/install.sh").text
    assert "$ContestRunning = $true" in client.get("/judge/install.ps1").content.decode("utf-8-sig")
    host = Host(client, tmp_path)
    result = host.install()
    assert result.returncode == 0 and "有场次正在进行" in result.stdout, result.stdout
    assert not (host.root / "opt/algogauge-judge").exists()
    unit = host.snapshot()["etc/systemd/system/algogauge-judge.service"]
    assert "/opt/syncoj-judge/algogauge-judge.pyz" in unit and "CacheDirectory=syncoj-judge\n" in unit

    with client.app.state.ctx.db.session() as session:
        session.query(Contest).update({"status": "closed"})
    result = host.install()
    assert result.returncode == 0 and host.old_dirs() == [], result.stdout


def test_空间不够不搬(client, tmp_path) -> None:
    host = Host(client, tmp_path)
    host.tool("df", "#!/bin/bash\necho head\necho x 1 1 1000 1% /\n")
    result = host.install()
    assert result.returncode == 0 and "空间不够" in result.stdout, result.stdout
    assert (host.root / "opt/syncoj-judge/algogauge-judge.pyz").exists()
    assert host.running() == NEW_UNITS


def test_上次没删干净的旧目录_这次顺手删(client, tmp_path) -> None:
    host = Host(client, tmp_path)
    assert host.install().returncode == 0
    host.write("opt/syncoj-judge/left.txt", "x")
    result = host.install()
    assert result.returncode == 0 and host.old_dirs() == [], result.stdout
