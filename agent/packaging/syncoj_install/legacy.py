"""把旧名字的目录搬到新名字（ADR-0026、ADR-0027）：配置、程序、状态、管理代码。

只有重跑安装命令（root / 管理员）才搬：自更新只换程序，单元里写的还是旧目录，照旧用。

顺序是**先复制、再切换、确认新目录里的 Agent 在跑、最后才删旧的**。切换之前记一份账
（``relocation.json``）并备份全部单元；中途失败当场按它退回去，断电则由开机时运行的恢复单元
退回去。任何时刻机器上都有一套完整、能开机自启的 Agent。
"""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import stat
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .constants import (
    ADMIN_PATH_UNIT_FILENAME, ADMIN_SCRIPT_NAME, ADMIN_UNIT_FILENAME, BOOTSTRAP_KEY_FILENAME,
    CONFIG_FILENAME, CURRENT_LINK, DEFAULT_ADMIN_DIR, DEFAULT_CONFIG_DIR, DEFAULT_PREFIX,
    DEFAULT_STATE_DIR, ENROLL_UNIT_FILENAME, HANDOFF_DIRNAME, INSTALL_LEDGER_PATH,
    LAUNCHER_NAME, LEGACY_ADMIN_DIR, LEGACY_AUTOSTART_FILENAME, LEGACY_CONFIG_DIR,
    LEGACY_PREFIX, LEGACY_SERVICE_NAME, LEGACY_STATE_DIR, LEGACY_UNIT_FILENAMES,
    MACHINE_UUID_FILENAME, PUBLIC_KEY_FILENAME, RELEASES_DIR, RELOCATE_UNIT_FILENAME,
    REPLACED_KEY_PREFIX, SERVICE_NAME, UNINSTALL_STATE_MARKERS, UNIT_FILENAME,
)
from .handoff import ROLLED_BACK_FILE
from .report import InstallError
from .system import _posix, _read_text_or_none, _service_active, _which, _write_text_file, run, unit_property

#: 服务端的发布私钥。它在，说明这个目录也给服务端用着：旁边的公钥是服务端的，不能删
RELEASE_PRIVATE_KEY_FILENAME = "release-key.pem"

JOURNAL_FILENAME = "relocation.json"
BACKUP_DIRNAME = "relocation"
#: 账上的两个阶段：还没确认（断了就退回旧目录）、已经确认（断了就接着删旧目录）
PHASE_MOVING = "moving"
PHASE_DONE = "done"
#: 新目录里的 Agent 要连续这么多秒没退出才算起来了（单元的 RestartSec 是 5）
HEALTHY_SECONDS = 10
HEALTHY_DEADLINE = 45
#: systemd 在管这台机器时才有这个目录
SYSTEMD_RUNTIME = "/run/systemd/system"
#: 复制状态之外再留这么多空间：新程序、备份与日志
SPARE_BYTES = 64 * 1024 * 1024
#: 最早几版安装器在配置旁边留的一份默认值，早就没人读了：不搬，跟旧目录一起删
OLD_DEFAULT_CONFIG = "agent.ini.syncoj-default"
#: 上次崩溃的记录不搬：新目录里出现它就说明新的起不来
NOT_COPIED = ("crash.log",)


