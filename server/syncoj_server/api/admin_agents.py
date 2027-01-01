"""考试机：配对、改派、解绑、卸载、诊断，以及选手状态页的在线列表。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select

from ..context import AppContext
from ..errors import ApiError
from ..models import Agent, AgentBinding, AgentDiagnostic, Contest, EventLog, RosterEntry, utcnow
from ..schemas import (
    GLOBAL_CONFIRM,
    AgentBindingOut,
    AgentRuntimeOut,
    AnnounceStatusOut,
    BindByCodeIn,
    BindMachineIn,
    BindResultOut,
    CloneAlertOut,
    ConfirmIn,
    DiagnosticsOut,
    Page,
    PendingMachineOut,
    RebindAgentIn,
    SetAgentContestIn,
    SimpleAck,
    page_of,
    slice_page,
)
from ..services import bindings as agent_bindings, discovery, enrollment, scan_missing, uninstall
from .admin import AdminIdentity, _iso, require_admin, require_confirm
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


# --------------------------------------------------------------------------- #
# 机器配对
# --------------------------------------------------------------------------- #
#
# 机器绑的是**名单里的某个人**，不是某场比赛的选手 —— 所以配对是永久的，
# 同一个学生换一场比赛不用重新配。教师在这里做的事只有一件：
# 把"机器上显示的那串 6 位数字"对应到名单里的一个人。


def _announce_status(ctx: AppContext) -> AnnounceStatusOut:
    announcer = ctx.announcer
    sent = announcer.last_sent_at
    return AnnounceStatusOut(
        enabled=bool(ctx.settings.announce_enabled and ctx.signing_key is not None),
        port=ctx.settings.announce_port,
        boot_id=announcer.boot_id,
        last_sent_at=(
            datetime.fromtimestamp(sent, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if sent else None
        ),
        last_url=announcer.last_url,
        last_error=announcer.last_error,
    )


def _machine_label(agent: Agent) -> str:
    """预演里怎么称呼一台机器。"""
    return "%s（#%d）" % (agent.hostname or agent.machine_id[:16], agent.id)


@router.get("/machines/announce", response_model=AnnounceStatusOut)
def announce_status(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> AnnounceStatusOut:
    """服务端主动通告（§11）的现状：最近一次喊的是哪个地址、喊不出去的原因。"""
    return _announce_status(ctx)


@router.post("/machines/announce", response_model=AnnounceStatusOut)
def announce_now(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> AnnounceStatusOut:
    """「召集机器」：立即在局域网里喊一次。

    机器听到后到通告里的地址上做挑战应答、验过签才切换（见 ``/agent/whoami``）。
    后台任务每秒看一次这个请求，所以返回的状态可能还是上一次的；界面过一两秒再读。
    """
    ctx.announcer.request_now()
    return _announce_status(ctx)


@router.get("/machines/pending", response_model=Page[PendingMachineOut])
def list_pending_machines(
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[PendingMachineOut]:
    """待配对的机器。

    按**最后心跳时间倒序**：教师站在机器前读配对码时，那台机器刚刚才心跳过，
    它就应该在最上面。按注册时间排会让人从一堆久未上线的机器里翻找。
    """
    now = utcnow()
    with ctx.db.session() as session:
        # 这个集合会无限增长（每次重装 Agent 都是一条新行），所以真分页
        total = session.execute(
            select(func.count(Agent.id)).where(
                ~Agent.bindings.any(), Agent.revoked_at.is_(None)
            )
        ).scalar_one()
        agents = list(
            session.execute(
                select(Agent)
                .where(~Agent.bindings.any(), Agent.revoked_at.is_(None))
                .order_by(Agent.last_seen_at.desc().nullslast(), Agent.id)
                .limit(page.limit)
                .offset(page.offset)
            ).scalars()
        )
        peers = _fingerprint_peer_counts(session)

    result = []
    for agent in agents:
        expires_in = None
        if agent.pair_code_expires_at is not None:
            expires_in = int((agent.pair_code_expires_at - now).total_seconds())
        result.append(
            PendingMachineOut(
                id=agent.id,
                machine_id=agent.machine_id,
                hostname=agent.hostname,
                os_info=agent.os_info,
                agent_version=agent.agent_version,
                machine_uuid=agent.machine_uuid,
                machine_fingerprint=agent.machine_fingerprint,
                created_at=_iso(agent.enrolled_at) or "",
                last_seen_at=_iso(agent.last_seen_at),
                seconds_since_seen=(
                    (now - agent.last_seen_at).total_seconds()
                    if agent.last_seen_at is not None
                    else None
                ),
                pair_code_expires_in=expires_in,
                fingerprint_peers=peers.get(agent.machine_fingerprint or "", 0),
            )
        )
    return page_of(result, total, page)


def _fingerprint_peer_counts(session) -> Dict[str, int]:
    """每个指纹上总共挂了几台机器。

    含已配对的是有意的：告警要回答的是"这份镜像是不是克隆出来的"，
    而克隆出来的机器里，先配对好的那几台恰恰是证据。
    """
    counts = dict(
        session.execute(
            select(Agent.machine_fingerprint, func.count(Agent.id))
            .where(Agent.machine_fingerprint.isnot(None), Agent.revoked_at.is_(None))
            .group_by(Agent.machine_fingerprint)
        ).all()
    )
    return {str(key): int(value) for key, value in counts.items()}


@router.get("/machines/clone-alerts", response_model=Page[CloneAlertOut])
def list_clone_alerts(
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[CloneAlertOut]:
    """疑似克隆镜像：多台机器共用同一个硬件指纹。

    正常情况下每台物理机的 SMBIOS UUID 都不同。撞了指纹说明镜像是在某台机器
    **跑过之后**才克隆的 —— 那批机器里可能已经有人的凭据被一起拷了进去，
    配对与成绩归属都有串的风险，值得教师停下来看一眼。

    **但要分清"还没配对"和"已经配给了人"。** 一份镜像装遍整间机房时撞指纹是必然
    也是正常的：一台都还没配对时，没有任何人的身份可被冒领，界面就不该指控"混进了
    别人的凭据"。所以这里如实给出 ``bound_count``，由界面决定该报警还是该说明。
    """
    with ctx.db.session() as session:
        agents = list(
            session.execute(
                select(Agent)
                .where(Agent.machine_fingerprint.isnot(None), Agent.revoked_at.is_(None))
                .order_by(Agent.machine_fingerprint)
            ).scalars()
        )
        # 一次查完，不逐台读 agent.bindings：每台机器一条查询，几百台就是几百条
        paired_ids = set(session.execute(select(AgentBinding.agent_id).distinct()).scalars())

    grouped: Dict[str, List[str]] = {}
    bound: Dict[str, int] = {}
    for agent in agents:
        fingerprint = agent.machine_fingerprint or ""
        label = agent.hostname or agent.machine_id or "?"
        if agent.id not in paired_ids:
            label += "（待配对）"
        else:
            bound[fingerprint] = bound.get(fingerprint, 0) + 1
        grouped.setdefault(fingerprint, []).append(label)

    alerts = [
        CloneAlertOut(
            fingerprint=fingerprint,
            machine_count=len(names),
            bound_count=bound.get(fingerprint, 0),
            hostnames=sorted(names),
        )
        for fingerprint, names in sorted(grouped.items())
        if len(names) > 1
    ]
    return slice_page(alerts, page)


@router.post("/machines/bind-by-code", response_model=BindResultOut)
def bind_machine_by_code(
    payload: BindByCodeIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> BindResultOut:
    """按配对码配对：机器上显示什么，教师就输什么。

    这是主路径。配对码六位数字、限时、用一次即作废 —— 它**只在绑定时用**，
    配对之后认机器靠 machine_uuid。
    """
    now = utcnow()
    with ctx.db.session() as session:
        entry = session.get(RosterEntry, payload.roster_entry_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="名单条目不存在")

        matches = enrollment.find_unbound_by_pair_code(session, payload.pair_code, now)
        if len(matches) > 1:
            # 同一个码对上了好几台：绑哪一台都是猜。宁可让教师在列表里按机器绑
            raise ApiError(
                409,
                "conflict",
                "这个配对码同时对上了 %d 台机器，没法确定是哪一台。"
                "请在「待配对机器」列表里直接选那台机器绑定，或让它重启 Agent 换一个码。"
                % len(matches),
                {"matches": len(matches)},
            )
        agent = matches[0] if matches else None
        if agent is None:
            # 不区分"没这个码"和"码过期了"：对外说法一致，
            # 免得有人拿它当预言机去猜码
            raise ApiError(
                404,
                "pair_code_invalid",
                "配对码不存在或已过期。让机器重新注册一次即可刷新（重启 Agent 服务）。",
            )
        return _do_bind(session, agent, entry, now, ctx)


@router.post("/machines/{agent_id}/bind", response_model=BindResultOut)
def bind_machine_by_id(
    agent_id: int,
    payload: BindMachineIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> BindResultOut:
    """按机器配对（教师从列表里按主机名点选）。

    给了 ``pair_code`` 就必须对得上 —— 机器名可能是重复的（克隆镜像、
    默认 hostname），而配对码是唯一能证明"教师确实站在这台机器前面"的东西。
    """
    now = utcnow()
    with ctx.db.session() as session:
        agent = session.get(Agent, agent_id)
        if agent is None or agent.revoked_at is not None:
            raise HTTPException(status_code=404, detail="这台机器不在待配对列表里")

        if payload.pair_code and not enrollment.pair_code_is_valid(
            agent, payload.pair_code, now
        ):
            raise ApiError(
                400,
                "pair_code_invalid",
                "配对码不对（或已过期）。请对着机器上的配对码重新输入。",
            )

        entry = session.get(RosterEntry, payload.roster_entry_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="名单条目不存在")
        return _do_bind(session, agent, entry, now, ctx)


def _do_bind(
    session, agent: Agent, entry: RosterEntry, now, ctx: AppContext = None
) -> BindResultOut:
    try:
        outcome = enrollment.bind_machine(session, agent, entry, now)
    except enrollment.BootstrapRejected as exc:
        # 把服务层的 StatusCode + Code 原样透出去：前端要拿 code 区分
        # "这台机器已经属于别人"和"这个人已经有机器了"（两者的补救动作不同）
        raise ApiError(exc.status_code, exc.code, exc.detail)

    if ctx is not None:
        # 配对码是一次性的：绑上了就把它从内存里忘掉，
        # 否则哪天解绑之后服务端还会回一个早就作废的数字
        ctx.pair_codes.forget(agent.id)

    return _bind_result(
        session,
        outcome.agent,
        outcome.entry,
        "已把机器配对给 %s%s。它下一轮心跳就会去找自己该在的场次"
        % (outcome.entry.player_no, "（%s）" % outcome.entry.name if outcome.entry.name else ""),
    )


def _bind_result(session, agent: Agent, entry: RosterEntry, detail: str) -> BindResultOut:
    """配对 / 改派的回执，带上其他名单里的同名建议（§4.6 智能匹配）。"""
    from .admin_bindings import machine_suggestions

    name = entry.roster.name if entry.roster else ""
    return BindResultOut(
        agent_id=agent.id,
        roster_entry_id=entry.id,
        player_no=entry.player_no,
        roster_name=name,
        detail=detail,
        suggestions=machine_suggestions(session, agent.id),
    )


@router.delete("/machines/pending/{agent_id}", response_model=SimpleAck)
def revoke_pending_machine(
    agent_id: int,
    confirm: str = Query(..., min_length=1, max_length=200, description="原样输入主机名"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """把一台待配对的机器从列表里去掉（认错机器、测试机、刷注册的垃圾）。

    作废它的凭据 —— 那台机器下次心跳会拿到 401，然后等下一次开机由注册单元
    重新注册。真正的垃圾机器应该先吊销统一密钥，否则它会一直回来。

    **硬删**，与 :func:`revoke_agent` 同理：曾经只打 ``revoked_at`` 标记，而
    ``machine_uuid`` 有唯一约束、认回时又不看作废的行 —— 同一台机器再注册就撞约束
    500，"它下次开机还会回来"这句话不成立。
    """
    with ctx.db.session() as session:
        agent = session.get(Agent, agent_id)
        if agent is None or agent.is_paired:
            return SimpleAck(ok=True, detail="这台机器不在待配对列表里")
        # 主机名可能是空的（Agent 读不到 hostname 时），退回 machine_id 作为标识 ——
        # 空字符串会让"原样输入"变成一个谁都不用输入的空操作
        require_confirm(agent.hostname or agent.machine_id, confirm, "机器名")
        admin.confirm("移除待配对机器", machines=[_machine_label(agent)], typed=confirm, state=agent.machine_id)
        session.delete(agent)
    ctx.registry.forget(agent_id)
    ctx.pair_codes.forget(agent_id)
    return SimpleAck(ok=True, detail="已移除")


@router.post("/machines/pending/clear", response_model=SimpleAck)
def clear_pending_machines(
    payload: ConfirmIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """清空待配对列表。

    典型场景：机房做镜像时忘了通用化，50 台克隆机全冒出来了 ——
    教师修好镜像之后要把这一堆清掉重来。

    这是**范围**删除（没有单个名字可打），所以确认内容是全局面量 ``all``。

    **先吊销统一密钥再清**，否则那批机器下次心跳拿到 401、等下次开机又回来。
    """
    require_confirm(GLOBAL_CONFIRM, payload.confirm, "清空确认")
    with ctx.db.session() as session:
        rows = list(
            session.execute(
                select(Agent).where(
                    ~Agent.bindings.any(), Agent.revoked_at.is_(None)
                )
            ).scalars()
        )
        admin.confirm("清空待配对机器", machines=[_machine_label(agent) for agent in rows], typed=payload.confirm)
        # 硬删（理由见 revoke_pending_machine）：打标记会让整批机器永久回不来
        for agent in rows:
            session.delete(agent)
        if rows:
            session.add(
                EventLog(
                    level="warning",
                    category="machines_clear",
                    message="清空待配对机器 %d 台" % len(rows),
                )
            )
        ids = [agent.id for agent in rows]

    for agent_id in ids:
        ctx.registry.forget(agent_id)
        ctx.pair_codes.forget(agent_id)

    detail = "已移除 %d 台待配对机器" % len(rows)
    if rows:
        detail += "。它们下次开机还会回来 —— 要挡住请先吊销统一密钥"
    return SimpleAck(ok=True, detail=detail)


# --------------------------------------------------------------------------- #
# 在线状态、改派与解绑、卸载、诊断
# --------------------------------------------------------------------------- #


@router.get("/contests/{contest_id}/agents", response_model=Page[AgentRuntimeOut])
def list_agents(
    contest_id: int,
    page: PageParams = Depends(),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[AgentRuntimeOut]:
    """这场比赛的机器台账 + 在线状态。

    **台账来自数据库，在线状态来自内存注册表。** 两者都要，缺一不可：

    * 只读注册表的话，机器在"配对完成"到"第一次心跳"之间是**看不见的** ——
      而教师刚配对完，正是最想确认"它到底认到没有"的那一刻
    * 只读库的话，就永远不知道谁在线

    所以先按"绑的人在这场比赛的名单里"从库里捞出全部机器（这就是台账），
    再用注册表里的心跳信息盖上在线状态。还没心跳过的机器显示为离线。
    """
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise HTTPException(status_code=404, detail="场次不存在")

        # 机器绑的是"人"，而这个人算不算"这场比赛的人"取决于场次所用的名单
        # （services/bindings.py）。显式指定了别的场次的机器不在这里出现 ——
        # 它已经明确说了自己归哪一场。
        resolved = agent_bindings.agents_in_contest(session, contest)
        slug = contest.slug
        all_bindings = agent_bindings.load_bindings(session, [agent.id for agent, _, _ in resolved])

    items = []
    for agent, _, player in resolved:
        bound = [_binding_out(person) for person in all_bindings.get(agent.id, [])]
        runtime = ctx.registry.get(agent.id)
        if runtime is not None and runtime.contest_id == contest_id:
            # 心跳过：在线状态、扫描目录、磁盘余量、文件数都以注册表为准
            items.append(AgentRuntimeOut(**runtime.to_public_dict(), bindings=bound))
            continue
        items.append(
            AgentRuntimeOut(
                agent_id=agent.id,
                player_id=player.id,
                contest_id=contest_id,
                contest_slug=slug,
                player_no=player.player_no,
                player_name=player.name,
                machine_id=agent.machine_id,
                hostname=agent.hostname,
                agent_version=agent.agent_version,
                online=False,
                # 离线机器没有运行时对象，但"上一次报的扫描根缺失"仍要显示：
                # 目录没建这件事不会因为机器掉线就变得不重要
                scan_missing=scan_missing.load_scan_missing(agent.scan_missing_json),
                # 被挡掉的文件数同理：它也是"上一次心跳说着什么"，而教师往往正是
                # 在机器刚掉线、代码没上来的时候来查这一行
                scan_skipped=int(agent.scan_skipped or 0),
                bindings=bound,
            )
        )
    return slice_page(items, page)


def _binding_out(person) -> AgentBindingOut:
    return AgentBindingOut(
        roster_id=person.roster_id,
        roster_name=person.roster_name,
        roster_entry_id=person.entry_id,
        player_no=person.player_no,
        name=person.name,
        seat=person.seat,
    )


@router.post("/agents/{agent_id}/rebind", response_model=SimpleAck)
def rebind_agent(
    agent_id: int,
    payload: RebindAgentIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """把一台机器改派给名单里的另一个人（换人）。

    这是"换座位"最自然的做法：机器上的凭据不用动、不用重启、不用重新配对 ——
    服务端改一下绑定，Agent 下一轮 tick 就拿到新的准考证号、自己更新扫描目录。

    **为什么不做成"作废旧凭据 + 重新注册"**：那条路要机器重新走一遍注册，
    而走统一密钥的机器读不到 root 只读的密钥，只能等到下次开机由注册单元处理。
    考场上"换个人"要等到重启，这是不能接受的。

    目标条目**必须还没有机器**：两台机器绑同一个人，代码会往同一个目录里写，
    而且完全静默（成绩矩阵只是看起来"这个人交了两遍"）。

    一台机器可以绑多份名单：改派只替换**目标所在那份名单**里的绑定（那份名单里
    原来没绑就等于新绑一条），其他名单不动。同名建议见
    ``GET /agents/{id}/binding-suggestions``。
    """
    with ctx.db.session() as session:
        agent = session.get(Agent, agent_id)
        if agent is None:
            raise HTTPException(status_code=404, detail="这台机器不在台账里")
        if agent.revoked_at is not None:
            raise HTTPException(status_code=409, detail="这台机器的凭据已作废，不能改派")

        entry = session.get(RosterEntry, payload.roster_entry_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="名单条目不存在")

        held = agent_bindings.binding_in_roster(session, agent_id, entry.roster_id)
        if held is not None and held.roster_entry_id == entry.id:
            return SimpleAck(ok=True, detail="这台机器本来就属于 %s" % entry.player_no)

        # 只动目标那份名单里的绑定；这台机器在其他名单里的绑定原样保留
        try:
            previous = agent_bindings.rebind(session, agent, entry)
        except agent_bindings.BindingConflict as exc:
            raise ApiError(
                exc.status_code,
                exc.code,
                exc.detail,
                {"player_no": entry.player_no},
            )
        old_no = previous.player_no if previous is not None else "（未绑定）"
        admin.confirm(
            "改派机器", machines=[_machine_label(agent)], players=[entry.player_no],
            changes=["%s → %s" % (old_no, entry.player_no)], state=agent.contest_id,
        )
        # 改派之后场次指定作废，让它按新身份重新解析
        agent.contest_id = None
        session.flush()

    # 内存里的在线状态也要跟着清掉：旧的 player_id/contest 已经不作数了，
    # 留着它会让「选手状态」页一直显示错误的归属
    ctx.registry.forget(agent_id)

    return SimpleAck(
        ok=True,
        detail="已把机器从 %s 改派给 %s。它下一轮心跳就会切换到新身份，无需重启"
        % (old_no, entry.player_no),
    )


@router.post("/agents/{agent_id}/contest", response_model=SimpleAck)
def set_agent_contest(
    agent_id: int,
    payload: SetAgentContestIn,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """给一台机器显式指定（或取消指定）场次。

    默认是**动态解析**：找一个"进行中、且名单含此人"的场次。只有在一个考点
    同时跑多场比赛、同一个人两边都在时才需要指定 —— 那种情况下机器的 tick
    响应里会明确说"需要指定场次"，而不是自己挑一个。

    传 ``contest_id=null`` 就是取消指定、回到自动。
    """
    with ctx.db.session() as session:
        agent = session.get(Agent, agent_id)
        if agent is None:
            raise HTTPException(status_code=404, detail="这台机器不在台账里")
        if not agent.is_paired and payload.contest_id is not None:
            raise HTTPException(
                status_code=409, detail="这台机器还没有配对到人，先配对再指定场次"
            )

        before = agent.contest_id
        if payload.contest_id is None:
            agent.contest_id = None
            detail = "已取消指定场次，改回自动匹配"
        else:
            contest = session.get(Contest, payload.contest_id)
            if contest is None:
                raise HTTPException(status_code=404, detail="场次不存在")
            if contest.is_archived:
                raise ApiError(409, "contest_archived", "场次「%s」已归档" % contest.name)
            agent.contest_id = contest.id
            detail = "已指定场次「%s」" % contest.name
        session.flush()
        if agent.contest_id != before:
            admin.confirm(
                "指定机器的场次", machines=[_machine_label(agent)], changes=[
                    "场次：%s → %s" % tuple("自动" if item is None else "#%d" % item for item in (before, agent.contest_id))
                ],
            )

    # 归属变了，内存里的解析结果立刻作废 —— 下一轮 tick 会重新解析
    ctx.registry.forget(agent_id)
    return SimpleAck(ok=True, detail=detail)


@router.delete("/agents/{agent_id}/bind", response_model=SimpleAck)
def unbind_agent(
    agent_id: int,
    roster_id: Optional[int] = Query(None, description="只解除这份名单里的绑定；不传 = 全部名单"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """解除机器与人的绑定（不是作废凭据）。

    给了 ``roster_id`` 就只解除那份名单里的绑定，其他名单不动；不给则全部解除。
    一条都不剩时机器回到"待配对"，并在下一次心跳里重新拿到一个配对码 ——
    这样它能被绑给别人，而不用重新注册（重新注册要读 root 只读的密钥，
    在考场上等于要重启）。

    要彻底让一台机器下线请用「作废」。
    """
    with ctx.db.session() as session:
        agent = session.get(Agent, agent_id)
        if agent is None:
            return SimpleAck(ok=True, detail="这台机器不在台账里")
        if not agent.is_paired:
            return SimpleAck(ok=True, detail="这台机器本来就没配对")
        removed = agent_bindings.unbind(session, agent, roster_id)
        paired = agent.is_paired
        if removed:
            admin.confirm("解除配对", machines=[_machine_label(agent)], players=removed)

    if not removed:
        return SimpleAck(ok=True, detail="这台机器在这份名单里没有绑定")
    ctx.registry.forget(agent_id)
    if paired:
        return SimpleAck(ok=True, detail="已解除 %s 与这台机器的绑定" % "、".join(removed))
    # 解绑之后**必须**把缓存里的旧码忘掉：那台机器马上要重新配一次，
    # 留着旧码会让服务端继续回一个已经不该再用的数字，教师怎么输都不对
    ctx.pair_codes.forget(agent_id)
    return SimpleAck(
        ok=True,
        detail="已解除 %s 与这台机器的绑定。它下一轮心跳会拿到新的配对码" % "、".join(removed),
    )


@router.delete("/agents/{agent_id}", response_model=SimpleAck)
def revoke_agent(
    agent_id: int,
    confirm: str = Query(..., min_length=1, max_length=200, description="原样输入机器名"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """作废一台机器的凭据（硬删）。

    删行而不是打 ``revoked_at`` 标记，有两个具体原因：

    * ``agent`` 表上有机器 UUID 唯一约束。留着那一行，同一台机器重新注册时
      会撞唯一约束 —— 而"作废后重新配对"正是最常见的后续动作。
    * 凭据是哈希存的行，删掉它就等于立刻失效；留着标记还要在每个鉴权点记得查。

    代价是这台机器的历史在线记录（``agent_status``）会一起级联删掉。
    要保留历史就别删，用「改派」。
    """
    with ctx.db.session() as session:
        agent = session.get(Agent, agent_id)
        if agent is None:
            return SimpleAck(ok=True, detail="这台机器不在台账里")
        # 标识用机器名：教师是在列表里"指着那一行"删的，而列表上显示的就是它
        require_confirm(agent.hostname or agent.machine_id, confirm, "机器名")
        held = [
            person.player_no
            for person in agent_bindings.load_bindings(session, [agent.id]).get(agent.id, [])
        ]
        player_no = "、".join(held) if held else "（未配对）"
        machine_id = agent.machine_id
        admin.confirm("作废机器", machines=[_machine_label(agent)], players=held, typed=confirm, state=machine_id)
        session.delete(agent)
        session.add(
            EventLog(
                level="warning",
                category="agent_revoke",
                message="作废机器凭据：%s @ %s" % (player_no, machine_id[:16]),
            )
        )

    ctx.registry.forget(agent_id)
    return SimpleAck(
        ok=True,
        detail="已作废 %s 那台机器的凭据。它下次心跳会被拒，届时需要重新注册（或改用「改派」）"
        % player_no,
    )


@router.post("/agents/{agent_id}/uninstall", response_model=SimpleAck)
def uninstall_agent(
    agent_id: int,
    request: Request,
    confirm: str = Query(..., min_length=1, max_length=200, description="原样输入机器名"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """让一台考试机把自己**彻底卸载**。

    服务端这里只做一件事：记下"教师点过卸载"。真正的授权是下一次心跳随
    ``uninstall_token`` 发下去的那枚签名令牌，机器本地用已有的升级信任锚验过
    才执行删除 —— 所以这个端点在没有签名私钥的服务端上**根本没有意义**，
    宁可当场拒绝并给出一条能手工执行的替代命令。

    为什么不做成"服务端直接下发一条卸载命令"：Agent 以选手账号运行，而它要删的
    全是 root 的东西。授权必须是一样**选手伪造不出来、又搬不到别的机器上**的
    东西，签名令牌正好是；一条明文的 shell 命令不是。

    审计里**不写令牌明文**：那枚令牌能在那台机器上换一次 root 删除，写进事件
    表等于把一把一次性钥匙抄进一份到处被导出、被翻看的日志里。
    """
    with ctx.db.session() as session:
        agent = session.get(Agent, agent_id)
        if agent is None:
            raise ApiError(404, "agent_not_found", "这台机器不在台账里")

        # 不可逆动作：与「作废」同一套"把机器名打一遍"的规矩
        machine_name = agent.hostname or agent.machine_id
        require_confirm(machine_name, confirm, "机器名")

        # 私钥是这套机制的**前提**：没有它，"服务端签发"这件事本身不存在。
        # 放在这里（而不是让它走到下面顺手报个 500）是因为这道门禁与「发布当前
        # 版本」是同一道，失败原因是"服务端没配好"，与机器那边的状态无关。
        if ctx.signing_key is None:
            raise ApiError(
                400,
                "uninstall_unavailable",
                _uninstall_fallback_detail(
                    ctx,
                    request,
                    lead="这台服务端没有配置发布签名私钥，签不出卸载授权（%s）。"
                    % (ctx.signing_key_error or "请设置 ALGOGAUGE_RELEASE_KEY"),
                ),
            )

        if not agent.release_public_key_at:
            raise ApiError(
                400,
                "uninstall_unavailable",
                _uninstall_fallback_detail(
                    ctx,
                    request,
                    lead="这台机器最近一次心跳没有报告发布公钥，它验不了卸载授权。",
                ),
            )

        machine_uuid = agent.machine_uuid
        if not machine_uuid:
            # 老机器可能在迁移里丢了 UUID。没有 UUID 就没法把授权绑死在这一台上，
            # 而"绑不上"的授权等于允许拿到它的任何机器删自己 —— 不发。
            raise ApiError(
                400,
                "uninstall_unavailable",
                _uninstall_fallback_detail(
                    ctx, request, lead="这台机器没有报告机器 UUID，卸载授权绑不到它身上。"
                ),
            )

        admin.confirm(
            "卸载考试机程序", machines=[_machine_label(agent)], typed=confirm, state=machine_uuid,
            players=[person.player_no for person in agent_bindings.load_bindings(session, [agent.id]).get(agent.id, [])],
        )
        ctx.pending_uninstalls.request(
            machine_uuid,
            agent_id=agent.id,
            admin=admin.username,
            now=utcnow(),
        )
        session.add(
            EventLog(
                level="warning",
                category="agent_uninstall",
                message="请求卸载机器：%s @ %s（由 %s 发起）"
                % (machine_name, agent.machine_id[:16], admin.username),
            )
        )

    return SimpleAck(
        ok=True,
        detail="已记下这台机器的卸载请求：它下次心跳会拿到卸载授权，届时自己清干净；"
        "授权 %d 分钟内有效，机器一直没上线就重新点一次" % (uninstall.TOKEN_TTL_SECONDS // 60),
    )


def _uninstall_fallback_detail(
    ctx: AppContext, request: Request, lead: Optional[str] = None
) -> str:
    """发不出卸载授权时给教师看的那句话。

    **必须带一条能照着做的命令**：这条路走不通时，教师手里唯一剩下的办法就是
    站到机器前面跑装机页那条卸载命令。只说"不可用"等于把人卡在半路。
    """
    base = (discovery.describe_advertised_url(
        ctx, request.client.host if request.client else None
    ) or "").rstrip("/")
    command = uninstall.fallback_uninstall_command(base)
    head = lead or "这台服务端没有配置发布签名私钥，签不出卸载授权。"
    return "%s改用装机页那条卸载命令，到那台机器上执行：%s" % (head, command)


@router.post("/agents/{agent_id}/diagnostics/request", response_model=SimpleAck)
def request_agent_diagnostics(
    agent_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """要这台机器**下一次心跳**时回传一份诊断包。

    这里只置一个"待取"标记，真正的回传发生在机器下一次 tick —— 所以
    **机器不在线时什么也不会发生**：标记会一直等着，直到它下一次心跳。
    机器一直不上线就让教师再点一次。

    标记一次性：tick 把它取走的同时清空（见 ``services/tick.py`` 的
    ``_take_diagnostics_request``），服务端不会在后续心跳里重发 ——
    "没收到"由教师重点一次表达，而不是由服务端猜。

    待配对的机器同样可以点：它卡在配对阶段的现场恰恰最有用，而那个标记在
    ``_tick_pending`` 那条心跳路径上一样会被取走。
    """
    with ctx.db.session() as session:
        agent = session.get(Agent, agent_id)
        if agent is None:
            raise ApiError(404, "agent_not_found", "这台机器不在台账里")

        agent.diagnostics_requested_at = utcnow()
        session.add(
            EventLog(
                level="info",
                category="diagnostics_request",
                agent_id=agent.id,
                message="请求机器回传诊断包：%s（由 %s 发起）"
                % (agent.hostname or agent.machine_id[:16], admin.username),
            )
        )
        session.flush()

    return SimpleAck(
        ok=True,
        detail="已记下诊断请求：这台机器下一次心跳会回传一份现场；它没上线就再点一次",
    )


def _diagnostics_content(raw: Optional[str]) -> Dict[str, Any]:
    """把库里存的诊断文本解析成对象。

    内容是我们自己校验过才写进去的，但手工改库/半截写入仍可能留下坏值；
    为它让「诊断」对话框整个 500，等于在最需要看现场的时候把现场弄丢。
    解析不出来就给一个空对象（``bytes`` 仍照报，教师看得出"有内容但读不出"）。
    """
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@router.get("/agents/{agent_id}/diagnostics", response_model=DiagnosticsOut)
def get_agent_diagnostics(
    agent_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> DiagnosticsOut:
    """读这台机器**最新一份**诊断包（每台机器只留一份，新的覆盖旧的）。

    ``content`` 直接给解析好的对象 —— 服务端存的就是解压后的 JSON 文本，
    这里不必再解压一次。还没收到过是 ``404`` + ``code=diagnostics_not_found``：
    那是一种正常初态（机器刚装好、或刚点完「要一份」还没到下一次心跳），
    不是错误。
    """
    with ctx.db.session() as session:
        agent = session.get(Agent, agent_id)
        if agent is None:
            raise ApiError(404, "agent_not_found", "这台机器不在台账里")

        row = session.get(AgentDiagnostic, agent_id)
        if row is None:
            raise ApiError(404, "diagnostics_not_found")

        return DiagnosticsOut(
            received_at=_iso(row.received_at),
            reason=row.reason,
            bytes=int(row.bytes or 0),
            content=_diagnostics_content(row.content),
        )
