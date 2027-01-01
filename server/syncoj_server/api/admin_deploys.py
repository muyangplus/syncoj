"""下发任务。"""

from __future__ import annotations

from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select

from ..context import AppContext
from ..models import (
    Asset,
    Contest,
    DeployStatus,
    DeployTarget,
    DeployTask,
    EventLog,
    Player,
    utcnow,
)
from ..schemas import DeployCreate, DeployTargetOut, DeployTaskOut, Page, SimpleAck, page_of
from ..services.deploy import create_task, resolve_target_players, validate_dest_template
from .admin import AdminIdentity, _count, _iso, require_admin
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _deploy_dest_dir(payload: DeployCreate) -> str:
    """校验落点与覆盖方式，返回可入库的目录模板。定时下发（``admin_schedule.py``）共用。"""
    # 顺序很重要：先剥掉末尾多余的斜杠（"exam/" 是教师的自然写法），
    # 再把剩下的部分交给校验。
    #
    # 反过来先 strip("/") 再校验是错的 —— 那会把 "/etc" 就地洗成 "etc"
    # 然后顺利通过，等于校验形同虚设。落点虽然仍被限制在 deploy_root 内，
    # 但"绝对路径"这个明确错误意图被静默重新解释了，教师无从察觉。
    #
    # dest_dir 支持 {player_no} 占位符（全员下发时每台机器的目标目录不同），
    # 校验时先把它换成一个合法样例再走路径规则，但**入库的是模板本身**。
    raw_dest = (payload.dest_dir or "").strip()
    if raw_dest:
        try:
            dest_dir = validate_dest_template(raw_dest)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    else:
        dest_dir = ""

    if payload.mode not in ("overwrite", "skip_exist"):
        raise HTTPException(status_code=400, detail="mode 只能是 overwrite 或 skip_exist")
    return dest_dir


