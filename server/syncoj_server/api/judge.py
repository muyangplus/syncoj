"""评测机（worker）接口（§12）：poll（自报状态 + 领任务 + 取命令）、取内容、交结果。

凭据是管理端签发的评测机令牌（``/admin/judge-workers``），库里只存哈希。它只能做这里的
几件事：报状态并领任务、取**这个任务**要用的两份内容（代码、数据包）、交结果、报自己出错。
碰不到数据库、私钥，也读不到别的选手的代码。

``/lease`` 是旧评测机用的（不报状态、收不到命令）；新评测机只调 ``/poll``（§12.10）。
收到 ``uninstall`` 的评测机评完手上的任务后调 ``/goodbye``：服务端删掉它这一行（令牌随之失效）。
两者都遵守暂停与全局的「评测服务」开关：关着时不发任务。
"""

from __future__ import annotations

import time
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, Response

from ..context import AppContext
from ..errors import ApiError
from ..models import JudgeWorker, utcnow
from ..schemas import (
    JudgeFailIn, JudgeGoodbyeIn, JudgeLeaseOut, JudgePhaseIn, JudgePollIn, JudgePollOut, JudgeResultIn, JudgeWhoAmIOut,
    SimpleAck,
)
from ..security import hash_token
from ..judging import relocate
from ..services import builtin_judge, discovery, judge_workers
from ..services.ratelimit import RateLimitExceeded
from .deps import _bearer, get_ctx

router = APIRouter(prefix="/api/v1/judge", tags=["judge"])

#: 交回的结果里，除了三项成绩之外原样落进 result.json 的键
DETAIL_KEYS = (
    "judge", "isolated", "language", "compile_message", "cases", "subtasks", "precheck_warnings", "risk_events",
    "problem_type",
)


def require_judge_worker(request: Request, ctx: AppContext = Depends(get_ctx)) -> int:
    token_hash = hash_token(_bearer(request))
    with ctx.db.session() as session:
        worker = session.query(JudgeWorker).filter(JudgeWorker.token_hash == token_hash).one_or_none()
        if worker is None:
            raise ApiError(401, "unauthorized", "评测机令牌无效（被吊销了，或者抄错了）")
        worker.last_seen_at = utcnow()
        worker.last_seen_ip = request.client.host if request.client else None
        return worker.id


@router.get("/whoami", response_model=JudgeWhoAmIOut)
def whoami(
    request: Request,
    nonce: str = Query(..., pattern="^[0-9a-f]{32}$"),
    worker: str = Query(..., pattern="^[0-9a-f]{32}$"),
    ctx: AppContext = Depends(get_ctx),
) -> JudgeWhoAmIOut:
    """评测机找回服务端时的挑战应答（§12.24）：证明"这里就是签发你那个令牌的服务端"。

    不鉴权：评测机还没认出对面是谁之前，不能把令牌交出来。用那台评测机的令牌哈希算 HMAC，
    ``url`` 是服务端自己认定的地址；请求来自本机时是 ``127.0.0.1``。按来源 IP 限速。
    """
    client_ip = request.client.host if request.client else ""
    try:
        ctx.whoami_limiter.check(client_ip or "unknown", time.monotonic())
    except RateLimitExceeded as exc:
        raise ApiError(429, "rate_limited", exc.detail, headers={"Retry-After": str(exc.retry_after)})
    with ctx.db.session() as session:
        digests = [row[0] for row in session.query(JudgeWorker.token_hash)]
    digest = next((item for item in digests if relocate.worker_key(item) == worker), None)
    if digest is None:
        raise ApiError(404, "not_found", "这台服务端没有签发过这个评测机令牌")
    if client_ip == "::1" or client_ip.startswith("127."):
        url = "http://127.0.0.1:%d" % ctx.settings.http_port  # type: Optional[str]
    else:
        url = discovery.describe_advertised_url(ctx, client_ip or None)
    if url is None:
        raise ApiError(503, "no_public_url", "这台服务端还不知道自己的对外地址")
    return JudgeWhoAmIOut(url=url, nonce=nonce, mac=relocate.whoami_mac(digest, nonce, url))


