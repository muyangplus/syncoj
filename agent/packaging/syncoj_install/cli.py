"""命令行入口。"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import List, Optional, Type

from .constants import (
    DEFAULT_ADMIN_DIR, DEFAULT_BOOTSTRAP_KEY_FILE, DEFAULT_CONFIG_DIR, DEFAULT_DEPLOY_ROOT,
    DEFAULT_PREFIX, DEFAULT_SCAN_PREFIX, DEFAULT_SCAN_ROOT, DEFAULT_STATE_DIR, DEFAULT_UNIT_DIR,
    EXIT_ERROR, EXIT_OK,
)
from .helper import HELPER_DIR, SUDOERS_PATH
from .installer import Installer
from .pack import AGENT_PACKAGE_DIR, running_archive
from .report import InstallError, Reporter


# --------------------------------------------------------------------------- #
# 命令行
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install.py",
        description="算衡 Agent 幂等安装器（三个入口共用同一份逻辑）",
    )
    parser.add_argument("--version", action="store_true", help="打印安装器版本后退出")

    source = parser.add_argument_group("安装包来源（四选一）")
    source.add_argument("--bundle", help="本地 tar.gz 安装包（离线安装）")
    source.add_argument("--download-url", help="下载安装包的 URL（在线自举）")
    source.add_argument(
        "--from-server",
        action="store_true",
        help=(
            "直接从服务端拿**当前已铺开**的 Agent 版本（装机入口，不鉴权）。"
            "地址取 --server；不给 --server 时会去局域网里找（那时必须给 "
            "--public-key 才能验证应答）。有公钥就验签，没有就只验 sha256 并如实警告。"
        ),
    )
    source.add_argument("--from-dir", help="已解开的 Agent 目录（镜像预装）")
    source.add_argument("--sha256", default="", help="安装包 sha256，用于完整性校验")

    config = parser.add_argument_group("配置")
    config.add_argument(
        "--server",
        help=(
            "服务端地址，如 https://10.0.0.1:8443。**通常不用传**：安装包里内嵌了"
            "服务端自己写的地址；包没带的话会先在局域网里问一次（应答要验签）。"
            "传了就完全听这个。"
        ),
    )
    config.add_argument(
        "--no-discover",
        action="store_true",
        help="跳过局域网发现。包内地址与 --server 都没有时就直接用默认值并警告。",
    )
    config.add_argument(
        "--discover-address",
        default=None,
        help="直接问这个地址而不是广播（有些交换机禁广播）。",
    )
    config.add_argument(
        "--discover-timeout",
        type=float,
        default=1.5,
        help="等发现应答的秒数，默认 1.5。",
    )
    config.add_argument(
        "--bootstrap-key",
        help=(
            "镜像统一注册密钥（algogauge-server bootstrap-key issue 签发的）。"
            "写入 <config-dir>/bootstrap.key（0600，属主 root），"
            "并装上开机注册单元。**这是唯一的注册方式** —— 已经是密钥的"
            "机器不必再传一遍，省略它不会影响已有的密钥。"
        ),
    )
    config.add_argument(
        "--bootstrap-key-file",
        default=None,
        help=(
            "从文件读统一注册密钥。不指定时，如果正从源码仓库里跑，会自动用 "
            "<仓库>/.key/bootstrap.key（algogauge-server init 生成的位置）；"
            "都不是就与从前一样（不写密钥）。--bootstrap-key 优先于它。"
        ),
    )
    config.add_argument(
        "--scan-root",
        default=DEFAULT_SCAN_ROOT,
        help="选手代码目录；支持 {desktop} 与 {player_no} 占位符，多个用逗号分隔"
        "（默认 %s）" % DEFAULT_SCAN_ROOT,
    )
    config.add_argument(
        "--scan-prefix",
        default=DEFAULT_SCAN_PREFIX,
        help="上报路径前缀：none=不加（默认）、auto=取根目录名、其他字面量",
    )
    config.add_argument(
        "--deploy-root",
        default=DEFAULT_DEPLOY_ROOT,
        help="下发文件落地根目录；支持 {desktop} 占位符（默认 %s）" % DEFAULT_DEPLOY_ROOT,
    )
    config.add_argument("--ca-file", default="", help="自签 CA 证书路径")
    config.add_argument("--insecure", action="store_true",
                        help="不校验服务端证书（仅调试用，会让中间人读走凭据）")
    config.add_argument("--force-config", action="store_true",
                        help="覆盖已存在的 agent.ini（默认保留教师的手工修改）")

    upgrade = parser.add_argument_group("自更新")
    upgrade.add_argument("--upgrade-mode", default=None, choices=["off", "stage", "apply"],
                         help="apply=下载并自动切换（默认）、stage=只下载验签、off=不自动升级；"
                              "显式给的值优先于包内/台账里的升级策略")
    upgrade.add_argument("--public-key", default="", help="发布签名公钥路径")

    layout = parser.add_argument_group("布局（测试与定制用）")
    layout.add_argument("--prefix", default=str(DEFAULT_PREFIX))
    layout.add_argument("--config-dir", default=str(DEFAULT_CONFIG_DIR))
    layout.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    layout.add_argument("--unit-dir", default=DEFAULT_UNIT_DIR)
    layout.add_argument(
        "--admin-dir", default=None,
        help="root 管理单元的代码目录（默认 %s；测试与定制用）" % DEFAULT_ADMIN_DIR,
    )
    layout.add_argument(
        "--admin-handoff", action="store_true",
        help="（由 root 管理单元调用）处理 Agent 放在交接目录里的升级 / 卸载请求",
    )
    layout.add_argument(
        "--boot-guard", action="store_true",
        help="（由 Agent 单元的 ExecStartPre=+ 调用）启动计数，新版本反复起不来就切回上一版",
    )
    layout.add_argument(
        "--recover-relocation", action="store_true",
        help="（开机时由恢复单元调用）处理断在中间的目录搬迁：退回旧目录，或删完旧目录",
    )
    layout.add_argument(
        "--helper-dir", default=None,
        help="远程卸载辅助脚本目录（默认 %s；测试与定制用）" % HELPER_DIR,
    )
    layout.add_argument(
        "--sudoers-path", default=None,
        help="远程卸载 sudoers 规则文件（默认 %s；测试与定制用）" % SUDOERS_PATH,
    )
    layout.add_argument(
        "--user",
        default=None,
        help=(
            "Agent 以哪个账号运行。**默认就是跑安装的那个人**（sudo 时为 SUDO_USER，"
            "否则为当前用户）—— 因为选手桌面在他的家目录下；以 root 跑安装时必须"
            "显式给出（拒绝默认成 root）。显式指定一个不存在的系统账号时才会创建"
            "它；卸载只删这种“安装器建的”账号。"
        ),
    )
    layout.add_argument("--python", default="", help="Agent 使用的 python3 路径")

    behaviour = parser.add_argument_group("行为")
    behaviour.add_argument("--dry-run", action="store_true", help="只打印计划，不做任何改动")
    behaviour.add_argument("--quiet", action="store_true")
    behaviour.add_argument("--skip-user", action="store_true", help="不创建系统用户")
    behaviour.add_argument("--skip-service", action="store_true", help="不碰 systemd")
    behaviour.add_argument("--skip-python-check", action="store_true")

    removal = parser.add_argument_group("卸载")
    removal.add_argument(
        "--uninstall",
        action="store_true",
        help=(
            "卸载 Agent：停掉并删除两个 systemd 单元，删除安装/配置/状态目录，"
            "最后删除运行用户。默认**全卸**（不可逆，会删掉本机凭据）。"
        ),
    )
    removal.add_argument(
        "--yes",
        action="store_true",
        help="确认卸载。stdin 不是终端（比如 curl | sh）时**必须**显式加上。",
    )
    removal.add_argument("--keep-user", action="store_true", help="卸载时保留运行用户")
    removal.add_argument(
        "--keep-state",
        action="store_true",
        help="卸载时保留状态目录（日志也在这里，要复盘就先拷贝）",
    )
    return parser


def resolve_bootstrap_key(options: argparse.Namespace, report: Reporter) -> Optional[str]:
    """定出这次该写进机器的统一注册密钥；没有就返回 ``None``。

    优先级：``--bootstrap-key``（明文，最高）> ``--bootstrap-key-file`` >
    ``<仓库>/.key/bootstrap.key``（存在才用）> 没有。

    这里只解决**显式/仓库**来源；机器上已有的那份与安装包内附带的
    ``bootstrap.key`` 由 :meth:`Installer.install_bootstrap_key` 接着往下找，
    整体顺序是"显式 > 机器上已有 > 包内附带"，且**全部都是本地来源**。

    最后那条默认值是这次改动里唯一"行为变了"的地方，所以它有两个约束：
    直接传明文仍然完全优先；不在源码仓库里跑（安装器被拷进镜像/安装包之后
    ``REPO_ROOT`` 就指着别处了）时那个路径**根本不存在**，于是行为和以前一样。

    读文件失败**不**当成致命错误：装机现场最常见的场景是密钥文件还没放好，
    这时正确的结果是"装好了但没有密钥、下次补一个"，而不是整个安装中断。
    """
    if options.bootstrap_key:
        return options.bootstrap_key.strip()

    path: Optional[Path] = None
    if options.bootstrap_key_file:
        path = Path(options.bootstrap_key_file).expanduser()
    elif DEFAULT_BOOTSTRAP_KEY_FILE.is_file():
        path = DEFAULT_BOOTSTRAP_KEY_FILE
        report.note("统一密钥取自仓库默认位置 %s（可用 --bootstrap-key-file 覆盖）"
                    % path)

    if path is None:
        return None

    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        report.warn("读取统一密钥文件失败：%s（%s）" % (path, exc))
        return None

    if not raw:
        report.warn("统一密钥文件是空的：%s" % path)
        return None
    return raw


def main(argv: Optional[List[str]] = None) -> int:
    # 钉死 umask：安装器以 root 跑，建出来的 /opt/algogauge、/etc/algogauge、/usr/lib/algogauge
    # 只在少数地方显式 chmod，其余靠 umask。调用方的 umask 可能是 0（docker exec、
    # 某些镜像构建器、cloud-init）—— 在 systemd 245 容器冒烟里实测装出来的是 0777，
    # 选手能替换 root 管理单元信任的公钥与代码，等于提权。进程内调用（测试）结束后还原。
    previous = os.umask(0o022)
    try:
        return _main(argv)
    finally:
        os.umask(previous)


def _provision(argv: List[str]) -> int:
    """``--provision``：注册单元以 root 跑的入口，参数原样交给自带的 Agent 代码。"""
    if running_archive() is None:
        # 从源码目录跑：Agent 包在 agent/ 下；打成单文件后它就在同一个 zip 里
        sys.path.insert(0, str(AGENT_PACKAGE_DIR.parent))
    from syncoj_agent.main import main as agent_main

    return agent_main(argv)


def _installer_class() -> "Type[Installer]":
    if os.name != "nt":
        return Installer
    from .windows import WindowsInstaller

    return WindowsInstaller


def _main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--provision" in argv:
        return _provision(argv)
    args = build_parser().parse_args(argv)

    if args.version:
        print("AlgoGauge installer 1.0")
        return EXIT_OK

    installer_class = _installer_class()
    report = Reporter(dry_run=args.dry_run, quiet=args.quiet)

    if args.boot_guard:
        # 由 Agent 单元的 ExecStartPre=+ 以 root 调用：**永远**返回 0，绝不挡住服务启动
        try:
            return installer_class(args, report).boot_guard()
        except Exception as exc:  # noqa: BLE001 - 守卫自己出错也不能让服务起不来
            print("启动守卫出错（忽略，照常启动）：%s" % exc, file=sys.stderr)
            return EXIT_OK

    if args.admin_handoff:
        # 不读命令行 / 默认位置的注册密钥：升级沿用机器上已有的那把
        args.bootstrap_key = None
        installer = installer_class(args, report)
        try:
            return installer.admin_handoff()
        except InstallError as exc:
            print("\n管理单元处理失败：%s" % exc, file=sys.stderr)
            return EXIT_ERROR

    if args.recover_relocation:
        try:
            installer_class(args, report).resume_relocation()
            return EXIT_OK
        except (InstallError, OSError) as exc:
            print("\n恢复目录失败：%s" % exc, file=sys.stderr)
            return EXIT_ERROR

    if args.uninstall:
        installer = installer_class(args, report)
        try:
            return installer.uninstall()
        except InstallError as exc:
            print("\n卸载失败：%s" % exc, file=sys.stderr)
            return EXIT_ERROR
        except KeyboardInterrupt:  # pragma: no cover
            print("\n已中断", file=sys.stderr)
            return EXIT_ERROR

    args.bootstrap_key = resolve_bootstrap_key(args, report)
    installer = installer_class(args, report)

    try:
        return installer.run()
    except InstallError as exc:
        print("\n安装失败：%s" % exc, file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:  # pragma: no cover
        print("\n已中断", file=sys.stderr)
        return EXIT_ERROR
