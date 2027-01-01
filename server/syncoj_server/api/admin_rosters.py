"""名单库与名单条目。"""

from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select

from ..context import AppContext
from ..errors import ApiError
from ..models import AgentBinding, Contest, EventLog, Roster, RosterEntry, utcnow
from ..schemas import (
    ApplyRosterIn,
    ApplyRosterOut,
    ConfirmIn,
    Page,
    RosterCreate,
    RosterDetailOut,
    RosterEntryIn,
    RosterEntryOut,
    RosterImportOut,
    RosterOut,
    SimpleAck,
    page_of,
)
from ..services import contest_time, rosters
from ..services.player_no import player_no_problem
from .admin import (
    AdminIdentity,
    _bulk_delete,
    _count,
    _counts_by,
    _first_overlong,
    _iso,
    require_admin,
    require_confirm,
)
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _roster_out(roster: Roster, entry_count: int) -> RosterOut:
    return RosterOut(
        id=roster.id,
        name=roster.name,
        note=roster.note,
        created_at=_iso(roster.created_at) or "",
        entry_count=entry_count,
    )


def _roster_entry_out(entry: RosterEntry) -> RosterEntryOut:
    return RosterEntryOut(
        id=entry.id,
        roster_id=entry.roster_id,
        player_no=entry.player_no,
        name=entry.name,
        seat=entry.seat,
        group_name=entry.group_name,
    )


