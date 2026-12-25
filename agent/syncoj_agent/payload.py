"""心跳报文的构造与解读。"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Dict, List, Optional

from .client import PROTOCOL_VERSION
from .constants import SCAN_MISSING_MAX, SCAN_OVERSIZE_MAX
from .state import STATE_READY, STATE_UNCLAIMED, STATE_WAITING

log = logging.getLogger("syncoj.agent")


def join_report_path(prefix: str, rel_path: str) -> str:
    """拼出上报给服务端的路径。

    ``prefix`` 为空时直接返回相对路径 —— 本机只有一个选手时不需要前缀，
    否则 ``source/<场次>/<选手编号>/<准考证号>/…`` 里准考证号会出现两次。
    """
    return "%s/%s" % (prefix, rel_path) if prefix else rel_path


def state_from_payload(data: Dict[str, object]) -> str:
    """从服务端报文里读出三态（``claimed`` × ``bound``）。

    缺字段时按**能干活**处理：这个函数的用途是"发现状态变化"，不是判权限 ——
    默认成"没配对"会让一台本来好好的机器突然停下来等一个永远不会来的配对码。
    真正的权威判据永远在服务端的响应里。
    """
    if not bool(data.get("claimed", True)):
        return STATE_UNCLAIMED
    return STATE_READY if bool(data.get("bound", True)) else STATE_WAITING


def _as_int_or_none(value) -> Optional[int]:
    """把服务端给的数收成 int；给不出就 ``None``（诊断包里原样体现"不知道"）。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _current_user() -> str:
    """当前进程的用户名（诊断包里报"Agent 以谁在跑"）。拿不到就空串。"""
    try:
        import getpass

        return getpass.getuser()
    except Exception:  # pragma: no cover - 极端环境下取不到
        return ""


def _scan_missing_for_payload(raw) -> List[str]:
    """把"不存在的扫描根"整理成上报用的列表：去重、按路径排序、上限 ``SCAN_MISSING_MAX``。

    **只在这一处加工**：`build_tick_payload` 是报文体的唯一出口（``tools/build_fixture.py``
    也用它生成样本），所以排序/截断/日志都落在这里，别在调用方再拼一份 ——
    两份必然漂，而报文里的字段漂了最难查。
    """
    items = sorted({str(item) for item in (raw or []) if str(item)})
    if len(items) > SCAN_MISSING_MAX:
        log.info(
            "当前有 %d 个扫描根不存在，报文里只报前 %d 个，完整列表：%s",
            len(items),
            SCAN_MISSING_MAX,
            "、".join(items),
        )
    return items[:SCAN_MISSING_MAX]


