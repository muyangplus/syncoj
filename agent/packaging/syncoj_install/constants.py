"""安装器各模块共用的路径、文件名与默认值。"""

from __future__ import annotations

import os
from pathlib import Path


def _repo_root() -> Path:
    """源码仓库的根；从单文件安装器里跑时给一个不存在的路径。

    凡是用到它的地方都先判存在性：猜错只能退化成"没有这个默认值"，绝不能把机器上
    某个碰巧同名的文件当成仓库里的。
    """
    here = Path(__file__).resolve()
    if here.is_file() and len(here.parents) > 3:
        return here.parents[3]
    return Path("/nonexistent/syncoj-repo")


REPO_ROOT = _repo_root()

if os.name == "nt":
    # 放在 Program Files 下而不是 ProgramData：后者允许普通用户建目录，选手可以在装机之前
    # 先建好 AlgoGauge 目录、从此当它的主人；Program Files 默认就只有管理员能写
    WINDOWS_ROOT = Path(
        os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles") or r"C:\Program Files"
    ) / "AlgoGauge" / "agent"
    DEFAULT_PREFIX = WINDOWS_ROOT / "app"
    DEFAULT_CONFIG_DIR = WINDOWS_ROOT / "etc"
    DEFAULT_STATE_DIR = WINDOWS_ROOT / "state"
    DEFAULT_ADMIN_DIR = WINDOWS_ROOT / "admin"
    LEGACY_WINDOWS_ROOT = WINDOWS_ROOT.parent.parent / "SyncOJ" / "agent"
    LEGACY_PREFIX = LEGACY_WINDOWS_ROOT / "app"
    LEGACY_CONFIG_DIR = LEGACY_WINDOWS_ROOT / "etc"
    LEGACY_STATE_DIR = LEGACY_WINDOWS_ROOT / "state"
    LEGACY_ADMIN_DIR = LEGACY_WINDOWS_ROOT / "admin"
else:
    DEFAULT_PREFIX = Path("/opt/algogauge")
    DEFAULT_CONFIG_DIR = Path("/etc/algogauge")
    DEFAULT_STATE_DIR = Path("/var/lib/algogauge")
    #: 管理单元执行的代码放这里：安装器把**自己**拷过去，升级**不替换**它
    #: （升级包里只有 Agent，没有安装器）。只用标准库。
    DEFAULT_ADMIN_DIR = Path("/usr/lib/algogauge")
    #: 0.17.0 之前的目录（ADR-0026、ADR-0027）。重跑安装器时搬走，卸载时也一并删
    LEGACY_PREFIX = Path("/opt/syncoj")
    LEGACY_CONFIG_DIR = Path("/etc/syncoj")
    LEGACY_STATE_DIR = Path("/var/lib/syncoj")
    LEGACY_ADMIN_DIR = Path("/usr/lib/syncoj")
DEFAULT_DEPLOY_ROOT = "{desktop}"
DEFAULT_SCAN_ROOT = "{desktop}/{player_no}"
DEFAULT_SCAN_PREFIX = "none"
#: 兜底运行账号。**只有**在既拿不到 ``SUDO_USER``、也拿不到当前用户时才用它
#: （例如非 POSIX 的构建机上做 dry-run）。正常运行**不再默认新建专用账号** ——
#: 默认是"跑安装的那个人"，见 :func:`default_run_user`。
DEFAULT_RUN_USER = "syncoj"
SERVICE_NAME = "algogauge-agent"
#: 0.15.0 之前的服务名（ADR-0025）。重跑安装器时停掉、删掉这些单元，卸载时也一并删
LEGACY_SERVICE_NAME = "syncoj-agent"

