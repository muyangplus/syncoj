#!/usr/bin/env python3
"""发布：版本号对账与发布产物构建。CI 的 release 工作流（打 ``v*`` 标签触发）调用它。

    python scripts/release.py versions                 # 四处版本号是否一致（check.py 也跑）
    python scripts/release.py versions --tag v0.2.0    # 外加：标签是否就是 v<版本号>
    python scripts/release.py notes --tag v0.2.0       # CHANGELOG.md 里这一版的更新内容
    python scripts/release.py build --out dist         # 产物（需要先 npm run build 出 web/dist）
    python scripts/release.py sign --out dist --tag v0.2.0   # 给服务端自更新用的签名清单
    python scripts/release.py genkey                   # 生成上面用的签名密钥（一次性）

产物（都在 ``--out`` 下，外加一份 ``SHA256SUMS``）：

``algogauge-<版本>.tar.gz``
    服务端部署包：``git archive HEAD`` 的全部受版本管理的文件 + 预构建的 ``web/dist``。
    解开后 ``pip install ./server`` 即可；服务端按仓库布局找到 ``web/dist`` 与 ``agent/``
    （「发布当前版本」从 ``agent/`` 源码打 Agent 包），所以发的是整棵树而不是一个 wheel。
``syncoj-<版本>.tar.gz``
    与上一个内容相同，只给 0.14.0 及以前的自更新用：它们只认这个文件名
``algogauge-agent-<版本>.tar.gz``
    Agent 离线安装包（``build_bundle.py``，可复现）。**不带发布公钥、不带服务端地址**：
    信任锚是每台服务端自己的发布私钥，CI 没有也不该有。镜像预装时配合
    ``install.py --bundle … --public-key …``；平时走服务端「发布当前版本」更省事。
``install.py`` / ``bootstrap.sh`` / ``bootstrap.ps1``
    独立安装器与在线自举脚本，与包里的是同一份。

``release.signed.json``（``sign`` 生成，不在 ``SHA256SUMS`` 里）
    服务端自更新认的签名清单：版本号、部署包 sha256、最近各版的更新内容。私钥在仓库的
    Actions secret ``ALGOGAUGE_UPDATE_SIGNING_KEY``，公钥在 ``server/syncoj_server/release_keys.json``。
    它与 Agent 的发布签名是两回事：那把私钥每台服务端各有一把。

版本号的唯一来源是代码本身：``server/pyproject.toml``、``server/syncoj_server/__init__.py``、
``agent/syncoj_agent/__init__.py``、``web/package.json`` 四处必须相同，标签必须是 ``v<版本号>``。
更新内容写在 ``CHANGELOG.md``：给了标签时要求那里有这一版的一节，它就是 Release 的说明。
发布前先改这四处与更新日志、提交，再打标签 —— 标签对不上时工作流直接失败，不会发出去一个
"自称 0.2.0 实际是 0.1.0"的包。

本文件只用标准库，并且要能在 Python 3.8 上跑。
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import importlib.util
import io
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]

#: 版本号写在哪儿、怎么读出来。按行读，不 import（与服务端读 Agent 版本同一个理由）。
VERSION_SOURCES = {
    "server/pyproject.toml": r'^version\s*=\s*"([^"]+)"',
    "server/syncoj_server/__init__.py": r'^__version__\s*=\s*"([^"]+)"',
    "agent/syncoj_agent/__init__.py": r'^__version__\s*=\s*"([^"]+)"',
}

#: 与服务端 ``validate_release_version`` 同一口径的子集：数字段 + 可选的测试版后缀
#: （``0.7.0-beta1``）。后缀里不能有点：Agent 比版本号时会把它当成又一段数字。
VERSION_PATTERN = re.compile(r"^[0-9]+(\.[0-9]+){1,3}(-(alpha|beta|rc)[0-9]+)?$")

RELEASE_KEYS = REPO_ROOT / "server" / "syncoj_server" / "release_keys.json"
SIGNING_SECRET = "ALGOGAUGE_UPDATE_SIGNING_KEY"
#: 与 ``services/self_update.py`` 的 ``MANIFEST_NAME`` / ``MANIFEST_TAG`` 一致
MANIFEST_NAME = "release.signed.json"
FORMER_NAME = "syncoj"
MANIFEST_TAG = b"syncoj-server-release-v1\n"
#: 清单里带最近这么多版的更新内容，隔几版再升级也看得全
MANIFEST_CHANGELOG = 30


class ReleaseError(Exception):
    pass


def read_versions(root: Path = REPO_ROOT) -> Dict[str, Optional[str]]:
    found: Dict[str, Optional[str]] = {}
    for rel, pattern in VERSION_SOURCES.items():
        text = (root / rel).read_text(encoding="utf-8")
        match = re.search(pattern, text, re.MULTILINE)
        found[rel] = match.group(1) if match else None
    package = json.loads((root / "web" / "package.json").read_text(encoding="utf-8"))
    found["web/package.json"] = package.get("version")
    return found


def check_versions(tag: Optional[str] = None, root: Path = REPO_ROOT) -> str:
    """四处版本号一致且合法时返回它；``tag`` 给了还要求它是 ``v<版本号>``。"""
    found = read_versions(root)
    missing = [rel for rel, value in found.items() if not value]
    if missing:
        raise ReleaseError("读不到版本号：%s" % ", ".join(missing))
    distinct = sorted(set(found.values()))  # type: ignore[arg-type]
    if len(distinct) != 1:
        raise ReleaseError(
            "版本号不一致：\n" + "\n".join("  %-36s %s" % (rel, value) for rel, value in found.items())
        )
    version = distinct[0]
    if not VERSION_PATTERN.match(version):
        raise ReleaseError("版本号 %r 不合法（形如 0.2.0、0.2.0rc1）" % version)
    if tag is not None and tag != "v" + version:
        raise ReleaseError("标签 %s 与代码里的版本号 %s 对不上（应为 v%s）" % (tag, version, version))
    if tag is not None:
        changelog_section(version, root)
    return version


def changelog_section(version: str, root: Path = REPO_ROOT) -> str:
    """``CHANGELOG.md`` 里 ``## <版本>（<日期>）`` 那一节的正文；没有或是空的就报错。"""
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    match = re.search(
        r"(?ms)^## %s（\d{4}-\d{2}-\d{2}）[ \t]*\n(.*?)(?=^## |\Z)" % re.escape(version), text
    )
    body = match.group(1).strip() if match else ""
    if not body:
        raise ReleaseError("CHANGELOG.md 里没有「## %s（日期）」这一节：把「未发布」改成它" % version)
    return body


