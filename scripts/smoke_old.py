"""冒烟脚本共用：取一个旧版本的真代码，打出它当时的安装包（测“旧机器重跑安装命令搬目录”，ADR-0027）。"""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
import tarfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(REPO_ROOT)] + list(args), stdout=subprocess.PIPE, check=True).stdout


def old_source(work: Path, version: str) -> Path:
    """标签 ``v<version>`` 里的 agent/ 与 server/，解到 ``work/old-<version>``。CI 是浅克隆，没有标签就现取。"""
    target = work / ("old-" + version)
    if target.is_dir():
        return target
    tag = "refs/tags/v" + version
    if subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "-q", "--verify", tag],
                      stdout=subprocess.DEVNULL).returncode != 0:
        _git("fetch", "-q", "--depth", "1", "origin", "%s:%s" % (tag, tag))
    with tarfile.open(fileobj=io.BytesIO(_git("archive", tag, "agent", "server"))) as archive:
        archive.extractall(str(target))  # noqa: S202 —— 自己仓库的标签
    return target


def old_bundle(work: Path, version: str, server_url: str, key_dir: Path) -> Path:
    source = old_source(work, version)
    bundle = work / ("agent-old-%s.tar.gz" % version)
    subprocess.run([sys.executable, str(source / "agent/packaging/build_bundle.py"), "--out", str(bundle),
                    "--server-url", server_url, "--public-key", str(key_dir / "release-key.pub.json")],
                   check=True, stdout=subprocess.DEVNULL)
    return bundle


def single_installer(agent: Path, target: Path) -> Path:
    """把 ``agent/packaging/syncoj_install/`` 打成服务端发的那种单文件 install.py。"""
    spec = importlib.util.spec_from_file_location("pack_" + target.stem.replace("-", "_").replace(".", "_"),
                                                  str(agent / "packaging" / "syncoj_install" / "pack.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    target.write_bytes(module.single_file_bytes())
    return target
