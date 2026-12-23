<script setup lang="ts">
/** 一个数字卡片。页面监听了 click 才是按钮，否则只是静态数字。 */
import { computed, getCurrentInstance } from 'vue'

defineProps<{
  label: string
  value: string | number
  /** 数字下方的一行补充 */
  sub?: string
  icon?: string
  tone?: 'primary' | 'success' | 'warning' | 'danger' | 'info'
  /** 0-100，给了就在底部画进度条 */
  progress?: number | null
}>()
defineEmits<{ click: [] }>()

const instance = getCurrentInstance()
const clickable = computed(() => Boolean(instance?.vnode.props?.onClick))
</script>

<template>
  <component
    :is="clickable ? 'button' : 'div'"
    :type="clickable ? 'button' : undefined"
    class="stat"
    :class="[tone ?? 'primary', { clickable }]"
    @click="$emit('click')"
  >
    <div class="stat-top">
      <span class="stat-label">{{ label }}</span>
      <span v-if="icon" class="stat-icon"><el-icon><component :is="icon" /></el-icon></span>
    </div>
    <!-- 换 key 让数字变化时重新走一次入场动画：余光里能看出是哪一张变了 -->
    <div class="stat-value"><span :key="value" class="stat-num">{{ value }}</span></div>
    <div v-if="sub" class="stat-sub">{{ sub }}</div>
    <div v-if="progress !== undefined && progress !== null" class="stat-bar">
      <span :style="{ transform: `scaleX(${Math.max(0, Math.min(100, progress)) / 100})` }" />
    </div>
  </component>
</template>

<style scoped>
.stat {
  all: unset;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 16px 18px;
  background: var(--sj-surface);
  border: 1px solid var(--sj-border);
  border-radius: var(--sj-radius);
  box-shadow: var(--sj-shadow);
  transition:
    border-color var(--sj-fast),
    box-shadow var(--sj-normal) var(--sj-ease),
    transform var(--sj-normal) var(--sj-ease);
  min-width: 0;
}
.stat.clickable {
  cursor: pointer;
}
.stat.clickable:hover {
  border-color: var(--sj-border-strong);
  box-shadow: var(--sj-shadow-lg);
  transform: translateY(-2px);
}
.stat.clickable:active {
  transform: translateY(0) scale(0.99);
}
.stat.clickable:hover .stat-icon {
  transform: scale(1.08);
}
.stat:focus-visible {
  outline: 2px solid var(--sj-primary);
  outline-offset: 2px;
}
.stat-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.stat-label {
  font-size: 13px;
  color: var(--sj-text-2);
}
.stat-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: 10px;
  font-size: 17px;
  transition: transform var(--sj-normal) var(--sj-ease);
}
.stat-value {
  font-size: 27px;
  font-weight: 700;
  letter-spacing: -0.02em;
  line-height: 1.2;
  font-variant-numeric: tabular-nums;
}
@media (max-width: 520px) {
  .stat {
    padding: 12px 14px;
  }
  .stat-value {
    font-size: 21px;
  }
}
.stat-num {
  display: inline-block;
  animation: sj-rise var(--sj-slow) var(--sj-ease);
}
.stat-sub {
  font-size: 12px;
  color: var(--sj-text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.stat-bar {
  margin-top: 8px;
  height: 5px;
  border-radius: 999px;
  background: var(--sj-info-soft);
  overflow: hidden;
}
.stat-bar span {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: currentColor;
  transform-origin: left;
  transition: transform var(--sj-slow) var(--sj-ease);
}
.primary .stat-icon { background: var(--sj-primary-soft); color: var(--sj-primary); }
.success .stat-icon { background: var(--sj-success-soft); color: var(--sj-success); }
.warning .stat-icon { background: var(--sj-warning-soft); color: var(--sj-warning); }
.danger .stat-icon { background: var(--sj-danger-soft); color: var(--sj-danger); }
.info .stat-icon { background: var(--sj-info-soft); color: var(--sj-text-2); }
.primary .stat-bar { color: var(--sj-primary); }
.success .stat-bar { color: var(--sj-success); }
.warning .stat-bar { color: var(--sj-warning); }
.danger .stat-bar { color: var(--sj-danger); }
.info .stat-bar { color: var(--sj-text-3); }
</style>
