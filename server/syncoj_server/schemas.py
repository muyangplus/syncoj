"""API 请求 / 响应模型（pydantic v2）。

这些模型是 **协议的唯一真相源**：FastAPI 由它们导出 OpenAPI，前端 TS 类型从
OpenAPI 生成；Agent 侧因为必须零依赖（不能 import pydantic），改用
``agent/tools/build_fixture.py`` 生成真实 payload，再由契约测试反向校验。

字段命名与 `docs/reference/protocol.md` 必须逐字对应。
"""

from __future__ import annotations

from typing import Any, Dict, Generic, List, Literal, Optional, TypeVar

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "EnrollRequest",
    "EnrollResponse",
    "ScanEntry",
    "TickStats",
    "TickRequest",
    "DeployJob",
    "UpgradeInfo",
    "TickResponse",
    "DiagnosticsUploadOut",
    "UploadResult",
    "AgentEvent",
    "SimpleAck",
    "WhoAmIOut",
    "AnnounceStatusOut",
    "DiagnosticsOut",
    "Page",
]

SHA256_PATTERN = r"^[0-9a-f]{64}$"


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- #
# 列表信封
# --------------------------------------------------------------------------- #

T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    """**所有** GET 集合接口的统一形状。

    ``total`` 是**忽略分页后的真实总数**，不是 ``len(items)``：前端的分页器与
    "清空 N 条"的确认文案都靠它，拿本页条数充数会让第二页显示"共 50 条"。

    这里刻意**不继承** ``_Base``：它是响应模型，没有"请求体多了个字段"这回事，
    而 ``extra="forbid"`` 在响应用途上毫无意义、只会让开放 API 的时候多点噪音。
    """

    items: List[T] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


def page_of(items: List[T], total: int, params: Any) -> "Page[T]":
    """把已经切好页的一批对象装进信封。

    只做装配，不碰 SQL —— 分页由调用方决定是真的 ``LIMIT/OFFSET`` 还是
    Python 切片（见 ``docs/reference/api-conventions.md`` §2）。
    """
    return Page(
        items=items, total=int(total), limit=int(params.limit), offset=int(params.offset)
    )


def slice_page(rows: List[T], params: Any) -> "Page[T]":
    """对有界集合用 Python 切片分页。

    只在"天然就很小"、且要在 Python 里拼字段的集合上用（场次要算在线人数、题目…）。
    ``total`` 仍然是完整长度，所以前端看到的分页信息是真的。
    """
    return page_of(
        rows[params.offset : params.offset + params.limit], len(rows), params
    )


# --------------------------------------------------------------------------- #
# 注册
# --------------------------------------------------------------------------- #


class EnrollRequest(_Base):
    """注册请求。

    只有一条路了：**镜像内置的统一密钥**。每选手注册码已经被"机器永久绑定
    名单条目"取代 —— 逐台发码在"一份镜像装遍整间机房"的现实里根本不可行，
    而两种模式并存意味着每种都要维护、测试、并且迟早有人选错。

    机器身份的三个要素，作用各不相同：

    * ``machine_uuid`` —— Agent 首次运行时生成。**配对之后认机器主要靠它**，
      换凭据、重新注册都按它匹配，不再需要配对码
    * ``machine_fingerprint`` —— 硬件指纹（SMBIOS UUID）。UUID 会随整机快照还原
      一起消失，指纹不会，所以它是第二道依据
    * ``machine_id`` —— 仅供人工辨认（列表里显示），不参与身份判定
    """

    #: 协议版本（见 ``syncoj_server.protocol``）。缺省 0 = 没有这个字段的旧 Agent
    protocol_version: int = Field(default=0, ge=0, le=10000)
    machine_id: str = Field(min_length=1, max_length=128)
    hostname: Optional[str] = Field(default=None, max_length=128)
    agent_version: Optional[str] = Field(default=None, max_length=32)
    os_info: Optional[str] = Field(default=None, max_length=200)

    bootstrap_key: str = Field(min_length=1, max_length=256)
    machine_uuid: Optional[str] = Field(default=None, max_length=64)
    machine_fingerprint: Optional[str] = Field(default=None, max_length=128)


class EnrollResponse(_Base):
    """注册结果。

    三种状态，客户端必须分清 —— 它们看起来都像"注册成功了"，但该做的事完全不同：

    ==================  =========  =============  ==============================
    ``claimed``         ``bound``  ``contest``    客户端该做什么
    ==================  =========  =============  ==============================
    ``false``           false      —              把 ``pair_code`` 显示给人看，等配对
    ``true``            false      ``null``       已配对，但还没有含你的场次：等
    ``true``            true       有值           正常干活：扫代码、收下发
    ==================  =========  =============  ==============================

    "已配对但没场次"这一档是新的：机器绑的是**人**，而某个场次有没有这个人，
    取决于那份名单有没有被应用到场次里。所以配对成功不等于马上能干活 ——
    这个中间状态必须说得出来，否则客户端只能猜（猜错的后果是它去扫一个
    展开不出准考证号的目录）。
    """

    token: str
    agent_id: int
    #: 已经绑定了名单条目（人）
    claimed: bool = True
    #: 未绑定时的一次性配对码，**六位数字**
    pair_code: Optional[str] = None
    #: 已解析出可用的场次与选手
    bound: bool = False
    #: 没能解析出场次时的人话原因（界面与日志都用它）
    reason: Optional[str] = None

    player_no: str = ""
    player_name: Optional[str] = None
    contest_id: Optional[int] = None
    contest_slug: str = ""
    contest_name: str = ""
    config: Dict[str, Any] = Field(default_factory=dict)


# --------------------------------------------------------------------------- #
# tick
# --------------------------------------------------------------------------- #


class ScanEntry(_Base):
    """一条扫描结果。**不含文件内容**，只有索引。"""

    path: str = Field(max_length=1024)
    sha256: str = Field(pattern=SHA256_PATTERN)
    size: int = Field(ge=0)
    mtime: int = Field(ge=0)


class DeployProgress(_Base):
    """一个下发目标在本机的进度（分片里已经有多少字节）。"""

    target_id: int
    bytes_done: int = Field(ge=0)


class DeployDone(_Base):
    """一个下发目标已经在本机落地，落地的是**哪一份内容**。

    带 ``sha256`` 是为了让服务端只认"当前这一版"的回执：教师在线改了正文 /
    改了 zip 密码之后，迟到的旧版回执不能把新内容标成已完成。
    """

    target_id: int
    sha256: str = Field(min_length=64, max_length=64)


class DeployFailed(_Base):
    """一个下发目标本轮没下成，以及原因（给教师看的）。"""

    target_id: int
    reason: str = Field(default="", max_length=300)


class RestoreReport(_Base):
    """一个恢复作业（§4.11）的结果。只在服务端派过恢复作业之后才会上报。"""

    path: str = Field(max_length=1024)
    sha256: str = Field(pattern=SHA256_PATTERN)
    ok: bool
    reason: str = Field(default="", max_length=300)


class CleanupUnsaved(_Base):
    """清理前发现的、服务端没有的一份内容（§4.17）。"""

    #: ``code`` 用 ``scan[].path`` 的口径；``deploy`` 是相对下发根的路径
    path: str = Field(max_length=1024)
    sha256: str = Field(pattern=SHA256_PATTERN)
    size: int = Field(default=0, ge=0)
    #: code = 选手目录里的代码；deploy = 下发过、之后被改过的文件
    kind: Literal["code", "deploy"]


class CleanupReport(_Base):
    """一个清理作业（§4.17）的结果。只在服务端派过清理作业之后才会上报。"""

    id: int
    #: done = 已删；blocked = 有服务端没有的内容，**一个文件都没删**；failed = 没查成或没删完
    state: Literal["done", "blocked", "failed"]
    removed_files: int = Field(default=0, ge=0)
    removed_bytes: int = Field(default=0, ge=0)
    unsaved: List[CleanupUnsaved] = Field(default_factory=list, max_length=200)
    #: 总数，可能比 ``unsaved`` 列出来的多
    unsaved_total: int = Field(default=0, ge=0)
    reason: str = Field(default="", max_length=300)


class ActionReport(_Base):
    """一个桌面动作（§7.12）的结果。只在服务端派过动作之后才会上报。"""

    id: int
    ok: bool
    #: 打开了什么，或者没打开的原因
    detail: str = Field(default="", max_length=300)


class TickStats(_Base):
    disk_free: Optional[int] = Field(default=None, ge=0)
    last_error: Optional[str] = Field(default=None, max_length=1024)
    queue: int = Field(default=0, ge=0)
    #: 本机上**当前不存在**的扫描根（绝对路径，最多 5 条，由 Agent 每轮上报）。
    #:
    #: 存在的理由是"选手目录还没建"这类问题在服务端完全看不见：扫描根不存在时
    #: Agent 扫出来是零个文件，而那与"选手还没开始写"长得一模一样。教师需要的是
    #: "这台机器的目录还没建"，而不是等考完才发现一份代码都没收到。
    #:
    #: 缺省空列表：老版本 Agent 不报这个字段，而"没报"与"没有缺失"在这里正好是
    #: 同一个结论（没有已知的缺失）。
    scan_missing: List[str] = Field(default_factory=list)
    #: 还在磁盘上、但超过大小上限没收的文件（上报路径）。只用来挡住"没扫到 = 被删了"的
    #: 误判：台账保留上一版。有才报；老版本 Agent 不报，那时照旧按消失处理。
    scan_oversize: List[str] = Field(default_factory=list, max_length=1000)


class ScanIdentity(_Base):
    """这一轮的扫描根是按哪个身份展开的（Agent 的 ``{player_no}`` / ``{contest_slug}``）。"""

    player_no: str = Field(default="", max_length=64)
    contest_slug: str = Field(default="", max_length=128)


class TickRequest(_Base):
    #: 协议版本（见 ``syncoj_server.protocol``）。缺省 0 = 没有这个字段的旧 Agent
    protocol_version: int = Field(default=0, ge=0, le=10000)
    agent_version: Optional[str] = Field(default=None, max_length=32)
    machine_id: str = Field(min_length=1, max_length=128)
    #: 主机名。每次 tick 都报 —— 待配对的机器要靠它在列表里被认出来，
    #: 而"改名"这件事在考场上是会发生的（教师按座位重命名机器）
    hostname: Optional[str] = Field(default=None, max_length=128)
    ts: int = Field(ge=0)
    scan_root: Optional[str] = Field(default=None, max_length=512)
    #: 上限是兜底的形状约束（请求体大小另有闸门）：服务端的 max_files_per_scan
    #: 默认 5000，超出部分本来就会被截断；这里挡的是"几十万条先被逐条校验一遍"。
    scan: List[ScanEntry] = Field(default_factory=list, max_length=50000)
    #: 本次扫描是否完整覆盖了扫描根目录。
    #: 若 Agent 中途遇到 PermissionError 等错误导致扫描不完整，必须置 False，
    #: 服务端会因此**跳过删除判定** —— 否则会把"没扫到"误判成"被删了"。
    #:
    #: **必填**：它曾经缺省为 True —— 漏写这个字段的报文被当成"完整扫描"，
    #: 恰好是会误删的那一边。报文必须自己说清楚。
    scan_complete: bool
    #: 下发作业**按目标**（``target_id``）回报。曾经按 ``asset_id``：同一资产发到
    #: 同一个人的两个目录时，一条回执把两个目标一起标完成（另一个其实没落地）。
    #:
    #: * ``deploy_progress``：本机分片里已有多少字节（管理端的进度条）；
    #: * ``deploy_done``：已落地，连同落地内容的 sha256 —— 服务端只认与资产当前
    #:   内容一致的回执；
    #: * ``deploy_failed``：本轮没下成及原因 —— 连续失败若干次服务端判 FAILED，
    #:   教师在管理端看得见、点得了重试。
    #:
    #: 刻意由 Agent 显式上报"完成"，而不是服务端从"没有进度了"去推断 ——
    #: "分片不见了"既可能是下完了，也可能是被清理了。
    deploy_progress: List[DeployProgress] = Field(default_factory=list, max_length=1000)
    deploy_done: List[DeployDone] = Field(default_factory=list, max_length=1000)
    deploy_failed: List[DeployFailed] = Field(default_factory=list, max_length=1000)
    #: 恢复代码的回执（§4.11）。Agent 只在有回执时才带这个字段：不认识它的旧服务端
    #: 会把多出来的字段判成 422，而旧服务端也不会派恢复作业。
    restore_report: List[RestoreReport] = Field(default_factory=list, max_length=1000)
    #: 考后清理的回执（§4.17）。同样只在有回执时才带
    cleanup_report: List[CleanupReport] = Field(default_factory=list, max_length=100)
    #: 桌面动作的回执（§7.12）。同样只在有回执时才带
    action_report: List[ActionReport] = Field(default_factory=list, max_length=100)
    #: 这台机器上**有没有可用的发布公钥**（``/etc/algogauge/release-key.pub.json``，
    #: 也就是升级信任锚）。
    #:
    #: 它只上报"在不在"，不含任何密钥内容：服务端要在下发卸载授权之前知道
    #: "那台机器到底验不验得了签名"，而在没有公钥的机器上发授权是白费 ——
    #: 它一定会拒收，教师看到的却是"操作成功"。
    #:
    #: 缺省 ``False`` 是有意的：老版本 Agent 不报这个字段，而"没报"与"没有"
    #: 在这里该得到同一个结论（当作验不了），不能乐观地假定它有。
    release_public_key: bool = False
    #: 这一轮的扫描根按哪个身份展开。与服务端此刻解析出的身份不同 = 机器刚被
    #: 改派 / 换了场次，这份扫描是**上一个人**的目录：服务端拒收本轮对账（不把
    #: 它记进新身份的台账、不要求上传），响应里带上新身份，Agent 重算扫描根。
    #: 缺省（老 Agent、测试夹具）按"一致"处理。
    scanned_for: Optional[ScanIdentity] = None
    stats: TickStats = Field(default_factory=TickStats)


class DeployJob(_Base):
    #: 回执与进度都按它报（不是 asset_id —— 同一资产可以有多个目标）
    target_id: int
    asset_id: int
    url: str
    sha256: str
    size: int
    dest: str
    #: 曾经还有一个 ``offset``（服务端回填的续传位置）。续传位置以 Agent 本地分片
    #: 为准，服务端那份没人用；更糟的是"本地分片满长"时服务端据它**跳过派发**，
    #: 而 Agent 只在收到作业时才会完成最后的落盘 —— 任务永远卡在进行中。
    mode: str = "overwrite"


class RestoreFile(_Base):
    """要写回本机的一个代码文件（§4.11）。内容从 ``/api/v1/agent/code/{sha256}`` 取。"""

    #: 上报口径的相对路径（与 ``scan[].path`` 相同，可能带扫描根前缀）
    path: str
    sha256: str
    size: int
    #: 允许替换的本机旧版本；``null`` = 只在本机没有这个文件时写
    replaces: Optional[str] = None


class CleanupDeployed(_Base):
    dest: str
    sha256: str


class CleanupJob(_Base):
    """考后清理一名选手留在这台机器上的文件（§4.17）。只派给此刻没有场次的机器。

    机器先核对再删：``extensions`` 范围内的代码，内容不在 ``saved`` 里就整台不动、如实报回。
    """

    id: int
    #: 展开扫描目录用。机器此刻没有身份，得由作业自己带上
    player_no: str
    contest_slug: str
    extensions: List[str]
    #: 可以放心删的内容：服务端存着的，加上教师同意丢弃的
    saved: List[str] = Field(default_factory=list)
    deployed: List[CleanupDeployed] = Field(default_factory=list)


class MachineActionJob(_Base):
    """在选手的桌面里做一件事（§7.12）。

    这里**没有**命令、路径、参数或网址，也不该加：考生页地址由机器按自己连着的服务端拼，
    程序只能是那台机器系统应用菜单里已有的一项。
    """

    id: int
    kind: Literal["open_player", "launch_app"]
    #: ``launch_app``：应用菜单里的 id（机器在诊断包的 ``apps`` 里报的）
    app: Optional[str] = None
    #: ``open_player``：服务端的公开端口；空 = 用机器连服务端的那个地址
    player_port: Optional[int] = None


class UpgradeInfo(_Base):
    version: str
    url: str
    sha256: str
    signature: str
    size: int = 0
    notes: Optional[str] = None
    #: 曾经还带三条安装策略（bootstrap_key_policy / config_policy / upgrade_mode）。
    #: Agent 从来不读它们 —— 升级时生效的是包内 ``install_policy.json``（与装机
    #: 台账同出 ``services/install_policy.build_install_policy``）。删掉，免得有人
    #: 以为改了这里就改了机器上的行为。


