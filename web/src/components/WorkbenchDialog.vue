<script setup lang="ts">
/**
 * 「用 OI 工作台出题」：给当前场次签发一枚访问令牌，并给出启动命令、服务器地址与令牌。
 *
 * 工作台直接运行出题人的本地代码、没有沙箱，所以只在出题人自己的电脑上跑：这里不启动、不嵌入它。
 * 三样分开复制：令牌拼进命令行会留在 shell 历史与进程列表里。
 */
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'

import { accessTokenApi } from '@/api'
import { settingsApi } from '@/api/settings'
import type { AccessTokenIssuedOut } from '@/api/types'
import { useMutation } from '@/composables/useMutation'
import { useContestStore } from '@/stores/contest'
import { formatTime } from '@/utils/format'
import { apiOrigin } from '@/publicMode'
import { writeClipboard } from '@/utils/clipboard'

const open = defineModel<boolean>({ required: true })
const contests = useContestStore()

const DAYS = [
  { value: 1, label: '1 天' },
  { value: 7, label: '7 天' },
  { value: 30, label: '30 天' },
]
/** 令牌名称的长度上限（与服务端一致）。 */
const MAX_NAME = 64

const days = ref(7)
const command = ref('')
const draft = ref<string | null>(null)
const issued = ref<AccessTokenIssuedOut | null>(null)
/** 打开时锁定场次：签发之后顶栏切换场次，也不会让人误以为令牌跟着变。 */
const target = ref<{ id: number; name: string } | null>(null)

watch(open, async (value) => {
  // 关掉就忘掉令牌：明文只在这一次打开期间存在
  issued.value = null
  draft.value = null
  if (!value) return
  days.value = 7
  const current = contests.contests.find((item) => item.id === contests.currentId)
  target.value = current ? { id: current.id, name: current.name } : null
  try {
    command.value = (await settingsApi.workbench()).command
  } catch (err) {
    ElMessage.error((err as Error).message)
  }
})

const issue = useMutation(
  () =>
    accessTokenApi.issue({
      name: `OI 工作台 · ${target.value!.name}`.slice(0, MAX_NAME),
      contest_ids: [target.value!.id],
      expires_days: days.value,
      permissions: ['import'],
    }),
  { success: '已签发', onDone: (result) => { if (open.value) issued.value = result } },
)

const saveCommand = useMutation(() => settingsApi.saveWorkbench(draft.value ?? ''), {
  success: '已保存',
  onDone: (result) => {
    command.value = result.command
    draft.value = null
  },
})

const rows = computed(() => [
  { label: '服务器地址', value: apiOrigin() },
  { label: '令牌', value: issued.value?.token ?? '' },
])

async function copy(text: string, what: string): Promise<void> {
  try {
    await writeClipboard(text)
    ElMessage.success(`已复制${what}`)
  } catch {
    ElMessage.warning('复制失败，请手动选中复制')
  }
}
</script>

<template>
  <el-dialog
    v-model="open"
    :title="`用 OI 工作台出题 · ${target?.name ?? ''}`"
    width="min(600px, calc(100vw - 32px))"
    :close-on-click-modal="!issued"
  >
    <el-alert type="warning" :closable="false" show-icon title="在自己的电脑上运行，不要装在考试服务器上" />

    <el-form label-position="top" class="form" @submit.prevent>
      <el-form-item label="启动命令">
        <div v-if="draft === null" class="line">
          <code class="value">{{ command }}</code>
          <el-button @click="copy(command, '启动命令')">复制</el-button>
          <el-button link type="primary" @click="draft = command">修改</el-button>
        </div>
        <div v-else class="line">
          <el-input v-model="draft" maxlength="300" placeholder="留空恢复默认" />
          <el-button type="primary" :loading="saveCommand.pending.value" @click="saveCommand.run(undefined)">
            保存
          </el-button>
          <el-button @click="draft = null">取消</el-button>
        </div>
      </el-form-item>

      <template v-if="issued">
        <el-form-item v-for="row in rows" :key="row.label" :label="row.label">
          <div class="line">
            <code class="value">{{ row.value }}</code>
            <el-button @click="copy(row.value, row.label)">复制</el-button>
          </div>
        </el-form-item>
        <div class="sub">令牌仅显示这一次 · {{ issued.expires_at ? formatTime(issued.expires_at) : '' }} 到期</div>
      </template>
      <el-form-item v-else label="令牌有效期">
        <el-radio-group v-model="days">
          <el-radio-button v-for="item in DAYS" :key="item.value" :value="item.value">{{ item.label }}</el-radio-button>
        </el-radio-group>
      </el-form-item>
    </el-form>

    <template #footer>
      <el-button @click="open = false">关闭</el-button>
      <el-button
        v-if="!issued"
        type="primary"
        :disabled="!target"
        :loading="issue.pending.value"
        @click="issue.run(undefined)"
      >
        签发令牌
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.form {
  margin-top: 14px;
}
.line {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
}
.line :deep(.el-button + .el-button) {
  margin-left: 0;
}
.value {
  flex: 1;
  min-width: 0;
  padding: 6px 10px;
  border: 1px solid var(--sj-border);
  border-radius: var(--sj-radius-sm);
  background: var(--sj-surface-2);
  color: var(--sj-text);
  font-family: var(--sj-mono);
  font-size: 13px;
  line-height: 1.5;
  word-break: break-all;
  user-select: all;
}
.sub {
  font-size: 12px;
  color: var(--sj-text-3);
}
</style>