class LegacyLayoutSteps:
    #: 这次要搬的：属性名 → 旧目录。空的就是不用搬
    relocating: "Dict[str, Path]" = {}

    # ---------------------------------------------------------------- #
    # 现状
    # ---------------------------------------------------------------- #

    def legacy_dirs(self) -> "Dict[str, Path]":
        """还留在机器上的旧目录；命令行把哪个指到了别处，哪个就不算。"""
        found = {}
        for name, default, old, markers in (
            ("prefix", DEFAULT_PREFIX, LEGACY_PREFIX, (RELEASES_DIR, CURRENT_LINK)),
            ("state_dir", DEFAULT_STATE_DIR, LEGACY_STATE_DIR, UNINSTALL_STATE_MARKERS + (HANDOFF_DIRNAME,)),
            ("admin_dir", DEFAULT_ADMIN_DIR, LEGACY_ADMIN_DIR, (ADMIN_SCRIPT_NAME,)),
        ):
            if getattr(self, name) == default and any(self._marker_present(old, item) for item in markers):
                found[name] = old
        config = self.legacy_config_dir()
        if config is not None:
            found["config_dir"] = config
        return found

    def legacy_config_dir(self) -> Optional[Path]:
        if self.config_dir != DEFAULT_CONFIG_DIR:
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

    def settle_layout(self) -> None:
        """定下这次装到哪：搬到新目录，还是（现在搬不得）继续用旧目录。"""
        self.relocating = {}
        found = self.legacy_dirs()
        if not found or getattr(self, "_handoff_in_progress", False):
            return
        self.report.section("目录改名")
        reason = self._why_stay(found)
        if reason:
            for name, old in found.items():
                setattr(self, name, old)
            self.config_path = self.config_dir / CONFIG_FILENAME
            self._use_legacy_runtime()
            self.report.warn("%s：这次仍装在旧目录 %s，以后再跑一次安装命令就会搬" % (
                reason, "、".join(str(path) for path in found.values())))
            return
        for name, old in found.items():
            self.report.plan("把 %s 搬到 %s" % (old, getattr(self, name)))
        if self.report.dry_run:
            self.report.note("下面的计划按还没搬列出，可能会说缺密钥或要新建配置；真装时沿用旧的")
            return
        self.relocating = found
        #: 搬之前不存在的目录：退回去时整个删掉
        self._created = [str(getattr(self, name)) for name in found if not _occupied(getattr(self, name))]

    def _why_stay(self, found: "Dict[str, Path]") -> str:
        if self.options.skip_service:
            return "单元由你自己管（--skip-service）"
        if self._contest_running(found):
            return "服务端有场次正在进行"
        state = found.get("state_dir")
        if state is None:
            return ""
        if self._has_state() and self._in_use(state):
            return "%s 已经有内容，分不清该用哪一份" % self.state_dir
        try:
            need = _tree_size(state) + SPARE_BYTES
            free = shutil.disk_usage(str(_existing_parent(self.state_dir))).free
        except OSError as exc:
            return "查不了磁盘空间（%s）" % exc
        if free < need:
            return "磁盘空间不够（要 %d MB，剩 %d MB）" % (need >> 20, free >> 20)
        return ""

    def _contest_running(self, found: "Dict[str, Path]") -> bool:
        """问服务端有没有场次在进行。问不到（离线装、旧服务端）当没有：人就在机器前。"""
        ledger = self.ledger
        if not isinstance(ledger, dict):
            url = self.options.server or self._configured_server(found.get("config_dir", self.config_dir))
            if not url:
                return False
            try:
                with urllib.request.urlopen(url.rstrip("/") + INSTALL_LEDGER_PATH, timeout=5) as response:  # noqa: S310
                    raw = response.read(1 << 20)
            except urllib.error.HTTPError as exc:  # 404：还没铺开版本，答复里照样带着
                raw = exc.read(1 << 20)
            except (OSError, ValueError):
                return False
            try:
                ledger = json.loads(raw.decode("utf-8"))
            except ValueError:
                return False
            if isinstance(ledger, dict) and isinstance(ledger.get("details"), dict):
                ledger = ledger["details"]
        return isinstance(ledger, dict) and ledger.get("contest_running") is True

    @staticmethod
    def _configured_server(folder: Path) -> str:
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read_string(_read_text_or_none(folder / CONFIG_FILENAME) or "")
        except configparser.Error:
            return ""
        return parser.get("server", "url", fallback="").strip()

    def _has_state(self) -> bool:
        return any(self._marker_present(self.state_dir, item) for item in UNINSTALL_STATE_MARKERS)

    def _in_use(self, folder: Path) -> bool:
        """现有的单元还指着这个目录。"""
        pattern = _path_pattern(folder)
        return any(pattern.search(data) for data in self._service_texts())

    # ---------------------------------------------------------------- #
    # 搬：记账、停旧的、复制
    # ---------------------------------------------------------------- #

    @property
    def _journal_path(self) -> Path:
        return self.admin_dir / JOURNAL_FILENAME

    def begin_relocation(self) -> None:
        if not self.relocating:
            return
        self.report.section("搬目录")
        backup = self.admin_dir / BACKUP_DIRNAME
        shutil.rmtree(str(backup), ignore_errors=True)
        self._install_admin_script()  # 恢复单元跑的就是它，先放好
        backup.mkdir()
        self._lock_down(backup)  # 里面可能有注册密钥
        files = []
        for index, path in enumerate(self._tracked_files()):
            saved = None
            if path.is_file():
                saved = str(backup / str(index))
                shutil.copy2(str(path), saved)
            files.append([str(path), saved])
        named = (self.options.public_key, self.options.ca_file)
        self._journal = {
            "phase": PHASE_MOVING,
            "dirs": {name: [str(old), str(getattr(self, name))] for name, old in self.relocating.items()},
            "created": self._created,
            "files": files,
            "keep": [str(value) for value in named if value],
            "services": self._service_snapshot(backup),
        }
        self._save_journal()
        self._arm_recovery()
        self._stop_for_move()
        old_state = self.relocating.get("state_dir")
        # 新目录里已经有了的话旧的是上次没删掉的（还在用旧的那种在 _why_stay 里拦下了）
        if old_state is not None and not self._has_state():
            self._copy_state(old_state)
        self._copy_config()
        self._move_home()
        old_prefix = self.relocating.get("prefix")
        if old_prefix is not None and (old_prefix / ROLLED_BACK_FILE).is_file():
            self.prefix.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(old_prefix / ROLLED_BACK_FILE), str(self.prefix / ROLLED_BACK_FILE))
        if hasattr(os, "sync"):
            os.sync()
        self._service_stale = True
        self.report.action("数据与配置已复制到新目录")

    def _save_journal(self) -> None:
        temporary = self._journal_path.with_name(JOURNAL_FILENAME + ".tmp")
        with open(str(temporary), "w", encoding="utf-8") as handle:
            json.dump(self._journal, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temporary), str(self._journal_path))

    def _copy_state(self, source: Path) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._lock_down(self.state_dir)
        try:
            skipped = self._copy_untrusted(source, self.state_dir)
        except OSError as exc:
            raise InstallError("复制 %s 失败：%s" % (source, exc))
        if skipped:
            self.report.warn("没有搬链接与特殊文件：%s" % "、".join(skipped[:5]))

    @staticmethod
    def _lock_down(folder: Path) -> None:
        os.chmod(str(folder), 0o700)  # 复制完由 _give_state_dir 交给运行账号

    @staticmethod
    def _copy_untrusted(source: Path, target: Path) -> List[str]:
        """以 root 复制运行账号可写的目录：从目录句柄往下走，不跟随链接，不碰硬链接与管道。"""
        skipped = []
        root = os.open(str(source), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for folder, dirs, files, here in os.fwalk(".", dir_fd=root, follow_symlinks=False, onerror=_raise):
                for name in dirs:
                    where = os.path.normpath(os.path.join(folder, name))
                    if stat.S_ISDIR(os.stat(name, dir_fd=here, follow_symlinks=False).st_mode):
                        (target / where).mkdir(mode=0o700, exist_ok=True)
                    else:
                        skipped.append(where)
                for name in files:
                    where = os.path.normpath(os.path.join(folder, name))
                    if where in NOT_COPIED:
                        continue
                    if not stat.S_ISREG(os.stat(name, dir_fd=here, follow_symlinks=False).st_mode):
                        skipped.append(where)
                        continue
                    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=here)
                    with os.fdopen(handle, "rb") as reader:
                        info = os.fstat(reader.fileno())
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                            skipped.append(where)
                            continue
                        with open(str(target / where), "wb") as writer:
                            os.chmod(str(target / where), stat.S_IMODE(info.st_mode) & 0o777)
                            shutil.copyfileobj(reader, writer)
                    os.utime(str(target / where), (info.st_atime, info.st_mtime))
        finally:
            os.close(root)
        return skipped

    def _copy_config(self) -> None:
        """配置目录里的文件复制到新目录，``agent.ini`` 里指向旧目录的路径一起改。"""
        old = self.relocating.get("config_dir")
        try:
            if old is None:
                text = _read_bytes(self.config_path)
                if text is not None and self._repoint(text, []) != text:
                    self._copy_private(self.config_path, self.config_path, [])
                return
            files = self._managed_files(old)
            self.config_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(str(self.config_dir), 0o755)
            # 新目录里已有的以新的为准；agent.ini 最后放，它一出现就表示别的都到齐了
            for path in sorted(files, key=lambda item: item.name == CONFIG_FILENAME):
                if not (self.config_dir / path.name).exists():
                    self._copy_private(path, self.config_dir / path.name, files)
        except OSError as exc:
            raise InstallError("把配置搬到 %s 失败：%s" % (self.config_dir, exc))

    def _copy_private(self, source: Path, target: Path, files: List[Path]) -> None:
        """复制一个文件，属主与权限照旧；全程不出现权限比原来宽的时刻。"""
        data = source.read_bytes()
        if source.name == CONFIG_FILENAME:
            data = self._repoint(data, files)
        info = source.stat()
        temporary = target.with_name(target.name + ".tmp")
        if temporary.exists():
            temporary.unlink()
        handle = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(handle, "wb") as stream:
            self._copy_access(source.name, temporary, info)
            stream.write(data)
        shutil.copymode(str(source), str(temporary))
        os.replace(str(temporary), str(target))

    @staticmethod
    def _copy_access(name: str, target: Path, info: os.stat_result) -> None:
        """属主照旧。``name`` 是文件本来的名字（Windows 上按它决定给谁读）。"""
        del name
        try:
            os.chown(str(target), info.st_uid, info.st_gid)
        except OSError:
            if os.geteuid() == 0:
                raise

    def _repoint(self, data: bytes, files: List[Path]) -> bytes:
        """把旧路径换成新的。配置目录只换搬走了的文件：别的还留在旧目录里。"""
        pairs = [(path, self.config_dir / path.name) for path in files]
        pairs += [(old, getattr(self, name)) for name, old in self.relocating.items() if name != "config_dir"]
        for old, new in pairs:
            replacement = _posix(new).encode("utf-8")
            data = _path_pattern(old).sub(lambda _match, value=replacement: value, data)
        return data

    def _move_home(self) -> None:
        """安装器建的运行账号，家目录就是状态目录：跟着换。"""
        old = self.relocating.get("state_dir")
        if old is None or os.name == "nt":
            return
        import pwd

        try:
            home = pwd.getpwnam(self.run_user).pw_dir
        except KeyError:
            return
        if Path(home) == old:
            self._journal["home"] = [self.run_user, home]
            self._save_journal()
            run(["usermod", "--home", str(self.state_dir), self.run_user], check=False)

    # ---------------------------------------------------------------- #
    # 确认、收尾、退回
    # ---------------------------------------------------------------- #

    def confirm_relocation(self) -> None:
        """新目录里的 Agent 真的在跑，才算搬完。"""
        if not self.relocating:
            return
        self.report.section("确认新目录")
        if not self._agent_healthy():
            raise InstallError("Agent 在新目录里没有稳定运行")
        self._journal["phase"] = PHASE_DONE
        self._save_journal()
        self.report.action("Agent 已经在新目录里运行")

    def finish_relocation(self) -> None:
        """删旧目录，清账。失败只警告：新的已经在跑了。"""
        if not self.relocating:
            return
        self._retire_legacy_dirs()
        self.relocating = {}

    def _retire_legacy_dirs(self) -> None:
        self.report.section("删除旧目录")
        dirs = self._journal["dirs"]
        for name in ("prefix", "state_dir", "admin_dir"):
            if name in dirs:
                self._delete_or_warn(Path(dirs[name][0]))
        if "config_dir" in dirs:
            self._retire_legacy_config(Path(dirs["config_dir"][0]), Path(dirs["config_dir"][1]),
                                       self._journal.get("keep") or [])
        self._retire_legacy_runtime(dirs)
        self._drop_journal()

    def _delete_or_warn(self, folder: Path) -> None:
        if not folder.exists():
            return
        try:
            self._delete_tree(folder)
            self.report.action("已删除 %s" % folder)
        except OSError as exc:
            self.report.warn("没能删干净 %s（%s）：里面的已经不用了，可以手工删" % (folder, exc))

    def _delete_file(self, path: Path) -> None:
        try:
            path.unlink()
        except OSError as exc:
            self.report.warn("删除 %s 失败：%s" % (path, exc))

    def _retire_legacy_config(self, old: Path, new: Path, keep: List[str]) -> None:
        # 命令行里点名的文件还要接着用；服务端也用这个目录时，公钥是它的
        shared = (old / RELEASE_PRIVATE_KEY_FILENAME).exists()
        for path in self._managed_files(old):
            if str(path) in keep or (shared and path.name == PUBLIC_KEY_FILENAME):
                continue
            if not (new / path.name).is_file():
                continue
            self._delete_file(path)
        if (new / CONFIG_FILENAME).is_file() and (old / OLD_DEFAULT_CONFIG).is_file():
            self._delete_file(old / OLD_DEFAULT_CONFIG)
        try:
            rest = sorted(path.name for path in old.iterdir())
            if not rest:
                old.rmdir()
                self.report.action("已删除 %s" % old)
            else:
                self.report.note("%s 里还有不是安装器放的文件，原样留着：%s" % (old, "、".join(rest)))
        except OSError as exc:
            self.report.warn("删除 %s 失败：%s" % (old, exc))

    def _drop_journal(self) -> None:
        for path in (self._journal_path, self._journal_path.with_name(JOURNAL_FILENAME + ".tmp")):
            try:
                path.unlink()
            except OSError:
                pass
        shutil.rmtree(str(self.admin_dir / BACKUP_DIRNAME), ignore_errors=True)
        self._disarm_recovery()

    def roll_back_relocation(self) -> None:
        """按账退回旧目录：停掉新的、单元换回备份、起旧的，最后删新目录。"""
        self.report.section("退回旧目录")
        if self._service_manager_gone():
            # 正在关机：停用、启用都不会生效，账留着，下次开机由恢复单元退回
            raise InstallError("连不上 systemd（正在关机？），下次开机时自动退回旧目录")
        journal = self._journal
        self._stop_for_move()
        self._drop_services()
        for name, saved in journal["files"]:
            path = Path(name)
            if saved:
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_name(path.name + ".tmp")
                shutil.copy2(saved, str(temporary))
                self._copy_access(path.name, temporary, os.stat(saved))
                os.replace(str(temporary), str(path))
            elif path.exists():
                path.unlink()
                if path.parent.name.endswith(".d") and not _occupied(path.parent):
                    path.parent.rmdir()  # 覆盖片段刚挪进来的目录
        if journal.get("home"):
            run(["usermod", "--home", journal["home"][1], journal["home"][0]], check=False)
        self._restore_services(journal["services"])
        last = None
        for name in journal["created"]:
            if Path(name) == self.admin_dir:
                last = Path(name)  # 账与恢复程序在里面：别的都清完才删
            else:
                self._delete_or_warn(Path(name))
        self._drop_journal()
        if last is not None:
            self._delete_or_warn(last)
        self.relocating = {}
        self.report.action("已退回旧目录，Agent 照原样运行")

    def resume_relocation(self) -> bool:
        """接着处理断在中间的搬迁：没确认过的退回去，确认过的删完旧目录。"""
        text = _read_text_or_none(self._journal_path)
        if text is None or self.report.dry_run or getattr(self, "_handoff_in_progress", False):
            return False
        try:
            self._journal = json.loads(text)
            phase = self._journal["phase"]
        except (ValueError, KeyError, TypeError) as exc:
            raise InstallError("%s 读不懂：%s" % (self._journal_path, exc))
        self.report.note("上次搬目录断在中间")
        if phase == PHASE_DONE:
            self._retire_legacy_dirs()
        else:
            self.roll_back_relocation()
        return True

    # ---------------------------------------------------------------- #
    # 与 systemd 打交道的部分（Windows 在 windows.py 里另有一份）
    # ---------------------------------------------------------------- #

    def _use_legacy_runtime(self) -> None:
        pass

    def _retire_legacy_runtime(self, dirs: "Dict[str, List[str]]") -> None:
        pass

    def _unit_names(self) -> List[str]:
        names = [ADMIN_PATH_UNIT_FILENAME, UNIT_FILENAME, ENROLL_UNIT_FILENAME, ADMIN_UNIT_FILENAME]
        return names + list(LEGACY_UNIT_FILENAMES)

    def _tracked_files(self) -> List[Path]:
        units = self.unit_path.parent
        files = [units / name for name in self._unit_names()]
        for name in (SERVICE_NAME, LEGACY_SERVICE_NAME):
            # 片段会从旧名字的目录挪到新名字下：两边的文件名都记上
            for folder in (SERVICE_NAME, LEGACY_SERVICE_NAME):
                files += [units / (name + ".service.d") / path.name
                          for path in sorted((units / (folder + ".service.d")).glob("*.conf"))]
        files += [self.autostart_path, self.autostart_path.with_name(LEGACY_AUTOSTART_FILENAME)]
        files += [self.config_dir / path.name for path in self._managed_files(self.config_dir)]
        return list(dict.fromkeys(files))

    def _service_texts(self) -> List[bytes]:
        texts = [_read_bytes(self.unit_path.parent / name) for name in self._unit_names()]
        return [text for text in texts if text is not None]

    def _service_snapshot(self, backup: Path) -> "Dict[str, List[str]]":
        present = [name for name in self._unit_names() if (self.unit_path.parent / name).is_file()]
        if not _which("systemctl"):
            return {"enabled": [], "active": []}
        return {
            "enabled": [name for name in present if run(["systemctl", "is-enabled", "-q", name], check=False) == 0],
            "active": [name for name in present if not name.endswith(("-admin.service", "-enroll.service"))
                       and _service_active(name)],
        }

    def _service_manager_gone(self) -> bool:
        if not _which("systemctl") or not os.path.isdir(SYSTEMD_RUNTIME):
            return False
        for _attempt in range(2):
            if run(["systemctl", "daemon-reload"], check=False) == 0:
                return False
            time.sleep(1)
        return True

    def _stop_for_move(self) -> None:
        if not _which("systemctl"):
            return
        names = [name for name in self._unit_names() if (self.unit_path.parent / name).is_file()]
        if names:
            run(["systemctl", "stop"] + names, check=False)

    def _drop_services(self) -> None:
        if not _which("systemctl"):
            return
        for name in self._unit_names():
            if (self.unit_path.parent / name).is_file():
                run(["systemctl", "disable", name], check=False)

    def _restore_services(self, snapshot: "Dict[str, List[str]]") -> None:
        if not _which("systemctl"):
            return
        run(["systemctl", "daemon-reload"], check=False)
        for name in snapshot["enabled"]:
            run(["systemctl", "enable", name], check=False)
        for name in snapshot["active"]:
            run(["systemctl", "reset-failed", name], check=False)
            # 开机恢复时不能等：旧单元排在网络就绪之后，而这一步自己也在开机事务里
            run(["systemctl", "--no-block", "start", name], check=False)

    def _arm_recovery(self) -> None:
        """搬的过程中断电：下次开机由它退回旧目录（或删完旧目录）。"""
        path = self.unit_path.parent / RELOCATE_UNIT_FILENAME
        _write_text_file(path, (
            "[Unit]\n"
            "Description=算衡 Agent：接着处理断在中间的目录搬迁\n"
            "ConditionPathExists=%s\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            "ExecStart=%s -E -s %s --recover-relocation %s\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        ) % (_posix(self._journal_path), self.options.python or "/usr/bin/python3",
             _posix(self.admin_dir / ADMIN_SCRIPT_NAME), " ".join(self._layout_args())), 0o644)
        if _which("systemctl"):
            run(["systemctl", "daemon-reload"], check=False)
            run(["systemctl", "enable", RELOCATE_UNIT_FILENAME], check=False)

    def _disarm_recovery(self) -> None:
        path = self.unit_path.parent / RELOCATE_UNIT_FILENAME
        if not path.exists():
            return
        if _which("systemctl"):
            run(["systemctl", "disable", RELOCATE_UNIT_FILENAME], check=False)
        try:
            path.unlink()
        except OSError as exc:
            self.report.warn("删除 %s 失败：%s" % (path, exc))
        if _which("systemctl"):
            run(["systemctl", "daemon-reload"], check=False)

    def _agent_healthy(self) -> bool:
        if not (self.prefix / CURRENT_LINK / LAUNCHER_NAME).is_file() or not self.config_path.is_file():
            return False
        if not _which("systemctl") or not os.path.isdir(SYSTEMD_RUNTIME):
            return True  # 做镜像的 chroot、容器：没有东西在跑，也就没有可看的
        return _steady(lambda: unit_property(SERVICE_NAME, "MainPID")
                       if _service_active(SERVICE_NAME) else "")

    def repoint_dropins(self) -> None:
        """现场用 systemctl edit 写的覆盖片段里指向旧目录的路径一起改。"""
        if not self.relocating:
            return
        old = self.relocating.get("config_dir")
        files = self._managed_files(old) if old is not None else []
        changed = False
        for path in sorted(self.unit_path.parent.glob(SERVICE_NAME + "*.d/*.conf")):
            data = path.read_bytes()
            moved = self._repoint(data, files)
            if moved != data:
                path.write_bytes(moved)
                changed = True
                self.report.action("已把 %s 里的旧目录改成新的" % path)
        if changed and _which("systemctl"):
            run(["systemctl", "daemon-reload"], check=False)


