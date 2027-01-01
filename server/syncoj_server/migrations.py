"""数据库结构迁移。

为什么需要它
------------
``Base.metadata.create_all()`` 只会**建缺失的表**。它看不见"已有表少了一列"，
于是给老库加字段只能靠人肉 ``ALTER TABLE`` —— 一旦有人忘了，故障会以
"升级后某个接口 500" 的形式出现在考场上，那时候再查已经晚了。

这里用 SQLite 自带的 ``PRAGMA user_version`` 做一个足够小的迁移器：版本号是个整数，
迁移是一串"从 N 到 N+1"的步骤，按序执行、有事务。对单文件 SQLite 来说这就够了，
引入 Alembic 要多一层依赖和一整套要学的目录约定。

三条规矩
--------
1. **只前进，不回退。** 回退要处理数据丢失，收益远小于风险；要退就还原备份。
2. **重建表（rebuild）只能按 :func:`_rebuild_table` 的配方来。** 删一列、改一次
   可空性，在 SQLite 里只能"建新表→搬数据→换名"。本方案一开始写的是"绝不重建"
   （怕关不掉外键，让 ``DROP TABLE`` 顺着 ``ON DELETE CASCADE`` 把子表删光），
   但那等于永久放弃改结构，代价太大 —— 所以改成把配方定死、并加看守测试
   （见 ``docs/design/04-server.md`` §4.8 与 ``tests/test_migrations.py``）。**三条必须同时成立**：
   裸连接 + autocommit 下关 ``foreign_keys``（``PRAGMA`` 在事务里是空操作）、
   打开 ``legacy_alter_table``（否则 ``RENAME`` 会去改写引用方）、DDL 用文本改写
   生成而不是 ``to_metadata()``。少任何一条都是静默删数据的级别。
3. **新表交给 create_all，新列交给迁移。** 这个分工省掉了在迁移里写
   ``CREATE TABLE``，也解释了为什么下面的步骤里看不到建表语句。
"""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from sqlalchemy import Engine, inspect, text

__all__ = ["LATEST_VERSION", "MIGRATIONS", "current_version", "migrate"]

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #


def _tables(engine: Engine) -> List[str]:
    return inspect(engine).get_table_names()


def _columns(engine: Engine, table: str) -> List[str]:
    inspector = inspect(engine)
    if table not in inspector.get_table_names():
        return []
    return [column["name"] for column in inspector.get_columns(table)]


def _add_column(engine: Engine, table: str, name: str, ddl: str) -> bool:
    """加一列。返回是否真的加了。

    DDL 里带 ``NOT NULL`` 时必须自带 ``DEFAULT``：SQLite 的 ADD COLUMN
    不允许给已有行留空。这里一律加可空列，回填由迁移步骤自己做 ——
    "加列"和"填什么值"是两件事，混在一起会让回填逻辑没法单独重试。
    """
    if name in _columns(engine, table):
        return False
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, ddl)))
    log.info("迁移：%s 增加列 %s", table, name)
    return True


def _rebuild_table(engine: Engine, table: str) -> bool:
    """按**当前模型**重建一张表，保留同名同列的数据。

    为什么需要它：SQLite 改不了列的可空性、也删不掉列（3.35 之前），
    而"删掉 ``agent.player_id``"这种事只能靠重建。

    **必须用裸连接在 autocommit 下关外键。** 对照实验（``.pytest-tmp`` 里留下过）：

    ================================================  =========  ==============
    重建时外键                                        agent 数据  agent_status
    ================================================  =========  ==============
    裸连接 + autocommit 里 ``PRAGMA foreign_keys=OFF``  保留       **保留**
    在 ``engine.begin()`` 里关（**空操作**）             保留       **被级联删光**
    ================================================  =========  ==============

    ``PRAGMA foreign_keys`` **在事务里是空操作** —— 这是整件事唯一的坑，
    而它的后果是静默删掉整张子表。所以这里刻意不走 ``engine.begin()``，
    而是自己 ``BEGIN`` / ``COMMIT``。

    ``legacy_alter_table=ON`` 同理必要：现代 SQLite 的 ``RENAME`` 会顺手改写
    *其它表*里对被改名表的引用，而我们正是要在别的表还引用 ``agent`` 的情况下
    把它换掉。
    """
    from sqlalchemy.schema import CreateIndex, CreateTable

    from .models import Base

    if table not in Base.metadata.tables or table not in _tables(engine):
        return False

    model_table = Base.metadata.tables[table]
    new_name = "%s__new" % table

    # DDL 从**当前模型**生成，而不是手写一遍：手写的 DDL 会和模型一起腐烂，
    # 而"迁移建出来的表和模型不一致"极难发现（新库没有它、老库带着它）。
    #
    # 表名靠文本替换改掉。试过 ``Table.to_metadata(name=...)``，它因为
    # 目标 MetaData 里已经有同名表而**静默不复制**（只在日志里留一条 SAWarning），
    # 于是后面拿到的还是旧定义 —— 那种失败方式在这里是灾难性的。
    # 只替换 `CREATE TABLE <名字> (` 这一处，不碰约束名里的同名片段。
    old_prefix = "CREATE TABLE %s (" % table
    ddl = str(CreateTable(model_table).compile(dialect=engine.dialect))
    if old_prefix not in ddl:  # pragma: no cover - 方言变了才会走到
        raise RuntimeError("无法重写建表语句的表名：%s" % ddl[:120])
    create_sql = ddl.replace(old_prefix, "CREATE TABLE %s (" % new_name, 1)

    old_columns = _columns(engine, table)
    shared = [c.name for c in model_table.columns if c.name in old_columns]

    raw = engine.raw_connection()
    try:
        raw.isolation_level = None  # autocommit：PRAGMA 才不会被事务吞掉
        cursor = raw.cursor()
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.execute("PRAGMA legacy_alter_table=ON")
        cursor.execute("BEGIN")
        try:
            cursor.execute("DROP TABLE IF EXISTS %s" % new_name)
            cursor.execute(create_sql)
            if shared:
                cols = ", ".join(shared)
                cursor.execute(
                    "INSERT INTO %s (%s) SELECT %s FROM %s"
                    % (new_name, cols, cols, table)
                )
            cursor.execute("DROP TABLE %s" % table)
            cursor.execute("ALTER TABLE %s RENAME TO %s" % (new_name, table))
            # 索引跟着模型重建：DROP TABLE 已经把旧索引带走了。
            # 模型生成的索引 DDL 写的是 `ON <原表名>`，而改名之后那个名字
            # 正好又是我们的表 —— 所以原样执行即可
            for index in model_table.indexes:
                cursor.execute(str(CreateIndex(index).compile(dialect=engine.dialect)))
            cursor.execute("COMMIT")
        except Exception:
            cursor.execute("ROLLBACK")
            raise
        finally:
            cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        raw.close()

    log.info("迁移：重建表 %s（保留 %d 列数据）", table, len(shared))
    return True


