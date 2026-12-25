"""渲染 ``agent.ini`` 与各个 systemd 单元。"""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Tuple

from .constants import (
    ADMIN_UNIT_FILENAME, CURRENT_LINK, ENROLL_RETRIES, ENROLL_RETRY_DELAY_SECONDS,
    ENROLL_UNIT_FILENAME, HANDOFF_DIRNAME, HANDOFF_REQUEST, LAUNCHER_NAME, UNIT_FILENAME,
)
from .helper import HELPER_DIR
from .system import _posix, home_of


def render_config(
    server_url: str,
    verify_tls: bool,
    ca_file: str,
    bootstrap_key_file: str,
    state_dir: Path,
    deploy_root: str,
    scan_roots: str,
    scan_prefix: str,
    upgrade_mode: str,
    install_root: Path,
    public_key: str,
    run_user: str,
) -> str:
    """生成 agent.ini。

    由代码生成而不是 `sed` 替换模板：路径里可能含特殊字符，
    `sed` 会因为分隔符或转义把它们改坏，而且失败得悄无声息。

    ``deploy_root`` 与 ``scan_roots`` 是**字符串模板**（可能含
    ``{desktop}`` / ``{player_no}``），不能当成 Path 处理。

    ``bootstrap_key_file`` 必须写进去，而且必须指向**这次实际放密钥的位置**：
    它不再是"反正默认值就对"的东西 —— 自定义 ``--config-dir`` 时默认值
    ``/etc/syncoj/bootstrap.key`` 会指到一个空的路径，表现是"装完起不来、
    日志说找不到统一密钥"，而密钥明明就在旁边。

    ``run_user`` 也**必须**写进去：``{home}`` / ``{desktop}`` 要按它展开，而
    注册单元以 root 跑一次 —— 配置里没有这个账号时，展开只能按"当前是谁在跑"，
    于是 root 会把桌面算成 ``/root/桌面``、校验失败退出 2，机器永远不注册。
    """
    return """\
; SyncOJ Agent 配置（由安装器生成）
;
; 格式是 INI 而不是 TOML —— 目标机 NOI Linux 2.0 自带 Python 3.8，
; 而 tomllib 是 Python 3.11 才进标准库的。

[server]
url = {server_url}
verify_tls = {verify_tls}
ca_file = {ca_file}

[agent]
; **运行账号**（安装时定下来的那个）。路径模板里的 {{home}} / {{desktop}}
; 一律按**它的**家目录解析 —— 与"当前是谁在跑"无关：注册单元以 root 跑，
; 按 root 的家解析会得到 /root/桌面/...，那台机器上不存在。
run_user = {run_user}
; 统一注册密钥文件（整间机房一份），**root 只读**。
; 密钥的**内容**绝不写进本文件：agent.ini 对选手账号可读，
; 学生读得到里面的每一个字节，而那把钥匙能注册整间机房。
; 真正干活的是 {enroll_unit}（以 root 身份跑一次注册）。
bootstrap_key_file = {bootstrap_key_file}
state_dir = {state_dir}
machine_id =
; 下发文件的落地根目录。{{desktop}} 自动探测当前用户的桌面
; （兼容「桌面」与 Desktop 两种命名）。
; 最终落点：桌面/<准考证号>/<题目名>/<文件名>
deploy_root = {deploy_root}

[pairing]
; 把本机状态写到桌面上给教师看：
;   未配对 -> <桌面>/配对码.txt（六位配对码）
;   已配对但没场次 -> <桌面>/等待场次.txt
; 能干活之后这两个文件都会自动消失。桌面不可写时可以关掉它。
show_on_desktop = true
file_name = 配对码.txt

[scan]
; 要回收的代码目录。占位符在运行时展开：
;   {{desktop}}       = 当前用户的桌面（自动探测）
;   {{home}}          = 当前用户的家目录
;   {{player_no}}     = 准考证号（注册成功后才知道）
;   {{contest_slug}}  = 场次标识（注册成功后才知道）
; 默认约定：桌面/<准考证号>/<题目名>/<题目名>.cpp
roots = {scan_roots}
; 上报路径前缀：none = 不加（本机只有一个选手时推荐，否则 source/ 里
; 准考证号会出现两次）；auto = 取根目录名；其他字面量直接用
; （前缀里也能用 {{player_no}} / {{contest_slug}}）
prefix = {scan_prefix}
; 心跳兜底间隔（秒）：服务端策略优先，只有"还没下发策略"时用它（默认 30）
interval = 30
max_file_size = 2097152

[log]
level = INFO
file =
to_stderr = false

[upgrade]
; apply = 下载 → 验签 → 切换 → 自动重启（默认）；stage = 只下载验签不激活；
; off = 完全不动（只在服务端看到"有新版本"，需要人工升级）
mode = {upgrade_mode}
install_root = {install_root}
public_key = {public_key}
""".format(
        server_url=server_url,
        verify_tls="true" if verify_tls else "false",
        ca_file=ca_file,
        bootstrap_key_file=bootstrap_key_file,
        run_user=run_user,
        # 单元名从常量来（ENROLL_UNIT_FILENAME）：写进每台机器的配置注释，
        # 手打字符串就是上次那个错名的来源
        enroll_unit=ENROLL_UNIT_FILENAME,
        state_dir=_posix(state_dir),
        deploy_root=deploy_root,
        scan_roots=scan_roots,
        scan_prefix=scan_prefix,
        upgrade_mode=upgrade_mode,
        install_root=_posix(install_root),
        public_key=public_key,
    )


