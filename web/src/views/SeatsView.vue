<script setup lang="ts">
/** 座位图：按座位看在线、异常与交题情况。没填、认不出、重复的座位号单列。 */
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'

import { contestApi } from '@/api'
import type { SeatOut } from '@/api/types'
import DataTable from '@/components/DataTable.vue'
import OverviewTabs from '@/components/OverviewTabs.vue'
import PageShell from '@/components/PageShell.vue'
import SectionCard from '@/components/SectionCard.vue'
import StatCard from '@/components/StatCard.vue'
import { useContestData } from '@/composables/useContestData'
import { useContestStore } from '@/stores/contest'
import { clockOffsetLabel, formatBytes, formatTime } from '@/utils/format'

type Issue = NonNullable<SeatOut['issues']>[number]
type Filter = 'offline' | 'no_machine' | 'other' | 'behind'

const ISSUES: Record<Issue, { label: string; type: 'danger' | 'warning' }> = {
  offline: { label: '离线', type: 'danger' },
  no_machine: { label: '未配对', type: 'danger' },
  error: { label: '报错', type: 'warning' },
  low_disk: { label: '磁盘不足', type: 'warning' },
  scan_missing: { label: '缺目录', type: 'warning' },
  clock: { label: '时间不准', type: 'warning' },
}
const SEAT_ISSUES = { empty: '没填', unreadable: '认不出位置', duplicate: '重复' } as const

const router = useRouter()
const contest = useContestStore()
const { data, loading, error, reload } = useContestData((id) => contestApi.seats(id))

const seats = computed(() =>
  data.value && data.value.contest_id === contest.currentId ? (data.value.seats ?? []) : [],
)
const placed = computed(() => seats.value.filter((s) => !s.seat_issue || s.seat_issue === 'duplicate'))
const problems = computed(() => seats.value.filter((s) => s.seat_issue))

// ---- 筛选：命中的照常显示，其余变淡，座位不挪动 ----

const filter = ref<Filter | null>(null)
watch(() => contest.currentId, () => (filter.value = null))

function behind(seat: SeatOut): boolean {
  return (seat.submitted ?? 0) < (seat.problems ?? 0)
}
function hits(seat: SeatOut, kind: Filter): boolean {
  if (kind === 'behind') return behind(seat)
  if (kind === 'other') return !!seat.issues?.some((i) => ISSUES[i].type === 'warning')
  return !!seat.issues?.includes(kind)
}
const cards = computed(() => {
  const count = (kind: Filter) => seats.value.filter((seat) => hits(seat, kind)).length
  return [
    { kind: 'offline' as const, label: '离线', icon: 'SwitchButton', count: count('offline'), tone: 'danger' as const },
    { kind: 'no_machine' as const, label: '未配对机器', icon: 'Link', count: count('no_machine'), tone: 'danger' as const },
    { kind: 'other' as const, label: '其他异常', icon: 'Warning', count: count('other'), tone: 'warning' as const },
    { kind: 'behind' as const, label: '未交齐', icon: 'Document', count: count('behind'), tone: 'primary' as const },
  ]
})

function tone(seat: SeatOut): string {
  const types = (seat.issues ?? []).map((issue) => ISSUES[issue].type)
  return types.includes('danger') ? 'danger' : types.includes('warning') ? 'warning' : 'ok'
}

// ---- 排座 ----

const PER_ROW_KEY = 'syncoj.seatsPerRow'
function readPerRow(): number {
  try {
    const value = Number(window.localStorage.getItem(PER_ROW_KEY))
    return value >= 1 && value <= 40 ? value : 8
  } catch {
    return 8 // 隐私模式
  }
}
/** 只有流水号的座位按它折行。 */
const perRow = ref(readPerRow())
watch(perRow, (value) => {
  try {
    window.localStorage.setItem(PER_ROW_KEY, String(value || 8))
  } catch {
    /* 隐私模式 */
  }
})

/** 座号跨度超过它就只排用到的号（101、201 这类），否则空号也留位置。 */
const MAX_SPAN = 40

interface Line {
  label: string
  cells: { key: string; seats: SeatOut[] }[]
}
interface Room {
  name: string
  count: number
  /** 有一部分座位只有流水号，折行数对它起作用 */
  flowing: boolean
  lines: Line[]
}

const natural = new Intl.Collator('zh', { numeric: true }).compare

function numbersOf(group: SeatOut[]): number[] {
  const used = [...new Set(group.map((s) => s.number ?? 0))].sort((a, b) => a - b)
  const [first, last] = [used[0], used[used.length - 1]]
  return last - first < MAX_SPAN ? Array.from({ length: last - first + 1 }, (_, i) => first + i) : used
}

function cellsOf(group: SeatOut[], numbers: number[]): Line['cells'] {
  return numbers.map((number) => ({
    key: String(number),
    seats: group.filter((seat) => seat.number === number),
  }))
}