class TickResponse(_Base):
    server_time: int
    next_tick_seconds: int
    need_upload: List[str] = Field(default_factory=list)
    deploy_jobs: List[DeployJob] = Field(default_factory=list)
    #: 换机后要写回本机的代码（§4.11）。旧 Agent 忽略
    code_restore: List[RestoreFile] = Field(default_factory=list)
    #: 考后清理（§4.17）。旧 Agent 忽略
    cleanup_jobs: List[CleanupJob] = Field(default_factory=list)
    #: 在选手桌面里打开考生页 / 启动程序（§7.12）。旧 Agent 忽略
    machine_actions: List[MachineActionJob] = Field(default_factory=list)
    upgrade: Optional[UpgradeInfo] = None
    #: 教师请求过卸载、且这台机器报过有发布公钥时，这里是一次性卸载授权令牌；
    #: 其余时候是 ``null``。Agent 拿它去验签，验过才执行删除。
    #:
    #: 同一枚令牌会在多轮心跳里原样重发（机器可能一次没收到、也可能写盘失败），
    #: 而教师**再点一次**必然换一枚新的。它没有单独的有效状态位：令牌存在本身
    #: 就等于"教师点过"，过期后服务端自然不再下发。
    uninstall_token: Optional[str] = None
    #: 教师点过「要一份诊断」且这台机器这一轮把它取走了：``true`` 只出现**一次**，
    #: 服务端在返回它的同时就把标记清掉（见 ``services/tick.py`` 的
    #: ``_take_diagnostics_request``）。机器没收到就让教师再点一次 —— 不重发。
    diagnostics_request: bool = False
    config: Dict[str, Any]

    #: 这台机器是否已经绑定到名单条目（人）。未配对时为 False
    claimed: bool = True
    #: 未配对时的六位配对码。Agent 要把它显示给人看（桌面文件 + 日志）。
    #: **只在绑定时用一次** —— 配对之后按 machine_uuid 认机器，不再需要它
    pair_code: Optional[str] = None
    #: 是否已经解析出可用的场次与选手（见 ``EnrollResponse`` 的三态说明）
    bound: bool = False
    #: 没解析出场次时的人话原因
    reason: Optional[str] = None
    #: 解析出来的身份，Agent 拿到就存进凭据，之后才能扫代码
    player_no: Optional[str] = None
    contest_slug: Optional[str] = None
    #: 服务端实例 ID（``<data_root>/server-id``，跨重启不变）。Agent 记住它，之后
    #: 局域网发现 / 主动通告只切到同一个 ID 的服务端（§7.3）。老 Agent 忽略
    server_uuid: Optional[str] = None


class UploadResult(_Base):
    path: str
    sha256: str
    revision: int
    stored: bool


class DiagnosticsUploadOut(_Base):
    """Agent 诊断包上报成功的回执（``POST /api/v1/agent/diagnostics``）。

    ``received_at`` 是服务端收到它的时刻（ISO-8601，UTC）；``bytes`` 是
    **解压后 JSON 文本**的字节数 —— 与库里那一列、以及管理端读回来的
    ``bytes`` 是同一个数（不是压缩后的大小）。
    """

    received_at: str
    bytes: int = 0


class AgentEvent(_Base):
    level: str = Field(default="info", max_length=16)
    category: str = Field(max_length=32)
    message: str = Field(max_length=2000)
    meta: Optional[Dict[str, Any]] = None


class WhoAmIOut(_Base):
    """挑战应答（§11）：用发布私钥签 ``syncoj-announce-v1\n<nonce>\n<url>``（v2 见下）。

    ``url`` 是**服务端自己认定的**对外地址（§7.3 的三条来源），不是请求里的 Host：
    机器切换到的是签名里的这个地址。
    """

    url: str
    nonce: str
    key_id: str = ""
    sig: str
    #: 请求带 ``v=2`` 且服务端有实例 ID 时才有：此时签名对象是
    #: ``syncoj-announce-v2\n<nonce>\n<url>\n<server_uuid>``
    server_uuid: Optional[str] = None


class AnnounceStatusOut(_Base):
    """服务端主动通告的现状（管理端「召集机器」用）。"""

    enabled: bool
    port: int
    boot_id: str
    #: 最近一次成功通告的时间（UTC ISO）与地址；还没喊过是 None
    last_sent_at: Optional[str] = None
    last_url: Optional[str] = None
    #: 喊不出去的原因（没有私钥、不知道自己的地址……）；正常时 None
    last_error: Optional[str] = None


class SimpleAck(_Base):
    ok: bool = True
    detail: Optional[str] = None


class ConfirmIn(_Base):
    """批量清空的确认体。

    "清空"删的是一**批**对象，没有单个名字可以打，所以确认内容是**范围的名字**：
    场次范围内的清空用场次 ``slug``、名单范围内用名单 ``name``；
    范围本身是"全部"的（审计日志、待配对机器）用固定字面量 ``all``。

    为什么要走请求体而不是 query：清空是破坏性动作，把确认值放在 JSON 体里，
    浏览器、curl、前端都更不容易在一个 copy-paste 里把它丢掉。
    """

    confirm: str = Field(min_length=1, max_length=200)


class FileClearIn(ConfirmIn):
    """清代码台账（硬删，见 ``docs/reference/api-conventions.md`` §5.3）。

    ``purge=False``（默认）只删扫描对账标成"已消失"的行（``deleted_at`` 非空）。
    ``purge=True`` 连还在的行一起删 —— 机器还在报的文件下一轮会重新收上来，
    所以只在"归档完毕准备清场"或"这些记录本来就是误传"时才该用。
    """

    purge: bool = False


#: 全局范围清空时要求输入的确认字面量。前端把这句话原样显示给教师：
#: "这次删的不是某一个对象，整个范围都要清掉，请输入 all 确认"。
GLOBAL_CONFIRM = "all"


class PlayerClearIn(ConfirmIn):
    """清空一个场次的选手名单。

    ``keep_with_submissions`` 默认 **True**：已经有代码或成绩的选手留着 ——
    误删代码是不可逆的，所以"连提交一起清"必须是显式选择，不能是默认。
    """

    keep_with_submissions: bool = True


class JudgeRunClearIn(ConfirmIn):
    """清空成绩记录。

    ``player_id`` 把范围缩小到一个人；``keep_manual`` 默认 True，
    因为手工录入的分数是全场最贵的数据，不该被"重扫一遍"顺手清掉。
    """

    player_id: Optional[int] = None
    keep_manual: bool = True


# --------------------------------------------------------------------------- #
# 管理后台
# --------------------------------------------------------------------------- #


class LoginRequest(_Base):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class LoginKeyOut(_Base):
    """加密登录用的服务端临时公钥（§6.3）。"""

    key_id: str
    public: str


class SealedRequest(_Base):
    """加密后的请求体。明文的形状见 ``SealedLogin`` / ``PasswordChange``。"""

    key_id: str = Field(min_length=1, max_length=32)
    public: str = Field(min_length=1, max_length=512)
    sealed: str = Field(min_length=1, max_length=8192)


class SealedLogin(_Base):
    """``/login/sealed`` 解密后的内容：三种凭据给一种。"""

    username: Optional[str] = Field(default=None, max_length=64)
    password: Optional[str] = Field(default=None, max_length=256)
    #: 记住这台设备：浏览器自己生成的凭据，之后凭它登录
    remember_token: Optional[str] = Field(default=None, min_length=43, max_length=128)
    device_token: Optional[str] = Field(default=None, min_length=1, max_length=128)
    ticket: Optional[str] = Field(default=None, min_length=1, max_length=128)


class PasswordChange(_Base):
    """``/password`` 解密后的内容。"""

    new_password: str = Field(min_length=8, max_length=256)
    current_password: Optional[str] = Field(default=None, max_length=256)
    sign_out_others: bool = True


class DeviceOut(_Base):
    id: int
    label: str
    last_ip: Optional[str] = None
    last_used_at: str
    expires_at: str
    #: 就是正在用的这一台
    current: bool


class LoginResponse(_Base):
    token: str
    username: str
    expires_at: str


class AdminInfo(_Base):
    username: str
    is_active: bool
    #: 改密码要不要先输当前密码（从服务端电脑上登录进来的不用）
    needs_current_password: bool = True


class ContestCreate(_Base):
    name: str = Field(min_length=1, max_length=200)
    slug: Optional[str] = Field(default=None, max_length=64)
    status: str = Field(default="draft", max_length=16)
    note: Optional[str] = None
    #: 考试时间窗，ISO-8601 字符串。**留空 = 不限制**（这是默认，练习场与
    #: 还没定时间的场次都不该被时间门禁挡住）。只填一个也合法：只填
    #: ``starts_at`` 就只管开考，只填 ``ends_at`` 就只管结束。
    #: 服务端会拒绝 ``starts_at > ends_at`` 那种永远不可能成立的窗口。
    starts_at: Optional[str] = Field(default=None, max_length=32)
    ends_at: Optional[str] = Field(default=None, max_length=32)
    #: 默认名单。只作为"一键应用"的预设，不参与鉴权也不影响已有选手
    default_roster_id: Optional[int] = None


class ContestOut(_Base):
    id: int
    slug: str
    name: str
    status: str
    player_count: int = 0
    online_count: int = 0
    created_at: str
    default_roster_id: Optional[int] = None
    default_roster_name: Optional[str] = None
    #: 备注。**必须回显** —— ``PATCH`` 收下它却读不回来的话，界面上就是
    #: "改完保存再打开又变回空的"，而教师会以为是自己没保存成功
    note: Optional[str] = None
    #: 考试时间窗（ISO-8601，带 ``Z``）。**必须回显**，理由同上：教师填完两个
    #: 时间点再打开对话框，看到的必须是刚才填的那两个值，而不是空。
    #: ``null`` = 这一端不限制。
    starts_at: Optional[str] = None
    ends_at: Optional[str] = None
    #: 单独延时的人数，与全场最晚的结束时间（没人延时就等于 ``ends_at``）
    extended_count: int = 0
    last_ends_at: Optional[str] = None
    #: 自带评测的自动入队（§12.9）：``off`` / ``on_change`` / ``smart``（§12.12）；去抖秒数
    auto_judge: str = "off"
    auto_judge_delay: int = 60
    #: 智能模式的阈值（§12.12；没设过的回显默认值）
    smart_stable_seconds: int = 180
    smart_idle_seconds: int = 600
    smart_near_end_seconds: int = 900
    smart_cooldown_seconds: int = 300
    smart_queue_factor: int = 20
    #: 是否设了考生页密码。密码本身**只写不读**（库里也只有哈希）。
    has_player_password: bool = False


class ContestCloneIn(_Base):
    """复制场次（§4.12）。时间不沿用原场次：不传就是不限制。"""

    name: str = Field(min_length=1, max_length=200)
    #: 不传则取 ``<原标识>-copy``，被占用时往后编号
    slug: Optional[str] = Field(default=None, max_length=64)
    starts_at: Optional[str] = Field(default=None, max_length=32)
    ends_at: Optional[str] = Field(default=None, max_length=32)
    #: 连同选手表一起复制（默认名单总是沿用）
    copy_players: bool = True


class ContestUpdate(_Base):
    """场次的可改字段。全部可选 —— 只改传了的。

    时间窗这里的"传了 ``null``"和"没传"是两件事，靠 pydantic 的
    ``model_fields_set`` 区分（见 ``api/admin_contests.py``）：前者是"清掉这个限制"，
    后者是"这次别动它"。只按 ``is not None`` 判断的话，教师永远清不掉一个
    填错的时间，而界面上看起来是保存成功了。
    """

    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    status: Optional[str] = Field(default=None, max_length=16)
    note: Optional[str] = None
    starts_at: Optional[str] = Field(default=None, max_length=32)
    ends_at: Optional[str] = Field(default=None, max_length=32)
    default_roster_id: Optional[int] = None
    #: 显式置空用的开关。``None`` 字段没法区分"没传"和"传了 null"，
    #: 所以要多一个布尔 —— 否则教师永远清不掉已经选错的名单。
    clear_default_roster: bool = False
    #: 考生页密码。给了就**替换**（存 scrypt 哈希）；不给 = 不动。
    #: 设了它，考生能在考生页用「准考证号 + 这个密码」看到自己的清单并下载文件。
    player_password: Optional[str] = Field(default=None, min_length=4, max_length=128)
    #: 清除考生页密码（关掉那条登录路径，已签出的令牌随之失效）。
    #: 与 ``player_password`` 同时给时以清除为准。
    clear_player_password: bool = False


# --------------------------------------------------------------------------- #
# 名单库
# --------------------------------------------------------------------------- #


class RosterEntryIn(_Base):
    """名单条目。

    ``player_no`` 的长度上限刻意给得**很宽**（512），真正的 64 字上限由业务层
    逐条判定。原因：pydantic 的校验是**全有或全无** —— 一条超长会让整个请求
    422，教师粘的 100 行名单全部白填，而界面上只会弹一句
    "String should have at most 64 characters"。

    批量接口的逐条错误必须由业务层报，那里才能做到"跳过这一条，其余照常入库"。
    这里留的宽上限只用来挡住明显荒谬的输入（比如 10MB 的字符串）。
    """

    player_no: str = Field(max_length=512)
    name: Optional[str] = Field(default=None, max_length=512)
    seat: Optional[str] = Field(default=None, max_length=512)
    group_name: Optional[str] = Field(default=None, max_length=512)


class RosterEntryOut(_Base):
    id: int
    roster_id: int
    player_no: str
    name: Optional[str] = None
    seat: Optional[str] = None
    group_name: Optional[str] = None


class RosterCreate(_Base):
    name: str = Field(min_length=1, max_length=200)
    note: Optional[str] = None


class RosterOut(_Base):
    id: int
    name: str
    note: Optional[str] = None
    created_at: str
    entry_count: int = 0


class RosterDetailOut(RosterOut):
    entries: List["RosterEntryOut"] = Field(default_factory=list)


class RosterImportOut(_Base):
    """名单导入结果。

    和题目导入一样**逐条容错**：某一行不合法只跳过那一行并在 ``errors``
    里说明，不让整批失败。一份名单几十上百行，因为一个空格全部白填
    是没人能接受的。
    """

    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: List[str] = Field(default_factory=list)
    entries: List[RosterEntryOut] = Field(default_factory=list)


class ApplyRosterIn(_Base):
    """把名单应用到场次。

    ``prune`` 默认 **False**，而且**永远不动已经有代码或成绩的选手** ——
    名单调整是常事，把参赛者的提交一起删掉是不可逆的事故。
    """

    roster_id: Optional[int] = None
    prune: bool = False


