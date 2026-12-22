/** 对外访问令牌：给出题工作台等外部程序用，只能列场次与导入题目。 */

import { request } from './client'
import { listPage } from './crud'
import type { ListParams } from './crud'
import { paths } from './endpoints'
import type { AccessTokenIn, AccessTokenIssuedOut, AccessTokenOut } from './types'

export const accessTokenApi = {
  list: (params: ListParams = {}, signal?: AbortSignal) =>
    listPage<AccessTokenOut>(paths.accessTokens(), params, signal),

  /** 明文**只返回这一次**，界面必须当场给教师复制。 */
  issue: (payload: AccessTokenIn) =>
    request<AccessTokenIssuedOut>(paths.accessTokens(), { method: 'POST', body: payload }),

  /** 吊销后立即失效，记录留着。 */
  revoke: (tokenId: number) =>
    request<AccessTokenOut>(paths.accessTokenRevoke(tokenId), { method: 'POST' }),
}
