"""安装器主类：账号、目录、机器身份与主流程；各步骤在同目录的 ``*Steps`` 里。"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import uuid
from pathlib import Path
from typing import List, Optional, Tuple

from .admin import AdminSteps
from .config import ConfigSteps
from .constants import (
    CONFIG_FILENAME, CREATED_USER_MARKER_FILENAME, DEFAULT_ADMIN_DIR, EXIT_OK,
    EXPECTED_TOP_LEVEL, MACHINE_UUID_FILENAME, RELEASES_DIR, SERVICE_NAME, UNIT_FILENAME,
)
from .handoff import _clear_upgrade_state
from .keys import KeySteps
from .legacy import LegacyLayoutSteps
from .policy import InstallPolicy
from .release import ReleaseSteps
from .remove import RemoveSteps
from .report import InstallError, Reporter
from .service import ServiceSteps
from .source import SourceSteps
from .system import (
    _is_posix_platform, _is_root, _posix, _python_ok, _read_text_or_none, _user_exists, _write_text_file,
    default_run_user, own_by_root, run,
)


class Installer(
    SourceSteps, ReleaseSteps, LegacyLayoutSteps, ConfigSteps, KeySteps, ServiceSteps, AdminSteps,
    RemoveSteps
):
    def __init__(self, options: argparse.Namespace, report: Reporter) -> None:
        self.options = options
        self.report = report

        self.prefix = Path(options.prefix)
        self.config_dir = Path(options.config_dir)
        self.state_dir = Path(options.state_dir)
        # 保留为字符串：这两个是路径模板，可能含 {desktop} / {player_no}
        self.scan_root = options.scan_root
        self.deploy_root = options.deploy_root
        # 没显式给 --user 时用"跑安装的那个人"（见 default_run_user）。
        # options.user 保持 None，用来区分"默认来的"与"人明确指定的"。
        self.run_user = options.user or default_run_user()
        self.unit_path = Path(options.unit_dir) / UNIT_FILENAME
        # 远程卸载辅助件的两个落点。默认是系统路径；给了 --helper-dir / --sudoers-path
        # 就用给的（测试与定制用，与 --unit-dir 同一个思路）。不在这里把模块常量抄成
        # 定值：缺省时每次现读，测试对模块常量的 monkeypatch 仍然有效。
        self._helper_dir_option = getattr(options, "helper_dir", None)
        self.admin_dir = Path(getattr(options, "admin_dir", None) or DEFAULT_ADMIN_DIR)
        self._sudoers_path_option = getattr(options, "sudoers_path", None)
        self.config_path = self.config_dir / CONFIG_FILENAME

        #: 机器上已有的统一密钥与包内附带的**不一致**时记下来（保留原有的、不覆盖，
        #: 但要在完成回执里留一句 —— 见 `_report_bundled_key_conflict`）。
        self.bootstrap_key_conflict = False
        #: ``--from-server`` 时服务端台账给的 sha256。它一旦验过，安装包完整性
        #: 就已经确认过了，``_verify_checksum`` 不该再警告"跳过校验"。
        self.ledger_sha256 = ""
        #: ``--from-server`` 拿到的装机台账（里面可能带安装策略）。
        self.ledger: Optional[dict] = None
        #: 这一次装机实际生效的安装策略（``run()`` 里定下来）。
        self.install_policy = InstallPolicy()
        #: 本次是否按策略替换过机器上的注册密钥（回执里要留一句）。
        self.bootstrap_key_replaced = False
        #: 这次动了 Agent 进程用得到的东西（代码、配置、单元、密钥）：最后要重启服务
        self._service_stale = False
        #: ``inspect_source`` 验过的 ``(版本号, 内容指纹)``；在线来源的预览没有下载，为 ``None``
        self.inspected: Optional[Tuple[str, str]] = None
        #: 下载、验包用的临时目录，:meth:`run` 结束时（含失败）删掉
        self._scratch: List[Path] = []
        #: 配置落盘之后 ``upgrade.mode`` 实际是多少（回执里报这个，而不是"本来想写
        #: 多少"—— 没有发布公钥时会自动降级成 off，回执必须和文件一致）。
        self.effective_upgrade_mode: Optional[str] = None
        #: 上面那个值是哪来的（策略 / 默认 / 没有公钥自动降级 …）
        self.effective_upgrade_mode_origin = ""

    @staticmethod
    def _template_user_paths(raw: str) -> str:
        """把配置里的 ``~`` 换成 ``{home}`` 占位符 —— **绝不按某个账号的家展开**。

        为什么安装时不固化成绝对路径：镜像预装时用户还没登录过、``~/Desktop``
        可能还不存在，安装时探测就会固化成错的 ``~/桌面``；而 ``{desktop}`` /
        ``{home}`` 由 Agent 在**运行时**按自己那个账号展开，永远是对的。

        为什么 ``~`` 要换掉：它在安装器里会被解释成 **root 的家**（安装器以 root
        跑），而 Agent 跑的是另一个账号 —— 这个坑从根上消掉，换成运行时的
        ``{home}``。``{player_no}`` / ``{contest_slug}`` 原样保留。
        """
        if not raw:
            return raw
        parts: List[str] = []
        for item in raw.replace(",", "\n").splitlines():
            text = item.strip()
            if not text:
                continue
            if text == "~":
                text = "{home}"
            elif text.startswith("~/"):
                text = "{home}/" + text[2:]
            parts.append(text)
        return ", ".join(parts)

    def _created_user_marker(self) -> Path:
        return self.state_dir / CREATED_USER_MARKER_FILENAME

    def _record_created_user(self, name: str) -> None:
        """记一笔"这个账号是本安装器建的"，卸载时只认这个证据。"""
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with self._created_user_marker().open(
                "w", encoding="utf-8", newline="\n"
            ) as handle:
                handle.write(name + "\n")
        except OSError as exc:
            self.report.warn(
                "无法记录“运行账号是安装器创建的”（%s）；卸载时**不会**删除它" % exc
            )

    def _user_created_by_installer(self) -> Optional[str]:
        """安装器记录下来的"我建过的账号"；没有记录返回 ``None``（当"不是我建的"）。"""
        old = self.legacy_dirs().get("state_dir")
        for folder in (self.state_dir, old):
            text = _read_text_or_none(folder / CREATED_USER_MARKER_FILENAME) if folder else None
            if text and text.strip():
                return text.strip()
        return None

    # ---------------------------------------------------------------- #
    # 前置检查
    # ---------------------------------------------------------------- #

    def preflight(self) -> None:
        self.report.section("检查环境")

        # 运行账号：不显式给时 = "跑安装的那个人"。**以 root 跑 Agent 是拒绝的** ——
        # 它会往选手桌面写 root 拥有的文件（学生改不了也删不掉）、家目录不再是
        # 选手桌面、还白白多一个提权面。所以这里不静默接受，要求显式指定；
        # 显式 `--user root` 仍然允许（单用户机器上有人这么用），但要警告。
        # dry-run 什么都没做，所以只警告不报错。
        if self.run_user == "root":
            if self.options.user:
                self.report.warn(
                    "显式把 Agent 运行账号定成了 root：它会往选手桌面写 root 拥有的"
                    "文件（学生改不了也删不掉），而且是个没必要的提权面。除非这台"
                    "机器只有一个用户，否则请传 --user <考试机上的账号>。"
                )
            elif self.report.dry_run:
                self.report.warn(
                    "检测到以 root 身份跑安装：真装时会被拒绝，请传 --user <考试机上的账号>。"
                )
            else:
                raise InstallError(
                    "不能把 Agent 运行账号默认成 root：它会往选手桌面写 root 拥有的"
                    "文件（学生改不了也删不掉），而且是个没必要的提权面。\n"
                    "  请显式指定考试机上的账号：sudo python3 install.py ... --user <账号>\n"
                    "  （确实要用 root 就显式写 --user root —— 那会打一条警告。）"
                )

        needs_root = not self.report.dry_run and not self.options.skip_user
        if needs_root and not _is_root():
            raise InstallError(
                "需要 root 权限（创建用户、写 /etc 与 /opt、注册 systemd 单元）。"
                "请用 sudo 运行，或加 --dry-run 预览计划。"
            )

        sources = [bool(self.options.bundle), bool(self.options.download_url),
                   bool(self.options.from_dir), bool(self.options.from_server)]
        if sum(sources) != 1:
            raise InstallError(
                "必须且只能指定一个来源：--bundle / --download-url / --from-server / --from-dir"
            )

        if self.options.bundle and not Path(self.options.bundle).is_file():
            raise InstallError("安装包不存在: %s" % self.options.bundle)

        if self.options.from_dir and not (Path(self.options.from_dir) / EXPECTED_TOP_LEVEL).is_dir():
            raise InstallError(
                "目录 %s 下找不到 %s/" % (self.options.from_dir, EXPECTED_TOP_LEVEL)
            )

        python = self.options.python or sys.executable or "python3"
        if not self.options.skip_python_check:
            if not _python_ok(python):
                raise InstallError(
                    "%s 不可用或无执行权限。目标机需要 Python 3 才能运行 Agent。" % python
                )
            self.report.skip("Python 解释器可用: %s" % python)

        self.report.skip("安装根目录: %s" % self.prefix)
        self.report.skip("配置目录: %s" % self.config_dir)
        self.report.skip("状态目录: %s" % self.state_dir)

    # ---------------------------------------------------------------- #
    # 步骤
    # ---------------------------------------------------------------- #

    def ensure_user(self) -> None:
        """运行账号：存在就什么都不做；不存在才创建，并留下"是我建的"证据。

        **默认不新建专用账号**：默认运行账号是"跑安装的那个人"（见
        :func:`default_run_user`），它必然已经存在。只有显式 ``--user <不存在的
        系统账号>`` 才会走到创建这一支 —— 那时才写
        :data:`CREATED_USER_MARKER_FILENAME`，卸载也只删这种有据可查的账号，
        绝不会去删人自己的账号。
        """
        if self.options.skip_user:
            self.report.skip("跳过用户创建（--skip-user）")
            return
        if _user_exists(self.run_user):
            self.report.skip("用户 %s 已存在（不新建、不修改）" % self.run_user)
            return
        if self.report.dry_run:
            self.report.plan("创建系统用户 %s（无登录 shell）" % self.run_user)
            return
        run(["useradd", "--system", "--shell", "/usr/sbin/nologin",
             "--home-dir", str(self.state_dir), "--no-create-home", self.run_user])
        self._record_created_user(self.run_user)
        self.report.action("已创建用户 %s（卸载时会删掉它）" % self.run_user)

    def ensure_dirs(self) -> None:
        for path in (self.prefix, self.prefix / RELEASES_DIR, self.config_dir, self.state_dir):
            if path.is_dir():
                self.report.skip("目录已存在: %s" % path)
                continue
            if self.report.dry_run:
                self.report.plan("创建目录 %s" % path)
                continue
            path.mkdir(parents=True, exist_ok=True)
            self.report.action("已创建目录 %s" % path)
        self._give_state_dir()

    def _give_state_dir(self) -> None:
        # 状态目录只给**运行 Agent 的那个账号**读写 —— 里面有凭据、日志、哈希缓存。
        # **绝不能留给 root**：Agent 以运行账号启动，写不进去的表现是"服务能起来，
        # 但一写状态就 Permission denied"（token 存不下、日志也写不了）。
        if (
            self.state_dir.is_dir()
            and not self.report.dry_run
            and _user_exists(self.run_user)
        ):
            try:
                shutil.chown(str(self.state_dir), user=self.run_user)
                os.chmod(str(self.state_dir), 0o750)
            except (OSError, LookupError) as exc:
                self.report.warn("设置状态目录属主失败（后续可能权限不足）: %s" % exc)
                return
            self._hand_over_state_dir()

    def _hand_over_state_dir(self) -> None:
        """把状态目录里**已有内容**的属主也交给运行账号。

        换运行账号（旧的专用 ``syncoj`` → 跑安装的那个人）时必需：只改目录属主
        的话，上一次注册留下的 ``credential.json``、哈希缓存、日志**还是上一个
        账号的名字**，新账号照样读不到 —— 表现是"服务起来了但一直重新注册"，
        或者"一写状态就 Permission denied"。
        """
        # 状态目录属选手、这里以 root 运行：从目录句柄往下走（``fwalk``），按 dir_fd 改、
        # 不跟随链接。先列路径再逐个 ``shutil.chown`` 的话，选手把中间某个目录换成符号链接，
        # root 就会顺着它把目录外的文件（/etc/shadow）交出去。
        import pwd
        import stat

        failed = []
        try:
            uid = pwd.getpwnam(self.run_user).pw_uid
            root_fd = os.open(str(self.state_dir), os.O_RDONLY | os.O_DIRECTORY)
        except (OSError, KeyError) as exc:  # pragma: no cover - 罕见
            self.report.warn("读取状态目录内容失败：%s" % exc)
            return
        try:
            walk = os.fwalk(".", dir_fd=root_fd, follow_symlinks=False,
                            onerror=lambda exc: failed.append(str(exc.filename)))
            for folder, dirs, files, dir_fd in walk:
                for name in dirs + files:
                    where = os.path.normpath(os.path.join(folder, name))
                    try:
                        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                        if stat.S_ISLNK(info.st_mode):
                            continue
                        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                            # Agent 自己不建硬链接：多出来的那个名字可能在状态目录外面
                            failed.append(where)
                            continue
                        os.chown(name, uid, -1, dir_fd=dir_fd, follow_symlinks=False)
                    except OSError:
                        failed.append(where)
        finally:
            os.close(root_fd)

        if failed:
            self.report.warn(
                "状态目录里有 %d 项无法改属主为 %s（后续可能权限不足）：%s"
                % (len(failed), self.run_user, "、".join(failed[:3]))
            )

    def install_machine_uuid(self) -> str:
        """把**权威机器身份**写进配置目录（0644 root:root），返回它的值。

        为什么不能在状态目录里：那份是选手账号可写的，而卸载授权令牌拿它当判据
        ——判据可写 = 可以把别的机器泄漏的令牌搬来删本机。身份由 root 写在
        ``<config-dir>/machine_uuid``，Agent 优先读它、卸载脚本拿它比对令牌。

        幂等：已存在且非空就原样留着 —— 重复装机不该换掉一台机器的身份。
        """
        target = self.config_dir / MACHINE_UUID_FILENAME
        existing = ""
        if target.is_file():
            try:
                existing = target.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError):
                existing = ""
        if existing:
            self.report.skip("机器身份已存在: %s" % target)
            return existing

        value = uuid.uuid4().hex
        if self.report.dry_run:
            self.report.plan("写入机器身份 %s（0644 root:root）" % target)
            return value

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _write_text_file(target, value + "\n", 0o644)
            self._service_stale = True
        except OSError as exc:
            raise InstallError("写入机器身份失败 %s: %s" % (target, exc))
        try:
            own_by_root(target)
        except (OSError, LookupError) as exc:
            self.report.warn("无法把 %s 的属主改为 root:root：%s" % (target, exc))
        self.report.action("已写入机器身份 %s（0644 root:root）" % target)
        return value

    def check_identity_leftovers(self) -> None:
        """建镜像时：状态目录里不该有凭据/身份文件。

        这是**最容易犯也最难查**的一个错误：在母机上装好并跑过一次 Agent，
        然后把整机做成镜像。这样每一台克隆机都带着**同一个身份**开机，
        服务端会看到一批同 ID 的机器互相覆盖，而文件是静默错的。

        我们不自动删除（那可能真的删掉一台在用机器的凭据），只大声说出来。
        """
        found = [
            str(entry)
            for entry in (
                self.state_dir / "credential.json",
                self.state_dir / "machine_uuid",
            )
            if entry.exists()
        ]
        if not found:
            return

        self.report.warn(
            "状态目录里已经有身份文件：\n"
            + "\n".join("    %s" % name for name in found)
            + "\n  如果这是**在母机上建镜像**，请务必在克隆之前删掉它们，"
            "否则每一台克隆机都会带着同一个身份开机、互相覆盖。"
            + ("" if os.name == "nt" else "\n  命令：rm -f %s/credential.json %s/machine_uuid"
               % (_posix(self.state_dir), _posix(self.state_dir)))
        )

    # ---------------------------------------------------------------- #
    # 主流程
    # ---------------------------------------------------------------- #

    def run(self) -> int:
        try:
            return self._run()
        finally:
            while self._scratch:
                shutil.rmtree(str(self._scratch.pop()), ignore_errors=True)

    def _run(self) -> int:
        self.preflight()
        self.resume_relocation()
        # 先把包拿到手、验完，再动这台机器。下载失败、校验和不对、拿错了包都停在这里，
        # 不会留下建了账号和目录、却没有 Agent 的半成品。
        source = self.fetch_bundle()
        self.inspect_source(source)
        # 安装策略也在这一段定下来：它决定注册密钥要不要覆盖机器上那把、
        # agent.ini 的哪些键能更新、以及写进去的 upgrade.mode 是多少。
        self.install_policy = self.load_install_policy(source)

        self.settle_layout()
        self.ensure_user()
        try:
            self.begin_relocation()  # 在建空目录、写新身份之前：机器身份与密钥要沿用旧的
            self._apply(source)
            self.confirm_relocation()
        except BaseException as exc:
            # 账已经记下才有东西可退；没记下时机器还没动过
            if not self.relocating or not self._journal_path.is_file():
                raise
            self.roll_back_relocation()
            raise InstallError("%s。已退回旧目录，机器照原来的样子运行" % (exc or type(exc).__name__))
        self.finish_relocation()
        # 老安装留下的 sudoers 规则与自卸载脚本：root 管理单元接手之后它们只剩风险。
        # 放在搬完之后：退回旧目录时旧版本还要用它们
        if not self.report.dry_run and _is_posix_platform():
            self._uninstall_remote_helper()
        return self._receipt()

    def _apply(self, source: Path) -> None:
        """往机器上装：从建目录到把服务拉起来。"""
        self.ensure_dirs()

        # 权威机器身份要在 Agent **第一次跑之前**写好：它会优先读这个而不是自己
        # 生成状态目录那份，否则服务端看到的身份与卸载脚本比对的会是两个值。
        self.install_machine_uuid()

        version = self.install_release(source)
        self.activate(version)
        if not self.report.dry_run and not getattr(self, "_handoff_in_progress", False):
            # 人在现场重装就是认下这个版本：刚自动升级完就重跑安装命令时，这几次重启不能算成
            # “起不来”，否则启动守卫会把它退回上一版
            _clear_upgrade_state(self.prefix)

        # 建镜像时最容易犯的错：在母机上跑过一次 Agent 就把整机做成镜像。
        # 那样每台克隆机都带着同一个身份开机、互相覆盖，而且完全静默。
        # 放在写配置之前检查 —— 那之后我们就要往状态目录里写东西了。
        self.check_identity_leftovers()

        # 注意这个返回值是"这台机器现在有没有可用的密钥"，不是"这次有没有写" ——
        # 重复执行安装器时通常不会再传一遍密钥，见 install_bootstrap_key。
        # 必须把 source 传进去：同版本已安装时 install_release 会跳过解压，
        # 包内那份 bootstrap.key 只能从**下载下来的那个包**里直接读。
        has_bootstrap_key = self.install_bootstrap_key(version, source)

        self.write_config(version)
        self.install_unit(version)
        self.install_enroll_unit(has_bootstrap_key=has_bootstrap_key)
        self.install_admin_unit()
        self.install_autostart()
        self.retire_legacy_service()
        self.repoint_dropins()
        self.start_service()

    def _receipt(self) -> int:
        self.report.section("完成")
        if self.report.dry_run:
            self.report.note("以上为计划，未做任何改动（--dry-run）")
        else:
            self.report.note("共 %d 处改动" % self.report.changes)
            for line in self._status_hints():
                self.report.note(line)
        if self.install_policy.bootstrap_key_policy:
            self.report.note("生效的安装策略：%s" % self.install_policy.describe())
        mode, mode_origin = self.resolve_upgrade_mode()
        self.report.note(
            "自更新模式: %s（%s）"
            % (
                self.effective_upgrade_mode or mode,
                self.effective_upgrade_mode_origin or mode_origin,
            )
        )
        if self.bootstrap_key_replaced:
            self.report.note(
                "注意：机器上原有的注册密钥**已被包内那把替换**（备份就在配置目录里，"
                "文件名带 .replaced- 前缀）。要回退就把它改回 bootstrap.key。"
            )
        if self.bootstrap_key_conflict:
            self._note_conflict_in_receipt()
        return EXIT_OK

    def _status_hints(self) -> List[str]:
        return ["查看状态: systemctl status %s" % SERVICE_NAME,
                "查看日志: journalctl -u %s -n 30" % SERVICE_NAME]

    def _note_conflict_in_receipt(self) -> None:
        """完成回执里再留一句"密钥冲突"。

        这条警告出现在中间那一大段输出里，很容易被刷过去，而它的后果是
        "装好了但注册不上"（服务端说密钥被吊销，看着像代码 bug）。
        """
        self.report.note(
            "注意：机器上原有的统一注册密钥与包内附带的不一致，**没有被覆盖** "
            "（见上面「统一注册密钥」一节）。若注册被拒，请显式重换："
            "install.py --bootstrap-key <新密钥> ..."
        )