class ApplyRosterOut(_Base):
    roster_id: Optional[int] = None
    roster_name: Optional[str] = None
    created: int = 0
    updated: int = 0
    kept: int = 0
    pruned: int = 0
    #: 因为"已经有提交/成绩"而被保留下来的选手编号
    protected: List[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# 机器配对（统一密钥注册）
# --------------------------------------------------------------------------- #


class AdminHealthOut(_Base):
    """管理端探活：概览卡片直接要用的几个数。"""

    ok: bool
    agents_total: int
    agents_online: int
    data_root: str
    #: 数据目录所在磁盘（以及不在同一块盘上的备份目录）；读不出来的不列
    disks: List["DiskOut"] = Field(default_factory=list)


class DiskOut(_Base):
    #: ``数据目录`` / ``备份目录``
    label: str
    free_bytes: int
    total_bytes: int
    level: Literal["ok", "warning", "critical"]


class PendingMachineOut(_Base):
    """一台注册上来、还没配对到人的机器。"""

    id: int
    machine_id: str
    hostname: Optional[str] = None
    os_info: Optional[str] = None
    agent_version: Optional[str] = None
    machine_uuid: Optional[str] = None
    machine_fingerprint: Optional[str] = None
    created_at: str
    last_seen_at: Optional[str] = None
    #: 距上次心跳多少秒 —— 教师靠它判断"这台机器还在不在"
    seconds_since_seen: Optional[float] = None
    #: 配对码还剩多少秒过期。**不返回码本身**：库里只有哈希，
    #: 明文只在注册那一刻发给过机器，服务端自己也不该留
    pair_code_expires_in: Optional[int] = None
    #: 同一硬件指纹上还有几台机器。>1 说明疑似克隆镜像，界面要报警
    fingerprint_peers: int = 0


class BindMachineIn(_Base):
    """把一台机器配对到名单里的某个人。

    这是"永久配对"：绑的是**人**（名单条目），不是某场比赛的选手。
    所以同一个学生换一场比赛不用重新配 —— 只要新场次应用了那份名单。

    ``pair_code`` 可以省略（教师从列表里按主机名直接点选时），
    但只要给了就必须对得上：主机名可能是重复的，而配对码是唯一能证明
    "我确实站在那台机器前面"的东西。
    """

    roster_entry_id: int
    pair_code: Optional[str] = Field(default=None, max_length=32)


class BindByCodeIn(_Base):
    """用配对码配对：机器上显示什么，教师就输什么。"""

    pair_code: str = Field(min_length=1, max_length=32)
    roster_entry_id: int


class RebindAgentIn(_Base):
    """把一台机器改派给名单里的另一个人。"""

    roster_entry_id: int


class BindResultOut(_Base):
    """配对成功的结果。

    回显"绑到了谁、在哪份名单里"，是因为配对是**永久**动作：
    教师按下的这一刻决定了这台机器以后是谁的。给一句明确的回执，
    比让他在列表里自己找那台机器现在归属谁要可靠得多。
    """

    agent_id: int
    roster_entry_id: int
    player_no: str
    roster_name: str = ""
    detail: str = ""
    #: 其他名单里与这个人**同名**的条目（智能匹配，§4.6）：界面一键「同时绑定」
    suggestions: List["BindingSuggestionOut"] = Field(default_factory=list)


class BindingSuggestionOut(_Base):
    """一条同名建议：把 ``agent_id`` 也绑到 ``roster_name`` 里的这个人。"""

    agent_id: int
    roster_id: int
    roster_name: str = ""
    roster_entry_id: int
    player_no: str
    name: Optional[str] = None
    seat: Optional[str] = None
    #: 依据：机器在哪份名单里绑着的谁（"名单 · 考号 姓名"）
    source: str = ""


class BoundMachineOut(_Base):
    """已配对的机器（至少绑了一份名单）。"""

    id: int
    machine_id: str
    hostname: Optional[str] = None
    agent_version: Optional[str] = None
    contest_id: Optional[int] = None
    last_seen_at: Optional[str] = None
    bindings: List[AgentBindingOut] = Field(default_factory=list)


class MachineLastActionOut(_Base):
    """这台机器最近一次桌面动作。"""

    kind: Literal["open_player", "launch_app"]
    app_name: Optional[str] = None
    #: pending = 等机器；expired = 到时间还没有结果
    state: Literal["pending", "done", "failed", "expired"]
    detail: Optional[str] = None
    created_at: str


class MachineActionRowOut(_Base):
    """「远程操作」页的一台机器。"""

    agent_id: int
    machine_id: str
    hostname: Optional[str] = None
    agent_version: Optional[str] = None
    online: bool = False
    last_seen_at: Optional[str] = None
    #: 绑着的人；此刻在某一场里时取那一场的
    player_no: Optional[str] = None
    player_name: Optional[str] = None
    seat: Optional[str] = None
    #: 正在进行的场次；空 = 没有在考
    running_contest: Optional[str] = None
    last_action: Optional[MachineLastActionOut] = None
    #: 最近一次收到调试信息的时间
    diagnostics_at: Optional[str] = None
    #: 点过「取调试信息」，还没到下一次心跳
    diagnostics_pending: bool = False


class MachineAppOut(_Base):
    """考试机应用菜单里的一个程序，以及哪些机器上有。"""

    id: str
    name: str
    agent_ids: List[int] = Field(default_factory=list)


class MachineActionIn(_Base):
    kind: Literal["open_player", "launch_app", "diagnostics"]
    agent_ids: List[int] = Field(min_length=1, max_length=1000)
    #: ``launch_app`` 必填
    app_id: Optional[str] = Field(default=None, min_length=1, max_length=200)
    #: 其中有机器正在比赛时必须为真：窗口会弹到选手正在用的屏幕上
    during_contest: bool = False


class RosterMatchPairOut(_Base):
    """「按姓名匹配机器」预览里的一对。"""

    agent_id: int
    hostname: Optional[str] = None
    machine_id: str = ""
    roster_entry_id: int
    player_no: str
    name: Optional[str] = None
    #: 依据：机器在哪份名单里绑着的谁
    source: str = ""


class RosterMatchSkipOut(_Base):
    """没有配成对的人及原因。"""

    roster_entry_id: int
    player_no: str
    name: Optional[str] = None
    reason: str


class RosterMatchPreviewOut(_Base):
    roster_id: int
    roster_name: str
    pairs: List[RosterMatchPairOut] = Field(default_factory=list)
    conflicts: List[RosterMatchSkipOut] = Field(default_factory=list)
    skipped: List[RosterMatchSkipOut] = Field(default_factory=list)


class RosterMatchPairIn(_Base):
    agent_id: int
    roster_entry_id: int


class RosterMatchApplyIn(_Base):
    """教师在预览里确认过的那些对。逐对重新校验，失败的列进 ``failed``。"""

    pairs: List[RosterMatchPairIn] = Field(default_factory=list, max_length=5000)


class RosterMatchApplyOut(_Base):
    bound: int = 0
    failed: List[RosterMatchSkipOut] = Field(default_factory=list)


class SetAgentContestIn(_Base):
    """给一台机器显式指定场次。

    默认是**动态解析**：找一个"进行中、且名单含此人"的场次。
    只有在一个考点同时跑多场比赛、同一个人两边都在时才需要指定 ——
    那种情况下服务端会明确说"需要指定场次"，而不是自己挑一个。
    """

    contest_id: Optional[int] = None


class CloneAlertOut(_Base):
    """克隆镜像告警：多台机器共用同一个硬件指纹。

    **严重程度取决于有没有人已经被绑上去。** 一份镜像装遍整间机房时撞指纹是必然
    的、也是正常的 —— 那时一台机器都还没配对，没有任何人的身份可以被冒领，界面
    上就不该说"可能混进了别人的凭据"。真正要警告的是"某个指纹上已经挂着一个具体
    的人了"：快照还原那条"按指纹认回原机器"的路径会认错机器，而错的那一头就是
    某个学生的成绩。
    """

    fingerprint: str
    machine_count: int
    #: 这个指纹上已经配对给人的机器数。0 = 还没有任何身份可被冒领
    bound_count: int = 0
    hostnames: List[str] = Field(default_factory=list)


class BootstrapKeyOut(_Base):
    id: int
    label: Optional[str] = None
    note: Optional[str] = None
    created_at: str
    expires_at: Optional[str] = None
    revoked_at: Optional[str] = None
    last_used_at: Optional[str] = None
    use_count: int = 0


class BootstrapKeyIssueIn(_Base):
    label: Optional[str] = Field(default=None, max_length=200)
    note: Optional[str] = Field(default=None, max_length=500)
    expires_days: Optional[int] = Field(default=None, ge=1, le=3650)


class BootstrapKeyIssuedOut(BootstrapKeyOut):
    """签发结果。``key`` 明文**只在这一刻出现**，之后库里只有哈希。"""

    key: str


#: 与 ``services/access_tokens.py`` 的 ``PERMISSIONS`` 一一对应
AccessTokenPermission = Literal[
    "import", "read_results", "read_submissions", "read_contests", "manage_contests", "manage_problems",
    "export_problems", "read_rosters", "manage_players", "manage_files", "run_judge", "edit_scores",
    "publish_scores", "read_machines", "manage_machines", "manage_judges", "delete_data", "read_logs",
    "read_system", "manage_system",
]


class AccessTokenIn(_Base):
    """签发对外访问令牌（docs/reference/integration-api.md）。"""

    name: str = Field(min_length=1, max_length=64)
    #: 限定的场次 id；``null`` = 全部场次。必填：范围要签发的人明说，漏传不能变成"全部"
    contest_ids: Optional[List[int]] = Field(min_length=1, max_length=200)
    #: 有效天数；``null`` = 不过期。同样必填
    expires_days: Optional[int] = Field(ge=1, le=3650)
    #: 每一项能做什么见对外接口文档第 2 节。不传 = 只能导入（加这个字段之前的行为）
    permissions: List[AccessTokenPermission] = Field(default_factory=lambda: ["import"], min_length=1, max_length=64)


class AccessTokenOut(_Base):
    id: int
    name: str
    status: Literal["active", "expired", "revoked"]
    #: 限定的场次 id；``null`` = 全部；空列表 = 限定的场次都已删除
    contest_ids: Optional[List[int]] = None
    permissions: List[AccessTokenPermission]
    created_by: str
    created_at: str
    expires_at: Optional[str] = None
    revoked_at: Optional[str] = None
    last_used_at: Optional[str] = None
    last_used_ip: Optional[str] = None
    use_count: int = 0


class AccessTokenSelfOut(_Base):
    """令牌查自己：能做什么、能碰哪几场、什么时候到期。"""

    name: str
    permissions: List[AccessTokenPermission]
    #: 同 :class:`AccessTokenOut`
    contest_ids: Optional[List[int]] = None
    expires_at: Optional[str] = None


class AccessTokenIssuedOut(AccessTokenOut):
    """签发结果。``token`` 明文**只在这一刻出现**，之后库里只有哈希。"""

    token: str


class PlayerUpsert(_Base):
    player_no: str = Field(min_length=1, max_length=64)
    name: Optional[str] = Field(default=None, max_length=64)
    seat: Optional[str] = Field(default=None, max_length=32)
    group_name: Optional[str] = Field(default=None, max_length=64)


class PlayerImportOut(_Base):
    """批量导入选手的结果。

    这是**动作结果**，不是集合读取 —— 所以它**不用列表信封**（见
    ``docs/reference/api-conventions.md`` §2：信封只属于 GET 集合）。
    返回 ``players`` 是因为调用方（导入界面）要拿到新建行的 id 才能
    接着做"给这几个人应用名单""批量配对"之类的动作。
    """

    created: int = 0
    updated: int = 0
    players: List[PlayerOut] = Field(default_factory=list)


class CodeRestoreIn(_Base):
    #: 连选手目录里已经消失（删除 / 改名）的文件也恢复
    include_deleted: bool = False


class CodeRestoreOut(_Base):
    """最近一次恢复代码的进展（§4.11）。"""

    #: pending | done | failed
    status: str
    #: auto（换机自动）| manual
    trigger: str
    total: int
    restored: int = 0
    #: 机器上已有不同内容、保留没动的
    kept: int = 0
    failed: int = 0
    error: Optional[str] = None


class PlayerOut(_Base):
    id: int
    contest_id: int
    player_no: str
    name: Optional[str] = None
    seat: Optional[str] = None
    group_name: Optional[str] = None
    has_agent: bool = False
    online: bool = False
    file_count: int = 0
    last_tick_at: Optional[str] = None
    #: 最近一次恢复代码；没恢复过为 null
    code_restore: Optional[CodeRestoreOut] = None
    #: 单独延时的分钟数，加在场次结束时间上；0 = 不延时
    extra_minutes: int = 0


class PlayerExtensionIn(_Base):
    """设置一名选手的单独延时。是**总数**而不是增量：重复提交不会越加越多。"""

    #: 0 = 取消延时
    extra_minutes: int = Field(ge=0, le=24 * 60)


# --------------------------------------------------------------------------- #
# 题目
# --------------------------------------------------------------------------- #


class ProblemUpsert(_Base):
    """登记一道题。

    ``ident`` 会同时成为目录名、代码文件名与成绩矩阵的列名，
    所以要按路径段的规则校验（服务端会做）。

    ``file_patterns`` 是用于把回收的代码归到这道题的 glob 模式。
    留空表示用服务端的默认模式（出厂值 ``{ident}/{ident}.cpp``：只认"题目目录下
    与题目同名的那个源文件"。要连整个题目目录一起收，显式写 ``{ident}/**``）。
    """

    ident: str = Field(min_length=1, max_length=64)
    title: Optional[str] = Field(default=None, max_length=200)
    order_index: int = Field(default=0, ge=0, le=9999)
    note: Optional[str] = Field(default=None, max_length=2000)
    file_patterns: List[str] = Field(default_factory=list)


class TestdataWarningOut(_Base):
    code: str
    message: str = ""


class ProblemTestdataOut(_Base):
    """题目的数据包（§12）：上传时校验出的摘要。"""

    name: str
    size: int
    sha256: str
    cases: int
    subtasks: int = 0
    has_checker: bool = False
    total_score: int = 0
    #: config.json 写的题型；没写为空（§12.13）
    declared_type: Optional[str] = None
    #: 按文件名猜的题型（有 interactor.cpp → interactive，有 grader.cpp → grader），只作提示
    detected_type: Optional[str] = None
    #: 有 checker 时：testlib / lemon / exitcode，与 points 口径 ratio / percent / auto
    checker_protocol: Optional[str] = None
    checker_points: Optional[str] = None
    has_interactor: bool = False
    #: 函数交互题：grader 的附带文件名
    grader_files: List[str] = Field(default_factory=list)
    #: 提交答案题：答案文件个数与扩展名
    answer_count: int = 0
    answer_exts: List[str] = Field(default_factory=list)
    #: 上传时的提醒（``unknown_config_key`` / ``testlib_overridden`` / ``detected_type``）
    warnings: List[TestdataWarningOut] = Field(default_factory=list)


class ProblemStdOut(_Base):
    """题目的标程（§12.18）。只在管理端出现。"""

    name: str
    size: int
    sha256: str


class TimeFactors(_Base):
    """Python / Java / Kotlin 的时限是题目时限的几倍（§12.21）。"""

    python: float = Field(default=2.0, ge=1, le=10)
    java: float = Field(default=2.0, ge=1, le=10)
    kotlin: float = Field(default=2.0, ge=1, le=10)


class ProblemOut(_Base):
    id: int
    contest_id: int
    ident: str
    title: Optional[str] = None
    order_index: int = 0
    note: Optional[str] = None
    #: 实际生效的模式（服务端把默认值补上，前端不用自己推）
    file_patterns: List[str] = Field(default_factory=list)
    #: external = 外部评测器写 judge_result/；builtin = 自带评测（§12）
    judge_mode: str = "external"
    #: 空 = 用默认值（1000 ms / 256 MB）
    time_limit_ms: Optional[int] = None
    memory_limit_mb: Optional[int] = None
    io_mode: str = "stdio"
    #: 文件 IO 的输入/输出文件名；空 = <ident>.in / <ident>.out
    input_file: Optional[str] = None
    output_file: Optional[str] = None
    compile_flags: Optional[str] = None
    testdata: Optional[ProblemTestdataOut] = None
    #: 题型（§12.13）
    problem_type: Literal["traditional", "grader", "answer_only", "interactive"] = "traditional"
    #: 默认比较器的空白处理（§12.5）
    compare_mode: Literal["strict", "trailing_spaces", "trailing_newlines", "both"] = "both"
    #: 栈空间限制；空 = 不单独限制（只受内存限制）
    stack_limit_mb: Optional[int] = None
    #: 各语言的时限倍数（服务端把默认值补上）；C / C++ 固定 1 倍（§12.21）
    time_factors: TimeFactors = Field(default_factory=TimeFactors)
    #: 用时超过时限不到百分之几就自动重测，最多 10 次；0 = 不重测（§12.23）
    retest_percent: int = 10
    #: 标程；空 = 没有
    std: Optional[ProblemStdOut] = None


class ProblemCopyItemIn(_Base):
    problem_id: int
    #: 在本场次里的标识；不传 = 沿用原题的
    ident: Optional[str] = Field(default=None, max_length=64)


class ProblemCopyIn(_Base):
    """从其他场次选题（§4.16）。任一道标识冲突就整批不动。"""

    items: List[ProblemCopyItemIn] = Field(min_length=1, max_length=200)


class ProblemCopyOut(_Base):
    problems: List[ProblemOut] = Field(default_factory=list)


class StdVerifyIn(_Base):
    """标程验题。``problem`` 不传 = 全部有标程和数据包的题。"""

    problem: Optional[str] = Field(default=None, max_length=64)


class StdVerifyOut(_Base):
    """一道题的标程验题结果（§12.18）。

    ``state``：``none`` 没有标程 / ``unverified`` 没验过 / ``queued`` / ``running`` / ``passed`` 满分 /
    ``tight`` 满分但最慢的点超过时限一半 / ``failed`` 没得满分 / ``error`` 没评成 /
    ``stale`` 验过之后标程、数据包或评测设置改了。``stale`` 时成绩与用时是改之前那次的。
    """

    problem_id: int
    ident: str
    state: Literal["none", "unverified", "queued", "running", "passed", "tight", "failed", "error", "stale"]
    #: 用它取测试点明细（``judge/tasks/{task_id}``）
    task_id: Optional[int] = None
    has_result: bool = False
    score: Optional[int] = None
    max_score: Optional[int] = None
    outcome: Optional[str] = None
    error: Optional[str] = None
    #: 最慢的点与内存用得最多的点
    max_time_ms: Optional[int] = None
    max_memory_kb: Optional[int] = None
    time_limit_ms: int
    memory_limit_mb: int
    finished_at: Optional[str] = None
    #: 排着队、但没有在线评测机能评：缺的题型或能力（同进度接口的 ``unservable``）
    unservable: Optional[str] = None


class ProblemJudgeIn(_Base):
    """题目的自带评测配置（§12）。``compile_flags`` 只接受白名单里的几类参数（服务端校验）。"""

    judge_mode: Literal["external", "builtin"] = "external"
    time_limit_ms: Optional[int] = Field(default=None, ge=100, le=60000)
    memory_limit_mb: Optional[int] = Field(default=None, ge=16, le=4096)
    #: 栈空间限制；不传或留空 = 不单独限制
    stack_limit_mb: Optional[int] = Field(default=None, ge=4, le=4096)
    #: stdio / file（freopen）/ auto（两者都能评，输出文件优先）
    io_mode: Literal["stdio", "file", "auto"] = "stdio"
    #: 文件 IO 的输入/输出文件名；不传或留空 = <ident>.in / <ident>.out
    input_file: Optional[str] = Field(default=None, max_length=64)
    output_file: Optional[str] = Field(default=None, max_length=64)
    compile_flags: Optional[str] = Field(default=None, max_length=200)
    #: 题型；不传 = 不改（§12.13）。已有数据包时按新题型重新校验，不合格 422 ``testdata_invalid_for_type``
    problem_type: Optional[Literal["traditional", "grader", "answer_only", "interactive"]] = None
    #: 默认比较器的空白处理；不传 = 不改
    compare_mode: Optional[Literal["strict", "trailing_spaces", "trailing_newlines", "both"]] = None
    #: 各语言的时限倍数；不传 = 不改
    time_factors: Optional[TimeFactors] = None
    #: 用时超过时限不到百分之几就自动重测；0 = 不重测；不传 = 不改（§12.23）
    retest_percent: Optional[int] = Field(default=None, ge=0, le=50)


class BuiltinJudgeIn(_Base):
    """排自带评测任务。都不填 = 全场所有用自带评测的题 × 所有选手（评最新版）。

    给了 ``version_id`` = 重测那一个历史版本（§12.9）：选手与题目由版本定，结果只进历史与
    timeline，不覆盖成绩矩阵（教师「采用」才写）；不受"场次还在进行"的限制。
    """

    problem: Optional[str] = Field(default=None, max_length=64)
    player_id: Optional[int] = None
    #: 场次还在进行时也评（评的是考到一半的代码）
    force: bool = False
    #: 指定历史版本（``GET .../judge/versions`` 的 ``id``）
    version_id: Optional[int] = None
    #: 真跑一遍：不复用相同 (数据包, 评测配置, 代码) 的已有结果
    rerun: bool = False


class BuiltinJudgeQueuedOut(_Base):
    queued: int
    problems: List[str] = Field(default_factory=list)


class BuiltinJudgeFailureOut(_Base):
    player_id: int
    player_no: str
    problem: str
    error: str
    #: SF（选代码 / 题目配置失败，重新评测即可）/ SE（评测机连续出错）
    code: Literal["SF", "SE"] = "SF"


class BuiltinJudgeProgressOut(_Base):
    """排队 / 在评是全数；完成 / 失败只数每 (选手, 题目) 最新的那条任务。"""

    total: int = 0
    queued: int = 0
    running: int = 0
    done: int = 0
    failed: int = 0
    #: 排队中、还在去抖（没到 ``not_before``）的自动任务数
    delayed: int = 0
    #: 被取消的（CA，只数每对最新的那条）
    cancelled: int = 0
    #: 在评里按阶段：编译中（CP）/ 评测中（JG）；旧评测机不报阶段，两者都不计
    compiling: int = 0
    judging: int = 0
    #: 失败里：选代码 / 题目配置失败（SF）与评测机连续出错（SE）
    submit_failed: int = 0
    system_error: int = 0
    #: 排队中、但没有在线评测机能评这个题型的任务数（题型 → 条数）
    unservable: Dict[str, int] = Field(default_factory=dict)
    failures: List[BuiltinJudgeFailureOut] = Field(default_factory=list)


class BuiltinJudgeCancelIn(_Base):
    """取消排队中 / 在评的任务（CA）。都不填 = 全场。"""

    problem: Optional[str] = Field(default=None, max_length=64)
    player_id: Optional[int] = None
    task_id: Optional[int] = None


class BuiltinJudgeCancelOut(_Base):
    cancelled: int = 0


class JudgeAutoIn(_Base):
    """场次的自动入队设置（§12.9、§12.12）。智能模式的阈值不传 = 不改。"""

    auto_judge: Literal["off", "on_change", "smart"]
    #: 去抖秒数：同一 (选手, 题目) 在这段时间内连续改动只评最后一版（``on_change`` 用）
    auto_judge_delay: int = Field(default=60, ge=0, le=3600)
    #: 智能：最新版本稳定这么久、且之后改了别的题 → 排（「换题」）
    smart_stable_seconds: Optional[int] = Field(default=None, ge=30, le=3600)
    #: 智能：最新版本稳定这么久 → 排（「空闲」）
    smart_idle_seconds: Optional[int] = Field(default=None, ge=60, le=7200)
    #: 智能：距结束时间不超过这么久时，未评的最新版本各排一次（「将结束」）；0 = 不用
    smart_near_end_seconds: Optional[int] = Field(default=None, ge=0, le=7200)
    #: 智能：同一 (选手, 题目) 两次「换题」/「空闲」排任务的最短间隔
    smart_cooldown_seconds: Optional[int] = Field(default=None, ge=0, le=3600)
    #: 智能：排队任务数超过「在线评测机并发总数 × 它」时只接受将结束 / 掉线 / 已结束
    smart_queue_factor: Optional[int] = Field(default=None, ge=1, le=1000)


class JudgeAutoOut(_Base):
    auto_judge: str
    auto_judge_delay: int
    smart_stable_seconds: int
    smart_idle_seconds: int
    smart_near_end_seconds: int
    smart_cooldown_seconds: int
    smart_queue_factor: int


class JudgeTaskOut(_Base):
    """一个评测任务（任务即历史，§12.9）。"""

    id: int
    player_id: int
    player_no: str
    problem: str
    #: queued / running / done / failed / cancelled
    status: str
    #: auto / smart / manual / rejudge；标程验题 verify（只出现在单个任务的明细里）
    trigger: str
    #: 在评时的阶段：compiling / judging（旧评测机不报）
    phase: Optional[str] = None
    #: 智能模式的信号（§12.12）：moved_on / long_stable / near_end / offline / contest_end；其余为 null
    reason: Optional[str] = None
    #: 领任务的优先级，大的先领
    priority: int = 0
    requested_by: Optional[str] = None
    source_version_id: Optional[int] = None
    source_path: Optional[str] = None
    source_sha256: Optional[str] = None
    score: Optional[int] = None
    max_score: Optional[int] = None
    #: 评测状态（AC / WA …），没交为 ``missing``
    outcome: Optional[str] = None
    error: Optional[str] = None
    #: 结果抄自哪个任务（没占评测机）
    reused_from: Optional[int] = None
    rerun: bool = False
    #: 结果写进过 result.json（自动写入或被采用）
    applied: bool = False
    #: 成绩矩阵当前这一格就是这个任务的结果
    in_matrix: bool = False
    has_result: bool = False
    created_at: str
    finished_at: Optional[str] = None
    #: 去抖：这个时刻之前不发给评测机
    not_before: Optional[str] = None
    #: 结果里疑似违规 / 风险的条数（§12.11；分级见 ``precheck.level_of``）
    warning_count: int = 0
    risk_count: int = 0


class JudgeTaskDetailOut(JudgeTaskOut):
    """任务连同结果里的测试点明细（形状同 ``JudgeRunDetailOut`` 的明细部分）。"""

    #: 标程验题（``trigger = verify``）没有选手
    player_id: Optional[int] = None

    judge: Optional[str] = None
    language: Optional[str] = None
    isolated: Optional[bool] = None
    compile_message: str = ""
    judged_at: Optional[str] = None
    cases: List[JudgeCaseOut] = Field(default_factory=list)
    subtasks: List[JudgeSubtaskOut] = Field(default_factory=list)
    precheck_warnings: List[JudgePrecheckFindingOut] = Field(default_factory=list)
    risk_events: List[JudgeRiskEventOut] = Field(default_factory=list)
    truncated: bool = False
    problem_type: Optional[str] = None


class JudgeSourceOut(_Base):
    """评测任务评的那份代码（按任务记下的 sha256 从内容存储取，§12.11）。"""

    task_id: int
    path: Optional[str] = None
    sha256: str
    size: int
    #: 全文。按 UTF-8、GB18030 的顺序解码，都不是时接口回 422 ``encoding_unknown``
    content: str


class JudgeServiceIn(_Base):
    """「评测服务」开关：关 = 所有评测机都领不到新任务（手上的照常评完，排队的留着）。"""

    enabled: bool


class JudgeServiceOut(_Base):
    enabled: bool = True
    #: 全部场次排队中的任务数（含还在去抖的）
    queued: int = 0
    #: 其中还在去抖、没到点的
    delayed: int = 0
    running: int = 0


class VersionJudgeOut(_Base):
    """一个版本最近一次评测的摘要。"""

    task_id: int
    status: str
    trigger: str
    #: 智能模式的信号（§12.12），其余触发方式为 null
    reason: Optional[str] = None
    score: Optional[int] = None
    max_score: Optional[int] = None
    outcome: Optional[str] = None
    reused: bool = False
    applied: bool = False
    finished_at: Optional[str] = None


class SourceVersionOut(_Base):
    """代码的一个历史版本（§12.9），连同它的评测结果。"""

    id: int
    player_id: int
    rel_path: str
    sha256: str
    size: int = 0
    received_at: str
    #: 按**当前**题目模式归到的题；归不到为 null
    problem: Optional[str] = None
    #: 这一版就是台账里的当前版本
    current: bool = False
    #: 评过这一版的任务数
    tasks: int = 0
    judge: Optional[VersionJudgeOut] = None
    #: 成绩矩阵当前这一格用的是这一版的结果
    in_matrix: bool = False
    #: 教师手工补交的（§4.14）
    manual: bool = False


class DiffChangeOut(_Base):
    """一处改动：旧版从 ``base_start`` 起的 ``base_count`` 行，换成新版从 ``target_start`` 起的
    ``target_count`` 行。起始从 0 数；某一边行数为 0 就是纯新增 / 纯删除。"""

    base_start: int
    base_count: int
    target_start: int
    target_count: int


class VersionDiffOut(_Base):
    """同一名选手两版代码的逐行对比（§12.17）。"""

    base_lines: List[str]
    target_lines: List[str]
    changes: List[DiffChangeOut]
    added: int = 0
    removed: int = 0
    #: 两版逐字节相同。为假而 ``changes`` 为空 = 只差换行符
    identical: bool = False


class JudgeWorkerIn(_Base):
    name: str = Field(min_length=1, max_length=64)


class JudgeWorkerPatchIn(_Base):
    """改名 / 暂停与恢复。不给的字段不动。"""

    name: Optional[str] = Field(default=None, min_length=1, max_length=64)
    enabled: Optional[bool] = None
    #: 并发数（§12.10）：随 poll 下发，评测机评完手上的任务后以新的 ``--slots`` 重启。
    #: 后端不是 isolate 的只能是 1；旧评测机（不认下发的并发数）409
    slots: Optional[int] = Field(default=None, ge=1, le=64)


class JudgeWorkerTaskOut(_Base):
    """评测机手上正在评的一个任务。"""

    id: int
    contest_id: int
    player_no: str
    problem: str


#: 评测机环境里的组件（§12.22），与 ``judging/toolchain.py`` 的 ``COMPONENTS`` 一致
EnvironmentComponent = Literal["gxx", "python", "java", "kotlin"]
EnvironmentAction = Literal["install", "update", "remove"]


class JudgeComponentState(_Base):
    """一个已装的组件。"""

    version: str = Field(default="", max_length=32)
    #: 由「环境管理」装的才能更新、卸载；系统里原有的只显示
    managed: bool = False
    updatable: bool = False


class JudgeEnvironment(_Base):
    """评测机的环境现状（§12.22）：``components`` 里没有的就是没装。"""

    components: Dict[EnvironmentComponent, JudgeComponentState] = Field(default_factory=dict)
    #: ``running`` = 正在安装 / 更新 / 卸载；``failed`` = 上一次没做成，原因在 ``message``
    setup: Literal["idle", "running", "done", "failed"] = "idle"
    message: str = Field(default="", max_length=300)


class JudgeEnvironmentIn(_Base):
    """管理端：对一台评测机的环境做一次操作。"""

    action: EnvironmentAction
    components: List[EnvironmentComponent] = Field(min_length=1, max_length=8)


class JudgeWorkerOut(_Base):
    id: int
    name: str
    created_at: str
    last_seen_at: Optional[str] = None
    last_seen_ip: Optional[str] = None
    #: 最近联系不超过轮询间隔的 3 倍（§12.10）
    online: bool = False
    #: 暂停 = False：领不到新任务，照常心跳
    enabled: bool = True
    #: ``run`` / ``stop`` / ``restart`` / ``setup``（环境操作）/ ``uninstall``：后几种 = 已下令、等评测机取走；
    #: ``uninstall`` 一直保持到评测机告别（这一行随之删除）
    desired: Literal["run", "stop", "restart", "setup", "uninstall"] = "run"
    #: 服务端拉起的本机评测机
    local: bool = False
    #: 以下为评测机自报；旧评测机不报，全为空
    version: Optional[str] = None
    backend: Optional[str] = None
    isolated: Optional[bool] = None
    hostname: Optional[str] = None
    platform: Optional[str] = None
    slots: Optional[int] = None
    #: 管理端设定的并发数；与 ``slots`` 不同 = 等评测机评完手上的任务后重启生效
    desired_slots: Optional[int] = None
    #: 能收远程停止 / 重启（报过状态的评测机）
    remote_control: bool = False
    #: 能远程改并发数（评测机报了 ``slots`` 能力）
    slots_control: bool = False
    #: 能远程卸载（评测机报了 ``uninstall`` 能力；本机评测机恒为 true）
    uninstall_control: bool = False
    #: 能远程管理环境（评测机报了 ``setup`` 能力）
    setup_control: bool = False
    #: 环境现状；旧评测机不报，为 null
    environment: Optional[JudgeEnvironment] = None
    #: 能评的题型（评测机报的 ``type:*`` 能力；旧评测机只有 traditional）
    types: List[str] = Field(default_factory=lambda: ["traditional"])
    #: C / C++ 之外能评的语言（评测机自检通过的：python / java / kotlin）
    languages: List[str] = Field(default_factory=list)
    running: List[JudgeWorkerTaskOut] = Field(default_factory=list)


class JudgeWorkerCreatedOut(JudgeWorkerOut):
    #: 明文令牌，**只在这一刻返回一次**；库里只存哈希
    token: str
    #: 一行安装命令：Linux（bash + systemd）与 Windows（PowerShell + 计划任务），已嵌入令牌与服务端地址
    linux_command: str
    windows_command: str
    #: 已装好 algogauge-judge 时直接运行的命令（令牌写进文件后）
    manual_command: str


class JudgePollIn(_Base):
    """评测机的一次 poll：自报状态，``want`` = 1 时顺带领一个任务（§12.10）。"""

    version: Optional[str] = Field(default=None, max_length=32)
    backend: Optional[str] = Field(default=None, max_length=16)
    isolated: Optional[bool] = None
    hostname: Optional[str] = Field(default=None, max_length=128)
    platform: Optional[str] = Field(default=None, max_length=32)
    slots: int = Field(default=1, ge=1, le=64)
    poll_seconds: float = Field(default=5.0, ge=0.5, le=3600)
    want: int = Field(default=1, ge=0, le=1)
    #: 本进程的随机标识（每次启动换新）；不带 = 旧评测机，命令按一次性送达
    boot_id: Optional[str] = Field(default=None, max_length=32)
    #: 评测机的能力：``slots`` = 认响应里下发的并发数
    features: Optional[List[str]] = Field(default=None, max_length=32)
    #: 手上还在评的任务 id：服务端据此续租，没报的退回队列。不带 = 旧评测机，租约到期照旧回队列
    running: Optional[List[int]] = Field(default=None, max_length=64)
    #: 环境现状（§12.22）；不带 = 旧评测机
    environment: Optional[JudgeEnvironment] = None


class JudgeGoodbyeIn(_Base):
    """评测机收到 ``uninstall``、评完手上的任务后的告别（§12.10）：服务端删掉这一行。"""

    #: 它接下来怎么清理自己：``systemd`` / ``schtask``（安装脚本装的）、``local``（本机评测机）、
    #: ``manual``（手动运行：只删令牌与缓存，程序文件要到那台机器上手动删）
    kind: Literal["systemd", "schtask", "local", "manual"] = "manual"


class LocalJudgeOut(_Base):
    """本机评测机（服务端以子进程运行的 worker）的状态。"""

    #: 只有 Linux 服务端支持；不支持时 ``reason`` 是一句短标签
    supported: bool
    reason: Optional[str] = None
    running: bool = False
    pid: Optional[int] = None
    backend: Optional[str] = None
    worker_id: Optional[int] = None
    started_at: Optional[str] = None
    #: 上一次退出的退出码（启动失败、被停止）
    exit_code: Optional[int] = None


class JudgeProblemConfigOut(_Base):
    ident: str
    time_limit_ms: int
    memory_limit_mb: int
    io_mode: str
    input_file: Optional[str] = None
    output_file: Optional[str] = None
    compile_flags: Optional[str] = None
    problem_type: str = "traditional"
    compare_mode: str = "both"
    stack_limit_mb: Optional[int] = None
    #: 旧评测机不认，照旧只评一次
    retest_percent: int = 0


class ProblemFileOut(BaseModel):
    """题目的一个题面 / 附件文件（ADR-0021）。"""

    id: int
    kind: Literal["statement", "attachment"]
    #: 在题面 / 附件目录里的相对路径
    path: str
    size: int
    sha256: str


class ProblemFileListOut(BaseModel):
    items: List[ProblemFileOut]
    total: int
    limit: int
    offset: int


class JudgeAnswerRefOut(_Base):
    """提交答案题的一个答案文件（``path`` / ``sha256`` 为空 = 这个点没交）。"""

    case: str
    name: str
    path: Optional[str] = None
    sha256: Optional[str] = None


class JudgeBlobRefOut(_Base):
    sha256: str
    path: Optional[str] = None
    name: Optional[str] = None


class JudgeLeaseOut(_Base):
    """评测机领到的任务。两份内容（代码、数据包）用各自的 sha256 去取。"""

    id: int
    contest_slug: str
    player_no: str
    problem: JudgeProblemConfigOut
    source: JudgeBlobRefOut
    testdata: JudgeBlobRefOut
    attempt: int
    #: 提交答案题的答案文件清单（各用 sha256 去取）；其余题型为空
    sources: List[JudgeAnswerRefOut] = Field(default_factory=list)


class JudgeWhoAmIOut(_Base):
    """评测机找回服务端时的挑战应答（§12.24）：``mac`` 是以令牌哈希为密钥、对
    ``syncoj-judge-whoami-v1\\n<nonce>\\n<url>`` 算的 HMAC-SHA256（十六进制）。"""

    url: str
    nonce: str
    mac: str


class JudgePollOut(_Base):
    """``task`` 为空 = 没领到（没有任务、已暂停或 ``want`` = 0）。``command`` 见 §12.10。"""

    task: Optional[JudgeLeaseOut] = None
    command: Literal["run", "stop", "restart", "setup", "uninstall"] = "run"
    #: ``command`` 为 ``setup`` 时要做的环境操作
    setup: Optional[JudgeEnvironmentIn] = None
    enabled: bool = True
    #: 管理端设定的并发数；与评测机当前的不同时评测机评完手上的任务、以它重启。null = 没设
    slots: Optional[int] = None
    #: 「评测服务」开关：关时不发任务
    service: bool = True


class JudgeResultIn(_Base):
    """评测机交回的结果：``score`` / ``max_score`` / ``status`` 进成绩矩阵，其余原样进 ``raw_json``。"""

    score: int = Field(ge=0, le=1000000)
    max_score: int = Field(ge=0, le=1000000)
    status: str = Field(min_length=1, max_length=16)
    detail: Dict[str, Any] = Field(default_factory=dict)


class JudgeFailIn(_Base):
    message: str = Field(default="", max_length=2000)


class JudgePhaseIn(_Base):
    """评测机报告在评任务的阶段（编译中 / 评测中）。"""

    phase: Literal["compiling", "judging"]


class ProblemImportOut(_Base):
    created: int = 0
    updated: int = 0
    problems: List[ProblemOut] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)