def _drop_table(engine: Engine, table: str) -> bool:
    """删表。外键关掉再删 —— 留着子表引用一张已经不存在的表没有意义，
    而开着外键删会顺着 CASCADE 把子表数据一起带走。"""
    if table not in _tables(engine):
        return False
    raw = engine.raw_connection()
    try:
        raw.isolation_level = None
        cursor = raw.cursor()
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.execute("DROP TABLE IF EXISTS %s" % table)
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        raw.close()
    log.info("迁移：删除表 %s", table)
    return True


# --------------------------------------------------------------------------- #
# 基线同步：只为"迁移器出现之前建的库"服务
# --------------------------------------------------------------------------- #

#: 曾经靠 create_all **之外**的手段加过、或者加的时候没留迁移记录的列。
#:
#: 特意用手写清单而不是拿 ``Base.metadata`` 全量比对：全量比对会把
#: "模型改了但忘了写迁移"这种真正的疏忽悄悄补上，反而掩盖了问题。
#: 这里列出来的都是**已知的、有意的**历史欠账。
_BASELINE_COLUMNS: Sequence[Tuple[str, str, str]] = (
    # 题目代码路径模式（上一轮加的）
    ("problem", "file_patterns", "TEXT"),
)


def _sync_baseline(engine: Engine) -> None:
    """把 ``user_version`` 还是 0 的库补齐到"迁移器上线那天"的基线。

    版本号是 0 可能有两种情况，两种都该补齐：
    * 迁移器之前建的老库 —— 缺的正是这份清单里的东西
    * 全新的空库 —— 一张表都没有，这里全是空操作

    补齐的判据是"这一列在不在"，不是版本号，所以重复调用是安全的。
    """
    for table, name, ddl in _BASELINE_COLUMNS:
        if table in _tables(engine):
            _add_column(engine, table, name, ddl)


# --------------------------------------------------------------------------- #
# 迁移步骤
# --------------------------------------------------------------------------- #


def _migration_001_enrollment(engine: Engine) -> None:
    """统一密钥注册 + 名单库。

    本版新增的表（``roster`` / ``roster_entry`` / ``bootstrap_key`` /
    ``machine_claim``）由 ``create_all`` 负责，这里只管已有表上的新列。

    全是 ``ADD COLUMN`` + 可空 —— 没有任何重建，理由见模块 docstring。
    """
    # 机器身份与认领时间
    if "agent" in _tables(engine):
        _add_column(engine, "agent", "machine_uuid", "VARCHAR(64)")
        _add_column(engine, "agent", "machine_fingerprint", "VARCHAR(128)")
        _add_column(engine, "agent", "claimed_at", "DATETIME")

    if "contest" in _tables(engine):
        # 场次引用的默认名单。可空 —— 没配就还是"逐场次手导选手"
        _add_column(engine, "contest", "default_roster_id", "INTEGER")
        _add_column(engine, "contest", "enrollment_mode", "VARCHAR(24)")

    # 老场次全部按"每选手注册码"理解 —— 那本来就是它们的行为。
    # 回填单独一步：万一失败，读取侧还有 ``effective_enrollment_mode`` 兜底，
    # 不会因为一个字段是 NULL 就让注册流程整个走不动。
    if "contest" in _tables(engine) and "enrollment_mode" in _columns(engine, "contest"):
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE contest SET enrollment_mode='per_player_code' "
                    "WHERE enrollment_mode IS NULL OR enrollment_mode=''"
                )
            )


def _migration_002_roster_binding(engine: Engine) -> None:
    """机器改为**永久绑定名单条目**，注册码整条链路去掉。

    这一版是**一次性**的：把结构整体推到新形态，不保留任何过渡期兼容。
    开发阶段的取舍 —— 迁移链每多一环就多一份要维护和测试的兼容代码，
    而这套结构还没上线过。

    做四件事：

    1. 重建 ``agent``：``player_id`` 换成 ``roster_entry_id`` + ``contest_id``，
       加配对码列与 UUID 唯一约束
    2. 尽力把老机器按 ``player_no`` 映射回名单条目 —— 迁移**能救则救**，
       实在对不上就让它们回到"未配对"状态（教师重新配一次，而不是机器失联）
    3. 删掉 ``machine_claim`` 与 ``enroll_code`` 两张表
    4. 重建 ``contest`` 去掉 ``enrollment_mode``
    """
    tables = _tables(engine)

    # ---- 1 & 2. agent ----
    if "agent" in tables:
        had_player_id = "player_id" in _columns(engine, "agent")
        # **先**把老的"机器 → 场次选手"读出来：重建之后 player_id 就没了，
        # 而这份映射是"能救则救"的全部依据
        legacy_bindings = _read_legacy_agent_bindings(engine) if had_player_id else []

        _rebuild_table(engine, "agent")

        if legacy_bindings:
            _bind_legacy_agents_to_roster(engine, legacy_bindings)

    # ---- 3. 两张不再需要的表 ----
    _drop_table(engine, "machine_claim")
    _drop_table(engine, "enroll_code")

    # ---- 4. contest 去掉注册方式 ----
    # 只剩一条注册路径，"两种模式二选一"这件事本身就不存在了
    if "contest" in _tables(engine) and "enrollment_mode" in _columns(engine, "contest"):
        _rebuild_table(engine, "contest")


def _read_legacy_agent_bindings(engine: Engine) -> List[Tuple[int, str]]:
    """读出 ``[(agent_id, player_no)]``。

    必须在重建 ``agent`` **之前**读 —— 重建之后 ``player_id`` 那一列就没了。
    """
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT a.id AS agent_id, p.player_no AS player_no "
                "FROM agent a JOIN player p ON p.id = a.player_id"
            )
        ).fetchall()
    return [(int(row[0]), str(row[1])) for row in rows]


def _bind_legacy_agents_to_roster(engine: Engine, bindings: List[Tuple[int, str]]) -> None:
    """把老机器的归属从"某场次的人"翻译成"名单里的人"。

    映射依据是 ``player_no``：名单条目与场次选手用的是同一个编号，
    这是整个系统的约定。**只在唯一时映射** —— 同一个编号出现在两份名单里
    时有歧义，宁可让它回到未配对，也不能绑错人（绑错的代价是一个学生的代码
    落进另一个人的目录，而且完全静默）。
    """
    with engine.begin() as conn:
        ambiguous: List[str] = []
        unmatched: List[str] = []
        bound = 0
        for agent_id, player_no in bindings:
            candidates = conn.execute(
                text("SELECT id FROM roster_entry WHERE player_no = :no"),
                {"no": player_no},
            ).fetchall()
            if len(candidates) == 1:
                # 当年写的是 ``agent.roster_entry_id``；那一列在迁移 021 搬进了
                # ``agent_binding``，而重建按**当前模型**建表 —— 所以这里直接写绑定表
                conn.execute(
                    text(
                        "INSERT OR IGNORE INTO agent_binding "
                        "(agent_id, roster_entry_id, roster_id, created_at) "
                        "SELECT :aid, e.id, e.roster_id, CURRENT_TIMESTAMP "
                        "FROM roster_entry e WHERE e.id = :rid"
                    ),
                    {"rid": candidates[0][0], "aid": agent_id},
                )
                bound += 1
            elif len(candidates) > 1:
                ambiguous.append(player_no)
            else:
                unmatched.append(player_no)

    if bound:
        log.info("迁移：%d 台老机器按编号映射回名单条目", bound)
    for label, items in (("编号在多份名单里出现", ambiguous), ("编号不在任何名单里", unmatched)):
        if items:
            log.warning(
                "迁移：%d 台老机器无法自动映射（%s）：%s —— 它们会回到未配对状态，"
                "请在「机器配对」里重新配对",
                len(items),
                label,
                "、".join(sorted(set(items))[:20]),
            )


