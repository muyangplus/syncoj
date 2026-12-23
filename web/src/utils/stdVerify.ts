/** 标程验题的状态（§12.18，服务端 `StdVerifyOut.state`）：标签与颜色。 */

import type { StdVerifyOut } from '@/api/types'

export type StdState = StdVerifyOut['state']

export const STD_STATES: Record<StdState, { label: string; type: 'success' | 'warning' | 'danger' | 'info' | 'primary' }> = {
  none: { label: '无标程', type: 'info' },
  unverified: { label: '未验题', type: 'warning' },
  queued: { label: '排队中', type: 'primary' },
  running: { label: '验题中', type: 'primary' },
  passed: { label: '通过', type: 'success' },
  tight: { label: '时限偏紧', type: 'warning' },
  failed: { label: '未得满分', type: 'danger' },
  error: { label: '没评成', type: 'danger' },
  stale: { label: '题目已改', type: 'warning' },
}
