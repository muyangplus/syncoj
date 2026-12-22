/** 下发任务与逐选手进度。 */

import { request } from './client'
import { listPage, removeItem } from './crud'
import type { ListParams } from './crud'
import { paths } from './endpoints'
import type {
  DeployCreate,
  DeployScheduleCreate,
  DeployScheduleOut,
  DeployTaskOut,
  SimpleAck,
} from './types'

export const deployApi = {
  list: (
    contestId: number,
    params: ListParams & { includeTargets?: boolean } = {},
    signal?: AbortSignal,
  ) => {
    const { includeTargets, ...rest } = params
    return listPage<DeployTaskOut>(
      paths.contestDeploys(contestId),
      { include_targets: includeTargets, ...rest },
      signal,
    )
  },

  get: (taskId: number) => request<DeployTaskOut>(paths.deploy(taskId)),

  create: (contestId: number, payload: DeployCreate) =>
    request<DeployTaskOut>(paths.contestDeploys(contestId), { method: 'POST', body: payload }),

  cancel: (taskId: number) =>
    request<SimpleAck>(paths.deployCancel(taskId), { method: 'POST' }),

  retry: (taskId: number) =>
    request<SimpleAck>(paths.deployRetry(taskId), { method: 'POST' }),

  remove: (taskId: number) => removeItem(paths.deploy(taskId)),

  /** 还没到点的定时下发。发出后转成下发任务，不再列在这里。 */
  schedules: (contestId: number, params: ListParams = {}, signal?: AbortSignal) =>
    listPage<DeployScheduleOut>(paths.contestDeploySchedules(contestId), params, signal),

  /** 早于开考要带 `confirm_before_start`（场次标识），否则 409 `release_before_start`。 */
  schedule: (contestId: number, payload: DeployScheduleCreate) =>
    request<DeployScheduleOut>(paths.contestDeploySchedules(contestId), {
      method: 'POST',
      body: payload,
    }),

  /** 撤销。已经发出的回 409。 */
  unschedule: (scheduleId: number) => removeItem(paths.deploySchedule(scheduleId)),
}
