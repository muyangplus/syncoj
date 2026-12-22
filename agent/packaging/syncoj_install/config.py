"""写 ``agent.ini``：服务端地址、公钥、逐键的安装策略。"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .constants import (
    BOOTSTRAP_KEY_FILENAME, CONFIG_POLICY_FORCE, CONFIG_POLICY_KEEP, CONFIG_SNAPSHOT_FILENAME,
    DEFAULT_SERVER_URL, PUBLIC_KEY_FILENAME, RELEASES_DIR,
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
            # 教师很可能已经改过扫描目录。**默认一个字节都不动**（config_policy
            # 全部 keep）—— 想改某个键，得由策略或 --force-config 明确说了算。
            actions = self._config_policy_actions()
            if not actions:
                self.report.skip("配置已存在，保持不变: %s" % self.config_path)
                self.report.note(
                    "（如需重建请加 --force-config；包内 config_policy 也可以逐键指定 "
                    "keep / default / force）"
                )
                # 回执要说"盘上实际是什么"，而不是"策略想写什么"
                existing_values, _ = self._parse_ini_text(existing_text)
                self.effective_upgrade_mode = existing_values.get("upgrade.mode")
                self.effective_upgrade_mode_origin = "配置文件里现有的值"
                # **内容一个字不改，但属主/权限必须跟当前运行账号对齐。**
                # 运行账号可能换了（旧的专用 syncoj → 跑安装的那个人，或反过来），
                # 而这份文件当初是 chown 给**上一个**账号的 0600 —— 不重设的话新账号
                # 读不到自己的配置，服务里就是一个
                # `PermissionError: '/etc/syncoj/agent.ini'` 然后无限重启。
                self._restrict_config_to_run_user()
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

        if existing_text is not None and not self.options.force_config:
            # 逐键三态：只动策略点名、且确实该动的键，注释与其它键原样保留
            merged, changed = self._merge_config_policy(existing_text, content)
            if changed:
                self.report.action(
                    "按安装策略更新配置：%s" % "、".join(sorted(changed))
                )
                content = merged
            else:
                self.report.skip("策略点名的键都没有变化（都被人改过或没指定）")
                content = existing_text

        if self.report.dry_run:
            self.report.plan("写入 %s" % self.config_path)
            self.report.plan(
                "同时保存一份「我们上次写的」快照 → %s（config_policy=default 靠它判断）"
                % (self.config_dir / CONFIG_SNAPSHOT_FILENAME)
            )
            return

        if content != existing_text:
            self._service_stale = True
        self._write_config_file(self.config_path, content)
        self._restrict_config_to_run_user()
        self._write_config_snapshot(content)
        self.report.action("已写入 %s" % self.config_path)
        if existing_text is None or self.options.force_config:
            self.report.note(
                "后续重装会以「上次由安装器写下的值」为基准判断哪些键还没被人改过 "
                "（见 config_policy）"
            )

    def _write_config_file(self, path: Path, content: str) -> None:
        """原子写入 + 0600。``newline="\\n"`` 必须在（目标机是 Linux）。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as _handle:
            _handle.write(content)
        # 临时文件先给 0600，避免在 replace 之前有一瞬间是宽权限
        os.chmod(str(tmp), 0o600)
        os.replace(str(tmp), str(path))

    def _write_config_snapshot(self, content: str) -> None:
        """把**这次写进去的**内容存成快照，供下次 ``config_policy=default`` 判断
        "这个键有没有被人改过"（快照缺失 → 按"人可能改过"处理，即保留）。"""
        snapshot = self.config_dir / CONFIG_SNAPSHOT_FILENAME
        try:
            self._write_config_file(snapshot, content)
        except OSError as exc:
            self.report.warn(
                "保存配置快照失败：%s（下次 default 档会按「可能被人改过」处理，即保留）"
                % exc
            )
            return
        self.report.note("已保存配置快照 %s" % snapshot)

    def _config_policy_actions(self) -> "Dict[str, str]":
        """策略里真正要处理的键（去掉 ``keep``）：``section.key`` -> default/force。"""
        return {
            key: action
            for key, action in self.install_policy.config_policy.items()
            if action != CONFIG_POLICY_KEEP
        }

    @staticmethod
    def _parse_ini_text(text: str) -> "Tuple[dict, dict]":
        """把 INI 文本解析成 ``(键值, 位置)``。

        ``位置`` 用来把改动写回**原文件**（保留注释与顺序）。键名一律小写 ——
        INI 的键名大小写不敏感，而策略里的键名是 ``section.key`` 这种小写形式。
        """
        import configparser

        parser = configparser.ConfigParser()
        parser.optionxform = str.lower
        try:
            parser.read_string(text)
        except configparser.Error:
            return {}, {}
        values: Dict[str, str] = {}
        positions: Dict[str, int] = {}
        section = ""
        for index, line in enumerate(text.splitlines()):
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                section = stripped[1:-1].strip().lower()
                continue
            if not section or "=" not in stripped or stripped.startswith((";", "#")):
                continue
            key = stripped.split("=", 1)[0].strip().lower()
            dotted = "%s.%s" % (section, key)
            values[dotted] = parser.get(section, key, fallback="").strip()
            positions.setdefault(dotted, index)
        return values, positions

    def _merge_config_policy(
        self, existing_text: str, rendered: str
    ) -> "Tuple[str, List[str]]":
        """按策略把**新渲染的配置**里的值逐键合进**现有配置**。

        返回 ``(最终文本, 实际改动的键)``。语义：

        * ``keep``    —— 不碰（策略没提到的键一律是它）
        * ``default`` —— 只更新"没人动过"的键：文件里没有这个键，或者它的值等于
          快照里那份（= 上次由安装器写下的值）。快照缺失 → 当作"人可能改过" → 保留。
        * ``force``   —— 无条件写成新值

        **状态与凭据文件不在本方法的作用域里**（它们不走 agent.ini），这一条不设开关。
        """
        actions = self._config_policy_actions()
        if not actions:
            return existing_text, []

        existing_values, positions = self._parse_ini_text(existing_text)
        new_values, _ = self._parse_ini_text(rendered)
        snapshot_path = self.config_dir / CONFIG_SNAPSHOT_FILENAME
        snapshot_values: Dict[str, str] = {}
        if snapshot_path.is_file():
            try:
                snapshot_values, _ = self._parse_ini_text(
                    snapshot_path.read_text(encoding="utf-8")
                )
            except (OSError, UnicodeDecodeError):
                snapshot_values = {}

        changed: List[str] = []
        updates: Dict[str, Tuple[str, str]] = {}  # dotted -> (section, value)
        for dotted, action in actions.items():
            section, _, key = dotted.partition(".")
            if dotted not in new_values:
                # 新配置里都没有这个键 —— 策略点名了一个不存在的键，说清楚
                self.report.warn("安装策略点名的键在新配置里不存在：%s（已忽略）" % dotted)
                continue
            value = new_values[dotted]
            if action == CONFIG_POLICY_FORCE:
                pass
            else:  # default
                if dotted in existing_values and dotted not in snapshot_values:
                    # 快照缺失（老机器）或这个键没写进过快照 → 按"人可能改过"处理
                    continue
                if (
                    dotted in existing_values
                    and dotted in snapshot_values
                    and existing_values[dotted] != snapshot_values[dotted]
                ):
                    # 值被人改过 → 不覆盖（default 的全部意义所在）
                    continue
            if existing_values.get(dotted) == value and dotted in existing_values:
                continue
            updates[dotted] = (section, value)
            changed.append(dotted)

        if not updates:
            return existing_text, []

        lines = existing_text.splitlines()
        appended: Dict[str, List[str]] = {}
        for dotted, (section, value) in updates.items():
            index = positions.get(dotted)
            if index is not None:
                original = lines[index]
                prefix = original[: len(original) - len(original.lstrip())]
                lines[index] = "%s%s = %s" % (prefix, dotted.split(".", 1)[1], value)
            else:
                appended.setdefault(section, []).append(
                    "%s = %s" % (dotted.split(".", 1)[1], value)
                )

        text = "\n".join(lines)
        if not text.endswith("\n"):
            text += "\n"
        for section, entries in appended.items():
            if self._section_exists(text, section):
                text = self._insert_into_section(text, section, entries)
            else:
                text += "\n[%s]\n%s\n" % (section, "\n".join(entries))
        return text, changed

    @staticmethod
    def _section_exists(text: str, section: str) -> bool:
        return any(
            line.strip().lower() == "[%s]" % section for line in text.splitlines()
        )

    @staticmethod
    def _insert_into_section(text: str, section: str, entries: "List[str]") -> str:
        """把 ``entries`` 追加到该 section 的末尾（下一个 section 头之前）。"""
        lines = text.splitlines()
        header = "[%s]" % section
        start = None
        for index, line in enumerate(lines):
            if line.strip().lower() == header.lower():
                start = index
                break
        if start is None:  # pragma: no cover - 调用方刚判过
            return text
        end = len(lines)
        for index in range(start + 1, len(lines)):
            stripped = lines[index].strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                end = index
                break
        new_lines = lines[:end] + entries + lines[end:]
        out = "\n".join(new_lines)
        if not out.endswith("\n"):
            out += "\n"
        return out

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

    def _restrict_config_to_run_user(self) -> None:
        """把配置文件交给**运行 Agent 的那个用户**，别人（包括 root 之外的所有人）读不到。

        这里必须 chown，不能只 chmod：安装器是 root 跑的，文件默认属主是 root，
        `0640` 给的是 **root 组**的读权限。而 systemd 单元里写的是
        `User=<选手登录用户>` —— 那个用户既不是 root 也不在 root 组，
        结果是 **Agent 读不到自己的配置，装完起不来**。

        `0600` 而不是 `0640`：这份文件里没有密钥（密钥在单独一份 root 只读的文件
        里），但也没有任何其他账号需要读它 —— 收紧权限没有代价。

        由此推出一条必须记住的性质：**`agent.ini` 对选手登录账号是可读的**。
        所以共享密钥、长期有效的凭据这类东西，绝不该放在这个文件里 ——
        学生账号能读到镜像里的每一个文件。
        """
        if self.report.dry_run:  # pragma: no cover - dry_run 在上面就 return 了
            return
        try:
            shutil.chown(str(self.config_path), user=self.run_user)
        except (OSError, LookupError) as exc:
            # 用户不存在（--skip-user）或没有权限时不致命，但必须说出来：
            # 静默跳过会让"装完起不来"变成一道需要现场排查的谜题
            self.report.warn(
                "无法把 %s 的属主改为 %s：%s\n"
                "  Agent 以该用户运行，读不到配置就会启动失败。"
                "请手工执行：chown %s %s"
                % (self.config_path, self.run_user, exc, self.run_user, self.config_path)
            )
            return
        try:
            os.chmod(str(self.config_path), 0o600)
        except OSError as exc:
            self.report.warn("无法收紧 %s 的权限：%s" % (self.config_path, exc))
