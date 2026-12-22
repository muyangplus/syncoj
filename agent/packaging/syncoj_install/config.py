"""写 ``agent.ini``：服务端地址、公钥、自更新模式。"""

from __future__ import annotations

import configparser
import json
import os
import shutil
from pathlib import Path
from typing import Optional, Tuple

from .constants import (
    BOOTSTRAP_KEY_FILENAME, DEFAULT_SERVER_URL, PUBLIC_KEY_FILENAME, RELEASES_DIR,
    SERVER_URL_FILENAME,
)
from .discovery import discover, machine_id_hint
from .render import render_config
from .rsa import load_public_key
from .system import _posix


class ConfigSteps:
    def write_config(self, version: str) -> None:
        self.report.section("写入配置")

        existing_text = None
        if self.config_path.is_file():
            try:
                existing_text = self.config_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                self.report.warn("读不出已有的配置（%s），按重建处理" % exc)
                existing_text = None

        if existing_text is not None and not self.options.force_config:
            # 已有的配置**一个字节都不动**：里面有现场改过的值。统一改机器配置走
            # 管理端的云控（ADR-0019），整份重建走 --force-config。
            self.report.skip("配置已存在，保持不变: %s" % self.config_path)
            self.report.note("（如需重建请加 --force-config）")
            # 回执要说"盘上实际是什么"，而不是"策略想写什么"
            self.effective_upgrade_mode = self._existing_upgrade_mode(existing_text)
            self.effective_upgrade_mode_origin = "配置文件里现有的值"
            # **内容一个字不改，但属主 / 权限照样收回来**：老安装把它 0600 交给了
            # 当时的运行账号，不改的话选手仍能改它，换了运行账号还会读不到。
            self._protect_config_file()
            return

        server_url, origin = self.resolve_server_url(version)
        self.report.note("服务端地址: %s（%s）" % (server_url, origin))

        public_key = self.install_public_key(version)
        upgrade_mode, mode_origin = self.resolve_upgrade_mode()
        if upgrade_mode != "off" and not public_key:
            # 没有信任锚就验不了签名 —— 写 apply 只会让 Agent 启动时报"没配公钥"。
            # 这里降级成 off 并说清怎么启用（比"写个升不了的模式"诚实）。
            self.report.warn(
                "这个包里没有发布公钥（release-key.pub.json），也没有 --public-key —— "
                "没有信任锚就无法验证升级包签名，本次把 upgrade.mode 写成 off"
                "（来源是%s）。放上发布公钥后重跑安装器即可启用。" % mode_origin
            )
            upgrade_mode, mode_origin = "off", "没有公钥，自动降级"

        self.effective_upgrade_mode = upgrade_mode
        self.effective_upgrade_mode_origin = mode_origin

        content = render_config(
            server_url=server_url,
            verify_tls=not self.options.insecure,
            ca_file=self.options.ca_file or "",
            bootstrap_key_file=_posix(self.config_dir / BOOTSTRAP_KEY_FILENAME),
            state_dir=self.state_dir,
            # deploy_root / scan_roots 是**字符串模板**，可能含 {desktop}/{home}/
            # {player_no}。安装时**只把 `~` 换成 `{home}`**，绝不动 `{desktop}`：
            # 这些模板由 Agent 在运行时按自己那个账号展开（镜像预装时桌面可能还
            # 不存在，安装时探测会固化成错的路径；而 `~` 在这里会被解释成 root 的
            # 家）。systemd 不认 `~`，但单元里本来就不写这些路径。
            deploy_root=self._template_user_paths(self.options.deploy_root),
            scan_roots=self._template_user_paths(self.options.scan_root),
            scan_prefix=self.options.scan_prefix,
            upgrade_mode=upgrade_mode,
            install_root=self.prefix,
            public_key=public_key,
            # 运行账号写进配置：{home} / {desktop} 的展开只有这一个来源，
            # 注册单元（root）与服务（选手账号）读同一份配置得出同一个家目录
            run_user=self.run_user,
        )

        if self.report.dry_run:
            self.report.plan("写入 %s" % self.config_path)
            return

        if content != existing_text:
            self._service_stale = True
        self._write_config_file(self.config_path, content, 0o644)
        self._protect_config_file()
        self.report.action("已写入 %s" % self.config_path)

    def _write_config_file(self, path: Path, content: str, mode: int = 0o600) -> None:
        """原子写入，权限默认 0600。``newline="\\n"`` 必须在（目标机是 Linux）。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as _handle:
            _handle.write(content)
        os.chmod(str(tmp), mode)
        os.replace(str(tmp), str(path))

    @staticmethod
    def _existing_upgrade_mode(text: str) -> Optional[str]:
        """现有配置里的 ``upgrade.mode``；文件坏了或没写就是 ``None``。"""
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read_string(text)
        except configparser.Error:
            return None
        return parser.get("upgrade", "mode", fallback="").strip() or None

    def resolve_server_url(self, version: str) -> "Tuple[str, str]":
        """定出 ``server.url``，返回 ``(地址, 这个地址是哪来的)``。

        四条来源，**按可信度**：

        1. ``--server`` —— 操作员明确说的，永远最优先
        2. 安装包内嵌的 ``server.json`` —— 包是那台服务端自己打的，所以这就是
           它自己知道的地址。这是主路径：装 50 台一个字都不用输
        3. **局域网发现** —— 包没带地址（别处打的包），或者地址变了。应答用发布
           公钥验过签才认
        4. 出厂默认 —— 都没找到。这时**必须说出来**，因为默认值是
           ``127.0.0.1``，而它意味着机器会去连自己

        第 3 条失败时**不退回**一个猜出来的地址：见 :meth:`discover_server_url`。
        """
        if self.options.server:
            return self.options.server.rstrip("/"), "--server"

        embedded = self.bundle_server_url(version)
        if embedded:
            return embedded, "安装包内嵌（服务端自己写的）"

        if self.options.no_discover:
            self.report.warn("已指定 --no-discover，跳过局域网发现")
        else:
            found, reason = self.discover_server_url(version)
            if found:
                return found, "局域网发现（%s）" % reason

        self.report.warn(
            "没能自动确定服务端地址，先用默认值 127.0.0.1 —— "
            "**这台机器会去连自己**，必须改成服务端的真实地址才能注册"
        )
        return DEFAULT_SERVER_URL, "默认值（需要手工改）"

    def bundle_server_url(self, version: str) -> Optional[str]:
        """安装包里内嵌的服务端地址；没有就 ``None``。

        只读不写。来源是打包时 ``build_bundle.py --server-url`` 写的
        ``server.json``（用 ``--from-dir`` 时就是那个目录下的同名文件）。
        """
        for base in (
            self.prefix / RELEASES_DIR / version,
            Path(self.options.from_dir) if self.options.from_dir else None,
        ):
            if base is None:
                continue
            candidate = base / SERVER_URL_FILENAME
            if not candidate.is_file():
                continue
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                self.report.warn("包内 %s 读不出来，忽略：%s" % (candidate, exc))
                continue
            # 合法 JSON 不等于合法内容：这个文件是人/脚本写的，也能被工具改坏。
            # 少这一句 `isinstance`，一个 `[]` 就会让安装器当场抛 AttributeError。
            if not isinstance(payload, dict):
                self.report.warn("包内 %s 不是对象，忽略" % candidate)
                continue
            url = str(payload.get("url") or "").strip()
            if url.startswith(("http://", "https://")):
                return url.rstrip("/")
            self.report.warn("包内 %s 里的地址不像话，忽略：%r" % (candidate, url))
        return None

    def discover_server_url(self, version: str) -> "Tuple[Optional[str], str]":
        """在局域网里问一次。返回 ``(地址 或 None, 说明)``。

        **验签用的公钥来自包本身**（那份复制到 ``<config-dir>`` 的信任锚），
        所以"应答是不是这台服务端发的"有据可依。没有公钥就**不问** —— 分不出
        "服务端"和"局域网里随便一个应答者"时，宁可让人去手填地址。

        歧义（两个都验得过）时也**不猜**：猜错的表现是"代码交上去了但成绩是空的"，
        现场看不出来。
        """
        public_key_path = self.prefix / RELEASES_DIR / version / PUBLIC_KEY_FILENAME
        if not public_key_path.is_file():
            return None, "机器上没有发布公钥，无法验证应答来源"

        key = load_public_key(public_key_path)
        if key is None:
            return None, "发布公钥读不出来"

        if self.report.dry_run:
            self.report.plan("在局域网里寻找服务端（UDP 广播）")
            return None, "预览模式不真的发探测"

        targets = None
        if self.options.discover_address:
            targets = [self.options.discover_address]
        outcome = discover(
            key,
            timeout=self.options.discover_timeout,
            machine_id=machine_id_hint(),
            targets=targets,
        )
        if outcome.url:
            return outcome.url, "在局域网里问到的"
        if outcome.ambiguous:
            self.report.warn(outcome.explain())
        return None, outcome.explain()

    def install_public_key(self, version: str) -> str:
        """把升级公钥放到机器上，返回 ``agent.ini`` 里 ``public_key`` 该写的路径。

        三种来源，优先级从高到低：

        1. ``--public-key <路径>`` —— 操作员明确指定，**原样写进配置**，我们不搬动它
           （生产上这通常是运维自己发到 ``/etc/syncoj/`` 的那份）
        2. 安装包自带 ``release-key.pub.json`` —— 由 ``build_bundle.py`` 从仓库
           ``.key/`` 打进去的。复制到 ``<config-dir>/`` 并把配置指向这份副本
        3. 都没有 → 空串 → 没有信任锚，自更新装不起来（``upgrade.mode`` 写的是
           apply，但 Agent 会在启动时报"没配公钥"——那是对的，别让它静默以为能升）

        第 2 步为什么要**复制出**版本目录，而不是直接指向包里的那份：版本目录
        （``releases/<版本>/``）是会被清理的，而公钥是信任锚 —— 指向它意味着某天
        清理旧版本会顺手把签名验证整体废掉，而那时没人会想到是删旧版本删出来的。
        """
        if self.options.public_key:
            return self.options.public_key

        source = self.prefix / RELEASES_DIR / version / PUBLIC_KEY_FILENAME
        if not source.is_file():
            return ""

        target = self.config_dir / PUBLIC_KEY_FILENAME
        if self.report.dry_run:
            self.report.plan("安装升级公钥 %s → %s" % (source, target))
            return _posix(target)

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.is_file() or target.read_bytes() != source.read_bytes():
                self._service_stale = True
            shutil.copyfile(str(source), str(target))
            os.chmod(str(target), 0o644)
        except OSError as exc:
            self.report.warn("安装升级公钥失败：%s（自更新会保持关闭）" % exc)
            return ""

        self.report.action("已安装升级公钥 %s" % target)
        self.report.note("它是信任锚，随安装包一起来的 —— 不需要手工从服务端拷")
        return _posix(target)

    def _protect_config_file(self) -> None:
        """``agent.ini`` 归 root、0644：运行账号**读得到、改不了**。

        注册单元以 root 读这份文件，再把统一注册密钥发给里面写的 ``server.url`` ——
        属主是选手的话，把地址改成自己的就能骗走那把钥匙。Agent 从不写它。

        由此推出一条必须记住的性质：**这份文件对机器上的所有账号可读**，
        密钥、长期有效的凭据绝不该放进来。
        """
        if self.report.dry_run:  # pragma: no cover - dry_run 在上面就 return 了
            return
        try:
            # 先放开读权限：下一步 chown 失败时，运行账号至少还读得到自己的配置
            os.chmod(str(self.config_path), 0o644)
            shutil.chown(str(self.config_path), user="root", group="root")
        except (OSError, LookupError) as exc:
            # 不致命（非 root 演练时必然失败），但必须说出来：静默跳过等于选手仍能改配置
            self.report.warn(
                "无法把 %s 设成 root 所有、0644：%s\n"
                "  请手工执行：chown root:root %s && chmod 0644 %s"
                % (self.config_path, exc, self.config_path, self.config_path)
            )