@router.get("/rosters", response_model=Page[RosterOut])
def list_rosters(
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[RosterOut]:
    with ctx.db.session() as session:
        # 分页在 SQL 里做，条目数只数这一页的名单（名单名唯一，按名排序就是全序）
        total = _count(session, Roster)
        rows = list(
            session.execute(
                select(Roster).order_by(Roster.name).limit(page.limit).offset(page.offset)
            ).scalars()
        )
        counts = _counts_by(
            session, RosterEntry.roster_id, RosterEntry.id, [row.id for row in rows]
        )
        return page_of(
            [_roster_out(row, counts.get(row.id, 0)) for row in rows], total, page
        )


@router.post("/rosters", response_model=RosterOut)
def create_roster(
    payload: RosterCreate,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> RosterOut:
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="名单名称不能为空")
    with ctx.db.session() as session:
        if session.execute(select(Roster).where(Roster.name == name)).scalar_one_or_none():
            raise HTTPException(status_code=409, detail="名单名称已存在: %s" % name)
        roster = Roster(name=name, note=payload.note)
        session.add(roster)
        session.flush()
        return _roster_out(roster, 0)


@router.get("/rosters/{roster_id}", response_model=RosterDetailOut)
def get_roster(
    roster_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> RosterDetailOut:
    with ctx.db.session() as session:
        roster = session.get(Roster, roster_id)
        if roster is None:
            raise HTTPException(status_code=404, detail="名单不存在")
        entries = list(
            session.execute(
                select(RosterEntry)
                .where(RosterEntry.roster_id == roster_id)
                .order_by(RosterEntry.player_no)
            ).scalars()
        )
        return RosterDetailOut(
            **_roster_out(roster, len(entries)).model_dump(),
            entries=[_roster_entry_out(entry) for entry in entries],
        )


@router.patch("/rosters/{roster_id}", response_model=RosterOut)
def update_roster(
    roster_id: int,
    payload: RosterCreate,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> RosterOut:
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="名单名称不能为空")
    with ctx.db.session() as session:
        roster = session.get(Roster, roster_id)
        if roster is None:
            raise HTTPException(status_code=404, detail="名单不存在")
        clash = session.execute(
            select(Roster).where(Roster.name == name, Roster.id != roster_id)
        ).scalar_one_or_none()
        if clash is not None:
            raise HTTPException(status_code=409, detail="名单名称已存在: %s" % name)
        roster.name = name
        roster.note = payload.note
        session.flush()
        count = session.execute(
            select(func.count(RosterEntry.id)).where(RosterEntry.roster_id == roster_id)
        ).scalar_one()
        return _roster_out(roster, count)


def _bound_player_nos(session, roster_id: int) -> List[str]:
    """这份名单里**被机器绑着**的人的考号（去重、按考号排序）。

    机器绑的是名单条目（``agent_binding``），而条目被删时绑定随之级联删除 ——
    那台机器在这份名单里就没人了（只绑这一份的回到"未配对"，下一次心跳显示新的
    配对码），要教师**重新配一遍**。这件事必须先说出来：它是不可逆的**批量**解绑，而且完全静默
    （端点的说明原来只写"不动任何场次的选手" —— 对场次确实没动，机器被解绑了）。
    """
    rows = session.execute(
        select(RosterEntry.player_no)
        .join(AgentBinding, AgentBinding.roster_entry_id == RosterEntry.id)
        .where(RosterEntry.roster_id == roster_id)
        .order_by(RosterEntry.player_no)
    ).scalars()
    return list(dict.fromkeys(rows))


def _roster_in_use_error(bound: List[str], what: str) -> ApiError:
    """被机器绑着时**拒绝**，并给出台数、前几个人、以及出路。

    选拒绝而不是"允许但警告"，与结构性删除要打名字是同一条理由（§5.4）：这是不可逆的
    批量解绑，而一句"确定吗"在连续操作里会被手指记忆点掉。
    """
    shown = "、".join(bound[:3]) + ("…" if len(bound) > 3 else "")
    return ApiError(
        409,
        "roster_in_use",
        "%s里有 %d 台机器绑在上面的人（%s）。这么做会把这 %d 台机器全部解除配对 ——"
        "它们下次心跳会显示新的配对码，要一台台重新配。请先到「机器配对」里把这几台"
        "改派或解绑，再回来。"
        % (what, len(bound), shown, len(bound)),
        {"count": len(bound), "player_nos": bound[:20]},
    )


@router.delete("/rosters/{roster_id}", response_model=SimpleAck)
def delete_roster(
    roster_id: int,
    confirm: str = Query(..., min_length=1, max_length=200, description="原样输入名单名称"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """删除名单。

    **只删名单本身，不动任何场次的选手。** 名单是模板，场次的参赛者是从它
    复制出去的一份独立数据 —— 删模板不该牵动已发生的比赛。引用了这份名单的
    场次会被置空（``ON DELETE SET NULL``），只是"没预设名单了"而已。

    **但机器不适用这句话**：机器绑的是名单里的**人**（条目），条目会随名单一起被删，
    于是那批机器被解除配对、要重新配一遍。所以有机器绑着时**拒绝删除**，并说清代价
    （见 :func:`_roster_in_use_error`）。这条直接关系到"配对一次、之后 N 场比赛零人工"
    这个性质 —— 不能让人在以为"只是个模板"的时候把它悄悄拆掉。
    """
    with ctx.db.session() as session:
        roster = session.get(Roster, roster_id)
        if roster is None:
            return SimpleAck(ok=True, detail="名单不存在")
        require_confirm(roster.name, confirm, "名单名称")
        bound = _bound_player_nos(session, roster_id)
        if bound:
            raise _roster_in_use_error(bound, "这份名单")
        name = roster.name
        referenced = session.execute(
            select(func.count(Contest.id)).where(Contest.default_roster_id == roster_id)
        ).scalar_one()
        entries = _count(session, RosterEntry, RosterEntry.roster_id == roster_id)
        admin.confirm(
            "删除名单", counts={"名单条目": entries, "引用它的场次": int(referenced)},
            changes=["删除名单「%s」" % name], typed=confirm,
        )
        session.delete(roster)
    detail = "已删除名单 %s" % name
    if referenced:
        detail += "（%d 个场次仍保留各自的选手，只是不再指向这份名单）" % referenced
    return SimpleAck(ok=True, detail=detail)


@router.post("/rosters/{roster_id}/entries", response_model=RosterImportOut)
def import_roster_entries(
    roster_id: int,
    payload: List[RosterEntryIn],
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> RosterImportOut:
    """批量登记/更新名单条目。按 ``player_no`` 幂等 upsert。

    和题目导入一样逐条容错：某一行不合法只跳过那一行并在 ``errors`` 里说明。
    一份名单几十上百行，因为一个空格全部白填是没人能接受的。
    """
    if not payload:
        return RosterImportOut()
    if len(payload) > 5000:
        raise HTTPException(status_code=413, detail="单次最多导入 5000 条")

    result = RosterImportOut()
    with ctx.db.session() as session:
        roster = session.get(Roster, roster_id)
        if roster is None:
            raise HTTPException(status_code=404, detail="名单不存在")

        existing = {
            row.player_no: row
            for row in session.execute(
                select(RosterEntry).where(RosterEntry.roster_id == roster_id)
            ).scalars()
        }
        seen = set()
        for offset, item in enumerate(payload):
            line_no = offset + 1
            player_no = item.player_no.strip()
            problem = player_no_problem(player_no)
            if problem:
                result.skipped += 1
                result.errors.append("第 %d 行：%s" % (line_no, problem))
                continue
            # 姓名字段在库里是 VARCHAR(64/32)，超了 SQLite 也不会报错，只会静默
            # 存进去。宁可在这里逐条拒绝 —— 同一份名单重新导一次就能修好
            too_long = _first_overlong(
                (item.name, 64, "姓名"), (item.seat, 32, "座位"), (item.group_name, 64, "分组")
            )
            if too_long:
                result.skipped += 1
                result.errors.append("第 %d 行：%s" % (line_no, too_long))
                continue
            if player_no in seen:
                result.skipped += 1
                result.errors.append("第 %d 行：%s 在本次导入中重复" % (line_no, player_no))
                continue
            seen.add(player_no)

            row = existing.get(player_no)
            if row is None:
                row = RosterEntry(roster_id=roster_id, player_no=player_no)
                session.add(row)
                existing[player_no] = row
                result.created += 1
            else:
                result.updated += 1
            row.name = item.name
            row.seat = item.seat
            row.group_name = item.group_name
            session.flush()
            result.entries.append(_roster_entry_out(row))
    return result


@router.patch("/roster-entries/{entry_id}", response_model=RosterEntryOut)
def update_roster_entry(
    entry_id: int,
    payload: RosterEntryIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> RosterEntryOut:
    """改名单里的一条。改错了编号要能修，不必删了重加。"""
    with ctx.db.session() as session:
        entry = session.get(RosterEntry, entry_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="名单条目不存在")

        player_no = payload.player_no.strip()
        problem = player_no_problem(player_no)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        too_long = _first_overlong(
            (payload.name, 64, "姓名"), (payload.seat, 32, "座位"), (payload.group_name, 64, "分组")
        )
        if too_long:
            raise HTTPException(status_code=400, detail=too_long)

        if player_no != entry.player_no:
            clash = session.execute(
                select(RosterEntry).where(
                    RosterEntry.roster_id == entry.roster_id,
                    RosterEntry.player_no == player_no,
                    RosterEntry.id != entry_id,
                )
            ).scalar_one_or_none()
            if clash is not None:
                raise HTTPException(status_code=409, detail="名单里已经有 %s 了" % player_no)
            entry.player_no = player_no

        entry.name = payload.name
        entry.seat = payload.seat
        entry.group_name = payload.group_name
        session.flush()
        return _roster_entry_out(entry)


@router.post("/rosters/{roster_id}/entries/clear", response_model=SimpleAck)
def clear_roster_entries(
    roster_id: int,
    payload: ConfirmIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """清空名单里的全部条目（保留名单本身）。

    与删整份名单同一个理由要拦：机器绑的是条目，清空等于把这份名单上**所有**机器的
    配对照样解除掉。所以有机器绑着时拒绝，并说清是哪几个人。
    """
    with ctx.db.session() as session:
        roster = session.get(Roster, roster_id)
        if roster is None:
            raise HTTPException(status_code=404, detail="名单不存在")
        require_confirm(roster.name, payload.confirm, "名单名称")
        bound = _bound_player_nos(session, roster_id)
        if bound:
            raise _roster_in_use_error(bound, "这份名单")
        doomed = list(session.execute(
            select(RosterEntry.player_no).where(RosterEntry.roster_id == roster_id).order_by(RosterEntry.player_no)
        ).scalars())
        admin.confirm(
            "清空名单条目", players=doomed, changes=["清空名单「%s」" % roster.name], typed=payload.confirm
        )
        # 一条 DELETE：条目没有挂 ORM 级联（机器那一侧的外键是库里的 SET NULL，
        # 而且上面已经拒绝了有机器绑着的情况），不用逐行载入再删
        removed = _bulk_delete(session, RosterEntry, RosterEntry.roster_id == roster_id)
        name = roster.name
    return SimpleAck(ok=True, detail="已清空名单「%s」的 %d 条记录" % (name, removed))


@router.delete("/roster-entries/{entry_id}", response_model=SimpleAck)
def delete_roster_entry(
    entry_id: int,
    confirm: str = Query(..., min_length=1, max_length=200, description="原样输入考号"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """从名单里删掉一个人。

    **允许**（这本来就是"这个人走了"），但要把副作用如实说出来：绑在这条条目上的
    机器会被解除配对（外键 ``ON DELETE SET NULL``），它下次心跳会显示新的配对码。
    不说的话，教师只会看到"已移除 S001"，然后对着那台机器的配对码发愣 ——
    这条路径不像"删整份名单"那样带批量风险，所以拦它反而碍事。
    """
    with ctx.db.session() as session:
        entry = session.get(RosterEntry, entry_id)
        if entry is None:
            return SimpleAck(ok=True, detail="条目不存在")
        require_confirm(entry.player_no, confirm, "考号")
        player_no = entry.player_no
        holders = list(
            session.execute(
                select(AgentBinding.agent_id).where(AgentBinding.roster_entry_id == entry_id)
            ).scalars()
        )
        # 只绑这一条的机器会回到"未配对"；还绑着别的名单的照常干活
        orphaned = sum(
            1
            for agent_id in holders
            if session.execute(
                select(func.count(AgentBinding.id)).where(AgentBinding.agent_id == agent_id)
            ).scalar_one()
            == 1
        )
        admin.confirm(
            "从名单里删掉一个人", players=[player_no], counts={"回到未配对的机器": orphaned, "解除配对": len(holders)},
            typed=confirm, state=holders,
        )
        session.delete(entry)
    detail = "已从名单中移除 %s" % player_no
    if orphaned:
        detail += "（同时解除了 %d 台机器的配对，它们下次心跳会显示新的配对码）" % orphaned
    elif holders:
        detail += "（同时解除了 %d 台机器在这份名单里的配对）" % len(holders)
    return SimpleAck(ok=True, detail=detail)


@router.post("/contests/{contest_id}/players/apply-roster", response_model=ApplyRosterOut)
def apply_roster_to_contest(
    contest_id: int,
    payload: ApplyRosterIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ApplyRosterOut:
    """把名单应用到场次：名单里有而场次里没有的补上，已有的更新，默认不删人。

    ``prune=True`` 时会删掉"名单里没有"的选手，但**有代码或成绩的一个都不动**，
    并在 ``protected`` 里列出来告诉教师"这些人删不掉、也不该删"。

    名单是模板，场次是从它复制出去的独立数据 —— 这个动作是**显式**的，
    改了名单不会自动影响任何场次。
    """
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise HTTPException(status_code=404, detail="场次不存在")

        roster_id = payload.roster_id or contest.default_roster_id
        if roster_id is None:
            raise HTTPException(
                status_code=400,
                detail="这个场次还没指定名单，也没有传 roster_id —— 没什么可应用的",
            )
        if roster_id != contest.default_roster_id:
            admin.require_all_contests("应用本场默认名单以外的名单")
        roster = session.get(Roster, roster_id)
        if roster is None:
            raise HTTPException(status_code=404, detail="名单不存在: %s" % roster_id)

        entries = list(
            session.execute(
                select(RosterEntry)
                .where(RosterEntry.roster_id == roster_id)
                .order_by(RosterEntry.player_no)
            ).scalars()
        )
        report = rosters.apply_roster(session, contest_id, roster, entries, payload.prune)
        if report.pruned or contest_time.in_progress(contest, utcnow()):
            admin.confirm(
                "应用名单", contests=[contest.slug],
                counts={"新增选手": report.created, "更新选手": report.updated, "删除选手": report.pruned},
                changes=["应用名单「%s」" % roster.name],
                state=[(row.player_no, row.name, row.seat, row.group_name) for row in entries],
            )

        session.add(
            EventLog(
                level="info",
                category="roster_apply",
                contest_id=contest_id,
                message="应用名单「%s」：新增 %d，更新 %d，保留 %d%s"
                % (
                    roster.name,
                    report.created,
                    report.updated,
                    report.kept,
                    "，清理 %d" % report.pruned if report.pruned else "",
                ),
            )
        )

        return ApplyRosterOut(
            roster_id=roster.id,
            roster_name=roster.name,
            created=report.created,
            updated=report.updated,
            kept=report.kept,
            pruned=report.pruned,
            protected=list(report.protected),
        )
