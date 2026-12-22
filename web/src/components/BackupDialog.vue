<script setup lang="ts">
/** 数据备份：磁盘余量、备份列表、立即备份与设置。 */
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'

import { backupApi } from '@/api'
import { describeError } from '@/api/crud'
import type { BackupSettings, BackupsOut, DiskOut } from '@/api/types'
import { useMutation } from '@/composables/useMutation'
import { formatBytes, formatTime } from '@/utils/format'

const open = defineModel<boolean>({ required: true })
defineProps<{ disks: DiskOut[] }>()

const status = ref<BackupsOut | null>(null)
const loadError = ref<string | null>(null)
const loading = ref(false)
const form = reactive<BackupSettings>({ enabled: true, hour: 3, keep: 7, include_keys: true })

const next = computed(() => {
  const value = status.value
  if (!value) return ''
  if (value.running) return '正在备份'
  if (value.waiting) return `已推迟：${value.waiting}`
  return value.next_run_at ? `下次：${formatTime(value.next_run_at)}` : '自动备份已关闭'
})

let timer: number | null = null
function stopFollowing(): void {
  if (timer !== null) window.clearTimeout(timer)
  timer = null
}

function follow(): void {
  stopFollowing()
  if (!open.value || !status.value?.running) return
  timer = window.setTimeout(async () => {
    try {
      status.value = await backupApi.status()
      if (!status.value.running && !status.value.error) ElMessage.success('备份完成')
    } catch {
      /* 下一轮再读 */
    }
    follow()
  }, 1500)
}
onBeforeUnmount(stopFollowing)

watch(open, async (visible) => {
  if (!visible) {
    stopFollowing()
    return
  }
  loading.value = true
  loadError.value = null
  try {
    status.value = await backupApi.status()
    Object.assign(form, status.value.settings)
    follow()
  } catch (error) {
    loadError.value = describeError(error)
  } finally {
    loading.value = false
  }
})

const create = useMutation(() => backupApi.create(), {
  success: '',
  onDone: (result: BackupsOut) => {
    status.value = result
    follow()
  },
})

const save = useMutation(() => backupApi.saveSettings({ ...form }), {
  success: '已保存',
  onDone: (result: BackupsOut) => {
    status.value = result
    Object.assign(form, result.settings)
  },
})

const HOURS = Array.from({ length: 24 }, (_, hour) => hour)

function used(disk: DiskOut): number {
  return disk.total_bytes ? Math.round(((disk.total_bytes - disk.free_bytes) / disk.total_bytes) * 100) : 0
}
function tone(level: DiskOut['level']): '' | 'warning' | 'exception' {
  return level === 'critical' ? 'exception' : level === 'warning' ? 'warning' : ''
}
</script>

<template>
  <el-dialog v-model="open" title="数据备份" width="min(720px, 94vw)">
    <el-alert v-if="loadError" type="error" :closable="false" show-icon :title="loadError" />
    <div v-loading="loading" class="body">
      <template v-if="status">
        <div v-for="disk in disks" :key="disk.label" class="disk">
          <span>{{ disk.label }}所在磁盘</span>
          <el-progress :percentage="used(disk)" :status="tone(disk.level)" class="bar" />
          <span class="muted">剩余 {{ formatBytes(disk.free_bytes) }} / {{ formatBytes(disk.total_bytes) }}</span>
        </div>

        <div class="head">
          <div>
            <div>{{ next }}</div>
            <div class="muted path">{{ status.directory }}</div>
          </div>
          <el-button
            type="primary"
            :loading="create.pending.value || status.running"
            @click="create.run(undefined)"
          >
            立即备份
          </el-button>
        </div>

        <el-alert v-if="status.error" type="error" :closable="false" show-icon :title="status.error" />
        <el-alert
          v-if="status.same_disk"
          type="warning"
          :closable="false"
          show-icon
          title="备份与数据在同一块磁盘上，磁盘损坏时会一起丢失"
        />
        <el-alert
          v-if="status.items[0]?.problems?.length"
          type="warning"
          :closable="false"
          show-icon
          :title="status.items[0].problems.join('；')"
        />

        <el-table :data="status.items" max-height="260" empty-text="还没有备份">
          <el-table-column label="时间" min-width="150">
            <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
          </el-table-column>
          <el-table-column label="方式" width="70">
            <template #default="{ row }">{{ row.trigger === 'auto' ? '自动' : '手动' }}</template>
          </el-table-column>
          <el-table-column label="大小" width="100" align="right">
            <template #default="{ row }">{{ formatBytes(row.total_bytes) }}</template>
          </el-table-column>
          <el-table-column label="密钥" width="70" align="center">
            <template #default="{ row }">{{ row.has_keys ? '有' : '无' }}</template>
          </el-table-column>
          <el-table-column label="名称" min-width="200">
            <template #default="{ row }"><span class="mono">{{ row.name }}</span></template>
          </el-table-column>
        </el-table>

        <el-form label-width="90px" class="form" @submit.prevent>
          <el-form-item label="自动备份">
            <el-switch v-model="form.enabled" aria-label="自动备份" />
          </el-form-item>
          <el-form-item v-if="form.enabled" label="每天">
            <el-select v-model="form.hour" class="short" aria-label="备份时间">
              <el-option v-for="hour in HOURS" :key="hour" :value="hour" :label="`${hour}:00`" />
            </el-select>
          </el-form-item>
          <el-form-item label="保留份数">
            <el-input-number v-model="form.keep" :min="1" :max="90" class="short" aria-label="保留份数" />
          </el-form-item>
          <el-form-item label="包含密钥">
            <el-switch v-model="form.include_keys" aria-label="包含密钥" />
          </el-form-item>
          <el-form-item>
            <el-button :loading="save.pending.value" @click="save.run(undefined)">保存设置</el-button>
          </el-form-item>
        </el-form>
      </template>
    </div>
  </el-dialog>
</template>

<style scoped>
.body {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-height: 160px;
}
.disk {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 12px;
}
.bar {
  flex: 1;
  min-width: 160px;
}
.head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.muted {
  color: var(--sj-text-3);
  font-size: 13px;
}
.path {
  overflow-wrap: anywhere;
}
.mono {
  font-family: var(--sj-mono);
  font-size: 13px;
}
.short {
  width: 130px;
}
.form .el-form-item {
  margin-bottom: 12px;
}
</style>
