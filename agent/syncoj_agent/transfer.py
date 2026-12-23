"""传文件：上传、下载、换机恢复，以及写完之后催桌面刷新。"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import List, Tuple

from .client import (
    AgentError,
    AuthError,
    NetworkError,
    PayloadTooLarge,
    ProtocolError,
    RateLimited,
    StaleUpload,
)
from .cleanup import CleanupError, CleanupRoot, check_segment, clean, is_dedicated
from .config import ConfigError
from .constants import DOWNLOAD_ROUND_SECONDS
from .download import download_asset, part_size
from .restore import RestoreError, locate, restore_file
from .state import sha256_file

log = logging.getLogger("syncoj.agent")


class TransferSteps:
    """``Agent`` 的一部分（见 ``main.py``），不单独使用。"""

    def _upload(self, paths: List[str]) -> Tuple[int, int]:
        """串行上传。

        **刻意不并发**：``http.client`` 的连接对象不是线程安全的，每个文件用
        独立连接又会丢掉 keep-alive 的收益。而单文件上限只有 2MB（服务端策略
        决定），50 个文件在千兆内网上是一秒级的开销 —— 并发带来的复杂度
        （连接池、错误聚合、部分失败语义）换不来可感知的收益。
        """
        ok = 0
        failed = 0
        for rel_path in paths:
            if self._stop:
                break
            local = self._local_paths.get(rel_path)
            if local is None or not local.is_file():
                # 文件在扫描之后被删了/改名了，跳过即可，下一轮 tick 会同步掉
                log.debug("待上传文件已不存在，跳过：%s", rel_path)
                continue

            try:
                # 以磁盘**当前**内容重算哈希，而不是用 tick 时报的那个：
                # 若文件在这期间又变了，服务端会按"迟到旧版本"（409）拒绝，
                # 下一轮 tick 自然会拿到新版本。这比发送过期哈希导致的
                # 400 "哈希不符" 更准确，也不会污染错误统计。
                actual = sha256_file(local)
                self.client.upload_file(rel_path, local, actual)
                ok += 1
            except StaleUpload as exc:
                log.info("上传 %s 被标记为过期版本，交给下一轮：%s", rel_path, exc)
            except PayloadTooLarge as exc:
                failed += 1
                self._emit("warning", "upload_rejected", "服务端拒绝过大文件 %s: %s" % (rel_path, exc))
            except (AuthError, RateLimited):
                # 凭据坏了要重新注册、被限速要按服务端的节奏退避 —— 两件事都
                # 得让整轮停下来交给 run_forever，不能在这里当"这个文件失败了"
                raise
            except (NetworkError, ProtocolError, AgentError) as exc:
                failed += 1
                log.warning("上传 %s 失败：%s", rel_path, exc)
                # 网络类错误通常影响后续所有上传，早点退出这轮更高效
                if isinstance(exc, NetworkError):
                    break
            except OSError as exc:
                failed += 1
                log.warning("读取 %s 失败：%s", rel_path, exc)
        return ok, failed

    def _deploy_progress(self) -> List[dict]:
        """上一轮派下来的作业在本机分片里各有多少字节（只看分片目录，不遍历桌面）。"""
        progress = []
        for job in self._deploy_jobs:
            try:
                target_id = int(job.get("target_id") or 0)
                sha = str(job.get("sha256") or "")
            except (TypeError, ValueError):
                continue
            if not target_id or len(sha) != 64:
                continue
            have = part_size(self.config.deploy_root, sha)
            if have:
                progress.append({"target_id": target_id, "bytes_done": have})
        return progress

    def _download(self, jobs: List[dict]) -> Tuple[int, int]:
        """执行下发作业，结果攒到下一轮 tick 回报。

        有自己的截止时间（:data:`DOWNLOAD_ROUND_SECONDS`），并且在整轮看门狗之外：
        到点就停、分片留着下一轮续。磁盘满时剩下的作业不再尝试（它们也会失败）。
        """
        ok = 0
        failed = 0
        deadline = time.monotonic() + DOWNLOAD_ROUND_SECONDS
        with self._watchdog_paused():
            for job in jobs:
                if self._stop:
                    break
                if time.monotonic() > deadline:
                    break
                try:
                    outcome = download_asset(
                        self.client, job, self.config.deploy_root,
                        on_progress=None, deadline=deadline,
                    )
                except Exception as exc:  # pragma: no cover - download_asset 已兜底
                    failed += 1
                    log.exception("下发作业执行异常: %s", exc)
                    continue

                if outcome.status in ("ok", "skipped"):
                    ok += 1
                    # 内容已一致（skipped）也算完成 —— Agent 重启后正是靠这条路径
                    # 把"其实早就下好了"的事实补报给服务端
                    self._note_deploy_done(outcome)
                    if outcome.status == "ok":
                        log.info("下发完成 %s（%d 字节）", outcome.dest, outcome.bytes_written)
                        # 只有**确实写进去**才碰目录 mtime（跳过/失败都不碰）
                        self._nudge_after_write(outcome.dest)
                    else:
                        log.debug("下发跳过 %s（内容已一致）", outcome.dest)
                elif outcome.status == "partial":
                    log.info("下发 %s 本轮时间用完，分片保留，下一轮续传", outcome.dest)
                    break
                else:
                    failed += 1
                    self._note_deploy_failed(outcome)
                    if outcome.disk_full:
                        log.warning("磁盘已满，本轮剩下的下发作业不再尝试")
                        break
        return ok, failed

    def _restore_code(self, items: List[dict]) -> None:
        """换机后把服务端回收过的代码写回选手目录（规矩见 ``restore.py``）。

        ``_ensure_roots`` 刻意不建选手目录，这里会建：有代码要放回去，它本来就该在。
        """
        max_bytes = int(self.policy.get("max_file_size", 2 * 1024 * 1024))  # type: ignore[arg-type]
        deadline = time.monotonic() + DOWNLOAD_ROUND_SECONDS
        written = 0
        with self._watchdog_paused():
            for item in items:
                if self._stop or time.monotonic() > deadline:
                    break
                if not isinstance(item, dict):
                    continue
                path, sha = str(item.get("path") or ""), str(item.get("sha256") or "")
                try:
                    # 扫描见过的文件按它的真实名字找（磁盘上可能是 NFD），没见过的才推算位置
                    dest = self._local_paths.get(path) or locate(self._roots, path)
                    existed = dest.exists()
                    done = restore_file(self.client, item, dest, max_bytes)
                except (AuthError, RateLimited):
                    raise
                except NetworkError as exc:
                    log.warning("恢复 %s 时断网，下一轮继续：%s", path, exc)
                    break
                except (RestoreError, AgentError, OSError) as exc:
                    log.warning("恢复 %s 失败：%s", path, exc)
                    self._restore_report.append(
                        {"path": path, "sha256": sha, "ok": False, "reason": str(exc)[:300]}
                    )
                    continue
                if done is None:
                    log.info("本机已有不同内容，保留：%s", path)
                    continue
                self._restore_report.append({"path": path, "sha256": sha, "ok": True, "reason": ""})
                written += 1
                if not existed:
                    self._nudge_desktop_refresh(dest.parent)
        if written:
            log.info("已恢复 %d 个代码文件", written)

    def _clean_up(self, jobs: List[dict]) -> None:
        """考后清理（规矩见 ``cleanup.py``）。结果由下一轮 tick 带走。"""
        with self._watchdog_paused():
            for job in jobs:
                if self._stop:
                    return
                if not isinstance(job, dict) or not isinstance(job.get("id"), int):
                    continue
                try:
                    report = clean(
                        job, self._cleanup_roots(job), self.config.deploy_root,
                        [Path.home(), self.config.deploy_root, self.config.state_dir], self.policy,
                    )
                except (CleanupError, ConfigError) as exc:
                    report = {"state": "failed", "reason": str(exc)[:300]}
                report["id"] = job["id"]
                self._cleanup_report.append(report)
                if report["state"] == "blocked":
                    log.warning("有 %s 个文件服务端没有，没有清理", report["unsaved_total"])
                elif report["state"] == "failed":
                    log.warning("考后清理失败：%s", report["reason"])
                else:
                    log.info("考后清理完成：删除 %s 个文件", report["removed_files"])
        # 目录没了：别再拿它报"扫描根不存在"，哈希缓存也作废。下次有场次时重新展开
        self._roots, self._roots_ready, self._roots_identity = [], False, None
        self.cache.prune_to(set())

    def _cleanup_roots(self, job: dict) -> List[CleanupRoot]:
        """按作业里的身份展开扫描目录：机器此刻没有场次，自己的身份是空的。"""
        player_no = check_segment(job.get("player_no"), "考号")
        slug = check_segment(job.get("contest_slug"), "场次标识")
        return [
            (name, root, is_dedicated(str(template)))
            for (name, root), template in zip(
                self._resolve_roots(player_no, slug), self.config.scan_roots
            )
        ]

    def _note_deploy_done(self, outcome) -> None:
        if not outcome.target_id:
            return
        self._deploy_failed.pop(outcome.target_id, None)
        self._deploy_fail_reason.pop(outcome.target_id, None)
        receipt = {"target_id": outcome.target_id, "sha256": outcome.sha256}
        if receipt not in self._deploy_done:
            self._deploy_done.append(receipt)

    def _note_deploy_failed(self, outcome) -> None:
        reason = outcome.error or "下载失败"
        log.warning("下发失败 %s：%s", outcome.dest, reason)
        if not outcome.target_id:
            return
        self._deploy_failed[outcome.target_id] = reason
        if self._deploy_fail_reason.get(outcome.target_id) != reason:
            # 只在原因变化时进审计：失败本身已经由 tick 回报写进服务端的目标上了
            self._deploy_fail_reason[outcome.target_id] = reason
            self._emit(
                "warning", "deploy_failed",
                "下发 %s 失败：%s" % (outcome.dest, reason),
                {"target_id": outcome.target_id, "asset_id": outcome.asset_id,
                 "dest": outcome.dest},
            )

    def _nudge_desktop_refresh(self, directory: Path) -> None:
        """碰一下目录的 mtime，让文件管理器注意到"这里刚多了东西"。

        现场报的是"下发完了但桌面上不刷新，要进文件夹里才看得到"。落盘本身是对的
        （``.syncoj-part`` + 同目录 ``os.replace``），缺的是**通知桌面** ——
        文件管理器（GNOME Files / Nautilus 等）监听目录变更事件，而"目录 mtime 变了"
        是最常见、最不挑实现的触发条件。

        **纯 best-effort**：失败只记一次 debug（每个目录一次），绝不向上抛 ——
        文件已经落盘了，刷新不了只是"要多点一下刷新"，不能因此把下发判成失败。
        """
        try:
            os.utime(str(directory), None)
        except OSError as exc:
            key = str(directory)
            if key not in self._refresh_nudge_failed:
                self._refresh_nudge_failed.add(key)
                log.debug("碰目录 mtime 失败（不影响下发，只是桌面可能要手动刷新）：%s: %s", directory, exc)

    def _nudge_after_write(self, dest: str) -> None:
        """一次下发**确实写成功之后**才调用：碰该刷新的目录。

        分开两个目录是有原因的：文件落在 ``deploy_root`` 根上时，要刷新的是桌面
        自己；落在子目录里时，桌面上那张图标没变（子目录早就在），要刷新的是那个
        子目录 —— 但**子目录可能是这一次才建出来的**，那时桌面上会多出一个文件夹，
        所以桌面根也要碰一下。两条都只是 ``utime``，代价可以忽略。
        """
        parent = (self.config.deploy_root / dest).parent
        self._nudge_desktop_refresh(parent)
        if parent != self.config.deploy_root:
            self._nudge_desktop_refresh(self.config.deploy_root)
