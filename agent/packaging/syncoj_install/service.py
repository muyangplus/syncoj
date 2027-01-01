"""Agent 服务单元与注册单元。"""

from __future__ import annotations

from pathlib import Path

from .constants import (
    ADMIN_SCRIPT_NAME, AUTOSTART_DIR, AUTOSTART_FILENAME, DEFAULT_UNIT_DIR, ENROLL_UNIT_FILENAME,
    LEGACY_AUTOSTART_FILENAME, LEGACY_SERVICE_NAME, LEGACY_UNIT_FILENAMES, SERVICE_NAME,
)
from .render import render_autostart, render_enroll_unit, render_unit
from .system import _posix, _read_text_or_none, _service_active, _which, _write_text_file, run


class ServiceSteps:
    def install_unit(self, agent_version: str) -> None:
        self.report.section("注册 systemd 单元")

        if self.options.skip_service:
            self.report.skip("跳过 systemd 配置（--skip-service）")
            return

        content = render_unit(
            prefix=self.prefix,
            config_path=self.config_path,
            state_dir=self.state_dir,
            deploy_root=self.deploy_root,
            scan_roots=self.options.scan_root,
            run_user=self.run_user,
            python=self.options.python or "/usr/bin/python3",
            unit_dir=self.unit_path.parent,
            helper_dir=self.helper_dir,
            sudoers_dir=self.sudoers_path.parent,
            boot_guard=self._boot_guard_command(),
        )

        existing = None
        if self.unit_path.is_file():
            try:
                existing = self.unit_path.read_text(encoding="utf-8")
            except OSError:
                existing = None

        if existing == content:
            self.report.skip("systemd 单元已是最新: %s" % self.unit_path)
        elif self.report.dry_run:
            self.report.plan("写入 %s" % self.unit_path)
        else:
            self.unit_path.parent.mkdir(parents=True, exist_ok=True)
            # 和 agent.ini 同理：systemd 单元文件里多一个 \r 会直接解析失败
            with self.unit_path.open("w", encoding="utf-8", newline="\n") as _handle:
                _handle.write(content)
            self._service_stale = True
            self.report.action("已写入 %s" % self.unit_path)

            if _which("systemctl"):
                run(["systemctl", "daemon-reload"], check=False)
                run(["systemctl", "enable", SERVICE_NAME], check=False)
                self.report.action("已启用开机自启")
            else:
                self.report.warn("找不到 systemctl，请手工启用服务")

    @property
    def autostart_path(self) -> Path:
        # 单元目录被指到别处（测试与定制）时跟着走，不去写真机器的 /etc/xdg
        units = self.unit_path.parent
        base = AUTOSTART_DIR if _posix(units) == DEFAULT_UNIT_DIR else units.parent / "autostart"
        return base / AUTOSTART_FILENAME

    def install_autostart(self) -> None:
        """桌面助手的自动启动项。没有桌面的机器上它只是一个没人读的文件。"""
        self.report.section("桌面助手")
        if self.options.skip_service:
            self.report.skip("跳过桌面助手（--skip-service）")
            return
        path = self.autostart_path
        legacy = path.with_name(LEGACY_AUTOSTART_FILENAME)
        if legacy.is_file():
            if self.report.dry_run:
                self.report.plan("删除 %s" % legacy)
            else:
                legacy.unlink()  # 两份都在的话，登录一次会起两个助手
        text = render_autostart(self.prefix, self.config_path, self.options.python or "/usr/bin/python3")
        if _read_text_or_none(path) == text:
            self.report.skip("自动启动项已是最新: %s" % path)
        elif self.report.dry_run:
            self.report.plan("写入 %s" % path)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_text_file(path, text, 0o644)
            self.report.action("已写入 %s" % path)
            self.report.note("%s 下次登录桌面后，管理端才能在这台机器上打开网页与程序" % self.run_user)

    def install_enroll_unit(self, has_bootstrap_key: bool) -> None:
        """装"以 root 身份注册一次"的单元。

        注册只有这一条路：密钥是 root 只读的，而 Agent 服务以选手身份运行、
        读不到它。所以必须有一个 root 身份的一次性单元把凭据换回来。

        没有密钥时**不留**这个单元：它会每次开机失败一次，把 journal 刷脏，
        而真正的问题是"这台机器没有密钥，注册不了"。装密钥之后再跑一遍安装器
        即可 —— 那时它会自己补上。

        写完单元要**顺手 start 一次**（见 ``_activate_enroll_unit``）：只
        ``enable`` 等于"登记下次开机再注册"，本轮装机不注册 —— 现场就是这么
        变成"机器一直没注册上、而那个单元看起来从没跑过"的。
        """
        self.enroll_unit_path = self.unit_path.parent / ENROLL_UNIT_FILENAME
        self.report.section("注册单元")

        if self.options.skip_service:
            # "不碰 systemd" 对两个单元一视同仁。曾经只管主单元：--skip-service
            # 跑下来，注册单元照样写进单元目录、还会去 systemctl start。
            self.report.skip("跳过注册单元（--skip-service）")
            return

        if not has_bootstrap_key:
            # 没有密钥就没有注册可做。留一个永远失败的单元只会掩盖真正的问题。
            self._remove_enroll_unit()
            self.report.skip("没有统一密钥，装不出注册单元")
            self.report.note(
                "拿到密钥后重跑安装器：install.py --bootstrap-key <密钥> ..."
            )
            return

        content = render_enroll_unit(
            admin_script=self.admin_dir / ADMIN_SCRIPT_NAME,
            config_path=self.config_path,
            state_dir=self.state_dir,
            run_user=self.run_user,
            python=self.options.python or "/usr/bin/python3",
        )

        existing = None
        if self.enroll_unit_path.is_file():
            try:
                existing = self.enroll_unit_path.read_text(encoding="utf-8")
            except OSError:
                existing = None

        if existing == content:
            self.report.skip("注册单元已是最新: %s" % self.enroll_unit_path)
        elif self.report.dry_run:
            self.report.plan("写入 %s" % self.enroll_unit_path)
        else:
            self.enroll_unit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.enroll_unit_path.open("w", encoding="utf-8", newline="\n") as _handle:
                _handle.write(content)
            self.report.action("已写入 %s" % self.enroll_unit_path)

        if not _which("systemctl"):
            self.report.warn(
                "找不到 systemctl，请手工启用并执行 %s" % ENROLL_UNIT_FILENAME
            )
            return
        if self.report.dry_run:
            self.report.plan("启用并执行 %s（现场把本机注册上）" % ENROLL_UNIT_FILENAME)
            return

        self._install_admin_script()
        # 即使单元内容没变也要走这一步：上一次可能正好卡在 start 上（现场就是），
        # 重跑安装器就是"把注册再试一次"的正常手段。
        self._activate_enroll_unit()

    def _activate_enroll_unit(self) -> None:
        """``daemon-reload`` + ``enable`` + **立刻 start** 注册单元。

        ``start`` 是这里的关键：``enable`` 只写了个"开机自启"的软链，本轮装机
        不会去执行它。现场就栽在这儿 —— 机器一直没注册上，而 ``systemctl status``
        里那个注册单元显示 ``inactive (dead)``，看起来"没事"（``Type=oneshot``
        没执行过就是这个状态）。

        装完顺手跑掉，凭据当场就有，Agent 一启动就能同步；失败也**如实报告**并
        给出可手工复现的下一步，而不是只说一句"已启用"。
        """
        run(["systemctl", "daemon-reload"], check=False)
        run(["systemctl", "enable", ENROLL_UNIT_FILENAME], check=False)
        if getattr(self, "_handoff_in_progress", False):
            # root 管理单元执行升级时：机器早就注册过了（请求就是它交来的），不必当场跑。
            # 服务端连不上时，注册单元自带的重试会把管理单元挂住两分钟。
            self.report.action("已启用 %s（升级时不当场执行）" % ENROLL_UNIT_FILENAME)
            return
        # 上次失败留下的 failed 状态并不挡 start，但清掉它日志更好读
        run(["systemctl", "reset-failed", ENROLL_UNIT_FILENAME], check=False)
        if run(["systemctl", "start", ENROLL_UNIT_FILENAME], check=False) == 0:
            self.report.action(
                "已启用并执行 %s（本机注册完成）" % ENROLL_UNIT_FILENAME
            )
            return

        # 单元内部已经自己重试过几轮（见 render_enroll_unit），到这里就是真失败了。
        self.report.warn("本机还没注册上：%s 执行失败" % ENROLL_UNIT_FILENAME)
        self.report.note(
            "看原因: journalctl -u %s -n 50 --no-pager" % ENROLL_UNIT_FILENAME
        )
        self.report.note(
            "手工再来一次: systemctl reset-failed %s && systemctl start %s"
            % (ENROLL_UNIT_FILENAME, ENROLL_UNIT_FILENAME)
        )

    def _remove_enroll_unit(self) -> None:
        if not self.enroll_unit_path.is_file() or self.report.dry_run:
            return
        try:
            if _which("systemctl"):
                run(["systemctl", "disable", ENROLL_UNIT_FILENAME], check=False)
            self.enroll_unit_path.unlink()
            self.report.action("已删除不再需要的注册单元")
        except OSError as exc:
            self.report.warn("删除注册单元失败：%s" % exc)

    def retire_legacy_service(self) -> None:
        """停掉并删掉旧名字的单元（ADR-0025）。

        放在新单元都写好之后、启动之前：前面任何一步失败，机器上还是旧单元在跑。
        两套单元同时在跑会有两个 Agent 抢同一份凭据，所以停不掉也照样删文件。
        """
        if self.options.skip_service:
            return
        unit_dir = self.unit_path.parent
        old = [name for name in LEGACY_UNIT_FILENAMES if (unit_dir / name).is_file()]
        if not old:
            return
        self.report.section("旧名字的单元")
        if self.report.dry_run:
            self.report.plan("停掉并删除 %s" % "、".join(old))
            return
        # 现场改过的覆盖片段（systemctl edit）跟着过来
        dropins = unit_dir / (LEGACY_SERVICE_NAME + ".service.d")
        moved = unit_dir / (SERVICE_NAME + ".service.d")
        try:
            if dropins.is_dir() and not moved.exists():
                dropins.rename(moved)
                self.report.action("已把 %s 移到 %s" % (dropins, moved))
        except OSError as exc:
            self.report.warn("没能移动 %s：%s" % (dropins, exc))
        for name in old:
            if _which("systemctl"):
                run(["systemctl", "disable", "--now", name], check=False)
            try:
                (unit_dir / name).unlink()
                self.report.action("已删除 %s" % name)
            except OSError as exc:
                self.report.warn("删除 %s 失败：%s" % (name, exc))
        if _which("systemctl"):
            run(["systemctl", "daemon-reload"], check=False)
            run(["systemctl", "reset-failed"] + old, check=False)
        self._service_stale = True

    def start_service(self) -> None:
        """拉起服务；代码、配置、单元、密钥都没变且服务在跑时**不重启**。

        重跑安装器是常态（补密钥、核对状态），无条件重启会让机器无谓地掉线一次。
        root 管理单元执行升级时总是重启：Agent 交出请求后等的就是这一下。
        """
        if self.options.skip_service or self.report.dry_run:
            return
        if not _which("systemctl"):
            self.report.warn("找不到 systemctl，请手工启动服务")
            return

        self.report.section("启动服务")
        stale = self._service_stale or getattr(self, "_handoff_in_progress", False)
        if not stale and _service_active(SERVICE_NAME):
            self.report.skip("%s 在运行且内容没有变化，不重启" % SERVICE_NAME)
            self.report.note("手工改过 agent.ini 要生效：systemctl restart %s" % SERVICE_NAME)
            return
        action = "restart" if stale else "start"
        # 先清掉启动计数，这一次启动从零数起。计数不清的话，5 分钟内装机、升级几次就会撞上
        # StartLimitBurst：systemd 不再拉起，启动守卫数不到第 3 次，坏版本也就回滚不了。
        # 245 / 249 在 daemon-reload 时会顺带清零，255 起不会（Ubuntu 24.04 / 26.04 实测）。
        run(["systemctl", "reset-failed", SERVICE_NAME], check=False)
        result = run(["systemctl", action, SERVICE_NAME], check=False)
        if result == 0:
            self.report.action("已 %s %s" % (action, SERVICE_NAME))
            # `systemctl start` 返回 0 只代表进程被拉起来了（Type=simple），
            # 它随后立刻退出时会一直 auto-restart。把排查入口写在回执里，
            # 现场就不用猜"服务到底起没起来"。
            self.report.note(
                "若状态一直是 activating (auto-restart)，先看 "
                "'journalctl -u %s -n 30'：多半是沙箱路径不存在（226/NAMESPACE）"
                "或配置有问题" % SERVICE_NAME
            )
        else:
            self.report.warn(
                "systemctl %s 失败（退出码 %s）。先看 'journalctl -u %s -n 30' —— "
                "如果状态是 activating (auto-restart)，多半是单元里的沙箱路径在"
                "真机上不存在（226/NAMESPACE）或配置有问题"
                % (action, result, SERVICE_NAME)
            )