def _migration_003_player_notice(engine: Engine) -> None:
    """给场次加"给选手看的注意事项"（``contest.player_notice``）。

    刻意做成最朴素的那种一步：**一个可空列的 ADD COLUMN**，不重建表、不回填、
    不引入新表。

    为什么不塞进 ``_BASELINE_COLUMNS``：基线只服务 ``user_version == 0`` 的库
    （迁移器出现之前建的那些）。开发期已经停在版本 2 上的库不会被基线碰到 ——
    而"老库少一列"恰恰只会在它身上发生，所以这里必须是一条真会跑的迁移。
    漏掉的表现是：选手页在那个库上直接 500（``no such column``），
    而新库一切正常 —— 那种"只有升级上来的库才坏"的故障最难查。

    新库那边由 ``create_all`` 直接建出这一列，跑这里时是空操作；版本号照样推进，
    否则两条路径的 ``user_version`` 会分叉。
    """
    if "contest" in _tables(engine):
        _add_column(engine, "contest", "player_notice", "TEXT")


def _migration_004_agent_last_seen_ip(engine: Engine) -> None:
    """给机器加"最近一次请求的来源 IP"（``agent.last_seen_ip``）。

    选手页的"自动匹配本机"要靠它：选手什么都不填，服务端按来源 IP 找到那台机器。
    所以这一列必须在**每一次**带凭据的请求上更新，而不只是心跳时 —— 选手页
    自己不会触发心跳（它拿着一个还没有身份的请求进来）。

    同样是一个可空列的 ``ADD COLUMN``：老机器还没有这一列时是 NULL，
    匹配不上就 404 并请选手手填场次与考号，而不是猜。
    """
    if "agent" in _tables(engine):
        _add_column(engine, "agent", "last_seen_ip", "VARCHAR(64)")


def _migration_005_contest_window(engine: Engine) -> None:
    """场次的可配置考试时间窗：补上 ``starts_at`` / ``ends_at``，撤掉 ``player_notice``。

    这一版一次做成两件事，因为它们动的是**同一张表、同一个重建动作**：

    1. 补上 ``starts_at`` / ``ends_at``。这两列从服务端第一版起就在模型里，
       但从来没有接口读写、也没留过迁移记录 —— 开发期的库结构靠
       ``db reset --yes`` 兜底、不保证兼容，所以凡是缺列的库都在这里补上。
    2. 删掉 ``player_notice``（迁移 003 加的）。考场公告改成"下发一份 NOTICE.md
       文件"之后，这个字段没有任何读者了；留着它，老库会带着一列永远没人读的数据
       跑下去，而新库没有那一列 —— 两条升级路径从此结构不同。

    **为什么不去改 003 让它别加这一列**：003 早就跑过了。现在每一个真的开发库
    （``runtime/server/syncoj.db`` 停在版本 4）里那一列都在，改历史只会让
    "已经加上的列"永远没人删。所以是"003 加、005 减"，链条上看着多余，
    但这正是迁移只能往前走的那一面。

    重建只在**真的需要**时做：重建是这套迁移里唯一"整表搬动"的动作，配方见
    :func:`_rebuild_table`（关外键 + autocommit，少一条就会顺着 ``ON DELETE
    CASCADE`` 把 ``player`` / ``problem`` / ``agent_status`` 清空）。
    表已经和模型一致时不重建 —— 无谓地跑一遍就是白冒一次丢数据的风险。
    """
    if "contest" not in _tables(engine):
        return

    columns = _columns(engine, "contest")
    if "player_notice" not in columns and "starts_at" in columns and "ends_at" in columns:
        # 已经和模型一致：什么都不用做（新库、以及已经升上来的库都走这一支）
        return

    _rebuild_table(engine, "contest")


def _migration_006_release_bootstrap_key(engine: Engine) -> None:
    """给发布记录加"这个包附带的是哪把统一注册密钥"（``agent_release.bootstrap_key_id``）。

    需求是"发版时可以选择附带一把统一注册密钥"。服务端只存密钥的哈希、拿不到明文，
    所以带不动"已经签发过的那一把" —— 只能在构建那一刻现场签一把新的，然后把
    **它的 id** 记在这一列上，界面据此显示标签、并给一个就地吊销的入口。

    **为什么是重建而不是 ADD COLUMN**：这一列要带 ``ON DELETE SET NULL``，
    而 SQLite 的 ``ALTER TABLE ADD COLUMN`` 不接受带动作的外键子句
    （会报 "Cannot add a REFERENCES column with non-NULL default value" 这一族错误）。
    ``agent_release`` 没有子表、也没有外部索引，重建的代价只是一行数据搬移；
    配方照 :func:`_rebuild_table`（关外键 + autocommit），见模块 docstring 的三条规矩。

    ``SET NULL`` 而不是 ``CASCADE``：密钥被删之后**版本记录必须还在**。
    "这个包是哪天发出去的、当时带的是哪把钥匙"是排查现场的第一手材料，
    不能因为随手清掉一行密钥记录就一起消失。

    新库由 ``create_all`` 直接建出这一列，跑这里时是空操作 —— 但版本号照样推进，
    否则两条路径的 ``user_version`` 会分叉。
    """
    if "agent_release" not in _tables(engine):
        return
    if "bootstrap_key_id" in _columns(engine, "agent_release"):
        # 已经和模型一致（新库、以及已经升上来的库都走这一支）
        return
    _rebuild_table(engine, "agent_release")


def _migration_007_release_public_key(engine: Engine) -> None:
    """机器记录**最近一次报告有发布公钥**的时刻（``agent.release_public_key_at``）。

    用途是远程卸载授权的门禁：卸载要 root，而机器只能用升级信任锚验那枚令牌，
    所以在没报告过公钥的机器上签授权是白费 —— 它一定拒收，教师那边却显示成功。

    全是 ``ADD COLUMN`` + 可空：老库里的机器**没有**这一列的历史值，而"没报过"
    与"没有"在判据上应当得到同一个结论，所以空白就是正确初始状态，不需要回填。
    """
    if "agent" not in _tables(engine):
        return
    _add_column(engine, "agent", "release_public_key_at", "DATETIME")


