<script setup lang="ts">
/** 从其他场次选题（§4.16）：选场次、勾题、改冲突的标识。冲突以服务端为准，这里只提前标出来。 */
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'

import { problemApi } from '@/api'
import type { ProblemOut } from '@/api/types'
import FormDialog from '@/components/FormDialog.vue'
import { useMutation } from '@/composables/useMutation'
import { useContestStore } from '@/stores/contest'

const props = defineProps<{ modelValue: boolean; contestId: number | null }>()
const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  picked: []
}>()

const visible = computed({
  get: () => props.modelValue,
  set: (value: boolean) => emit('update:modelValue', value),
})

const contestStore = useContestStore()
const sources = computed(() => contestStore.contests.filter((item) => item.id !== props.contestId))

const sourceId = ref<number | null>(null)
const rows = ref<ProblemOut[]>([])
const selected = ref<ProblemOut[]>([])
/** 题目 id → 在本场次里的标识 */
const idents = ref<Record<number, string>>({})
const taken = ref<Set<string>>(new Set())
const loading = ref(false)

watch(visible, async (open) => {
  if (!open || !props.contestId) return
  sourceId.value = null
  rows.value = []
  selected.value = []
  try {
    taken.value = new Set((await problemApi.list(props.contestId)).items.map((row) => row.ident))
  } catch (err) {
    ElMessage.error((err as Error).message)
  }
})

watch(sourceId, async (id) => {
  rows.value = []
  selected.value = []
  if (!id) return
  loading.value = true
  try {
    const { items } = await problemApi.list(id)
    if (sourceId.value !== id) return
    idents.value = Object.fromEntries(items.map((row) => [row.id, row.ident]))
    rows.value = items
  } catch (err) {
    ElMessage.error((err as Error).message)
  } finally {
    if (sourceId.value === id) loading.value = false
  }
})

function identOf(row: ProblemOut): string {
  return (idents.value[row.id] ?? '').trim()
}

function problemWith(row: ProblemOut): string {
  if (!selected.value.some((item) => item.id === row.id)) return ''
  const ident = identOf(row)
  if (!ident) return '不能为空'
  if (taken.value.has(ident)) return '本场次已有'
  return selected.value.some((item) => item.id !== row.id && identOf(item) === ident) ? '重复' : ''
}

const blocked = computed(() => !selected.value.length || selected.value.some((row) => problemWith(row)))

const pick = useMutation(
  () => {
    if (!props.contestId) throw new Error('未选择场次')
    const chosen = new Set(selected.value.map((row) => row.id))
    return problemApi.copy(props.contestId, {
      // 按原场次的顺序，不按勾选的先后
      items: rows.value
        .filter((row) => chosen.has(row.id))
        .map((row) => ({ problem_id: row.id, ident: identOf(row) })),
    })
  },
  {
    success: (result) => `已加入 ${result.problems?.length ?? 0} 道题`,
    onDone: () => {
      visible.value = false
      emit('picked')
    },
  },
)
</script>

<template>
  <FormDialog
    v-model="visible"
    title="从其他场次选题"
    width="min(720px, calc(100vw - 32px))"
    :submitting="pick.pending.value"
    :disabled="blocked"
    :confirm-text="selected.length ? `加入 ${selected.length} 道` : '加入'"
    @submit="pick.run(undefined)"
  >
    <el-select v-model="sourceId" filterable placeholder="选择场次" class="source" aria-label="场次">
      <el-option
        v-for="item in sources"
        :key="item.id"
        :value="item.id"
        :label="item.status === 'archived' ? `${item.name}（已归档）` : item.name"
      />
    </el-select>
    <el-table
      v-loading="loading"
      :data="rows"
      row-key="id"
      max-height="420"
      @selection-change="(value: ProblemOut[]) => (selected = value)"
    >
      <el-table-column type="selection" width="44" />
      <el-table-column label="题目" min-width="150">
        <template #default="{ row }">
          <div class="mono">{{ row.ident }}</div>
          <div v-if="row.title" class="cell-sub">{{ row.title }}</div>
        </template>
      </el-table-column>
      <el-table-column label="评测" min-width="190">
        <template #default="{ row }">
          <template v-if="row.judge_mode === 'builtin'">
            自带评测<template v-if="row.testdata"> · {{ row.testdata.cases }} 个测试点</template>
            <template v-if="row.std"> · 标程</template>
            <el-tag v-if="!row.testdata" size="small" type="danger" effect="plain" class="tag">缺数据包</el-tag>
          </template>
          <span v-else class="muted">外部评测器</span>
        </template>
      </el-table-column>
      <el-table-column label="本场次标识" width="190">
        <template #default="{ row }">
          <el-input v-model="idents[row.id]" size="small" maxlength="64" :aria-label="`${row.ident} 的新标识`" />
          <div v-if="problemWith(row)" class="error-text">{{ problemWith(row) }}</div>
        </template>
      </el-table-column>
      <template #empty>{{ sourceId ? '该场次无题目' : '未选择场次' }}</template>
    </el-table>
  </FormDialog>
</template>

<style scoped>
.source {
  width: 100%;
  margin-bottom: 12px;
}
.tag {
  margin-left: 6px;
}
.muted,
.cell-sub {
  color: var(--el-text-color-secondary);
}
.cell-sub,
.error-text {
  font-size: 12px;
}
.error-text {
  color: var(--sj-danger);
}
</style>