const rooms = computed<Room[]>(() => {
  const names = [...new Set(placed.value.map((s) => s.room ?? ''))].sort(natural)
  return names.map((name) => {
    const inside = placed.value.filter((s) => (s.room ?? '') === name)
    const lines: Line[] = []
    const lined = inside.filter((s) => s.row)
    if (lined.length) {
      const numbers = numbersOf(lined)
      for (const row of [...new Set(lined.map((s) => s.row ?? ''))].sort(natural)) {
        lines.push({ label: row, cells: cellsOf(lined.filter((s) => s.row === row), numbers) })
      }
    }
    const loose = inside.filter((s) => !s.row)
    if (loose.length) {
      const cells = cellsOf(loose, numbersOf(loose))
      const width = perRow.value || 8
      for (let at = 0; at < cells.length; at += width) lines.push({ label: '', cells: cells.slice(at, at + width) })
    }
    return { name, count: inside.length, flowing: loose.length > 0, lines }
  })
})

/** 考场名已经在卡片标题上，格子里只写排和号。 */
function shortSeat(seat: SeatOut): string {
  if (!seat.row) return String(seat.number)
  return /\d$/.test(seat.row) ? `${seat.row}-${seat.number}` : `${seat.row}${seat.number}`
}

// ---- 点开一个座位 ----

const pickedId = ref<number | null>(null)
const picked = computed(() => seats.value.find((s) => s.player_id === pickedId.value) ?? null)
</script>