CONFIG_FILENAME = "agent.ini"
UNIT_FILENAME = SERVICE_NAME + ".service"
#: root 管理单元：Agent（选手账号、无特权）把升级 / 卸载请求放进状态目录的
#: 交接目录，path 单元触发这个 root oneshot 去处理（ADR-0012）。
ADMIN_UNIT_FILENAME = SERVICE_NAME + "-admin.service"
ADMIN_PATH_UNIT_FILENAME = SERVICE_NAME + "-admin.path"
#: 搬目录断在中间（断电）时，开机由它接着处理；平时不存在
RELOCATE_UNIT_FILENAME = SERVICE_NAME + "-relocate.service"
ADMIN_SCRIPT_NAME = "install.py"
#: 状态目录下的交接目录与请求 / 回执文件名（Agent 那边有一份同名常量）
HANDOFF_DIRNAME = "handoff"
HANDOFF_REQUEST = "request.json"
HANDOFF_RESULT = "result.json"
#: 请求文件是选手账号能写的，按不可信输入读：限长
MAX_HANDOFF_BYTES = 64 * 1024
#: 发布版本号的形状（与服务端 / Agent 各自独立实现，见服务端 test_signing）
_RELEASE_VERSION_SHAPE = r"^[0-9]+(?:\.[0-9]+)*(?:[-+][0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?$"
#: 统一注册密钥。**root 只读** —— 它能注册整间机房，不该躺在学生读得到的地方
BOOTSTRAP_KEY_FILENAME = "bootstrap.key"
#: 选手登录桌面时自动启动的桌面助手（设计 §7.12）。装在系统目录，选手改不了
AUTOSTART_DIR = Path("/etc/xdg/autostart")
AUTOSTART_FILENAME = "algogauge-desktop.desktop"
LEGACY_AUTOSTART_FILENAME = "syncoj-desktop.desktop"
DEFAULT_UNIT_DIR = "/etc/systemd/system"
#: 旧名字的单元，按停用顺序：触发器先停，免得它又把管理单元拉起来
LEGACY_UNIT_FILENAMES = tuple(
    LEGACY_SERVICE_NAME + suffix for suffix in ("-admin.path", ".service", "-enroll.service", "-admin.service")
)
#: 升级签名公钥。它不是秘密（只是信任锚），0644 即可。
#:
#: 安装包可以自带一份（``build_bundle.py`` 从仓库 ``.key/`` 打进去），落点固定在
#: ``<config-dir>/`` 而不是版本目录里 —— 版本目录会被清理，把信任锚放在那儿等于
#: 某天升级会因为"公钥不见了"而整体失效，而那时没人会想到是删旧版本删出来的。
PUBLIC_KEY_FILENAME = "release-key.pub.json"

#: 权威机器身份：安装时由 root 写进配置目录（0644），卸载脚本拿它比对令牌。
#: **不能用选手可写的状态目录当判据** —— 那样可以把别的机器泄漏的令牌搬来删本机。
#: 状态目录里那份只是老版本装的机器的回退路径（Agent 读不到这个才退回去）。
MACHINE_UUID_FILENAME = "machine_uuid"

# --------------------------------------------------------------------------- #
# 安装策略：发布包 / 装机台账可以带的三样东西
# --------------------------------------------------------------------------- #
#
# 键名是**冻结的接口**（服务端那半按同样的名字产生），不要改。
#
# 为什么要有它：同一个包发给不同机器，要求可能不同 ——"这次是重装，包里的密钥
# 必须覆盖机器上那把已吊销的" vs "这台机器是教师手工配过的，别动它"。把这些
# 写进包/台账，装机时就有一个**明确、可复现**的答案，而不是靠人记着加参数。

#: 机器上已有的注册密钥要不要被包内那把覆盖。
POLICY_KEY_BOOTSTRAP_KEY = "bootstrap_key_policy"
BOOTSTRAP_KEY_POLICY_KEEP = "keep"
BOOTSTRAP_KEY_POLICY_REPLACE = "replace"
#: 包内带了密钥时的默认：**替换**。现场就是被"旧的已吊销密钥挡住新的"坑到的 ——
#: 教师勾了"携带密钥"，安装器却按"已有一份就不动"静默跳过，机器永远注册不上。
DEFAULT_BOOTSTRAP_KEY_POLICY_WITH_BUNDLE = BOOTSTRAP_KEY_POLICY_REPLACE

#: 自更新模式。默认 apply（下载 → 验签 → 切换 → 自动重启）。
POLICY_KEY_UPGRADE_MODE = "upgrade_mode"
UPGRADE_MODES = ("apply", "stage", "off")
DEFAULT_UPGRADE_MODE = "apply"

#: 包内策略文件的常规名字（顶层）。**也接受任何顶层 ``*.json`` 里的这两个键**：
#: 服务端那半的容器格式未必就是这个名字，而"名字猜错 → 策略静默不生效"是最难
#: 发现的一类集成事故。
POLICY_JSON_FILENAME = "install_policy.json"

#: 被替换下来的旧注册密钥备份前缀（同目录，0600 属主 root）。
#: 覆盖一份共享密钥是不可逆的 —— 留一份比事后重新签发便宜。
REPLACED_KEY_PREFIX = BOOTSTRAP_KEY_FILENAME + ".replaced-"

#: 包内内嵌的服务端地址（``build_bundle.py --server-url`` 写的那个文件）。
SERVER_URL_FILENAME = "server.json"

#: 服务端装机入口的路径。**必须与 ``api/agent.py`` 里的常量一致** ——
#: 两边各写一遍的话，改了路由就会在这里变成一个 404，而现象是"装机装不上"。
#: 有一条测试（``tests/test_install_entry.py``）从服务端那一侧盯着它们。
INSTALL_LEDGER_PATH = "/api/v1/agent/install.json"
INSTALL_BUNDLE_PATH = "/api/v1/agent/install/bundle"