# ---- 题目评测配置导入 / 导出 ----

#: 导入接受的格式；auto = 自动识别
JudgeImportFormat = Literal["auto", "syncoj", "hoj", "lemonlime", "hydro", "qduoj", "fps"]
#: 能导出的格式
JudgeExportFormat = Literal["syncoj", "hoj", "lemonlime", "hydro"]
JudgeImportAction = Literal["create", "update", "skip"]


class NoticeOut(_Base):
    """导入 / 导出的一条警告或错误。``message`` 是给人看的中文。"""

    code: str
    message: str


class JudgeImportItemOut(_Base):
    key: str
    source_name: str
    #: 建议的题目标识（应用时可改）
    ident: str
    title: Optional[str] = None
    exists: bool = False
    existing_problem_id: Optional[int] = None
    #: 默认动作：有错误 → skip；同名题已存在 → update；否则 create
    action: JudgeImportAction = "create"
    judge_mode: str = "builtin"
    time_limit_ms: Optional[int] = None
    memory_limit_mb: Optional[int] = None
    io_mode: str = "stdio"
    input_file: Optional[str] = None
    output_file: Optional[str] = None
    compile_flags: Optional[str] = None
    cases: int = 0
    subtasks: int = 0
    total_score: int = 0
    has_checker: bool = False
    #: 题型与比较方式（§12.13、§12.16）
    problem_type: str = "traditional"
    compare_mode: str = "both"
    stack_limit_mb: Optional[int] = None
    #: 包里带的题面 / 附件文件数；只存档，不下发给选手
    statement_files: int = 0
    attachments: int = 0
    warnings: List[NoticeOut] = Field(default_factory=list)
    errors: List[NoticeOut] = Field(default_factory=list)


