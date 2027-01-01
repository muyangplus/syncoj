/**
 * 从服务端 OpenAPI 生成的 schema 里取出的类型别名。
 *
 * **不要手写这些类型。** 它们是 `npm run gen:types` 从 `web/openapi.json`
 * 生成的，而后者又由 `server/tools/dump_openapi.py` 从 pydantic 模型导出。
 * 服务端模型是唯一真相源；这里只是给它起个短名字。
 */

import type { components } from './schema'

type S = components['schemas']

export type AdminInfo = S['AdminInfo']
/** `/admin/health`：类型来自 OpenAPI（曾经在 auth.ts 里手写，违反"前端类型绝不手写"）。 */
export type AdminHealth = S['AdminHealthOut']
export type LoginRequest = S['LoginRequest']
export type LoginResponse = S['LoginResponse']
export type LoginKeyOut = S['LoginKeyOut']
export type DeviceOut = S['DeviceOut']

export type ContestOut = S['ContestOut']
export type ContestCreate = S['ContestCreate']
export type ContestCloneIn = S['ContestCloneIn']
export type ContestUpdate = S['ContestUpdate']
export type SeatMapOut = S['SeatMapOut']
export type SeatOut = S['SeatOut']
export type CleanupOut = S['CleanupOut']
export type CleanupMachineOut = S['CleanupMachineOut']
export type CleanupStartIn = S['CleanupStartIn']
export type PreflightOut = S['PreflightOut']
export type PreflightMachineOut = S['PreflightMachineOut']
export type PreflightPlayerOut = S['PreflightPlayerOut']
export type PreflightStdOut = S['PreflightStdOut']
export type PreflightProblemOut = S['PreflightProblemOut']
export type PlayerOut = S['PlayerOut']
export type CodeRestoreOut = S['CodeRestoreOut']
export type PlayerUpsert = S['PlayerUpsert']
/**
 * 批量导入选手的结果。**不是列表信封** —— 信封只属于 GET 集合，
 * 这是动作结果，`players` 让界面拿到新建行的 id。
 */
export type PlayerImportOut = S['PlayerImportOut']

export type RosterOut = S['RosterOut']
export type RosterDetailOut = S['RosterDetailOut']
export type RosterCreate = S['RosterCreate']
export type RosterEntryIn = S['RosterEntryIn']
export type RosterEntryOut = S['RosterEntryOut']
export type RosterImportOut = S['RosterImportOut']
export type ApplyRosterIn = S['ApplyRosterIn']
export type ApplyRosterOut = S['ApplyRosterOut']

export type PendingMachineOut = S['PendingMachineOut']
export type AnnounceStatusOut = S['AnnounceStatusOut']
/** 按机器配对。`pair_code` 可省，但给了就必须对得上。 */
export type BindMachineIn = S['BindMachineIn']
/** 按配对码配对。六位数字，只在绑定的那一刻有效。 */
export type BindByCodeIn = S['BindByCodeIn']
/** 改派给名单里的另一个人。 */
export type RebindAgentIn = S['RebindAgentIn']
/** 指定/取消指定场次。`contest_id=null` 回到动态解析。 */
export type SetAgentContestIn = S['SetAgentContestIn']
/** 配对成功的回执。回显"绑到了谁、在哪份名单里"。 */
export type BindResultOut = S['BindResultOut']
export type BindingSuggestionOut = S['BindingSuggestionOut']
export type AgentBindingOut = S['AgentBindingOut']
export type BoundMachineOut = S['BoundMachineOut']
export type RosterMatchPreviewOut = S['RosterMatchPreviewOut']
export type RosterMatchPairOut = S['RosterMatchPairOut']
export type RosterMatchPairIn = S['RosterMatchPairIn']
export type RosterMatchApplyOut = S['RosterMatchApplyOut']
export type CloneAlertOut = S['CloneAlertOut']
export type AccessTokenIn = S['AccessTokenIn']
export type AccessTokenOut = S['AccessTokenOut']
export type AccessTokenPermission = AccessTokenOut['permissions'][number]
export type AccessTokenIssuedOut = S['AccessTokenIssuedOut']
export type BootstrapKeyOut = S['BootstrapKeyOut']
export type BootstrapKeyIssuedOut = S['BootstrapKeyIssuedOut']
export type BootstrapKeyIssueIn = S['BootstrapKeyIssueIn']

