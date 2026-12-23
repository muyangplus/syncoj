<script setup lang="ts">
/** 跨场次成绩汇总（§13.4）：选一份名单、几场比赛，看每人的总分、名次与变化。 */
import { computed, onMounted, ref, watch } from 'vue'

import { rosterApi, scoreApi } from '@/api'
import { describeError } from '@/api/crud'
import type { RosterOut, RosterScoreCellOut, RosterScoreRowOut, RosterScoresOut } from '@/api/types'
import DataTable from '@/components/DataTable.vue'
import PageShell from '@/components/PageShell.vue'
import ScoreTabs from '@/components/ScoreTabs.vue'
import SectionCard from '@/components/SectionCard.vue'
import { useContestStore } from '@/stores/contest'
import { downloadCsv } from '@/utils/csv'
import { formatTime } from '@/utils/format'

const MAX_CONTESTS = 30

const contest = useContestStore()
const rosters = ref<RosterOut[]>([])
const rosterId = ref<number | null>(null)
/** 选中的场次。服务端第一次按名单给出默认的几场，之后由教师增减。 */
const contestIds = ref<number[]>([])
const data = ref<RosterScoresOut | null>(null)
const loading = ref(false)
const error = ref<string | null>(null)
const page = ref(1)
const pageSize = ref(50)

let generation = 0

async function load(useDefault = false): Promise<void> {
  const id = rosterId.value
  if (!id) return
  const mine = ++generation
  if (!useDefault && !contestIds.value.length) {
    data.value = null
    loading.value = false
    return
  }
  loading.value = true
  try {
    const result = await scoreApi.rosterSummary(id, useDefault ? [] : contestIds.value)
    if (mine !== generation) return
    data.value = result
    error.value = null
    if (useDefault) contestIds.value = (result.contests ?? []).map((item) => item.id)
  } catch (err) {
    if (mine === generation) error.value = describeError(err)
  } finally {
    if (mine === generation) loading.value = false
  }
}

function pickRoster(): void {
  page.value = 1
  data.value = null
  contestIds.value = []
  void load(true)
}

function pickContests(): void {
  page.value = 1
  void load()
}

async function start(): Promise<void> {
  try {
    rosters.value = (await rosterApi.list()).items
    error.value = null
  } catch (err) {
    error.value = describeError(err)
    return
  }
  chooseDefault()
}

/** 默认打开当前场次用的那份名单；场次还没加载到时等它。 */
function chooseDefault(): void {
  if (rosterId.value !== null || !rosters.value.length || contest.loading) return
  const wanted = contest.current?.default_roster_id
  rosterId.value = rosters.value.some((item) => item.id === wanted) ? (wanted as number) : rosters.value[0].id
  pickRoster()
}

onMounted(start)
watch(() => [contest.currentId, contest.loading], chooseDefault)

function retry(): void {
  if (rosterId.value === null) void start()
  else void load(!contestIds.value.length)
}

/** 用别的名单的场次不列：两边的考号不是一套。 */
const choices = computed(() =>
  contest.contests.filter(
    (item) => item.default_roster_id == null || item.default_roster_id === rosterId.value,
  ),
)
const contests = computed(() => data.value?.contests ?? [])
const rows = computed(() => data.value?.rows ?? [])
const pageRows = computed(() => rows.value.slice((page.value - 1) * pageSize.value, page.value * pageSize.value))
const grouped = computed(() => rows.value.some((row) => row.group))

function cellText(cell: RosterScoreCellOut | undefined): string {
  if (!cell || cell.state === 'absent') return '未参加'
  if (cell.state === 'name_mismatch') return '姓名不符'
  if (cell.state === 'unscored') return cell.incomplete ? '未出分' : '无成绩'
  return String(cell.total)
}

function changeText(change: number | null | undefined): string {
  if (change === null || change === undefined) return ''
  if (change === 0) return '持平'
  return change > 0 ? `↑${change}` : `↓${-change}`
}

/** 列头下的提示：都是会让这一列的数字不完整的事。 */
function columnNotes(index: number): string[] {
  const item = contests.value[index]
  const notes = []
  if (item.incomplete) notes.push(`${item.incomplete} 人有题未出分`)
  if (item.name_mismatch) notes.push(`${item.name_mismatch} 人姓名不符`)
  if (item.outside) notes.push(`${item.outside} 人不在名单`)
  return notes
}

