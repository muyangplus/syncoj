/** 异常通知：企业微信 / 钉钉群机器人。 */

import { request } from './client'
import { paths } from './endpoints'
import type { NotifySettingsOut, NotifySettingsUpdate, NotifyTestOut } from './types'

export const notifyApi = {
  settings: () => request<NotifySettingsOut>(paths.notifySettings()),

  /** 只改给出的项；地址给空串 = 清除。 */
  save: (payload: NotifySettingsUpdate) =>
    request<NotifySettingsOut>(paths.notifySettings(), { method: 'PUT', body: payload }),

  /** 立刻往每个已配置的机器人发一条，回各自的结果。 */
  test: () => request<NotifyTestOut>(paths.notifyTest(), { method: 'POST' }),
}
