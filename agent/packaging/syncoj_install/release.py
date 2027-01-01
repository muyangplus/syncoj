"""把安装包放进 ``releases/<版本>/`` 并激活。"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Tuple

from .bundle import (
    _read_release_marker, _sha256_file, _sha256_tree, _write_release_marker, copy_directory,
    current_version, read_bundle_version, safe_extract,
)
from .constants import CURRENT_LINK, EXPECTED_TOP_LEVEL, LAUNCHER_NAME, LEGACY_SERVICE_NAME, RELEASES_DIR, SERVICE_NAME
from .report import InstallError
from .system import _which, move_link, run


class ReleaseSteps:
    def _staging_dir(self) -> Path:
        """解包/拷贝用的临时版本目录。

        与 ``releases/<版本>/`` **同层**（同一个文件系统），这样后面换目录才能用
        一次 rename 原子完成；名字带 pid，两个安装器同时跑也不会互相踩。
        """
        return self.prefix / RELEASES_DIR / (".staging-" + str(os.getpid()))

    def _plan_release(self, version: str, fingerprint: str) -> None:
        """预览（--dry-run）时说清"会跳过还是覆盖"，只读不写。"""
        release_dir = self.prefix / RELEASES_DIR / version
        if not release_dir.is_dir():
            self.report.plan("安装版本 %s 到 %s" % (version, release_dir))
            return
        marker = _read_release_marker(release_dir)
        if marker and marker == fingerprint:
            self.report.skip("版本 %s 已是最新（内容指纹一致），跳过" % version)
            return
        self.report.plan(
            "覆盖安装版本 %s（%s）"
            % (version, "内容指纹变了" if marker else "没有指纹记录，按历史安装处理")
        )

    def install_release(self, source: Path) -> str:
        """把 Agent 代码放进 ``releases/<版本>/``，返回版本号。

        **幂等靠内容指纹，不靠"版本目录在不在"。** 同名版本号重新构建的包，如果
        只因为 ``releases/<版本>/`` 就跳过，装过的机器永远拿不到新内容 —— 现场
        踩过：用户勾了"附带密钥"重新构建、铺开同一个版本号，装过的机器上那份
        密钥/代码都进不去。

        规则（指纹记在版本目录内的 ``.syncoj-bundle-sha256``）：

        * 这一份来源的指纹与记录相同 → 跳过复用（重复执行不产生实际变化）；
        * 指纹不同，或者老目录里**没有**记录（历史安装，来源未知）→ **覆盖安装**；
        * 覆盖是"安全替换"：先解到 ``.staging-<pid>`` 并校验，再把老目录 rename
          成 ``.old-<pid>``、staging rename 上去，成功后才删老目录；被换的正是
          当前激活版本时先停服务（后面"启动服务"那一步会再拉起来）。

        ``--from-dir`` 没有 tar 包，指纹按目录里会装上去的文件算（:func:`_sha256_tree`）。
        """
        self.report.section("安装 Agent")
        bundle = Path(source)

        if self.options.from_dir:
            version = read_bundle_version(bundle)
            fingerprint = _sha256_tree(bundle)
            if self.report.dry_run:
                self._plan_release(version, fingerprint)
                return version
            staging = self._staging_dir()
            shutil.rmtree(str(staging), ignore_errors=True)
            try:
                copy_directory(bundle, staging)
                return self._finish_release(staging, version, fingerprint)
            finally:
                # 覆盖那条路已把 staging rename 走（这里是无害的空操作）；
                # "跳过"与异常路径都靠它清掉 .staging-*，别留在 releases/ 里。
                shutil.rmtree(str(staging), ignore_errors=True)

        if self.report.dry_run:
            if self.inspected is None:
                # 在线来源预览时不下载，版本号无从得知
                self.report.plan("校验并解压 %s" % bundle)
                self.report.plan("安装到 %s/<版本>/" % (self.prefix / RELEASES_DIR))
                return "0.0.0"
            version, fingerprint = self.inspected
            self._plan_release(version, fingerprint)
            return version

        staging = self._staging_dir()
        shutil.rmtree(str(staging), ignore_errors=True)
        try:
            version, fingerprint = self._unpack(bundle, staging)
            return self._finish_release(staging, version, fingerprint)
        finally:
            # 解包失败 / 跳过 / 覆盖成功后，staging 都不该留下
            shutil.rmtree(str(staging), ignore_errors=True)

    def inspect_source(self, source: Path) -> None:
        """把安装包完整验一遍，**机器上什么都不改**：校验和、归档本身、该有的文件、版本号。

        排在建账号、建目录之前：包坏了、拿错了包，就停在这里，不留下装了一半的机器。
        """
        self.report.section("检查安装包")
        path = Path(source)
        if self.options.from_dir:
            self.inspected = (read_bundle_version(path), _sha256_tree(path))
        elif path.is_file():
            self._verify_checksum(path)
            self.inspected = self._unpack(path, self._scratch_dir() / "unpacked")
        else:  # 在线来源的预览：没有真的下载
            return
        self.report.skip("安装包可用：Agent %s" % self.inspected[0])

    @staticmethod
    def _unpack(bundle: Path, dest: Path) -> "Tuple[str, str]":
        """解包到 ``dest`` 并确认它装得上，返回 ``(版本号, 内容指纹)``。"""
        tops = safe_extract(bundle, dest)
        if EXPECTED_TOP_LEVEL not in tops:
            raise InstallError(
                "安装包顶层缺少 %s/（实际顶层: %s）"
                % (EXPECTED_TOP_LEVEL, ", ".join(tops) or "空")
            )
        if LAUNCHER_NAME not in tops:
            raise InstallError(
                "安装包顶层缺少启动器 %s。没有它 Agent 在目标机上起不来 —— "
                "syncoj_agent/main.py 使用包内相对导入，无法当脚本直接执行。"
                % LAUNCHER_NAME
            )
        return read_bundle_version(dest), _sha256_file(bundle)

    def _finish_release(self, staging: Path, version: str, fingerprint: str) -> str:
        """``staging`` 里已经装好这一份内容；决定"跳过复用"还是"原子替换"。"""
        release_dir = self.prefix / RELEASES_DIR / version
        marker = _read_release_marker(release_dir)
        if release_dir.is_dir() and marker and marker == fingerprint:
            self.report.skip("版本 %s 已是最新（内容指纹一致），跳过" % version)
            return version

        self._service_stale = True
        # 指纹写进 staging：替换完成后它就是"这一份内容"的凭据
        _write_release_marker(staging, fingerprint)

        if release_dir.is_dir():
            self._replace_release_dir(staging, release_dir)
            self.report.action(
                "已覆盖安装版本 %s（内容指纹 %s）" % (version, fingerprint[:12])
            )
            return version

        release_dir.parent.mkdir(parents=True, exist_ok=True)
        os.replace(str(staging), str(release_dir))
        self.report.action("已安装版本 %s" % version)
        return version

    def _replace_release_dir(self, staging: Path, release_dir: Path) -> None:
        """把 ``staging`` 原子换到 ``release_dir``。

        老目录先 rename 成 ``.old-<pid>``（同在 releases/ 下，rename 是原子的），
        再把 staging rename 成版本目录，成功后才删老目录；第二步失败就把老目录
        搬回去。被换的正是当前激活版本时**先停服务** —— 否则进程可能运行在半新
        半旧的目录上（后面"启动服务"那步会再把它拉起来）。

        任何路径都不把 ``.old-*`` 留在 releases/ 里（除非连回滚都失败，那时大声
        报警并指出老目录在哪）。
        """
        parent = release_dir.parent
        parent.mkdir(parents=True, exist_ok=True)
        old = parent / (".old-" + str(os.getpid()))
        # 上一次崩在中间留下的 .old-* 先清掉：rename 到已存在的非空目录会失败
        shutil.rmtree(str(old), ignore_errors=True)

        if current_version(self.prefix) == release_dir.name:
            self._stop_service_for_replace()

        os.replace(str(release_dir), str(old))
        swapped = False
        try:
            os.replace(str(staging), str(release_dir))
            swapped = True
        finally:
            if swapped:
                shutil.rmtree(str(old), ignore_errors=True)
            else:
                # 回滚：把老目录搬回原位，别让机器连 current 都指不到
                try:
                    os.replace(str(old), str(release_dir))
                except OSError as exc:  # pragma: no cover - 罕见
                    self.report.warn(
                        "覆盖失败且回滚也失败：老版本在 %s，请手工恢复（%s）" % (old, exc)
                    )

    def _stop_service_for_replace(self) -> None:
        """替换当前激活版本之前停一次服务。

        不停的话，进程可能运行在"一半旧一半新"的目录上（目录被逐个替换），而
        崩溃之后 systemd（``Restart=on-failure``）还会立刻把它拉起来。换完由 ``run()`` 里
        "启动服务"那一步照常拉起。
        """
        self.report.note("被替换的是当前激活版本，先停服务再换目录")
        if not _which("systemctl"):
            self.report.warn(
                "找不到 systemctl，无法停服务；替换期间 Agent 可能读到半新半旧的目录"
            )
            return
        name = SERVICE_NAME
        # 服务还叫旧名字的机器：停的是旧的那个，新单元后面才写
        if not self.unit_path.is_file() and (self.unit_path.parent / (LEGACY_SERVICE_NAME + ".service")).is_file():
            name = LEGACY_SERVICE_NAME
        result = run(["systemctl", "stop", name], check=False)
        if result == 0:
            self.report.action("已停止 %s（换完由后面那一步重新拉起）" % name)
        else:
            self.report.warn(
                "systemctl stop %s 失败（退出码 %s），继续替换"
                % (name, result)
            )

    def _verify_checksum(self, bundle: Path) -> None:
        if self.ledger_sha256:
            # 包是从服务端台账下来的，而 `download_from_server` 已经拿台账里的
            # sha256 逐字节对过了（也对过教师手抄的 --sha256）。这里**什么都不用
            # 再说一遍**：以前会落进下面那条"未提供 --sha256，跳过完整性校验"，
            # 而现场紧邻着"sha256 校验通过"——教师看到的结论是"这次装机没校验"，
            # 于是每次都要手抄一份校验和。`--sha256` 真正的用武之地是**离线包**
            # （没有台账可比的时候）。
            self.report.skip("完整性已对照服务端台账校验过（sha256 %s）" % self.ledger_sha256[:16])
            return

        expected = (self.options.sha256 or "").strip().lower()
        if not expected:
            self.report.warn(
                "未提供 --sha256，跳过安装包完整性校验（建议从服务端界面抄一份校验和）"
            )
            return
        if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
            raise InstallError("--sha256 格式不合法")

        digest = hashlib.sha256()
        with open(str(bundle), "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        actual = digest.hexdigest()
        if actual != expected:
            raise InstallError(
                "安装包 sha256 不符：期望 %s，实际 %s" % (expected[:12], actual[:12])
            )
        self.report.skip("安装包校验和匹配")

    def activate(self, version: str) -> None:
        self.report.section("激活版本")
        active = current_version(self.prefix)
        if active == version:
            self.report.skip("版本 %s 已是当前激活版本" % version)
            return

        target = self.prefix / RELEASES_DIR / version
        if not self.report.dry_run and not target.is_dir():
            raise InstallError("版本目录不存在: %s" % target)

        if self.report.dry_run:
            self.report.plan("把 %s/%s 指向 %s" % (self.prefix, CURRENT_LINK, target))
            return

        link = self.prefix / CURRENT_LINK
        tmp_link = self.prefix / (CURRENT_LINK + ".tmp")
        try:
            if tmp_link.is_symlink() or tmp_link.exists():
                tmp_link.unlink()
            os.symlink(str(target), str(tmp_link))
            move_link(tmp_link, link)
        except OSError as exc:
            raise InstallError(
                "创建符号链接失败: %s。"
                "Windows 上需开发者模式；Linux 上请检查目录权限。" % exc
            )
        self._service_stale = True
        self.report.action("已激活版本 %s（原版本 %s）" % (version, active or "无"))