class JudgeImportPreviewOut(_Base):
    token: str
    #: 识别出的格式 id
    format: str
    problems: List[JudgeImportItemOut] = Field(default_factory=list)
    #: 整包级提示
    warnings: List[NoticeOut] = Field(default_factory=list)
    #: 本场次已有的题目标识：界面改标识后据此在新建 / 覆盖之间切换
    existing_idents: List[str] = Field(default_factory=list)
    #: 场次此刻是否进行中：是的话覆盖已有题目要带 ``confirm_overwrite``
    contest_in_progress: bool = False


class JudgeImportApplyItem(_Base):
    key: str = Field(min_length=1, max_length=200)
    ident: str = Field(min_length=1, max_length=64)
    action: JudgeImportAction


class JudgeImportApplyIn(_Base):
    token: str = Field(min_length=1, max_length=64)
    items: List[JudgeImportApplyItem] = Field(default_factory=list, max_length=200)
    #: 覆盖已有题目时是否把评测方式改为自带评测（新建的题一律自带评测；原生格式按包里的值）
    set_builtin: bool = True
    #: 场次进行中覆盖已有题目时必须为 true，否则 409 ``contest_in_progress``
    confirm_overwrite: bool = False


class JudgeImportErrorOut(_Base):
    key: str
    message: str


class JudgeImportOut(_Base):
    created: int = 0
    updated: int = 0
    skipped: int = 0
    problems: List[ProblemOut] = Field(default_factory=list)
    errors: List[JudgeImportErrorOut] = Field(default_factory=list)


class JudgeExportItemOut(_Base):
    problem_id: int
    ident: str
    #: 是否写进包里（非原生格式跳过没有数据包的题）
    included: bool
    warnings: List[NoticeOut] = Field(default_factory=list)


class JudgeExportPreviewOut(_Base):
    format: str
    problems: List[JudgeExportItemOut] = Field(default_factory=list)


class ProblemMatchIn(_Base):
    """拿一条相对路径来试算归题结果。

    界面上的「这条路径会算成哪道题」走的是**服务端同一套匹配代码** ——
    前端再实现一遍 glob 迟早会和服务端说不到一块去，而教师没法判断
    是配置错了还是界面显示错了。
    """

    path: str = Field(min_length=1, max_length=1024)


class ProblemMatchOut(_Base):
    path: str
    #: 命中的题目标识；``None`` 表示按当前模式没有任何题目认领这条路径
    problem: Optional[str] = None
    #: 胜出题目的模式**模板**（``{ident}`` / ``{title}`` 原样保留）
    patterns: List[str] = Field(default_factory=list)
    #: 上面那些模式展开后的样子。排错时要看的正是这一步 ——
    #: 教师写的是 ``{title}/**``，实际匹配的是 ``签到题/**``，两个都得看到。
    expanded: List[str] = Field(default_factory=list)


class AgentBindingOut(_Base):
    """机器的一条绑定：名单 · 考号 · 姓名。"""

    roster_id: int
    roster_name: str = ""
    roster_entry_id: int
    player_no: str
    name: Optional[str] = None
    seat: Optional[str] = None


class AgentRuntimeOut(_Base):
    agent_id: int
    player_id: int
    contest_id: int
    contest_slug: str = ""
    player_no: str
    player_name: Optional[str] = None
    machine_id: str
    hostname: Optional[str] = None
    agent_version: Optional[str] = None
    scan_root: Optional[str] = None
    online: bool
    last_tick_at: Optional[str] = None
    seconds_since_tick: Optional[float] = None
    last_seen_ip: Optional[str] = None
    file_count: int = 0
    disk_free: Optional[int] = None
    last_error: Optional[str] = None
    #: 机器时钟比服务端快多少秒（负数是慢）；这次服务端启动后还没心跳过的为空
    clock_offset: Optional[int] = None
    tick_count: int = 0
    #: 这台机器上**当前不存在**的扫描根（最近一次心跳报的，最多 5 条）。
    #:
    #: 页面上只写一句「选手目录还没建：<路径>」—— 它是"机器在跑但目录不在"这个
    #: 事实的唯一线索：那种情况下扫出来是零个文件，与"选手还没开始写"长得一模一样。
    scan_missing: List[str] = Field(default_factory=list)
    #: 最近一次心跳里**被题目预设挡掉**的文件数（0 = 没有被挡掉的）。
    #:
    #: 页面上写一句「有 N 个文件不符合题目预设，已跳过」：没有它，教师看到的是
    #: "这个学生一份代码都没交"，而那与"他把文件存错了地方"长得一模一样。
    scan_skipped: int = Field(default=0, ge=0)
    #: 这台机器在各份名单里的全部绑定（一机可绑多份名单，§4.6）
    bindings: List[AgentBindingOut] = Field(default_factory=list)


class CleanupStartIn(_Base):
    #: 原样输入场次名称
    confirm: str = Field(max_length=200)
    #: 不符合题目预设的代码、改过的下发文件也删，不再逐台确认
    discard_extras: bool = False
    #: 只清理这几台；不给 = 全场。已清理的只有点名才会再清一次
    agent_ids: Optional[List[int]] = Field(default=None, max_length=5000)


class CleanupAllowIn(_Base):
    #: 原样输入考号
    confirm: str = Field(max_length=64)


class CleanupUnsavedOut(_Base):
    path: str
    size: int
    kind: Literal["code", "deploy"]
    #: 不符合任何题目预设、或只是改过的下发文件：本来就不回收
    extra: bool


class CleanupMachineOut(_Base):
    """一台机器上一名选手的清理情况（§4.17）。"""

    #: 清理记录的 id；空 = 还没有记录
    id: Optional[int] = None
    agent_id: int
    machine_id: str
    hostname: Optional[str] = None
    player_id: int
    player_no: str
    player_name: Optional[str] = None
    seat: Optional[str] = None
    online: bool
    last_seen_at: Optional[str] = None
    #: 服务端存着这名选手的几个代码文件
    stored_files: int = 0
    #: 扫描到过、但内容没收上来的代码文件
    missing_files: int = 0
    state: Literal["none", "pending", "blocked", "done", "failed", "cancelled"]
    unsaved: List[CleanupUnsavedOut] = Field(default_factory=list)
    unsaved_total: int = 0
    removed_files: int = 0
    removed_bytes: int = 0
    error: Optional[str] = None
    finished_at: Optional[str] = None


class CleanupOut(_Base):
    contest_id: int
    #: 场次已结束或已归档才能清理
    can_start: bool
    machines: List[CleanupMachineOut] = Field(default_factory=list)


class PreflightMachineOut(_Base):
    """开考前检查里的一台机器。``issues``：offline / unpaired / low_disk / outdated。"""

    agent_id: int
    machine_id: str
    hostname: Optional[str] = None
    #: 以下三项为空 = 未配对
    player_no: Optional[str] = None
    player_name: Optional[str] = None
    seat: Optional[str] = None
    online: bool
    last_seen_at: Optional[str] = None
    agent_version: Optional[str] = None
    #: 空 = 服务端启动后它还没报过
    disk_free: Optional[int] = None
    issues: List[Literal["offline", "unpaired", "low_disk", "outdated"]] = Field(default_factory=list)


class PreflightPlayerOut(_Base):
    id: int
    player_no: str
    name: Optional[str] = None
    seat: Optional[str] = None


class PreflightProblemOut(_Base):
    """自带评测的题缺数据包：``missing`` = 没上传，``lost`` = 登记过但文件不在了。"""

    id: int
    ident: str
    title: Optional[str] = None
    issue: Literal["missing", "lost"]


class PreflightStdOut(_Base):
    """有标程、但没有验题通过的题。"""

    id: int
    ident: str
    title: Optional[str] = None
    #: 同 ``StdVerifyOut.state``，不含 ``none`` 与 ``passed``
    state: Literal["unverified", "queued", "running", "tight", "failed", "error", "stale"]


class PreflightOut(_Base):
    """开考前检查（§4.13）。各列表只含有问题的项；各 ``*_count`` 是台数。"""

    contest_id: int
    checked_at: str
    #: 当前铺开的 Agent 版本；空 = 没有铺开过，不判版本落后
    latest_agent_version: Optional[str] = None
    disk_min_bytes: int
    player_count: int
    #: 配对到本场选手的机器台数
    machine_count: int
    problem_count: int
    offline_count: int
    #: 在线但没配对的机器（全服务端，不分场次）
    unpaired_count: int
    low_disk_count: int
    outdated_count: int
    machines: List[PreflightMachineOut] = Field(default_factory=list)
    players_without_machine: List[PreflightPlayerOut] = Field(default_factory=list)
    problems: List[PreflightProblemOut] = Field(default_factory=list)
    stds: List[PreflightStdOut] = Field(default_factory=list)


class SeatOut(_Base):
    """座位图上的一名选手与他的机器（§4.15）。"""

    player_id: int
    player_no: str
    name: Optional[str] = None
    #: 名单里填的原文
    seat: Optional[str] = None
    #: ``empty`` = 没填，``unreadable`` = 拆不出位置（这两种 ``room`` / ``row`` / ``number`` 无意义），
    #: ``duplicate`` = 与别人同一个座位
    seat_issue: Optional[Literal["empty", "unreadable", "duplicate"]] = None
    room: str = ""
    #: 空 = 座位号只是一个流水号
    row: str = ""
    number: int = 0
    #: 交了几道（含待评测）/ 登记了几道
    submitted: int = 0
    problems: int = 0
    online: bool
    issues: List[
        Literal["no_machine", "offline", "error", "low_disk", "scan_missing", "clock"]
    ] = Field(default_factory=list)
    hostname: Optional[str] = None
    last_seen_at: Optional[str] = None
    last_seen_ip: Optional[str] = None
    last_error: Optional[str] = None
    disk_free: Optional[int] = None
    clock_offset: Optional[int] = None
    scan_missing: List[str] = Field(default_factory=list)


class SeatMapOut(_Base):
    contest_id: int
    checked_at: str
    #: 全场选手，按考号排
    seats: List[SeatOut] = Field(default_factory=list)


class DiagnosticsOut(_Base):
    """一台机器**最新一份**诊断包（管理端 ``GET .../diagnostics``）。

    ``content`` 直接给**解析好的对象**（服务端存的本来就是解压后的 JSON 文本，
    见 ``models.AgentDiagnostic``）。``bytes`` 是那份文本的字节数，
    ``reason`` 是 Agent 自报的原因（``periodic`` / ``error`` / ``manual``，
    可能为 ``null``）。
    """

    received_at: str
    reason: Optional[str] = None
    bytes: int = 0
    content: Dict[str, Any] = Field(default_factory=dict)


class EventOut(_Base):
    id: int
    ts: str
    level: str
    category: str
    player_no: Optional[str] = None
    message: str
    meta: Optional[Dict[str, Any]] = None


class SourceFileOut(_Base):
    id: int
    player_id: int
    player_no: str
    rel_path: str
    sha256: str
    size: int
    revision: int
    content_stored: bool
    first_seen_at: str
    last_seen_at: str
    deleted_at: Optional[str] = None
    #: 归属的题目 ``ident``；``None`` 表示按当前模式没能归类。
    #: 只是**提示**，不影响文件的收发与存储 —— 教师改完模式不需要重收文件。
    problem: Optional[str] = None
    #: 当前这一版是教师手工补交的（§4.14）
    manual: bool = False


class ManualSubmitPreviewIn(_Base):
    player_id: int
    #: 文件名或带目录的相对路径
    names: List[str] = Field(min_length=1, max_length=200)


class ManualSubmitPreviewItem(_Base):
    name: str
    #: 建议放进选手目录的位置
    path: str
    problem: Optional[str] = None
    #: 不能补交的原因
    error: Optional[str] = None
    #: 这个位置已收到的那一版；没收到过为 null
    current_size: Optional[int] = None
    current_received_at: Optional[str] = None


