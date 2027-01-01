<script setup lang="ts">
// 项目图标。图形只有 assets/logo.svg 一份，网页标签与 README 也用它
import logo from '@/assets/logo.svg'
</script>

<template>
  <img class="brand-mark" :src="logo" alt="" draggable="false" />
</template>

<style scoped>
.brand-mark {
  display: block;
  flex: none;
}
</style>
