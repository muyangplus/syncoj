<script setup lang="ts">
/** 评测页的二级菜单。环境管理不在侧栏，只从这里进。 */
import { useRoute, useRouter } from 'vue-router'

const TABS = [
  { name: 'judge', label: '评测' },
  { name: 'judge-environment', label: '环境管理' },
]

const route = useRoute()
const router = useRouter()

function go(name: string | number | boolean | undefined) {
  if (typeof name === 'string' && name !== route.name) router.push({ name })
}
</script>

<template>
  <el-radio-group :model-value="route.name" size="small" class="judge-tabs" @update:model-value="go">
    <el-radio-button v-for="tab in TABS" :key="tab.name" :value="tab.name">{{ tab.label }}</el-radio-button>
  </el-radio-group>
</template>

<style scoped>
.judge-tabs {
  margin-top: 8px;
}
</style>
