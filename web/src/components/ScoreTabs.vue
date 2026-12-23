<script setup lang="ts">
/** 成绩页的二级菜单。统计、跨场次汇总与代码相似度不在侧栏，只从这里进。 */
import { useRoute, useRouter } from 'vue-router'

const TABS = [
  { name: 'scores', label: '成绩' },
  { name: 'scores-stats', label: '统计与排名' },
  { name: 'scores-summary', label: '跨场次汇总' },
  { name: 'scores-similarity', label: '代码相似度' },
]

const route = useRoute()
const router = useRouter()

function go(name: string | number | boolean | undefined) {
  if (typeof name === 'string' && name !== route.name) router.push({ name })
}
</script>

<template>
  <el-radio-group :model-value="route.name" size="small" class="score-tabs" @update:model-value="go">
    <el-radio-button v-for="tab in TABS" :key="tab.name" :value="tab.name">{{ tab.label }}</el-radio-button>
  </el-radio-group>
</template>

<style scoped>
.score-tabs {
  margin-top: 8px;
}
</style>
