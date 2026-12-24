<script setup lang="ts">
/** 导入其他评测系统的成绩表（§4.19）：选文件 → 核对考号列与每列对应的题 → 写入。 */
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'

import { scoreApi } from '@/api'
import type { ScoreImportMapping } from '@/api/scores'
import type { ScoreImportColumn, ScoreImportOut, ScoreImportPreviewOut } from '@/api/types'
import FormDialog from '@/components/FormDialog.vue'

const visible = defineModel<boolean>({ required: true })
const props = defineProps<{ contestId: number | null }>()
const emit = defineEmits<{ done: [] }>()

const file = ref<File | null>(null)
const preview = ref<ScoreImportPreviewOut | null>(null)
const result = ref<ScoreImportOut | null>(null)
const keyColumn = ref(0)
/** 列号 → 题目标识（空串 = 不导入）与满分 */
const picks = reactive<Record<number, { problem: string; max: number }>>({})
const loading = ref(false)
const submitting = ref(false)
const input = ref<HTMLInputElement | null>(null)

watch(visible, (open) => {
  if (!open) return
  file.value = null
  preview.value = null
  result.value = null
})

const FULL_SCORE = 100

async function load(key?: number): Promise<void> {
  if (!props.contestId || !file.value) return
  loading.value = true
  try {
    const found = await scoreApi.importPreview(props.contestId, file.value, key)
    const builtin = new Set((found.problems ?? []).filter((p) => p.builtin).map((p) => p.ident))
    for (const column of found.columns ?? []) {
      const problem = column.problem && !builtin.has(column.problem) ? column.problem : ''
      picks[column.index] = { problem, max: column.max_score || Math.max(FULL_SCORE, column.highest ?? 0) }
    }
    keyColumn.value = found.key_column
    preview.value = found
  } catch (err) {
    ElMessage.error((err as Error).message)
    // 换考号列失败：退回原来那一列，已经选好的不丢
    if (preview.value) keyColumn.value = preview.value.key_column
    else file.value = null
  } finally {
    loading.value = false
  }
}

function pick(event: Event): void {
  const target = event.target as HTMLInputElement
  const chosen = target.files?.[0]
  target.value = ''
  if (!chosen) return
  file.value = chosen
  preview.value = null
  result.value = null
  void load()
}

const problems = computed(() => preview.value?.problems ?? [])
const keyOptions = computed(() => (preview.value?.columns ?? []).filter((column) => column.matched))
/** 能当成绩的列：考号列与整列空的不列 */
const columns = computed(() =>
  (preview.value?.columns ?? []).filter(
    (column) => column.index !== preview.value?.key_column && (column.readable || column.unreadable),
  ),
)
const chosen = computed(() => columns.value.filter((column) => picks[column.index]?.problem))
const repeated = computed(() => {
  const idents = chosen.value.map((column) => picks[column.index].problem)
  return new Set(idents.filter((ident, index) => idents.indexOf(ident) !== index))
})

function warning(column: ScoreImportColumn): string {
  const { problem, max } = picks[column.index]
  if (!problem) return ''
  if (repeated.value.has(problem)) return '这道题选了不止一列'
  if (!column.max_score && (column.highest ?? 0) > max) return `最高 ${column.highest} 分，高于满分`
  return ''
}

const blocked = computed(() => !chosen.value.length || chosen.value.some((column) => warning(column)))

function existing(ident: string): string {
  const problem = problems.value.find((item) => item.ident === ident)
  if (!problem?.existing) return ''
  const replaced = problem.existing - problem.manual
  return [replaced ? `已有 ${replaced} 条，同一选手的会被覆盖` : '', problem.manual ? `手工录入 ${problem.manual} 条保留` : '']
    .filter(Boolean)
    .join('；')
}

