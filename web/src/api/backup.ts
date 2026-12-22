/** 整站备份：列表、立即备份、设置。恢复只在服务端命令行做。 */

import { request } from './client'
import { paths } from './endpoints'
import type { BackupSettings, BackupsOut } from './types'

export const backupApi = {
  status: (signal?: AbortSignal) => request<BackupsOut>(paths.backups(), { signal }),

  /** 在后台跑，进度看 `status` 的 `running`。 */
  create: () => request<BackupsOut>(paths.backups(), { method: 'POST' }),

  /** 整份替换。 */
  saveSettings: (payload: BackupSettings) =>
    request<BackupsOut>(paths.backupSettings(), { method: 'PUT', body: payload }),
}