def _migration_008_release_install_policy(engine: Engine) -> None:
    """给发布记录加随包带下去的三条安装策略（``agent_release`` 的三个新列）。

    用途见 ``services/install_policy.py``：装机与升级时机器按它们行动，而台账与
    升级清单要在**不读包**的情况下把它们报出来。

    三列全是 ``ADD COLUMN`` + 可空，**不回填**：老记录的实际行为就是"不改配置、
    密钥不动、按默认模式升级"，而读的那一侧（``build_install_policy``）会按默认值
    补 —— 回填一份默认值只是把同一件事写两遍，将来默认值变了还得解释"库里那批
    旧值算不算历史事实"。
    """
    if "agent_release" not in _tables(engine):
        return
    _add_column(engine, "agent_release", "bootstrap_key_policy", "VARCHAR(16)")
    _add_column(engine, "agent_release", "config_policy_json", "TEXT")
    _add_column(engine, "agent_release", "upgrade_mode", "VARCHAR(16)")


def _migration_009_agent_scan_missing(engine: Engine) -> None:
    """机器记录"本机上不存在的扫描根"（``agent.scan_missing_json``）。

    Agent 每轮心跳都会报当前不存在的扫描根（最多 5 条绝对路径）。服务端拿它做两件
    事：在机器列表上写一句"选手目录还没建"，以及**在状态变化时**记一条审计 ——
    缺失出现是 warning、恢复是 info。后者要求"这一次和上一次比有没有变"，
    所以必须落库，不能只放内存。

    只有一个 ``ADD COLUMN`` + 可空：老库里的机器**没有**这一列的历史值，而"没报过"
    与"没有已知缺失"在判据上是同一个结论，空白就是正确初始状态。
    """
    if "agent" not in _tables(engine):
        return
    _add_column(engine, "agent", "scan_missing_json", "TEXT")


def _migration_010_runtime_settings(engine: Engine) -> None:
    """运行参数表（``runtime_setting``）：心跳节奏与离线判定。

    这张表由 ``create_all`` 负责建（新库直接就有），迁移这一步只推进版本号 ——
    但**必须存在**：不写的话，老库升上来时 ``user_version`` 会停在上一步，而
    "新库与老库结构一致"那条守卫测试会红。理由与其他"新表交给 create_all"的
    步骤一致（见模块 docstring 第 3 条）。
    """
    return


def _migration_011_agent_scan_skipped(engine: Engine) -> None:
    """机器记录"本轮被题目预设挡掉的文件数"（``agent.scan_skipped``）。

    ``services/collect.py`` 只收匹配得上题目的文件，被挡掉的记一条审计 —— 但**只在
    状态变化时**记，否则 30 秒一条会把审计刷满。判"有没有变"必须有上一次的值，
    所以它落库而不是只放内存。

    只有一个 ``ADD COLUMN`` + 可空：``NULL`` 与 ``0`` 在判据上是同一个结论
    （现在没有被挡掉的文件），老库里没有这一列就是正确初始状态。
    """
    if "agent" not in _tables(engine):
        return
    _add_column(engine, "agent", "scan_skipped", "INTEGER")


def _migration_012_agent_diagnostics(engine: Engine) -> None:
    """诊断回传：``agent`` 加一次性请求标记，新表 ``agent_diagnostic`` 交给 create_all。

    ``diagnostics_requested_at`` 是"教师点了「要一份」，等下一次心跳取走"的标记。
    它必须落库：只放内存的话，服务端在教师点完到机器心跳之间重启一次，这次请求
    就静默消失了 —— 而现场表现只是"点了没反应"。

    只有一个 ``ADD COLUMN`` + 可空：老库里的机器没有这一列，而"没点过"与
    "没有待取标记"是同一个结论，空白就是正确初始状态。

    新表（``agent_diagnostic``，每台机器最新一份诊断包）由 ``create_all`` 负责建，
    理由见模块 docstring 第 3 条：新表不进迁移，迁移只负责给已有表补列。
    """
    if "agent" not in _tables(engine):
        return
    _add_column(engine, "agent", "diagnostics_requested_at", "DATETIME")


def _migration_013_source_scanned_sha(engine: Engine) -> None:
    """台账把"最近一次扫描到的"与"已存下的"内容指纹分开（``source_file.scanned_sha256``）。

    曾经只有一列 ``sha256``，tick 在**上传之前**就把它改成新扫描值、却不复位
    ``content_stored``：那一轮只要没传上，之后就再也不要求上传（见模型上的说明）。

    回填：老行的"最近一次扫描"就是 ``sha256`` —— 老代码每次 tick 都会把它改成
    扫描值。对于 ``content_stored=1`` 却已经被那个缺陷改坏了指纹的行，回填之后
    两列相等，仍然判成"已存"：坏掉的那一版找不回来（内容从没到过服务端），
    但**下一次**选手保存就会被正确地要求上传。
    """
    if "source_file" not in _tables(engine):
        return
    _add_column(engine, "source_file", "scanned_sha256", "VARCHAR(64)")
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE source_file SET scanned_sha256 = sha256 WHERE scanned_sha256 IS NULL")
        )


def _migration_014_deploy_failure_count(engine: Engine) -> None:
    """下发目标记连续失败次数（``deploy_target.failure_count``）。

    机器的下载失败曾经只发一条事件、从不回写目标：失败的目标永远显示"进行中"，
    管理端的"重试"按钮几乎用不上。只加一列可空整数：老行没有失败记录，
    NULL 读作 0 就是正确的初始状态。
    """
    if "deploy_target" not in _tables(engine):
        return
    _add_column(engine, "deploy_target", "failure_count", "INTEGER")


def _migration_015_deploy_task_cancelled_at(engine: Engine) -> None:
    """下发任务改为读时聚合状态：加 ``cancelled_at``、删掉存储的 ``status``。

    ``deploy_task.status`` 曾是目标状态的一份缓存，回执、取消、重试、重排四处
    各自去改，取消接口又按它判断 —— 对不上的时候界面与行为各说各的。现在任务
    状态每次从目标聚合，唯一要单独记的是「教师取消过」，即 ``cancelled_at``。

    三步，顺序不能换：

    1. 加可空列 ``cancelled_at``；
    2. 回填：老库里 ``status='cancelled'`` 的任务记成已取消。取消的确切时刻从没
       记过，用建任务时间代替 —— 这一列只用来判断"取消过没有"，时刻不参与判断；
    3. 按模型重建表，删掉 ``status``（删列只能重建，配方见 :func:`_rebuild_table`，
       外键关着做，``deploy_target`` 的行不会被级联删掉）。

    全新库由 ``create_all`` 直接建出没有 ``status`` 的表，第 2、3 步都是空操作。
    """
    if "deploy_task" not in _tables(engine):
        return
    _add_column(engine, "deploy_task", "cancelled_at", "DATETIME")
    if "status" not in _columns(engine, "deploy_task"):
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE deploy_task SET cancelled_at = created_at "
                "WHERE status = 'cancelled' AND cancelled_at IS NULL"
            )
        )
    _rebuild_table(engine, "deploy_task")