def is_prerelease(version: str) -> bool:
    return bool(re.search(r"[a-z]", version))


# --------------------------------------------------------------------------- #
# 构建
# --------------------------------------------------------------------------- #


def _git(*args: str) -> bytes:
    return subprocess.run(
        ["git"] + list(args), cwd=str(REPO_ROOT), check=True, stdout=subprocess.PIPE
    ).stdout


def _commit_time() -> int:
    """产物里所有文件的 mtime 都取 HEAD 的提交时间：同一个提交打出来逐字节相同。"""
    return int(_git("log", "-1", "--format=%ct").decode().strip())


def build_server_tarball(version: str, out: Path, name: str = "algogauge") -> Path:
    dist = REPO_ROOT / "web" / "dist"
    if not (dist / "index.html").is_file():
        raise ReleaseError("web/dist 不存在：先 (cd web && npm ci && npm run build)")
    prefix = "%s-%s/" % (name, version)
    mtime = _commit_time()
    archive = tarfile.open(fileobj=io.BytesIO(_git("archive", "--format=tar", "HEAD")), mode="r:")
    target = out / ("%s-%s.tar.gz" % (name, version))
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for member in archive.getmembers():
            if member.name == "pax_global_header":
                continue
            data = archive.extractfile(member) if member.isfile() else None
            member.name = prefix + member.name
            _normalize(member, mtime)
            tar.addfile(member, data)
        for path in sorted(dist.rglob("*")):
            if not path.is_file():
                continue
            info = tarfile.TarInfo(prefix + "web/dist/" + path.relative_to(dist).as_posix())
            info.size = path.stat().st_size
            info.mode = 0o644
            _normalize(info, mtime)
            with path.open("rb") as handle:
                tar.addfile(info, handle)
    with target.open("wb") as handle:
        # gzip 头里不写文件名、mtime 固定：可复现
        with gzip.GzipFile(filename="", mode="wb", fileobj=handle, mtime=mtime) as gz:
            gz.write(raw.getvalue())
    return target


