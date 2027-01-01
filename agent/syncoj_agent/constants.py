"""Agent 各模块共用的常量。"""

from __future__ import annotations

import os

#: 出错后的退避上限（限速、密钥被拒、协议错误等**非网络**错误）。
#: 连不上服务端不走它：见 ``_network_retry_delay``。
MAX_BACKOFF = 300.0

#: 连不上服务端时每轮等待的抖动上限（秒，另不超过基准间隔的 10%）。整间机房
#: 同时失联、又同时恢复时，别让 50 台在同一秒撞上来。
NETWORK_RETRY_JITTER = 3.0

#: "为切换版本而退出"的进程退出码（BSD ``EX_TEMPFAIL``）。
#:
#: 曾经这里是 ``exit 0``，而服务单元是 ``Restart=on-failure`` —— 正常退出不会被
#: 重新拉起：铺开一个版本后，所有机器激活、退出，然后**一直停着**直到重启机器。
#: 自动回滚之后也一样。非 0 退出码让**已经装好的**单元（不带下面两行）照样把
#: 新版本拉起来；新单元再用 ``SuccessExitStatus=`` 把它记成"正常"（不显示
#: failed）、用 ``RestartForceExitStatus=`` 保证重启。见 ``install.py:render_unit``。
EXIT_RESTART = 75

#: 事件积压上限，防止长时间离线导致内存里堆一堆事件
MAX_PENDING_EVENTS = 200

#: 连不上服务端时，每连续失败多少轮去局域网里问一次它在哪（**不封顶、不停**）。
#:
#: 攒够再问是因为"连不上"的常见原因不是地址变了（服务端重启、网线抖动、
#: Wi-Fi 重连都会连不上），而发现要往整个局域网广播。失联时按默认间隔
#: （``scan.interval``，默认 30 秒）重试，三轮约 90 秒一次：够排除抖动，50 台一起
#: 失联也只是每秒半个探测。
REDISCOVER_AFTER_FAILURES = 3

#: 连续连不上时，第 1 轮与之后每多少轮记一条 WARNING（其余记 DEBUG）。按默认 30 秒
#: 重试约 10 分钟一条 —— 不再拉长间隔之后，每轮一条会把日志刷满。
NETWORK_WARN_EVERY = 20

#: 连续多少个成功周期后才认为新版本可信、清掉回滚状态。
#: 不用"启动成功"作为判据 —— 起得来但一 tick 就崩的版本同样必须回滚。
HEALTHY_CYCLES_BEFORE_TRUST = 3

#: root 管理单元的交接目录（状态目录下）与请求 / 回执文件名，与 install.py 同名常量
#: 一致。Agent 以选手账号、NoNewPrivileges 运行，写不进 /opt/algogauge、也不能提权：
#: 切换已验签的升级、按授权卸载，都是把请求放到这里，由 root 管理单元
#: （install.py --admin-handoff）自己再验一遍后执行。曾经是 `sudo -n
#: self_uninstall.sh` —— systemd 245 上隐式的 NoNewPrivileges 让它必然失败。
HANDOFF_DIRNAME = "handoff"
#: 设了它就不自己切换版本、不自己数启动次数，一律走交接目录（Windows 的启动器会设）
HANDOFF_ONLY_ENV = "ALGOGAUGE_HANDOFF_ONLY"
#: 0.17.0 之前装的启动器设的是这个名字，自更新不换启动器
LEGACY_HANDOFF_ONLY_ENV = "SYNCOJ_HANDOFF_ONLY"

HANDOFF_REQUEST = "request.json"

HANDOFF_RESULT = "result.json"

MAX_HANDOFF_RESULT_BYTES = 64 * 1024

#: 一次性卸载令牌的长度上限（服务端签出来的只有几百字节）。
MAX_UNINSTALL_TOKEN_BYTES = 8 * 1024

#: 转交卸载授权之后多久内不再重写请求（秒）。令牌在每轮心跳里原样再来，不必每轮
#: 重写；但要**短于令牌有效期（15 分钟）**：曾经是 3600 秒，第一次没成，下一次
#: 再试时令牌早就过期了。
UNINSTALL_RETRY_SECONDS = 300.0

#: 升级包下载被打断后隔多久再下（秒），每次翻倍、到上限为止。
UPGRADE_RETRY_SECONDS = 60.0
UPGRADE_RETRY_MAX_SECONDS = 3600.0