<template>
  <PageShell title="座位图" :error="error" retryable @retry="reload">
    <template #sub>
      <OverviewTabs />
    </template>
    <template #toolbar>
      <el-button :loading="loading" :disabled="!contest.currentId" @click="reload">
        <el-icon><Refresh /></el-icon>刷新
      </el-button>
    </template>

    <div v-if="seats.length" class="page">
      <div class="stats">
        <StatCard
          v-for="card in cards"
          :key="card.kind"
          :label="card.label"
          :value="card.count"
          :sub="`共 ${seats.length} 人`"
          :icon="card.icon"
          :tone="card.count ? card.tone : 'success'"
          :class="{ picked: filter === card.kind }"
          :aria-pressed="filter === card.kind"
          @click="filter = filter === card.kind ? null : card.kind"
        />
      </div>

      <SectionCard
        v-for="room in rooms"
        :key="room.name"
        :title="room.name || '座位'"
        :meta="`${room.count} 人`"
      >
        <template v-if="room.flowing" #extra>
          <span class="muted">每排</span>
          <el-input-number v-model="perRow" :min="1" :max="40" size="small" class="per-row" aria-label="每排座位数" />
        </template>
        <div class="scroll">
          <div v-for="(line, index) in room.lines" :key="index" class="line">
            <span v-if="line.label" class="row-label mono">{{ line.label }}</span>
            <div v-for="cell in line.cells" :key="cell.key" class="cell" :class="{ vacant: !cell.seats.length }">
              <button
                v-for="seat in cell.seats"
                :key="seat.player_id"
                type="button"
                class="seat"
                :class="[tone(seat), { dim: filter && !hits(seat, filter) }]"
                @click="pickedId = seat.player_id"
              >
                <span class="seat-top">
                  <span class="mono">{{ shortSeat(seat) }}</span>
                  <span v-if="seat.problems" class="mono">{{ seat.submitted }}/{{ seat.problems }}</span>
                </span>
                <span class="seat-name">{{ seat.name || seat.player_no }}</span>
                <span class="seat-state">
                  {{ seat.issues?.length ? seat.issues.map((i) => ISSUES[i].label).join('、') : '在线' }}
                  <template v-if="seat.seat_issue">· 座位重复</template>
                </span>
              </button>
            </div>
          </div>
        </div>
      </SectionCard>

      <SectionCard v-if="problems.length" title="座位号有问题" :meta="`${problems.length} 人`" flush>
        <template #extra>
          <el-button size="small" @click="router.push({ name: 'rosters' })">去名单库</el-button>
        </template>
        <DataTable :rows="problems" :row-key="(row: SeatOut) => row.player_id">
          <template #columns>
            <el-table-column label="选手" min-width="150">
              <template #default="{ row }">
                <div>{{ row.name || row.player_no }}</div>
                <div class="cell-sub mono">{{ row.player_no }}</div>
              </template>
            </el-table-column>
            <el-table-column label="座位号" min-width="150">
              <template #default="{ row }">
                {{ row.seat || '—' }}
                <el-tag size="small" type="warning" effect="light">
                  {{ SEAT_ISSUES[row.seat_issue as keyof typeof SEAT_ISSUES] }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="状态" min-width="150">
              <template #default="{ row }">
                <el-button link :type="tone(row) === 'ok' ? 'success' : (tone(row) as 'danger' | 'warning')" @click="pickedId = row.player_id">
                  {{ row.issues?.length ? row.issues.map((i: Issue) => ISSUES[i].label).join('、') : '在线' }}
                </el-button>
              </template>
            </el-table-column>
            <el-table-column label="交题" width="80" align="right">
              <template #default="{ row }">
                <span class="mono">{{ row.problems ? `${row.submitted}/${row.problems}` : '—' }}</span>
              </template>
            </el-table-column>
          </template>
        </DataTable>
      </SectionCard>
    </div>
    <el-empty v-else-if="data && !error" description="场次没有选手" />

    <el-dialog
      :model-value="!!picked"
      :title="picked ? `${picked.name || picked.player_no}${picked.seat ? ` · ${picked.seat}` : ''}` : ''"
      width="min(440px, 94vw)"
      @update:model-value="pickedId = null"
    >
      <template v-if="picked">
        <div class="tags">
          <el-tag v-if="picked.online" type="success" effect="light">在线</el-tag>
          <el-tag v-for="issue in picked.issues ?? []" :key="issue" :type="ISSUES[issue].type" effect="light">
            {{ ISSUES[issue].label }}
          </el-tag>
        </div>
        <dl class="facts">
          <dt>考号</dt>
          <dd class="mono">{{ picked.player_no }}</dd>
          <template v-if="picked.problems">
            <dt>交题</dt>
            <dd>{{ picked.submitted }} / {{ picked.problems }}</dd>
          </template>
          <template v-if="picked.hostname">
            <dt>机器</dt>
            <dd>{{ picked.hostname }}<template v-if="picked.last_seen_ip"> · {{ picked.last_seen_ip }}</template></dd>
            <dt>最后心跳</dt>
            <dd>{{ formatTime(picked.last_seen_at) }}</dd>
            <dt>磁盘剩余</dt>
            <dd>{{ formatBytes(picked.disk_free) }}</dd>
          </template>
          <template v-if="picked.last_error">
            <dt>报错</dt>
            <dd>{{ picked.last_error }}</dd>
          </template>
          <template v-if="picked.scan_missing?.length">
            <dt>缺选手目录</dt>
            <dd class="mono">{{ picked.scan_missing.join('、') }}</dd>
          </template>
          <template v-if="clockOffsetLabel(picked.clock_offset)">
            <dt>时间</dt>
            <dd>{{ clockOffsetLabel(picked.clock_offset) }}</dd>
          </template>
        </dl>
      </template>
      <template #footer>
        <template v-if="picked">
          <el-button @click="router.push({ name: 'overview', query: { q: picked.player_no } })">
            延时、改派等操作
          </el-button>
          <el-button type="primary" @click="router.push({ name: 'files', query: { player: picked.player_id } })">
            看代码
          </el-button>
        </template>
      </template>
    </el-dialog>
  </PageShell>
</template>

<style scoped>
.page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.page > :deep(.section-card + .section-card) {
  margin-top: 0;
}
.stats {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 16px;
}
.stats .picked {
  border-color: var(--sj-primary);
}
@media (max-width: 760px) {
  .stats {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px;
  }
}
.muted {
  color: var(--sj-text-3);
  font-size: 13px;
}
.per-row {
  width: 100px;
}
.scroll {
  display: flex;
  flex-direction: column;
  gap: 8px;
  overflow-x: auto;
  padding-bottom: 4px;
}
.line {
  display: flex;
  gap: 8px;
  width: max-content;
}
.row-label {
  position: sticky;
  left: 0;
  z-index: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  color: var(--sj-text-2);
  background: var(--sj-surface);
}
.cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
  width: 104px;
}
.cell.vacant {
  min-height: 66px;
  border: 1px dashed var(--sj-border);
  border-radius: var(--sj-radius-sm);
}
.seat {
  display: flex;
  flex-direction: column;
  gap: 2px;
  width: 100%;
  min-height: 66px;
  padding: 6px 8px;
  font: inherit;
  font-size: 12px;
  text-align: left;
  color: var(--sj-text);
  background: var(--sj-success-soft);
  border: 1px solid transparent;
  border-left: 3px solid var(--sj-success);
  border-radius: var(--sj-radius-sm);
  cursor: pointer;
}
.seat:hover {
  border-color: currentcolor;
}
.seat.warning {
  background: var(--sj-warning-soft);
  border-left-color: var(--sj-warning-line);
}
.seat.danger {
  background: var(--sj-danger-soft);
  border-left-color: var(--sj-danger-line);
}
.seat.dim {
  opacity: 0.3;
}
.seat-top {
  display: flex;
  justify-content: space-between;
  color: var(--sj-text-2);
}
.seat-name,
.seat-state {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.seat-name {
  font-size: 14px;
  font-weight: 600;
}
.seat.ok .seat-state {
  color: var(--sj-success);
}
.seat.warning .seat-state {
  color: var(--sj-warning);
}
.seat.danger .seat-state {
  color: var(--sj-danger);
}
.tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.facts {
  display: grid;
  grid-template-columns: max-content 1fr;
  gap: 8px 16px;
  margin: 16px 0 0;
}
.facts dt {
  color: var(--sj-text-3);
}
.facts dd {
  margin: 0;
  overflow-wrap: anywhere;
}
</style>
