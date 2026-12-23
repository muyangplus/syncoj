<script setup lang="ts">
/** 手工补交代码（§4.14）：选人 → 选文件或文件夹 → 核对放到哪、归哪题 → 逐个上传。 */
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'

import { fileApi } from '@/api'
import type { ManualSubmitPreviewItem, PlayerOut } from '@/api/types'
import FormDialog from '@/components/FormDialog.vue'
import { formatBytes, formatTime } from '@/utils/format'

const visible = defineModel<boolean>({ required: true })
const props = defineProps<{
  contestId: number | null
  players: PlayerOut[]
  /** 打开时预选的选手 */
  playerId: number | null
}>()
const emit = defineEmits<{ done: [] }>()

/** 一次最多带多少个文件（服务端预览的上限） */
const MAX_FILES = 200

interface Item {
  key: number
  file: File
  /** 拷出来时的名字；选文件夹时带目录 */
  source: string
  /** 拿去算位置的名字：`source`，或教师改过的路径 */
  name: string
  path: string
  preview: ManualSubmitPreviewItem | null
  state: 'ready' | 'uploading' | 'done' | 'unchanged' | 'failed'
  error: string
}

const player = ref<number | null>(null)
const items = ref<Item[]>([])
const submitting = ref(false)
const previewing = ref(false)
const fileInput = ref<HTMLInputElement | null>(null)
const folderInput = ref<HTMLInputElement | null>(null)
let nextKey = 0
let generation = 0

watch(visible, (open) => {
  if (!open) return
  player.value = props.playerId
  items.value = []
})

/** 按当前选手算出每个文件的位置与题目。 */
async function refresh(): Promise<void> {
  const rows = [...items.value]
  if (!props.contestId || !player.value || !rows.length) return
  const mine = ++generation
  previewing.value = true
  try {
    const result = await fileApi.manualPreview(props.contestId, player.value, rows.map((item) => item.name))
    if (mine !== generation) return
    rows.forEach((item, index) => {
      item.preview = result.items[index]
      item.path = result.items[index].path
    })
  } catch (err) {
    if (mine === generation) ElMessage.error((err as Error).message)
  } finally {
    if (mine === generation) previewing.value = false
  }
}

/** 教师改了一行的位置：按改后的重新归题。 */
function edited(item: Item): void {
  item.name = item.path || item.source
  item.state = 'ready'
  item.error = ''
  void refresh()
}

watch(player, () => {
  // 换了选手：传给上一位的不算数，全部重新来
  for (const item of items.value) {
    item.preview = null
    item.state = 'ready'
    item.error = ''
  }
  void refresh()
})

function pick(event: Event): void {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  const room = MAX_FILES - items.value.length
  if (files.length > room) ElMessage.warning(`一次最多 ${MAX_FILES} 个文件`)
  for (const file of files.slice(0, room)) {
    const source = file.webkitRelativePath || file.name
    items.value.push({ key: nextKey++, file, source, name: source, path: source, preview: null, state: 'ready', error: '' })
  }
  void refresh()
}

function drop(key: number): void {
  items.value = items.value.filter((item) => item.key !== key)
}

const duplicated = computed(() => {
  const count = new Map<string, number>()
  for (const item of items.value) count.set(item.path, (count.get(item.path) ?? 0) + 1)
  return new Set([...count].filter(([, n]) => n > 1).map(([path]) => path))
})

function problemOf(item: Item): string {
  if (item.error) return item.error
  if (item.preview?.error) return item.preview.error
  if (duplicated.value.has(item.path)) return '与另一个文件的位置相同'
  return ''
}

const finished = (item: Item): boolean => item.state === 'done' || item.state === 'unchanged'
/** 能传的：位置合法、归得到题、没传过。上次失败的可以再试。 */
const pending = computed(() =>
  items.value.filter(
    (item) => item.preview && !item.preview.error && !duplicated.value.has(item.path) && !finished(item),
  ),
)

