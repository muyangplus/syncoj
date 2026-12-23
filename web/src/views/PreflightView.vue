<script setup lang="ts">
/** 开考前检查：离线、未配对、磁盘不足、版本落后的机器，没有机器的选手，缺数据包的题，标程没验过的题。 */
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'

import { contestApi } from '@/api'
import type { PreflightMachineOut, PreflightPlayerOut, PreflightProblemOut, PreflightStdOut } from '@/api/types'
import DataTable from '@/components/DataTable.vue'
import PageShell from '@/components/PageShell.vue'
import SectionCard from '@/components/SectionCard.vue'
import StatCard from '@/components/StatCard.vue'
import { useContestData } from '@/composables/useContestData'
import { useContestStore } from '@/stores/contest'
import { formatBytes, formatTime } from '@/utils/format'
import { STD_STATES } from '@/utils/stdVerify'

type Issue = NonNullable<PreflightMachineOut['issues']>[number]

const ISSUES: Record<Issue, { label: string; type: 'danger' | 'warning' }> = {
  offline: { label: '离线', type: 'danger' },
  unpaired: { label: '未配对', type: 'warning' },
  low_disk: { label: '磁盘不足', type: 'danger' },
  outdated: { label: '版本落后', type: 'warning' },
}

const router = useRouter()

/** 直接打开这道题的评测设置：数据包与标程都在那里传。 */
function openProblem(ident: string): void {
  void router.push({ name: 'judge', query: { do: 'problem', problem: ident } })
}
const contest = useContestStore()
const { data, loading, error, reload } = useContestData((id) => contestApi.preflight(id))

/** 切换场次后、新结果回来前，不显示上一场的结论。 */
const report = computed(() =>
  data.value && data.value.contest_id === contest.currentId ? data.value : null,
)

const filter = ref<Issue | null>(null)
function toggle(issue: Issue): void {
  filter.value = filter.value === issue ? null : issue
}
watch(() => contest.currentId, () => (filter.value = null))

const machines = computed(() => {
  const rows = report.value?.machines ?? []
  const picked = filter.value
  return picked ? rows.filter((row) => row.issues?.includes(picked)) : rows
})
const players = computed(() => report.value?.players_without_machine ?? [])
const problems = computed(() => report.value?.problems ?? [])
const stds = computed(() => report.value?.stds ?? [])

const cards = computed(() => {
  const r = report.value
  if (!r) return []
  return [
    { issue: 'offline' as const, icon: 'SwitchButton', count: r.offline_count, sub: `本场 ${r.machine_count} 台` },
    { issue: 'unpaired' as const, icon: 'Link', count: r.unpaired_count, sub: '在线机器' },
    { issue: 'low_disk' as const, icon: 'Coin', count: r.low_disk_count, sub: `低于 ${formatBytes(r.disk_min_bytes)}` },
    {
      issue: 'outdated' as const,
      icon: 'Box',
      count: r.outdated_count,
      sub: r.latest_agent_version ? `已铺开 ${r.latest_agent_version}` : '未铺开版本',
    },
  ]
})

const passed = computed(
  () =>
    !!report.value &&
    report.value.player_count > 0 &&
    report.value.problem_count > 0 &&
    !report.value.machines?.length &&
    !players.value.length &&
    !problems.value.length &&
    !stds.value.length,
)
</script>

