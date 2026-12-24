/** 成绩矩阵与评测记录。 */

import { query, request } from './client'
import { clearCollection, listAll, listPage } from './crud'
import type { ListParams } from './crud'
import { paths } from './endpoints'
import type {
  JudgeRunOut,
  JudgeScanOut,
  ManualScoreIn,
  PlayerProgressOut,
  RosterScoresOut,
  ScoreImportOut,
  ScoreImportPreviewOut,
  ScoreMatrixOut,
  ScorePublicationOut,
  ScoreStatsOut,
  SimpleAck,
} from './types'

/** 成绩表的一列对应哪道题。它放在表单的 JSON 字段里，OpenAPI 描述不到，所以在这里写。 */
export interface ScoreImportMapping {
  column: number
  problem: string
  max_score: number
}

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

  /** 全场交题进度：只有几个计数，概览页轮询用它，不拉整张矩阵。 */
  progress: (contestId: number, signal?: AbortSignal) =>
    listAll<PlayerProgressOut>(paths.contestScoreProgress(contestId), {}, signal),

  runs: (contestId: number, params: ListParams = {}, signal?: AbortSignal) =>
    listPage<JudgeRunOut>(paths.contestJudgeRuns(contestId), params, signal),

  rescan: (contestId: number) =>
    request<JudgeScanOut>(paths.contestJudgeRescan(contestId), { method: 'POST' }),

  /** 读一份其他评测系统的成绩表，只认列不写成绩。`keyColumn` 不给 = 自动认考号列。 */
  importPreview: (contestId: number, file: File, keyColumn?: number) => {
    const form = new FormData()
    form.append('file', file)
    if (keyColumn !== undefined) form.append('key_column', String(keyColumn))
    return request<ScoreImportPreviewOut>(paths.contestScoreImportPreview(contestId), { method: 'POST', form })
  },

  importTable: (contestId: number, file: File, keyColumn: number, mapping: ScoreImportMapping[]) => {
    const form = new FormData()
    form.append('file', file)
    form.append('key_column', String(keyColumn))
    form.append('mapping', JSON.stringify(mapping))
    return request<ScoreImportOut>(paths.contestScoreImport(contestId), { method: 'POST', form })
  },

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
