<script setup lang="ts">
import { computed } from 'vue'

import type { ScoreCellOut } from '@/api/types'
import { statusCode, statusTooltip } from '@/utils/judgeStatus'

/**
 * 成绩矩阵的一格。
 *
 * 单独成组件是为了性能：一场几百人的矩阵有几千格，轮询拿回新成绩时只有 `cell`
 * 变了的那几格重新渲染。悬停说明写在 `data-tip` 上，由矩阵共用一个浮层显示 ——
 * 每格各挂一个 el-tooltip，500 人 6 题的首屏要卡两秒多。
 */
const props = defineProps<{ cell: ScoreCellOut | undefined }>()

/**
 * 单元格外观。
 *
 * 核心是**区分"0 分"和"没有成绩"**，以及没有成绩时**交了没评测**与**根本没交**。
 * `kind` 决定分数块的样式，`ratio` 是得分率（0~1，无满分时为 null）。
 */
type CellKind = 'full' | 'high' | 'mid' | 'low' | 'zero' | 'plain' | 'pending' | 'missing' | 'unparsed' | 'noscore'

function cellView(cell: ScoreCellOut | undefined): {
  text: string
  sub: string
  kind: CellKind
  ratio: number | null
  manual: boolean
  tooltip: string
} {
  if (!cell || cell.parse_status === 'missing') {
    if (cell?.submitted) {
      return { text: '待评测', sub: '', kind: 'pending', ratio: null, manual: false, tooltip: '已收到代码，待评测' }
    }
    return { text: '—', sub: '', kind: 'missing', ratio: null, manual: false, tooltip: '未交' }
  }

  const detail = cell.detail ?? ''

  if (cell.parse_status === 'unparsed') {
    return {
      text: '未解析',
      sub: '',
      kind: 'unparsed',
      ratio: null,
      manual: false,
      tooltip: `未解析：${detail || '无原因'}`,
    }
  }

  if (cell.score === null || cell.score === undefined) {
    return { text: '无分', sub: '', kind: 'noscore', ratio: null, manual: false, tooltip: detail || '无分数' }
  }

  const hasMax = cell.max_score !== null && cell.max_score !== undefined && cell.max_score > 0
  const ratio = hasMax ? Math.max(0, Math.min(1, cell.score / (cell.max_score as number))) : null
  let kind: CellKind
  if (cell.score === 0) kind = 'zero'
  else if (ratio === null) kind = 'plain'
  else if (ratio >= 1) kind = 'full'
  else if (ratio >= 0.6) kind = 'high'
  else if (ratio >= 0.3) kind = 'mid'
  else kind = 'low'

  const parts = [`${cell.score}${hasMax ? ` / ${cell.max_score}` : ''} 分`]
  if (cell.status) parts.push(statusTooltip(cell.status))
  if (cell.parse_status === 'manual') parts.push('手工录入')
  if (cell.risk_count) parts.push(`风险 ${cell.risk_count}`)
  if (cell.warning_count) parts.push(`疑似违规 ${cell.warning_count}`)
  if (detail) parts.push(detail)

  return {
    text: String(cell.score),
    sub: (cell.status && statusCode(cell.status)) || (hasMax ? `/ ${cell.max_score}` : ''),
    kind,
    ratio,
    manual: cell.parse_status === 'manual',
    tooltip: parts.join(' · '),
  }
}

/** 格子的风险细边框（不改分数颜色）：风险红、疑似违规黄 */
function cellFlagClass(cell: ScoreCellOut | undefined): string {
  if (cell?.risk_count) return 'flag-risk'
  if (cell?.warning_count) return 'flag-warning'
  return ''
}

const view = computed(() => cellView(props.cell))
const flagClass = computed(() => cellFlagClass(props.cell))
</script>

<template>
  <button type="button" class="score-block" :class="[`is-${view.kind}`, flagClass]" :data-tip="view.tooltip">
    <span class="score-main">{{ view.text }}</span>
    <span v-if="view.sub" class="score-sub">{{ view.sub }}</span>
    <el-icon v-if="view.manual" class="score-manual"><EditPen /></el-icon>
    <span v-if="view.ratio !== null" class="score-bar" :style="{ width: `${view.ratio * 100}%` }" />
  </button>
</template>

<style scoped>
.score-block {
  --block-fg: var(--sj-text-2);
  --block-bg: var(--sj-info-soft);
  --block-border: transparent;
  position: relative;
  display: inline-flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  width: 100%;
  max-width: 92px;
  min-height: 40px;
  padding: 4px 6px 6px;
  overflow: hidden;
  border: 1px solid var(--block-border);
  border-radius: var(--sj-radius-sm);
  background: var(--block-bg);
  color: var(--block-fg);
  font: inherit;
  line-height: 1.2;
  cursor: pointer;
  transition:
    transform 0.12s ease,
    box-shadow 0.12s ease;
}

.score-block:hover {
  transform: translateY(-1px);
  box-shadow: var(--sj-shadow-lg);
}

.score-block:focus-visible {
  outline: 2px solid var(--sj-primary);
  outline-offset: 1px;
}

.score-main {
  font-size: 15px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

.score-sub {
  margin-top: 1px;
  font-size: 11px;
  font-weight: 500;
}

.score-manual {
  position: absolute;
  top: 3px;
  right: 3px;
  font-size: 11px;
  opacity: 0.75;
}

.score-bar {
  position: absolute;
  left: 0;
  bottom: 0;
  height: 3px;
  background: currentColor;
  opacity: 0.55;
}

.score-block.is-full {
  --block-fg: var(--sj-success);
  --block-bg: var(--sj-success-soft);
}

.score-block.is-high {
  --block-fg: var(--sj-primary-text);
  --block-bg: var(--sj-primary-soft);
}

.score-block.is-mid {
  --block-fg: var(--sj-warning);
  --block-bg: var(--sj-warning-soft);
}

.score-block.is-low {
  --block-fg: var(--sj-danger);
  --block-bg: var(--sj-warning-soft);
}

.score-block.is-zero {
  --block-fg: var(--sj-danger);
  --block-bg: var(--sj-danger-soft);
}

.score-block.is-plain {
  --block-fg: var(--sj-text);
}

.score-block.is-pending,
.score-block.is-unparsed,
.score-block.is-noscore,
.score-block.is-missing {
  --block-bg: transparent;
  border-style: dashed;
}

.score-block.is-pending .score-main,
.score-block.is-unparsed .score-main,
.score-block.is-noscore .score-main {
  font-size: 12.5px;
  font-weight: 600;
}

.score-block.is-pending {
  --block-fg: var(--sj-primary-text);
  --block-border: var(--sj-primary);
  --block-bg: var(--sj-primary-soft);
}

.score-block.is-unparsed {
  --block-fg: var(--sj-danger);
  --block-border: var(--sj-danger);
}

.score-block.is-noscore {
  --block-fg: var(--sj-warning);
  --block-border: var(--sj-warning);
}

.score-block.is-missing {
  --block-fg: var(--sj-text-3);
  --block-border: var(--sj-border-strong);
}

/* 风险标注（§12.11）：细边框，不改分数颜色 */
.score-block.flag-warning {
  box-shadow: 0 0 0 2px var(--sj-warning-line);
}

.score-block.flag-risk {
  box-shadow: 0 0 0 2px var(--sj-danger-line);
}

.score-block.flag-warning:hover {
  box-shadow: 0 0 0 2px var(--sj-warning-line), var(--sj-shadow-lg);
}

.score-block.flag-risk:hover {
  box-shadow: 0 0 0 2px var(--sj-danger-line), var(--sj-shadow-lg);
}
</style>