function exportCsv(): void {
  downloadCsv(`summary-${data.value?.roster_name ?? 'roster'}.csv`, [
    [
      '名次', '考号', '姓名', '分组', '总分', '有成绩场数',
      ...contests.value.flatMap((item) => [`${item.name} 总分`, `${item.name} 名次`, `${item.name} 变化`]),
    ],
    ...rows.value.map((row) => [
      row.rank, row.player_no, row.player_name, row.group, row.total, row.scored,
      ...(row.cells ?? []).flatMap((cell) => [
        cell.state === 'scored' ? cell.total : cellText(cell), cell.rank, cell.change,
      ]),
    ]),
  ])
}
</script>

<template>
  <PageShell title="成绩" :error="error" retryable @retry="retry">
    <template #sub><ScoreTabs /></template>
    <template #toolbar>
      <el-select v-model="rosterId" style="width: 180px" placeholder="名单" aria-label="名单" filterable @change="pickRoster">
        <el-option v-for="item in rosters" :key="item.id" :label="item.name" :value="item.id" />
      </el-select>
      <el-select
        v-model="contestIds"
        multiple
        collapse-tags
        filterable
        :multiple-limit="MAX_CONTESTS"
        style="width: 260px"
        placeholder="选择场次"
        aria-label="场次"
        @change="pickContests"
      >
        <el-option v-for="item in choices" :key="item.id" :label="item.name" :value="item.id" />
      </el-select>
      <el-button :disabled="!rows.length || !contests.length" @click="exportCsv">
        <el-icon><Download /></el-icon>导出 CSV
      </el-button>
      <el-button :loading="loading" :disabled="!contestIds.length" @click="load()">
        <el-icon><RefreshRight /></el-icon>刷新
      </el-button>
    </template>

    <SectionCard title="汇总" :meta="data ? `${rows.length} 人 · ${contests.length} 场` : ''" flush>
      <DataTable
        v-if="data && contests.length"
        :rows="pageRows"
        :row-key="(row: RosterScoreRowOut) => row.entry_id"
        :loading="loading"
        :total="rows.length"
        :page="page"
        :page-size="pageSize"
        empty-text="名单为空"
        @update:page="page = $event"
        @update:pageSize="((pageSize = $event), (page = 1))"
      >
        <template #columns>
          <el-table-column label="名次" width="70" align="right">
            <template #default="{ row }">{{ row.rank ?? '—' }}</template>
          </el-table-column>
          <el-table-column label="选手" min-width="130">
            <template #default="{ row }">
              <div class="mono">{{ row.player_no }}</div>
              <div class="cell-sub">{{ row.player_name || '—' }}</div>
            </template>
          </el-table-column>
          <el-table-column v-if="grouped" label="分组" min-width="90">
            <template #default="{ row }">{{ row.group || '—' }}</template>
          </el-table-column>
          <el-table-column label="总分" width="90" align="right">
            <template #default="{ row }">
              <strong>{{ row.total ?? '—' }}</strong>
              <div class="cell-sub">{{ row.scored }} 场</div>
            </template>
          </el-table-column>
          <el-table-column v-for="(item, index) in contests" :key="item.id" min-width="150" align="right">
            <template #header>
              <div>{{ item.name }}</div>
              <div class="cell-sub">
                {{ item.starts_at ? formatTime(item.starts_at).slice(0, 10) : '未设时间' }}
                <template v-if="item.full_score"> · 满分 {{ item.full_score }}</template>
              </div>
              <div v-for="note in columnNotes(index)" :key="note" class="cell-sub note">{{ note }}</div>
            </template>
            <template #default="{ row }">
              <template v-if="row.cells[index]?.state === 'scored'">
                <strong>{{ row.cells[index].total }}</strong>
                <span v-if="row.cells[index].incomplete" class="cell-sub note"> 未评完</span>
                <div class="cell-sub">
                  第 {{ row.cells[index].rank }} 名
                  <span
                    :class="{ up: row.cells[index].change > 0, down: row.cells[index].change < 0 }"
                  >{{ changeText(row.cells[index].change) }}</span>
                </div>
              </template>
              <el-tooltip
                v-else-if="row.cells[index]?.other_name"
                :content="`这一场的 ${row.player_no} 是「${row.cells[index].other_name}」，未计入`"
              >
                <span class="note">姓名不符</span>
              </el-tooltip>
              <span v-else class="cell-sub">{{ cellText(row.cells[index]) }}</span>
            </template>
          </el-table-column>
        </template>
      </DataTable>
      <div v-else v-loading="loading" class="empty-block">
        {{ loading ? '' : rosters.length ? '未选择场次' : '无名单' }}
      </div>
    </SectionCard>
  </PageShell>
</template>

<style scoped>
.note {
  color: var(--sj-warning);
}
.up {
  color: var(--sj-success);
}
.down {
  color: var(--sj-danger);
}
.empty-block {
  padding: 32px 0;
  text-align: center;
  color: var(--sj-text-3);
}
</style>
