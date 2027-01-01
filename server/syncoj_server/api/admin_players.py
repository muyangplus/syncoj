"""场次里的选手：导入、修改、延时、删除。"""

from __future__ import annotations

from datetime import timedelta
from typing import List, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, func, or_, select

from ..context import AppContext
from ..errors import ApiError
from ..models import (
    CodeRestore,
    Contest,
    ContestStatus,
    EventLog,
    JudgeRun,
    Player,
    SourceFile,
    local_clock,
    utcnow,
)
from ..schemas import (
    CodeRestoreOut,
    Page,
    PlayerClearIn,
    PlayerExtensionIn,
    PlayerImportOut,
    PlayerOut,
    PlayerUpsert,
    SimpleAck,
    page_of,
)
from ..services import (
    bindings as agent_bindings,
    code_restore,
    contest_time,
    rosters,
    score_publish,
    submissions,
)
from ..services.player_no import player_no_problem
from .admin import (
    AdminIdentity,
    _counts_by,
    _first_overlong,
    _iso,
    _player_code_hashes,
    _reclaim_blobs,
    require_admin,
    require_confirm,
)
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.post("/contests/{contest_id}/players", response_model=PlayerImportOut)
def import_players(
    contest_id: int,
    payload: List[PlayerUpsert],
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> PlayerImportOut:
    """批量导入/更新选手。按 ``player_no`` 幂等 upsert。

    **这不是集合读取，所以不用列表信封**（``docs/reference/api-conventions.md`` §2）：
    它返回的是"这次导入干了什么"，前端要显示的是 ``created``/``updated``。
    顺带回传受影响的行，是因为导入之后常常紧接着"应用名单""批量配对"，
    调用方需要那些 id，不该再查一次。
    """
    if not payload:
        return PlayerImportOut()
    if len(payload) > 2000:
        raise HTTPException(status_code=413, detail="单次最多导入 2000 名选手")

    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise HTTPException(status_code=404, detail="场次不存在")

        existing = {
            row.player_no: row
            for row in session.execute(
                select(Player).where(Player.contest_id == contest_id)
            ).scalars()
        }
        touched: List[Player] = []
        created = 0
        updated = 0
        # 考号先整批验：这个接口没有逐条报错的回执，宁可整批拒绝，也不写进去一半
        problems = [
            "第 %d 条：%s" % (index + 1, problem)
            for index, item in enumerate(payload)
            for problem in [player_no_problem(item.player_no.strip())]
            if problem
        ]
        if problems:
            raise ApiError(400, "bad_request", "；".join(problems[:20]), {"errors": problems[:50]})
        for item in payload:
            number = item.player_no.strip()
            row = existing.get(number)
            if row is None:
                row = Player(contest_id=contest_id, player_no=number)
                session.add(row)
                existing[number] = row
                created += 1
            else:
                updated += 1
            row.name = item.name
            row.seat = item.seat
            row.group_name = item.group_name
            touched.append(row)

        # 必须先 flush 才能拿到自增主键 —— 新插入的行在 flush 前 id 为 None
        session.flush()
        return PlayerImportOut(
            created=created,
            updated=updated,
            players=[
                _player_out(row, has_agent=False, online=False, file_count=0, last_tick=None)
                for row in touched
            ],
        )


#: 选手列表的 ``order``：``no`` 按考号；``offline`` 离线的在前；``behind`` 没交的题多的在前
PlayerOrder = Literal["no", "offline", "behind"]


def _pick_players(
    ctx: AppContext,
    session,
    contest_id: int,
    page: PageParams,
    q: str,
    online: Optional[bool],
    order: PlayerOrder,
) -> Tuple[int, List[Player]]:
    """筛选、排序、分页，回 ``(筛选后的总数, 这一页)``。

    三件事都在服务端做：放在前端就只能作用于当前这一页，第二页上掉线的人
    既筛不出来、也排不到前面。
    """
    # 在线状态只在内存注册表里，换成选手 id 带进查询
    online_ids = [a.player_id for a in ctx.registry.all(contest_id) if a.online]
    filters = [Player.contest_id == contest_id]
    if q.strip():
        needle = q.strip()
        filters.append(
            or_(*(
                column.icontains(needle, autoescape=True)
                for column in (Player.player_no, Player.name, Player.seat)
            ))
        )
    if online is not None:
        filters.append(Player.id.in_(online_ids) if online else Player.id.not_in(online_ids))

    total = session.execute(select(func.count(Player.id)).where(*filters)).scalar_one()
    stmt = select(Player).where(*filters)
    if order == "behind":
        # 没交几道是按归题规则现算的，排不进 SQL：全部算完再切这一页
        everyone = list(session.execute(stmt.order_by(Player.player_no)).scalars())
        missing = {
            row.player_id: row.missing
            for row in submissions.progress(ctx, session, contest_id, everyone)
        }
        everyone.sort(key=lambda player: -missing[player.id])
        return total, everyone[page.offset:page.offset + page.limit]
    if order == "offline":
        stmt = stmt.order_by(case((Player.id.in_(online_ids), 1), else_=0))
    stmt = stmt.order_by(Player.player_no).limit(page.limit).offset(page.offset)
    return total, list(session.execute(stmt).scalars())


@router.get("/contests/{contest_id}/players", response_model=Page[PlayerOut])
def list_players(
    contest_id: int,
    page: PageParams = Depends(),
    q: str = Query("", max_length=64, description="考号、姓名或座位里的一段"),
    online: Optional[bool] = None,
    order: PlayerOrder = "no",
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[PlayerOut]:
    """选手名单。对外稳定接口：有 ``read_results`` 权限的访问令牌也能调。"""
    with ctx.db.session() as session:
        total, players = _pick_players(ctx, session, contest_id, page, q, online, order)
        # 两项统计都只算**这一页**的选手：曾经按全库分组再取用，
        # 机器、代码文件一多，翻一页选手列表就要扫一遍整张表。
        page_ids = [player.id for player in players]
        # "他有没有机器"按**这一场**的取人规则算（场次所用名单里的那条绑定，
        # 见 services/bindings.py）：与机器心跳时解析出的归属是同一个答案。
        contest = session.get(Contest, contest_id)
        with_machine = (
            {player.id for _, _, player in agent_bindings.agents_in_contest(session, contest)}
            if contest is not None and players
            else set()
        )
        file_counts = _counts_by(
            session,
            SourceFile.player_id,
            SourceFile.id,
            page_ids,
            SourceFile.deleted_at.is_(None),
        )
        restores = code_restore.summaries(session, page_ids)

    # 在线状态走内存注册表，不查库
    runtime_by_player = {a.player_id: a for a in ctx.registry.all(contest_id)}

    result = []
    for player in players:
        runtime = runtime_by_player.get(player.id)
        result.append(
            _player_out(
                player,
                has_agent=player.id in with_machine,
                online=bool(runtime and runtime.online),
                file_count=file_counts.get(player.id, 0),
                last_tick=runtime.last_tick_at if runtime else None,
                restore=restores.get(player.id),
            )
        )
    return page_of(result, total, page)


def _machines_for_player(session, player: Player) -> int:
    """这一场里落到这个选手身上的机器台数（同 ``/tick`` 的取人规则）。"""
    contest = session.get(Contest, player.contest_id)
    if contest is None:
        return 0
    return sum(
        1 for _, _, row in agent_bindings.agents_in_contest(session, contest) if row.id == player.id
    )


def _player_out(
    player: Player,
    has_agent: bool,
    online: bool,
    file_count: int,
    last_tick,
    restore: Optional[CodeRestoreOut] = None,
) -> PlayerOut:
    return PlayerOut(
        id=player.id,
        contest_id=player.contest_id,
        player_no=player.player_no,
        name=player.name,
        seat=player.seat,
        group_name=player.group_name,
        has_agent=has_agent,
        online=online,
        file_count=file_count,
        last_tick_at=_iso(last_tick),
        code_restore=restore,
        extra_minutes=int(player.extra_minutes or 0),
    )


def _player_row(ctx: AppContext, session, player: Player) -> PlayerOut:
    """单个选手的完整一行（机器、在线、代码数现查）。"""
    file_count = session.execute(
        select(func.count(SourceFile.id)).where(
            SourceFile.player_id == player.id, SourceFile.deleted_at.is_(None)
        )
    ).scalar_one()
    runtime = next(
        (a for a in ctx.registry.all(player.contest_id) if a.player_id == player.id), None
    )
    return _player_out(
        player,
        has_agent=bool(_machines_for_player(session, player)),
        online=bool(runtime and runtime.online),
        file_count=int(file_count),
        last_tick=runtime.last_tick_at if runtime else None,
        restore=code_restore.summary(session.get(CodeRestore, player.id)),
    )


@router.put("/players/{player_id}/extension", response_model=PlayerOut)
def set_player_extension(
    player_id: int,
    payload: PlayerExtensionIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> PlayerOut:
    """给一名选手单独延时（机器故障后补时）；``0`` 取消。

    只影响他自己：上传、心跳对账、考生页倒计时按他自己的结束时间算，其他人到点照常停收。
    场次等最后一名延时的选手到点才自动结束。

    场次**已经到点自动结束**之后才来补时也可以：把场次重新置为进行中（别人都过了自己的
    结束时间，不会因此多交）。提前手动结束的场次不会被重新打开 —— 那会让全场恢复收代码，
    只能由教师自己去改状态。
    """
    with ctx.db.session() as session:
        player = session.get(Player, player_id)
        if player is None:
            raise HTTPException(status_code=404, detail="选手不存在")
        contest = session.get(Contest, player.contest_id)
        minutes = payload.extra_minutes
        reopened = False
        if minutes:
            now = utcnow()
            if contest.is_archived:
                raise ApiError(409, "contest_archived", "场次已归档，不能延时")
            if contest.ends_at is None:
                raise HTTPException(status_code=409, detail="本场没有设结束时间，不需要延时")
            if contest.ends_at + timedelta(minutes=minutes) <= now:
                needed = int((now - contest.ends_at).total_seconds() // 60) + 1
                raise HTTPException(
                    status_code=409,
                    detail="延时 %d 分钟后仍早于现在，至少要 %d 分钟" % (minutes, needed),
                )
            if contest.status == ContestStatus.CLOSED:
                if contest.ends_at > now:
                    raise HTTPException(
                        status_code=409, detail="场次已提前结束，先在「场次管理」改回进行中再延时"
                    )
                contest.status = ContestStatus.RUNNING
                reopened = True

        previous = int(player.extra_minutes or 0)
        player.extra_minutes = minutes or None
        session.flush()
        withdrawn = score_publish.withdraw_if_reopened(session, contest, utcnow())
        if reopened or withdrawn:
            admin.confirm(
                "给选手延时", contests=[contest.slug], players=[player.player_no],
                changes=["延时：%d → %d 分钟" % (previous, minutes)]
                + (["场次重新置为进行中"] if reopened else [])
                + (["撤回已公布的成绩"] if withdrawn else []),
            )
        if previous != minutes or reopened:
            if minutes:
                message = "选手 %s 延时 %d 分钟，到 %s 结束" % (
                    player.player_no,
                    minutes,
                    local_clock(contest_time.player_ends_at(contest, player)),
                )
                if reopened:
                    message += "；场次重新置为进行中"
            else:
                message = "取消选手 %s 的延时（原 %d 分钟）" % (player.player_no, previous)
            session.add(
                EventLog(
                    level="info",
                    category="player_extension",
                    contest_id=contest.id,
                    player_id=player.id,
                    message=message,
                )
            )
        session.flush()
        return _player_row(ctx, session, player)


@router.patch("/players/{player_id}", response_model=PlayerOut)
def update_player(
    player_id: int,
    payload: PlayerUpsert,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> PlayerOut:
    """改一名选手。

    ``player_no`` 也能改，但要连带想清楚：它出现在已回收代码的落盘路径
    （``source/<场次>/<准考证号>/…``）与下发目标模板里。改完之后**已有文件的
    目录名不会跟着变** —— 这是有意的：把磁盘上的目录改名会让评测器配置
    与历史成绩一起失效。真要改名，请连同 `source/` 目录和评测器配置一起改。
    """
    with ctx.db.session() as session:
        player = session.get(Player, player_id)
        if player is None:
            raise HTTPException(status_code=404, detail="选手不存在")

        player_no = payload.player_no.strip()
        problem = player_no_problem(player_no)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        too_long = _first_overlong(
            (payload.name, 64, "姓名"), (payload.seat, 32, "座位"), (payload.group_name, 64, "分组")
        )
        if too_long:
            raise HTTPException(status_code=400, detail=too_long)

        if player_no != player.player_no:
            clash = session.execute(
                select(Player).where(
                    Player.contest_id == player.contest_id,
                    Player.player_no == player_no,
                    Player.id != player_id,
                )
            ).scalar_one_or_none()
            if clash is not None:
                raise HTTPException(status_code=409, detail="选手编号 %s 已被占用" % player_no)
            if contest_time.in_progress(session.get(Contest, player.contest_id), utcnow()):
                admin.confirm(
                    "比赛进行中修改考号", players=[player.player_no],
                    changes=["考号：%s → %s" % (player.player_no, player_no)],
                )
            player.player_no = player_no

        player.name = payload.name
        player.seat = payload.seat
        player.group_name = payload.group_name
        session.flush()

        return _player_row(ctx, session, player)


@router.delete("/players/{player_id}", response_model=SimpleAck)
def delete_player(
    player_id: int,
    confirm: str = Query(..., min_length=1, max_length=200, description="原样输入考号"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """删一名选手，连同他的代码台账与成绩（外键级联）。

    **不动他的机器。** 机器绑的是名单里的那个人，不是这场比赛的这条选手记录 ——
    删掉他在本场的参赛记录，不等于要作废他那台机器：同一个学生明天还有比赛，
    机器明天照样要用。作废机器请用「作废机器」，那是另一件事、也该由人显式做。

    这条在一次误删里是救命的：教师清场时删掉整场选手，如果连机器一起作废，
    第二天的比赛就得重新配对 50 台。
    """
    with ctx.db.session() as session:
        player = session.get(Player, player_id)
        if player is None:
            return SimpleAck(ok=True, detail="选手不存在")
        require_confirm(player.player_no, confirm, "考号")

        contest_id = player.contest_id
        player_no = player.player_no
        files = session.execute(
            select(func.count(SourceFile.id)).where(SourceFile.player_id == player_id)
        ).scalar_one()
        runs = session.execute(
            select(func.count(JudgeRun.id)).where(JudgeRun.player_id == player_id)
        ).scalar_one()
        # 只统计"有多少台机器绑到这个人身上"，用于回执 —— 但一台都不动
        bound_machines = _machines_for_player(session, player)

        hashes = _player_code_hashes(session, select(Player.id).where(Player.id == player_id))
        admin.confirm(
            "删除选手", players=[player_no], counts={"代码文件": files, "成绩": runs}, typed=confirm, state=hashes
        )
        session.delete(player)
        session.add(
            EventLog(
                level="warning",
                category="player_delete",
                contest_id=contest_id,
                message="删除选手 %s（代码 %d 条，成绩 %d 条）"
                % (player_no, files, runs),
            )
        )

    # 代码台账随选手级联删掉了；内容曾经不回收，永远留在 blobs/ 里
    _reclaim_blobs(ctx, hashes)
    detail = "已删除选手 %s（代码 %d 条，成绩 %d 条）" % (player_no, files, runs)
    if bound_machines:
        detail += "。他的 %d 台机器没有动 —— 那些机器绑的是人，不是这场比赛的记录" % (
            bound_machines
        )
    return SimpleAck(ok=True, detail=detail)


@router.post("/contests/{contest_id}/players/clear", response_model=SimpleAck)
def clear_players(
    contest_id: int,
    payload: PlayerClearIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """清空场次的选手名单。

    ``keep_with_submissions`` 默认 **True**：已经有代码或成绩的选手留着。
    理由和名单应用里的 ``prune`` 一样 —— 顺手把参赛者的提交一起删掉是不可逆的
    事故，而且它不报错。真要连提交一起清，得显式传 ``false``（界面上的按钮
    会写明这一点）。

    确认内容是**场次 slug**：这次删的不是某一个选手，而是"这场比赛的整份名单"。
    """
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise HTTPException(status_code=404, detail="场次不存在")
        require_confirm(contest.slug, payload.confirm, "场次标识")

        keep_with_submissions = payload.keep_with_submissions
        players = list(
            session.execute(select(Player).where(Player.contest_id == contest_id)).scalars()
        )
        protected_ids = rosters._players_with_evidence(session, contest_id)

        removed = 0
        protected = []
        doomed = []
        for player in players:
            if keep_with_submissions and player.id in protected_ids:
                protected.append(player.player_no)
                continue
            doomed.append(player.id)
        # 代码台账与版本历史随选手级联删掉；内容在提交后回收
        hashes = _player_code_hashes(session, doomed) if doomed else []
        admin.confirm(
            "清空选手", contests=[contest.slug], players=[row.player_no for row in players if row.id in doomed],
            counts={"删除选手": len(doomed), "保留选手": len(protected)}, typed=payload.confirm, state=hashes,
        )
        for player in players:
            if player.id in doomed:
                session.delete(player)
                removed += 1

        session.add(
            EventLog(
                level="warning",
                category="players_clear",
                contest_id=contest_id,
                message="清空选手名单：删除 %d 名，保留 %d 名（有提交）"
                % (removed, len(protected)),
            )
        )

    _reclaim_blobs(ctx, hashes)
    detail = "已删除 %d 名选手" % removed
    if protected:
        detail += "；保留 %d 名有提交的：%s" % (
            len(protected),
            "、".join(protected[:10]) + ("…" if len(protected) > 10 else ""),
        )
    return SimpleAck(ok=True, detail=detail)