export type ProblemOut = S['ProblemOut']
export type ProblemFileOut = S['ProblemFileOut']
export type ProblemFileListOut = S['ProblemFileListOut']
export type ProblemCopyIn = S['ProblemCopyIn']
export type ProblemCopyOut = S['ProblemCopyOut']
export type ProblemUpsert = S['ProblemUpsert']
export type ProblemImportOut = S['ProblemImportOut']
export type ProblemMatchIn = S['ProblemMatchIn']
export type ProblemMatchOut = S['ProblemMatchOut']

export type AgentRuntimeOut = S['AgentRuntimeOut']
/** 一台机器最新一份诊断包。`content` 是服务端解析好的对象。 */
export type DiagnosticsOut = S['DiagnosticsOut']
export type MachineActionIn = S['MachineActionIn']
export type MachineActionRowOut = S['MachineActionRowOut']
export type MachineAppOut = S['MachineAppOut']
export type SourceFileOut = S['SourceFileOut']
export type ScoreImportColumn = S['ScoreImportColumn']
export type ScoreImportOut = S['ScoreImportOut']
export type ScoreImportPreviewOut = S['ScoreImportPreviewOut']
export type ManualSubmitPreviewItem = S['ManualSubmitPreviewItem']
export type ManualSubmitPreviewOut = S['ManualSubmitPreviewOut']
export type ManualSubmitOut = S['ManualSubmitOut']
export type EventOut = S['EventOut']

export type AssetOut = S['AssetOut']
/** 只改显示名。内容是按 sha256 存的，改名不触碰到内容。 */
export type AssetRenameIn = S['AssetRenameIn']
/** 一个可在线编辑的纯文本资产的正文（GET 读）。回显 `filename` 给对话框写标题。 */
export type AssetTextOut = S['AssetTextOut']
/** 在线改正文。只有内容 —— 文件名不在这个入口里（改名是另一个动作）。 */
export type AssetTextEditIn = S['AssetTextEditIn']
/** 改正文的回执：`asset` 是改后的那一份，`requeued` 是被重排的机器台数。 */
export type AssetTextSavedOut = S['AssetTextSavedOut']
/** zip 的加密状态。GET 只读标志位（不解压、不解密）—— 不是 zip 会拿到 400。 */
export type AssetZipPasswordOut = S['AssetZipPasswordOut']
/**
 * 给 zip 打密码/改密码。已经加密时必须给 `old_password`；资产本来不是 zip 时，
 * 服务端会先把它打包成 zip（同一个 asset id，文件名换成 `<原基名>.zip`）。
 */
export type AssetZipPasswordIn = S['AssetZipPasswordIn']
/**
 * 回执：新密码、重新打包后的资产、以及同步写好的 password.txt。
 * `packaged` 区分这次是"打包成 zip"还是"给已有 zip 改密码"。
 */
export type AssetZipPasswordSavedOut = S['AssetZipPasswordSavedOut']
export type DeployCreate = S['DeployCreate']
export type DeployScheduleCreate = S['DeployScheduleCreate']
export type DeployScheduleOut = S['DeployScheduleOut']
export type DeployTaskOut = S['DeployTaskOut']
export type DeployTargetOut = S['DeployTargetOut']

export type ScoreMatrixOut = S['ScoreMatrixOut']
export type ScoreStatsOut = S['ScoreStatsOut']
export type GroupStatsOut = S['GroupStatsOut']
export type RankingRowOut = S['RankingRowOut']
export type ScorePublicationOut = S['ScorePublicationOut']
export type RosterScoresOut = S['RosterScoresOut']
export type RosterScoreRowOut = S['RosterScoreRowOut']
export type RosterScoreCellOut = S['RosterScoreCellOut']
export type SimilarityOut = S['SimilarityOut']
export type SimilarityPairOut = S['SimilarityPairOut']
export type SimilarityPairDetailOut = S['SimilarityPairDetailOut']
export type PlayerProgressOut = S['PlayerProgressOut']
export type ScoreRowOut = S['ScoreRowOut']
export type ScoreCellOut = S['ScoreCellOut']
export type ProblemColumnOut = S['ProblemColumnOut']
export type JudgeRunOut = S['JudgeRunOut']
export type JudgeRunDetailOut = S['JudgeRunDetailOut']
export type JudgeCaseOut = S['JudgeCaseOut']
export type JudgeScanOut = S['JudgeScanOut']
export type ManualScoreIn = S['ManualScoreIn']

export type ReleaseOut = S['ReleaseOut']
export type ReleaseUpdate = S['ReleaseUpdate']
export type ReleaseSourceOut = S['ReleaseSourceOut']
export type InstallLedgerOut = S['InstallLedgerOut']
export type UpgradeStatusOut = S['UpgradeStatusOut']

