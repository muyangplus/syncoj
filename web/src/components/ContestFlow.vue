<script setup lang="ts">
/** 考试流程：八步各到哪了，点哪一步就去做哪一步。 */
import { useRouter } from 'vue-router'

import type { FlowStep } from '@/utils/contestFlow'

defineProps<{ steps: FlowStep[] }>()

const router = useRouter()

const STATE_LABEL = { todo: '未完成', warn: '需处理', done: '已完成' } as const
</script>

<template>
  <nav class="flow" aria-label="考试流程">
    <button
      v-for="step in steps"
      :key="step.key"
      type="button"
      class="step"
      :class="[step.state, { current: step.current }]"
      :aria-current="step.current ? 'step' : undefined"
      @click="router.push(step.to)"
    >
      <span class="step-top">
        <el-icon class="step-icon"><component :is="step.icon" /></el-icon>
        <span class="step-label">{{ step.label }}</span>
        <el-icon v-if="step.state !== 'todo'" class="step-mark" :aria-label="STATE_LABEL[step.state]">
          <CircleCheckFilled v-if="step.state === 'done'" />
          <WarningFilled v-else />
        </el-icon>
      </span>
      <span class="step-value">{{ step.value }}</span>
      <span class="step-sub">{{ step.sub }}</span>
      <span v-if="step.progress !== null" class="step-bar">
        <span :style="{ transform: `scaleX(${Math.min(100, step.progress) / 100})` }" />
      </span>
    </button>
  </nav>
</template>

<style scoped>
.flow {
  display: grid;
  grid-template-columns: repeat(8, minmax(0, 1fr));
  margin-bottom: 16px;
  background: var(--sj-surface);
  border: 1px solid var(--sj-border);
  border-radius: var(--sj-radius);
  box-shadow: var(--sj-shadow);
}
.step {
  all: unset;
  box-sizing: border-box;
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
  padding: 14px 14px 16px;
  cursor: pointer;
  transition: background-color var(--sj-fast);
}
.step + .step {
  border-left: 1px solid var(--sj-border);
}
.step:first-child {
  border-radius: var(--sj-radius) 0 0 var(--sj-radius);
}
.step:last-child {
  border-radius: 0 var(--sj-radius) var(--sj-radius) 0;
}
.step:hover {
  background: var(--sj-surface-2);
}
.step.current {
  background: var(--sj-primary-soft);
}
.step:focus-visible {
  outline: 2px solid var(--sj-primary);
  outline-offset: -2px;
}
.step-top {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  color: var(--sj-text-2);
}
.current .step-top {
  color: var(--sj-primary-text);
  font-weight: 600;
}
.step-mark {
  margin-left: auto;
  font-size: 15px;
}
.done .step-mark {
  color: var(--sj-success);
}
.warn .step-mark,
.warn .step-sub {
  color: var(--sj-warning);
}
.step-value {
  font-size: 19px;
  font-weight: 650;
  line-height: 1.35;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
.step-sub {
  min-height: 18px;
  font-size: 12px;
  line-height: 18px;
  color: var(--sj-text-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.step-bar {
  position: absolute;
  left: 14px;
  right: 14px;
  bottom: 8px;
  height: 3px;
  border-radius: 2px;
  background: var(--sj-track);
  overflow: hidden;
}
.step-bar > span {
  display: block;
  height: 100%;
  border-radius: 2px;
  background: var(--sj-primary);
  transform-origin: left;
  transition: transform var(--sj-slow) var(--sj-ease);
}

/* 放不下八列：折成 4 × 2，手机上 2 × 4 */
@media (max-width: 1240px) {
  .flow {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
  .step:first-child,
  .step:last-child {
    border-radius: 0;
  }
  .flow {
    overflow: hidden;
  }
  .step:nth-child(4n + 1) {
    border-left: none;
  }
  .step:nth-child(n + 5) {
    border-top: 1px solid var(--sj-border);
  }
}
@media (max-width: 760px) {
  .flow {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .step:nth-child(odd) {
    border-left: none;
  }
  .step:nth-child(even) {
    border-left: 1px solid var(--sj-border);
  }
  .step:nth-child(n + 3) {
    border-top: 1px solid var(--sj-border);
  }
}
</style>