def _normalize(member: tarfile.TarInfo, mtime: int) -> None:
    member.mtime = mtime
    member.uid = member.gid = 0
    member.uname = member.gname = ""


def build_agent_bundle(version: str, out: Path) -> Path:
    target = out / ("algogauge-agent-%s.tar.gz" % version)
    subprocess.run(
        [sys.executable, str(REPO_ROOT / "agent/packaging/build_bundle.py"), "--out", str(target),
         "--no-public-key"],
        cwd=str(REPO_ROOT), check=True,
    )
    return target


def build(out: Path, tag: Optional[str] = None) -> List[Path]:
    version = check_versions(tag)
    out.mkdir(parents=True, exist_ok=True)
    artifacts = [
        build_server_tarball(version, out),
        # 内容相同、只有名字不同：0.14.0 及以前的自更新只认这个文件名和包内目录名（ADR-0025）
        build_server_tarball(version, out, FORMER_NAME),
        build_agent_bundle(version, out),
    ]
    packaging = REPO_ROOT / "agent" / "packaging"
    installer = out / "install.py"
    installer.write_bytes(runpy.run_path(str(packaging / "syncoj_install" / "pack.py"))["single_file_bytes"]())
    bootstrap = out / "bootstrap.sh"
    shutil.copyfile(str(packaging / "bootstrap.sh"), str(bootstrap))
    bootstrap_ps1 = out / "bootstrap.ps1"
    shutil.copyfile(str(packaging / "bootstrap.ps1"), str(bootstrap_ps1))
    artifacts += [installer, bootstrap, bootstrap_ps1]
    lines = []
    for path in artifacts:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append("%s  %s\n" % (digest, path.name))
    sums = out / "SHA256SUMS"
    sums.write_text("".join(lines), encoding="utf-8")
    artifacts.append(sums)
    return artifacts


# --------------------------------------------------------------------------- #
# 签名清单
# --------------------------------------------------------------------------- #


def _signing():
    """服务端的 ``signing.py``：只用标准库，单独载入就不必先装服务端依赖。"""
    path = REPO_ROOT / "server" / "syncoj_server" / "services" / "signing.py"
    spec = importlib.util.spec_from_file_location("_syncoj_signing", str(path))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def changelog_entries() -> List[Dict[str, Optional[str]]]:
    text = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    pieces = re.split(r"(?m)^## ([0-9]\S*?)（(\d{4}-\d{2}-\d{2})）[ \t]*$", text)
    return [
        {"version": version, "notes": body.strip(), "published_at": date}
        for version, date, body in zip(pieces[1::3], pieces[2::3], pieces[3::3])
    ][:MANIFEST_CHANGELOG]


def signed_manifest(
    package: Path, version: str, pem: str, keys: List[Dict[str, str]], former: Optional[Path] = None
) -> bytes:
    """``sha256`` 记旧名的包（0.14.0 及以前只看它），``packages`` 记新名的。"""
    signing = _signing()
    with tempfile.TemporaryDirectory() as where:
        path = Path(where) / "key.pem"
        path.touch(mode=0o600)
        path.write_text(pem.strip() + "\n", encoding="utf-8")
        try:
            key = signing.load_signing_key(path)
        except (signing.DerError, ValueError):
            raise ReleaseError("%s 不是能用的 RSA 私钥（要整个 PEM 文件的内容）" % SIGNING_SECRET)
    if key.public_key_dict() not in keys:
        raise ReleaseError("签名私钥（key_id %s）的公钥不在 %s 里，服务端会拒绝这个发布"
                           % (key.key_id, RELEASE_KEYS.relative_to(REPO_ROOT)))
    entries = changelog_entries()
    payload = json.dumps({
        "version": version,
        "sha256": hashlib.sha256((former or package).read_bytes()).hexdigest(),
        "packages": {package.name: hashlib.sha256(package.read_bytes()).hexdigest()},
        "published_at": next((e["published_at"] for e in entries if e["version"] == version), None),
        "changelog": entries,
    }, ensure_ascii=False, sort_keys=True)
    signature = key.sign(MANIFEST_TAG + payload.encode("utf-8"))
    return (json.dumps({
        "key_id": key.key_id, "payload": payload, "signature": signing.b64url_encode(signature),
    }, ensure_ascii=False) + "\n").encode("utf-8")


