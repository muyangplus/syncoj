<script setup lang="ts">
/** 考后清理：删掉考试机上的选手代码与下发文件，逐台显示核对与清理的结果。 */
import { computed, ref, watch } from 'vue'

import { contestApi } from '@/api'
import type { CleanupMachineOut } from '@/api/types'
import ConfirmByNameDialog from '@/components/ConfirmByNameDialog.vue'
import DataTable from '@/components/DataTable.vue'
import PageShell from '@/components/PageShell.vue'
import SectionCard from '@/components/SectionCard.vue'
import StatCard from '@/components/StatCard.vue'
import { useContestData } from '@/composables/useContestData'
import { useMutation } from '@/composables/useMutation'
import { useContestStore } from '@/stores/contest'
import { formatBytes, formatTime } from '@/utils/format'

type State = CleanupMachineOut['state']

const STATES: Record<State, { label: string; type: 'info' | 'primary' | 'warning' | 'success' | 'danger' }> = {
  none: { label: '未清理', type: 'info' },
  pending: { label: '等待机器', type: 'primary' },
  blocked: { label: '有文件没回收', type: 'warning' },
  done: { label: '已清理', type: 'success' },
  failed: { label: '失败', type: 'danger' },
  cancelled: { label: '已取消', type: 'info' },
}

const contest = useContestStore()
const { data, loading, error, reload } = useContestData((id) => contestApi.cleanup(id), { interval: 5000 })

/** 切换场次后、新结果回来前，不显示上一场的机器。 */
const report = computed(() =>
  data.value && data.value.contest_id === contest.currentId ? data.value : null,
)
const all = computed(() => report.value?.machines ?? [])

const filter = ref<State | null>(null)
watch(() => contest.currentId, () => (filter.value = null))
const machines = computed(() =>
  filter.value ? all.value.filter((row) => row.state === filter.value) : all.value,
)
const count = (...states: State[]) => all.value.filter((row) => states.includes(row.state)).length

const cards = computed(() => [
  { state: 'done' as const, icon: 'CircleCheck', tone: 'success' as const, sub: `共 ${all.value.length} 台` },
  { state: 'pending' as const, icon: 'Clock', tone: 'primary' as const, sub: '下次心跳时执行' },
  { state: 'blocked' as const, icon: 'Warning', tone: 'warning' as const, sub: '没有删除' },
  { state: 'failed' as const, icon: 'CircleClose', tone: 'danger' as const, sub: '可重试' },
])

// ---- 清理（全场或一台） ----
const startOpen = ref(false)
const only = ref<CleanupMachineOut | null>(null)
const discardExtras = ref(false)
const todo = computed(() => all.value.filter((row) => row.state !== 'done' && row.state !== 'pending'))

function openStart(row: CleanupMachineOut | null): void {
  only.value = row
  discardExtras.value = false
  startOpen.value = true
}

const impact = computed(() => {
  const rows = only.value ? [only.value] : todo.value
  const lines = [
    only.value
      ? `${hostOf(only.value)}：${only.value.player_no} 的选手目录和下发文件`
      : `${rows.length} 台考试机上的选手目录和下发文件`,
  ]
  const missing = rows.filter((row) => row.missing_files).length
  if (missing) lines.push(`${missing} 台有代码没回收，会先停下等确认`)
  const offline = rows.filter((row) => !row.online).length
  if (offline) lines.push(`${offline} 台离线，下次开机联网时执行`)
  return lines
})

const start = useMutation(
  (contestId: number) =>
    contestApi.startCleanup(contestId, {
      confirm: contest.current?.name ?? '',
      discard_extras: discardExtras.value,
      agent_ids: only.value ? [only.value.agent_id] : null,
    }),
  { onDone: () => { startOpen.value = false; return reload() } },
)

const cancel = useMutation((contestId: number) => contestApi.cancelCleanup(contestId), { onDone: reload })

// ---- 同意丢弃一台机器上没回收的文件 ----
const allowRow = ref<CleanupMachineOut | null>(null)
const allowOpen = computed({
  get: () => allowRow.value !== null,
  set: (open: boolean) => {
    if (!open) allowRow.value = null
  },
})
const allow = useMutation(
  (row: CleanupMachineOut) => contestApi.allowCleanup(row.id as number, row.player_no),
  { onDone: () => { allowRow.value = null; return reload() } },
)

function hostOf(row: CleanupMachineOut): string {
  return row.hostname || row.machine_id
}
function fileLine(file: NonNullable<CleanupMachineOut['unsaved']>[number]): string {
  const note = file.kind === 'deploy' ? '，改过的下发文件' : file.extra ? '，不符合题目预设' : ''
  return `${file.path}（${formatBytes(file.size)}${note}）`
}
</script>

