"""Agent 发布与自更新。"""

from __future__ import annotations

import json
import logging
import shutil
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import keys
from ..context import AppContext
from ..errors import ApiError
from ..models import AgentRelease, BootstrapKey, EventLog, utcnow
from ..schemas import (
    ReleaseBuildIn,
    ReleaseOut,
    ReleaseSourceOut,
    ReleaseUpdate,
    SimpleAck,
    UpgradeStatusOut,
)
from ..security import hash_bootstrap_key, new_bootstrap_key
from ..services import discovery, disk, install_policy, packaging
from ..services.signing import release_signing_message, validate_release_version
from ..storage import BlobTooLarge
from .admin import AdminIdentity, _iso, _reclaim_blobs, require_admin
from .deps import get_ctx

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.get("/releases", response_model=UpgradeStatusOut)
def list_releases(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> UpgradeStatusOut:
    with ctx.db.session() as session:
        rows = list(
            session.execute(
                select(AgentRelease).order_by(AgentRelease.id.desc())
            ).scalars()
        )
        # 随包附带的密钥一次查完，而不是每行一次 —— 版本历史可能很长，而这一页
        # 每次刷新都要走这里。缺行（密钥被删）时按 id 回落成 ``#id``。
        bootstrap_keys = _bootstrap_keys_by_id(session, rows)
        releases = [_release_out(row, bootstrap_keys) for row in rows]
        active = next((r for r in releases if r.rolled_out and not r.yanked), None)

    return UpgradeStatusOut(
        signing_available=ctx.signing_key is not None,
        key_id=ctx.signing_key.key_id if ctx.signing_key else None,
        error=ctx.signing_key_error,
        active_release=active,
        releases=releases,
    )


def _bootstrap_keys_by_id(
    session: Session, rows: "list[AgentRelease]"
) -> Dict[int, BootstrapKey]:
    """把版本记录提到的那几把密钥一次取出来。

    刻意不建 ORM 关系：``BootstrapKey`` 那边没有"附带它的版本"这个概念
    （一把密钥可能先于版本存在，也可能在版本删掉之后还留着），
    而这里要的只是显示用的两三个字段。列表里没有一行带密钥时**一次库都不查**。
    """
    key_ids = {row.bootstrap_key_id for row in rows if row.bootstrap_key_id}
    if not key_ids:
        return {}
    found = session.execute(
        select(BootstrapKey).where(BootstrapKey.id.in_(sorted(key_ids)))
    ).scalars()
    return {key.id: key for key in found}


def _release_out(
    row: AgentRelease, bootstrap_keys: Optional[Dict[int, BootstrapKey]] = None
) -> ReleaseOut:
    """把一行发布记录翻译成回执。

    ``bootstrap_keys`` 是 ``{id: BootstrapKey}``。**列表接口必须传**（它一次把
    所有提到过的密钥查出来，避免一行一次查询）；单个版本的动作接口走
    :func:`_release_with_key`，那里只查当前这一行提到的那一把。
    """
    key_id = row.bootstrap_key_id
    label: Optional[str] = None
    revoked = False
    if key_id is not None:
        key = None if bootstrap_keys is None else bootstrap_keys.get(int(key_id))
        if key is not None:
            label = key.label or "#%d" % key.id
            revoked = key.revoked_at is not None
        elif bootstrap_keys is not None:
            # 密钥记录被删了（允许删"签错了、没被用过"的那种），版本记录还在。
            # 报 ``#id`` 而不是空字符串：界面上要能回答"这个包附带过密钥吗"。
            label = "#%d" % key_id
    # 策略按同一份 helper 展开：界面上要显示"这一版发出去的是什么"，而库里
    # 没配过的列是 NULL，按默认值补。
    #
    # ``has_bundled_key`` 用 ``bootstrap_key_id``：迁移之前建的记录没有策略列，
    # 但"这个包夹带过密钥"记在这一列上 —— 不给它，老记录会显示成"不覆盖"。
    policy = install_policy.build_install_policy(
        bootstrap_key_policy=row.bootstrap_key_policy,
        upgrade_mode=row.upgrade_mode,
        has_bundled_key=row.bootstrap_key_id is not None,
    )
    return ReleaseOut(
        id=row.id,
        version=row.version,
        channel=row.channel,
        sha256=row.sha256,
        size=int(row.size),
        notes=row.notes,
        rolled_out=row.published_at is not None and row.yanked_at is None,
        yanked=row.yanked_at is not None,
        created_at=_iso(row.created_at) or "",
        published_at=_iso(row.published_at),
        bootstrap_key_id=key_id,
        bootstrap_key_label=label,
        bootstrap_key_revoked=revoked,
        bootstrap_key_policy=policy["bootstrap_key_policy"],
        upgrade_mode=policy["upgrade_mode"],
    )


def _require_signing_key(ctx: AppContext) -> None:
    """没有私钥就别往下走 —— 打出一个未签名的包是最坏的失败方式：

    Agent 会拒收它，于是"界面上发布成功、所有机器都升不上去"。宁可在这里
    直接拦住并说清怎么配。
    """
    if ctx.signing_key is None:
        raise ApiError(
            503,
            "release_not_signed",
            "未配置发布签名私钥，无法签发升级包：%s"
            % (ctx.signing_key_error or "请设置 ALGOGAUGE_RELEASE_KEY"),
        )


def _store_release(
    ctx: AppContext,
    *,
    stream,
    version: str,
    channel: str,
    notes: Optional[str],
    filename: str,
    admin: AdminIdentity,
    source: str,
    bootstrap_key_id: Optional[int] = None,
    policy: Optional[install_policy.ResolvedPolicy] = None,
) -> ReleaseOut:
    """把一份升级包**收进库并签发**，返回发布记录。

    抽出来是因为现在有两个入口（上传一个包、从源码构建一个包），而这两条路
    在"签名对象是什么、同名版本怎么处理、留哪条审计"上**必须完全一致**：
    任何一处不同都会让两条路产出行为不同的发布，而现场只看得出来"有时能升级
    有时不能"。真正不同的只有 ``source``（审计里那份包是打哪儿来的）。

    ``bootstrap_key_id`` 只在"构建时附带密钥"那条路上有值（上传的包是别人打好的，
    服务端不知道里面有没有密钥，所以上传一律不写这一列）。**这里只收 id，
    收不到明文** —— 调用方在构建前一刻现场签发的那把密钥，明文只在它手里待了一次。

    ``policy`` 同理只在构建那条路上有值：服务端不知道上传进来的包裹里写了什么策略，
    所以上传一律只留默认值（不改配置、密钥不动、按默认模式升级）。**不猜** ——
    猜错的表现是机器按一套没人指定过的策略去改 ``agent.ini``。
    """
    _require_signing_key(ctx)
    try:
        sha256, size = ctx.blobs.put_stream(
            stream, max_bytes=ctx.settings.max_release_size
        )
    except BlobTooLarge as exc:
        raise HTTPException(status_code=413, detail=str(exc))

    # 签名对象是"格式标签 + 版本号 + sha256 + 大小"这段文本，而不是包本身的字节 ——
    # 见 services/signing.release_signing_message 与 agent/syncoj_agent/upgrade.py
    # 的说明。三处（这里、Agent、安装器）必须逐字节一致，否则所有真实升级都会失败。
    signature = _b64(ctx.signing_key.sign(release_signing_message(version, sha256, size)))

    replaced: List[str] = []
    try:
        with ctx.db.session() as session:
            existing = session.execute(
                select(AgentRelease).where(AgentRelease.version == version)
            ).scalar_one_or_none()
            if existing is not None:
                if existing.published_at is not None and existing.yanked_at is None:
                    raise HTTPException(
                        status_code=409, detail="版本 %s 正在铺开中，先撤回再覆盖" % version
                    )
                replaced.append(existing.sha256)
                existing.sha256 = sha256
                existing.signature = signature
                existing.size = size
                existing.notes = notes or existing.notes
                existing.channel = channel or existing.channel
                existing.yanked_at = None
                # 不给值时**保持原样**：重打一个不带密钥的同名版本，不该悄悄把
                # "上一版附带的是哪把钥匙"这条记录抹掉 —— 那把钥匙还在外面流通，
                # 界面必须还看得见它、还能吊销它。
                if bootstrap_key_id is not None:
                    existing.bootstrap_key_id = bootstrap_key_id
                # 策略同理：上传那条路没有策略（``policy is None``），不该把上一版
                # 构建出来的策略抹成默认值 —— 那个包还在外面，机器会照着它行动。
                if policy is not None:
                    existing.bootstrap_key_policy = policy.bootstrap_key_policy
                    existing.upgrade_mode = policy.upgrade_mode
                session.flush()
                row = existing
            else:
                row = AgentRelease(
                    version=version,
                    channel=channel or "stable",
                    sha256=sha256,
                    signature=signature,
                    size=size,
                    notes=notes or None,
                    bootstrap_key_id=bootstrap_key_id,
                    bootstrap_key_policy=policy.bootstrap_key_policy if policy else None,
                    upgrade_mode=policy.upgrade_mode if policy else None,
                )
                session.add(row)
                session.flush()

            session.add(
                EventLog(
                    level="info",
                    category="release_%s" % source,
                    message="%s Agent 版本 %s（%s，%d 字节，%s）%s"
                    % (
                        _SOURCE_LABELS[source],
                        version,
                        filename,
                        size,
                        sha256[:12],
                        # 审计里只写"附带了哪一把"的 id —— **明文绝不进这里**：
                        # events 表是教师界面能翻的，写进去等于把密钥重新公开一次。
                        ("，附带统一注册密钥 #%d" % bootstrap_key_id)
                        if bootstrap_key_id is not None
                        else "",
                    ),
                    meta_json=json.dumps(
                        {
                            "by": admin.username,
                            "source": source,
                            "version": version,
                            "bootstrap_key_id": bootstrap_key_id,
                            # 策略要能事后回答："这批机器当初是被按什么规则升级的"。
                            # 它不含任何秘密，所以直接写进审计，与密钥 id 的待遇不同。
                            "install_policy": (
                                policy.install_policy if policy else None
                            ),
                        },
                        ensure_ascii=False,
                    ),
                )
            )
            out = _release_with_key(session, row)
    except HTTPException:
        # 同名版本正在铺开，没收下：刚写进去的包没人引用
        _reclaim_blobs(ctx, [sha256])
        raise
    _reclaim_blobs(ctx, replaced)
    return out


#: 审计里怎么称呼这个包的来路。用固定词表而不是自由文本，日志才 grep 得动。
_SOURCE_LABELS = {"uploaded": "上传", "built": "构建"}


def _expected_public_key_path(ctx: AppContext) -> Path:
    """"本该在那儿的公钥文件"的路径，只用来写错误消息。

    优先从密钥目录推（那才是真实布局）；退而用私钥文件旁边的位置，好在"私钥
    来自 ``ALGOGAUGE_RELEASE_KEY`` 指向的别处"时仍然给出一个**说得通**的建议路径。
    绝不去读这个文件 —— 它只是在报错时用来告诉人"该把文件放哪"。
    """
    where = keys.key_dir()
    if where is not None:
        return where / keys.RELEASE_PUBLIC_KEY_NAME
    signing = ctx.settings.release_signing_key
    parent = Path(signing).parent if signing else Path("<密钥目录>")
    return parent / keys.RELEASE_PUBLIC_KEY_NAME


@router.get("/releases/source", response_model=ReleaseSourceOut)
def release_source(
    request: Request,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ReleaseSourceOut:
    """本机有没有可构建的 Agent 源码。**永远 200。**

    界面上"发布当前版本"要在**点之前**就知道行不行：没有源码时该显示成一句
    解释（"生产上服务端可能没 checkout，请改用上传"），而不是让人点一下再吃
    一个 500。所以这里把"不可用"当成正常状态返回。
    """
    probe = packaging.probe_source(public_url=_advertised_url(request, ctx))
    return ReleaseSourceOut(
        available=probe.available,
        version=probe.version,
        agent_root=probe.agent_root,
        public_key=probe.public_key,
        public_url=probe.public_url,
        reason=probe.reason,
    )


def _advertised_url(request: Request, ctx: AppContext) -> Optional[str]:
    """这台服务端该对考试机说自己是哪个地址。

    顺序由 :func:`discovery.describe_advertised_url` 定：显式配置 →
    "教师浏览器用过的那个非回环 Host" → 从**这次请求的来源**反推本机地址。

    最后那条是给"全新服务端、没人配过地址"准备的：教师是从局域网上点进来的，
    内核告诉他这条路走哪个网卡，那个地址就是考试机该用的地址 —— 于是零配置也
    能打出带正确地址的包。
    """
    peer_ip = request.client.host if request.client else None
    return discovery.describe_advertised_url(ctx, peer_ip)


@router.post("/releases/build", response_model=ReleaseOut)
def build_release(
    payload: ReleaseBuildIn,
    request: Request,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ReleaseOut:
    """从本机仓库里的 ``agent/`` 源码构建一个升级包并签发。

    **构建不等于铺开**：``published_at`` 保持为空，Agent 不会收到任何东西，
    直到显式调 rollout。构建和"推给 50 台机器"是风险等级完全不同的两件事。

    检查的**顺序是有意的**：先答"这台服务器到底能不能发布"（配置问题），再答
    "你这次提交的对不对"（输入问题）。反过来的话，一个只是填错版本号的人会先
    撞上版本不一致，改对了再撞上"没有公钥" —— 两轮才走到真正该修的那一步。
    """
    _require_signing_key(ctx)
    # 有私钥、却没有要内嵌的公钥：服务端能签，机器验不了。这是最难查的一种现场
    # —— 界面显示发布成功、铺开也成功，然后所有机器一动不动。所以在这里拦住，
    # 而不是等构建完、铺开完再让人去猜。
    if keys.release_public_key_path() is None:
        raise ApiError(
            503,
            "release_trust_anchor_missing",
            "本机能签名，但找不到要内嵌进包里的发布公钥（%s）—— 这样打出去的包"
            "机器验不了签名，会静默拒绝升级。" % _expected_public_key_path(ctx),
        )

    version = payload.version.strip()
    if not version:
        raise HTTPException(status_code=400, detail="必须指定版本号")
    try:
        validate_release_version(version)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="版本号不合法: %s" % exc)

    probe = packaging.probe_source(public_url=_advertised_url(request, ctx))
    if not probe.available:
        raise ApiError(503, "release_source_missing", probe.reason or "找不到可构建的源码")
    if probe.version != version:
        raise ApiError(
            409,
            "version_mismatch",
            "源码里的版本是 %s，你提交的是 %s。要么改 agent/syncoj_agent/__init__.py "
            "里的 __version__，要么把版本号填对 —— 两者不一致时，包里那份代码和"
            "发布记录上那个号就对不上了。" % (probe.version, version),
            {"source_version": probe.version, "given": version},
        )

    # 两条安装策略在这里**先校验再动手**：非法就当场 400，而不是打出一个包之后
    # 才在半路发现问题（那时临时文件、可能还有一把刚签发的密钥都已经产生了）。
    # 校验放在版本号之后：先说清"你这个版本号不对"，比先说"upgrade_mode 拼错了"
    # 更贴近提交者眼前那件要改的事。
    try:
        policy = install_policy.resolve_policy(
            include_bootstrap_key=payload.include_bootstrap_key,
            bootstrap_key_policy=payload.bootstrap_key_policy,
            upgrade_mode=payload.upgrade_mode,
        )
    except install_policy.UpgradePolicyError as exc:
        # 400 而不是 422：请求体本身完全合法（字段名、类型都对），不合格的是**取值**
        # —— 与"路径不合法""改不了的正文"同一类。
        raise ApiError(400, "bad_request", exc.detail)

    # 打到一个临时文件，再和"上传"走同一条入库路径。临时目录用 blob 库的
    # ``.tmp``：同一个文件系统，最后那次 rename 才是原子的（跨分区会退化成拷贝）。
    # 它只会被 ``sweep_tmp`` 按 ``*.part`` 清理，我们这个目录不在其列。
    tmp_dir = Path(tempfile.mkdtemp(prefix="build-", dir=str(ctx.blobs.tmp_root)))
    tmp_path = tmp_dir / ("algogauge-agent-%s.tar.gz" % version)
    try:
        # 「附带统一注册密钥」：**在构建这一刻现场签一把新的**。
        #
        # 不能改成"从已签发的密钥里挑一把"：``BootstrapKey`` 只存
        # ``hash_bootstrap_key(key)``，服务端拿不到任何明文可塞 —— 明文只在
        # 签发那一刻出现过一次（UI 原话："库里只存哈希。丢了就重新签发一把"）。
        #
        # 现在这样做反而更好：**每发一个带密钥的版本就对应一把独立的密钥**，
        # 于是可以按版本单独吊销。万一某个包流出去了，吊销那一把就行，别的机器
        # （包括共用机房主密钥的那些）不受影响 —— 比"共用一把主密钥"安全得多。
        #
        # 明文的去向只有一条：``build_agent_bundle`` 的入参 → 包内 ``bootstrap.key``。
        # 它不进数据库（这里只把 ``hash_bootstrap_key(raw)`` 交给 BootstrapKey）、
        # 不进日志（下面所有文案都只带 id）、不进响应（回执里只有 id 和标签）。
        raw_key: Optional[str] = None
        bootstrap_key_id: Optional[int] = None
        if payload.include_bootstrap_key:
            raw_key = new_bootstrap_key(ctx.settings.bootstrap_key_bytes)
            with ctx.db.session() as session:
                key = BootstrapKey(
                    key_hash=hash_bootstrap_key(raw_key),
                    label="随版本 %s 附带" % version,
                    note="构建时现场签发、随包下发，装机即注册。用完请吊销这一把。",
                )
                session.add(key)
                session.flush()
                bootstrap_key_id = key.id
                session.add(
                    EventLog(
                        level="warning",
                        category="bootstrap_key",
                        message="为 Agent 版本 %s 附带签发统一注册密钥 #%d"
                        % (version, bootstrap_key_id),
                        meta_json=json.dumps(
                            {
                                "by": admin.username,
                                "version": version,
                                "bootstrap_key_id": bootstrap_key_id,
                            },
                            ensure_ascii=False,
                        ),
                    )
                )

        # 把服务端地址一起写进包：装 50 台时这是唯一还要人手输的一项。算不出来
        # （没人从局域网打开过界面、也没配 public_url）时不写，机器那边还有
        # 局域网发现兜着 —— 但**绝不退化成 127.0.0.1**，那会让 50 台机器各自找自己。
        #
        # 两条策略也一起写进包内 ``install_policy.json``：离线装机时机器读的是它，
        # 而不是台账（那时它可能连不上服务端）。传的是同一个 helper 的产物 ——
        # 台账与升级清单里那三条因此与包里逐字相同。
        built_version, size, sha256 = packaging.build_agent_bundle(
            tmp_path,
            server_url=probe.public_url,
            bootstrap_key=raw_key,
            install_policy=policy.install_policy,
        )
        if built_version != version:  # pragma: no cover - 上面刚比对过，双保险
            raise ApiError(409, "version_mismatch", "构建出的版本是 %s" % built_version)
        with tmp_path.open("rb") as handle:
            return _store_release(
                ctx,
                stream=handle,
                version=version,
                channel=payload.channel,
                notes=payload.notes,
                filename=tmp_path.name,
                admin=admin,
                source="built",
                bootstrap_key_id=bootstrap_key_id,
                policy=policy,
            )
    except packaging.BuildError as exc:
        # 原文只进日志：它可能带着一大堆路径和栈
        log.warning("构建 Agent 发布包失败：%s", exc.log)
        # 构建失败时那把已经签发的密钥会留在库里（一条没有任何包对应的记录）。
        # 这是**故意**的：它确实存在过、确实可能已经被谁看到，悄悄删掉反而会让人
        # 以为"没签发过"；而且它已经被写进过磁盘上的临时包（失败点在存储那一步时
        # 甚至已经进了 blob）。界面上它带着「随版本 x.y.z 附带」的标签，一眼能认出来，
        # 顺手吊销即可 —— 这也正是"用独立密钥、按版本吊销"这条路的意义。
        raise ApiError(500, "release_build_failed", exc.detail)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@router.post("/releases", response_model=ReleaseOut)
def upload_release(
    file: UploadFile = File(...),
    # 注意：必须显式声明 Form(...)。带 File 的端点里，裸的 `version: str = ""`
    # 会被 FastAPI 当成**查询参数**而不是表单字段 —— 客户端在 multipart 里发的
    # version 会被静默忽略，然后参数取默认空值。这类 bug 不会报错，只会"没生效"。
    version: str = Form(""),
    channel: str = Form("stable"),
    notes: str = Form(""),
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ReleaseOut:
    """上传 Agent 升级包。

    **上传不等于铺开**：``published_at`` 保持为空，Agent 不会收到任何东西，
    直到教师显式调 rollout。上传一个包和把它推给 50 台机器是风险等级完全
    不同的两件事，不该合成一个动作。
    """
    version = (version or "").strip()
    if not version:
        raise HTTPException(status_code=400, detail="必须指定版本号")

    try:
        validate_release_version(version)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="版本号不合法: %s" % exc)

    disk.ensure_room(ctx, file.size)
    return _store_release(
        ctx,
        stream=file.file,
        version=version,
        channel=channel,
        notes=notes,
        filename=Path(file.filename or "agent-bundle.tar.gz").name,
        admin=admin,
        source="uploaded",
    )


@router.post("/releases/{release_id}/rollout", response_model=ReleaseOut)
def rollout_release(
    release_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ReleaseOut:
    """开始向 Agent 提供这个版本。

    同一时刻只允许一个版本处于铺开状态 —— 否则不同机器可能拿到不同版本，
    排查问题时无法判断"这台机器到底跑的是哪个"。
    """
    now = utcnow()
    with ctx.db.session() as session:
        target = session.get(AgentRelease, release_id)
        if target is None:
            raise HTTPException(status_code=404, detail="版本不存在")

        previous = []
        for row in session.execute(
            select(AgentRelease).where(
                AgentRelease.published_at.isnot(None),
                AgentRelease.yanked_at.is_(None),
                AgentRelease.id != release_id,
            )
        ).scalars():
            # 旧版本自动撤回，不需要教师手动点两次
            row.yanked_at = now
            previous.append(row.version)

        target.published_at = now
        target.yanked_at = None
        session.flush()

        session.add(
            EventLog(
                level="warning",
                category="release_rollout",
                message="开始铺开 Agent 版本 %s%s"
                % (target.version, ("（自动撤回 %s）" % ", ".join(previous)) if previous else ""),
            )
        )
        return _release_with_key(session, target)


@router.post("/releases/{release_id}/yank", response_model=ReleaseOut)
def yank_release(
    release_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ReleaseOut:
    """撤回：不再向 Agent 提供该版本。

    注意**撤回不能把已经升级的机器降回去** —— 那需要 Agent 侧的回滚机制
    （升级后连续启动失败会自动回滚）。撤回只是止血，防止影响面继续扩大。
    """
    with ctx.db.session() as session:
        row = session.get(AgentRelease, release_id)
        if row is None:
            raise HTTPException(status_code=404, detail="版本不存在")
        row.yanked_at = utcnow()
        session.flush()
        session.add(
            EventLog(
                level="warning",
                category="release_yank",
                message="撤回 Agent 版本 %s" % row.version,
            )
        )
        return _release_with_key(session, row)


@router.patch("/releases/{release_id}", response_model=ReleaseOut)
def update_release(
    release_id: int,
    payload: ReleaseUpdate,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> ReleaseOut:
    with ctx.db.session() as session:
        row = session.get(AgentRelease, release_id)
        if row is None:
            raise HTTPException(status_code=404, detail="版本不存在")
        if payload.notes is not None:
            row.notes = payload.notes
        if payload.channel is not None:
            row.channel = payload.channel[:16]
        session.flush()
        return _release_with_key(session, row)


def _release_with_key(session: Session, row: AgentRelease) -> ReleaseOut:
    """单个版本动作（铺开/撤回/改备注/入库）的回执。

    和列表那条路的区别只有一个：这里连着当前会话查一次密钥，好让界面上的
    "附带过密钥 / 已吊销"在动作之后立刻是新的（而不是等下一次刷新列表）。
    版本记录本来就在手边，多这一次查询换来一条自洽的回执。
    """
    return _release_out(row, _bootstrap_keys_by_id(session, [row]))


@router.delete("/releases/{release_id}", response_model=SimpleAck)
def delete_release(
    release_id: int,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> SimpleAck:
    """删掉一条发布记录。

    **正在铺开的版本要先下架**再删：已经升级上去的 Agent 拿不到旧包也没关系
    （它们在本地已经有一份），但服务端这边"哪些机器该升到这个版本"的账
    会随着记录一起消失，出问题时就没有对照物了。

    发布包本身存在 blob 存储里且是内容寻址的，所以这条删除只针对记录；
    没有别的记录引用同一份内容时才会顺手清掉内容。
    """
    with ctx.db.session() as session:
        row = session.get(AgentRelease, release_id)
        if row is None:
            return SimpleAck(ok=True, detail="版本不存在")
        if row.published_at is not None and row.yanked_at is None:
            raise HTTPException(
                status_code=409,
                detail="版本 %s 正在铺开，请先「下架」再删除" % row.version,
            )
        version = row.version
        sha256 = row.sha256
        session.delete(row)
    freed = _reclaim_blobs(ctx, [sha256])

    detail = "已删除版本 %s" % version
    if freed:
        detail += "；发布包内容已从存储中清除"
    return SimpleAck(ok=True, detail=detail)


def _b64(raw: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
