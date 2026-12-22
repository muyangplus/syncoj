/** 服务端更新：检查、设置、安装与各版本的更新内容。 */

import { request } from './client'
import { paths } from './endpoints'
import type { ChangelogOut, SelfUpdateOut, SelfUpdateSettings, SupportInfoOut } from './types'

export const updateApi = {
  /** 当前状态与设置。不联网，装的过程中用它看进度。 */
  status: (signal?: AbortSignal) => request<SelfUpdateOut>(paths.update(), { signal }),

  changelog: (signal?: AbortSignal) => request<ChangelogOut>(paths.updateChangelog(), { signal }),

  /** 报问题用的诊断信息（纯文本）。 */
  supportInfo: () => request<SupportInfoOut>(paths.supportInfo()),

  /** 立即问一次更新来源；失败原因在返回值的 `error` 里。 */
  check: () => request<SelfUpdateOut>(paths.updateCheck(), { method: 'POST' }),

  /** 下载、安装并重启服务端。`force`：有场次进行中也装。 */
  install: (version: string, force: boolean) =>
    request<SelfUpdateOut>(paths.updateInstall(), { method: 'POST', body: { version, force } }),

  /** 整份替换。 */
  saveSettings: (payload: SelfUpdateSettings) =>
    request<SelfUpdateOut>(paths.updateSettings(), { method: 'PUT', body: payload }),
}