#: 注册单元的单元名（root 身份跑一次注册的那个）。Agent **永远不自己注册** ——
#: 它以选手身份运行，读不到 root 只读的统一密钥；撞上去只会 PermissionError →
#: 退出 → 被 systemd 反复重启（真机上就这么卡住过）。所以没凭据时它只等这个
#: 单元把凭据放进来。
ENROLL_UNIT_NAME = "algogauge-agent-enroll.service"
#: 自更新不改单元：0.15.0 之前装、之后没重跑过安装命令的机器，单元还叫旧名字。提示要照着那台机器写
LEGACY_ENROLL_UNIT_NAME = "syncoj-agent-enroll.service"


def enroll_unit_name(unit_dir: str = "/etc/systemd/system") -> str:
    if os.path.exists(os.path.join(unit_dir, LEGACY_ENROLL_UNIT_NAME)):
        return LEGACY_ENROLL_UNIT_NAME
    return ENROLL_UNIT_NAME


#: “让注册马上再跑一次”的做法，写进日志与报错给现场照着敲
ENROLL_AGAIN_HINT = (
    'schtasks /run /tn "AlgoGauge Agent Enroll"（管理员；0.15.0 之前装的机器叫 "SyncOJ Agent Enroll"。不管它也会每 5 分钟自动重试）'
    if os.name == "nt"
    else "systemctl reset-failed %s; systemctl start %s" % (enroll_unit_name(), enroll_unit_name())
)

#: 等注册凭据的轮询间隔（秒）。一分钟足够及时，也不会刷日志。
REGISTRATION_POLL_SECONDS = 60.0

#: 每轮 tick 最多上报几个"当前不存在的扫描根"。
#:
#: 为什么要上限：这是给管理端"后台提示"用的，不是台账 —— 一个配错的
#: ``scan.roots`` 可能一次列几十条，全塞进每轮报文只会把它撑肥。超出的部分
#: 在本地日志里说明（运维要查全量在那儿查）。
SCAN_MISSING_MAX = 5

# --- 诊断回传（定期把现场留给服务端）--------------------------------------- #
#
# 机器一旦离线就什么都抓不到了，所以要在**健康的时候**就把现场留下：出事时
# 管理端看到的至少是"最后一份"。触发节奏三条：
#
# * 健康时每 10 分钟一份（``reason="periodic"``）；
# * 出错立即补一份（``reason="error"``），但两次之间至少隔 60 秒 —— 一次故障
#   里连着十轮失败，不该刷十份包（服务端也就只允 60 秒一份）；
# * 服务端在 tick 里下 ``diagnostics_request=true``（管理端的按钮）→ 一份
#   ``reason="manual"``。
#
# 上传失败**绝不影响心跳**（只记 DEBUG，连续多次才 WARNING），见
# :meth:`Agent._maybe_send_diagnostics`。
DIAGNOSTICS_PERIOD_SECONDS = 600.0

DIAGNOSTICS_MIN_INTERVAL_SECONDS = 60.0

#: 连续失败到第几个周期才去催"出错包"
DIAGNOSTICS_ERROR_CONSECUTIVE_FAILURES = 2

#: 上传连续失败到第几次才升到 WARNING（之后每 10 次再提一次，避免刷屏）
DIAGNOSTICS_WARN_AFTER_FAILURES = 3

#: **整轮看门狗**的下限（秒）。
#:
#: 真正的保命符：任何一次阻塞调用（socket 读、文件系统、网络盘上的 ``os.utime``）
#: 都不允许让心跳停摆超过这个时间。它比"给每个调用都加超时"可靠 —— 不用去
#: 穷举所有阻塞点。
#:
#: 取值 ``max(120, request_timeout * 3)``：单次控制面请求最多 30 秒，撞上长连接
#: 竞态时最多重试两次 → 90 秒，再留 30 秒余量。**升级切换那一段会临时放宽**
#: （见 ``Agent._watchdog_paused``）：下载上百 MB 的包、切软链、交给 systemd
#: 重启，本来就该花更久，拿"单轮 120 秒"去掐它是误伤。
WATCHDOG_MIN_SECONDS = 120.0

#: 一轮里下载最多花多久。到点保留分片、下一轮接着续（不算失败）。下载在整轮看门狗
#: **之外**计时：曾经下载跑在 120 秒的整轮看门狗里，50 台同时拉几百 MB 的测试数据时
#: 每轮只有 120 秒的数据有效，超时后还要把剩下的响应体读完再扔掉。
DOWNLOAD_ROUND_SECONDS = 300.0

#: 一轮最多报多少个"超过大小上限"的文件（服务端的形状上限是 1000）
SCAN_OVERSIZE_MAX = 200