#: 迁移 016 要补的索引。名字与模型上 ``index=True`` 生成的一致（``ix_<表>_<列>``），
#: 全新库由 ``create_all`` 建出同名索引，这里的 ``IF NOT EXISTS`` 就是空操作。
_EVENT_LOG_INDEXES: Sequence[Tuple[str, str]] = (
    ("ix_event_log_level", "level"),
    ("ix_event_log_category", "category"),
)


def _migration_017_drop_agent_status(engine: Engine) -> None:
    """删 ``agent_status``：后台任务每几秒把内存注册表刷进去，但从来没有任何代码读它。

    注释里说它"让服务端重启后 Web 不会看到空白"，实际上重启后的在线列表来自
    内存注册表（首个 tick 就填上），这张表只是白白占写入。外键关掉再删（见
    :func:`_drop_table`）—— 它是 ``agent`` 的子表，不会牵连父表。
    """
    _drop_table(engine, "agent_status")


def _migration_016_event_log_indexes(engine: Engine) -> None:
    """审计事件按级别、类别建索引。

    审计页按这两列筛、清理按级别删，而这张表是全库长得最快的一张（每台机器
    每轮心跳都可能写）。只加索引、不动数据，可以在任何时候重跑。
    """
    if "event_log" not in _tables(engine):
        return
    with engine.begin() as conn:
        for name, column in _EVENT_LOG_INDEXES:
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS %s ON event_log (%s)" % (name, column))
            )


def _migration_018_problem_builtin_judge(engine: Engine) -> None:
    """题目加自带评测（§12）的配置与数据包指纹。

    新表 ``judge_task`` / ``judge_worker`` 交给 ``create_all``；这里只给已有的 ``problem`` 补列。
    ``judge_mode`` / ``io_mode`` 回填默认值：老题目一律仍是外部评测器、标准 IO。
    """
    if "problem" not in _tables(engine):
        return
    for name, ddl in (
        ("judge_mode", "VARCHAR(16)"),
        ("time_limit_ms", "INTEGER"),
        ("memory_limit_mb", "INTEGER"),
        ("io_mode", "VARCHAR(16)"),
        ("compile_flags", "VARCHAR(200)"),
        ("testdata_sha256", "VARCHAR(64)"),
        ("testdata_name", "VARCHAR(255)"),
        ("testdata_size", "BIGINT"),
        ("testdata_info", "TEXT"),
    ):
        _add_column(engine, "problem", name, ddl)
    with engine.begin() as conn:
        conn.execute(text("UPDATE problem SET judge_mode = 'external' WHERE judge_mode IS NULL"))
        conn.execute(text("UPDATE problem SET io_mode = 'stdio' WHERE io_mode IS NULL"))


def _migration_019_problem_io_files(engine: Engine) -> None:
    """题目可自定义文件 IO 的输入/输出文件名。

    导入的外来题目（LemonLime / HOJ / Hydro）常常文件名与 ident 不同；两列为 NULL
    表示沿用 ``<ident>.in`` / ``<ident>.out``，老数据行为不变。
    """
    if "problem" not in _tables(engine):
        return
    for name in ("input_file", "output_file"):
        _add_column(engine, "problem", name, "VARCHAR(64)")


def _migration_020_source_versions(engine: Engine) -> None:
    """代码版本历史与按版本记的评测结果（§12.9）。

    1. ``contest`` 加自动入队的开关与去抖秒数，老场次回填 ``off`` / 60（不改变行为）；
    2. ``judge_task`` 按模型重建：去掉"每 (选手, 题目) 只留一条"的唯一约束（任务即历史），
       补上版本、触发方式、结果等列（全部可空，老任务 ``trigger`` 为空读作 ``manual``）。
       删约束只能重建，配方见 :func:`_rebuild_table`；
    3. 新表 ``source_version`` 交给 ``create_all``；这里用 ``source_file`` 里**已存下内容**的
       当前版本补一条初始版本（``received_at`` 取最近一次见到的时刻，``problem`` 留空，
       读的一侧按当前题目模式归题）。已有同一 (选手, 路径, 指纹) 的不重复补，可重跑。
    """
    tables = _tables(engine)
    if "contest" in tables:
        _add_column(engine, "contest", "auto_judge", "VARCHAR(16)")
        _add_column(engine, "contest", "auto_judge_delay", "INTEGER")
        with engine.begin() as conn:
            conn.execute(text("UPDATE contest SET auto_judge = 'off' WHERE auto_judge IS NULL"))
            conn.execute(text("UPDATE contest SET auto_judge_delay = 60 WHERE auto_judge_delay IS NULL"))
    if "judge_task" in tables and "trigger" not in _columns(engine, "judge_task"):
        _rebuild_table(engine, "judge_task")
    if "source_file" in tables and "source_version" in _tables(engine):
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO source_version (player_id, rel_path, sha256, size, received_at) "
                "SELECT f.player_id, f.rel_path, f.sha256, f.size, f.last_seen_at FROM source_file f "
                "WHERE f.content_stored = 1 AND NOT EXISTS ("
                " SELECT 1 FROM source_version v WHERE v.player_id = f.player_id"
                " AND v.rel_path = f.rel_path AND v.sha256 = f.sha256) "
                "ORDER BY f.last_seen_at, f.id"
            ))


def _migration_021_agent_binding(engine: Engine) -> None:
    """机器可以同时绑多份名单：``agent.roster_entry_id`` 搬进 ``agent_binding`` 后删掉。

    ``agent_binding`` 由 ``create_all`` 建；这里把老的单值绑定逐条搬过去
    （``roster_id`` 取条目所在的名单），再按 :func:`_rebuild_table` 的配方重建
    ``agent`` 去掉那一列。``INSERT OR IGNORE`` 让重跑是空操作；老库里"一人一机"
    由应用层守着，搬过来不会撞 ``(roster_entry_id)`` 唯一约束。
    """
    if "agent" not in _tables(engine) or "roster_entry_id" not in _columns(engine, "agent"):
        return
    with engine.begin() as conn:
        moved = conn.execute(
            text(
                "INSERT OR IGNORE INTO agent_binding "
                "(agent_id, roster_entry_id, roster_id, created_at) "
                "SELECT a.id, e.id, e.roster_id, COALESCE(a.claimed_at, CURRENT_TIMESTAMP) "
                "FROM agent a JOIN roster_entry e ON e.id = a.roster_entry_id "
                "WHERE a.roster_entry_id IS NOT NULL ORDER BY a.id"
            )
        ).rowcount
    if moved:
        log.info("迁移：%d 条机器绑定搬进 agent_binding", moved)
    _rebuild_table(engine, "agent")


def _migration_022_contest_player_password(engine: Engine) -> None:
    """场次加考生页密码哈希列。

    NULL = 本场不开放「准考证号 + 密码」登录考生页，老场次行为不变。
    """
    if "contest" not in _tables(engine):
        return
    _add_column(engine, "contest", "player_password_hash", "VARCHAR(255)")