<template>
  <PageShell title="考后清理" :error="error" retryable @retry="reload">
    <template v-if="report" #sub>
      <p class="page-hint">{{ contest.current?.name }}</p>
    </template>
    <template #toolbar>
      <el-button
        v-if="count('pending')"
        :loading="cancel.pending.value"
        @click="contest.currentId && cancel.run(contest.currentId)"
      >
        取消等待中的
      </el-button>
      <el-button type="danger" :disabled="!report?.can_start || !todo.length" @click="openStart(null)">
        <el-icon><Delete /></el-icon>清理考试机
      </el-button>
    </template>

    <div v-if="report" class="cleanup">
      <el-alert v-if="!report.can_start" type="warning" :closable="false" show-icon title="场次还没有结束，不能清理" />
      <div class="stats">
        <StatCard
          v-for="card in cards"
          :key="card.state"
          :label="STATES[card.state].label"
          :value="count(card.state)"
          :sub="card.sub"
          :icon="card.icon"
          :tone="count(card.state) ? card.tone : 'info'"
          :class="{ picked: filter === card.state }"
          :aria-pressed="filter === card.state"
          @click="filter = filter === card.state ? null : card.state"
        />
      </div>

      <SectionCard title="机器" :meta="`${machines.length} 台`" flush>
        <template #extra>
          <el-button v-if="filter" size="small" @click="filter = null">显示全部</el-button>
        </template>
        <DataTable
          :rows="machines"
          :loading="loading && !report"
          :row-key="(row: CleanupMachineOut) => `${row.player_id}-${row.agent_id}`"
          empty-text="没有机器"
        >
          <template #columns>
            <el-table-column label="选手" min-width="140">
              <template #default="{ row }">
                <div>{{ row.player_name || row.player_no }}</div>
                <div class="cell-sub">
                  <span class="mono">{{ row.player_no }}</span>
                  <template v-if="row.seat"> · {{ row.seat }}</template>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="机器" min-width="150">
              <template #default="{ row }">
                <div>{{ hostOf(row) }}</div>
                <div class="cell-sub">
                  {{ row.online ? '在线' : `离线 · ${formatTime(row.last_seen_at)}` }}
                </div>
              </template>
            </el-table-column>
            <el-table-column label="代码" min-width="120">
              <template #default="{ row }">
                <div>已回收 {{ row.stored_files }} 个</div>
                <div v-if="row.missing_files" class="cell-sub warn">没收齐 {{ row.missing_files }} 个</div>
              </template>
            </el-table-column>
            <el-table-column label="清理" min-width="260">
              <template #default="{ row }">
                <el-tag size="small" effect="light" :type="STATES[row.state as State].type">
                  {{ STATES[row.state as State].label }}
                </el-tag>
                <div v-if="row.state === 'done'" class="cell-sub">
                  删除 {{ row.removed_files }} 个文件，{{ formatBytes(row.removed_bytes) }} ·
                  {{ formatTime(row.finished_at) }}
                </div>
                <div v-else-if="row.state === 'blocked'" class="cell-sub">
                  <div v-for="file in row.unsaved.slice(0, 3)" :key="file.kind + file.path">{{ fileLine(file) }}</div>
                  <div v-if="row.unsaved_total > 3">共 {{ row.unsaved_total }} 个</div>
                </div>
                <div v-else-if="row.error" class="cell-sub">{{ row.error }}</div>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="150">
              <template #default="{ row }">
                <el-button v-if="row.state === 'blocked'" link type="danger" @click="allowRow = row">
                  丢弃并清理
                </el-button>
                <el-button
                  v-if="row.state !== 'pending'"
                  link
                  type="primary"
                  :disabled="!report.can_start"
                  @click="openStart(row)"
                >
                  {{ row.state === 'none' ? '清理' : row.state === 'done' ? '再次清理' : '重试' }}
                </el-button>
              </template>
            </el-table-column>
          </template>
        </DataTable>
      </SectionCard>
    </div>

    <ConfirmByNameDialog
      v-model="startOpen"
      title="清理考试机"
      :expected="contest.current?.name ?? ''"
      detail="删除后无法恢复。选手目录里的所有文件都会删掉，不只是代码。"
      :impact="impact"
      confirm-text="清理"
      :submitting="start.pending.value"
      @confirm="contest.currentId && start.run(contest.currentId)"
    >
      <el-checkbox v-model="discardExtras">不符合题目预设的代码、改过的下发文件也直接删除</el-checkbox>
    </ConfirmByNameDialog>

    <ConfirmByNameDialog
      v-model="allowOpen"
      title="丢弃没有回收的文件"
      :expected="allowRow?.player_no ?? ''"
      detail="服务端没有这些内容，删除后无法恢复。"
      :impact="(allowRow?.unsaved ?? []).map(fileLine)"
      confirm-text="丢弃并清理"
      :submitting="allow.pending.value"
      @confirm="allowRow && allow.run(allowRow)"
    />
  </PageShell>
</template>

<style scoped>
.cleanup {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.stats {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 16px;
}
.stats .picked {
  border-color: var(--sj-primary);
}
.warn {
  color: var(--sj-warning);
}
@media (max-width: 760px) {
  .stats {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px;
  }
}
</style>