def _writable_paths(
    prefix: Path,
    state_dir: Path,
    config_dir: Path,
    unit_dir: Path,
    helper_dir: Path,
    home: str,
    sudoers_dir: Optional[Path] = None,
) -> List[str]:
    """``ReadWritePaths=`` 该开哪些目录 —— 只列**确实有理由写**的，且一律带 ``-``。

    为什么每一条都带 ``-``：systemd 设沙箱时，``ReadWritePaths=`` 里只要有一条
    路径**不存在**，整个服务就起不来，报的是 ``226/NAMESPACE`` —— 现场看到的
    只有 ``code=exited, status=226/NAMESPACE`` 和一条无尽的重启记录。带 ``-``
    的路径不存在时会被 systemd **跳过**。真机上就是这么炸的：单元里写了一条
    ``/home/student/code``，而那台机器上根本没有那个目录。

    七条，各有各的理由：

    * 运行账号的家目录（**安装时解析出的绝对路径**）—— Agent 以那个账号运行，桌面、
      配对码文件、下发落点都在它下面；不放开写权限，``ProtectSystem=strict``
      会把家目录也变成只读，表现是"服务起来了但什么都不传"。曾经写的是 ``-%h``：
      在**系统**单元里 ``%h`` 是服务管理器自己（root）的家目录 ``/root``，不是
      ``User=`` 的 —— 等于没放开选手桌面（ADR-0007）。
    * 安装根目录 —— 自更新要往 ``releases/`` 里写。
    * 状态目录 —— 日志、凭据、哈希缓存。
    * 配置目录 / 单元目录 / ``/etc/sudoers.d`` / 辅助脚本目录 —— 这四条**只**
      为"管理端授权的远程卸载"服务（见下面"为什么不算提权"）。

    ## 为什么这不算提权（四条系统目录）

    这四条目录的属主与权限是 ``root:root`` + ``0755``（目录）/ ``0644``（文件），
    **运行账号在 DAC 上根本写不进去** —— 放开挂载命名空间里的写权限，写盘的
    权限还是由文件权限说了算。真正能用上它们的只有"验过管理端签名、并且被
    ``sudoers`` 允许以 root 跑那一个固定脚本"的那条路：

    * ``sudoers`` 那一行是**无参数、无通配符**的固定路径
      （见 :func:`render_uninstall_sudoers`）；
    * 令牌只走 stdin、签名由发布私钥产生，选手伪造不出来。

    换句话说：一个普通选手账号即使知道这些路径可写，也没有任何一个入口能写到
    它们 —— 而一旦"有人能随手改写系统目录"，那台机器早就已经失守了。

    ## 为什么不用另外两条路

    * **nsenter / 逃出沙箱**：那是往沙箱里开一条逃逸通道（``CAP_SYS_ADMIN`` +
      宿主命名空间），而且依赖 util-linux 的版本与可用性 —— 为了删几个文件把
      整个沙箱的意义削掉，不划算。
    * **路径触发的 root 单元**：要求把令牌**落到磁盘**上再由 systemd 的 path
      单元捡起来。而令牌的设计约束恰恰是"只在内存里、只走 stdin、不落盘"
      （落盘就多一份可被复制/残留的授权凭证）。方向反了。

    刻意**不**列 ``deploy_root`` / ``scan.roots`` 的具体值：它们是可选配置、
    真机上可能不存在，而默认值都在家目录之下（已经覆盖），多列一条就多一个
    226 的机会。
    """
    writable = [
        "-%s" % home,
        "-%s" % _posix(prefix),
        "-%s" % _posix(state_dir),
    ]
    # 曾经还有配置目录 / 单元目录 / /etc/sudoers.d / 辅助脚本目录四条，只为
    # "Agent 自己 sudo 跑卸载脚本"开的。卸载改由 root 管理单元执行之后（见
    # render_admin_units），Agent 不再需要碰它们；参数保留只为签名稳定。
    del config_dir, unit_dir, helper_dir, sudoers_dir
    # 去重但保持顺序（--prefix 与 --state-dir 被指到同一个目录时会出现重复），
    # 并且丢掉"根目录"这一条：把 `/` 放进 ReadWritePaths= 等于把整个文件系统
    # 放开。它只可能来自 `--config-dir /` 这类误配，宁可少一条。
    seen = set()
    unique = [p for p in writable if not (p in seen or seen.add(p))]
    return [p for p in unique if p not in ("-/", "-")]

