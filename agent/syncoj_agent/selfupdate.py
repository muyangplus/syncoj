"""自更新与卸载：验签、切换、回滚，经交接目录请 root 管理单元执行。"""

from __future__ import annotations

import http.client
import json
import logging
import os
import socket
import time
from pathlib import Path
from typing import Optional, Tuple

from . import __version__
from .client import AgentError, NetworkError, RateLimited
from .constants import (
    HANDOFF_DIRNAME,
    HANDOFF_ONLY_ENV,
    LEGACY_HANDOFF_ONLY_ENV,
    HANDOFF_REQUEST,
    HANDOFF_RESULT,
    HEALTHY_CYCLES_BEFORE_TRUST,
    MAX_HANDOFF_RESULT_BYTES,
    MAX_UNINSTALL_TOKEN_BYTES,
    UNINSTALL_RETRY_SECONDS,
    UPGRADE_RETRY_MAX_SECONDS,
    UPGRADE_RETRY_SECONDS,
)
from .rsa import RSAPublicKey, SignatureError
from .upgrade import (
    MAX_BUNDLE_BYTES,
    ReleaseManifest,
    UpgradeError,
    UpgradeMode,
    UpgradeState,
    activate_release,
    current_release,
    load_state,
    mark_healthy,
    note_boot,
    note_rolled_back,
    parse_version,
    read_release_fingerprint,
    rollback_release,
    rolled_back_versions,
    save_state,
    stage_release,
    verify_bundle,
)

log = logging.getLogger("syncoj.agent")


def _writable(install_root: Path) -> bool:
    """运行账号能不能自己往安装根里放新版本（开发机 / 测试里能，真机上不能）。

    Windows 考场常直接用管理员账号登录，写得进去也不自己换：正在运行的程序换不掉自己，
    启动次数也由管理员任务数。启动器设了这个环境变量就一律交给它。
    """
    if os.environ.get(HANDOFF_ONLY_ENV) or os.environ.get(LEGACY_HANDOFF_ONLY_ENV):
        return False
    target = Path(install_root) / "releases"
    if not target.exists():
        target = Path(install_root)
    return os.access(str(target), os.W_OK)