#: ``--server`` 与包内地址都缺、局域网也问不到时用的值。
#:
#: 这个默认值是**故意留成回环**的：它是一个明确的"还没配好"，而不是一个看起来
#: 像配好了的猜值。安装器会为此打一条显眼的警告 —— 因为把它当成真实地址的后果
#: 是机器去连自己，而现场只看到"注册不上"。
DEFAULT_SERVER_URL = "https://127.0.0.1:8000"
#: 从源码仓库跑安装器时，密钥的默认位置（``algogauge-server init`` 生成的地方）。
DEFAULT_BOOTSTRAP_KEY_FILE = REPO_ROOT / ".key" / BOOTSTRAP_KEY_FILENAME
#: 装机时以 root 身份跑一次注册的单元。
#:
#: 为什么必须是独立单元而不是让 Agent 自己注册：Agent 以选手身份运行，
#: 读不到 root 只读的密钥。注册这件事只能由 root 做一次，做完把凭据交给选手。
ENROLL_UNIT_FILENAME = SERVICE_NAME + "-enroll.service"
#: 注册失败后的重试策略。**有限次** —— 真机上见过"重启 249 次"把日志刷爆。
#: 重试写在单元自己的 ExecStart 里（一个小循环），**不靠 Restart=**：
#: Type=oneshot 配 Restart= 在各 systemd 版本上行为不一致，而循环在哪都能跑，
#: 还能自己数清"试了几次"并把手工步骤打出来。
#:
#: 5 次 × 30 秒（约 2 分钟）是照着最常见的失败场景定的：机房同时开机十台时，
#: 服务端的注册限速窗口通常就是几十秒级；原来 3×20（约 40 秒）对这个场景偏短，
#: 会出现"其实再等 10 秒就好了，但单元已经放弃了"。
#: **仍然不加 `.timer`**：失败后反复重试会把 journal 刷满，而"机器不出现"
#: 本来就该让教师看一眼（回执/日志里给了 `reset-failed && start` 的手工步骤）。
#: 将来若真需要无人值守自愈，用一个 ``OnUnitInactiveSec=10min`` 的 timer，
#: 而不是把 oneshot 变成常驻。
ENROLL_RETRIES = 5
ENROLL_RETRY_DELAY_SECONDS = 30
#: 安装根目录下与 Agent 运行期共享的布局常量，必须与 syncoj_agent/upgrade.py 一致
RELEASES_DIR = "releases"
CURRENT_LINK = "current"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NEEDS_ROOT = 2

#: 安装包内应当存在的顶层目录。用它来确认拿到的是真的 Agent 包，
#: 而不是一个名字很像的压缩文件。
EXPECTED_TOP_LEVEL = "syncoj_agent"
#: 发布根目录下的启动器。systemd 的 ExecStart 指向它，而不是包内的 main.py
#: —— 后者使用包内相对导入，当脚本直接跑会 ImportError。
LAUNCHER_NAME = "run_agent.py"
#: 比自更新那一侧（1 GiB）紧：装机包就是 Agent 本身
MAX_EXTRACTED_BYTES = 512 * 1024 * 1024
MAX_MEMBERS = 20000

#: 版本目录里记录"这一份内容指纹"的标记文件。
#:
#: 幂等判断**按内容**而不是"版本目录在不在"：同名版本号重新构建的包，如果只因
#: ``releases/<版本>/`` 存在就跳过，装过的机器永远拿不到新内容。放在版本目录
#: **内部** —— 删版本目录/卸载时它自然一起消失，不会留下指向不存在版本的记录。
BUNDLE_SHA_MARKER_FILENAME = ".syncoj-bundle-sha256"

#: 卸载时用来判断"这个目录看起来是不是算衡装出来的"的标记。
#: ``--prefix`` / ``--config-dir`` / ``--state-dir`` 都是可覆盖的，所以**不能**
#: 因为路径对得上就删 —— 用户把它们指到别处时，宁可不卸也不能清人家的目录。
UNINSTALL_PREFIX_MARKERS = (RELEASES_DIR, CURRENT_LINK, LAUNCHER_NAME)
#: 配置目录里的凭据：统一注册密钥 + 升级信任锚（加上权威机器身份）。
UNINSTALL_CONFIG_MARKERS = (
    CONFIG_FILENAME,
    BOOTSTRAP_KEY_FILENAME,
    PUBLIC_KEY_FILENAME,
    MACHINE_UUID_FILENAME,
)

#: 状态目录里记录"这个运行账号是本安装器创建的"的标记文件。
#:
#: 卸载默认会删运行账号，而默认运行账号是**跑安装的那个人自己的账号** ——
#: 没有证据就删账号是灾难级的。所以只删"有据可查是我们建的"那一个；老版本装的
#: 机器没有这个文件（`--keep-state` 会把它留下，但这里只认文件内容）→ 一律不删。
CREATED_USER_MARKER_FILENAME = ".syncoj-created-user"

#: 状态目录里的本机身份与日志。
UNINSTALL_STATE_MARKERS = ("credential.json", "machine_uuid", "agent.log")
