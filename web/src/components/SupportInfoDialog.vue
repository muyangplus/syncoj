<script setup lang="ts">
/** 复制诊断信息：先让人看到要贴出去的是什么，再复制。 */
import { ref, watch } from 'vue'
import { ElMessage } from 'element-plus'

import { updateApi } from '@/api'
import { describeError } from '@/api/crud'

const open = defineModel<boolean>({ required: true })

const text = ref('')
const error = ref<string | null>(null)
const loading = ref(false)
const area = ref<HTMLTextAreaElement | null>(null)

watch(open, async (visible) => {
  if (!visible) return
  loading.value = true
  error.value = null
  try {
    text.value = (await updateApi.supportInfo()).text
  } catch (reason) {
    error.value = describeError(reason)
  } finally {
    loading.value = false
  }
})

/** 管理端多半是局域网里的 http 地址，那里没有 `navigator.clipboard`：直接选中文本框复制。 */
function copy(): void {
  area.value?.select()
  if (document.execCommand('copy')) {
    ElMessage.success('已复制诊断信息')
    open.value = false
  } else {
    ElMessage.warning('复制失败，请手动复制')
  }
}
</script>

<template>
  <el-dialog v-model="open" title="诊断信息" width="min(620px, 94vw)">
    <el-alert v-if="error" type="error" :closable="false" show-icon :title="error" />
    <textarea v-else ref="area" v-loading="loading" class="info" readonly aria-label="诊断信息" :value="text" />
    <template #footer>
      <el-button type="primary" :disabled="loading || !!error" @click="copy">复制</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.info {
  display: block;
  box-sizing: border-box;
  width: 100%;
  height: 340px;
  padding: 12px;
  border: 1px solid var(--sj-border);
  border-radius: 8px;
  background: var(--sj-surface-2);
  color: var(--sj-text);
  font-family: var(--sj-mono);
  font-size: 13px;
  line-height: 1.7;
  resize: vertical;
}
</style>