class SelfUpdateSteps:
    """``Agent`` 的一部分（见 ``main.py``），不单独使用。"""

    def _load_release_public_key(self) -> Optional[RSAPublicKey]:
        path = self.config.release_public_key
        if path is None:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.error("发布公钥读取失败 %s: %s", path, exc)
            return None
        try:
            return RSAPublicKey.from_dict(data)
        except SignatureError as exc:
            log.error("发布公钥格式不合法 %s: %s", path, exc)
            return None

    def _has_release_public_key(self) -> bool:
        """本机有没有可用的发布公钥（升级信任锚）。

        每次心跳重新看一眼，而不是复用启动时那份：文件是安装器放的，但运维也
        可能后补 —— 早期报 False 会让服务端不发卸载授权，教师那边看到的是
        "点了没反应"。这里**静默**判定（`_load_release_public_key` 会打日志，
        那是启动期该做的事，心跳里每轮打一条就把 journal 刷爆了）。
        """
        path = self.config.release_public_key
        if path is None:
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            RSAPublicKey.from_dict(data)
        except (OSError, ValueError, SignatureError, AttributeError):
            return False
        return True

    def _handle_uninstall_token(self, token: str) -> bool:
        """收到一次性卸载授权：交给 root 管理单元。返回是否已执行卸载（恒为 False ——
        真正的卸载由 root 那边做，它会停掉本服务）。

        令牌写进交接目录（0700、属运行账号）的请求文件，**不进 argv、不进日志、不进
        ``last_error``**。它绑本机 machine_uuid、15 分钟过期、由发布私钥签名，root 那边
        自己验过才卸。写进去之后退避一段：令牌在下一轮心跳里还会原样再来，不必每轮重写。
        """
        now = time.monotonic()
        if now < self._uninstall_blocked_until:
            log.debug(
                "卸载授权还在退避窗口内，跳过（还有 %.0f 秒）",
                self._uninstall_blocked_until - now,
            )
            return False
        self._uninstall_blocked_until = now + UNINSTALL_RETRY_SECONDS

        if len(token.encode("utf-8")) > MAX_UNINSTALL_TOKEN_BYTES:
            log.warning("卸载授权令牌过长，拒绝转交")
            self._last_error = "按管理端授权卸载失败：令牌过长"
            self._emit("error", "uninstall_failed", self._last_error)
            return False

        try:
            self._write_handoff({"kind": "uninstall", "token": token}, replace=True)
        except OSError as exc:
            message = "按管理端授权卸载失败：写不进交接目录（%s）" % self._redact(str(exc), token)
            log.error(message)
            self._last_error = message[:300]
            self._emit("error", "uninstall_failed", self._last_error)
            return False
        log.warning("已把卸载授权交给 root 管理单元，等它验签后卸载")
        self._emit("warning", "uninstall_handoff", "已把卸载授权交给 root 管理单元")
        return False

    def _write_handoff(self, request: dict, replace: bool = False) -> bool:
        """原子地写一份交接请求（临时名 + rename）。失败抛 OSError。

        交接只有一个槽：里面还有没被 root 取走的请求时，默认**不覆盖**、返回 False，
        调用方下一轮再试。只有卸载传 ``replace=True`` —— 它比升级 / 平稳报告都要紧。
        曾经一律覆盖：升级请求把还没处理的卸载请求冲掉了（systemd 245 冒烟实测）。
        """
        directory = Path(self.config.state_dir) / HANDOFF_DIRNAME
        if not replace and (directory / HANDOFF_REQUEST).exists():
            return False
        directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(str(directory), 0o700)
        except OSError:
            pass
        tmp = directory / (".request-%d.tmp" % os.getpid())
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(request, ensure_ascii=False).encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(str(tmp), str(directory / HANDOFF_REQUEST))
        return True

    def _collect_handoff_result(self) -> None:
        """root 管理单元留下的回执：读一次、上报、删掉。"""
        path = Path(self.config.state_dir) / HANDOFF_DIRNAME / HANDOFF_RESULT
        try:
            if not path.is_file() or path.stat().st_size > MAX_HANDOFF_RESULT_BYTES:
                return
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        finally:
            try:
                path.unlink()
            except OSError:
                pass
        if not isinstance(data, dict):
            return
        kind = str(data.get("kind") or "?")
        ok = bool(data.get("ok"))
        message = str(data.get("message") or "")[:300]
        if ok:
            self._emit("info", "%s_applied" % kind if kind == "upgrade" else "%s_accepted" % kind,
                       "root 管理单元：%s" % message)
            return
        self._last_error = "root 管理单元处理%s失败：%s" % ({"upgrade": "升级", "uninstall": "卸载"}.get(kind, kind), message)
        self._emit("error" if kind == "uninstall" else "warning",
                   "%s_failed" % ("uninstall" if kind == "uninstall" else "upgrade"),
                   self._last_error)

    @staticmethod
    def _redact(text: str, secret: str) -> str:
        """把不该出现的令牌从文本里抹掉（底层命令万一把 stdin 回显出来时兜底）。"""
        if secret and secret in text:
            return text.replace(secret, "<token>")
        return text

    def _note_healthy_cycle(self) -> None:
        """又平稳跑完一轮。连续计数而不是"启动就算成功"：起得来但一 tick 就崩的版本同样要回滚。"""
        self._healthy_cycles += 1
        if self._healthy_cycles >= HEALTHY_CYCLES_BEFORE_TRUST and not self._reported_healthy:
            self._report_healthy()

    def _report_healthy(self) -> None:
        """新版本已平稳运行：清掉回滚状态（自己能写安装根就自己清，否则交给 root）。

        交接请求只有一个槽：里面还躺着别的请求（升级、卸载）时不覆盖，下一轮再试。
        """
        install_root = self.config.install_root
        try:
            if _writable(install_root):
                mark_healthy(install_root)
                self._reported_healthy = True
                return
            if load_state(install_root) is None:
                self._reported_healthy = True  # 没有回滚状态（没刚升级过），不必报
                return
            if self._write_handoff({
                "kind": "healthy",
                "version": current_release(install_root) or __version__,
            }):
                self._reported_healthy = True
        except OSError as exc:  # pragma: no cover
            log.debug("报告平稳运行失败: %s", exc)

    def _guard_boot(self) -> bool:
        """启动守卫。返回 True 表示刚完成回滚，调用方应当退出让 systemd 重启。

        自更新最可怕的失败模式不是恶意包（签名挡住了），而是**新版本起不来** ——
        一次操作把 50 台考试机同时变成砖。签名对此毫无帮助，只有回滚能救。
        """
        if self.config.upgrade_mode == UpgradeMode.OFF:
            return False

        install_root = self.config.install_root
        if not _writable(install_root):
            # 真机上的常态：安装根属 root，启动计数与回滚由单元的 ExecStartPre=+
            # （install.py --boot-guard，以 root）在本进程启动之前做完了
            return False
        running = current_release(install_root) or __version__
        rollback_to = note_boot(install_root, running)
        if rollback_to is None:
            return False

        try:
            rollback_release(install_root, rollback_to)
            note_rolled_back(install_root, running)
        except UpgradeError as exc:
            log.error("自动回滚失败: %s", exc)
            self._emit("error", "upgrade_rollback_failed", "自动回滚失败：%s" % exc)
            return False

        log.warning("版本 %s 反复启动失败，已回滚到 %s", running, rollback_to)
        self._emit(
            "warning", "upgrade_rolled_back",
            "版本 %s 反复启动失败，已自动回滚到 %s" % (running, rollback_to),
        )
        return True

    def _retry_upgrade_later(self, attempt_key: Tuple[str, str], reason: str) -> None:
        """升级包没下完：退避之后再下。**只用于网络中断**——验签不过、版本不对重试也不会变好。

        铺开时几十台同时下，断一两次很常见；曾经断一次就等到进程重启才再试，机器停在旧版本上。
        """
        previous = self._upgrade_retry
        failures = previous[1] + 1 if previous is not None and previous[0] == attempt_key else 1
        delay = min(UPGRADE_RETRY_SECONDS * 2 ** min(failures - 1, 16), UPGRADE_RETRY_MAX_SECONDS)
        self._upgrade_retry = (attempt_key, failures, time.monotonic() + delay)
        log.warning("升级包 %s 第 %d 次没下完（%s），%d 秒后重试", attempt_key[0], failures, reason, delay)
        if failures == 1:
            self._emit("warning", "upgrade_failed", "升级 %s 的包没下完，稍后重试：%s" % (attempt_key[0], reason))

    def _handle_upgrade(self, info: dict) -> None:
        """处理服务端下发的发布清单。任何失败都只是记录，绝不中断服务。"""
        mode = self.config.upgrade_mode
        version = str(info.get("version") or "?")

        if mode == UpgradeMode.OFF:
            # 默认路径。刻意不做任何动作 —— 静默地在考试机上升级是高风险操作，
            # 必须由教师显式开启。
            log.info("服务端提供 Agent 版本 %s，但 upgrade.mode=off，不做任何动作", version)
            return

        public_key = self._public_key
        if public_key is None:
            self._emit_on_change(
                "warning", "upgrade_no_key", version,
                "upgrade.mode=%s 但缺少可用的发布公钥，拒绝升级 %s" % (mode, version),
            )
            return
        self._emit_on_change("warning", "upgrade_no_key", None)

        try:
            manifest = ReleaseManifest.from_dict(info)
        except UpgradeError as exc:
            self._emit_on_change(
                "warning", "upgrade_bad_manifest", "%s|%s" % (version, exc),
                "发布清单不合法：%s" % exc,
            )
            return
        self._emit_on_change("warning", "upgrade_bad_manifest", None)

        attempt_key = (manifest.version, manifest.sha256)
        if self._handled_release == attempt_key:
            log.debug("发布 %s 本进程内已处理过，不再重复下载", manifest.version)
            return
        retry = self._upgrade_retry
        if retry is not None and retry[0] == attempt_key and time.monotonic() < retry[2]:
            log.debug("发布 %s 的下载还在退避窗口内，跳过", manifest.version)
            return

        install_root = self.config.install_root
        if manifest.version in rolled_back_versions(install_root):
            # 启动守卫切回去过的版本：再装只会再崩两次、再回滚一次，循环往复
            self._emit_on_change(
                "warning", "upgrade_skipped_rolled_back", manifest.version,
                "版本 %s 曾启动失败被自动回滚，不再升级到它（请发一个新版本号）" % manifest.version,
            )
            self._handled_release = attempt_key
            return
        running = current_release(install_root) or __version__

        # **版本号管降级、sha 管内容**（与安装器 install.py 同一套记录）：
        #
        #   * 低于当前版本 → 一律拒绝。否则攻击者可以重放一个历史版本的真实
        #     签名包，把 Agent 退回已知有漏洞的状态。
        #   * 等于当前版本 → 不再一律 return，而是比内容指纹：清单 sha256 与
        #     "本机 releases/<版本>/ 里记的那一份"不同 = 同版本重建，照常
        #     stage/apply；相同 = 真的无操作（幂等，不反复下载/解包）。
        #
        # 接受的一面：**同一版本号内的内容回滚从此理论可行** —— 有人重放一份
        # 旧的、签过名的同版本 manifest，会被当成"内容不同"照单接收。跨版本号的
        # 降级闸仍是上面那条比较；"同版本号内的内容回退"事前无法与"同版本重建"
        # 区分，所以只能接受这个代价（好在仍要过签名）。
        # 另一面：同版本内容换掉之后**没有"上一份"可退**，所以 apply 时不给这种
        # 替换设回滚点（见下面那段），启动守卫会走"无路可退就清状态"那条路，
        # 而不是把同一个（可能已坏的）版本反复回滚。
        try:
            manifest_version = parse_version(manifest.version)
            running_version = parse_version(running)
        except UpgradeError as exc:
            log.warning("版本号无法比较，拒绝升级: %s", exc)
            return

        if manifest_version < running_version:
            log.debug(
                "忽略低于当前版本的发布 %s（当前 %s）", manifest.version, running
            )
            return

        if manifest_version == running_version:
            installed_sha = read_release_fingerprint(install_root, running)
            if installed_sha is not None and installed_sha == manifest.sha256:
                log.debug(
                    "同版本 %s 且内容指纹一致，无操作", manifest.version
                )
                return
            log.warning(
                "同版本号 %s 但内容指纹不同（本机 %s / 清单 %s），按覆盖安装处理",
                manifest.version,
                (installed_sha or "无记录")[:12],
                manifest.sha256[:12],
            )

        if mode == UpgradeMode.APPLY and not _writable(install_root) and (
            Path(self.config.state_dir) / HANDOFF_DIRNAME / HANDOFF_REQUEST
        ).exists():
            # 交接槽里还有没处理的请求（交出去之前就看一眼）：下一轮再来，别每轮都重新下载一遍包
            log.info("交接槽里还有没处理的请求，升级 %s 下一轮再说", manifest.version)
            return

        bundle = self.config.state_dir / "upgrade" / ("%s.tar.gz" % manifest.version)
        try:
            try:
                size = self.client.download_to_file(manifest.url, bundle, MAX_BUNDLE_BYTES)
            except (NetworkError, RateLimited, ConnectionError, socket.timeout,
                    http.client.HTTPException) as exc:
                self._retry_upgrade_later(attempt_key, str(exc) or type(exc).__name__)
                return
            if size < manifest.size:
                # 连接中途断开时读到的就是一份短的，不报错
                self._retry_upgrade_later(attempt_key, "只收到 %d / %d 字节" % (size, manifest.size))
                return
            self._upgrade_retry = None
            log.info("已下载发布包 %s（%d 字节），开始校验", manifest.version, size)
            verify_bundle(public_key, bundle, manifest)
            if not _writable(install_root):
                # 真机上的常态：/opt/algogauge 属 root，运行账号写不进去。验过签的包留在
                # 状态目录里，切换交给 root 管理单元（它自己再验一遍）。
                if mode != UpgradeMode.APPLY:
                    self._handled_release = attempt_key
                    self._emit(
                        "info", "upgrade_staged",
                        "版本 %s 已下载并通过签名校验，等待激活（当前 mode=%s）"
                        % (manifest.version, mode),
                    )
                    return
                if not self._write_handoff({
                    "kind": "upgrade",
                    "version": manifest.version,
                    "sha256": manifest.sha256,
                    "size": manifest.size,
                    "signature": manifest.signature,
                }):
                    log.info("交接槽里还有没处理的请求，升级 %s 下一轮再交", manifest.version)
                    return
                self._handled_release = attempt_key
                self._emit(
                    "info", "upgrade_handoff",
                    "版本 %s 已下载并通过签名校验，交给 root 管理单元切换" % manifest.version,
                )
                return
            stage_release(install_root, manifest.version, bundle)
        except (UpgradeError, AgentError, OSError) as exc:
            # OSError 也在内：最常见的是运行账号写不进安装根（/opt/algogauge 属 root）。
            # 它曾经穿出 cycle()，被 run_forever 的兜底接住 —— 这一轮的事件不落、
            # 哈希缓存不存、退避一路涨到 300 秒，而且每轮都这样。
            self._handled_release = attempt_key
            log.error("升级包处理失败: %s", exc)
            self._emit("warning", "upgrade_failed", "升级 %s 失败：%s" % (version, exc))
            # 升级失败是典型的"必须留现场"：下一轮就把诊断包补上（受 60 秒
            # 最小间隔约束），管理端不必等机器彻底离线才发现。
            self.request_diagnostics("error")
            return

        log.info("版本 %s 已暂存到 %s", manifest.version, install_root)
        if mode != UpgradeMode.APPLY:
            self._handled_release = attempt_key
            self._emit(
                "info", "upgrade_staged",
                "版本 %s 已下载并通过签名校验，等待激活（当前 mode=stage）" % manifest.version,
            )
            return

        # 顺序很重要：**先写回滚状态再切软链**。
        # 反过来的话，切完软链、写状态之前崩溃，新版本就没有任何保护。
        # 按现在的顺序，中途崩溃只会让状态指向一个尚未激活的版本 ——
        # note_boot 发现版本不符会直接丢弃，不会误判。
        try:
            previous = current_release(install_root)
            if previous == manifest.version:
                # **同版本内容替换没有"上一个版本"可退。**
                #
                # 拿同一个版本目录当 previous，回滚只会回到那份已经被换成新内容的
                # 目录，于是变成"回滚→重启→还起不来"的死循环，比不回滚更糟。
                # 所以不留可回滚点：把 previous 记成 None，让启动守卫走
                # "无路可退就清状态"那条路（note_boot 在 previous 为空时放弃
                # 守卫，而不是反复重启）。
                #
                # 想留退路，正解是**换版本号** —— 版本单调本来就是这套设计的假设。
                # 支持同版本重建是为了"内容能到机器上"，不是为了"还有个旧版本
                # 可以退"。
                log.warning(
                    "同版本号 %s 内容替换：没有可回滚的旧版本，启动守卫不设回滚点",
                    manifest.version,
                )
                previous = None
            save_state(
                install_root,
                UpgradeState(
                    version=manifest.version,
                    previous=previous,
                    applied_at=time.time(),
                ),
            )
            activate_release(install_root, manifest.version)
        except (UpgradeError, OSError) as exc:
            self._handled_release = attempt_key
            log.error("激活版本 %s 失败: %s", manifest.version, exc)
            self._emit("error", "upgrade_activate_failed", "激活失败：%s" % exc)
            self.request_diagnostics("error")
            return

        log.warning(
            "已激活版本 %s（原 %s），即将重启以生效",
            manifest.version,
            previous or "无",
        )
        self._emit(
            "warning", "upgrade_activated",
            "已升级到 %s 并重启（原版本 %s）" % (manifest.version, previous or "无"),
        )
        # 以 EXIT_RESTART 退出、由 systemd 拉起新版本 —— 不需要我们自己调
        # systemctl，那会要求额外的 polkit 授权，平白扩大 Agent 的权限面
        self._restart_requested = True
