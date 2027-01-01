"""对外访问令牌：给出题工作台、成绩分析这类外部程序用（docs/reference/integration-api.md）。

与管理员会话是两种凭据。令牌能调哪些接口只看 :data:`ACTIONS`：键是处理函数名，值写明要哪项权限、怎样判断
场次范围、要不要先预演再确认。不在表里的一律 403，其中故意不开放的列在 :data:`CLOSED` 并写明原因；
``tests/test_token_permissions.py`` 保证每个管理端接口都归了类。

库里只存 SHA-256；每次使用（含被拒的）都写审计日志。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional

from sqlalchemy import select

from ..errors import ApiError
from ..models import (
    AccessToken,
    AccessTokenContest,
    Admin,
    Asset,
    DeploySchedule,
    DeployTask,
    EventLog,
    MachineCleanup,
    Player,
    Problem,
    SourceFile,
    utcnow,
)
from ..security import hash_token, new_token

__all__ = [
    "ACTIONS", "ALL_CONTESTS_ONLY", "Action", "CATEGORY", "CLOSED", "INTEGRATION_API_VERSION", "PERMISSIONS",
    "PREFIX", "TokenCaller", "adopt_contest", "authorize", "contest_ids_of", "is_access_token",
    "join_permissions", "new_raw", "note_outcome", "permissions_of",
]

#: 令牌前缀：一眼认得出是什么（泄漏扫描、日志排查），服务端也据此把它和管理员会话分开
PREFIX = "algogauge_"
#: 0.17.0 之前签发的令牌用的前缀。库里只有哈希，没法替人改名，一直认到它们过期或被吊销
LEGACY_PREFIX = "syncoj_"
#: 对外稳定接口的版本，``/healthz`` 里报
INTEGRATION_API_VERSION = 1
CATEGORY = "access_token"

#: 签发时可选的权限 → 给人看的说法。加权限之前签发的令牌都是 ``import``。
#: 只增加，不改名，不扩大已有权限的范围：已经签发的令牌能做的事不能变多
PERMISSIONS = {
    "import": "导入题目",
    "read_results": "读成绩和代码",
    "read_submissions": "读评测明细、回收的文件和查重",
    "read_contests": "查看场次准备情况",
    "manage_contests": "新建和修改场次",
    "manage_problems": "管理题目",
    "export_problems": "导出题面和测试数据",
    "read_rosters": "查看名单库",
    "manage_players": "管理名单和选手",
    "manage_files": "下发文件",
    "run_judge": "运行评测和查重",
    "edit_scores": "修改成绩和补交代码",
    "publish_scores": "公布和撤回成绩",
    "read_machines": "查看考试机",
    "manage_machines": "管理考试机",
    "manage_judges": "管理评测机",
    "delete_data": "删除场次和代码",
    "read_logs": "查看日志",
    "read_system": "查看系统状态和设置",
    "manage_system": "修改运行设置和备份",
}
#: 管的东西不属于某一场的权限：只有“全部场次”的令牌能有
ALL_CONTESTS_ONLY = frozenset({
    "read_rosters", "read_machines", "manage_machines", "manage_judges", "read_system", "manage_system",
})


@dataclass(frozen=True)
class Action:
    """令牌能调的一个接口。"""

    #: 审计日志里的说法
    label: str
    #: 要哪项权限；None = 哪种令牌都行
    permission: Optional[str]
    #: 怎样判断场次范围：``contest`` 看路径里的 contest_id；``none`` 不用判断（处理函数自己筛）；
    #: ``all`` 只给“全部场次”的令牌；其余是路径参数名，先查出那个对象属于哪一场
    scope: str = "contest"
    #: 先预演再确认：``always`` 每次都要；``live`` 只在处理函数认为影响正在进行的比赛等情况时要；空 = 不要
    confirm: str = ""


#: 场次范围按对象查：路径参数名 → 由它的 id 查所属场次
_OWNERS = {
    "problem_id": lambda value: select(Problem.contest_id).where(Problem.id == value),
    "player_id": lambda value: select(Player.contest_id).where(Player.id == value),
    "file_id": lambda value: select(Player.contest_id).join(
        SourceFile, SourceFile.player_id == Player.id).where(SourceFile.id == value),
    "asset_id": lambda value: select(Asset.contest_id).where(Asset.id == value),
    "task_id": lambda value: select(DeployTask.contest_id).where(DeployTask.id == value),
    "schedule_id": lambda value: select(DeploySchedule.contest_id).where(DeploySchedule.id == value),
    "cleanup_id": lambda value: select(Player.contest_id).join(
        MachineCleanup, MachineCleanup.player_id == Player.id).where(MachineCleanup.id == value),
}

ACTIONS: Dict[str, Action] = {
    "list_contests": Action("列出场次", None, "none"),
    "get_own_token": Action("查询令牌自己", None, "none"),
    "judge_import_preview": Action("预览导入", "import"),
    "judge_import_apply": Action("确认导入", "import"),
    # 读成绩和代码：随 0.15.0 发布，范围不再扩大
    "score_matrix": Action("读成绩表", "read_results"),
    "list_players": Action("读选手名单", "read_results"),
    "list_source_versions": Action("读代码版本", "read_results"),
    "download_source_version": Action("读代码原文", "read_results"),
    # 读评测明细、回收的文件和查重
    "score_progress": Action("读交题进度", "read_submissions"),
    "contest_score_stats": Action("读成绩统计", "read_submissions"),
    "roster_scores": Action("读多场汇总", "read_submissions", "all"),
    "list_judge_runs": Action("读评测记录", "read_submissions"),
    "get_judge_run": Action("读评测记录明细", "read_submissions"),
    "list_judge_tasks": Action("读评测任务", "read_submissions"),
    "get_judge_task": Action("读评测任务明细", "read_submissions"),
    "get_judge_task_source": Action("读评测任务的代码", "read_submissions"),
    "builtin_judge_progress": Action("读评测进度", "read_submissions"),
    "diff_source_versions": Action("对比代码版本", "read_submissions"),
    "list_files": Action("列出回收的文件", "read_submissions"),
    "download_source_file": Action("下载回收的文件", "read_submissions", "file_id"),
    "export_source_files": Action("打包导出代码", "read_submissions"),
    "similarity_status": Action("读查重状态", "read_submissions"),
    "list_similarity_pairs": Action("读查重结果", "read_submissions"),
    "get_similarity_pair": Action("读查重明细", "read_submissions"),
    # 查看场次准备情况
    "list_problems": Action("列出题目", "read_contests"),
    "match_problem_path": Action("试算归题", "read_contests"),
    "list_problem_files": Action("列出题面和附件", "read_contests", "problem_id"),
    "list_assets": Action("列出下发文件", "read_contests"),
    "list_deploys": Action("列出下发任务", "read_contests"),
    "get_deploy": Action("读下发任务", "read_contests", "task_id"),
    "list_deploy_schedules": Action("列出定时下发", "read_contests"),
    "contest_preflight": Action("读考前检查", "read_contests"),
    "contest_seats": Action("读座位图", "read_contests"),
    "contest_cleanup": Action("读清理进度", "read_contests"),
    "score_publication": Action("读公布状态", "read_contests"),
    "list_std_verify": Action("读验题结果", "read_contests"),
    # 新建和修改场次
    "create_contest": Action("新建场次", "manage_contests", "none"),
    "update_contest": Action("修改场次", "manage_contests", confirm="live"),
    "clone_contest": Action("复制场次", "manage_contests"),
    "archive_contest": Action("归档场次", "manage_contests"),
    "unarchive_contest": Action("取消归档", "manage_contests"),
    # 管理题目
    "import_problems": Action("登记题目", "manage_problems", confirm="live"),
    "update_problem": Action("修改题目", "manage_problems", "problem_id", "live"),
    "delete_problem": Action("删除题目", "manage_problems", "problem_id", "always"),
    "clear_problems": Action("批量删除题目", "manage_problems", confirm="always"),
    "copy_problems_from": Action("从其他场次选题", "manage_problems", confirm="live"),
    "set_problem_judge": Action("修改评测设置", "manage_problems", "problem_id", "live"),
    "upload_testdata": Action("上传数据包", "manage_problems", "problem_id", "live"),
    "delete_testdata": Action("删除数据包", "manage_problems", "problem_id", "always"),
    "upload_std": Action("上传标程", "manage_problems", "problem_id", "live"),
    "delete_std": Action("删除标程", "manage_problems", "problem_id", "always"),
    "delete_problem_file": Action("删除题面或附件", "manage_problems", "problem_id", "always"),
    # 导出题面和测试数据
    "judge_export_preview": Action("预览导出", "export_problems"),
    "judge_export": Action("导出题目", "export_problems"),
    "judge_export_problem": Action("导出单题", "export_problems", "problem_id"),
    "download_testdata": Action("下载数据包", "export_problems", "problem_id"),
    "download_problem_file": Action("下载题面或附件", "export_problems", "problem_id"),
    # 名单库
    "list_rosters": Action("列出名单", "read_rosters", "all"),
    "get_roster": Action("读名单", "read_rosters", "all"),
    # 管理名单和选手
    "import_players": Action("导入选手", "manage_players"),
    "update_player": Action("修改选手", "manage_players", "player_id", "live"),
    "delete_player": Action("删除选手", "manage_players", "player_id", "always"),
    "clear_players": Action("清空选手", "manage_players", confirm="always"),
    "set_player_extension": Action("给选手延时", "manage_players", "player_id", "live"),
    "create_roster": Action("新建名单", "manage_players", "all"),
    "update_roster": Action("修改名单", "manage_players", "all"),
    "delete_roster": Action("删除名单", "manage_players", "all", "always"),
    "import_roster_entries": Action("导入名单条目", "manage_players", "all"),
    "update_roster_entry": Action("修改名单条目", "manage_players", "all"),
    "delete_roster_entry": Action("删除名单条目", "manage_players", "all", "always"),
    "clear_roster_entries": Action("清空名单条目", "manage_players", "all", "always"),
    "apply_roster_to_contest": Action("应用名单", "manage_players", confirm="live"),
    # 下发文件
    "upload_asset": Action("上传下发文件", "manage_files", confirm="live"),
    "create_text_asset": Action("新建文本文件", "manage_files"),
    "get_asset_text": Action("读文本文件", "manage_files"),
    "save_asset_text": Action("修改文本文件", "manage_files", confirm="live"),
    "get_asset_zip_password": Action("查压缩包有没有密码", "manage_files"),
    "set_asset_zip_password": Action("给文件打密码", "manage_files", confirm="live"),
    "rename_asset": Action("下发文件改名", "manage_files", "asset_id"),
    "delete_asset": Action("删除下发文件", "manage_files", "asset_id", "always"),
    "create_deploy": Action("下发文件", "manage_files", confirm="always"),
    "cancel_deploy": Action("取消下发", "manage_files", "task_id"),
    "retry_deploy": Action("重试下发", "manage_files", "task_id"),
    "delete_deploy": Action("删除下发记录", "manage_files", "task_id", "always"),
    "create_deploy_schedule": Action("定时下发", "manage_files", confirm="always"),
    "delete_deploy_schedule": Action("撤销定时下发", "manage_files", "schedule_id", "always"),
    "restore_code": Action("恢复代码", "manage_files", "player_id", "always"),
    # 运行评测和查重
    "queue_builtin_judge": Action("排评测", "run_judge"),
    "cancel_builtin_judge": Action("取消评测", "run_judge"),
    "set_auto_judge": Action("设置自动评测", "run_judge"),
    "rescan_judge_results": Action("重扫成绩", "run_judge"),
    "queue_std_verify": Action("标程验题", "run_judge"),
    "start_similarity": Action("开始查重", "run_judge"),
    # 修改成绩和补交代码
    "set_judge_score": Action("录入成绩", "edit_scores", confirm="always"),
    "clear_judge_score": Action("清除一条成绩", "edit_scores", confirm="always"),
    "clear_judge_runs": Action("清空成绩", "edit_scores", confirm="always"),
    "adopt_judge_task": Action("采用历史版本成绩", "edit_scores", confirm="always"),
    "preview_score_import": Action("预览导入成绩", "edit_scores"),
    "import_scores": Action("导入成绩", "edit_scores", confirm="always"),
    "preview_manual_submit": Action("预览补交代码", "edit_scores"),
    "submit_manual_code": Action("补交代码", "edit_scores", confirm="always"),
    # 公布和撤回成绩
    "publish_scores": Action("公布成绩", "publish_scores", confirm="always"),
    "withdraw_scores": Action("撤回成绩", "publish_scores", confirm="always"),
    # 考试机
    "announce_status": Action("读通告状态", "read_machines", "all"),
    "list_pending_machines": Action("列出待配对机器", "read_machines", "all"),
    "list_clone_alerts": Action("读克隆告警", "read_machines", "all"),
    "list_bound_machines": Action("列出已配对机器", "read_machines", "all"),
    "list_agents": Action("列出本场机器", "read_machines", "all"),
    "binding_suggestions": Action("读配对建议", "read_machines", "all"),
    "get_agent_diagnostics": Action("读诊断包", "read_machines", "all"),
    "list_action_machines": Action("读远程操作状态", "read_machines", "all"),
    "list_machine_apps": Action("列出可启动的程序", "read_machines", "all"),
    "announce_now": Action("召集机器", "manage_machines", "all"),
    "bind_machine_by_code": Action("按配对码配对", "manage_machines", "all"),
    "bind_machine_by_id": Action("按机器配对", "manage_machines", "all"),
    "rebind_agent": Action("改派机器", "manage_machines", "all", "always"),
    "unbind_agent": Action("解除配对", "manage_machines", "all", "always"),
    "set_agent_contest": Action("指定机器的场次", "manage_machines", "all", "always"),
    "revoke_agent": Action("作废机器", "manage_machines", "all", "always"),
    "revoke_pending_machine": Action("移除待配对机器", "manage_machines", "all", "always"),
    "clear_pending_machines": Action("清空待配对机器", "manage_machines", "all", "always"),
    "preview_roster_match": Action("预览按姓名匹配", "manage_machines", "all"),
    "apply_roster_match": Action("应用按姓名匹配", "manage_machines", "all", "always"),
    "request_machine_action": Action("远程操作", "manage_machines", "all", "always"),
    "request_agent_diagnostics": Action("要诊断包", "manage_machines", "all"),
    "uninstall_agent": Action("卸载考试机程序", "manage_machines", "all", "always"),
    # 评测机
    "set_judge_service": Action("开关评测服务", "manage_judges", "all"),
    "update_judge_worker": Action("修改评测机", "manage_judges", "all"),
    "stop_judge_worker": Action("停止评测机", "manage_judges", "all"),
    "restart_judge_worker": Action("重启评测机", "manage_judges", "all"),
    "manage_judge_environment": Action("管理评测环境", "manage_judges", "all", "always"),
    "uninstall_judge_worker": Action("卸载评测机", "manage_judges", "all", "always"),
    "delete_judge_worker": Action("吊销评测机", "manage_judges", "all", "always"),
    "local_judge_start": Action("启动本机评测机", "manage_judges", "all"),
    "local_judge_stop": Action("停止本机评测机", "manage_judges", "all"),
    # 删除场次和代码
    "delete_contest": Action("删除场次", "delete_data", confirm="always"),
    "delete_source_file": Action("删除代码记录", "delete_data", "file_id", "always"),
    "clear_source_files": Action("清理代码记录", "delete_data", confirm="always"),
    "start_cleanup": Action("清理考试机", "delete_data", confirm="always"),
    "cancel_cleanup": Action("取消清理", "delete_data", confirm="always"),
    "allow_cleanup": Action("同意丢弃文件", "delete_data", "cleanup_id", "always"),
    # 日志
    "list_events": Action("读场次日志", "read_logs"),
    "list_all_events": Action("读全部日志", "read_logs", "all"),
    # 系统
    "judge_service_status": Action("读评测服务状态", "read_system", "all"),
    "list_judge_workers": Action("列出评测机", "read_system", "all"),
    "local_judge_status": Action("读本机评测机状态", "read_system", "all"),
    "list_backups": Action("列出备份", "read_system", "all"),
    "get_runtime_settings": Action("读运行参数", "read_system", "all"),
    "get_machine_config": Action("读云控配置", "read_system", "all"),
    "get_player_page": Action("读考生页设置", "read_system", "all"),
    "get_notify_settings": Action("读通知设置", "read_system", "all"),
    "list_releases": Action("列出考试机程序版本", "read_system", "all"),
    "release_source": Action("读考试机程序源码状态", "read_system", "all"),
    "get_update": Action("读更新状态", "read_system", "all"),
    "get_changelog": Action("读更新日志", "read_system", "all"),
    "check_update": Action("检查更新", "read_system", "all"),
    "get_support_info": Action("读诊断信息", "read_system", "all"),
    "create_backup": Action("立即备份", "manage_system", "all"),
    "save_backup_settings": Action("修改备份设置", "manage_system", "all", "always"),
    "update_runtime_settings": Action("修改运行参数", "manage_system", "all"),
    "update_machine_config": Action("修改云控配置", "manage_system", "all", "always"),
    "save_player_page": Action("修改考生页设置", "manage_system", "all", "always"),
    "test_notify": Action("发测试通知", "manage_system", "all"),
}

_LOGIN = "登录和账号：一枚令牌不能换成更大的权限"
_TOKENS = "令牌不能管理令牌"
_WORKBENCH = "改的是让出题人复制运行的命令"
_CREDENTIAL = "会签发或管理另一种长期凭据"
_INSTALL = "等于在服务端或全部考试机上安装程序"
#: 故意不对令牌开放的管理端接口 → 原因
CLOSED: Dict[str, str] = {
    "login": _LOGIN, "login_key": _LOGIN, "sealed_login": _LOGIN, "logout": _LOGIN, "me": _LOGIN,
    "health": "探活用不要令牌的 /healthz", "list_devices": _LOGIN, "remove_device": _LOGIN,
    "change_password": _LOGIN,
    "list_access_tokens": _TOKENS, "issue_access_token": _TOKENS, "revoke_access_token": _TOKENS,
    "get_workbench_settings": _WORKBENCH, "update_workbench_settings": _WORKBENCH,
    "create_judge_worker": _CREDENTIAL, "list_bootstrap_keys": _CREDENTIAL, "issue_bootstrap_key": _CREDENTIAL,
    "revoke_bootstrap_key": _CREDENTIAL, "delete_bootstrap_key": _CREDENTIAL,
    "build_release": _INSTALL, "upload_release": _INSTALL, "rollout_release": _INSTALL, "yank_release": _INSTALL,
    "update_release": _INSTALL, "delete_release": _INSTALL, "save_update_settings": _INSTALL,
    "install_update": _INSTALL,
    "save_notify_settings": "含机器人密钥，也能把通知改发到别处",
    "clear_events": "会抹掉令牌的调用记录",
}


@dataclass(frozen=True)
class TokenCaller:
    id: int
    name: str
    #: 限定的场次；None = 全部
    contest_ids: Optional[List[int]]
    #: 这次调用在审计日志里的那一行，失败时补上结果（:func:`note_outcome`）
    event_id: int = 0


def new_raw(nbytes: int = 32) -> str:
    return PREFIX + new_token(nbytes)


def is_access_token(raw: str) -> bool:
    return raw.startswith((PREFIX, LEGACY_PREFIX))


def join_permissions(permissions: Iterable[str]) -> str:
    """权限集合 → 库里的写法（逗号分隔，顺序固定）。"""
    wanted = set(permissions)
    return ",".join(name for name in PERMISSIONS if name in wanted)


def permissions_of(token: AccessToken) -> List[str]:
    """令牌的权限。库里有不认识的（新版本签发后又退回旧版）就忽略，不会因此多出权限。"""
    have = (token.permissions or "").split(",")
    return [name for name in PERMISSIONS if name in have]


def contest_ids_of(session, token: AccessToken) -> Optional[List[int]]:
    """限定的场次 id；None = 全部。限定的场次都删掉之后是空列表（什么都不能碰），不会变成全部。"""
    if token.all_contests:
        return None
    return sorted(session.execute(
        select(AccessTokenContest.contest_id).where(AccessTokenContest.token_id == token.id)
    ).scalars())


def adopt_contest(session, caller: TokenCaller, contest_id: int, name: str) -> None:
    """令牌新建或复制出来的场次：限定场次的令牌自动加进自己的范围，别的令牌不受影响。"""
    if caller.contest_ids is not None:
        session.add(AccessTokenContest(token_id=caller.id, contest_id=contest_id))
    session.add(EventLog(
        level="info", category=CATEGORY, contest_id=contest_id,
        message="访问令牌 #%d「%s」建了场次 #%d「%s」" % (caller.id, caller.name, contest_id, name),
    ))


def _id_of(params: Mapping[str, Any], name: str) -> Optional[int]:
    value = str(params.get(name) or "")
    return int(value) if value.isascii() and value.isdigit() and len(value) < 19 else None


#: 审计日志里怎么称呼路径里的对象。场次另有一列，不写进正文
_OBJECTS = {
    "problem_id": "题目", "player_id": "选手", "file_id": "文件", "asset_id": "下发文件", "task_id": "任务",
    "schedule_id": "定时下发", "cleanup_id": "清理", "agent_id": "机器", "worker_id": "评测机",
    "roster_id": "名单", "entry_id": "名单条目", "run_id": "评测记录", "version_id": "代码版本", "pair_id": "代码对",
}


def authorize(
    ctx, raw: str, name: str, params: Mapping[str, Any], client_ip: Optional[str], confirmed: bool = False,
) -> TokenCaller:
    """验令牌、验权限与场次范围、记一笔使用。不通过抛 :class:`ApiError`。

    ``name`` 是处理函数名，``params`` 是路径参数，``confirmed`` = 请求带了确认码（只写进日志）。
    """
    action = ACTIONS.get(name)
    now = utcnow()
    denied: Optional[ApiError] = None
    with ctx.db.session() as session:
        token = session.execute(
            select(AccessToken).where(AccessToken.token_hash == hash_token(raw))
        ).scalar_one_or_none()
        if token is None:
            # 不认识的串不写审计：谁都能发，会把日志刷满
            raise ApiError(401, "access_token_invalid", headers={"WWW-Authenticate": "Bearer"})
        issuer = session.execute(select(Admin).where(Admin.username == token.created_by)).scalar_one_or_none()
        allowed = contest_ids_of(session, token)
        contest_id = _id_of(params, "contest_id")
        owned = action is not None and action.scope in _OWNERS
        if owned:
            # 路径里没有场次：先查出这个对象属于哪一场
            value = _id_of(params, action.scope)
            contest_id = None if value is None else session.execute(_OWNERS[action.scope](value)).scalar()
        if token.revoked_at is not None or issuer is None or not issuer.is_active:
            denied = ApiError(401, "access_token_invalid", headers={"WWW-Authenticate": "Bearer"})
        elif token.expires_at is not None and token.expires_at <= now:
            denied = ApiError(401, "access_token_expired", headers={"WWW-Authenticate": "Bearer"})
        elif action is None:
            denied = ApiError(403, "forbidden", "访问令牌不能使用这个接口")
        elif action.permission is not None and action.permission not in permissions_of(token):
            denied = ApiError(403, "forbidden", "访问令牌没有「%s」权限" % PERMISSIONS[action.permission])
        elif action.scope == "all" and allowed is not None:
            denied = ApiError(403, "access_token_scope", "这个接口不分场次，只有「全部场次」的访问令牌能用")
        elif action.scope != "none" and contest_id is None and allowed is not None:
            # 对象不存在、不属于任何场次，或者 id 写成了别的样子（"+1"）：查不出场次就不放行
            denied = ApiError(404, "not_found")
        elif contest_id is not None and allowed is not None and contest_id not in allowed:
            denied = ApiError(403, "access_token_scope", details={"contest_id": contest_id})
        else:
            token.last_used_at = now
            token.last_used_ip = client_ip
            token.use_count = int(token.use_count or 0) + 1
        objects = "、".join(
            "%s #%d" % (label, value) for key, label in _OBJECTS.items()
            for value in (_id_of(params, key),) if value is not None
        )
        event = EventLog(
            level="warning" if denied else "info", category=CATEGORY, contest_id=contest_id,
            message="访问令牌 #%d「%s」%s%s%s%s（来自 %s）" % (
                token.id, token.name, action.label if action else "调用不开放的接口 %s" % name,
                "（%s）" % objects if objects else "", "，带确认码" if confirmed else "",
                "被拒：%s" % denied.detail if denied else "", client_ip or "未知地址"),
        )
        session.add(event)
        session.flush()
        caller = TokenCaller(id=token.id, name=token.name, contest_ids=allowed, event_id=event.id)
    if denied is not None:  # 出了会话再抛：在里面抛会回滚，被拒的那条日志就没了
        raise denied
    return caller


def note_outcome(ctx, event_id: int, status: int, code: str) -> None:
    """调用没成功：把结果补到那一行日志后面。没补的就是成功了。"""
    text = "等待确认" if code == "confirmation_required" else "未成功：%d %s" % (status, code)
    with ctx.db.session() as session:
        event = session.get(EventLog, event_id)
        if event is not None:
            event.message = "%s，%s" % (event.message, text)