def _migration_023_judge_worker_status(engine: Engine) -> None:
    """评测机记自报状态与管理动作（§12.10）。

    自报状态（版本、沙箱后端、是否隔离、主机名、平台、并发数、轮询间隔）全部可空：
    旧评测机不报，读的一侧按"旧版"显示。``enabled`` 回填 1（老评测机照常领任务）、
    ``desired`` 回填 ``run``、``is_local`` 回填 0（迁移之前不存在本机评测机）。
    """
    if "judge_worker" not in _tables(engine):
        return
    for name, ddl in (
        ("version", "VARCHAR(32)"),
        ("backend", "VARCHAR(16)"),
        ("isolated", "BOOLEAN"),
        ("hostname", "VARCHAR(128)"),
        ("platform", "VARCHAR(32)"),
        ("slots", "INTEGER"),
        ("poll_seconds", "INTEGER"),
        ("enabled", "BOOLEAN"),
        ("desired", "VARCHAR(16)"),
        ("is_local", "BOOLEAN"),
        ("boot_id", "VARCHAR(32)"),
        ("desired_boot", "VARCHAR(32)"),
    ):
        _add_column(engine, "judge_worker", name, ddl)
    with engine.begin() as conn:
        conn.execute(text("UPDATE judge_worker SET enabled = 1 WHERE enabled IS NULL"))
        conn.execute(text("UPDATE judge_worker SET desired = 'run' WHERE desired IS NULL"))
        conn.execute(text("UPDATE judge_worker SET is_local = 0 WHERE is_local IS NULL"))


def _migration_024_judge_flags(engine: Engine) -> None:
    """评测机可远程改并发数；评测结果记疑似违规 / 风险条数（§12.10、§12.11）。

    1. ``judge_worker`` 加 ``desired_slots``（NULL = 没设过）与 ``features``（旧评测机 NULL）；
    2. ``judge_task`` / ``judge_run`` 加 ``warning_count`` / ``risk_count``，回填：把已有的
       ``result_json`` / ``raw_json`` 解析一次按 :func:`precheck.count_flags_json` 计数，其余为 0。
       只改仍为 NULL 的行，可重跑；
    3. 「评测服务」开关存在已有的 ``runtime_setting`` 表里（键 ``judge_service``），不用加表。
    """
    from .judging.precheck import count_flags_json

    tables = _tables(engine)
    if "judge_worker" in tables:
        _add_column(engine, "judge_worker", "desired_slots", "INTEGER")
        _add_column(engine, "judge_worker", "features", "VARCHAR(128)")
    for table, column in (("judge_task", "result_json"), ("judge_run", "raw_json")):
        if table not in tables:
            continue
        _add_column(engine, table, "warning_count", "INTEGER")
        _add_column(engine, table, "risk_count", "INTEGER")
        # 结果文档可能很大（单份上限 2 MB）：不一次全读进内存。只有含这两个键的才可能非零，
        # 先用 LIKE 挑出来按 id 分批解析，其余一条 UPDATE 置 0
        candidates = (
            "(warning_count IS NULL OR risk_count IS NULL) AND "
            "(%s LIKE '%%\"precheck_warnings\"%%' OR %s LIKE '%%\"risk_events\"%%')" % (column, column)
        )
        last_id = 0
        while True:
            with engine.begin() as conn:
                rows = conn.execute(text(
                    "SELECT id, %s FROM %s WHERE %s AND id > :last ORDER BY id LIMIT 200" % (column, table, candidates)
                ), {"last": last_id}).all()
                for row_id, raw in rows:
                    warnings, risks = count_flags_json(raw)
                    conn.execute(
                        text("UPDATE %s SET warning_count = :w, risk_count = :r WHERE id = :id" % table),
                        {"w": warnings, "r": risks, "id": row_id},
                    )
            if not rows:
                break
            last_id = rows[-1][0]
        with engine.begin() as conn:
            conn.execute(text(
                "UPDATE %s SET warning_count = COALESCE(warning_count, 0), risk_count = COALESCE(risk_count, 0) "
                "WHERE warning_count IS NULL OR risk_count IS NULL" % table
            ))


def _migration_025_smart_judge(engine: Engine) -> None:
    """自动评测的智能模式与任务优先级（§12.12）。

    1. ``contest`` 加智能模式的五个阈值与 ``smart_end_done_at``，全部可空、不回填
       （NULL 读作默认值，老场次 ``auto_judge`` 不变，行为不变）；
    2. ``judge_task`` 加 ``priority`` / ``reason`` / ``target_version_id``。``priority`` 按触发方式
       回填：手动、历史版本重测与迁移前的空触发方式 100，收到新版本即评 10；只改仍为 NULL 的行，可重跑。
    """
    tables = _tables(engine)
    if "contest" in tables:
        for name, ddl in (
            ("smart_stable_seconds", "INTEGER"),
            ("smart_idle_seconds", "INTEGER"),
            ("smart_near_end_seconds", "INTEGER"),
            ("smart_cooldown_seconds", "INTEGER"),
            ("smart_queue_factor", "INTEGER"),
            ("smart_end_done_at", "DATETIME"),
        ):
            _add_column(engine, "contest", name, ddl)
    if "judge_task" in tables:
        _add_column(engine, "judge_task", "priority", "INTEGER")
        _add_column(engine, "judge_task", "reason", "VARCHAR(16)")
        _add_column(
            engine, "judge_task", "target_version_id",
            "INTEGER REFERENCES source_version (id) ON DELETE SET NULL",
        )
        # 没有 trigger 列的极老结构（迁移 020 之前的形状只在测试里出现）一律按手动算
        rule = (
            "CASE WHEN trigger = 'auto' THEN 10 ELSE 100 END"
            if "trigger" in _columns(engine, "judge_task") else "100"
        )
        with engine.begin() as conn:
            conn.execute(text("UPDATE judge_task SET priority = %s WHERE priority IS NULL" % rule))


def _migration_026_problem_types(engine: Engine) -> None:
    """题型与评测状态（§12.13、§12.5）。

    ``problem`` 加 ``problem_type`` / ``compare_mode``；``judge_task`` 加 ``sources_json`` / ``phase``。
    全部可空、不回填：NULL 读作传统题、两种空白都忽略、没有答案文件清单、没报阶段 —— 老数据行为不变。
    """
    tables = _tables(engine)
    if "problem" in tables:
        _add_column(engine, "problem", "problem_type", "VARCHAR(16)")
        _add_column(engine, "problem", "compare_mode", "VARCHAR(16)")
    if "judge_task" in tables:
        _add_column(engine, "judge_task", "sources_json", "TEXT")
        _add_column(engine, "judge_task", "phase", "VARCHAR(16)")


#: 迁移 027 补的索引：(索引名, 表, 列)。名字与 ``models.py`` 里的一致，新库升级库结构才相同
_INDEXES_027 = (
    ("ix_deploy_target_player", "deploy_target", ("player_id", "status")),
    ("ix_deploy_task_contest", "deploy_task", ("contest_id",)),
    ("ix_deploy_task_asset", "deploy_task", ("asset_id",)),
    ("ix_judge_run_player", "judge_run", ("player_id",)),
    ("ix_judge_task_player", "judge_task", ("player_id",)),
    ("ix_judge_task_worker", "judge_task", ("worker_id",)),
    ("ix_judge_task_target", "judge_task", ("target_version_id",)),
    ("ix_event_contest", "event_log", ("contest_id",)),
)