async function submit(): Promise<void> {
  if (!props.contestId || !player.value) return
  submitting.value = true
  let stored = 0
  let queued = false
  let failed = 0
  try {
    for (const item of [...pending.value]) {
      item.state = 'uploading'
      item.error = ''
      try {
        const result = await fileApi.manualSubmit(props.contestId, player.value, item.path, item.file)
        item.state = result.unchanged ? 'unchanged' : 'done'
        if (!result.unchanged) stored++
        queued = queued || result.judge_queued
      } catch (err) {
        item.state = 'failed'
        item.error = (err as Error).message
        failed++
      }
    }
  } finally {
    submitting.value = false
  }
  emit('done')
  if (failed) {
    ElMessage.error(`${failed} 个文件没有补交成功`)
    return
  }
  ElMessage.success(stored ? `已补交 ${stored} 个文件${queued ? '，已排评测' : ''}` : '与已收到的代码相同，没有改动')
  if (items.value.every(finished)) visible.value = false
}
</script>

<template>
  <FormDialog
    v-model="visible"
    title="补交代码"
    width="min(820px, 96vw)"
    :confirm-text="pending.length ? `补交 ${pending.length} 个文件` : '补交'"
    :submitting="submitting"
    :disabled="!player || !pending.length || previewing"
    @submit="submit"
  >
    <div class="bar">
      <el-select v-model="player" filterable placeholder="选手" aria-label="选手" class="who" :disabled="submitting">
        <el-option
          v-for="item in players"
          :key="item.id"
          :label="`${item.player_no}${item.name ? ' ' + item.name : ''}`"
          :value="item.id"
        />
      </el-select>
      <el-button :disabled="!player || submitting" @click="fileInput?.click()">选择文件</el-button>
      <el-button :disabled="!player || submitting" @click="folderInput?.click()">选择文件夹</el-button>
      <input ref="fileInput" type="file" multiple hidden @change="pick" />
      <input ref="folderInput" type="file" webkitdirectory hidden @change="pick" />
    </div>

    <el-table v-if="items.length" v-loading="previewing" :data="items" row-key="key" max-height="420">
      <el-table-column label="文件" min-width="150">
        <template #default="{ row }">
          <div class="mono">{{ row.source }}</div>
          <div class="cell-sub">{{ formatBytes(row.file.size) }}</div>
        </template>
      </el-table-column>
      <el-table-column label="放到" min-width="190">
        <template #default="{ row }">
          <el-input
            v-model="row.path"
            size="small"
            aria-label="放到"
            :disabled="submitting || finished(row)"
            @change="edited(row)"
          />
          <div v-if="problemOf(row)" class="error-text">{{ problemOf(row) }}</div>
        </template>
      </el-table-column>
      <el-table-column label="题目" width="90">
        <template #default="{ row }">
          <el-tag v-if="row.preview?.problem" effect="plain">{{ row.preview.problem }}</el-tag>
          <span v-else class="cell-sub">—</span>
        </template>
      </el-table-column>
      <el-table-column label="替换" width="150">
        <template #default="{ row }">
          <template v-if="row.preview?.current_received_at">
            <div class="cell-sub">{{ formatTime(row.preview.current_received_at) }}</div>
            <div class="cell-sub">{{ formatBytes(row.preview.current_size ?? 0) }}</div>
          </template>
          <span v-else class="cell-sub">—</span>
        </template>
      </el-table-column>
      <el-table-column label="" width="84" align="right">
        <template #default="{ row }">
          <el-tag v-if="row.state === 'done'" type="success" effect="light">已补交</el-tag>
          <el-tag v-else-if="row.state === 'unchanged'" type="info" effect="plain">相同</el-tag>
          <el-tag v-else-if="row.state === 'uploading'" type="info" effect="plain">上传中</el-tag>
          <el-button v-else link type="danger" size="small" :disabled="submitting" @click="drop(row.key)">
            移除
          </el-button>
        </template>
      </el-table-column>
    </el-table>
  </FormDialog>
</template>

<style scoped>
.bar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}
.bar .el-button {
  margin: 0;
}
.who {
  width: 220px;
}
.mono {
  font-family: var(--sj-mono);
  font-size: 12px;
  overflow-wrap: anywhere;
}
.cell-sub {
  font-size: 12px;
  color: var(--sj-text-3);
}
.error-text {
  margin-top: 2px;
  font-size: 12px;
  color: var(--sj-danger);
}
</style>