<template>
  <PageShell title="开考前检查" :error="error" retryable @retry="reload">
    <template v-if="report" #sub>
      <p class="page-hint">{{ contest.current?.name }} · {{ formatTime(report.checked_at) }}</p>
    </template>
    <template #toolbar>
      <el-button :loading="loading" :disabled="!contest.currentId" @click="reload">
        <el-icon><Refresh /></el-icon>重新检查
      </el-button>
    </template>

    <div v-if="report" class="preflight">
      <div class="stats">
        <StatCard
          v-for="card in cards"
          :key="card.issue"
          :label="ISSUES[card.issue].label"
          :value="card.count"
          :sub="card.sub"
          :icon="card.icon"
          :tone="card.count ? ISSUES[card.issue].type : 'success'"
          :class="{ picked: filter === card.issue }"
          :aria-pressed="filter === card.issue"
          @click="toggle(card.issue)"
        />
        <StatCard
          label="没有机器的选手"
          :value="players.length"
          :sub="`共 ${report.player_count} 人`"
          icon="User"
          :tone="players.length ? 'warning' : 'success'"
        />
        <StatCard
          label="缺数据包的题"
          :value="problems.length"
          :sub="`共 ${report.problem_count} 题`"
          icon="Files"
          :tone="problems.length ? 'danger' : 'success'"
        />
      </div>

      <el-alert v-if="passed" type="success" :closable="false" show-icon title="全部通过" />
      <el-alert v-if="!report.player_count" type="warning" :closable="false" show-icon>
        <template #title>
          场次没有选手。
          <el-button link type="primary" @click="router.push({ name: 'overview' })">添加选手</el-button>
        </template>
      </el-alert>
      <el-alert v-if="!report.problem_count" type="warning" :closable="false" show-icon>
        <template #title>
          场次没有题目。
          <el-button link type="primary" @click="router.push({ name: 'contests', query: { do: 'problems' } })">
            登记题目
          </el-button>
        </template>
      </el-alert>

      <SectionCard v-if="report.machines?.length" title="机器" :meta="`${machines.length} 台`" flush>
        <template #extra>
          <el-button v-if="filter" size="small" @click="filter = null">显示全部</el-button>
          <el-button size="small" @click="router.push({ name: 'machines' })">机器配对</el-button>
          <el-button v-if="report.outdated_count" size="small" @click="router.push({ name: 'releases' })">
            Agent 发布
          </el-button>
        </template>
        <DataTable
          :rows="machines"
          :row-key="(row: PreflightMachineOut) => row.agent_id"
          empty-text="没有这类机器"
        >
          <template #columns>
            <el-table-column label="选手" min-width="150">
              <template #default="{ row }">
                <template v-if="row.player_no">
                  <div>{{ row.player_name || row.player_no }}</div>
                  <div class="cell-sub">
                    <span class="mono">{{ row.player_no }}</span>
                    <template v-if="row.seat"> · {{ row.seat }}</template>
                  </div>
                </template>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <el-table-column label="问题" min-width="210">
              <template #default="{ row }">
                <div class="tags">
                  <el-tag
                    v-for="issue in row.issues as Issue[]"
                    :key="issue"
                    size="small"
                    effect="light"
                    :type="ISSUES[issue].type"
                  >
                    {{ ISSUES[issue].label }}
                  </el-tag>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="机器" min-width="150">
              <template #default="{ row }">{{ row.hostname || row.machine_id }}</template>
            </el-table-column>
            <el-table-column label="磁盘剩余" width="110" align="right">
              <template #default="{ row }">{{ formatBytes(row.disk_free) }}</template>
            </el-table-column>
            <el-table-column label="Agent 版本" width="120">
              <template #default="{ row }">
                <span class="mono">{{ row.agent_version || '—' }}</span>
              </template>
            </el-table-column>
            <el-table-column label="最后心跳" width="170">
              <template #default="{ row }">
                <span class="cell-sub">{{ formatTime(row.last_seen_at) }}</span>
              </template>
            </el-table-column>
          </template>
        </DataTable>
      </SectionCard>

      <SectionCard v-if="players.length" title="没有机器的选手" :meta="`${players.length} 人`" flush>
        <template #extra>
          <el-button size="small" @click="router.push({ name: 'machines' })">机器配对</el-button>
        </template>
        <DataTable :rows="players" :row-key="(row: PreflightPlayerOut) => row.id">
          <template #columns>
            <el-table-column label="考号" min-width="140">
              <template #default="{ row }"><span class="mono">{{ row.player_no }}</span></template>
            </el-table-column>
            <el-table-column label="姓名" min-width="140">
              <template #default="{ row }">{{ row.name || '—' }}</template>
            </el-table-column>
            <el-table-column label="座位" min-width="100">
              <template #default="{ row }">{{ row.seat || '—' }}</template>
            </el-table-column>
          </template>
        </DataTable>
      </SectionCard>

      <SectionCard v-if="problems.length" title="缺数据包的题" :meta="`${problems.length} 题`" flush>
        <DataTable :rows="problems" :row-key="(row: PreflightProblemOut) => row.id">
          <template #columns>
            <el-table-column label="题目" min-width="200">
              <template #default="{ row }">
                <div>{{ row.title || row.ident }}</div>
                <div v-if="row.title" class="cell-sub mono">{{ row.ident }}</div>
              </template>
            </el-table-column>
            <el-table-column label="问题" min-width="160">
              <template #default="{ row }">
                <el-tag size="small" type="danger" effect="light">
                  {{ row.issue === 'lost' ? '数据包文件丢失' : '未上传数据包' }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="110">
              <template #default="{ row }">
                <el-button link type="primary" size="small" @click="openProblem(row.ident)">上传数据包</el-button>
              </template>
            </el-table-column>
          </template>
        </DataTable>
      </SectionCard>

      <SectionCard v-if="stds.length" title="标程未通过的题" :meta="`${stds.length} 题`" flush>
        <template #extra>
          <el-button size="small" @click="router.push({ name: 'judge' })">去验题</el-button>
        </template>
        <DataTable :rows="stds" :row-key="(row: PreflightStdOut) => row.id">
          <template #columns>
            <el-table-column label="题目" min-width="200">
              <template #default="{ row }">
                <div>{{ row.title || row.ident }}</div>
                <div v-if="row.title" class="cell-sub mono">{{ row.ident }}</div>
              </template>
            </el-table-column>
            <el-table-column label="验题" min-width="160">
              <template #default="{ row }">
                <el-tag size="small" effect="light" :type="STD_STATES[(row as PreflightStdOut).state].type">
                  {{ STD_STATES[(row as PreflightStdOut).state].label }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="110">
              <template #default="{ row }">
                <el-button link type="primary" size="small" @click="openProblem(row.ident)">评测设置</el-button>
              </template>
            </el-table-column>
          </template>
        </DataTable>
      </SectionCard>
    </div>
  </PageShell>
</template>

<style scoped>
.preflight {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.preflight > :deep(.section-card + .section-card) {
  margin-top: 0;
}
.stats {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 16px;
}
.stats .picked {
  border-color: var(--sj-primary);
}
@media (max-width: 1240px) {
  .stats {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@media (max-width: 760px) {
  .stats {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@media (max-width: 520px) {
  .stats {
    gap: 10px;
  }
}
.tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
</style>