def _migration_027_hot_path_indexes(engine: Engine) -> None:
    """热路径与外键级联要用的索引。

    * 心跳每轮按选手查 ``deploy_target``，没有索引就是每次全表扫；
    * SQLite 删父行时要按外键列找子行，外键列没索引 = **每删一行父表扫一遍子表**：
      删一场 200 人的旧场次要 20 多秒，期间写锁不放，全部心跳都写不进去；
    * ``event_log`` 的 ``(contest_id, ts)`` 换成 ``(contest_id)``（理由见模型注释）。

    只动索引、不动数据，可以重跑。
    """
    present = {table: set(_columns(engine, table)) for _, table, _ in _INDEXES_027}
    with engine.begin() as conn:
        for name, table, columns in _INDEXES_027:
            if set(columns) <= present[table]:
                conn.execute(
                    text("CREATE INDEX IF NOT EXISTS %s ON %s (%s)" % (name, table, ", ".join(columns)))
                )
        conn.execute(text("DROP INDEX IF EXISTS ix_event_contest_ts"))


def _migration_028_player_extra_minutes(engine: Engine) -> None:
    """选手加单独延时的分钟数。NULL = 不延时，老数据行为不变。"""
    if "player" not in _tables(engine):
        return
    _add_column(engine, "player", "extra_minutes", "INTEGER")


def _migration_029_stack_limit(engine: Engine) -> None:
    """题目加单独的栈空间限制。NULL = 不单独限制，老题目行为不变。"""
    if "problem" not in _tables(engine):
        return
    _add_column(engine, "problem", "stack_limit_mb", "INTEGER")


def _migration_030_deploy_target_machine(engine: Engine) -> None:
    """下发目标记下是哪台机器收到的，换机后据此补发。

    老行为 NULL：下一次心跳时认下当时那台机器，不补发 —— 分不清它是不是换过。
    """
    if "deploy_target" not in _tables(engine):
        return
    _add_column(engine, "deploy_target", "machine_key", "VARCHAR(96)")


def _migration_031_scores_published(engine: Engine) -> None:
    """场次加成绩公布时刻。NULL = 没公布，老场次的考生页行为不变。"""
    if "contest" not in _tables(engine):
        return
    _add_column(engine, "contest", "scores_published_at", "DATETIME")


def _migration_032_std_verify(engine: Engine) -> None:
    """标程验题（§12.18）。

    1. ``problem`` 加标程三列，NULL = 没有标程；
    2. ``judge_task.player_id`` 改成可空：验题任务没有选手。SQLite 改不了可空性，只能重建表。
    """
    tables = _tables(engine)
    if "problem" in tables:
        _add_column(engine, "problem", "std_sha256", "VARCHAR(64)")
        _add_column(engine, "problem", "std_name", "VARCHAR(255)")
        _add_column(engine, "problem", "std_size", "INTEGER")
    if "judge_task" in tables:
        with engine.connect() as conn:
            info = conn.execute(text("PRAGMA table_info(judge_task)")).fetchall()
        if any(row[1] == "player_id" and row[3] for row in info):
            _rebuild_table(engine, "judge_task")


_INDEXES_033 = (
    ("ix_judge_task_key", ("judge_key", "status")),
    ("ix_judge_task_worker", ("worker_id", "status")),
    ("ix_judge_task_contest", ("contest_id",)),
    ("ix_judge_task_contest_status", ("contest_id", "status")),
)


def _migration_033_judge_task_indexes(engine: Engine) -> None:
    """评测任务的索引：领任务、评测机列表、任务列表不再随历史任务变多而变慢。

    前两个是同名换列，先删再建。只动索引、不动数据，可以重跑。
    """
    if "judge_task" not in _tables(engine):
        return
    present = set(_columns(engine, "judge_task"))
    with engine.begin() as conn:
        for name, columns in _INDEXES_033:
            if set(columns) <= present:
                conn.execute(text("DROP INDEX IF EXISTS %s" % name))
                conn.execute(text("CREATE INDEX %s ON judge_task (%s)" % (name, ", ".join(columns))))


def _migration_034_time_factors(engine: Engine) -> None:
    """题目加各语言的时限倍数。NULL = 用默认倍数。"""
    if "problem" not in _tables(engine):
        return
    _add_column(engine, "problem", "time_factors", "VARCHAR(200)")


def _migration_035_judge_environment(engine: Engine) -> None:
    """评测机加环境现状与要做的环境操作。NULL = 旧评测机没报 / 没有操作。"""
    if "judge_worker" not in _tables(engine):
        return
    _add_column(engine, "judge_worker", "environment", "TEXT")
    _add_column(engine, "judge_worker", "desired_setup", "VARCHAR(200)")


def _migration_036_retest_percent(engine: Engine) -> None:
    """题目加略微超时自动重测的幅度。NULL = 默认（开启，10%），0 = 关闭。"""
    if "problem" not in _tables(engine):
        return
    _add_column(engine, "problem", "retest_percent", "INTEGER")


def _migration_037_admin_session_origin(engine: Engine) -> None:
    """管理员会话记下怎么登录的、从哪台记住的设备登录的。NULL = 之前的会话。"""
    if "admin_session" not in _tables(engine):
        return
    _add_column(engine, "admin_session", "via", "VARCHAR(16)")
    _add_column(engine, "admin_session", "device_id", "INTEGER")


def _migration_038_access_token_permissions(engine: Engine) -> None:
    """038：访问令牌加权限。

    之前签发的都只能导入题目，补成 ``import``：不会因为升级多出读成绩和代码的权限。
    """
    if "access_token" not in _tables(engine):
        return
    _add_column(engine, "access_token", "permissions", "VARCHAR(128) NOT NULL DEFAULT 'import'")


