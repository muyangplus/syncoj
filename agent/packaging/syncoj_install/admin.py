"""root 管理单元：安装、处理 Agent 交来的请求、启动守卫。"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, List, Optional

from .bundle import current_version
from .constants import (
    ADMIN_PATH_UNIT_FILENAME, ADMIN_SCRIPT_NAME, ADMIN_UNIT_FILENAME, EXIT_OK, HANDOFF_DIRNAME,
    HANDOFF_REQUEST, MACHINE_UUID_FILENAME, MAX_HANDOFF_BYTES, PUBLIC_KEY_FILENAME,
    RELEASES_DIR, _RELEASE_VERSION_SHAPE,
)
from .handoff import (
    MAX_BOOT_ATTEMPTS, _clear_upgrade_state, _copy_untrusted_bundle, _load_upgrade_state,
    _note_rolled_back, _open_handoff_dir, _read_untrusted, _rolled_back_versions,
    _save_upgrade_state, _write_handoff_result,
)
from .helper import _VERIFY_TOKEN_SCRIPT
from .pack import running_archive, single_file_bytes
from .render import render_admin_units
from .report import InstallError
from .rsa import _decode_signature, load_public_key, release_signing_message, verify_pkcs1v15_sha256
from .system import (
    _is_posix_platform, _posix, _read_text_or_none, _version_key, _which, _write_binary_file,
    _write_text_file, run,
)


class AdminSteps:
    def _boot_guard_command(self) -> Optional[str]:
        """启动守卫的命令行（root 管理单元那份安装器 + ``--boot-guard``）；非 POSIX 不要。"""
        if not _is_posix_platform():
            return None
        return "%s -E -s %s --boot-guard %s" % (
            self.options.python or "/usr/bin/python3",
            _posix(self.admin_dir / ADMIN_SCRIPT_NAME),
            " ".join(self._layout_args()),
        )

    def _layout_args(self) -> List[str]:
        """管理单元的命令行里要原样带上的布局参数（与这次安装一致）。"""
        args = [
            "--prefix", _posix(self.prefix),
            "--config-dir", _posix(self.config_dir),
            "--state-dir", _posix(self.state_dir),
            "--unit-dir", _posix(self.unit_path.parent),
            "--admin-dir", _posix(self.admin_dir),
            "--user", self.run_user,
            "--python", self.options.python or "/usr/bin/python3",
            "--skip-user", "--skip-python-check",
        ]
        # 装机时显式给的公钥路径只写进了 agent.ini、没拷进配置目录：管理单元得知道它，
        # 否则验签时去找 <配置目录>/release-key.pub.json，找不到就永远升级 / 卸载不了
        if self.options.public_key:
            args += ["--public-key", _posix(Path(self.options.public_key))]
        return args

    def _prepare_handoff_dir(self, handoff: Path) -> None:
        """建好交接目录：0700、属运行账号。**全程不顺着符号链接。**

        它在状态目录里，而状态目录属运行账号：选手可以把 ``handoff`` 换成指向 ``/etc``
        的符号链接。按路径 chmod / chown（以前用的 ``shutil.chown``）会顺着链接把
        ``/etc`` 交给选手 —— 而这一步在每次升级切换时都以 root 执行。
        """
        if handoff.is_symlink() or (handoff.exists() and not handoff.is_dir()):
            handoff.unlink()
        handoff.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(handoff), flags)
        try:
            os.fchmod(fd, 0o700)
            try:
                import pwd

                os.fchown(fd, pwd.getpwnam(self.run_user).pw_uid, -1)
            except (OSError, KeyError, ImportError) as exc:
                self.report.warn("无法把 %s 交给 %s：%s" % (handoff, self.run_user, exc))
        finally:
            os.close(fd)

    def _install_admin_script(self) -> None:
        """把安装器自己拷到 ``admin_dir``：管理单元、启动守卫、注册单元以 root 跑的都是它。"""
        script = self.admin_dir / ADMIN_SCRIPT_NAME
        try:
            self.admin_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(str(self.admin_dir), 0o755)
            # 管理单元自己在跑升级时，跑的就是 admin_dir 里那份：不拷到自己身上
            if not (script.exists() and script.resolve() == running_archive()):
                _write_binary_file(script, single_file_bytes(), 0o644)
        except OSError as exc:
            raise InstallError("写入 %s 失败：%s" % (script, exc))

    def install_admin_unit(self) -> None:
        """装 root 管理单元：把安装器自己拷到 ``admin_dir``，写 service + path 两个单元。

        见 :func:`render_admin_units`。``--skip-service`` 时整个跳过（"不碰 systemd"）。
        """
        self.report.section("root 管理单元")
        if self.options.skip_service:
            self.report.skip("跳过 root 管理单元（--skip-service）")
            return
        if not _is_posix_platform():
            self.report.note("非 POSIX 平台，跳过 root 管理单元")
            return
        script = self.admin_dir / ADMIN_SCRIPT_NAME
        python = self.options.python or "/usr/bin/python3"
        service, path_unit = render_admin_units(
            python, script, self.state_dir, self._layout_args()
        )
        handoff = self.state_dir / HANDOFF_DIRNAME
        if self.report.dry_run:
            self.report.plan(
                "安装 %s、%s 与 %s" % (script, ADMIN_UNIT_FILENAME, ADMIN_PATH_UNIT_FILENAME)
            )
            return
        self._install_admin_script()
        try:
            unit_dir = self.unit_path.parent
            unit_dir.mkdir(parents=True, exist_ok=True)
            # 内容没变就不写：管理单元在执行升级时会走到这里，改写正在运行的单元文件
            # 会让 systemd 报 "Current command vanished from the unit file"
            for name, text in ((ADMIN_UNIT_FILENAME, service), (ADMIN_PATH_UNIT_FILENAME, path_unit)):
                if _read_text_or_none(unit_dir / name) != text:
                    _write_text_file(unit_dir / name, text, 0o644)
            # 交接目录归运行账号（Agent 往里写请求），0700
            self._prepare_handoff_dir(handoff)
        except OSError as exc:
            raise InstallError("写入 root 管理单元失败：%s" % exc)
        self.report.action(
            "已安装 root 管理单元（%s → %s）" % (ADMIN_PATH_UNIT_FILENAME, script)
        )
        if not _which("systemctl"):
            self.report.warn("找不到 systemctl，请手工 enable --now %s" % ADMIN_PATH_UNIT_FILENAME)
            return
        run(["systemctl", "daemon-reload"], check=False)
        result = run(["systemctl", "enable", "--now", ADMIN_PATH_UNIT_FILENAME], check=False)
        if result == 0:
            self.report.action("已启用 %s" % ADMIN_PATH_UNIT_FILENAME)
        else:
            self.report.warn(
                "systemctl enable --now %s 失败（退出码 %s）" % (ADMIN_PATH_UNIT_FILENAME, result)
            )

    # ---------------------------------------------------------------- #
    # root 管理单元：处理 Agent 交来的请求（--admin-handoff）
    # ---------------------------------------------------------------- #

    def admin_handoff(self) -> int:
        """读一次交接请求、处理、写回执。**请求按不可信输入对待**（选手账号能写）。

        * 只经 ``O_NOFOLLOW`` / ``dir_fd`` 打开交接目录里的东西：运行账号能把
          ``handoff`` 换成指向别处的符号链接，root 不能顺着它读写；
        * 读到就先删请求（坏请求不会让 path 单元反复触发）；
        * 升级：把暂存的包按声明的大小拷进 root 自己的临时目录，**自己**再验
          sha256 与签名（签名覆盖版本号与大小），再走装机同一条路；
        * 卸载：用与服务端签发时对应的验签逻辑验令牌（绑本机 machine_uuid、
          有效期），再走 ``--uninstall`` 同一条路。
        """
        if not _is_posix_platform() or not hasattr(os, "O_NOFOLLOW"):
            raise InstallError("--admin-handoff 只在 Linux 上有意义")
        try:
            dir_fd = _open_handoff_dir(self.state_dir)
        except OSError as exc:
            self.report.skip("没有可处理的交接目录：%s" % exc)
            return EXIT_OK
        try:
            try:
                raw = _read_untrusted(HANDOFF_REQUEST, dir_fd, MAX_HANDOFF_BYTES)
            except InstallError as exc:
                # 读不了的请求（符号链接、FIFO、超长……）也要挪走：留着它，PathExists=
                # 会立刻再触发，撞满启动上限后 path 单元进 failed，之后什么都处理不了
                try:
                    os.unlink(HANDOFF_REQUEST, dir_fd=dir_fd)
                except OSError:
                    pass
                _write_handoff_result(dir_fd, "?", False, str(exc))
                raise
            if raw is None:
                self.report.skip("没有待处理的请求")
                return EXIT_OK
            try:
                os.unlink(HANDOFF_REQUEST, dir_fd=dir_fd)
            except OSError:
                pass
            return self._process_request(
                raw, lambda kind, ok, message: _write_handoff_result(dir_fd, kind, ok, message)
            )
        finally:
            os.close(dir_fd)

    def _process_request(self, raw: bytes, reply: "Callable[[str, bool, str], None]") -> int:
        """处理一份已经取走的请求；结果经 ``reply(类型, 成败, 说明)`` 写回执。"""
        kind = "?"
        try:
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise InstallError("请求不是合法 JSON：%s" % exc)
            if not isinstance(data, dict):
                raise InstallError("请求不是一个对象")
            kind = str(data.get("kind") or "?")[:32]
            if kind == "upgrade":
                code = self._handoff_upgrade(data)
                message = (
                    "已切换到 %s" % data.get("version")
                    if code == EXIT_OK else "安装器退出码 %d" % code
                )
                reply(kind, code == EXIT_OK, message)
                return code
            if kind == "healthy":
                # 不写回执：每次升级后都会来一次，回执只会变成一条没人看的事件
                self._handoff_healthy(data)
                return EXIT_OK
            if kind == "uninstall":
                self._verify_uninstall_token(data)
                reply(kind, True, "令牌已验过，开始卸载")
                self.options.yes = True
                return self.uninstall()
            raise InstallError("不认识的请求类型：%r" % kind)
        except InstallError as exc:
            reply(kind, False, str(exc))
            raise

    def _handoff_upgrade(self, data: dict) -> int:
        import re

        version = str(data.get("version") or "")
        if len(version) > 64 or not re.match(_RELEASE_VERSION_SHAPE, version):
            raise InstallError("版本号形状不合法：%r" % version[:80])
        sha = str(data.get("sha256") or "").lower()
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise InstallError("sha256 格式不合法")
        try:
            size = int(data.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size <= 0 or size > 256 * 1024 * 1024:
            raise InstallError("大小不合法：%r" % data.get("size"))
        signature = _decode_signature(str(data.get("signature") or ""))
        key_path = self.options.public_key or str(self.config_dir / PUBLIC_KEY_FILENAME)
        key = load_public_key(key_path)
        if key is None or signature is None:
            raise InstallError("没有可用的发布公钥或签名，拒绝切换")
        if not verify_pkcs1v15_sha256(key, release_signing_message(version, sha, size), signature):
            raise InstallError("签名验不过（不是这台服务端的发布私钥签的），拒绝切换")
        # 不许降级：请求文件是运行账号写的，它可以拿一份**真签名的旧版本**（明文 HTTP
        # 上抓到的旧清单）来求 root 装回去。Agent 那边也不接受更低版本，这里同样不接受。
        installed = current_version(self.prefix)
        if installed and _version_key(version) < _version_key(installed):
            raise InstallError("请求的版本 %s 低于已安装的 %s，拒绝降级" % (version, installed))
        if version in _rolled_back_versions(self.prefix):
            # 启动守卫刚把它切回去过：再切过去只会再崩两次、再回滚一次，循环往复
            raise InstallError("版本 %s 曾启动失败被自动回滚，不再切换（发一个新版本号）" % version)

        workdir = Path(tempfile.mkdtemp(prefix="syncoj-admin-"))
        try:
            os.chmod(str(workdir), 0o700)
            target = workdir / "bundle.tar.gz"
            actual = self._copy_staged_bundle(version, target, size)
            if actual != sha:
                raise InstallError("暂存的包与请求里的 sha256 不符，拒绝切换")
            self.report.action("暂存的包已复制并验过签名：%s（%s）" % (version, sha[:12]))
            # 回滚点**在切换之前**记下：run() 末尾就会重启服务，那一次启动要被启动守卫数到。
            # 切换失败时 current 没变，守卫看到状态里的版本对不上会自己清掉。
            if installed and installed != version and not self.report.dry_run:
                _save_upgrade_state(self.prefix, {
                    "version": version, "previous": installed, "boots": 0,
                    "applied_at": time.time(),
                })
            self.options.bundle = str(target)
            self.options.sha256 = sha
            self.options.from_server = False
            self.options.public_key = key_path
            self._handoff_in_progress = True
            return self.run()
        finally:
            shutil.rmtree(str(workdir), ignore_errors=True)

    def _copy_staged_bundle(self, version: str, target: Path, size: int) -> str:
        return _copy_untrusted_bundle(self.state_dir, version, target, size)

    def _handoff_healthy(self, data: dict) -> None:
        """Agent 报告新版本已平稳运行若干轮：清掉回滚状态。

        请求是运行账号写的，可以伪造：伪造的后果只是"这一版坏了也不自动回滚"，
        不能让 root 切到任何别的版本。版本必须同时对得上状态与当前激活的版本。
        """
        version = str(data.get("version") or "")
        state = _load_upgrade_state(self.prefix)
        if state is None:
            return
        if version == state.get("version") == current_version(self.prefix):
            _clear_upgrade_state(self.prefix)
            self.report.action("版本 %s 已平稳运行，清除回滚状态" % version)

    def boot_guard(self) -> int:
        """Agent 每次启动前（``ExecStartPre=+``，root）调一次：数启动次数，必要时回滚。

        曾经由 Agent 自己在启动时做，但它以选手账号运行、写不进属 root 的
        ``/opt/algogauge`` —— 真机上回滚从来没生效过。状态文件格式与 Agent 那份相同
        （``upgrade.py`` 的 ``UpgradeState``），开发机上安装根可写时仍由 Agent 自己处理。
        """
        state = _load_upgrade_state(self.prefix)
        if state is None:
            return EXIT_OK
        running = current_version(self.prefix)
        if state.get("version") != running:
            _clear_upgrade_state(self.prefix)
            return EXIT_OK
        try:
            boots = int(state.get("boots") or 0) + 1
        except (TypeError, ValueError):
            boots = MAX_BOOT_ATTEMPTS + 1
        if boots <= MAX_BOOT_ATTEMPTS:
            state["boots"] = boots
            _save_upgrade_state(self.prefix, state)
            return EXIT_OK
        self._roll_back(state, boots)
        return EXIT_OK

    def _roll_back(self, state: dict, boots: int) -> bool:
        """``current`` 切回上一版并记下坏版本；没有上一版可退时返回 ``False``。"""
        running, previous = state.get("version"), state.get("previous")
        _clear_upgrade_state(self.prefix)
        if not previous or not (self.prefix / RELEASES_DIR / str(previous)).is_dir():
            print("版本 %s 反复启动失败，但没有可回滚的上一版本" % running, file=sys.stderr)
            return False
        self.activate(str(previous))
        _note_rolled_back(self.prefix, str(running))
        print("版本 %s 已连续启动 %d 次仍未平稳运行，已回滚到 %s" % (running, boots, previous),
              file=sys.stderr)
        return True

    def _verify_uninstall_token(self, data: dict) -> None:
        token = str(data.get("token") or "")
        if not token or len(token) > 8192:
            raise InstallError("卸载令牌缺失或过长")
        namespace = {"__name__": "syncoj_verify_uninstall_token"}
        exec(compile(_VERIFY_TOKEN_SCRIPT, "verify_uninstall_token", "exec"), namespace)
        try:
            namespace["check"](
                token,
                self.options.public_key or str(self.config_dir / PUBLIC_KEY_FILENAME),
                str(self.config_dir / MACHINE_UUID_FILENAME),
            )
        except namespace["VerificationError"] as exc:
            raise InstallError("卸载令牌验不过：%s" % exc)