class ManualSubmitPreviewOut(_Base):
    items: List[ManualSubmitPreviewItem]


class ManualSubmitOut(_Base):
    path: str
    sha256: str
    size: int
    revision: int
    problem: Optional[str] = None
    #: 与已收到的当前版本相同，没有新增版本
    unchanged: bool = False
    #: 自动评测已为这道题排上
    judge_queued: bool = False


# --------------------------------------------------------------------------- #
# 文件下发
# --------------------------------------------------------------------------- #


class AssetOut(_Base):
    id: int
    contest_id: int
    sha256: str
    size: int
    filename: str
    kind: str
    created_at: str
    #: 还有几个选手**没下载完**这个资产（下发目标里处于 pending/ready 的数量）。
    #: 界面靠它说清"改名/删除会对谁生效"：已经落地的文件不受影响，
    #: 没落地的会按新名字落地 —— 不说的话教师只能靠猜。
    pending_targets: int = 0
    #: 能不能在线上直接改正文。**由服务端算**（扩展名白名单 + 体积上限），
    #: 前端不许按扩展名自己判断：两处规则必然分叉，而分叉的那一天表现是
    #: "界面上给了他编辑按钮，点下去服务端说不行"（或者反过来，能改的没入口）。
    #:
    #: 列表页要逐行算这个字段，所以它**只看元数据、不打开 blob** —— 一屏资产
    #: 逐个读盘去验编码，会把一次列表请求变成几十次磁盘读。真正的编码/大小
    #: 校验在 ``GET|PUT .../text`` 里做（见 ``api/admin_assets.py``）。
    editable: bool = False


class AssetRenameIn(_Base):
    """只改显示名。内容是按 sha256 存的，改名不触碰到内容。"""

    filename: str = Field(min_length=1, max_length=255)


class AssetTextIn(_Base):
    """**直接写一个纯文本资产**（`须知.txt` / `README.md` …）。

    为什么要有这个入口，而不是"先在自己机器上造个文件再上传"：教师想说的那句话
    本来就是在浏览器里打的，为了发它去造一个文件是纯粹的仪式。

    ``content`` 的 200000 字上限（约 200 KB）**刻意远小于** ``max_asset_size``：
    这个入口服务的是"随手写一段话"，真有大文件该走上传（那份能到 2 GB 且流式）。
    上限放在 schema 上，超了就是 422 + 一句人话，不用自己写检查。
    """

    filename: str = Field(min_length=1, max_length=255, description="文件名，如 须知.txt")
    content: str = Field(max_length=200_000, description="文本内容（UTF-8；换行统一成 LF）")
    kind: str = Field(default="testdata", max_length=32)


class AssetTextOut(_Base):
    """一个可在线编辑的纯文本资产的正文。

    回显 ``filename`` 是因为对话框要用它写标题（"编辑 须知.txt"）——
    调用方手上可能只有一个 asset id。
    """

    filename: str
    content: str


class AssetTextEditIn(_Base):
    """在线改正文。**只有内容**，文件名不在这个入口里。

    改名是"换标签"（内容按 sha256 存，改名不碰内容），改正文是"换内容"；
    合成一个入口的话，"到底改的是哪一个"就没法从回执里说清 —— 而这两件事
    对已经落到机器上的文件、对未完成的下发目标，后果完全不同。

    ``content`` 的 200000 字上限与「新建文本文件」那条**逐字一致**：同一个
    对话框写出来的东西，不该因为走新建还是走编辑而撞上两条不同的规则。
    """

    content: str = Field(max_length=200_000, description="文本内容（UTF-8；换行统一成 LF）")


class AssetTextSavedOut(_Base):
    """在线改正文的回执。

    ``asset`` 是**改后**的那一份（sha256 / size 都变了），界面拿它刷新行。
    ``requeued`` 是被重新排队（``done`` → ``pending``）的机器台数 ——
    已经落地的文件不会自己变成新的，只有重排之后机器才会在下一轮 tick
    拿到新字节；这个数字是教师确认"改动已经推进下去"的唯一依据。
    """

    asset: AssetOut
    requeued: int = 0


class AssetZipPasswordOut(_Base):
    """一个 zip 资产的加密状态（只读探测）。

    ``encrypted`` 由服务端读 zip 的标志位算出来（不解压、不解密任何成员）。
    ``filename`` 回显是因为对话框要用它写标题与密码文件的正文。
    """

    encrypted: bool
    filename: str


class AssetZipPasswordIn(_Base):
    """给 zip 打密码 / 改密码。

    * ``password``：新密码。不给就让服务端生成一个（``generate=true``）。
    * ``generate``：让服务端用 ``secrets`` 生成一个不含易混字符的随机密码。
    * ``old_password``：**已经在加密状态时必填**。资产是按内容寻址的（``sha256``
      决定内容），服务端手上只有加密后的字节，没有旧密码就读不出来、也就改不了。
      密码**不会被服务端单独保存**：它只活在 ``password.txt`` 这份文本资产里
      （见 ``api/admin_assets.py`` 的 ``set_asset_zip_password``）。
    """

    password: Optional[str] = Field(default=None, max_length=128)
    generate: bool = False
    old_password: Optional[str] = Field(default=None, max_length=128)


class AssetZipPasswordSavedOut(_Base):
    """打密码 / 改密码的回执。

    * ``asset``：重新打包后的 zip（同一个 asset id，``sha256``/``size`` 变了）。
    * ``password``：这次生效的密码（生成的或教师给的）—— 界面要立刻显示给教师
      抄下来。这是它**唯一**一次被回显：之后想再查只能去读 ``password.txt``。
    * ``password_asset``：同步写好的 ``password.txt`` 文本资产。下发它仍然是
      教师自己的动作（没有"考试开始时自动下发"那套机制），这里只是把入口指出来。
    * ``requeued``：**zip 这一个资产**被重排的机器台数（``done`` → ``pending``）。
      ``password.txt`` 自己如果已经发出去过，也会被重排（同一套"改内容"语义），
      但不计入这个数字 —— 界面那句"包已重新排队给 N 台机器"说的是包。
    * ``packaged``：这次是**把它打包成 zip**（原资产不是 zip）还是**给已有的 zip
      改密码**。只有前者会把 ``asset.filename`` 换成 ``<原基名>.zip``，界面要靠
      这个字段说清回执里的"打包"与"改密码"是两件事。
    """

    asset: AssetOut
    password: str
    password_asset: AssetOut
    requeued: int = 0
    packaged: bool = False


class DeployCreate(_Base):
    """创建下发任务。

    ``target_kind`` 取 ``all`` / ``player`` / ``group``：
    - ``all``    全量下发，忽略 ``player_ids``
    - ``player`` 只发给 ``player_ids`` 列出的选手
    - ``group``  发给 ``group_name`` 等于 ``target_group`` 的选手
    """

    asset_id: int
    target_kind: str = Field(default="all", max_length=16)
    player_ids: List[int] = Field(default_factory=list)
    target_group: Optional[str] = Field(default=None, max_length=64)
    dest_dir: str = Field(default="", max_length=512)
    mode: str = Field(default="overwrite", max_length=16)


class DeployScheduleCreate(DeployCreate):
    """定时下发（§5.8）。"""

    #: ``start`` = 开考后 ``offset_minutes`` 分钟，跟着场次的开考时间走；``at`` = 固定在 ``release_at``
    anchor: Literal["start", "at"]
    offset_minutes: int = Field(default=0, ge=0, le=1440)
    release_at: Optional[str] = Field(default=None, max_length=32)
    #: 固定时间早于开考时必须原样输入场次标识，否则 ``409 release_before_start``
    confirm_before_start: Optional[str] = Field(default=None, max_length=200)


class DeployScheduleOut(_Base):
    id: int
    contest_id: int
    asset_id: int
    filename: str
    size: int
    target_kind: str
    #: 给人看的目标：全员 / 分组「…」/ 指定 N 人
    target_desc: str
    dest_dir: str
    mode: str
    anchor: str
    offset_minutes: int
    #: **实际**会发出的时刻：场次推迟开考时跟着往后推；场次没有开考时间可依据时为空
    release_at: Optional[str] = None
    #: 教师确认过早于开考发
    before_start: bool = False
    #: 到点了却没发的原因；没到点或没有阻碍时为空
    hold_reason: Optional[str] = None
    created_at: str


class DeployTargetOut(_Base):
    player_id: int
    player_no: str
    status: str
    bytes_done: int = 0
    retry_count: int = 0
    last_error: Optional[str] = None


class DeployTaskOut(_Base):
    id: int
    contest_id: int
    asset_id: int
    filename: str
    size: int
    sha256: str
    target_kind: str
    dest_dir: str
    mode: str
    #: pending / done / failed / cancelled。读时从目标聚合，库里不存
    status: str
    created_at: str
    total: int = 0
    done: int = 0
    failed: int = 0
    #: 还在下发的（pending + ready）
    pending: int = 0
    #: 被取消时还没下完的。不计入 ``pending``：它们不会再被派发
    cancelled: int = 0
    targets: List[DeployTargetOut] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# 评测成绩
# --------------------------------------------------------------------------- #


class ScoreCellOut(_Base):
    problem: str
    score: Optional[int] = None
    max_score: Optional[int] = None
    status: Optional[str] = None
    #: ok / unparsed / manual / missing（从未收到结果）
    parse_status: str = "missing"
    #: 这一格对应的题目**有没有收到过代码**。
    #:
    #: ``parse_status="missing"`` 时才有区分意义：收了代码但没出成绩 = 评测还没跑完，
    #: 界面该显示"已交未评测"；压根没收 = "未交"。这两件事对教师的含义完全不同。
    submitted: bool = False
    detail: Optional[str] = None
    updated_at: Optional[str] = None
    #: 对应的评测记录；``parse_status="missing"`` 时为 None
    run_id: Optional[int] = None
    #: 结果文件带测试点明细（``GET .../judge/runs/{run_id}``）
    has_cases: bool = False
    #: 这一格结果里疑似违规 / 风险的条数（§12.11）
    warning_count: int = 0
    risk_count: int = 0


class ScoreRowOut(_Base):
    player_id: int
    player_no: str
    player_name: Optional[str] = None
    total: int = 0
    cells: List[ScoreCellOut] = Field(default_factory=list)


class ProblemColumnOut(_Base):
    """成绩矩阵的一列。

    ``declared=False`` 表示这个题目**只在评测结果里出现过，没在题目清单里登记**。
    仍然显示出来，避免因为漏登记而丢掉真实成绩；界面上应当标注提醒教师去补登记。
    """

    ident: str
    title: Optional[str] = None
    declared: bool = True


class ScoreMatrixOut(_Base):
    contest_id: int
    columns: List[ProblemColumnOut] = Field(default_factory=list)
    rows: List[ScoreRowOut] = Field(default_factory=list)
    #: 尚未解析出成绩的单元格数 —— 界面应当把它显示成待办而不是"0 分"
    unparsed: int = 0
    complete: bool = True


class ScoreSummaryOut(_Base):
    """一组分数的概要。``count`` = 有分数的人数；一个都没有时其余全是 None。"""

    count: int = 0
    mean: Optional[float] = None
    median: Optional[float] = None
    highest: Optional[int] = None
    lowest: Optional[int] = None
    stdev: Optional[float] = None


class ProblemStatsOut(ScoreSummaryOut):
    ident: str
    title: Optional[str] = None
    declared: bool = True
    full_score: Optional[int] = None
    #: 每段人数，与 ``ScoreStatsOut.bucket_labels`` 一一对应
    buckets: List[int] = Field(default_factory=list)
    #: 没有分数的三种情况，都不进均值
    pending: int = 0
    unparsed: int = 0
    missing: int = 0


class GroupProblemMeanOut(_Base):
    ident: str
    mean: Optional[float] = None


class GroupStatsOut(ScoreSummaryOut):
    """一个分组的总分概要。``name`` 为空串 = 没填分组的选手。"""

    name: str
    players: int = 0
    problems: List[GroupProblemMeanOut] = Field(default_factory=list)


class RankingRowOut(_Base):
    player_id: int
    player_no: str
    player_name: Optional[str] = None
    group: str = ""
    #: 一题都没有分数时 ``total`` / ``rank`` / ``group_rank`` 都是 None，不当成 0 分
    total: Optional[int] = None
    rank: Optional[int] = None
    group_rank: Optional[int] = None
    scored: int = 0
    pending: int = 0
    unparsed: int = 0
    missing: int = 0


class ScoreStatsOut(_Base):
    """成绩统计与排名（§13.1）。"""

    contest_id: int
    #: 得分率分段的名字
    bucket_labels: List[str] = Field(default_factory=list)
    players: int = 0
    #: 各题满分之和；有题目还不知道满分时为 None，此时总分不分段
    full_score: Optional[int] = None
    #: 还有题没出分（待评测 / 未解析）的人数：他们的总分还会变
    incomplete: int = 0
    total: ScoreSummaryOut
    total_buckets: List[int] = Field(default_factory=list)
    problems: List[ProblemStatsOut] = Field(default_factory=list)
    #: 全部分组，不受 ``group`` 参数影响
    groups: List[GroupStatsOut] = Field(default_factory=list)
    ranking: List[RankingRowOut] = Field(default_factory=list)


class ScorePublicationOut(_Base):
    """成绩有没有公布给考生（§13.3）。"""

    contest_id: int
    #: 公布时刻；没公布为 None
    published_at: Optional[str] = None
    #: 全场都考完了（含延时的选手）。没考完不能公布
    over: bool = False
    #: 没设考生页密码的场次，考完之后考生登录不进来
    has_player_password: bool = False
    #: 考生页设置里关了整页、登录或「我的成绩」：公布了考生也查不到
    player_page_hidden: bool = False
    players: int = 0
    #: 至少有一题出了分的人数
    scored: int = 0
    #: 还有题没出分（待评测 / 未解析）的人数
    incomplete: int = 0


class RosterScoreContestOut(_Base):
    """跨场次汇总里的一场。"""

    id: int
    slug: str
    name: str
    starts_at: Optional[str] = None
    full_score: Optional[int] = None
    #: 名单里在这一场有成绩的人数
    scored: int = 0
    #: 名单里在这一场还有题没出分的人数
    incomplete: int = 0
    #: 考号对得上、姓名对不上的人数：他们的成绩没有计入
    name_mismatch: int = 0
    #: 这一场里不在名单上的选手数
    outside: int = 0


class RosterScoreCellOut(_Base):
    contest_id: int
    #: scored / unscored（参加了、一题都没出分）/ absent（不在这一场）/ name_mismatch
    state: str
    total: Optional[int] = None
    #: 名单内名次
    rank: Optional[int] = None
    #: 比上一次有名次的那场进了几名；负数是退步，第一次有名次时为 None
    change: Optional[int] = None
    incomplete: bool = False
    #: ``name_mismatch`` 时那一场里的姓名
    other_name: Optional[str] = None


class RosterScoreRowOut(_Base):
    entry_id: int
    player_no: str
    player_name: Optional[str] = None
    group: str = ""
    #: 一场成绩都没有时 ``total`` / ``rank`` 都是 None，不当成 0 分
    total: Optional[int] = None
    rank: Optional[int] = None
    #: 有成绩的场数
    scored: int = 0
    #: 与 ``RosterScoresOut.contests`` 一一对应
    cells: List[RosterScoreCellOut] = Field(default_factory=list)


class RosterScoresOut(_Base):
    """跨场次成绩汇总（§13.4）。场次按开考时间从早到晚。"""

    roster_id: int
    roster_name: str
    contests: List[RosterScoreContestOut] = Field(default_factory=list)
    rows: List[RosterScoreRowOut] = Field(default_factory=list)


class SimilarityIn(_Base):
    #: 有场次正在进行时也比（会占用服务器 CPU，优先级最低）
    force: bool = False


class SimilarityProblemOut(_Base):
    ident: str
    title: Optional[str] = None
    #: 参加比对的代码份数
    compared: int = 0
    #: 达到列出下限的对数；多于 ``listed`` 时只留了最高的那些
    found: int = 0
    listed: int = 0


class SimilaritySkippedOut(_Base):
    """有代码但没参加比对的。"""

    player_no: str
    problem: str
    #: ambiguous（多份源文件分不出哪份）/ too_large / too_short / unreadable
    reason: str


class SimilarityOut(_Base):
    """代码相似度比对的进度与概况（§13.2）。重新比对期间仍给出上一次的结果。"""

    #: idle / running / done / failed
    state: str = "idle"
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    error: Optional[str] = None
    problems: List[SimilarityProblemOut] = Field(default_factory=list)
    skipped: List[SimilaritySkippedOut] = Field(default_factory=list)


class SimilarityPlayerOut(_Base):
    player_id: int
    player_no: str
    player_name: Optional[str] = None
    seat: Optional[str] = None
    group: str = ""


