"""卸载。"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Optional, Tuple

from .constants import (
    ADMIN_PATH_UNIT_FILENAME, ADMIN_SCRIPT_NAME, ADMIN_UNIT_FILENAME, BOOTSTRAP_KEY_FILENAME,
    ENROLL_UNIT_FILENAME, EXIT_ERROR, EXIT_OK, HANDOFF_DIRNAME, LEGACY_AUTOSTART_FILENAME,
    LEGACY_UNIT_FILENAMES, MACHINE_UUID_FILENAME,
    PUBLIC_KEY_FILENAME,
    SERVICE_NAME, UNINSTALL_CONFIG_MARKERS, UNINSTALL_PREFIX_MARKERS, UNINSTALL_STATE_MARKERS,
    UNIT_FILENAME,
)
from .helper import (
    HELPER_DIR, SELF_UNINSTALL_PATH, SUDOERS_PATH, VERIFY_TOKEN_PATH, _SELF_UNINSTALL_SCRIPT,
    _VERIFY_TOKEN_SCRIPT, render_uninstall_sudoers, visudo_lint,
)
from .report import InstallError
from .system import (
    _best_effort_unlink, _is_posix_platform, _posix, _user_exists, _which, _write_text_file,
    run,
)


class RemoveSteps:
    @property
    def helper_dir(self) -> Path:
        return Path(self._helper_dir_option) if self._helper_dir_option else HELPER_DIR

    @property
    def self_uninstall_path(self) -> Path:
        return self.helper_dir / SELF_UNINSTALL_PATH.name if self._helper_dir_option else SELF_UNINSTALL_PATH

    @property
    def verify_token_path(self) -> Path:
        return self.helper_dir / VERIFY_TOKEN_PATH.name if self._helper_dir_option else VERIFY_TOKEN_PATH

    @property
    def sudoers_path(self) -> Path:
        return Path(self._sudoers_path_option) if self._sudoers_path_option else SUDOERS_PATH

    def _render_self_uninstall(self) -> str:
        """把自卸载脚本里的 ``@@占位@@`` 换成这台机器的实际布局。"""
        replacements = {
            "@@HELPER_DIR@@": _posix(self.helper_dir),
            "@@PUBLIC_KEY@@": self.options.public_key
            or _posix(self.config_dir / PUBLIC_KEY_FILENAME),
            "@@MACHINE_UUID_FILE@@": _posix(self.config_dir / MACHINE_UUID_FILENAME),
            "@@UNIT_DIR@@": _posix(Path(self.options.unit_dir)),
            "@@UNIT_FILENAME@@": UNIT_FILENAME,
            "@@ENROLL_UNIT_FILENAME@@": ENROLL_UNIT_FILENAME,
            "@@PREFIX@@": _posix(self.prefix),
            "@@CONFIG_DIR@@": _posix(self.config_dir),
            "@@STATE_DIR@@": _posix(self.state_dir),
            "@@SUDOERS_PATH@@": _posix(self.sudoers_path),
        }
        text = _SELF_UNINSTALL_SCRIPT
        for key, value in replacements.items():
            text = text.replace(key, value)
        return text

    def install_uninstall_helper(self) -> None:
        """装"管理端授权 → 机器本地以 root 卸载"所需的辅助件。

        产物（全部 root 拥有、选手改不动）：

        * ``/usr/local/lib/syncoj/self_uninstall.sh``（0755）—— **固定路径**，
          不在 ``current`` 软链下：sudo 的 NOPASSWD 白名单按字面路径匹配
        * ``/usr/local/lib/syncoj/verify_uninstall_token.py``（0644）—— 独立、
          零依赖的验签实现（不 import syncoj_agent：卸载时包可能正在被删）
        * ``/etc/sudoers.d/syncoj-uninstall``（0440）—— 一行 NOPASSWD 规则；
          **写入前必须过 ``visudo -c``**：半个 sudoers 文件会让 sudo 整体不可用。

        权威机器身份由 :meth:`install_machine_uuid` 单独负责（它要更早落盘）。
        """
        self.report.section("远程卸载辅助件")
        if not _is_posix_platform():
            # 目标机是 Linux。开发机/构建机上没有 sudoers/systemd 那套东西，
            # 硬写只会往 C:\usr\local\... 里塞文件 —— 跳过并如实说明。
            self.report.note("非 POSIX 平台，跳过远程卸载辅助件（它们只对 Linux 有意义）")
            return
        if self.report.dry_run:
            self.report.plan(
                "安装 %s、%s 与 %s" % (self.self_uninstall_path, self.verify_token_path, self.sudoers_path)
            )
            return

        try:
            self.helper_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(str(self.helper_dir), 0o755)
            _write_text_file(self.self_uninstall_path, self._render_self_uninstall(), 0o755)
            _write_text_file(self.verify_token_path, _VERIFY_TOKEN_SCRIPT, 0o644)
        except OSError as exc:
            raise InstallError("写入自卸载辅助脚本失败：%s" % exc)

        # sudoers 先落临时文件、过 visudo、再原子改名 —— 校验不通过就删掉临时文件
        # 并让安装失败：一份半截的 sudoers 会让 sudo 整体不可用。
        # 临时文件用 0600：0440 在 Windows 上会置只读位，挡住失败路径的 unlink。
        tmp = self.sudoers_path.parent / (self.sudoers_path.name + ".tmp")
        try:
            _write_text_file(
                tmp, render_uninstall_sudoers(self.run_user, self.self_uninstall_path), 0o600
            )
        except OSError as exc:
            raise InstallError("写入 sudoers 临时文件失败：%s" % exc)

        lint = visudo_lint(tmp)
        if lint is False:
            _best_effort_unlink(tmp)
            raise InstallError(
                "sudoers 文件校验失败（visudo -c）：已放弃安装。\n"
                "  **半个 sudoers 文件会让 sudo 整体不可用** —— 那比装不上严重得多。"
            )
        if lint is None:
            self.report.warn(
                "找不到 visudo，没能校验 sudoers 文件内容（如实说明：不是“校验过了”）"
            )

        try:
            os.replace(str(tmp), str(self.sudoers_path))
            os.chmod(str(self.sudoers_path), 0o440)
        except OSError as exc:
            raise InstallError("落盘 sudoers 文件失败：%s" % exc)

        self.report.action(
            "已安装远程卸载辅助件（%s + sudoers NOPASSWD）" % self.self_uninstall_path
        )
        self.report.note("卸载脚本的路径必须在 current 软链之外，sudo 才匹配得上")

    # ---------------------------------------------------------------- #
    # 卸载
    # ---------------------------------------------------------------- #

    def uninstall(self) -> int:
        """把安装器装到这台机器上的东西**按顺序**卸掉，返回退出码。

        ## 它会删掉哪些凭据（这是"卸载必须 --yes"的全部理由）

        * ``<config-dir>/bootstrap.key`` —— **统一注册密钥**：一张"能注册进这台
          服务端"的通行证。它泄露 = 别人能把任意一台机器注册进来。
        * ``<config-dir>/release-key.pub.json`` —— 升级信任锚（本身不是秘密，
          但删掉之后自更新会整体失效）。
        * ``<state-dir>/credential.json``、``machine_uuid`` —— 本机身份与长期
          凭据，也就是这台机器在服务端那边的"户口"。

        所以默认删除是**不可逆**的：不看一眼就删掉，事后只能重新走一遍注册。

        ## 明确不动的东西

        选手桌面上的下发文件、``/tmp`` 下的临时目录、运行用户的家目录都不属于
        Agent 本身 —— 一个卸载工具顺手删掉学生的作业是灾难性的，所以它们都不在
        删除范围内（结尾会把这几条再明说一遍）。

        ## 幂等

        没装过的机器照样返回成功，并明确说"什么都没做" —— 卸载脚本被重复执行
        是常态（重装之前先清一遍），它不该在那时变成一条错误。
        """
        self.report.section("卸载算衡 Agent")
        self._require_uninstall_confirmation()
        self.resume_relocation()

        # 删目录之前先把"运行账号是不是我建的"读出来 —— 状态目录马上会被删掉。
        # 没有证据（老版本装的机器、或运行账号本来就是人的账号）→ 一律不删账号。
        created_user = self._user_created_by_installer()

        removed = False
        failed = False
        for did, bad in (
            self._uninstall_units(),
            self._uninstall_remote_helper(),
            self._remove_tree(
                self.admin_dir, "root 管理单元代码", (ADMIN_SCRIPT_NAME,)
            ),
            self._remove_tree(
                self.prefix, "安装根目录", UNINSTALL_PREFIX_MARKERS
            ),
            self._remove_tree(
                self.config_dir,
                "配置目录（含统一注册密钥、升级信任锚与机器身份）",
                UNINSTALL_CONFIG_MARKERS,
            ),
            self._uninstall_state(),
            self._remove_legacy_dirs(),
            self._remove_user(created_user),
        ):
            removed = removed or did
            failed = failed or bad

        self.report.section("卸载结果")
        if not removed:
            # 幂等：没装过也**成功**，而且必须明说，否则现场会以为"是不是卡住了"
            self.report.note("这台机器上没有装 Agent，什么都没做")
        elif self.report.dry_run:
            self.report.note("以上为将要卸载的内容（--dry-run，未做任何改动）")
        else:
            self.report.note("已按上面列出的每一项卸载完毕")

        if removed:
            # 这两份就是"卸载必须 --yes"的全部理由：删掉之后只能重新注册/配信任锚
            self.report.note(
                "这条卸载路径涉及两份凭据：%s（统一注册密钥）、%s（升级信任锚）"
                % (
                    self.config_dir / BOOTSTRAP_KEY_FILENAME,
                    self.config_dir / PUBLIC_KEY_FILENAME,
                )
            )
            if not self.options.keep_state:
                self.report.note(
                    "以及本机身份与长期凭据：%s/credential.json、machine_uuid"
                    % _posix(self.state_dir)
                )
        self.report.note(
            "明确未动：选手桌面上的下发文件、/tmp 下的临时目录、运行用户的家目录"
            "都不属于 Agent 本身，未删除。"
        )
        if self.report.dry_run:
            self.report.note("以上为计划，未做任何改动（--dry-run）")
        return EXIT_ERROR if failed else EXIT_OK

    def _require_uninstall_confirmation(self) -> None:
        """卸载前的确认：非交互必须 ``--yes``，交互要把名字原样打一遍。

        ``curl … | sh -s -- --uninstall`` 这种管道里 stdin 不是终端（``input``
        会立刻 EOF），所以**必须**要求 ``--yes``；否则一台机器可能在没人看着的
        时候被拆掉，而删掉的凭据是恢复不了的。

        交互时的规矩跟仓库里"结构性删除要打名字"（服务端 ``require_confirm``）
        一致：不是问"是否确定"，而是**把名字打一遍** —— "是"会被手指肌肉记忆点掉。
        """
        if self.report.dry_run:
            self.report.note("预览模式：只列出将会停止/删除哪些单元与路径，不做任何改动")
            return
        if self.options.yes:
            self.report.note("已确认（--yes）")
            return
        if not sys.stdin.isatty():
            raise InstallError(
                "卸载是**不可逆**操作：会删掉本机凭据（统一注册密钥、本机身份），"
                "删掉之后只能重新注册。当前 stdin 不是终端，无法交互确认 ——\n"
                "  这是不可逆操作，确认请显式加 --yes：\n"
                "  sudo python3 install.py --uninstall --yes"
            )
        # 交互：把名字原样打一遍（见上面 docstring）
        self.report.note(
            "这将删除 Agent、配置目录（含统一注册密钥）与状态目录（含本机凭据）。"
        )
        try:
            answer = input(
                "要卸载的是 Agent「%s」，请把它原样输一遍再确认（输入别的会取消）: "
                % SERVICE_NAME
            )
        except EOFError:
            raise InstallError("读不到确认输入，已取消，未做任何改动")
        if answer.strip() != SERVICE_NAME:
            raise InstallError("确认不匹配，已取消，未做任何改动")
        self.report.note("已确认（手工输入 %s）" % SERVICE_NAME)

    @staticmethod
    def _marker_present(directory: Path, marker: str) -> bool:
        candidate = directory / marker
        # is_symlink 也要看：``current`` 是符号链接，断链时 exists() 会给 False
        return candidate.exists() or candidate.is_symlink()

    def _looks_like_sync_oj(self, path: Path, markers: "Tuple[str, ...]") -> bool:
        """这个目录看起来是不是算衡装出来的？

        空目录算"是" —— 删掉一个空目录没有任何信息损失。非空但不能确认时
        **一律跳过**：``--prefix`` 是用户可覆盖的，把它指到别处时宁可不卸，
        也不能因为"路径长得对"就把人家的目录清了。
        """
        if not path.is_dir():
            return False
        try:
            entries = list(path.iterdir())
        except OSError:
            return False
        if not entries:
            return True
        return any(self._marker_present(path, marker) for marker in markers)

    def _remove_tree(
        self, path: Path, label: str, markers: "Tuple[str, ...]"
    ) -> "Tuple[bool, bool]":
        """删掉一个安装器建的目录。返回 ``(是否删了/会删, 是否出错)``。"""
        self.report.section("删除%s" % label)
        if not path.exists() and not path.is_symlink():
            self.report.skip("%s不存在，跳过：%s" % (label, path))
            return False, False
        if not self._looks_like_sync_oj(path, markers):
            self.report.warn(
                "%s 看起来不是算衡的安装（缺少 %s 之类的标记），"
                "为免误删已跳过：%s" % (label, " / ".join(markers), path)
            )
            return False, False
        if self.report.dry_run:
            self.report.plan("删除 %s" % path)
            return True, False
        try:
            self._delete_tree(path)
        except OSError as exc:
            self.report.warn("删除 %s 失败：%s" % (path, exc))
            return False, True
        self.report.action("已删除 %s" % path)
        return True, False

    @staticmethod
    def _delete_tree(path: Path) -> None:
        shutil.rmtree(str(path))

    def _remove_legacy_dirs(self) -> "Tuple[bool, bool]":
        """0.17.0 之前装、还没搬过的机器：东西还在旧名字的目录里。"""
        removed = failed = False
        for name, old in self.legacy_dirs().items():
            label, markers = {
                "prefix": ("旧安装根目录", UNINSTALL_PREFIX_MARKERS),
                "config_dir": ("旧配置目录", UNINSTALL_CONFIG_MARKERS),
                "state_dir": ("旧状态目录（含本机凭据与日志）", UNINSTALL_STATE_MARKERS + (HANDOFF_DIRNAME,)),
                "admin_dir": ("旧 root 管理单元代码", (ADMIN_SCRIPT_NAME,)),
            }[name]
            if name == "state_dir" and self.options.keep_state:
                self.report.skip("保留状态目录 %s（--keep-state）" % old)
                continue
            did, bad = self._remove_tree(old, label, markers)
            removed, failed = removed or did, failed or bad
        return removed, failed

    def _uninstall_state(self) -> "Tuple[bool, bool]":
        """状态目录：本机凭据与日志都在这里，``--keep-state`` 可以留下它。"""
        if self.options.keep_state:
            self.report.section("状态目录")
            self.report.skip("保留状态目录 %s（--keep-state）" % self.state_dir)
            self.report.note("日志也在这里；要复盘请先把它拷走")
            return False, False
        return self._remove_tree(
            self.state_dir, "状态目录（含本机凭据与日志）", UNINSTALL_STATE_MARKERS
        )

    def _uninstall_units(self) -> "Tuple[bool, bool]":
        """停掉并删掉两个单元：Agent 本体与"以 root 注册一次"的那个。

        单元名一律从 ``UNIT_FILENAME`` / ``ENROLL_UNIT_FILENAME`` 派生（就是
        ``unit_path.name``），不写死字符串 —— 改名时漏掉一处，现场表现是
        "卸载说删了，可开机还在跑"。
        """
        self.report.section("停止并删除 systemd 单元")
        units = [
            self.unit_path,  # algogauge-agent.service
            self.unit_path.parent / ENROLL_UNIT_FILENAME,  # algogauge-agent-enroll.service
            self.unit_path.parent / ADMIN_PATH_UNIT_FILENAME,  # 管理单元的触发器
            # 管理单元本身放最后、**只删文件不 stop**：卸载往往正是它在执行，
            # stop 自己会把这次卸载拦腰截断（oneshot 跑完自然结束）。
            self.unit_path.parent / ADMIN_UNIT_FILENAME,
        ]
        # 0.15.0 之前装的机器：单元还叫旧名字
        units += [path for path in (self.unit_path.parent / name for name in LEGACY_UNIT_FILENAMES) if path.is_file()]
        removed = False
        failed = False
        for unit in units:
            if not unit.is_file():
                self.report.skip("单元不存在，跳过：%s" % unit)
                continue
            removed = True
            if self.report.dry_run:
                self.report.plan("systemctl disable --now %s" % unit.name)
                self.report.plan("删除 %s" % unit)
                continue
            if unit.name.endswith("-admin.service"):
                pass  # 见上：不 stop 自己
            elif _which("systemctl"):
                result = run(["systemctl", "disable", "--now", unit.name], check=False)
                if result == 0:
                    self.report.action("已停止并禁用 %s" % unit.name)
                else:
                    self.report.warn(
                        "systemctl disable --now %s 失败（退出码 %s），继续删单元文件"
                        % (unit.name, result)
                    )
            else:
                self.report.warn("找不到 systemctl，跳过停止/禁用，直接删单元文件")
            try:
                unit.unlink()
            except OSError as exc:
                self.report.warn("删除 %s 失败：%s" % (unit, exc))
                failed = True
                continue
            self.report.action("已删除 %s" % unit)
        # 现场用 systemctl edit 加的覆盖片段，单元没了它们就没有意义
        for name in (UNIT_FILENAME, LEGACY_UNIT_FILENAMES[1]):
            dropins = self.unit_path.parent / (name + ".d")
            if dropins.is_dir() and not self.report.dry_run:
                shutil.rmtree(str(dropins), ignore_errors=True)
        # 正在跑的助手随选手注销结束；它自己不删任何东西
        for path in (self.autostart_path, self.autostart_path.with_name(LEGACY_AUTOSTART_FILENAME)):
            if not path.is_file():
                continue
            removed = True
            if self.report.dry_run:
                self.report.plan("删除 %s" % path)
                continue
            try:
                path.unlink()
                self.report.action("已删除 %s" % path)
            except OSError as exc:
                self.report.warn("删除 %s 失败：%s" % (path, exc))
                failed = True
        if removed and not self.report.dry_run and _which("systemctl"):
            run(["systemctl", "daemon-reload"], check=False)
            self.report.action("已执行 systemctl daemon-reload")
        return removed, failed

    def _uninstall_remote_helper(self) -> "Tuple[bool, bool]":
        """删掉远程卸载的辅助件：sudoers 规则 + ``/usr/local/lib/syncoj/``。

        机器身份（``<config-dir>/machine_uuid``）随配置目录一起删，不在这里重复。
        幂等；辅助目录看起来不是我们的（缺那两个脚本）就跳过 —— 不能因为路径
        同名就把别人的东西删了。
        """
        self.report.section("远程卸载辅助件")
        removed = False
        failed = False

        if self.sudoers_path.is_file():
            removed = True
            if self.report.dry_run:
                self.report.plan("删除 %s" % self.sudoers_path)
            else:
                try:
                    self.sudoers_path.unlink()
                    self.report.action("已删除 %s" % self.sudoers_path)
                except OSError as exc:
                    self.report.warn("删除 %s 失败：%s" % (self.sudoers_path, exc))
                    failed = True
        else:
            self.report.skip("sudoers 规则不存在，跳过：%s" % self.sudoers_path)

        if self.helper_dir.is_dir():
            ours = [
                path
                for path in (self.self_uninstall_path, self.verify_token_path)
                if path.is_file()
            ]
            if not ours:
                self.report.warn(
                    "%s 看起来不是算衡的辅助目录，为免误删已跳过" % self.helper_dir
                )
            else:
                removed = True
                if self.report.dry_run:
                    self.report.plan("删除 %s" % self.helper_dir)
                else:
                    try:
                        shutil.rmtree(str(self.helper_dir))
                        self.report.action("已删除 %s" % self.helper_dir)
                    except OSError as exc:
                        self.report.warn("删除 %s 失败：%s" % (self.helper_dir, exc))
                        failed = True
        else:
            self.report.skip("辅助目录不存在，跳过：%s" % self.helper_dir)

        return removed, failed

    def _remove_user(self, created_user: Optional[str] = None) -> "Tuple[bool, bool]":
        """删运行账号，**只删本安装器建过的那个**；``--keep-user`` 仍然跳过。

        ``--keep-user`` 不再是唯一保险：默认运行账号是"跑安装的那个人自己的
        账号"，误删是灾难级的。所以判据是硬证据 —— 安装时写下的
        :data:`CREATED_USER_MARKER_FILENAME`。没有证据（老版本装的机器、或本来
        就是人的账号）**一律不删**，只在回执里说明。

        **刻意不用 ``userdel -r``**：安装器建账号时是 ``--no-create-home``，
        而 home-dir 恰好被设成了状态目录 —— ``-r`` 会把状态目录（含日志、凭据）
        一起删掉。而且"这个家目录到底是不是安装器建的"在这里也无从确认，
        删别人的数据是不可逆的。
        """
        self.report.section("运行账号")
        if self.options.keep_user:
            self.report.skip("保留运行账号 %s（--keep-user）" % self.run_user)
            return False, False
        if not _user_exists(self.run_user):
            self.report.skip("运行账号不存在，跳过：%s" % self.run_user)
            return False, False
        if created_user != self.run_user:
            self.report.skip(
                "未删除运行账号 %s —— 它不是本安装器建的（只删自己建的账号）"
                % self.run_user
            )
            self.report.note(
                "它是人自己的账号，删掉不可逆。确实要删请手工执行："
                "userdel %s（不会动家目录）" % self.run_user
            )
            return False, False
        if self.report.dry_run:
            self.report.plan(
                "删除运行账号 %s（状态目录里有“是安装器建的”记录；**不删**家目录）"
                % self.run_user
            )
            return True, False
        result = run(["userdel", self.run_user], check=False)
        if result != 0:
            self.report.warn(
                "删除运行账号 %s 失败（退出码 %s），请手工处理" % (self.run_user, result)
            )
            return True, True
        self.report.action("已删除运行账号 %s（安装器建的；未动家目录）" % self.run_user)
        return True, False