def _enabled(ctx: AppContext, worker_id: int) -> bool:
    """这台评测机现在能不能领任务：没被暂停、评测服务开着。"""
    with ctx.db.session() as session:
        row = session.get(JudgeWorker, worker_id)
        return row is not None and row.enabled is not False and judge_workers.service_enabled(session)


@router.post("/lease", response_model=JudgeLeaseOut, responses={204: {"description": "没有待评的任务"}})
def lease(ctx: AppContext = Depends(get_ctx), worker_id: int = Depends(require_judge_worker)):
    """领下一个任务；没有（或这台评测机被暂停、评测服务关着）就 204。租约 15 分钟，过期没交结果的任务自动回到队列。"""
    if not _enabled(ctx, worker_id):
        return Response(status_code=204)
    leased = builtin_judge.lease_next(ctx, worker_id)
    if leased is None:
        return Response(status_code=204)
    return JudgeLeaseOut(**leased.to_payload())


@router.post("/poll", response_model=JudgePollOut)
def poll(
    payload: JudgePollIn,
    ctx: AppContext = Depends(get_ctx),
    worker_id: int = Depends(require_judge_worker),
) -> JudgePollOut:
    """自报状态；``want`` = 1 时顺带领一个任务；响应带管理端下的命令（§12.10）。
    ``running`` 里仍在它名下的任务续租 15 分钟；在它名下却没报的（派发的响应丢了）约 1 分钟后退回队列。

    有命令（``stop`` / ``restart`` / ``setup``）时不发任务：评测机要做的是评完手上的然后退出。
    暂停或评测服务关着时也不发任务，但命令照样送达。``slots`` 是管理端设定的并发数。
    """
    with ctx.db.session() as session:
        row = session.get(JudgeWorker, worker_id)
        if row is None:  # 恰好在这一刻被吊销
            raise ApiError(401, "unauthorized", "评测机令牌无效（被吊销了，或者抄错了）")
        judge_workers.record_poll(row, payload)
        builtin_judge.renew_leases(session, worker_id, payload.running or ())
        if payload.running is not None:
            builtin_judge.release_lost_leases(session, worker_id, payload.running)
        command = judge_workers.take_command(row, payload.boot_id)
        setup = judge_workers.setup_for_poll(session, row) if command == "setup" else None
        if command == "setup" and setup is None:
            command = "run"
        enabled = row.enabled is not False
        slots = judge_workers.slots_for_poll(row)
        service = judge_workers.service_enabled(session)
    task = None
    if payload.want and enabled and service and command == "run":
        # 只派这台评测机报了能力的题型（features 里的 ``type:*``）；没报的只评传统题（§12.13）
        types = builtin_judge.worker_types(payload.features)
        leased = builtin_judge.lease_next(ctx, worker_id, types=types, features=payload.features or ())
        if leased is not None:
            task = JudgeLeaseOut(**leased.to_payload())
    return JudgePollOut(task=task, command=command, setup=setup, enabled=enabled, slots=slots, service=service)


@router.post("/goodbye", response_model=SimpleAck)
def goodbye(
    payload: JudgeGoodbyeIn,
    ctx: AppContext = Depends(get_ctx),
    worker_id: int = Depends(require_judge_worker),
) -> SimpleAck:
    """卸载前的告别：只在管理端下过 ``uninstall`` 时认（否则 409 ``judge_worker_not_uninstalling``）。
    删行（令牌随之失效）、名下还在评的任务退回队列、记审计；本机评测机一并删 ``judge-local`` 目录。
    ``kind`` 是评测机接下来的清理方式，只进审计日志。"""
    with ctx.db.session() as session:
        row = session.get(JudgeWorker, worker_id)
        if row is None:
            raise ApiError(401, "unauthorized", "评测机令牌无效（被吊销了，或者抄错了）")
        if row.desired != "uninstall":
            raise ApiError(409, "judge_worker_not_uninstalling", "管理端没有要求这台评测机卸载")
        local = bool(row.is_local)
        kind = "local" if local else payload.kind
        judge_workers.forget_uninstalled(session, row, kind)
    if local:
        ctx.local_judge.remove_files(ctx.settings)
    return SimpleAck(ok=True, detail="已删除")