def _steady(probe: "Callable[[], str]") -> bool:
    """``probe`` 给出的进程号连续 :data:`HEALTHY_SECONDS` 秒不变。"""
    began = time.monotonic()
    seen, since = "", began
    while True:
        now = time.monotonic()
        value = probe()
        if value != seen:
            seen, since = value, now
        elif value and value != "0" and now - since >= HEALTHY_SECONDS:
            return True
        if now - began > HEALTHY_DEADLINE:
            return False
        time.sleep(1)


def _path_pattern(path: Path) -> "re.Pattern[bytes]":
    """匹配这个目录本身及其下面的路径，不匹配名字更长的兄弟目录。正反斜杠都认。"""
    parts = [re.escape(part) for part in re.split(r"[\\/]+", str(path))]
    flags = re.IGNORECASE if os.name == "nt" else 0
    return re.compile((r"(?<![\w.])" + r"[\\/]+".join(parts) + r"(?![\w.-])").encode("utf-8"), flags)


def _read_bytes(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _occupied(folder: Path) -> bool:
    try:
        return any(folder.iterdir())
    except OSError:
        return False


def _existing_parent(folder: Path) -> Path:
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    return folder


def _tree_size(folder: Path) -> int:
    total = 0
    for current, _dirs, files in os.walk(str(folder)):
        for name in files:
            try:
                total += os.lstat(os.path.join(current, name)).st_size
            except OSError:
                pass
    return total


def _raise(exc: OSError) -> None:
    raise exc
