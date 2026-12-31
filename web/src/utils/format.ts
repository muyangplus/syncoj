/** 展示层的格式化工具。保持纯函数，便于单测与复用。 */

/**
 * 显示时区相对 UTC 的偏移**分钟数**。默认 +480（UTC+8）。
 *
 * 为什么不是浏览器时区：服务端给的所有时间都是带 `Z` 的 UTC，原先用
 * `new Date(...)` 之后取本地字段，于是教师从不在东八区的机器上打开管理界面时
 * 整页时间差几个小时，而页面上完全看不出来。
 *
 * 值由服务端下发（`GET /api/v1/meta`），见 `applyMeta()`。前端**不自己猜**：
 * 服务端与前端必须看同一只钟，猜出来的第二个真相源迟早会分叉。
 */
let displayOffsetMinutes = 8 * 60

/** 服务端下发的显示时区标识，仅用于展示"现在按哪个时区显示"。 */
let displayTimezoneLabel = '+08:00'

/** 由应用启动时调用一次（`main.ts`），把服务端的配置装进来。 */
export function applyMeta(offsetMinutes: number | null | undefined, label?: string | null): void {
  if (typeof offsetMinutes === 'number' && Number.isFinite(offsetMinutes)) {
    displayOffsetMinutes = offsetMinutes
  }
  if (label) displayTimezoneLabel = label
}

export function displayOffset(): number {
  return displayOffsetMinutes
}

export function displayTimezone(): string {
  return displayTimezoneLabel
}

/** 把偏移写成 `+08:00`，给界面上那句"按 XX 显示"用。 */
export function displayOffsetLabel(): string {
  const sign = displayOffsetMinutes >= 0 ? '+' : '-'
  const total = Math.abs(displayOffsetMinutes)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${sign}${pad(Math.floor(total / 60))}:${pad(total % 60)}`
}

/**
 * 服务端返回的是 ISO8601（UTC，带 Z）。按**显示时区**渲染。
 *
 * 实现方式是把偏移加进去、再用 `getUTC*` 取字段 —— 这样浏览器的时区与
 * 夏令时规则完全不参与，页面上那个钟点只由服务端下发的配置决定。
 */
export function formatTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return String(iso)
  const shifted = new Date(date.getTime() + displayOffsetMinutes * 60 * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return (
    `${shifted.getUTCFullYear()}-${pad(shifted.getUTCMonth() + 1)}-${pad(shifted.getUTCDate())} ` +
    `${pad(shifted.getUTCHours())}:${pad(shifted.getUTCMinutes())}:${pad(shifted.getUTCSeconds())}`
  )
}

/** 距某个时刻还有多久：「3 天 2 小时后」「5 分 20 秒后」；已到点返回「即将」。 */
export function formatUntil(iso: string | null | undefined, now: number = Date.now()): string {
  const left = iso ? Math.floor((new Date(iso).getTime() - now) / 1000) : Number.NaN
  if (Number.isNaN(left)) return '—'
  if (left <= 0) return '即将'
  const days = Math.floor(left / 86400)
  const hours = Math.floor((left % 86400) / 3600)
  const minutes = Math.floor((left % 3600) / 60)
  if (days) return `${days} 天 ${hours} 小时后`
  if (hours) return `${hours} 小时 ${minutes} 分后`
  if (minutes) return `${minutes} 分 ${left % 60} 秒后`
  return `${left} 秒后`
}

/** 相对时间。心跳场景下"12 秒前"比绝对时间有用得多。 */
export function formatSince(
  seconds: number | null | undefined,
  fallback = '从未',
): string {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds)) return fallback
  const value = Math.max(0, Math.round(seconds))
  if (value < 60) return `${value} 秒前`
  if (value < 3600) return `${Math.floor(value / 60)} 分钟前`
  if (value < 86400) return `${Math.floor(value / 3600)} 小时前`
  return `${Math.floor(value / 86400)} 天前`
}

/** 机器时钟与服务端差多少才值得说：网络往返与取整本身就有几秒误差。 */
const CLOCK_OFFSET_WORTH_SHOWING = 30

/** 「时间快 3 分钟」；差得不多或还不知道时是空串。 */
export function clockOffsetLabel(seconds: number | null | undefined): string {
  if (seconds == null || Math.abs(seconds) < CLOCK_OFFSET_WORTH_SHOWING) return ''
  const abs = Math.abs(seconds)
  const [size, unit] =
    abs < 120 ? [1, '秒'] : abs < 7200 ? [60, '分钟'] : abs < 172800 ? [3600, '小时'] : [86400, '天']
  return `时间${seconds > 0 ? '快' : '慢'} ${Math.round(abs / size)} ${unit}`
}

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || Number.isNaN(bytes)) return '—'
  if (bytes < 1024) return `${bytes} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let value = bytes / 1024
  let index = 0
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024
    index += 1
  }
  return `${value.toFixed(value >= 100 ? 0 : 1)} ${units[index]}`
}