# --------------------------------------------------------------------------- #
# 远程卸载（管理端授权 → 机器本地执行）
# --------------------------------------------------------------------------- #
#
# 授权模型：**服务端用发布私钥签一枚一次性令牌，机器本地用已有的升级信任锚
# 验签，验过才以 root 删。** 令牌只有在教师点了按钮之后才存在（选手拿不到私钥，
# 伪造不出来），并且绑本机 machine_uuid + 短有效期（15 分钟），搬不到别的机器。

#: 自卸载脚本与验签脚本的固定目录。**必须在 ``current`` 软链之外**：sudo 的
#: NOPASSWD 白名单按字面路径匹配、**不解析符号链接**，放在链接下等于白名单
#: 永远匹配不上，整条授权链就是哑的。
#: Agent "为切换版本而退出"的退出码，必须与 ``syncoj_agent.main.EXIT_RESTART``
#: 一致（``test_installer_unit_paths`` 对账）。
AGENT_EXIT_RESTART = 75


def render_enroll_unit(
    admin_script: Path,
    config_path: Path,
    state_dir: Path,
    run_user: str,
    python: str,
) -> str:
    """生成"以 root 身份注册一次"的 oneshot 单元。

    要解决的问题：统一密钥是 **root 只读** 的（它泄露等于交出"无限注册"的能力），
    而 Agent 服务以选手身份运行、根本读不到它。所以注册由这个单元做一次，
    把凭据写进状态目录并交给选手账号，之后 Agent 只读凭据。

    几个容易踩的点：

    * ``Type=oneshot`` + ``RemainAfterExit=no``：它只在开机时跑一次就好。
      要在 Agent 之前跑（``Before=``）—— 反过来的话 Agent 会先进入"等凭据"状态，
      白白空转一轮轮询才注册上；虽然无害，但没必要。
    * **有限重试，但别靠 ``Restart=``**：注册失败的原因多半是服务端没起、密钥被吊销、
      网还没通，这些都值得再试两下。但必须有上限：无脑重试只会把日志刷满，
      ``systemctl status`` 里反而看不清原因 —— 真机上见过"重启 249 次"打到
      StartLimit 的场面。所以单元自己最多试 ``ENROLL_RETRIES`` 次，失败时用一句
      可操作的话收尾（试了几次、``systemctl reset-failed`` 之后再手工 ``start``）。
      一次开机失败不致命：下次开机还会再试（``WantedBy=multi-user.target``），
      而 Agent 在凭据出现前只会安静地等。
    * ``chown-to`` 交给选手：写出来的凭据属主是 root，而读它的是选手。
      不交出去的话，表现是"服务起来了但一直重新注册"，很难联想到是属主问题 ——
      我们在 ``agent.ini`` 上已经踩过一次同样的坑。
    """
    return """\
[Unit]
Description=SyncOJ Agent 注册（用镜像里的统一密钥换回本机凭据，只跑一次）
# 先有网再注册；Agent 本体必须等这一步做完
After=network-online.target
Wants=network-online.target
Before=%(service)s

[Service]
Type=oneshot
RemainAfterExit=no
User=root
# 跑的是安装器自带的那份 Agent 代码，不是发布目录里的 run_agent.py：后者随自更新换掉，
# 而这里是 root。
#
# 外面套一层 sh 是为了**有限重试**，不是为了别的：注册失败多半只是服务端还没起
# 或网还没通，值得再试两下；但必须有上限 —— 见上面 docstring。这个循环故意写在
# 单元自己的 ExecStart 里，而不是交给 systemd 的重启策略去接管：oneshot 在各
# systemd 版本上行为不一致，而循环在哪都能跑，还能自己数清"试了几次"、把手工
# 恢复的命令打出来。
# （这段 shell 被单引号包着，所以里面不能再出现单引号。）
ExecStart=/bin/sh -c 'attempt=1; while true; do %(python)s -E -s %(admin)s --provision --config %(config)s --chown-to %(user)s && exit 0; if [ "$attempt" -ge %(retries)d ]; then echo "SyncOJ: 注册连续失败 $attempt 次，已达上限，不再重试。请检查 %(config)s 的 server_url、/etc/syncoj/bootstrap.key 和网络，然后手工再来一次：systemctl reset-failed %(enroll_unit)s; systemctl start %(enroll_unit)s（或者重跑 bootstrap.sh）。" >&2; exit 1; fi; echo "SyncOJ: 注册第 $attempt 次失败，%(delay)d 秒后重试（最多 %(retries)d 次）" >&2; attempt=$((attempt + 1)); sleep %(delay)d; done'
StandardOutput=journal
StandardError=journal
# 几次尝试加上网络超时可能超过默认的 90s，显式放宽，别让 systemd 中途把它杀掉
TimeoutStartSec=%(timeout)d
# 注册会读 status dir 与 /etc，不需要写系统目录
ProtectSystem=strict
ProtectControlGroups=yes
NoNewPrivileges=yes
# 带 `-`：状态目录不在时跳过这一条，而不是让整个单元起不来（226/NAMESPACE）
ReadWritePaths=-%(state)s

[Install]
WantedBy=multi-user.target
""" % {
        "service": UNIT_FILENAME,
        "enroll_unit": ENROLL_UNIT_FILENAME,
        "python": python,
        "admin": _posix(admin_script),
        "config": _posix(config_path),
        "user": run_user,
        "state": _posix(state_dir),
        "retries": ENROLL_RETRIES,
        "delay": ENROLL_RETRY_DELAY_SECONDS,
        "timeout": ENROLL_RETRY_DELAY_SECONDS * (ENROLL_RETRIES + 2) + 60,
    }