class SimilarityPairOut(_Base):
    """两份相似的代码。只是数字，不代表任何结论。"""

    id: int
    problem: str
    #: 百分数
    similarity: int
    #: 两份文件逐字节相同
    identical: bool = False
    left: SimilarityPlayerOut
    right: SimilarityPlayerOut
    #: 各自的代码里有百分之几能在对方那里找到
    left_covered: int = 0
    right_covered: int = 0


class SimilarityFileOut(_Base):
    path: str
    content: str
    #: 相同片段所在的行号，从 1 开始
    lines: List[int] = Field(default_factory=list)


class SimilarityPairDetailOut(_Base):
    pair: SimilarityPairOut
    left_file: SimilarityFileOut
    right_file: SimilarityFileOut


class PlayerProgressOut(_Base):
    """一位选手的交题进度（概览页巡场用）。

    只数**清单里登记过的题目**，口径与成绩矩阵一致：有评测记录算"已出成绩"，
    没有记录但收到了这道题的代码算"待评测"，两样都没有算"未交"。
    概览页每 5 秒刷一次，只要这几个数，不该为此拉整张成绩矩阵。
    """

    player_id: int
    player_no: str
    #: 有评测记录（含未解析、手工录入）的题数
    submitted: int = 0
    #: 交了代码、还没有评测记录的题数
    pending: int = 0
    #: 既没有代码也没有评测记录的题数
    missing: int = 0
    #: 清单里登记的题目数
    total: int = 0


class ManualScoreIn(_Base):
    """教师手工录入 / 修正成绩。

    未解析的文件靠它兜底 —— 我们无法覆盖所有评测器格式，但绝不能因此让教师
    只能干瞪眼。
    """

    player_id: int
    problem: str = Field(min_length=1, max_length=64)
    score: Optional[int] = Field(default=None, ge=0)
    max_score: Optional[int] = Field(default=None, ge=0)
    status: Optional[str] = Field(default=None, max_length=32)


class JudgeRunOut(_Base):
    id: int
    player_id: int
    player_no: str
    problem: str
    score: Optional[int] = None
    max_score: Optional[int] = None
    status: Optional[str] = None
    parse_status: str
    detail: Optional[str] = None
    source_path: Optional[str] = None
    updated_at: str
    has_cases: bool = False
    #: 结果里疑似违规 / 风险的条数（§12.11）
    warning_count: int = 0
    risk_count: int = 0


class JudgeCaseOut(_Base):
    name: str
    status: str
    score: int = 0
    time_ms: Optional[int] = None
    memory_kb: Optional[int] = None
    message: str = ""
    #: 部分正确（PA）时的得分比例与本点分值
    ratio: Optional[float] = None
    max_score: Optional[int] = None
    #: 提交答案题：这个点的答案文件名
    file: Optional[str] = None
    #: 交互题：interactor 用的 CPU 时间
    interactor_time_ms: Optional[int] = None
    #: 略微超时而重测的次数与第一次的用时；没重测为空（§12.23）
    retests: Optional[int] = None
    first_time_ms: Optional[int] = None


class JudgeSubtaskOut(_Base):
    index: int
    score: int
    max_score: int
    cases: List[str] = Field(default_factory=list)
    #: 计分方式：取各点得分比例的最低 / 最高 / 平均值
    scoring: Literal["min", "max", "sum"] = "min"
    #: 依赖的子任务序号（从 1 起）
    depends: List[int] = Field(default_factory=list)
    #: 依赖的子任务没有全部得满，所以记 0 分
    blocked: bool = False


class JudgePrecheckFindingOut(_Base):
    """源码预检的一条预警（规则 code 见 ``judging/precheck.py``）。"""

    code: str
    line: int = 0
    message: str = ""
    excerpt: str = ""
    #: ``risk``（拦截类规则）/ ``warning``（疑似违规），服务端按 code 分级
    level: Literal["risk", "warning"] = "warning"


class JudgeRiskEventOut(_Base):
    """一条风险事件（§12.11）：运行选手程序后发现的逃逸 / 篡改痕迹，或源码预检的拦截项。"""

    code: str
    #: 哪个测试点；预检拦截为 null
    case: Optional[str] = None
    #: 源码行号；只有预检拦截才有
    line: int = 0
    message: str = ""
    #: 预检拦截时被拦下的规则 code
    rule: str = ""
    excerpt: str = ""
    level: Literal["risk", "warning"] = "risk"


class JudgeRunDetailOut(JudgeRunOut):
    """一条评测记录连同结果文件里的测试点明细。"""

    judge: Optional[str] = None
    language: Optional[str] = None
    isolated: Optional[bool] = None
    compile_message: str = ""
    judged_at: Optional[str] = None
    source_sha256: Optional[str] = None
    #: 评测时用的选手代码路径（结果文件里的 ``source_path``）
    judged_source: Optional[str] = None
    cases: List[JudgeCaseOut] = Field(default_factory=list)
    subtasks: List[JudgeSubtaskOut] = Field(default_factory=list)
    #: 自带评测的源码预检预警；旧评测机或外部评测器的结果没有
    precheck_warnings: List[JudgePrecheckFindingOut] = Field(default_factory=list)
    #: 风险事件（§12.11）；旧评测机或外部评测器的结果没有
    risk_events: List[JudgeRiskEventOut] = Field(default_factory=list)
    truncated: bool = False
    #: 自带评测写的结果：出自哪个评测任务（§12.9）
    task_id: Optional[int] = None
    #: 题型（§12.13）；传统题与外部评测器的结果为空
    problem_type: Optional[str] = None


class ScoreImportColumn(_Base):
    index: int
    header: str
    #: 对得上本场次考号（或姓名）的格数；大于 0 才能当考号列
    matched: int = 0
    #: 读得出分数的格数
    readable: int = 0
    #: 读不出分数的格数与几个例子（空格子不算）
    unreadable: int = 0
    unreadable_samples: List[str] = Field(default_factory=list)
    samples: List[str] = Field(default_factory=list)
    highest: Optional[int] = None
    #: 表里写明的满分；没写为 null
    max_score: Optional[int] = None
    #: 列名正好是这道题；对不上为 null，由教师选
    problem: Optional[str] = None


class ScoreImportProblem(_Base):
    ident: str
    title: Optional[str] = None
    #: 自带评测的题不能导入
    builtin: bool = False
    #: 已有成绩的条数（会被覆盖），与其中手工录入的（不会）
    existing: int = 0
    manual: int = 0


class ScoreImportPreviewOut(_Base):
    format: str
    key_column: int
    #: no = 按考号对人，name = 按姓名
    key_kind: Literal["no", "name"]
    #: 对上的选手数 / 本场次选手数
    matched: int
    players: int
    unmatched: List[str] = Field(default_factory=list)
    duplicated: List[str] = Field(default_factory=list)
    columns: List[ScoreImportColumn] = Field(default_factory=list)
    problems: List[ScoreImportProblem] = Field(default_factory=list)


class ScoreImportMapping(_Base):
    column: int = Field(ge=0)
    problem: str = Field(min_length=1, max_length=64)
    #: 这道题的满分；格子里写了「80/100」的以格子为准
    max_score: int = Field(ge=1, le=10 ** 9)


class ScoreImportUnreadable(_Base):
    player_no: str
    problem: str
    value: str


class ScoreImportOut(_Base):
    imported: int = 0
    #: 空格子：没有成绩，不当作 0 分
    empty: int = 0
    #: 手工录入过、保留原样的
    manual: int = 0
    unreadable: List[ScoreImportUnreadable] = Field(default_factory=list)


