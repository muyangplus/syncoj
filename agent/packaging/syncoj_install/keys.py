"""统一注册密钥与安装策略的来源。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tarfile
import time
from pathlib import Path
from typing import Optional, Tuple

from .constants import (
    BOOTSTRAP_KEY_FILENAME, BOOTSTRAP_KEY_POLICY_REPLACE, DEFAULT_UPGRADE_MODE,
    POLICY_JSON_FILENAME, POLICY_KEY_BOOTSTRAP_KEY, POLICY_KEY_CONFIG, POLICY_KEY_UPGRADE_MODE,
    RELEASES_DIR, REPLACED_KEY_PREFIX,
)
from .policy import InstallPolicy, parse_install_policy


class KeySteps:
    def _write_bootstrap_key(self, raw: str) -> bool:
        """把统一密钥内容落成 ``<config-dir>/bootstrap.key``，0600 且属主 root。

        **先建成 0600 再写内容**：反过来的话，从"文件出现"到"chmod 收紧"之间会
        有一瞬间是宽权限，而这份密钥能注册整间机房。返回 False 表示没写成功。
        """
        target = self.config_dir / BOOTSTRAP_KEY_FILENAME
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # 先建成 0600 再写内容，避免有一瞬间是宽权限
            target.touch(mode=0o600, exist_ok=True)
            os.chmod(str(target), 0o600)
            with target.open("w", encoding="utf-8", newline="\n") as _handle:
                _handle.write(raw + "\n")
        except OSError as exc:
            self.report.warn("写入 %s 失败：%s" % (target, exc))
            return False

        # 明确把属主钉成 root：安装器可能以普通用户加 sudo 跑，
        # 而这份文件必须只有 root 读得到
        try:
            shutil.chown(str(target), user="root", group="root")
        except (OSError, LookupError) as exc:
            # 用户不存在（非 Linux 上测试）不算致命，但要说出来：
            # 静默留一份属主不对的密钥，等于把"能注册整间机房"的钥匙交出去
            self.report.warn(
                "无法把 %s 的属主改为 root:root：%s\n"
                "  请手工执行：chown root:root %s && chmod 0600 %s"
                % (target, exc, target, target)
            )

        self._service_stale = True
        self.report.action("已写入 %s（0600，属主 root）" % target)
        self.report.note("密钥能注册整间机房，所以只给 root 读 —— 不要放进 agent.ini")
        return True

    def _read_bundled_policy(self, source: Optional[Path]) -> Optional[dict]:
        """从**这次拿到的本地来源**顶层读安装策略 JSON。

        找法刻意宽一点：先认 ``install_policy.json``，再认任何顶层 ``*.json`` ——
        只挑那三个冻结的键，别的键一律不看。名字猜错会让策略**静默不生效**，
        而那是这类集成最容易踩、又最难发现的坑。

        与包内密钥一样：**只读本地来源，绝不为它联网**。
        """
        if source is None:
            return None
        path = Path(source)

        if path.is_dir():
            candidates = sorted(
                [p for p in path.glob("*.json") if p.is_file()],
                key=lambda p: (p.name != POLICY_JSON_FILENAME, p.name),
            )
            for candidate in candidates:
                try:
                    text = candidate.read_text(encoding="utf-8")
                    data = json.loads(text)
                except (OSError, UnicodeDecodeError, ValueError) as exc:
                    self.report.warn("包内 %s 读不出来，忽略：%s" % (candidate, exc))
                    continue
                if isinstance(data, dict) and self._has_policy_keys(data):
                    return data
            return None

        if not path.is_file():
            return None

        try:
            with tarfile.open(str(path), mode="r:*") as archive:
                members = [
                    m
                    for m in archive.getmembers()
                    # 契约：tar 根目录下的 <名字>.json；`./` 前缀也认
                    if m.isfile()
                    and m.name.lstrip("./").count("/") == 0
                    and m.name.endswith(".json")
                ]
                members.sort(key=lambda m: (m.name != POLICY_JSON_FILENAME, m.name))
                for member in members:
                    handle = archive.extractfile(member)
                    if handle is None:  # pragma: no cover - 上面已确认是普通文件
                        continue
                    with handle:
                        payload = handle.read(64 * 1024)
                    try:
                        data = json.loads(payload.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        self.report.warn("包内 %s 不是合法 JSON，忽略：%s" % (member.name, exc))
                        continue
                    if isinstance(data, dict) and self._has_policy_keys(data):
                        return data
        except (tarfile.TarError, OSError) as exc:
            self.report.warn("从安装包里读安装策略失败，忽略：%s" % exc)
        return None

    @staticmethod
    def _has_policy_keys(data: dict) -> bool:
        return any(
            key in data
            for key in (POLICY_KEY_BOOTSTRAP_KEY, POLICY_KEY_CONFIG, POLICY_KEY_UPGRADE_MODE)
        )

    def load_install_policy(self, source: Optional[Path]) -> InstallPolicy:
        """定下这次装机生效的安装策略。

        优先级（高 → 低）：**服务端台账 > 包内策略文件 > 模板默认**。

        为什么台账优先：``--from-server`` 时台账是这台服务端**现在**的说法，
        而包可能是几天前打的 —— 装的时候应该听服务端的。
        """
        from_bundle = self._read_bundled_policy(source)
        from_ledger = self.ledger if isinstance(self.ledger, dict) else None

        merged: dict = {}
        origin_parts = []
        if from_bundle:
            merged.update(
                {
                    key: value
                    for key, value in from_bundle.items()
                    if key
                    in (
                        POLICY_KEY_BOOTSTRAP_KEY,
                        POLICY_KEY_CONFIG,
                        POLICY_KEY_UPGRADE_MODE,
                    )
                }
            )
            origin_parts.append("包内策略")
        if from_ledger and self._has_policy_keys(from_ledger):
            merged.update(
                {
                    key: value
                    for key, value in from_ledger.items()
                    if key
                    in (
                        POLICY_KEY_BOOTSTRAP_KEY,
                        POLICY_KEY_CONFIG,
                        POLICY_KEY_UPGRADE_MODE,
                    )
                }
            )
            origin_parts.append("服务端台账")

        policy = parse_install_policy(
            merged, report=self.report, origin=" + ".join(origin_parts)
        )
        if merged:
            origin = "（%s）" % policy.origin if policy.origin else ""
            self.report.note("安装策略%s：%s" % (origin, policy.describe()))
        elif self.options.from_server and self.report.dry_run:
            self.report.note("预览模式不联网，拿不到服务端台账 —— 安装策略按模板默认")
        return policy

    def resolve_upgrade_mode(self) -> "Tuple[str, str]":
        """定下写进 ``agent.ini`` 的 ``upgrade.mode``，返回 ``(值, 来源)``。

        优先级：``--upgrade-mode``（显式）> 包内/台账策略 > 默认 ``apply``。
        显式参数用 ``None`` 当"没给" —— 否则"默认 off"与"人明确写 off"分不清。
        """
        if self.options.upgrade_mode:
            return self.options.upgrade_mode, "--upgrade-mode"
        if self.install_policy.upgrade_mode:
            return self.install_policy.upgrade_mode, "安装策略"
        return DEFAULT_UPGRADE_MODE, "默认"

    def _read_bundled_bootstrap_key(self, source: Optional[Path]) -> Optional[str]:
        """从**这次拿到的本地来源**里读包内附带的 ``bootstrap.key``；没有就 ``None``。

        刻意**直接读来源**，而不是看 ``releases/<版本>/bootstrap.key``：

        现场踩过一次 —— 用户勾了"附带密钥"重新构建、铺开了**同一个版本号**，
        安装器看到 ``releases/<版本>/`` 已存在就"跳过解压"，于是那份密钥永远
        落不到磁盘，"没有统一密钥，装不出注册单元"。所以这里不依赖解包这一步：

        * ``source`` 是目录（``--from-dir``）→ 目录根下的 ``bootstrap.key``；
        * ``source`` 是文件（tar.gz）→ **在归档里按成员名找，只在内存里读**，
          绝不把它解到磁盘上。

        "只读本地来源"同样是安全底线：密钥**绝不允许**为了它去访问网络。
        """
        if source is None:
            return None
        path = Path(source)

        if path.is_dir():
            candidate = path / BOOTSTRAP_KEY_FILENAME
            if not candidate.is_file():
                return None
            try:
                return candidate.read_text(encoding="utf-8").strip() or None
            except (OSError, UnicodeDecodeError) as exc:
                self.report.warn("包内附带的 %s 读不出来，忽略：%s" % (candidate, exc))
                return None

        if not path.is_file():
            return None

        try:
            with tarfile.open(str(path), mode="r:*") as archive:
                member = None
                for candidate in archive.getmembers():
                    # 契约是"tar 根目录下的 bootstrap.key"；`./bootstrap.key` 也认
                    if candidate.name in (
                        BOOTSTRAP_KEY_FILENAME,
                        "./" + BOOTSTRAP_KEY_FILENAME,
                    ):
                        member = candidate
                        break
                if member is None or not member.isfile():
                    return None
                handle = archive.extractfile(member)
                if handle is None:  # pragma: no cover - 上面已确认是普通文件
                    return None
                with handle:
                    # 上限只是防一个坏归档里有超大成员；密钥本体只有几十字节
                    payload = handle.read(64 * 1024)
        except (tarfile.TarError, OSError) as exc:
            self.report.warn(
                "从安装包里读 %s 失败，忽略：%s" % (BOOTSTRAP_KEY_FILENAME, exc)
            )
            return None

        try:
            return payload.decode("utf-8").strip() or None
        except UnicodeDecodeError as exc:
            self.report.warn(
                "安装包内的 %s 不是 UTF-8，忽略：%s" % (BOOTSTRAP_KEY_FILENAME, exc)
            )
            return None

    def _drop_extracted_bootstrap_key(self, version: Optional[str]) -> None:
        """清掉**解包时**落进 ``releases/<版本>/`` 的那份密钥。

        ``releases/<版本>/`` 对选手账号可读，而这份密钥能注册整间机房 ——
        解包产物不能留在那儿。注意只清这一个路径：``--from-dir`` 给的**源目录**
        是操作员自己的目录，不能动。

        同版本已安装时根本没解包，这里自然是空操作；读密钥已经改成直接读来源
        （见 :meth:`_read_bundled_bootstrap_key`），不再依赖这一步。
        """
        if not version:
            return
        stale = self.prefix / RELEASES_DIR / version / BOOTSTRAP_KEY_FILENAME
        if not stale.is_file():
            return
        if self.report.dry_run:
            self.report.plan("删除 %s（解包残留，不能留在选手可读的版本目录里）" % stale)
            return
        try:
            stale.unlink()
        except OSError as exc:
            self.report.warn("删除 %s 失败：%s（它留在选手可读的版本目录里）" % (stale, exc))
            return
        self.report.action("已删除 %s（解包残留，不能留在选手可读的版本目录里）" % stale)

    def _replace_bootstrap_key(
        self,
        target: Path,
        bundled_raw: str,
        version: Optional[str],
        source: Optional[Path],
    ) -> None:
        """按策略用**包内那把**覆盖机器上已有的注册密钥（先备份旧的）。

        覆盖一份共享密钥是不可逆的 —— 留一份备份比事后重新签发便宜得多，
        而且现场常常需要"拿旧的回去核对一下它为什么被吊销"。
        """
        self.report.section("统一注册密钥")
        try:
            existing = target.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            existing = ""

        if existing == bundled_raw:
            # 两边一模一样：策略说 replace 也没有可换的，别制造噪音
            self.report.skip("机器上的注册密钥与包内那把是同一把，无需替换")
            self._drop_extracted_bootstrap_key(version)
            return

        if self.report.dry_run:
            self.report.plan(
                "备份旧密钥 → %s（0600 属主 root）" % self._replaced_key_backup_path(target)
            )
            self.report.plan("用包内附带的那把替换 %s（策略：replace）" % target)
            self._drop_extracted_bootstrap_key(version)
            return

        fingerprint = (
            hashlib.sha256(existing.encode("utf-8")).hexdigest()[:8] if existing else "?"
        )
        backup = self._backup_bootstrap_key(target)
        message = "已替换机器上原有的注册密钥（旧的那把指纹 %s" % fingerprint
        message += "；备份 %s）" % backup if backup else "；旧文件没留下备份）"
        self.report.action(message)
        self.bootstrap_key_replaced = True
        self.report.note(
            "依据安装策略（%s）：包内带了注册密钥时默认用包内这把覆盖机器上已有的"
            % (self.install_policy.origin or "默认")
        )
        if not self._write_bootstrap_key(bundled_raw):
            self.report.warn(
                "替换没写成功 —— 机器上现在可能没有可用的注册密钥，请重跑安装器"
            )
        self._drop_extracted_bootstrap_key(version)

    def _replaced_key_backup_path(self, target: Path) -> Path:
        """备份路径：``bootstrap.key.replaced-<时间戳>``（同一秒再撞就加序号）。"""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        candidate = target.with_name(REPLACED_KEY_PREFIX + stamp)
        counter = 1
        while candidate.exists():
            candidate = target.with_name(REPLACED_KEY_PREFIX + "%s-%d" % (stamp, counter))
            counter += 1
        return candidate

    def _backup_bootstrap_key(self, target: Path) -> Optional[Path]:
        """把旧密钥复制成备份（0600 属主 root）。复制失败不拦装机，只警告。"""
        backup = self._replaced_key_backup_path(target)
        try:
            data = target.read_bytes()
        except OSError as exc:
            self.report.warn("读旧密钥失败，跳过备份：%s" % exc)
            return None
        try:
            fd = os.open(str(backup), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
            try:
                shutil.chown(str(backup), user="root", group="root")
            except (OSError, LookupError):
                pass
        except OSError as exc:
            self.report.warn("备份旧密钥失败（%s）：继续替换" % exc)
            return None
        return backup

    def _report_bundled_key_conflict(
        self, target: Path, source: Optional[Path], bundled_raw: Optional[str] = None
    ) -> None:
        """机器上已有一份密钥，而**包内附带的那份不一样**时，必须把冲突说出来。

        为什么不能沉默：包内附带密钥这个功能要解决的场景就是"机器上躺着的那把
        已经不能用了"（现场是被 ``revoke`` 吊销，注册返回
        ``HTTP 403 bootstrap_key_revoked``）。而"已有一份就不覆盖"是**刻意**的
        安全设计 —— 不能把教师手工放的那把悄悄换掉。两条都要：
        **保留不覆盖，但把冲突与换法明确说出来**。

        两边一致时一句话都不说：那是最常见的情况（同一批镜像重装），说了就是噪音。
        """
        bundled = (
            bundled_raw
            if bundled_raw is not None
            else self._read_bundled_bootstrap_key(source)
        )
        if not bundled:
            return
        try:
            existing = target.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            existing = None
        if existing == bundled:
            return

        self.bootstrap_key_conflict = True
        message = (
            "机器上已有一把统一注册密钥，与安装包内附带的**不是同一把**；"
            "保留原有的，**没有覆盖**"
        )
        if self.report.dry_run:
            self.report.plan(message)
        else:
            self.report.warn(message)
        self.report.note(
            "如果注册被服务端拒绝（例如 HTTP 403 bootstrap_key_revoked），"
            "很可能就是原有的那把不能用了。换法二选一："
        )
        self.report.note(
            "  1) 显式指定新密钥重跑：install.py --bootstrap-key <新密钥> ..."
        )
        self.report.note(
            "  2) 先删掉旧的再重跑：rm %s（之后包内附带的那份会被写入）" % target
        )

    def install_bootstrap_key(
        self, version: Optional[str] = None, source: Optional[Path] = None
    ) -> bool:
        """把统一密钥放到配置目录，**0600 且属主 root**。

        密钥由教师在服务端签发（``syncoj-server bootstrap-key issue``）。三个来源，
        按优先级：

        1. ``--bootstrap-key`` / ``--bootstrap-key-file`` 显式给的（最高）；
        2. 目标机上已经存在的 ``<config-dir>/bootstrap.key``（重复装机时的常态）；
        3. **这次拿到的安装包里附带的 ``bootstrap.key``**（``source``：tar.gz 或
           ``--from-dir`` 目录）—— 包自带注册凭证。

        ``source`` 必须**直接读**，不能等"解包到 ``releases/<版本>/``"：同版本
        已安装时 ``install_release`` 会跳过解压，那条路根本走不到（现场踩过）。

        **安全底线：密钥只能来自这三个本地来源，绝不允许为了它去访问网络**
        （比如"问服务端要一把"）。那等于任何人只要连得到服务端就能拿到注册凭证，
        这把密钥"只随镜像走、不随网络流动"的设计就白做了。

        它放在 ``<config-dir>/`` 而不是 ``agent.ini`` 里，原因是那个文件 chown 给了
        选手账号 —— 学生读得到里面的每一个字节。

        返回值是"这台机器现在有没有可用的密钥"，**不是**"这次有没有写"：
        重复执行安装器时通常不会再传一遍密钥（那是个一眼都不该多看的秘密），
        如果这里返回 False，``install_enroll_unit`` 就会把上一次装好的
        开机注册单元删掉 —— 表现是"什么都没改，但下次开机不再注册了"。
        """
        target = self.config_dir / BOOTSTRAP_KEY_FILENAME
        raw = (self.options.bootstrap_key or "").strip()

        # 1) 显式给的（明文 --bootstrap-key，或 --bootstrap-key-file 的内容）
        if raw:
            self.report.section("统一注册密钥")
            if self.report.dry_run:
                self.report.plan("写入 %s（0600，属主 root）" % target)
                self._drop_extracted_bootstrap_key(version)
                return True
            written = self._write_bootstrap_key(raw)
            self._drop_extracted_bootstrap_key(version)
            return written

        # 2) 没给密钥 ≠ 没有密钥：上一次装机可能已经放好了一份。
        #    但**包内带了密钥**时要看策略（默认 replace）：现场就是被"旧的已吊销
        #    密钥挡住新的"坑到的 —— 教师勾了"携带密钥"，机器却永远注册不上。
        if target.is_file():
            bundled_raw = self._read_bundled_bootstrap_key(source)
            policy = self.install_policy.key_policy_with_bundle(bool(bundled_raw))
            if bundled_raw and policy == BOOTSTRAP_KEY_POLICY_REPLACE:
                self._replace_bootstrap_key(target, bundled_raw, version, source)
                return True
            # 不覆盖（安全），但两边不一样时必须把冲突说出来
            self._report_bundled_key_conflict(target, source, bundled_raw=bundled_raw)
            self._drop_extracted_bootstrap_key(version)
            return True

        # 3) 安装包里附带的那份（直接读本地来源，绝不联网去要）
        bundled_raw = self._read_bundled_bootstrap_key(source)
        if not bundled_raw:
            # 包内没有（或读不出来）→ 与从前一样：这台机器没有密钥
            self._drop_extracted_bootstrap_key(version)
            return False

        message = "使用安装包内附带的统一注册密钥"
        if version:
            message += "（版本 %s 附带）" % version

        self.report.section("统一注册密钥")
        if self.report.dry_run:
            self.report.plan(message)
            self.report.plan("写入 %s（0600，属主 root）" % target)
            self._drop_extracted_bootstrap_key(version)
            return True

        self.report.action(message)
        self.report.note(
            "它等于一张“能注册进这台服务端”的通行证 —— "
            "这个包不要给选手、不要放在学生读得到的地方"
        )
        written = self._write_bootstrap_key(bundled_raw)
        # 解包时落进版本目录的那份也要清掉：那个目录对选手账号可读，
        # 留着的危害比"这次没装上密钥"大得多（后者重跑一次就能补）。
        self._drop_extracted_bootstrap_key(version)
        return written