/** 进度百分比。分母为 0 时返回 0 而不是 NaN —— NaN 会让 el-progress 整条不渲染。 */
export function percent(done: number, total: number): number {
  if (!total || total <= 0) return 0
  return Math.min(100, Math.round((done / total) * 100))
}

/**
 * 审计事件的分类名转成中文。保留未知分类原文，别让它消失。
 *
 * 这份表覆盖**服务端实际会写的全部 category**（扫 `server/` 与 `agent/` 里
 * 所有 `category=` 字面量得到）。漏一个的后果不是报错，而是界面上一列里
 * 突然出现几个英文单词；`server/tests/test_frontend_contract.py` 守着。
 */
const EVENT_CATEGORY_LABELS: Record<string, string> = {
  // 注册与配对
  enroll: '注册',
  enroll_conflict: '注册冲突（原机还在线）',
  enroll_ambiguous: '注册歧义（多台共用指纹）',
  bind: '机器配对',
  agent_rebind: '机器改派',
  agent_unbind: '解除绑定',
  agent_revoke: '作废机器',
  agent_uninstall: '卸载机器',
  bootstrap_key: '统一密钥',
  machines_clear: '清空待配对机器',
  bootstrap_key_rejected: '统一密钥被拒',
  pairing_required: '等待配对',
  pairing_wait: '等待场次',
  identity_changed: '身份变更',
  server_address_changed: '服务端地址变更',
  uninstall_handoff: '卸载已交接',
  uninstall_accepted: '卸载已接受',
  uninstall_failed: '卸载失败',
  // 机器配置
  machine_config: '修改云控配置',
  cloud_config_applied: '云控配置生效',
  cloud_config_rejected: '云控配置被拒',
  runtime_settings: '修改运行参数',
  // 服务端更新
  self_update: '服务端更新',
  self_update_settings: '修改更新设置',
  // 备份与磁盘
  backup: '数据备份',
  backup_settings: '修改备份设置',
  disk_space: '磁盘空间',
  notify: '通知未发出',
  notify_settings: '修改通知设置',
  player_page: '修改考生页设置',
  // 场次与选手
  contest_delete: '删除场次',
  contest_clone: '复制场次',
  score_publish: '公布成绩',
  contest_archive: '归档场次',
  contest_unarchive: '取消归档',
  contest_auto_closed: '到点结束场次',
  roster_apply: '应用名单',
  player_delete: '删除选手',
  player_extension: '选手延时',
  players_clear: '清空选手',
  // 代码台账
  files_clear: '清理台账',
  file_deleted: '文件消失',
  file_restored: '文件恢复',
  code_restore: '恢复代码',
  code_manual: '补交代码',
  machine_cleanup: '考后清理',
  // 下发与题目
  deploy_created: '下发创建',
  deploy_reissued: '换机补发',
  deploy_cancelled: '下发取消',
  deploy_scheduled: '排定时下发',
  deploy_schedule_cancelled: '撤销定时下发',
  deploy_schedule_expired: '定时下发撤下',
  deploy_schedule_held: '定时下发暂缓',
  deploy_delete: '删除下发任务',
  deploy_failed: '下发失败',
  asset_text_edited: '在线改正文',
  asset_zip_password: '压缩包加密',
  problem_import: '题目登记',
  problem_copy: '跨场次选题',
  problem_clear: '清空题目',
  // 成绩
  judge_manual: '手工录分',
  score_import: '导入成绩',
  judge_queue: '排评测任务',
  judge_auto: '自动评测设置',
  judge_verify: '标程验题',
  judge_adopt: '采用版本成绩',
  judge_worker_uninstall: '评测机卸载',
  judge_environment: '评测环境',
  judge_service: '评测服务开关',
  judge_import: '导入题目配置',
  access_token: '访问令牌',
  workbench: 'OI 工作台',
  scores_clear: '清空成绩',
  // 审计
  events_clear: '清空日志',
  admin_password_reset: '重置管理员密码',
  admin_password_change: '修改密码',
  admin_device: '记住的设备',
  admin_login_local: '本机免密登录',
  // Agent 侧上报
  bulk_rewrite: '批量重写',
  scan_rejected: '扫描拒绝',
  scan_incomplete: '扫描不完整',
  scan_missing: '扫描目录缺失',
  scan_error: '扫描出错',
  scan_too_large: '扫描文件过多',
  scan_identity_mismatch: '扫描身份不符',
  scan_no_match: '不符合题目预设',
  oversize_skipped: '超限跳过',
  upload_rejected: '上传被拒',
  offline: '离线',
  disk_full: '磁盘满',
  // 远程操作与诊断包
  machine_action: '远程操作',
  diagnostics_request: '要一份诊断',
  diagnostics_received: '收到诊断包',
  // 发布
  release_uploaded: '发布上传',
  release_built: '发布构建',
  release_rollout: '发布铺开',
  release_yank: '发布撤回',
  upgrade_staged: '升级已下载',
  upgrade_handoff: '升级已交接',
  upgrade_applied: '升级已执行',
  upgrade_activated: '升级已切换',
  upgrade_failed: '升级失败',
  upgrade_activate_failed: '升级切换失败',
  upgrade_bad_manifest: '升级清单不合法',
  upgrade_no_key: '升级缺少公钥',
  upgrade_rolled_back: '升级已回滚',
  upgrade_rollback_failed: '升级回滚失败',
  upgrade_skipped_rolled_back: '跳过回滚过的版本',
}

/** 审计日志可以筛选的分类：就是上面那张表，不另抄一份（抄的那份漏过二十几个）。 */
export const EVENT_CATEGORIES = Object.keys(EVENT_CATEGORY_LABELS)

export function eventCategoryLabel(category: string): string {
  return EVENT_CATEGORY_LABELS[category] ?? category
}

/** 审计日志的级别选择项。值跟着服务端 `EventLog.level` 走。 */
const EVENT_LEVEL_LABELS: Record<string, string> = {
  info: '信息',
  warning: '警告',
  error: '错误',
}

export function eventLevelLabel(level: string): string {
  return EVENT_LEVEL_LABELS[level] ?? level
}

const CONTEST_STATUS_LABELS: Record<string, string> = {
  draft: '筹备中',
  running: '进行中',
  frozen: '已封榜',
  closed: '已结束',
  archived: '已归档',
}

export function contestStatusLabel(status: string): string {
  return CONTEST_STATUS_LABELS[status] ?? status
}

export function contestStatusType(status: string): 'info' | 'success' | 'warning' | 'danger' {
  if (status === 'running') return 'success'
  if (status === 'frozen') return 'warning'
  if (status === 'closed') return 'info'
  return 'info'
}