export type SimpleAck = S['SimpleAck']

/** 全站运行时常量（`GET /api/v1/meta`）。免登录，三个前台页面都读它。 */
export type MetaOut = S['MetaOut']

/** 运行参数：心跳节奏与离线判定。整间机房生效，改完立即生效。 */
export type WorkbenchSettings = S['WorkbenchSettings']
export type RuntimeSettingsOut = S['RuntimeSettingsOut']
export type RuntimeSettingsUpdate = S['RuntimeSettingsUpdate']
export type NotifySettingsOut = S['NotifySettingsOut']
export type NotifySettingsUpdate = S['NotifySettingsUpdate']
export type PlayerPageSettings = S['PlayerPageSettings']
export type PlayerSectionSetting = S['PlayerSectionSetting']
export type NotifyTestOut = S['NotifyTestOut']
export type BackupsOut = S['BackupsOut']
export type BackupSettings = S['BackupSettings']
export type DiskOut = S['DiskOut']
export type ChangelogOut = S['ChangelogOut']
export type SelfUpdateOut = S['SelfUpdateOut']
export type SupportInfoOut = S['SupportInfoOut']
export type SelfUpdateSettings = S['SelfUpdateSettings']
export type MachineConfig = S['MachineConfig']

/** 成绩单元格的解析状态。定义在后端 `models.JudgeRun.parse_status`。 */
export type ParseStatus = 'ok' | 'unparsed' | 'manual' | 'missing'

/** 下发目标的进度状态。定义在后端 `models.DeployStatus`。 */
export type DeployStatus = 'pending' | 'ready' | 'done' | 'failed' | 'cancelled'

/** 场次状态。定义在后端 `models.ContestStatus`。 */
export type ContestStatus = 'draft' | 'running' | 'frozen' | 'closed' | 'archived'

// ---- 自带评测（§12）----
export type ProblemJudgeIn = S['ProblemJudgeIn']
export type StdVerifyOut = S['StdVerifyOut']
export type ProblemTestdataOut = S['ProblemTestdataOut']

/** 题目评测配置导入 / 导出 */
export type NoticeOut = S['NoticeOut']
export type JudgeImportItemOut = S['JudgeImportItemOut']
export type JudgeImportPreviewOut = S['JudgeImportPreviewOut']
export type JudgeImportApplyIn = S['JudgeImportApplyIn']
export type JudgeImportApplyItem = S['JudgeImportApplyItem']
export type JudgeImportOut = S['JudgeImportOut']
export type JudgeExportItemOut = S['JudgeExportItemOut']
export type JudgeExportPreviewOut = S['JudgeExportPreviewOut']
export type BuiltinJudgeIn = S['BuiltinJudgeIn']
export type BuiltinJudgeQueuedOut = S['BuiltinJudgeQueuedOut']
export type BuiltinJudgeProgressOut = S['BuiltinJudgeProgressOut']
export type BuiltinJudgeCancelIn = S['BuiltinJudgeCancelIn']
export type BuiltinJudgeCancelOut = S['BuiltinJudgeCancelOut']
export type JudgeWorkerOut = S['JudgeWorkerOut']
export type JudgeEnvironmentIn = S['JudgeEnvironmentIn']
export type JudgeComponentState = S['JudgeComponentState']
export type JudgeWorkerCreatedOut = S['JudgeWorkerCreatedOut']
export type JudgeWorkerPatchIn = S['JudgeWorkerPatchIn']
export type LocalJudgeOut = S['LocalJudgeOut']
export type JudgeServiceOut = S['JudgeServiceOut']
export type JudgeServiceIn = S['JudgeServiceIn']
export type JudgeSourceOut = S['JudgeSourceOut']
export type JudgeRiskEventOut = S['JudgeRiskEventOut']
export type JudgePrecheckFindingOut = S['JudgePrecheckFindingOut']
/** 评测记录的风险筛选（§12.11）：any = 两者之一，warning = 有疑似违规，risk = 有风险 */
export type JudgeFlagFilter = 'any' | 'warning' | 'risk'
/** 自动入队设置、评测任务（任务即历史）、代码版本与 timeline（§12.9） */
export type JudgeAutoIn = S['JudgeAutoIn']
export type JudgeAutoOut = S['JudgeAutoOut']
export type JudgeTaskOut = S['JudgeTaskOut']
export type JudgeTaskDetailOut = S['JudgeTaskDetailOut']
export type SourceVersionOut = S['SourceVersionOut']
export type VersionDiffOut = S['VersionDiffOut']
export type VersionJudgeOut = S['VersionJudgeOut']
