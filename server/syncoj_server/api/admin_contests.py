"""场次：新建、修改、删除。"""

from __future__ import annotations

from datetime import timedelta
from typing import Dict, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select

from ..context import AppContext
from ..models import (
    Asset,
    Contest,
    ContestStatus,
    DeployTask,
    EventLog,
    JudgeRun,
    Player,
    Problem,
    Roster,
    SourceFile,
    utcnow,
)
from ..paths import slugify
from ..schemas import ContestCreate, ContestOut, ContestUpdate, Page, SimpleAck, slice_page
from ..security import hash_password
from ..services import access_tokens, contest_time, score_publish, smart_judge
from .admin import (
    AdminIdentity,
    _count,
    _iso,
    _parse_iso,
    _player_code_hashes,
    _problem_blob_hashes,
    _reclaim_blobs,
    require_admin,
    require_confirm,
    _require_valid_window,
)
from .deps import PageParams, get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.post("/contests", response_model=ContestOut)
def create_contest(
    payload: ContestCreate,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ContestOut:
    status_value = payload.status if payload.status in ContestStatus.ALL else ContestStatus.DRAFT
    slug = slugify(payload.slug or payload.name, fallback="contest")

    # 时间窗在建场时就可以配（大多数场次是"先建好、顺手把考试时间定下来"）。
    # 两个都留空 = 不限制，这是默认；只配一个也合法。
    starts_at = _parse_iso(payload.starts_at, "开考时间")
    ends_at = _parse_iso(payload.ends_at, "结束时间")
    _require_valid_window(starts_at, ends_at)

    with ctx.db.session() as session:
        if session.execute(select(Contest).where(Contest.slug == slug)).scalar_one_or_none():
            raise HTTPException(status_code=409, detail="场次标识已存在: %s" % slug)
        roster = _resolve_roster(session, payload.default_roster_id)
        if roster is not None:
            admin.require_all_contests("指定默认名单")
        contest = Contest(
            slug=slug,
            name=payload.name,
            status=status_value,
            note=payload.note,
            starts_at=starts_at,
            ends_at=ends_at,
            default_roster_id=roster.id if roster else None,
        )
        session.add(contest)
        session.flush()
        if admin.token is not None:
            access_tokens.adopt_contest(session, admin.token, contest.id, contest.name)
        return _contest_out(contest, player_count=0, online_count=0, roster=roster)


@router.get("/contests", response_model=Page[ContestOut])
def list_contests(
    page: PageParams = Depends(),
    archived: Optional[bool] = Query(
        None, description="true 只列已归档的；false 只列未归档的；不传列全部"
    ),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> Page[ContestOut]:
    """场次列表。对外稳定接口：访问令牌也能调，只列它限定的场次。"""
    with ctx.db.session() as session:
        counts = dict(
            session.execute(
                select(Player.contest_id, func.count(Player.id)).group_by(Player.contest_id)
            ).all()
        )
        rosters = {row.id: row for row in session.execute(select(Roster)).scalars()}
        stmt = select(Contest).order_by(Contest.id)
        if archived is True:
            stmt = stmt.where(Contest.status == ContestStatus.ARCHIVED)
        elif archived is False:
            stmt = stmt.where(Contest.status != ContestStatus.ARCHIVED)
        if admin.contest_ids is not None:
            stmt = stmt.where(Contest.id.in_(admin.contest_ids))
        contests = list(session.execute(stmt).scalars())
        extended = contest_time.extensions(session, [contest.id for contest in contests])
        result = []
        for contest in contests:
            online = sum(1 for a in ctx.registry.all(contest.id) if a.online)
            result.append(
                _contest_out(
                    contest,
                    counts.get(contest.id, 0),
                    online,
                    roster=rosters.get(contest.default_roster_id),
                    extension=extended.get(contest.id),
                )
            )
        return slice_page(result, page)


@router.patch("/contests/{contest_id}", response_model=ContestOut)
def update_contest(
    contest_id: int,
    payload: ContestUpdate,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ContestOut:
    """改场次设置。只改传了的字段。

    ``default_roster_id`` 有个特殊之处：``None`` 没法区分"没传"和"要清空"。
    所以清空要靠 ``clear_default_roster`` 这个显式开关 —— 否则教师一次选错
    名单就再也改不回来了。

    时间窗（``starts_at`` / ``ends_at``）走另一条路：直接看
    ``model_fields_set``。"传了 null" = 清掉这一端的时间限制，"压根没传" =
    这次别动它。两者必须分得开 —— 用 ``is not None`` 判断的话，教师永远删不掉
    一个填错的时间点，而界面上看起来是保存成功了（那种"改完又变回去"的故障
    最难查，因为它不报错）。
    """
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            raise HTTPException(status_code=404, detail="场次不存在")
        now = utcnow()
        before = _settings_of(contest)
        live = contest_time.in_progress(contest, now)

        if payload.name is not None:
            contest.name = payload.name
        if payload.note is not None:
            contest.note = payload.note
        if payload.status is not None:
            if payload.status not in ContestStatus.ALL:
                raise HTTPException(status_code=400, detail="未知的场次状态: %s" % payload.status)
            if payload.status == ContestStatus.ARCHIVED and contest.status != ContestStatus.ARCHIVED:
                # 与「归档」按钮同一套规矩（api/admin_archive.py）
                from .admin_archive import drop_queued_judge_tasks, require_archivable

                require_archivable(contest)
                drop_queued_judge_tasks(session, contest.id)
            contest.status = payload.status

        # 时间窗要拿**改完之后**的两个值一起校验：只 POST 了新结束时间的请求，
        # 同样可能把窗口配反（老的开考时间 > 新的结束时间）。
        provided = payload.model_fields_set
        starts_at = _parse_iso(payload.starts_at, "开考时间") if "starts_at" in provided else contest.starts_at
        ends_at = _parse_iso(payload.ends_at, "结束时间") if "ends_at" in provided else contest.ends_at
        _require_valid_window(starts_at, ends_at)
        contest.starts_at = starts_at
        contest.ends_at = ends_at
        withdrawn = score_publish.withdraw_if_reopened(session, contest, now)

        # 考生页密码只写不读：清除优先（关掉「准考证号 + 密码」登录、旧令牌一并失效），
        # 否则给了新密码就换掉 —— 令牌里签了密码指纹，换密码同样吊销全部旧令牌。
        if payload.clear_player_password:
            contest.player_password_hash = None
        elif payload.player_password is not None:
            if not payload.player_password.strip():
                raise HTTPException(status_code=400, detail="考生页密码不能全是空白")
            contest.player_password_hash = hash_password(payload.player_password)

        roster = None
        if payload.clear_default_roster:
            contest.default_roster_id = None
        elif payload.default_roster_id is not None:
            roster = _resolve_roster(session, payload.default_roster_id)
            if roster.id != contest.default_roster_id:
                admin.require_all_contests("换默认名单")
            contest.default_roster_id = roster.id
        elif contest.default_roster_id is not None:
            roster = session.get(Roster, contest.default_roster_id)

        session.flush()
        after = _settings_of(contest)
        if withdrawn or live or contest_time.in_progress(contest, now):
            changes = ["%s：%s → %s" % (name, before[name], after[name]) for name in after if before[name] != after[name]]
            if payload.player_password is not None and not payload.clear_player_password:
                changes.append("换考生页密码")
            if withdrawn:
                changes.append("撤回已公布的成绩")
            admin.confirm("修改场次", contests=[contest.slug], changes=changes, state=[before, live])
        player_count = session.execute(
            select(func.count(Player.id)).where(Player.contest_id == contest_id)
        ).scalar_one()
        online = sum(1 for a in ctx.registry.all(contest_id) if a.online)
        return _contest_out(
            contest,
            player_count,
            online,
            roster=roster,
            extension=contest_time.extensions(session, [contest_id]).get(contest_id),
        )


def _settings_of(contest: Contest) -> Dict[str, str]:
    """修改前后对照用：设置 → 现在的值。密码只说有没有。"""
    return {
        "名称": contest.name,
        "备注": contest.note or "无",
        "状态": contest.status,
        "开考时间": _iso(contest.starts_at) or "不限",
        "结束时间": _iso(contest.ends_at) or "不限",
        "考生页密码": "有" if contest.player_password_hash else "无",
        "默认名单": "#%d" % contest.default_roster_id if contest.default_roster_id else "无",
    }


def _resolve_roster(session, roster_id: Optional[int]) -> Optional[Roster]:
    if roster_id is None:
        return None
    roster = session.get(Roster, roster_id)
    if roster is None:
        raise HTTPException(status_code=404, detail="名单不存在: %s" % roster_id)
    return roster


def _contest_out(
    contest: Contest,
    player_count: int,
    online_count: int,
    roster: Optional[Roster] = None,
    extension: Optional[Tuple[int, int]] = None,
) -> ContestOut:
    """``extension`` = ``contest_time.extensions`` 里这一场的 (延时人数, 最长分钟数)。"""
    extended_count, longest = extension or (0, 0)
    return ContestOut(
        id=contest.id,
        slug=contest.slug,
        name=contest.name,
        status=contest.status,
        player_count=player_count,
        online_count=online_count,
        created_at=_iso(contest.created_at) or "",
        default_roster_id=contest.default_roster_id,
        default_roster_name=(roster.name if roster is not None else None),
        note=contest.note,
        # 时间窗要能回显：教师填完再打开对话框，看到的是刚才那两个值。
        # 不回显的话他会重新填一遍，而且永远不知道自己有没有填上。
        starts_at=_iso(contest.starts_at),
        ends_at=_iso(contest.ends_at),
        extended_count=extended_count,
        last_ends_at=_iso(contest.ends_at + timedelta(minutes=longest) if contest.ends_at else None),
        auto_judge=contest.auto_judge or "off",
        auto_judge_delay=60 if contest.auto_judge_delay is None else contest.auto_judge_delay,
        has_player_password=bool(contest.player_password_hash),
        **smart_judge.threshold_fields(contest),
    )


@router.delete("/contests/{contest_id}", response_model=SimpleAck)
def delete_contest(
    contest_id: int,
    confirm: str = Query(..., min_length=1, max_length=200, description="原样输入场次标识"),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """删除场次**连同它的一切**。

    外键全是 ``ON DELETE CASCADE``，所以删一个场次会连带删掉它的选手、
    代码台账、下发任务、成绩、资产。这是整个系统里破坏力最大的一个操作，
    所以要求把场次标识**原样再打一遍** ——
    界面上常见的"你确定吗"点一下就过去了，代价却不可逆。

    返回里带上删掉了什么，让教师事后能对上账（也便于日志审阅）。
    """
    with ctx.db.session() as session:
        contest = session.get(Contest, contest_id)
        if contest is None:
            return SimpleAck(ok=True, detail="场次不存在")

        require_confirm(contest.slug, confirm, "场次标识")

        counts = {
            "选手": _count(session, Player, Player.contest_id == contest_id),
            "代码文件": _count(
                session,
                SourceFile,
                SourceFile.player_id.in_(
                    select(Player.id).where(Player.contest_id == contest_id)
                ),
            ),
            "评测记录": _count(session, JudgeRun, JudgeRun.contest_id == contest_id),
            "下发任务": _count(session, DeployTask, DeployTask.contest_id == contest_id),
            "资产": _count(session, Asset, Asset.contest_id == contest_id),
        }
        slug = contest.slug
        name = contest.name
        hashes = _player_code_hashes(
            session, select(Player.id).where(Player.contest_id == contest_id)
        ) + list(session.execute(
            select(Asset.sha256).where(Asset.contest_id == contest_id)
        ).scalars()) + _problem_blob_hashes(
            session, select(Problem.id).where(Problem.contest_id == contest_id)
        )
        admin.confirm("删除场次", contests=[slug], counts=counts, typed=confirm, state=sorted(hashes))
        session.delete(contest)
        session.add(
            EventLog(
                level="warning",
                category="contest_delete",
                message="删除场次「%s」（%s）：%s"
                % (
                    name,
                    slug,
                    "、".join("%s %d" % (k, v) for k, v in counts.items() if v),
                ),
            )
        )

    # 代码与资产随场次级联删掉了；内容曾经不回收，永远留在 blobs/ 里
    _reclaim_blobs(ctx, hashes)
    # 内存里的在线状态也要跟着清，否则顶栏会继续显示一台已经不存在的场次的机器
    for runtime in list(ctx.registry.all(contest_id)):
        ctx.registry.forget(runtime.agent_id)

    return SimpleAck(
        ok=True,
        detail="已删除场次「%s」：%s"
        % (name, "、".join("%s %d" % (k, v) for k, v in counts.items() if v) or "没有关联数据"),
    )
