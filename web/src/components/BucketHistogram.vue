<script setup lang="ts">
/** 得分率分段的小直方图：一段一根柱子，柱顶直接写人数。 */
import { computed } from 'vue'

const props = defineProps<{ labels: string[]; counts: number[] }>()

const sum = computed(() => props.counts.reduce((a, b) => a + b, 0))
const peak = computed(() => Math.max(1, ...props.counts))

function tip(index: number): string {
  const count = props.counts[index] ?? 0
  const share = sum.value ? Math.round((count / sum.value) * 100) : 0
  return `${props.labels[index]}：${count} 人（${share}%）`
}
</script>

<template>
  <div class="histogram" role="list">
    <el-tooltip v-for="(label, index) in labels" :key="label" :content="tip(index)" :show-after="100">
      <div class="column" role="listitem" tabindex="0" :aria-label="tip(index)">
        <div class="plot">
          <span class="count" :class="{ none: !counts[index] }">{{ counts[index] ?? 0 }}</span>
          <span class="bar" :style="{ height: `${((counts[index] ?? 0) / peak) * 76}px` }" />
        </div>
        <span class="label">{{ label }}</span>
      </div>
    </el-tooltip>
  </div>
</template>

<style scoped>
.histogram {
  display: flex;
}
.column {
  flex: 1 1 0;
  min-width: 0;
  text-align: center;
  border-radius: var(--sj-radius-sm);
}
.column:hover {
  background: var(--sj-surface-2);
}
.column:focus-visible {
  outline: 2px solid var(--sj-primary);
}
.plot {
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  align-items: center;
  height: 98px;
  border-bottom: 1px solid var(--sj-border-strong);
}
.count {
  font-size: 12px;
  line-height: 18px;
  color: var(--sj-text-2);
  font-variant-numeric: tabular-nums;
}
.count.none {
  color: var(--sj-text-3);
}
.bar {
  width: 60%;
  max-width: 24px;
  border-radius: 4px 4px 0 0;
  background: var(--sj-primary);
}
.label {
  display: block;
  margin-top: 4px;
  font-size: 10.5px;
  color: var(--sj-text-3);
  white-space: nowrap;
}
</style>