MIGRATIONS: List[Tuple[int, str, Callable[[Engine], None]]] = [
    (1, "统一密钥注册 + 名单库所需的结构", _migration_001_enrollment),
    (2, "机器永久绑定名单条目；去掉注册码链路", _migration_002_roster_binding),
    (3, "场次增加给选手看的注意事项", _migration_003_player_notice),
    (4, "机器记录最近一次请求的来源 IP", _migration_004_agent_last_seen_ip),
    (
        5,
        "场次增加开考/结束时间；去掉场次上的选手注意事项",
        _migration_005_contest_window,
    ),
    (
        6,
        "发布记录记住随包附带的那把统一注册密钥",
        _migration_006_release_bootstrap_key,
    ),
    (
        7,
        "机器记录最近一次报告有发布公钥的时刻",
        _migration_007_release_public_key,
    ),
    (
        8,
        "发布记录记住随包带走的三条安装策略",
        _migration_008_release_install_policy,
    ),
    (
        9,
        "机器记录本轮不存在的扫描根",
        _migration_009_agent_scan_missing,
    ),
    (
        10,
        "运行参数表（心跳节奏与离线判定）",
        _migration_010_runtime_settings,
    ),
    (
        11,
        "机器记录本轮被题目预设挡掉的文件数",
        _migration_011_agent_scan_skipped,
    ),
    (
        12,
        "诊断回传：机器的一次性请求标记与诊断包表",
        _migration_012_agent_diagnostics,
    ),
    (
        13,
        "代码台账分开记录最近一次扫描与已存下的内容指纹",
        _migration_013_source_scanned_sha,
    ),
    (
        14,
        "下发目标记连续下载失败次数",
        _migration_014_deploy_failure_count,
    ),
    (
        15,
        "下发任务状态改为读时聚合：记取消时刻、删掉存储的状态列",
        _migration_015_deploy_task_cancelled_at,
    ),
    (
        16,
        "审计事件按级别、类别建索引",
        _migration_016_event_log_indexes,
    ),
    (
        17,
        "删掉只写不读的在线状态快照表 agent_status",
        _migration_017_drop_agent_status,
    ),
    (
        18,
        "题目加自带评测的配置与数据包指纹",
        _migration_018_problem_builtin_judge,
    ),
    (
        19,
        "题目可自定义文件 IO 的输入/输出文件名",
        _migration_019_problem_io_files,
    ),
    (
        20,
        "代码版本历史；评测任务按版本记结果、可自动入队",
        _migration_020_source_versions,
    ),
    (
        21,
        "机器可以同时绑多份名单：绑定搬进 agent_binding",
        _migration_021_agent_binding,
    ),
    (
        22,
        "场次加考生页密码",
        _migration_022_contest_player_password,
    ),
    (
        23,
        "评测机记自报状态，可暂停、远程停止与重启",
        _migration_023_judge_worker_status,
    ),
    (
        24,
        "评测机可远程改并发数；评测结果记疑似违规与风险条数",
        _migration_024_judge_flags,
    ),
    (
        25,
        "自动评测加智能模式；评测任务按优先级领取",
        _migration_025_smart_judge,
    ),
    (
        26,
        "题目加题型与比较方式；评测任务记答案文件清单与评测阶段",
        _migration_026_problem_types,
    ),
    (
        27,
        "补心跳查询与外键级联要用的索引",
        _migration_027_hot_path_indexes,
    ),
    (
        28,
        "选手可单独延时",
        _migration_028_player_extra_minutes,
    ),
    (
        29,
        "题目可单独限制栈空间",
        _migration_029_stack_limit,
    ),
    (
        30,
        "下发目标记下是哪台机器收到的",
        _migration_030_deploy_target_machine,
    ),
    (
        31,
        "场次可向考生公布成绩",
        _migration_031_scores_published,
    ),
    (
        32,
        "题目加标程；评测任务可以没有选手（标程验题）",
        _migration_032_std_verify,
    ),
    (
        33,
        "评测任务的索引：领任务与任务列表不随历史变慢",
        _migration_033_judge_task_indexes,
    ),
    (
        34,
        "题目加各语言的时限倍数",
        _migration_034_time_factors,
    ),
    (
        35,
        "评测机加环境现状与环境操作",
        _migration_035_judge_environment,
    ),
    (
        36,
        "题目加略微超时自动重测的幅度",
        _migration_036_retest_percent,
    ),
    (
        37,
        "管理员会话记下登录方式与设备",
        _migration_037_admin_session_origin,
    ),
    (
        38,
        "访问令牌加权限",
        _migration_038_access_token_permissions,
    ),
]

LATEST_VERSION = MIGRATIONS[-1][0] if MIGRATIONS else 0


# --------------------------------------------------------------------------- #
# 执行
# --------------------------------------------------------------------------- #


def current_version(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("PRAGMA user_version")).scalar() or 0)


def _set_version(engine: Engine, version: int) -> None:
    # PRAGMA 不支持参数绑定，只能拼字符串。version 来自我们自己的常量表，
    # 不是外部输入 —— 但这句话得写下来，免得以后有人照抄到这个模式去拼外部数据。
    with engine.begin() as conn:
        conn.execute(text("PRAGMA user_version=%d" % int(version)))


def _backup_before_migrate(engine: Engine, version: int) -> Optional[Path]:
    """用 SQLite 在线备份把整库拷到 ``<库名>.bak-v<旧版本>-<时间>``，返回备份路径。

    只对文件库做（内存库没有可备份的东西）。备份失败**不阻止**迁移：拒绝启动的
    代价（考场上服务端起不来）比"这一次没有备份"更大 —— 但要大声说出来。
    """
    database = engine.url.database
    if not database or database == ":memory:":
        return None
    source = Path(database)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = source.with_name("%s.bak-v%03d-%s" % (source.name, int(version), stamp))
    try:
        raw = engine.raw_connection()
        try:
            destination = sqlite3.connect(str(target))
            try:
                driver = getattr(raw, "driver_connection", None) or raw.connection  # type: ignore[attr-defined]
                driver.backup(destination)
            finally:
                destination.close()
        finally:
            raw.close()
    except Exception as exc:  # pragma: no cover - 备份失败只告警
        log.error("迁移前备份数据库失败（%s），继续迁移：%s", target, exc)
        return None
    log.warning("数据库结构要从 %03d 升到 %03d，已先备份到 %s", version, LATEST_VERSION, target)
    return target


def migrate(
    engine: Engine, create_missing_tables: bool = True, target: Optional[int] = None
) -> List[str]:
    """把库升到最新结构，返回实际执行过的步骤说明。

    幂等：已经在最新版本上时是空操作（只建缺失的新表）。

    每一步失败都**不推进版本号**，于是下一次启动会重试同一步。绝不允许
    "跳过出错的步骤继续往前跑" —— 那会让库停在一个谁也没设计过的中间状态。

    **新表先建、迁移步骤后跑。** 这个顺序是有原因的：迁移步骤可能要引用
    新表（比如"把老机器按准考证号映射回名单条目"要查 ``roster_entry``），
    而 ``create_all`` 只建缺失的表、不碰已有的表，所以对老库是安全的。
    反过来的话，迁移步骤会撞上"表还不存在"。
    """
    before = current_version(engine)
    if before < LATEST_VERSION and _tables(engine):
        # 已有数据、而且要动结构：先备份。迁移步骤写错（或者中途断电）时，
        # 这是现场唯一能回到"昨天能用的那个库"的东西。新库（没有表）不备份。
        _backup_before_migrate(engine, before)

    if create_missing_tables:
        from .models import Base

        Base.metadata.create_all(engine)

    version = current_version(engine)
    if version == 0:
        _sync_baseline(engine)

    applied: List[str] = []
    for number, description, step in MIGRATIONS:
        if number <= version:
            continue
        if target is not None and number > target:
            # 只给测试用：停在某个版本上，检查那一刻的库（比如"重建表没有顺着外键
            # 吃掉子表"的那些看守用例，子表就是后来被删掉的 agent_status）
            break
        log.info("应用迁移 %03d：%s", number, description)
        step(engine)
        _set_version(engine, number)
        version = number
        applied.append("%03d %s" % (number, description))

    return applied