def render_unit(
    prefix: Path,
    config_path: Path,
    state_dir: Path,
    deploy_root: str,
    scan_roots: str,
    run_user: str,
    python: str,
    unit_dir: Optional[Path] = None,
    helper_dir: Optional[Path] = None,
    home: Optional[str] = None,
    sudoers_dir: Optional[Path] = None,
    boot_guard: Optional[str] = None,
) -> str:
    """生成 systemd 单元。

    ``boot_guard`` 是启动守卫的完整命令行（``install.py --boot-guard …``）：给了就写成
    ``ExecStartPre=-+…``——``+`` 让它以 root 跑（服务本身是 ``User=`` 选手账号），``-`` 让
    它失败也不挡住启动。

    **权限模型**：Agent 以**选手登录用户的身份**运行（而不是专用 syncoj 账号），
    因为代码与下发文件都在选手自己的桌面下，跨用户授权在现场很容易装成
    "服务起来了但什么都不传"。

    这带来一个直接后果：``ProtectHome=read-only`` 与 ``ProtectSystem=strict``
    会把家目录整个变成只读，Agent 就没法往桌面写东西了。所以：

    - **不设 ProtectHome**（Agent 本来就要读写自己的家目录）
    - ``ReadWritePaths=`` 里放**确实有理由写**的目录，且**每一条都带 ``-``**
      （下面 :func:`_writable_paths` 有完整理由）

    ``ProtectSystem=strict`` 仍然保留：它把 ``/usr``、``/etc``、``/boot`` 等
    系统目录全部只读，这才是这条指令的价值所在。

    ``deploy_root`` / ``scan_roots`` 两个参数**刻意不再写进单元**：它们是可选
    配置，真机上可能根本不存在，而 ``ReadWritePaths=`` 里只要有一条不存在的
    路径，systemd 就会在设沙箱时报 ``226/NAMESPACE``、服务永远起不来。真机上
    踩过一次：单元里有 ``/home/student/code``，而现场那台机器的选手目录不在
    那里。默认值 ``{desktop}`` / ``{desktop}/{player_no}`` 都在运行账号家目录之下，
    本来就被覆盖；写进来只会多一条可能踩雷的指令。参数保留只是为了调用方签名
    稳定（单元内容不再依赖它们）。

    ``unit_dir`` / ``helper_dir`` 是给 ``ReadWritePaths=`` 用的（远程卸载要在
    沙箱里删单元文件与辅助脚本，见 :func:`_writable_paths`）。不给就用默认值，
    这样测试里只关心 Agent 本体的用例不必凑这两个参数。
    """
    if unit_dir is None:
        unit_dir = Path("/etc/systemd/system")
    if helper_dir is None:
        helper_dir = HELPER_DIR
    writable = _writable_paths(
        prefix, state_dir, config_path.parent, Path(unit_dir), Path(helper_dir),
        home or home_of(run_user), sudoers_dir,
    )

    lines = [
        "[Unit]",
        "Description=SyncOJ Agent（选手端代码回收，无界面静默运行）",
        "After=network-online.target",
        "Wants=network-online.target",
        # 重启上限必须在 [Unit] 段。写在 [Service] 里的 StartLimit*Sec 会被
        # systemd 当成未知键**忽略**，于是"起不来"就变成无限重启（真机上刷到过
        # 第 28 次，日志和 CPU 都白烧）。放这里才能让它停下来等人看。
        "StartLimitIntervalSec=300",
        "StartLimitBurst=5",
        "",
        "[Service]",
        "Type=simple",
        # 必须走 run_agent.py 而不是 syncoj_agent/main.py：
        # main.py 用包内相对导入，当脚本直接执行会
        # ImportError: attempted relative import with no known parent package。
        # 而 -E 会忽略 PYTHONPATH，没法靠环境变量把包目录告诉解释器，
        # 所以只能靠启动器显式设置 sys.path。
        #
        # -E 忽略所有 PYTHON* 环境变量，-s 忽略 user site-packages：
        # 选手怎么 pip install 都污染不到 Agent
        ] + (["ExecStartPre=-+%s" % boot_guard] if boot_guard else []) + [
        "ExecStart=%s -E -s %s/%s/%s --config %s"
        % (
            python,
            _posix(prefix),
            CURRENT_LINK,
            LAUNCHER_NAME,
            _posix(config_path),
        ),
        "",
        "# ---- 静默 ----",
        "StandardOutput=null",
        "StandardError=journal",
        "",
        "# ---- 自愈 ----",
        # **always**（2026-11 起；曾经是 on-failure）：on-failure 的理由是"自卸载成功时
        # Agent 以 exit 0 退出，always 会把它拉起来、刷一堆找不到文件"。卸载改由 root 管理
        # 单元执行之后，它先 stop 再删，Agent 自己不再以 0 退出卸载 —— 那条理由没了。
        # 剩下的只有 always 的好处：任何意外的 0 退出也会被拉起来（考试中途 Agent 安静地
        # 不见了，是最难发现的那种故障）。"反复起不来"的上限仍是 [Unit] 段的
        # StartLimitIntervalSec/Burst，新版本起不来时由 ExecStartPre 的启动守卫回滚。
        #
        # 注意：`syncoj-agent-enroll.service`（provision 那个 oneshot）不带
        # Restart，规则与这里无关，别一起改。
        "Restart=always",
        "RestartSec=5",
        # 版本切换（自更新激活 / 启动守卫回滚）以专用退出码退出，要求 systemd
        # 拉起新版本：**不能是 0**（on-failure 不会重启正常退出 —— 曾经铺开一个
        # 版本就让整个机房停摆）。SuccessExitStatus 让它不显示 failed，
        # RestartForceExitStatus 保证它仍会重启。与 main.EXIT_RESTART 同值，
        # 由测试对账（安装器是单文件分发，不能 import Agent 包）。
        "SuccessExitStatus=%d" % AGENT_EXIT_RESTART,
        "RestartForceExitStatus=%d" % AGENT_EXIT_RESTART,
        "",
        "# ---- 权限隔离 ----",
        "User=%s" % run_user,
        # 刻意**不写 Group=**：systemd 会按 NSS 解析该账号的主组。写死
        # `Group=<账号名>` 会在"主组与账号不同名"的账号上撞 217/GROUP。
        #
        # NoNewPrivileges=yes 恢复（2026-11）：曾经为了让 Agent 能 `sudo` 跑自卸载
        # 脚本而关掉它 —— 而 systemd 245 上别的加固项（Restrict*、PrivateDevices…）
        # 对非 root 的 User= 会**隐式**打开它，那条 sudo 路本来就是死的。卸载与
        # 升级切换都改由 root 管理单元执行（render_admin_units），Agent 不再提权。
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        # strict 把 /usr /etc /boot 等系统目录全部只读 —— 这才是它的价值
        "ProtectSystem=strict",
        # 刻意**不设 ProtectHome**：Agent 以选手身份运行，本来就要读写自己的桌面。
        # 设成 read-only 会让它一个文件都写不出去，表现为"服务起来了但什么都不传"。
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectControlGroups=yes",
        "RestrictSUIDSGID=yes",
        "RestrictNamespaces=yes",
        "RestrictRealtime=yes",
        "RestrictAddressFamilies=AF_INET AF_INET6",
        "LockPersonality=yes",
        "",
        # 每一条都带 `-`：路径不存在时 systemd 跳过它，而不是报 226 让服务起不来
        "ReadWritePaths=%s" % " ".join(writable),
        "",
        "# ---- 资源限制 ----",
        "MemoryMax=200M",
        "MemoryHigh=160M",
        "CPUQuota=25%",
        "IOSchedulingClass=idle",
        "IOSchedulingPriority=7",
        "LimitNOFILE=1024",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ]
    return "\n".join(line for line in lines if line is not None)


