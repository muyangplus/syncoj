/** 代码相似度比对：结果只在服务端内存里，重启后要重新比对。 */

import { request } from './client'
import { listPage } from './crud'
import type { ListParams } from './crud'
import { paths } from './endpoints'
import type { SimilarityOut, SimilarityPairDetailOut, SimilarityPairOut } from './types'

export const similarityApi = {
  status: (contestId: number) => request<SimilarityOut>(paths.contestSimilarity(contestId)),

  /** 有场次正在进行时回 409 `contest_in_progress`，确认后带 `force` 再来。 */
  start: (contestId: number, force = false) =>
    request<SimilarityOut>(paths.contestSimilarity(contestId), { method: 'POST', body: { force } }),

  pairs: (contestId: number, params: ListParams = {}, signal?: AbortSignal) =>
    listPage<SimilarityPairOut>(paths.contestSimilarityPairs(contestId), params, signal),

  pair: (contestId: number, pairId: number) =>
    request<SimilarityPairDetailOut>(paths.contestSimilarityPair(contestId, pairId)),
}