@router.post("/contests/{contest_id}/deploys", response_model=DeployTaskOut)
def create_deploy(
    contest_id: int,
    payload: DeployCreate,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> DeployTaskOut:
    """创建下发任务。

    注意这里**只建任务**，不推送。Agent 会在下一次 tick 里自己领走 ——
    轮询架构下服务端没有"推"这个动作，这也意味着离线机器重连后会自动补上。
    """
    dest_dir = _deploy_dest_dir(payload)

    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise HTTPException(status_code=404, detail="场次不存在")
        asset = session.get(Asset, payload.asset_id)
        if asset is None or asset.contest_id != contest_id:
            raise HTTPException(status_code=404, detail="资源不存在或不属于本场次")

        players = _resolve_target_players(session, contest_id, payload)
        if not players:
            raise HTTPException(status_code=400, detail="下发目标为空，没有匹配到任何选手")

        task = create_task(
            session, asset, players,
            target_kind=payload.target_kind, target_group=payload.target_group,
            dest_dir=dest_dir, mode=payload.mode,
        )
        admin.confirm(
            "下发文件", contests=[contest.slug], players=[player.player_no for player in players],
            changes=["下发「%s」到 %s" % (asset.filename, dest_dir)], state=asset.sha256,
        )
        return _one_deploy_task_out(session, task, include_targets=False)


def _resolve_target_players(session, contest_id: int, payload: DeployCreate) -> List[Player]:
    try:
        return resolve_target_players(
            session, contest_id, payload.target_kind, payload.player_ids, payload.target_group
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/contests/{contest_id}/deploys", response_model=Page[DeployTaskOut])
def list_deploys(
    contest_id: int,
    page: PageParams = Depends(),
    include_targets: bool = False,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[DeployTaskOut]:
    with ctx.db.session() as session:
        # 一页任务固定三条查询（任务 / 资产 / 按状态分组计数），外加要明细时的一条；
        # 曾经是逐任务各查一次资产、一次全部目标 —— 任务一多就是几百条查询。
        total = _count(session, DeployTask, DeployTask.contest_id == contest_id)
        tasks = list(
            session.execute(
                select(DeployTask)
                .where(DeployTask.contest_id == contest_id)
                .order_by(DeployTask.id.desc())
                .limit(page.limit)
                .offset(page.offset)
            ).scalars()
        )
        task_ids = [task.id for task in tasks]
        asset_ids = sorted({task.asset_id for task in tasks})
        assets = (
            {
                asset.id: asset
                for asset in session.execute(
                    select(Asset).where(Asset.id.in_(asset_ids))
                ).scalars()
            }
            if asset_ids
            else {}
        )
        counts = _deploy_status_counts(session, task_ids)
        targets = _deploy_targets_out(session, task_ids) if include_targets else {}
        out = [
            _deploy_task_out(
                task,
                assets.get(task.asset_id),
                counts.get(task.id, {}),
                targets.get(task.id, []),
            )
            for task in tasks
        ]
        return page_of(out, total, page)


@router.get("/deploys/{task_id}", response_model=DeployTaskOut)
def get_deploy(
    task_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> DeployTaskOut:
    with ctx.db.session() as session:
        task = session.get(DeployTask, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="下发任务不存在")
        return _one_deploy_task_out(session, task, include_targets=True)


@router.post("/deploys/{task_id}/cancel", response_model=SimpleAck)
def cancel_deploy(
    task_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """取消下发。

    只把**未完成**的目标置为 cancelled —— 已经收下文件的机器不回滚。要求 Agent
    删掉已下发的文件是危险动作（可能误删教师自己放的文件），不做。
    """
    with ctx.db.session() as session:
        task = session.get(DeployTask, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="下发任务不存在")
        # 按目标的**当前**状态判断，与界面上显示的是同一个判据
        counts = _deploy_status_counts(session, [task_id]).get(task_id, {})
        if _derive_task_status(task, counts) == DeployStatus.DONE:
            raise HTTPException(status_code=409, detail="任务已完成，无法取消")

        affected = 0
        for target in session.execute(
            select(DeployTarget).where(
                DeployTarget.task_id == task_id,
                DeployTarget.status.in_((DeployStatus.PENDING, DeployStatus.READY)),
            )
        ).scalars():
            target.status = DeployStatus.CANCELLED
            affected += 1
        if task.cancelled_at is None:
            task.cancelled_at = utcnow()
        session.add(
            EventLog(
                level="info",
                category="deploy_cancelled",
                contest_id=task.contest_id,
                message="下发任务 #%d 已取消，%d 个未完成目标被终止" % (task_id, affected),
            )
        )
    return SimpleAck(ok=True, detail="已取消 %d 个未完成目标" % affected)


@router.post("/deploys/{task_id}/retry", response_model=SimpleAck)
def retry_deploy(
    task_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """把失败的目标重置为待下发，让 Agent 下一轮重新领取。"""
    with ctx.db.session() as session:
        task = session.get(DeployTask, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="下发任务不存在")

        affected = 0
        for target in session.execute(
            select(DeployTarget).where(
                DeployTarget.task_id == task_id,
                DeployTarget.status == DeployStatus.FAILED,
            )
        ).scalars():
            target.status = DeployStatus.PENDING
            target.retry_count += 1
            target.failure_count = 0
            target.last_error = None
            affected += 1
        if affected:
            # 重试 = 重新开始下发：已取消的任务不撤销取消的话，这几个目标
            # 永远不会被派发（派发只看没取消的任务），重试按钮就成了摆设
            task.cancelled_at = None
    return SimpleAck(ok=True, detail="已重置 %d 个失败目标" % affected)


def _deploy_status_counts(session, task_ids: List[int]) -> Dict[int, Dict[str, int]]:
    """``{task_id: {目标状态: 台数}}`` —— 一条 ``GROUP BY`` 算完一页任务。"""
    result: Dict[int, Dict[str, int]] = {}
    if not task_ids:
        return result
    for task_id, status_, count in session.execute(
        select(DeployTarget.task_id, DeployTarget.status, func.count(DeployTarget.id))
        .where(DeployTarget.task_id.in_(task_ids))
        .group_by(DeployTarget.task_id, DeployTarget.status)
    ).all():
        result.setdefault(int(task_id), {})[status_] = int(count)
    return result


def _deploy_targets_out(session, task_ids: List[int]) -> Dict[int, List[DeployTargetOut]]:
    """``{task_id: 逐选手进度}``，每个任务内按考号排序。一条查询取完一页任务。"""
    result: Dict[int, List[DeployTargetOut]] = {}
    if not task_ids:
        return result
    for target, player_no in session.execute(
        select(DeployTarget, Player.player_no)
        .join(Player, DeployTarget.player_id == Player.id)
        .where(DeployTarget.task_id.in_(task_ids))
        .order_by(DeployTarget.task_id, Player.player_no)
    ):
        result.setdefault(int(target.task_id), []).append(
            DeployTargetOut(
                player_id=target.player_id,
                player_no=player_no,
                status=target.status,
                bytes_done=int(target.bytes_done),
                retry_count=int(target.retry_count),
                last_error=target.last_error,
            )
        )
    return result


def _one_deploy_task_out(session, task: DeployTask, include_targets: bool) -> DeployTaskOut:
    """单个任务的出参（建任务、看详情）。与列表走同一套计数与明细查询。"""
    counts = _deploy_status_counts(session, [task.id]).get(task.id, {})
    targets = _deploy_targets_out(session, [task.id]).get(task.id, []) if include_targets else []
    return _deploy_task_out(task, session.get(Asset, task.asset_id), counts, targets)


def _deploy_task_out(
    task: DeployTask,
    asset: Optional[Asset],
    counts: Dict[str, int],
    targets: List[DeployTargetOut],
) -> DeployTaskOut:
    return DeployTaskOut(
        id=task.id,
        contest_id=task.contest_id,
        asset_id=task.asset_id,
        filename=asset.filename if asset else "<已删除>",
        size=int(asset.size) if asset else 0,
        sha256=asset.sha256 if asset else "",
        target_kind=task.target_kind,
        dest_dir=task.dest_dir,
        mode=task.mode,
        status=_derive_task_status(task, counts),
        created_at=_iso(task.created_at) or "",
        total=sum(counts.values()),
        done=counts.get(DeployStatus.DONE, 0),
        failed=counts.get(DeployStatus.FAILED, 0),
        pending=counts.get(DeployStatus.PENDING, 0) + counts.get(DeployStatus.READY, 0),
        cancelled=counts.get(DeployStatus.CANCELLED, 0),
        targets=targets,
    )


def _derive_task_status(task: DeployTask, counts: Dict[str, int]) -> str:
    """任务状态**每次读时**由目标聚合得出，库里不存 —— 存了就会和目标对不上。

    单独维护出过的问题：某个目标失败后任务状态仍是 pending，进度条卡在 90%
    永远不动；重排过的任务仍记着 done，取消接口报"已完成，无法取消"。

    判据（``counts`` 是 ``{目标状态: 台数}``）：

    * 教师取消过（``cancelled_at``）→ cancelled
    * 还有 pending / ready 的目标 → pending（还在下发）
    * 都停了：有失败的 → failed（含部分失败）；没失败但有被取消的 → cancelled
      （取消后又重试过、剩下的是取消那次留下的）；否则 → done
    * 没有任何目标 → pending（建任务时就拒绝了空目标，只在目标被连带删光后出现）
    """
    if task.cancelled_at is not None:
        return DeployStatus.CANCELLED
    if not sum(counts.values()):
        return DeployStatus.PENDING
    if counts.get(DeployStatus.PENDING, 0) + counts.get(DeployStatus.READY, 0):
        return DeployStatus.PENDING
    if counts.get(DeployStatus.FAILED, 0):
        return DeployStatus.FAILED
    if counts.get(DeployStatus.CANCELLED, 0):
        return DeployStatus.CANCELLED
    return DeployStatus.DONE


@router.delete("/deploys/{task_id}", response_model=SimpleAck)
def delete_deploy(
    task_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """删掉一条下发记录。

    **不会撤回已经落地的文件** —— 客户端那边的文件不归服务端管。
    它做的是"把这条任务从列表里去掉"，包括还没完成的那些（等于放弃它）：
    删掉之后 Agent 下一轮 tick 不会再领到这个作业。

    还没完成的作业被删时要提醒一句：教师很可能以为"删除 = 取消下发"，
    而实际上那台机器上的半份文件会留在硬盘上（``.part`` 分片）。
    真要停止下发应该用「取消」，它会保留记录、只是不再派发。
    """
    with ctx.db.session() as session:
        task = session.get(DeployTask, task_id)
        if task is None:
            return SimpleAck(ok=True, detail="下发记录不存在")
        asset = session.get(Asset, task.asset_id)
        filename = asset.filename if asset else "?"
        counts: Dict[str, int] = {}
        for target in session.execute(
            select(DeployTarget).where(DeployTarget.task_id == task_id)
        ).scalars():
            counts[target.status] = counts.get(target.status, 0) + 1
        unfinished = counts.get(DeployStatus.PENDING, 0) + counts.get(DeployStatus.READY, 0)
        contest_id = task.contest_id
        admin.confirm(
            "删除下发记录", counts={"还没下完的机器": unfinished}, changes=["删除「%s」的下发记录" % filename]
        )
        session.delete(task)
        session.add(
            EventLog(
                level="info",
                category="deploy_delete",
                contest_id=contest_id,
                message="删除下发记录「%s」（未完成 %d 台）" % (filename, unfinished),
            )
        )

    detail = "已删除下发记录「%s」" % filename
    if unfinished:
        detail += "。有 %d 台还没下完，它们不会再收到这个作业，但已经落地的部分文件会留在机器上" % unfinished
    return SimpleAck(ok=True, detail=detail)
