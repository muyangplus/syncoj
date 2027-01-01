/**
 * 自带沙箱评测（§12）：题目的评测配置与数据包、排任务与进度、评测机令牌。
 *
 * 评测本身不在服务端进程里跑：独立账号的评测机（`algogauge-judge`）经 HTTP 领任务，
 * 结果写进 `judge_result/`，由成绩扫描收进矩阵 —— 所以成绩照旧从 `scoreApi` 读。
 */

import { download, query, request } from './client'
import { listPage, removeItem } from './crud'
import type { ListParams } from './crud'
import { paths } from './endpoints'
import type {
  BuiltinJudgeCancelIn,
  BuiltinJudgeCancelOut,
  BuiltinJudgeIn,
  BuiltinJudgeProgressOut,
  BuiltinJudgeQueuedOut,
  JudgeAutoIn,
  JudgeAutoOut,
  JudgeRunDetailOut,
  JudgeServiceIn,
  JudgeServiceOut,
  JudgeSourceOut,
  JudgeTaskDetailOut,
  JudgeTaskOut,
  JudgeEnvironmentIn,
  JudgeWorkerCreatedOut,
  JudgeWorkerOut,
  JudgeWorkerPatchIn,
  LocalJudgeOut,
  ProblemJudgeIn,
  ProblemOut,
  SimpleAck,
  SourceVersionOut,
  StdVerifyOut,
  VersionDiffOut,
} from './types'

