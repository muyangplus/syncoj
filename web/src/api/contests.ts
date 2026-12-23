/** 场次。 */

import { request } from './client'
import { listPage, removeItem } from './crud'
import type { ListParams } from './crud'
import { paths } from './endpoints'
import type {
  CleanupOut,
  CleanupStartIn,
  ContestCloneIn,
  ContestCreate,
  ContestOut,
  ContestUpdate,
  PreflightOut,
  SeatMapOut,
  SimpleAck,
} from './types'

export const contestApi = {
  /** 场次是天然很小的集合，但仍然走信封 —— 前端只维护一套分页逻辑。 */
  list: (params: ListParams & { archived?: boolean } = {}, signal?: AbortSignal) =>
    listPage<ContestOut>(paths.contests(), { limit: 500, ...params }, signal),

  create: (payload: ContestCreate) =>
    request<ContestOut>(paths.contests(), { method: 'POST', body: payload }),

  /** 复制题目、评测设置、数据包与名单；新场次是「筹备中」。 */
  clone: (contestId: number, payload: ContestCloneIn) =>
    request<ContestOut>(paths.contestClone(contestId), { method: 'POST', body: payload }),

  /** 只改传了的字段。清空默认名单要用 `clear_default_roster`。 */
  update: (contestId: number, payload: ContestUpdate) =>
    request<ContestOut>(paths.contest(contestId), { method: 'PATCH', body: payload }),

  /** 归档：数据保留，不再参与机器解析、成绩扫描与评测。进行中的场次回 409。 */
  archive: (contestId: number) =>
    request<ContestOut>(paths.contestArchive(contestId), { method: 'POST' }),

  /** 取消归档：回到「已结束」。 */
  unarchive: (contestId: number) =>
    request<ContestOut>(paths.contestUnarchive(contestId), { method: 'POST' }),

  /** 开考前检查：只回有问题的机器、选手与题目。 */
  preflight: (contestId: number) => request<PreflightOut>(paths.contestPreflight(contestId)),

  /** 座位图：全场选手的座位与机器状态。 */
  seats: (contestId: number) => request<SeatMapOut>(paths.contestSeats(contestId)),

  /** 考后清理：这一场用过的机器与清理进度。 */
  cleanup: (contestId: number) => request<CleanupOut>(paths.contestCleanup(contestId)),

  /** 删掉考试机上的选手代码与下发文件，不可撤销。`confirm` 必须逐字等于场次名称。 */
  startCleanup: (contestId: number, payload: CleanupStartIn) =>
    request<SimpleAck>(paths.contestCleanup(contestId), { method: 'POST', body: payload }),

  /** 撤下还没执行的清理。 */
  cancelCleanup: (contestId: number) =>
    request<SimpleAck>(paths.contestCleanupCancel(contestId), { method: 'POST' }),

  /** 同意丢弃一台机器上没有回收的文件。`confirm` 必须逐字等于考号。 */
  allowCleanup: (cleanupId: number, playerNo: string) =>
    request<SimpleAck>(paths.cleanupAllow(cleanupId), { method: 'POST', body: { confirm: playerNo } }),

  /** 硬删除。`confirm` 必须逐字等于场次标识（slug）。 */
  remove: (contestId: number, slug: string) =>
    removeItem(paths.contest(contestId), slug),
}