async function submit(): Promise<void> {
  if (!props.contestId || !file.value || !preview.value) return
  submitting.value = true
  try {
    const mapping: ScoreImportMapping[] = chosen.value.map((column) => ({
      column: column.index,
      problem: picks[column.index].problem,
      max_score: picks[column.index].max,
    }))
    const report = await scoreApi.importTable(props.contestId, file.value, preview.value.key_column, mapping)
    emit('done')
    ElMessage.success(
      `已导入 ${report.imported} 条` +
        (report.empty ? ` · 空 ${report.empty}` : '') +
        (report.manual ? ` · 保留手工录入 ${report.manual}` : ''),
    )
    if (report.unreadable?.length) result.value = report
    else visible.value = false
  } catch (err) {
    ElMessage.error((err as Error).message)
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <FormDialog
    v-model="visible"
    title="导入成绩"
    width="min(860px, 96vw)"
    :confirm-text="chosen.length ? `导入 ${chosen.length} 道题` : '导入'"
    :submitting="submitting"
    :disabled="!preview || !!result || loading || blocked"
    @submit="submit"
  >
    <div class="bar">
      <el-button :type="file ? 'default' : 'primary'" :loading="loading" :disabled="submitting" @click="input?.click()">
        选择成绩表
      </el-button>
      <input ref="input" type="file" accept=".csv,.tsv,.txt,.xls,.xlsx,.html,.htm,.cdf" hidden @change="pick" />
      <span v-if="file" class="mono">{{ file.name }}</span>
      <span v-else class="cell-sub">CSV · Excel · HTML · LemonLime .cdf</span>
      <el-tag v-if="preview" effect="plain">{{ preview.format }}</el-tag>
    </div>

    <template v-if="result">
      <el-alert type="warning" :closable="false" show-icon :title="`${result.unreadable?.length} 格读不出分数，未导入`" />
      <el-table :data="result.unreadable" max-height="360">
        <el-table-column label="选手" prop="player_no" width="160" />
        <el-table-column label="题目" prop="problem" width="160" />
        <el-table-column label="表里写的" prop="value" />
      </el-table>
    </template>

    <template v-else-if="preview">
      <div class="bar">
        <span>{{ preview.key_kind === 'no' ? '考号列' : '姓名列' }}</span>
        <el-select
          v-model="keyColumn"
          class="key"
          aria-label="考号列"
          :disabled="loading || submitting"
          @change="(value: number) => load(value)"
        >
          <el-option v-for="column in keyOptions" :key="column.index" :label="column.header" :value="column.index" />
        </el-select>
        <span class="cell-sub">对上 {{ preview.matched }} / {{ preview.players }} 名选手</span>
      </div>
      <el-alert
        v-if="preview.unmatched?.length"
        type="warning"
        :closable="false"
        show-icon
        :title="`不在本场次，不导入：${preview.unmatched.slice(0, 20).join('、')}${preview.unmatched.length > 20 ? ' …' : ''}`"
      />
      <el-alert
        v-if="preview.duplicated?.length"
        type="error"
        :closable="false"
        show-icon
        :title="`表里出现多次，不导入：${preview.duplicated.slice(0, 20).join('、')}${preview.duplicated.length > 20 ? ' …' : ''}`"
      />

      <el-table v-loading="loading" :data="columns" row-key="index" max-height="420" empty-text="没有成绩列">
        <el-table-column label="表里的列" min-width="150">
          <template #default="{ row }">
            <div>{{ row.header }}</div>
            <div class="cell-sub mono">{{ row.samples.join(' · ') }}</div>
          </template>
        </el-table-column>
        <el-table-column label="对应题目" min-width="190">
          <template #default="{ row }">
            <el-select v-model="picks[row.index].problem" size="small" placeholder="不导入" aria-label="对应题目" :disabled="submitting">
              <el-option label="不导入" value="" />
              <el-option
                v-for="problem in problems"
                :key="problem.ident"
                :value="problem.ident"
                :disabled="problem.builtin"
                :label="`${problem.title ? `${problem.title}（${problem.ident}）` : problem.ident}${problem.builtin ? ' · 自带评测' : ''}`"
              />
            </el-select>
            <div v-if="warning(row)" class="error-text">{{ warning(row) }}</div>
            <div v-else-if="existing(picks[row.index].problem)" class="cell-sub">
              {{ existing(picks[row.index].problem) }}
            </div>
          </template>
        </el-table-column>
        <el-table-column label="满分" width="130">
          <template #default="{ row }">
            <span v-if="row.max_score">{{ row.max_score }}</span>
            <el-input-number
              v-else
              v-model="picks[row.index].max"
              size="small"
              :min="1"
              :max="1000000"
              :precision="0"
              :value-on-clear="FULL_SCORE"
              controls-position="right"
              class="full"
              aria-label="满分"
              :disabled="submitting || !picks[row.index].problem"
            />
          </template>
        </el-table-column>
        <el-table-column label="分数" width="170">
          <template #default="{ row }">
            <div>{{ row.readable }} 格</div>
            <div v-if="row.unreadable" :class="picks[row.index].problem ? 'error-text' : 'cell-sub'">
              读不出 {{ row.unreadable }}：{{ row.unreadable_samples.join('、') }}
            </div>
          </template>
        </el-table-column>
      </el-table>
      <p v-if="!problems.length" class="error-text">本场次没有登记题目</p>
    </template>
  </FormDialog>
</template>

<style scoped>
.bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 12px;
}
.key {
  width: 200px;
}
.full {
  width: 100px;
}
.el-alert {
  margin-bottom: 12px;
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
  overflow-wrap: anywhere;
}
</style>
