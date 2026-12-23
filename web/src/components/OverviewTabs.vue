<script setup lang="ts">
/** 选手状态页的二级菜单：列表 / 座位图。座位图不在侧栏，只从这里进。 */
import { useRoute, useRouter } from 'vue-router'

const route = useRoute()
const router = useRouter()

function go(name: string | number | boolean | undefined) {
  if (typeof name === 'string' && name !== route.name) router.push({ name })
}
</script>

<template>
  <el-radio-group :model-value="route.name" size="small" class="overview-tabs" @update:model-value="go">
    <el-radio-button value="overview">列表</el-radio-button>
    <el-radio-button value="seats">座位图</el-radio-button>
  </el-radio-group>
</template>

<style scoped>
.overview-tabs {
  margin-top: 8px;
}
</style>