def build_tick_payload(
    machine_id: str,
    agent_version: str,
    scan_root: str,
    results,
    stats: Dict[str, object],
    deploy_progress: Optional[List[dict]] = None,
    deploy_done: Optional[List[dict]] = None,
    deploy_failed: Optional[List[dict]] = None,
    scan_complete: bool = True,
    release_public_key: bool = False,
    scanned_for: Optional[Dict[str, str]] = None,
    restore_report: Optional[List[dict]] = None,
    cleanup_report: Optional[List[dict]] = None,
    action_report: Optional[List[dict]] = None,
):
    """构造 tick 请求体。

    ``results`` 是 ``[(前缀, ScanOutcome), ...]``；前缀可以为空串。
    返回 ``(payload, oversize, errors)`` —— 后两项用于产出审计事件；超限文件的路径
    另外进 ``stats.scan_oversize``（最多 ``SCAN_OVERSIZE_MAX`` 条），其余只放统计摘要。

    ``scan_complete=False`` 用于"这一轮压根没扫描"（未配对 / 没有场次）：空
    ``scan`` 与"选手把文件全删了"在报文里长得一模一样，而只有我们自己知道
    这一次是前者。老实说"这次没扫"，比说"扫完了，一个文件都没有"安全 ——
    后者是一句谎话，靠服务端记得丢弃它才不致命。

    做成模块级函数而不是 ``Agent`` 的方法，是为了让 ``tools/build_fixture.py``
    能在无网络、无 Agent 实例的情况下生成**真实**报文样本，供服务端的契约测试
    校验。若样本是测试里手写的，它会与真实代码一起漂移，契约测试就失去了意义。
    """
    entries: List[dict] = []
    complete = scan_complete
    oversize: List[str] = []
    errors: List[str] = []

    for name, outcome in results:
        for entry in outcome.entries:
            item = entry.to_dict()
            item["path"] = join_report_path(name, entry.path)
            entries.append(item)
        if not outcome.complete:
            complete = False
        oversize.extend(join_report_path(name, item) for item in outcome.oversize)
        errors.extend("%s: %s" % (name or "-", item) for item in outcome.errors[:5])

    final_stats = {
        "disk_free": stats.get("disk_free"),
        "last_error": stats.get("last_error") or (errors[0] if errors else None),
        "queue": int(stats.get("queue", 0)),  # type: ignore[arg-type]
        # 当前不存在的扫描根（绝对路径）。**每轮都报**：服务端拿它做"后台提示"
        # （"这台机器的桌面目录还没有"），而"消失"这件事只有在每轮报文里才看得出来。
        # 排序稳定（服务端与日志才好对账），最多 SCAN_MISSING_MAX 条。
        "scan_missing": _scan_missing_for_payload(stats.get("scan_missing")),
    }

    if oversize:
        # 这些文件还在，只是太大没收：不说的话，服务端会把它们当成选手删掉的。
        # 有才带上 —— 老服务端不认识这个字段，会拒掉整个心跳。
        final_stats["scan_oversize"] = sorted(set(oversize))[:SCAN_OVERSIZE_MAX]
        if len(set(oversize)) > SCAN_OVERSIZE_MAX:
            complete = False  # 报不全就别让服务端做删除判定

    payload = {
        # 协议版本：服务端对太旧的回 426 agent_outdated（见 client.PROTOCOL_VERSION）
        "protocol_version": PROTOCOL_VERSION,
        "agent_version": agent_version,
        "machine_id": machine_id,
        "ts": int(time.time()),
        "scan_root": scan_root,
        "scan": entries,
        # 扫描不完整时服务端会跳过删除判定，避免把漏扫误判成删除
        "scan_complete": complete,
        # 下发回报**按目标**（target_id）：进度、已落地（带落地内容的 sha256 ——
        # 服务端只认与资产当前内容一致的）、失败（带原因）。完成由 Agent 显式上报，
        # 而不是让服务端从"没有进度了"去推断。
        "deploy_progress": list(deploy_progress or []),
        "deploy_done": list(deploy_done or []),
        "deploy_failed": list(deploy_failed or []),
        # 本机有没有可用的发布公钥（升级信任锚）。服务端据此决定"能不能下发
        # 远程卸载授权"：没有公钥的机器一定验不了签，发了也是白发。
        # 只报"在不在"，不含任何密钥内容。
        "release_public_key": bool(release_public_key),
        "stats": final_stats,
    }
    if scanned_for is not None:
        # 这一轮的扫描根是按**哪个身份**展开的（{player_no} / {contest_slug}）。
        # 机器被改派后，服务端解析出的身份已经换了，而这份扫描还是上一个人的目录：
        # 服务端据此拒收这一轮的对账，不把上一个人的代码记进新身份的台账。
        payload["scanned_for"] = dict(scanned_for)
    if restore_report:
        # 只在有回执时才带：旧服务端不认识这个字段会回 422，而它也不会派恢复作业
        payload["restore_report"] = list(restore_report)
    if cleanup_report:
        payload["cleanup_report"] = list(cleanup_report)
    if action_report:
        payload["action_report"] = list(action_report)
    return payload, oversize, errors


def _disk_free(path: Path) -> Optional[int]:
    try:
        usage = os.statvfs(str(path))
        return int(usage.f_bavail * usage.f_frsize)
    except (AttributeError, OSError):
        pass
    try:
        import shutil

        return int(shutil.disk_usage(str(path)).free)
    except (OSError, AttributeError):
        return None