@router.get("/tasks/{task_id}/blobs/{sha256}")
def task_blob(
    task_id: int,
    sha256: str,
    ctx: AppContext = Depends(get_ctx),
    worker_id: int = Depends(require_judge_worker),
):
    """取任务要用的内容：只认这个任务的代码（提交答案题是清单里的答案文件）与它那道题的数据包。"""
    with ctx.db.session() as session:
        task = builtin_judge.leased_task(session, task_id, worker_id)
        if task is None:
            raise ApiError(404, "not_found", "任务不存在、不是你领的，或者已经结束")
        from ..models import Problem
        from sqlalchemy import select

        testdata = session.execute(
            select(Problem.testdata_sha256).where(
                Problem.contest_id == task.contest_id, Problem.ident == task.problem
            )
        ).scalar_one_or_none()
        allowed = {task.source_sha256, testdata}
        allowed.update(item.get("sha256") for item in builtin_judge.task_sources(task) if isinstance(item, dict))
        allowed.discard(None)
    if sha256 not in allowed or not ctx.blobs.has(sha256):
        raise ApiError(404, "not_found", "这份内容不属于这个任务")
    return FileResponse(str(ctx.blobs.path_for(sha256)), media_type="application/octet-stream")


@router.post("/tasks/{task_id}/result", response_model=SimpleAck)
def submit_result(
    task_id: int,
    payload: JudgeResultIn,
    ctx: AppContext = Depends(get_ctx),
    worker_id: int = Depends(require_judge_worker),
) -> SimpleAck:
    """交结果：写进 ``judge_result/<场次>/<选手>/<题目>/result.json``，扫描器随后收进矩阵。

    任务已被重测替换掉（或者不是你领的）时 404：那份结果对应的代码可能已经变了，丢掉。
    """
    document = {"score": payload.score, "max_score": payload.max_score, "status": payload.status}
    for key in DETAIL_KEYS:
        if key in payload.detail:
            document[key] = payload.detail[key]
    if not builtin_judge.complete(ctx, task_id, worker_id, document):
        raise ApiError(404, "not_found", "任务不存在、不是你领的，或者已经被重测替换")
    return SimpleAck(ok=True, detail="已记录")


@router.post("/tasks/{task_id}/phase", response_model=SimpleAck)
def report_phase(
    task_id: int,
    payload: JudgePhaseIn,
    ctx: AppContext = Depends(get_ctx),
    worker_id: int = Depends(require_judge_worker),
) -> SimpleAck:
    """评测机报告在评任务的阶段：``compiling``（编译中）/ ``judging``（评测中）。旧评测机不报。"""
    if not builtin_judge.set_phase(ctx, task_id, worker_id, payload.phase):
        raise ApiError(404, "not_found", "任务不存在、不是你领的，或者已经结束")
    return SimpleAck(ok=True, detail="已记录")


@router.post("/tasks/{task_id}/fail", response_model=SimpleAck)
def report_failure(
    task_id: int,
    payload: JudgeFailIn,
    ctx: AppContext = Depends(get_ctx),
    worker_id: int = Depends(require_judge_worker),
) -> SimpleAck:
    """评测机自己出错（沙箱起不来、checker 编译不过……）：退回队列，三次都失败就记失败。"""
    if not builtin_judge.fail(ctx, task_id, worker_id, payload.message):
        raise ApiError(404, "not_found", "任务不存在、不是你领的，或者已经结束")
    return SimpleAck(ok=True, detail="已退回队列")
