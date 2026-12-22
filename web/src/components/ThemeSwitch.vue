<script setup lang="ts">
/** 明暗切换：浅色 / 深色 / 跟随系统。管理端顶栏与三个免登录页共用。 */
import { useTheme } from '@/composables/useTheme'
import type { ThemeMode } from '@/composables/useTheme'

const { mode, theme, setMode } = useTheme()

const OPTIONS: { value: ThemeMode; label: string; icon: string }[] = [
  { value: 'light', label: '浅色', icon: 'Sunny' },
  { value: 'dark', label: '深色', icon: 'Moon' },
  { value: 'system', label: '跟随系统', icon: 'Monitor' },
]
</script>

<template>
  <el-dropdown trigger="click" @command="setMode">
    <button type="button" class="theme-btn" title="外观" aria-label="外观">
      <el-icon><component :is="theme === 'dark' ? 'Moon' : 'Sunny'" /></el-icon>
    </button>
    <template #dropdown>
      <el-dropdown-menu>
        <el-dropdown-item
          v-for="item in OPTIONS"
          :key="item.value"
          :command="item.value"
          :class="{ 'theme-current': mode === item.value }"
          :aria-current="mode === item.value ? 'true' : undefined"
        >
          <el-icon><component :is="item.icon" /></el-icon>{{ item.label }}
        </el-dropdown-item>
      </el-dropdown-menu>
    </template>
  </el-dropdown>
</template>

<style scoped>
.theme-btn {
  all: unset;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: 8px;
  color: var(--sj-text-2);
  cursor: pointer;
  font-size: 17px;
}
.theme-btn:hover {
  background: var(--sj-surface-2);
}
.theme-btn:focus-visible {
  outline: 2px solid var(--sj-primary);
  outline-offset: 2px;
}
</style>

<!-- 下拉菜单传送到 body，scoped 够不着 -->
<style>
.el-dropdown-menu__item.theme-current {
  color: var(--sj-primary-text);
  font-weight: 600;
}
</style>
