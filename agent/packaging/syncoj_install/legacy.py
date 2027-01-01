"""把 0.17.0 之前的配置目录 ``/etc/syncoj`` 搬到 ``/etc/algogauge``（ADR-0026）。

只有重跑安装命令（root）才搬：自更新只换程序，单元里写的还是旧目录，照旧读。
先复制、全部单元都指向新目录之后才删旧的，中途失败时旧目录原样还在、旧服务照跑。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import List, Optional

from .constants import (
    BOOTSTRAP_KEY_FILENAME, CONFIG_FILENAME, DEFAULT_CONFIG_DIR, LEGACY_CONFIG_DIR,
    MACHINE_UUID_FILENAME, PUBLIC_KEY_FILENAME, REPLACED_KEY_PREFIX, SERVICE_NAME,
)
from .report import InstallError
from .system import _posix, _which, run

#: 服务端的发布私钥。它在，说明这个目录也给服务端用着：旁边的公钥是服务端的，不能删
RELEASE_PRIVATE_KEY_FILENAME = "release-key.pem"


class LegacyConfigSteps:
    def legacy_config_dir(self) -> Optional[Path]:
        """还没搬完的旧配置目录；没有，或者 ``--config-dir`` 指到了别处，就是 ``None``。"""
        if LEGACY_CONFIG_DIR is None or self.config_dir != DEFAULT_CONFIG_DIR:
            return None
        # 只有公钥不算：服务端的公钥也可能放在这里，那不是装过 Agent
        found = {path.name for path in self._managed_files(LEGACY_CONFIG_DIR)}
        return LEGACY_CONFIG_DIR if found - {PUBLIC_KEY_FILENAME} else None

    @staticmethod
    def _managed_files(folder: Path) -> List[Path]:
        """目录里由安装器写的文件。别的（自己放的 CA 证书、服务端私钥）不归我们管。"""
        names = (CONFIG_FILENAME, BOOTSTRAP_KEY_FILENAME, PUBLIC_KEY_FILENAME, MACHINE_UUID_FILENAME)
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            return []
        return [
            path for path in entries
            if path.is_file() and (path.name in names or path.name.startswith(REPLACED_KEY_PREFIX))
        ]

    def migrate_config_dir(self) -> None:
        """旧目录里的文件复制到新目录，``agent.ini`` 里指向它们的路径一起改。"""
        old = self.legacy_config_dir()
        if old is None:
            return
        self.report.section("配置目录改名")
        files = self._managed_files(old)
        # 上次搬到一半时新目录里已有的以新的为准
        missing = [path for path in files if not (self.config_dir / path.name).exists()]
        if not missing:
            self.report.skip("%s 已经搬到 %s" % (old, self.config_dir))
            return
        if self.report.dry_run:
            self.report.plan("把 %s 里的 %s 搬到 %s" % (
                old, "、".join(path.name for path in missing), self.config_dir))
            self.report.note("下面的计划按还没搬列出，可能会说缺密钥或要新建配置；真装时沿用旧的")
            return
        try:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(str(self.config_dir), 0o755)
            # agent.ini 最后放：它一出现就表示别的都到齐了
            for path in sorted(missing, key=lambda item: item.name == CONFIG_FILENAME):
                self._copy_private(path, self.config_dir / path.name, files)
        except OSError as exc:
            raise InstallError("把配置从 %s 搬到 %s 失败：%s" % (old, self.config_dir, exc))
        self._service_stale = True
        self.report.action("已把配置从 %s 搬到 %s" % (old, self.config_dir))

    def _copy_private(self, source: Path, target: Path, files: List[Path]) -> None:
        """复制一个文件，属主与权限照旧；全程不出现权限比原来宽的时刻。"""
        data = source.read_bytes()
        if source.name == CONFIG_FILENAME:
            data = self._repoint(data, files)
        info = source.stat()
        temporary = target.with_name(target.name + ".tmp")
        if temporary.exists():
            temporary.unlink()
        handle = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        try:
            os.chown(str(temporary), info.st_uid, info.st_gid)
        except OSError:
            if os.geteuid() == 0:
                raise
        shutil.copymode(str(source), str(temporary))
        os.replace(str(temporary), str(target))

    def _repoint(self, data: bytes, files: List[Path]) -> bytes:
        for path in files:
            data = data.replace(_posix(path).encode("utf-8"),
                                _posix(self.config_dir / path.name).encode("utf-8"))
        return data

    def retire_legacy_config_dir(self) -> None:
        """删掉旧目录里已经搬走的文件。放在全部单元写好、旧单元停掉之后。"""
        old = self.legacy_config_dir()
        if old is None or self.report.dry_run:
            return
        files = self._managed_files(old)
        if self.options.skip_service:
            self.report.note("单元由你自己管（--skip-service），没有删 %s；把单元里的路径改成 %s 后再删"
                             % (old, self.config_dir))
            return
        self._repoint_dropins(files)
        # 命令行里点名的文件还要接着用；服务端也用这个目录时，公钥是它的
        named = {str(value) for value in (self.options.public_key, self.options.ca_file) if value}
        shared = (old / RELEASE_PRIVATE_KEY_FILENAME).exists()
        for path in files:
            if str(path) in named or (shared and path.name == PUBLIC_KEY_FILENAME):
                continue
            if not (self.config_dir / path.name).is_file():
                continue
            try:
                path.unlink()
            except OSError as exc:
                self.report.warn("删除 %s 失败：%s" % (path, exc))
        try:
            rest = sorted(path.name for path in old.iterdir())
            if not rest:
                old.rmdir()
                self.report.action("已删除 %s" % old)
                return
        except OSError as exc:
            self.report.warn("删除 %s 失败：%s" % (old, exc))
            return
        self.report.note("%s 里还有不是安装器放的文件，原样留着：%s" % (old, "、".join(rest)))

    def _repoint_dropins(self, files: List[Path]) -> None:
        """现场用 systemctl edit 写的覆盖片段里指向旧目录的路径一起改。"""
        changed = False
        for dropin in sorted((self.unit_path.parent / (SERVICE_NAME + ".service.d")).glob("*.conf")):
            try:
                before = dropin.read_bytes()
                after = self._repoint(before, files)
                if after != before:
                    dropin.write_bytes(after)
                    changed = True
                    self.report.action("已更新 %s 里的配置路径" % dropin)
            except OSError as exc:
                self.report.warn("没能更新 %s：%s" % (dropin, exc))
        if changed and _which("systemctl"):
            run(["systemctl", "daemon-reload"], check=False)
