"""单文件安装器：``syncoj_install/`` 打成一个 ``install.py`` 之后仍能独立运行、能自我复制。"""

from __future__ import annotations

import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

posix_only = pytest.mark.skipif(os.name == "nt", reason="管理单元只在 Linux 上装")


@pytest.fixture()
def single(installer_module, tmp_path: Path) -> Path:
    target = tmp_path / "dl" / "install.py"
    target.parent.mkdir()
    target.write_bytes(installer_module.single_file_bytes())
    return target


def run(script: Path, *args, cwd: Path):
    env = {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "SUDO_USER")}
    env["PYTHONIOENCODING"] = "utf-8"
    # -E -s 与 systemd 单元里的启动方式一致
    return subprocess.run([sys.executable, "-E", "-s", str(script)] + [str(a) for a in args],
                          cwd=str(cwd), env=env, capture_output=True, timeout=120)


def test_同一份源码每次打出同样的字节且带全部模块(installer_module, single: Path) -> None:
    assert installer_module.single_file_bytes() == single.read_bytes()
    with zipfile.ZipFile(str(single)) as bundle:
        names = set(bundle.namelist())
    assert names == {"__main__.py"} | {
        "%s/%s" % (path.parent.name, path.name)
        for package in (installer_module.PACKAGE_DIR, installer_module.AGENT_PACKAGE_DIR)
        for path in package.glob("*.py")
    }


def test_单文件安装器能替注册单元跑注册(single: Path, tmp_path: Path) -> None:
    """注册单元以 root 跑的是它自带的 Agent 代码：没有任何发布目录也走得到"缺密钥"这一步。"""
    config = tmp_path / "agent.ini"
    config.write_text(
        "[server]\nurl = http://127.0.0.1:9\n[agent]\nbootstrap_key_file = %s\nstate_dir = %s\n"
        "deploy_root = %s\n[scan]\nroots = %s\nprefix = none\n"
        % tuple((tmp_path / name).as_posix() for name in ("no.key", "state", "deploy", "code")),
        encoding="utf-8",
    )
    done = run(single, "--provision", "--config", config, cwd=tmp_path)
    output = (done.stdout + done.stderr).decode("utf-8", "replace")
    assert done.returncode == 2 and "统一密钥文件不存在" in output, output


@posix_only
def test_单文件安装器把自己原样装成管理单元脚本_且那份能跑启动守卫(single: Path, tmp_path: Path) -> None:
    from test_installer import make_bundle

    bundle = make_bundle(tmp_path / "v1.tar.gz", version="1.0.0")
    layout = [
        "--prefix", tmp_path / "opt", "--config-dir", tmp_path / "etc", "--state-dir", tmp_path / "state",
        "--unit-dir", tmp_path / "units", "--admin-dir", tmp_path / "admin", "--user", "nobody",
        # 子进程里没有 conftest 的沙箱：不指开就会去看（root 下还会删）宿主的 /etc/sudoers.d
        "--helper-dir", tmp_path / "helper", "--sudoers-path", tmp_path / "sudoers",
        "--skip-user", "--skip-python-check",
    ]
    # PATH 里没有 systemctl：只写文件，不碰宿主的服务
    code = (
        "import os, runpy, sys; os.environ['PATH'] = ''; sys.argv = sys.argv[1:]; "
        "runpy.run_path(sys.argv[0], run_name='__main__')"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, str(single), "--bundle", str(bundle), "--server", "http://10.0.0.1:8000"]
        + [str(item) for item in layout],
        cwd=str(tmp_path), capture_output=True, timeout=120,
    )
    assert done.returncode == 0, (done.stdout + done.stderr).decode("utf-8", "replace")
    admin = tmp_path / "admin" / "install.py"
    assert admin.read_bytes() == single.read_bytes()
    assert sorted(path.name for path in admin.parent.iterdir()) == ["install.py"], "不留临时文件"

    guard = run(admin, "--boot-guard", *layout, cwd=tmp_path)
    assert guard.returncode == 0 and b"Traceback" not in guard.stderr
    assert guard.stderr == b"", guard.stderr.decode("utf-8", "replace")


def test_单文件安装器不把别处的文件当成仓库里的默认密钥(single: Path, tmp_path: Path) -> None:
    code = (
        "import sys; sys.path.insert(0, %r); from syncoj_install import constants as c; "
        "print(c.REPO_ROOT.exists(), c.DEFAULT_BOOTSTRAP_KEY_FILE.exists())" % str(single)
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path), capture_output=True, timeout=60)
    assert done.stdout.split() == [b"False", b"False"], done.stderr.decode("utf-8", "replace")


def test_安装器自带的代码与_Agent_源文件逐字节一致() -> None:
    tool = Path(__file__).resolve().parents[1] / "tools" / "vendor_installer.py"
    done = subprocess.run([sys.executable, str(tool), "--check"], capture_output=True, timeout=60)
    assert done.returncode == 0, done.stdout.decode("utf-8", "replace")