class JudgeScanOut(_Base):
    parsed: int = 0
    unparsed: int = 0
    unchanged: int = 0
    skipped: int = 0
    #: 因教师手工录入而被保留（未覆盖）的条目数
    manual: int = 0
    errors: List[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Agent 发布与自更新
# --------------------------------------------------------------------------- #


class ReleaseOut(_Base):
    id: int
    version: str
    channel: str
    sha256: str
    size: int
    notes: Optional[str] = None
    #: 已铺开（会对 Agent 下发）
    rolled_out: bool = False
    yanked: bool = False
    created_at: str
    published_at: Optional[str] = None
    key_id: Optional[str] = None
    #: 构建这个包时**现场签发**的那把统一注册密钥的 id。
    #:
    #: 空 = 这个包没附带密钥。非空时界面要显示"哪个版本附带过密钥（哪一把）"
    #: 并给一个就地吊销的入口 —— 所以下面把展示要用的标签与状态一起带出来，
    #: 免得前端为了渲染一行表格再去分页拉一遍密钥列表（那还得自己算 id 对不上）。
    bootstrap_key_id: Optional[int] = None
    #: 那把密钥的用途标签（签发时写的是「随版本 x.y.z 附带」）。密钥记录被删掉后
    #: 回落到 ``#id``，这样版本记录还在时界面不会显示成一个空白的"附带过密钥"。
    bootstrap_key_label: Optional[str] = None
    #: 那把密钥已经吊销了。**吊销不会动版本记录**，所以这一位是界面判断"还要不要
    #: 显示吊销按钮"的唯一依据。
    bootstrap_key_revoked: bool = False
    #: 这一版随包带下去的两条安装策略（见 ``services/install_policy.py``）。
    #: 界面要能显示"这一版发出去的是什么"，否则事后问"这批机器为什么升成 apply 了"
    #: 只能靠翻审计。
    bootstrap_key_policy: str = "keep"
    upgrade_mode: str = "apply"


class ReleaseUpdate(_Base):
    notes: Optional[str] = Field(default=None, max_length=2000)
    channel: Optional[str] = Field(default=None, max_length=16)


class InstallLedgerOut(_Base):
    """装机入口的台账：**当前可以装上去的 Agent 版本**。

    这个接口**不鉴权**（见 ``api/agent.py`` 里那三个端点的说明）：初次安装时机器
    手上什么都没有，没有任何凭据可用。所以它只报"本来就该发给每台机器"的东西 ——
    版本号、校验和、大小、签名。**不含任何考场数据。**

    ``bundle`` / ``installer`` 是相对路径，让客户端自己拼 base：服务端不知道
    客户端是通过哪个地址访问它的（多网卡、反向代理），报绝对地址必然有一半是错的。
    """

    version: str
    sha256: str
    size: int
    #: 包内那一版代码的签名（由发布私钥对 sha256 的十六进制串签）。机器上**有**
    #: 发布公钥时能验；没有时只能靠 sha256，那一步的取舍写在 install.py 的说明里。
    signature: Optional[str] = None
    key_id: Optional[str] = None
    notes: Optional[str] = None
    bundle: str
    installer: str
    #: 那条"一条 curl 就能起头"的自举脚本。空机器上只有 shell 时用它。
    bootstrap: str
    #: Windows 考试机用的自举脚本
    bootstrap_ps1: str
    #: 装机命令该写的服务端地址。只在请求来自服务端本机时给：页面是用 localhost 打开的，
    #: 照抄到考试机上会连到考试机自己。其他时候为空，用打开页面的那个地址
    server: Optional[str] = None
    #: 有场次正在进行。安装器据此不在比赛中搬目录（ADR-0027）；不说是哪一场
    contest_running: bool = False
    #: 随这个包带下去的安装策略。空机器装机器时就要按它行动，所以它必须在这里 ——
    #: 机器不会去翻发布记录，而且装机入口刻意不鉴权，不能只给发布列表里的那份。
    #: 与包内 ``install_policy.json`` 里那两条**是同一份真相**
    #: （都出自 ``services/install_policy.py`` 的同一个 helper）。
    bootstrap_key_policy: str = "keep"
    upgrade_mode: str = "apply"


class ReleaseSourceOut(_Base):
    """本机有没有可构建的 Agent 源码、会打出哪个版本。

    ``available=False`` 时 ``reason`` 一定是一句能直接显示的中文 ——
    这个接口设计成"永远 200"，因为"没有源码"是一种正常状态而不是错误。

    ``public_url`` 是会被内嵌进包里的服务端地址。装 50 台机器时机器就靠它找
    服务端，所以它要在这里露出来：教师需要知道这个包"能不能自己找到服务器"，
    而不是装完 50 台之后才发现每台都得手填一次。
    """

    available: bool
    version: Optional[str] = None
    agent_root: Optional[str] = None
    public_key: Optional[str] = None
    public_url: Optional[str] = None
    reason: Optional[str] = None


class ReleaseBuildIn(_Base):
    """「发布当前版本」的请求体。

    ``version`` **必填**：界面会预填源码里的 ``__version__``，但服务端不接受
    "猜一个默认值"。让发版这件事必须经过一次显式确认，是为了在"改了代码忘了改
    版本号"时撞上"这个版本已经存在"，而不是静默覆盖掉上一版 —— 后者更糟，
    因为已经升级过的机器会因为"版本不高于当前"拒绝升级，而界面上一切正常。

    ``include_bootstrap_key`` **默认关**：打开后这个包等于一张能注册进这台服务端的
    通行证。装机入口（``/api/v1/agent/install/*``）不鉴权，铺开带密钥的版本后，
    能访问公开端口的人都能取到这把密钥；装完机就吊销它。
    """

    version: str = Field(min_length=1, max_length=64)
    channel: str = Field(default="stable", max_length=16)
    notes: Optional[str] = Field(default=None, max_length=2000)
    #: 在构建那一刻现场签发一把统一注册密钥、塞进包里。库里照旧只存哈希。
    include_bootstrap_key: bool = False
    #: 机器上已有的注册密钥要不要被包内那把覆盖（``keep`` / ``replace``）。
    #:
    #: ``None`` = **跟着"附带密钥"走**：勾了就默认 ``replace`` —— 包内那把是权威，
    #: 现场被"旧的已吊销密钥挡住新的"坑过一次，那台机器因此永远注册不上。
    #: 没勾附带时这一项无从谈起，只能是 ``keep``。
    #:
    #: 显式给 ``keep`` 与"没给"是两件事，必须分清：否则教师没法在附带密钥的同时
    #: 保住机器上那把手改过的旧钥。
    bootstrap_key_policy: Optional[str] = Field(default=None, max_length=16)
    #: 自更新模式：``apply`` / ``stage`` / ``off``。默认 ``apply``。
    upgrade_mode: Optional[str] = Field(default=None, max_length=16)


class UpgradeStatusOut(_Base):
    """自更新总览。教师一眼看清"现在会不会有机器被升级"。"""

    signing_available: bool
    key_id: Optional[str] = None
    error: Optional[str] = None
    active_release: Optional[ReleaseOut] = None
    releases: List[ReleaseOut] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# 选手页（免登录）
# --------------------------------------------------------------------------- #
#
# 这一组模型是**给考场里的选手**看的，所以它们同时守两条边界：
#
# * 字段只够回答"我是谁、要交什么、有哪些注意事项"，一个字节的多余信息都不给 ——
#   代码（SourceFile）、成绩（JudgeRun）、别的选手都不在模型里。前端不显示不是
#   边界，**服务端不返回**才是。
# * 路径与状态沿用现有枚举（``ContestStatus`` / ``DeployStatus`` 的字符串值），
#   不另造一套"选手友好"的状态：前端要按同一套值分支，多一套就多一处要同步。


class RuntimeSettingsOut(_Base):
    """运行参数：心跳节奏与离线判定。

    三项都是**整间机房生效**的（服务端按它们决定下发给每台机器什么节奏、
    多久没心跳算离线），所以界面上要说清影响面。

    单位统一是秒。``tick_idle_seconds`` **同时是本地扫描周期** —— 这两件事在
    Agent 那边绑在一起（扫描发生在心跳里），界面上必须写成一项，不能拆成两个
    各自可调的旋钮（拆开会让"心跳快了扫描也快了"这件事从界面上消失）。
    """

    #: 空闲心跳。范围 5–3600。
    tick_idle_seconds: int = Field(default=30, ge=5, le=3600)
    #: 有活干时的心跳。范围 1–60。
    tick_active_seconds: int = Field(default=2, ge=1, le=60)
    #: 距上次心跳超过它就判离线。必须大于 ``tick_idle_seconds``。
    offline_after_seconds: int = Field(default=90, ge=10, le=86400)


class RuntimeSettingsUpdate(_Base):
    """改运行参数。只放要改的项，没提到的保持当前值。

    这样界面改一项不必把另外两项也带上 —— 带上就得担心"界面显示的旧值覆盖了
    别人刚改的值"。

    **范围校验在这里做（422），跨字段那条在服务端做（400）**：范围是每一项自己的
    事，跨字段（离线必须大于空闲心跳）要看的是**改完之后**那一组值，而它取决于
    库里当前的另外两项 —— 那只能由服务端算。
    """

    tick_idle_seconds: Optional[int] = Field(default=None, ge=5, le=3600)
    tick_active_seconds: Optional[int] = Field(default=None, ge=1, le=60)
    offline_after_seconds: Optional[int] = Field(default=None, ge=10, le=86400)


class MachineConfig(_Base):
    """云控配置。每一项 ``null`` = 不管，机器用自己 ``agent.ini`` 里的值。

    读与写同一个形状，``PUT`` 是**整份替换**。取值规则见 ``services/machine_config.py``。
    """

    #: 回收目录，可用占位符 ``{desktop}`` / ``{home}`` / ``{player_no}`` / ``{contest_slug}``
    scan_roots: Optional[List[str]] = None
    #: 上报路径前缀：``none`` / ``auto`` / 字面量
    scan_prefix: Optional[str] = None
    #: 下发文件的落地目录，以 ``{desktop}`` 或 ``{home}`` 开头
    deploy_root: Optional[str] = None
    pairing_show_on_desktop: Optional[bool] = None
    pairing_file_name: Optional[str] = None
    log_level: Optional[Literal["DEBUG", "INFO", "WARNING", "ERROR"]] = None
    upgrade_mode: Optional[Literal["apply", "stage", "off"]] = None


class BackupSettings(_Base):
    """整站备份设置（§7.7）。读与写同一个形状，``PUT`` 是整份替换。"""

    enabled: bool = True
    #: 每天几点（显示时区）
    hour: int = Field(default=3, ge=0, le=23)
    #: 定时与手动各保留几份
    keep: int = Field(default=7, ge=1, le=90)
    include_keys: bool = True


#: 考生页上可以调顺序、可以关掉的几块内容
PlayerSection = Literal["contest", "notice", "scores", "assets", "files"]


class PlayerSectionSetting(_Base):
    key: PlayerSection
    visible: bool


class PlayerPageSettings(_Base):
    """考生页显示什么、能用什么（§5.6）。所有场次共用；PUT 是整份替换。"""

    #: 关掉 = 考生打开只看到「考生页已关闭」
    enabled: bool = True
    #: 准考证号 + 考生页密码登录。关掉后已登录的也失效
    login: bool = True
    #: 在网页上下载下发文件。不影响 Agent 把文件放到桌面
    download: bool = True
    #: 按页面上的顺序。没列出的内容按默认开关排在最后
    sections: List[PlayerSectionSetting] = Field(default_factory=list, max_length=16)


class NotifySettingsUpdate(_Base):
    """改异常通知设置（§7.9）。没给的项不动；地址给空串 = 清除。"""

    wecom_url: Optional[str] = Field(default=None, max_length=512)
    dingtalk_url: Optional[str] = Field(default=None, max_length=512)
    #: 「加签」密钥。换了钉钉地址又没给它时一并清掉
    dingtalk_secret: Optional[str] = Field(default=None, max_length=256)
    disk: Optional[bool] = None
    backup: Optional[bool] = None
    offline: Optional[bool] = None
    offline_count: Optional[int] = Field(default=None, ge=1, le=1000)


class NotifySettingsOut(_Base):
    """机器人地址等同密码，只回最后几位。"""

    #: 空 = 没配置
    wecom: Optional[str] = None
    dingtalk: Optional[str] = None
    dingtalk_signed: bool
    disk: bool
    backup: bool
    offline: bool
    #: 10 分钟内有这么多台掉线才通知
    offline_count: int
    #: 服务端这次启动后最近一次发送成功的时刻
    sent_at: Optional[str] = None
    #: 最近一次发送失败的原因；之后成功就清空
    error: Optional[str] = None


class NotifyTestItem(_Base):
    channel: Literal["wecom", "dingtalk"]
    #: 空 = 发送成功
    error: Optional[str] = None


class NotifyTestOut(_Base):
    results: List[NotifyTestItem]


class BackupItemOut(_Base):
    name: str
    created_at: str
    trigger: Literal["auto", "manual"]
    version: str
    #: 数据库加全部文件的大小；多份备份共用内容，不等于实际占用
    total_bytes: int
    #: 这一份新拷进来的字节数
    added_bytes: int
    files: int
    has_keys: bool
    problems: List[str] = Field(default_factory=list)


class BackupsOut(_Base):
    settings: BackupSettings
    directory: str
    #: 与数据在同一块磁盘上：那块盘坏了，备份一起没
    same_disk: bool
    running: bool
    #: 最近一次备份的失败原因；成功后清空
    error: Optional[str] = None
    next_run_at: Optional[str] = None
    #: 到点了但在等什么；``null`` = 没有在等
    waiting: Optional[str] = None
    #: 新的在前
    items: List[BackupItemOut]


class WorkbenchSettings(_Base):
    """「用 OI 工作台出题」入口的设置。"""

    #: 在出题人自己电脑上运行的启动命令；``PUT`` 时留空 = 恢复默认
    command: str = Field(default="", max_length=1000)


class SelfUpdateSettings(_Base):
    """服务端更新设置（§7.6）。读与写同一个形状，``PUT`` 是整份替换。"""

    #: ``off`` 不联网 / ``download`` 下载好等人装 / ``auto`` 空闲时自动安装并重启
    mode: Literal["off", "download", "auto"] = "auto"
    #: ``stable`` 只看正式版 / ``beta`` 测试版也算
    channel: Literal["stable", "beta"] = "stable"
    #: 场次进行中（或两小时内开考）是否照常自动检查与安装
    during_contest: bool = False
    #: ``auto`` 官网与 GitHub 哪个快用哪个 / ``github`` / ``site`` 官网（只有正式版），
    #: 或别的 GitHub 仓库 ``所有者/仓库名``，或返回同样 JSON 的 https 发布接口地址
    source: str = Field(default="auto", max_length=512)
    #: GitHub 的镜像：``auto`` 比过速度用最快的 / ``direct`` 直连 / ``mirror`` 指定一个 / ``http`` HTTP 代理。
    #: 来源为 ``auto`` 或 ``site`` 时只有 ``http`` 起作用，其余存成 ``auto``
    proxy_mode: Literal["auto", "direct", "mirror", "http"] = "auto"
    #: ``mirror`` 时是 ``SelfUpdateOut.mirrors`` 里的代号或自己填的地址，``http`` 时是代理地址
    proxy_url: str = Field(default="", max_length=512)


class SelfUpdateResult(_Base):
    """上一次安装的结果。``ok`` 为假时已换回 ``previous``。"""

    version: str
    previous: str
    ok: bool
    error: Optional[str] = None
    finished_at: Optional[str] = None


class UpdateMirrorOut(_Base):
    id: str
    name: str


class SelfUpdateOut(_Base):
    settings: SelfUpdateSettings
    #: 可选的 GitHub 镜像，来自官网维护的线路清单；取不到时是内置的那份
    mirrors: List[UpdateMirrorOut] = []
    current_version: str
    #: 比当前新的版本；没检查过或已是最新时为 ``null``
    latest_version: Optional[str] = None
    release_url: Optional[str] = None
    published_at: Optional[str] = None
    checked_at: Optional[str] = None
    phase: Literal["idle", "checking", "downloading", "restarting"] = "idle"
    #: 新版本的安装包已经下载并校验过
    downloaded: bool = False
    #: 安装包是从哪台主机下载的
    download_host: Optional[str] = None
    downloaded_bytes: int = 0
    total_bytes: Optional[int] = None
    #: 上一次检查或下载的失败原因
    error: Optional[str] = None
    #: 这台服务端不能自己安装更新的原因；``null`` = 能装
    install_blocker: Optional[str] = None
    #: 现在重启会打断什么；``null`` = 空闲
    busy_reason: Optional[str] = None
    #: 自动更新此刻在等什么；``null`` = 没有在等
    auto_waiting: Optional[str] = None
    last_result: Optional[SelfUpdateResult] = None


class ChangelogEntryOut(_Base):
    version: str
    #: Markdown 原文
    notes: str
    published_at: Optional[str] = None
    installed: bool


class ChangelogOut(_Base):
    """各版本的更新内容，新的在前：还没装的来自更新来源，已装的来自随包的 ``CHANGELOG.md``。"""

    entries: List[ChangelogEntryOut]


class SupportInfoOut(_Base):
    #: 可以公开贴出去的纯文本
    text: str


class SelfUpdateInstallIn(_Base):
    #: 界面上看到的那个版本；与服务端手上的最新版不一致时 409
    version: str = Field(max_length=64)
    #: 有场次进行中时仍然安装
    force: bool = False


class MetaOut(_Base):
    """全站共用的运行时元信息（免登录）。

    ``display_utc_offset_minutes`` 是**服务端与前端唯一那个要一致的数**：界面上
    所有时间字符串都按它渲染，而不是按浏览器所在时区。教师从不与考区同时区的
    机器上打开管理界面时，后者会让整页时间差几个小时，而页面上完全看不出来。

    回的是**固定的分钟偏移**而不是 IANA 名：前端要能只靠一个数算出钟点；
    IANA 名需要一整个时区数据库才能解释，那是浏览器上的第二个真相源。
    """

    #: 显示时区相对 UTC 的偏移分钟数。默认 480（UTC+8），``ALGOGAUGE_TZ`` 可改。
    display_utc_offset_minutes: int = 480
    #: 给人看的标识，例如 ``Asia/Shanghai（+08:00）`` 或 ``+08:00``
    display_timezone: str = "+08:00"


class PlayerContestOut(_Base):
    """选手页上的场次信息：标识、名字、状态，以及考试时间窗。

    时间窗（``starts_at`` / ``ends_at``）是给**选手看**的：这一页上"几点开考、几点
    结束"必须一眼看得到 —— 那是他能自己确认"现在到底还收不收卷"的地方（服务端到点
    会把场次自动置为已结束，但选手在此之前就该知道几点结束）。留空 = 不限制，如实回
    ``null`` 让页面显示"不限"，不要编一个时间出来。
    """

    slug: str
    name: str
    status: str
    starts_at: Optional[str] = None
    #: 本人的结束时间，已含单独延时
    ends_at: Optional[str] = None
    #: 其中单独延时了多少分钟；0 = 没延时
    extra_minutes: int = 0


class PlayerProfileOut(_Base):
    """选手页上的"我是谁"：考号、姓名、座位、分组。

    只回显他自己的（按查询参数定位到的那一个 ``Player``）。姓名等字段允许为空 ——
    名单里没填就如实是空，不拿考号去顶替。
    """

    player_no: str
    name: Optional[str] = None
    seat: Optional[str] = None
    group_name: Optional[str] = None


class PlayerAssetOut(_Base):
    """清单里的一行：下发了什么、该落在哪个目录、到没到。

    ``id`` 是资产 id，考生页的「下载」按它取文件（``GET /player/assets/{id}``）。

    ``dest_dir`` 是**任务的**目标目录模板展开后的样子（``DeployTask.dest_dir``），
    不是某个选手磁盘上的绝对路径 —— 服务端不认识选手机器上的家目录，编一个
    绝对路径只会是错的。空串表示"直接落在下发根目录"（默认就是桌面）。
    """

    id: int
    filename: str
    dest_dir: str = ""
    #: ``DeployStatus`` 的取值：pending/ready/done/failed/cancelled
    status: str
    size: int = 0
    sha256: str
    #: 完成时间。只有 ``status == "done"`` 时才有意义，其余一律 null ——
    #: 把"最后一次状态变化的时间"当成完成时间显示，会让选手以为文件已经到手了。
    finished_at: Optional[str] = None


class PlayerFileOut(_Base):
    """考生页「已收到的代码」里的一行：只有位置、大小、收到时间。

    **不含内容、不含指纹、不含成绩**：这一页按来源 IP 就能打开，给出的只够选手
    自己核对"文件放对地方了没、最新一版收上去了没"。
    """

    #: 上报路径（含目录）。放错目录正是要让选手自己看出来的事，所以不只给文件名
    path: str
    size: int = 0
    #: 服务端收到**这一版内容**的时刻
    received_at: Optional[str] = None


class PlayerNoticeOut(_Base):
    """下发给选手的**考场公告文件**。

    用户定的形状：公告就是一份走"文件下发"那条路发下去的文件，服务端不去解析
    它的内容、也不把它拆成"说明 + 保存规则"两段 —— 那些拼出来的说法迟早会和
    教师真正发下去的那份文件对不上，而选手会照着页面上那句错的去做。

    ``content`` 是 Markdown **原文**，不转 HTML：渲染是页面的事，服务端一转换，
    "页面上看到的"和"下发给机器的那份文件"就不再是同一份东西了。
    """

    #: 实际下发的公告文件名，例如 ``NOTICE.md``
    filename: str
    #: 公告正文（Markdown 原文，不转 HTML）
    content: str


class PlayerProblemScoreOut(_Base):
    problem: str
    title: Optional[str] = None
    #: scored / pending（交了还没出分）/ missing（没交）
    state: str
    score: Optional[int] = None
    max_score: Optional[int] = None


class PlayerScoresOut(_Base):
    """考生自己的成绩（§13.3）。不含名次、测试点明细和任何别人的信息。"""

    #: 一题都没出分时为 None，不当成 0 分
    total: Optional[int] = None
    #: 有题目不知道满分时为 None
    full_score: Optional[int] = None
    problems: List[PlayerProblemScoreOut] = Field(default_factory=list)


class PlayerContextOut(_Base):
    """选手页一次要拿到的全部内容。

    刻意做成**一个**接口而不是三个：这一页是给选手看的，"半张页面"（场次加载到了、
    清单还在转圈）比多等一会儿更糟；而且"同一个场次、同一个人"这个一致性本来
    就只能由服务端保证。

    两种查法共用同一个模型：

    * ``matched_by="machine"``：请求没带参数，服务端按来源 IP 认出了这台机器。
      这是主路径 —— 选手在考场机器上打开就是一个带参数的快捷方式，一个字都不用填。
    * ``matched_by="token"``：请求带了考生页登录令牌（``X-Player-Token``），
      那是用「准考证号 + 场次考生页密码」换来的（``POST /player/login``）。
      自动匹配不上时（教师的笔记本、Agent 没起来的机器、换了 IP）靠它兜底。

    回这个字段是让**页面**能说清"我这份清单是怎么定位到你的"：自动匹配到别人的
    机器上时，页面上的考号会当场露馅，而不是安静地显示一份不属于这台机器的清单。
    """

    #: 不显示「场次与倒计时」时只有标识、名称与状态，时间为 null
    contest: PlayerContestOut
    #: 不显示「场次与倒计时」时是 null
    player: Optional[PlayerProfileOut] = None
    #: 这一场下发给选手的公告文件。**没下发就是 null**（不是空对象）：
    #: 空对象会让页面显示一个"有公告、但内容是空的"的框，而事实是压根没有。
    notice: Optional[PlayerNoticeOut] = None
    assets: List[PlayerAssetOut] = Field(default_factory=list)
    #: 服务端已收到的**本人**的代码，按路径排序
    files: List[PlayerFileOut] = Field(default_factory=list)
    #: 本人成绩。教师没公布（默认）或还没考完时是 null
    scores: Optional[PlayerScoresOut] = None
    #: 要显示的内容，按顺序。没列出的，上面对应的字段是空的（管理端关掉了）
    sections: List[PlayerSection] = Field(default_factory=list)
    #: 能不能在网页上下载下发文件
    download_enabled: bool = True
    #: ``machine`` / ``token``，见类说明
    matched_by: str
    #: 服务端的 Unix 秒。时钟不一致时页面上还能显示"服务端现在几点"，
    #: 而考试里"还剩多久"是靠它算的。
    server_time: int


class PlayerPreviewContestOut(_Base):
    """降级预览里的一场：只有场次本身与**面向全场**的公告。

    降级预览是谁都能打开的（没认出本机、也没登录），所以这里**绝不**出现任何
    选手的信息或个人下发清单。公告只取"目标是全场"的 ``NOTICE.md`` 下发
    （``DeployTask.target_kind == "all"`` 且没取消）—— 只发给部分人的公告不算。
    """

    slug: str
    name: str
    status: str
    starts_at: Optional[str] = None
    ends_at: Optional[str] = None
    notice: Optional[PlayerNoticeOut] = None
    #: 本场设了考生页密码 = 可以用「准考证号 + 密码」登录
    login_enabled: bool = False
    #: 已考完并公布了成绩：登录后能看到自己的得分
    scores_published: bool = False


class PlayerPreviewOut(_Base):
    """考生页的降级预览：当前在考的场次（多场可切换）。"""

    contests: List[PlayerPreviewContestOut] = Field(default_factory=list)
    #: 同 ``PlayerContextOut.sections``
    sections: List[PlayerSection] = Field(default_factory=list)
    #: 服务端的 Unix 秒（倒计时的基准），同 ``PlayerContextOut.server_time``
    server_time: int


class PlayerLoginIn(_Base):
    """考生页登录：场次标识 + 准考证号（精确匹配）+ 场次的考生页密码。"""

    contest: str = Field(min_length=1, max_length=64)
    player_no: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class PlayerLoginOut(_Base):
    """登录成功签出的短期令牌。之后放进 ``X-Player-Token`` 头取上下文与下载。"""

    token: str
    #: 过期时刻（Unix 秒）
    expires_at: int