def sign(out: Path, tag: Optional[str] = None) -> Optional[Path]:
    """写签名清单。仓库里还没有公钥、也没给私钥时跳过（服务端此时也不要求签名）。"""
    version = check_versions(tag)
    keys = json.loads(RELEASE_KEYS.read_text(encoding="utf-8"))
    pem = os.environ.get(SIGNING_SECRET, "")
    if not pem.strip():
        if not keys:
            return None
        raise ReleaseError("没有 %s：服务端只认签过名的发布，不签就没人能更新到这一版" % SIGNING_SECRET)
    target = out / MANIFEST_NAME
    target.write_bytes(signed_manifest(
        out / ("algogauge-%s.tar.gz" % version), version, pem, keys, former=out / ("%s-%s.tar.gz" % (FORMER_NAME, version))))
    return target


def genkey(out: Path) -> None:
    """生成签名密钥：私钥写到仓库外的 ``out``，公钥追加进 ``release_keys.json``。"""
    if REPO_ROOT == out.parent or REPO_ROOT in out.parents:
        raise ReleaseError("私钥不能放在仓库里：%s" % out)
    signing = _signing()
    try:
        key = signing.generate_keypair(out, bits=3072)
    except (OSError, RuntimeError) as exc:
        raise ReleaseError(str(exc))
    keys = json.loads(RELEASE_KEYS.read_text(encoding="utf-8")) + [key.public_key_dict()]
    RELEASE_KEYS.write_bytes((json.dumps(keys, indent=2) + "\n").encode("utf-8"))
    print("私钥：%s（不要发给任何人，也不要提交）" % out)
    print("公钥已写进 %s，提交它" % RELEASE_KEYS.relative_to(REPO_ROOT))
    print("把私钥存成仓库的 Actions secret，名字是 %s：" % SIGNING_SECRET)
    print("    gh secret set %s < %s" % (SIGNING_SECRET, out))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="算衡发布：版本号对账与产物构建")
    sub = parser.add_subparsers(dest="command", required=True)
    p_versions = sub.add_parser("versions", help="四处版本号是否一致")
    p_versions.add_argument("--tag", default=None, help="要发布的标签（如 v0.2.0）")
    p_versions.add_argument("--github-output", default=None,
                            help="把 version / prerelease 写进这个文件（GITHUB_OUTPUT）")
    p_notes = sub.add_parser("notes", help="打印这一版的更新内容")
    p_notes.add_argument("--tag", required=True)
    p_build = sub.add_parser("build", help="构建发布产物")
    p_build.add_argument("--out", default="dist")
    p_build.add_argument("--tag", default=None)
    p_sign = sub.add_parser("sign", help="生成签名清单（私钥取自环境变量 %s）" % SIGNING_SECRET)
    p_sign.add_argument("--out", default="dist")
    p_sign.add_argument("--tag", default=None)
    p_genkey = sub.add_parser("genkey", help="生成服务端更新的签名密钥（一次性）")
    p_genkey.add_argument("--out", default="~/syncoj-update-signing-key.pem", help="私钥写到哪，必须在仓库外")
    args = parser.parse_args(argv)

    try:
        if args.command == "versions":
            version = check_versions(args.tag)
            print("版本号一致：%s" % version)
            if args.github_output:
                with open(args.github_output, "a", encoding="utf-8") as handle:
                    handle.write("version=%s\nprerelease=%s\n"
                                 % (version, "true" if is_prerelease(version) else "false"))
            return 0
        if args.command == "notes":
            print(changelog_section(check_versions(args.tag)))
            return 0
        if args.command == "sign":
            signed = sign(Path(args.out).resolve(), args.tag)
            print("  %s" % signed if signed else "跳过签名：release_keys.json 里还没有公钥")
            return 0
        if args.command == "genkey":
            genkey(Path(args.out).expanduser().resolve())
            return 0
        for path in build(Path(args.out).resolve(), args.tag):
            print("  %s（%d 字节）" % (path.relative_to(REPO_ROOT) if REPO_ROOT in path.parents else path,
                                     path.stat().st_size))
        return 0
    except ReleaseError as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