export const judgingApi = {
  /** 题目的评测方式与时限、内存、IO、编译参数。编译参数只收白名单（服务端校验）。 */
  setProblemJudge: (problemId: number, payload: ProblemJudgeIn) =>
    request<ProblemOut>(paths.problemJudge(problemId), { method: 'PUT', body: payload }),

  /**
   * 上传数据包（zip）。结构不对（缺答案、路径不安全、配置写错）当场 400；config.json 写的题型与题目
   * 不一致 422 `testdata_type_mismatch`（`details.declared`）。给了 `problemType` = 同时把题目改成这个题型。
   */
  uploadTestdata: (problemId: number, file: File, problemType?: string) => {
    const form = new FormData()
    form.append('file', file)
    const url = problemType
      ? `${paths.problemTestdata(problemId)}${query({ problem_type: problemType })}`
      : paths.problemTestdata(problemId)
    return request<ProblemOut>(url, { method: 'POST', form })
  },

  removeTestdata: (problemId: number) =>
    request<ProblemOut>(paths.problemTestdata(problemId), { method: 'DELETE' }),

  /** 上传标程（C / C++，≤ 1 MB），替换原来的；有数据包且比赛没在进行时服务端马上排一次验题。 */
  uploadStd: (problemId: number, file: File) => {
    const form = new FormData()
    form.append('file', file)
    return request<ProblemOut>(paths.problemStd(problemId), { method: 'POST', form })
  },

  removeStd: (problemId: number) => request<ProblemOut>(paths.problemStd(problemId), { method: 'DELETE' }),

  /** 各题的标程验题结果（§12.18）；明细用 `task(contestId, task_id)` 取。 */
  verifyResults: (contestId: number) =>
    listPage<StdVerifyOut>(paths.contestStdVerify(contestId), { limit: 500 }),

  /** 用标程跑一遍数据；`problem` 为 null = 全部能验的题。总是真跑。 */
  verify: (contestId: number, problem: string | null) =>
    request<BuiltinJudgeQueuedOut>(paths.contestStdVerify(contestId), { method: 'POST', body: { problem } }),

  /**
   * 排评测任务（已有的会被替换 = 重测）。场次还在进行时 409 `contest_in_progress`，
   * 教师确认后带 `force: true` 再来。
   */
  queue: (contestId: number, payload: BuiltinJudgeIn) =>
    request<BuiltinJudgeQueuedOut>(paths.contestBuiltinJudge(contestId), { method: 'POST', body: payload }),

  progress: (contestId: number) => request<BuiltinJudgeProgressOut>(paths.contestBuiltinJudge(contestId)),

  /** 取消排队中 / 在评的任务（CA）：不写成绩；都不填 = 全场。 */
  cancel: (contestId: number, payload: BuiltinJudgeCancelIn) =>
    request<BuiltinJudgeCancelOut>(paths.contestBuiltinJudgeCancel(contestId), { method: 'POST', body: payload }),

  /**
   * 自动入队：`on_change` = 收到某题新版本就评，`auto_judge_delay` 秒内的连续改动只评最后一版；
   * `smart` = 判断"可能已经写完"才评（§12.12），`smart_*` 阈值不传 = 不改。
   */
  setAuto: (contestId: number, payload: JudgeAutoIn) =>
    request<JudgeAutoOut>(paths.contestJudgeAuto(contestId), { method: 'PUT', body: payload }),

  /** 评测任务，新的在前；可按选手、题目、状态、触发方式（智能模式另带 `reason`）、风险标注（`flag`）筛。 */
  tasks: (contestId: number, params: ListParams = {}, signal?: AbortSignal) =>
    listPage<JudgeTaskOut>(paths.contestJudgeTasks(contestId), params, signal),

  /** 一个任务及其测试点明细（历史版本的结果从这里看）。 */
  task: (contestId: number, taskId: number) =>
    request<JudgeTaskDetailOut>(paths.contestJudgeTask(contestId, taskId)),

  /** 这次评测的代码（明细里按行显示、标注行高亮）。超过 1 MB 413，没领到代码 404。 */
  taskSource: (contestId: number, taskId: number) =>
    request<JudgeSourceOut>(paths.contestJudgeTaskSource(contestId, taskId)),

  /** 采用此版本成绩：成绩矩阵这一格换成该任务的结果。手工录入的格子 409 `manual_score`。 */
  adopt: (contestId: number, taskId: number) =>
    request<JudgeTaskOut>(paths.contestJudgeTaskAdopt(contestId, taskId), { method: 'POST' }),

  /** 一位选手的全部代码版本（旧的在前，逐页取完），每版带最近一次评测结果。 */
  versions: async (contestId: number, playerId: number): Promise<SourceVersionOut[]> => {
    const all: SourceVersionOut[] = []
    for (;;) {
      const page = await listPage<SourceVersionOut>(paths.contestJudgeVersions(contestId), {
        limit: 500,
        player_id: playerId,
        offset: all.length,
      })
      all.push(...page.items)
      if (!page.items.length || all.length >= page.total) return all
    }
  },

  /** 下载一版代码，逐字节原样。内容已不在 410。 */
  downloadVersion: (contestId: number, versionId: number, name: string) =>
    download(paths.contestJudgeVersionContent(contestId, versionId), name),

  /** 对比同一名选手的两版代码。文件太大 413，内容已不在 410。 */
  diffVersions: (contestId: number, base: number, target: number) =>
    request<VersionDiffOut>(`${paths.contestJudgeVersionsDiff(contestId)}${query({ base, target })}`),

  /** 一条评测记录与测试点明细。 */
  run: (contestId: number, runId: number) =>
    request<JudgeRunDetailOut>(paths.contestJudgeRun(contestId, runId)),

  workers: (params: ListParams = {}, signal?: AbortSignal) =>
    listPage<JudgeWorkerOut>(paths.judgeWorkers(), { limit: 100, ...params }, signal),

  /** 签发评测机令牌：明文只在这一次返回，连同 Linux / Windows 一行安装命令。 */
  createWorker: (name: string) =>
    request<JudgeWorkerCreatedOut>(paths.judgeWorkers(), { method: 'POST', body: { name } }),

  /**
   * 改名；暂停（`enabled: false`，领不到新任务、照常心跳）/ 恢复；改并发数（`slots`，评完手上的
   * 任务后以新值重启）。非 isolate 改成大于 1 时 409 `judge_worker_slots`，旧评测机 409。
   */
  updateWorker: (workerId: number, payload: JudgeWorkerPatchIn) =>
    request<JudgeWorkerOut>(paths.judgeWorker(workerId), { method: 'PATCH', body: payload }),

  /** 停止：下一次轮询送达，评完手上的任务后退出。离线 / 旧评测机 409。 */
  stopWorker: (workerId: number) =>
    request<JudgeWorkerOut>(paths.judgeWorkerStop(workerId), { method: 'POST' }),

  /** 重启：评完手上的任务后以同样的参数重启。 */
  restartWorker: (workerId: number) =>
    request<JudgeWorkerOut>(paths.judgeWorkerRestart(workerId), { method: 'POST' }),

  /** 环境管理（§12.22）：安装 / 更新 / 卸载编译环境，评完手上的任务后开始，做完自动重启自检。 */
  manageEnvironment: (workerId: number, payload: JudgeEnvironmentIn) =>
    request<JudgeWorkerOut>(paths.judgeWorkerEnvironment(workerId), { method: 'POST', body: payload }),

  /**
   * 卸载：评测机评完手上的任务后告别（服务端删行、令牌失效），再删掉自己的服务 / 计划任务、程序、
   * 令牌与缓存。`confirm` 必须逐字等于评测机名称。离线 / 不支持卸载的旧评测机 409；
   * 本机评测机没在跑时直接删。
   */
  uninstallWorker: (workerId: number, name: string) =>
    request<SimpleAck>(`${paths.judgeWorkerUninstall(workerId)}${query({ confirm: name })}`, {
      method: 'POST',
    }),

  /** 「评测服务」开关与全部场次的排队 / 在评数。 */
  service: () => request<JudgeServiceOut>(paths.judgeService()),

  /** 关 = 所有评测机领不到新任务（手上的照常评完，排队的留着）。 */
  setService: (payload: JudgeServiceIn) =>
    request<JudgeServiceOut>(paths.judgeService(), { method: 'PUT', body: payload }),

  /** 本机评测机状态；非 Linux 服务端 `supported: false`。 */
  localJudge: () => request<LocalJudgeOut>(paths.judgeLocal()),

  startLocalJudge: () => request<LocalJudgeOut>(paths.judgeLocalStart(), { method: 'POST' }),

  stopLocalJudge: () => request<LocalJudgeOut>(paths.judgeLocalStop(), { method: 'POST' }),

  /** 吊销（删行）。`confirm` 必须逐字等于评测机名称。 */
  removeWorker: (workerId: number, name: string) => removeItem(paths.judgeWorker(workerId), name),
}