def render_autostart(prefix: Path, config_path: Path, python: str) -> str:
    """桌面助手的自动启动项（设计 §7.12）。

    服务单元的沙箱里没有图形会话，而且程序起在里面会受 ``MemoryMax`` 限制、随 Agent
    重启被杀，所以“在选手桌面里打开”交给选手自己会话里的这个进程。每个账号登录都会
    起它，不是运行账号的它自己退出。
    """
    launcher = Path(prefix) / CURRENT_LINK / LAUNCHER_NAME
    command = '%s -E -s "%s" --config "%s" --desktop-session' % (
        python, _posix(launcher), _posix(config_path)
    )
    return "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        "Name=SyncOJ",
        "Exec=%s" % command,
        "NoDisplay=true",
        "X-GNOME-Autostart-enabled=true",
        "",
    ])


def render_admin_units(
    python: str,
    admin_script: Path,
    state_dir: Path,
    layout_args: List[str],
) -> Tuple[str, str]:
    """root 管理单元：``(<service 文本>, <path 文本>)``。

    Agent 以选手账号、``NoNewPrivileges=yes`` 运行，写不进 ``/opt/syncoj``，也不能
    提权。需要 root 的两件事 —— **切换已验签的升级**、**按管理端授权卸载** ——
    由它把请求写进 ``<状态目录>/handoff/request.json``，path 单元看到文件就触发这个
    oneshot：``install.py --admin-handoff``（就是安装器本身，放在
    ``/usr/lib/syncoj/``、升级不替换），按不可信输入读请求、自己再验一遍签名，
    然后走与装机 / 卸载完全相同的代码路径。没有 sudoers、没有辅助脚本。
    """
    request = _posix(Path(state_dir) / HANDOFF_DIRNAME / HANDOFF_REQUEST)
    service = "\n".join([
        "[Unit]",
        "Description=SyncOJ Agent 管理单元（以 root 处理 Agent 交来的升级 / 卸载请求）",
        "",
        "[Service]",
        "Type=oneshot",
        "ExecStart=%s -E -s %s --admin-handoff %s"
        % (python, _posix(admin_script), " ".join(layout_args)),
        "",
    ])
    path = "\n".join([
        "[Unit]",
        "Description=SyncOJ Agent 管理单元的触发器（看交接目录里有没有请求）",
        "",
        "[Path]",
        "PathExists=%s" % request,
        "Unit=%s" % ADMIN_UNIT_FILENAME,
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ])
    return service, path
