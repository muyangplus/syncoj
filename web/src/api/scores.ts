/** 成绩矩阵与评测记录。 */

import { query, request } from './client'
import { clearCollection, listPage } from './crud'
import type { ListParams } from './crud'
import { paths } from './endpoints'
import type {
  JudgeRunOut,
  JudgeScanOut,
  ManualScoreIn,
  PlayerProgressOut,
  RosterScoresOut,
  ScoreMatrixOut,
  ScorePublicationOut,
  ScoreStatsOut,
  SimpleAck,
} from './types'

export const scoreApi = {
  matrix: (contestId: number) => request<ScoreMatrixOut>(paths.contestScores(contestId)),

  /** 统计与排名。`group` 不给 = 全场；空串 = 没填分组的选手（所以不能用 `query()`，它会丢掉空串）。 */
  stats: (contestId: number, group?: string) =>
    request<ScoreStatsOut>(
      paths.contestScoreStats(contestId) +
        (group === undefined ? '' : `?group=${encodeURIComponent(group)}`),
    ),

  publication: (contestId: number) =>
    request<ScorePublicationOut>(paths.contestScorePublication(contestId)),

  publish: (contestId: number) =>
    request<ScorePublicationOut>(paths.contestScorePublication(contestId), { method: 'PUT' }),

  withdraw: (contestId: number) =>
    request<ScorePublicationOut>(paths.contestScorePublication(contestId), { method: 'DELETE' }),

  /** 跨场次汇总。`contestIds` 为空 = 默认名单是这一份、已经开过的场次。 */
  rosterSummary: (rosterId: number, contestIds: number[] = []) => {
    const picked = contestIds.map((id) => `contest_id=${id}`).join('&')
    return request<RosterScoresOut>(paths.rosterScores(rosterId) + (picked ? `?${picked}` : ''))
  },

  /** 交题进度：只有几个计数，概览页轮询用它，不拉整张矩阵。 */
  progress: (contestId: number, params: ListParams = {}, signal?: AbortSignal) =>
    listPage<PlayerProgressOut>(paths.contestScoreProgress(contestId), params, signal),

  runs: (contestId: number, params: ListParams = {}, signal?: AbortSignal) =>
    listPage<JudgeRunOut>(paths.contestJudgeRuns(contestId), params, signal),

  rescan: (contestId: number) =>
    request<JudgeScanOut>(paths.contestJudgeRescan(contestId), { method: 'POST' }),

  setManual: (contestId: number, payload: ManualScoreIn) =>
    request<JudgeRunOut>(paths.contestJudgeScore(contestId), {
      method: 'PUT',
      body: payload,
    }),

  clear: (contestId: number, playerId: number, problem: string, playerNo: string) =>
    request<SimpleAck>(
      // `confirm` 是**考号** —— 清除一个格子的成绩等于抹掉一个人的一道题
      `${paths.contestJudgeScore(contestId)}${query({
        player_id: playerId,
        problem,
        confirm: playerNo,
      })}`,
      { method: 'DELETE' },
    ),

  /**
   * 清空成绩记录。`confirm` 是场次标识。
   *
   * `keepManual` 默认 true，因为手工录入的分数是全场最贵的数据 —— 不该被
   * "重扫一遍"顺手清掉。`playerId` 把范围缩小到一个人。
   */
  clearRuns: (
    contestId: number,
    slug: string,
    options: { playerId?: number; keepManual?: boolean } = {},
  ) =>
    clearCollection(paths.contestJudgeRunsClear(contestId), slug, {
      player_id: options.playerId,
      keep_manual: options.keepManual ?? true,
    }),
}
