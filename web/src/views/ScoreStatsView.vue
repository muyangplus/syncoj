<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import { scoreApi } from '@/api'
import type { GroupStatsOut, RankingRowOut } from '@/api/types'
import BucketHistogram from '@/components/BucketHistogram.vue'
import DataTable from '@/components/DataTable.vue'
import PageShell from '@/components/PageShell.vue'
import ScoreTabs from '@/components/ScoreTabs.vue'
import SectionCard from '@/components/SectionCard.vue'
import StatCard from '@/components/StatCard.vue'
import { useContestData } from '@/composables/useContestData'
import { useContestStore } from '@/stores/contest'
import { downloadCsv } from '@/utils/csv'

const contest = useContestStore()

/** `all` = 全场，否则 `g:<分组名>`：分组名可以是空串（没填分组），el-select 又把空串当没选。 */
const picked = ref('all')
const group = computed(() => (picked.value === 'all' ? undefined : picked.value.slice(2)))

const { data, loading, error, reload } = useContestData(
  (contestId) => scoreApi.stats(contestId, group.value),
  { interval: 30000 },
)

watch(
  () => contest.currentId,
  () => {
    picked.value = 'all'
  },
)
watch(picked, () => {
  page.value = 1
  void reload()
})

const groups = computed(() => data.value?.groups ?? [])
/** 没有人填分组时，分组这一块没有意义 */
const grouped = computed(() => groups.value.some((g) => g.name))
const problems = computed(() => data.value?.problems ?? [])
const labels = computed(() => data.value?.bucket_labels ?? [])
const ranking = computed(() => data.value?.ranking ?? [])

function groupLabel(name: string): string {
  return name || '未分组'
}

function num(value: number | null | undefined): string {
  return value === null || value === undefined ? '—' : String(value)
}

function groupMean(row: GroupStatsOut, ident: string): string {
  return num(row.problems?.find((p) => p.ident === ident)?.mean)
}

// 名次表一次全拿到了，分页只在前端切
const page = ref(1)
const pageSize = ref(50)
const pageRows = computed(() =>
  ranking.value.slice((page.value - 1) * pageSize.value, page.value * pageSize.value),
)

function unfinished(row: RankingRowOut): string {
  const parts = []
  if (row.pending) parts.push(`待评测 ${row.pending}`)
  if (row.unparsed) parts.push(`未解析 ${row.unparsed}`)
  if (row.missing) parts.push(`未交 ${row.missing}`)
  return parts.join(' · ')
}

function exportRanking(): void {
  const suffix = group.value === undefined ? '' : `-${groupLabel(group.value)}`
  downloadCsv(`ranking-${contest.current?.slug ?? 'contest'}${suffix}.csv`, [
    ['名次', '组内名次', '选手编号', '姓名', '分组', '总分', '有分题数', '待评测', '未解析', '未交'],
    ...ranking.value.map((row) => [
      row.rank, row.group_rank, row.player_no, row.player_name, row.group, row.total,
      row.scored, row.pending, row.unparsed, row.missing,
    ]),
  ])
}
</script>

<template>
  <PageShell title="成绩" :error="error" retryable @retry="reload">
    <template #sub><ScoreTabs /></template>
    <template #toolbar>
      <el-select v-if="grouped" v-model="picked" style="width: 170px" aria-label="分组">
        <el-option label="全场" value="all" />
        <el-option v-for="g in groups" :key="g.name" :label="groupLabel(g.name)" :value="`g:${g.name}`" />
      </el-select>
      <el-button :disabled="!ranking.length" @click="exportRanking">
        <el-icon><Download /></el-icon>导出排名 CSV
      </el-button>
      <el-button :loading="loading" @click="reload">
        <el-icon><RefreshRight /></el-icon>刷新
      </el-button>
    </template>

    <template v-if="data">
      <div class="stats">
        <StatCard
          label="平均总分"
          :value="num(data.total.mean)"
          :sub="data.full_score ? `满分 ${data.full_score}` : undefined"
          icon="DataLine"
        />
        <StatCard label="中位数" :value="num(data.total.median)" :sub="`标准差 ${num(data.total.stdev)}`" icon="Histogram" />
        <StatCard label="最高 / 最低" :value="`${num(data.total.highest)} / ${num(data.total.lowest)}`" icon="Top" />
        <StatCard
          label="有成绩"
          :value="`${data.total.count} / ${data.players}`"
          :sub="data.incomplete ? `${data.incomplete} 人还有题未出分` : undefined"
          icon="User"
        />
      </div>

      <SectionCard title="得分率分布（%）" :meta="`${data.total.count} 人`">
        <div v-if="data.total.count" class="charts">
          <figure v-if="data.full_score" class="chart">
            <figcaption>总分</figcaption>
            <BucketHistogram :labels="labels" :counts="data.total_buckets ?? []" />
          </figure>
          <figure v-for="p in problems" :key="p.ident" class="chart">
            <figcaption>
              {{ p.title || p.ident }}
              <span class="muted">{{ p.count }} 人有分</span>
            </figcaption>
            <BucketHistogram v-if="p.full_score" :labels="labels" :counts="p.buckets ?? []" />
            <div v-else class="muted chart-empty">{{ p.count ? '满分未知' : '无成绩' }}</div>
          </figure>
        </div>
        <div v-else class="empty-block">无成绩数据</div>
      </SectionCard>

      <SectionCard title="各题" :meta="`${problems.length} 道题`" flush>
        <el-table :data="problems">
          <el-table-column label="题目" min-width="140" fixed>
            <template #default="{ row }">
              <div>{{ row.title || row.ident }}</div>
              <div v-if="row.title" class="cell-sub mono">{{ row.ident }}</div>
              <el-tag v-else-if="!row.declared" size="small" type="warning" effect="plain">未登记</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="满分" width="80" align="right">
            <template #default="{ row }">{{ num(row.full_score) }}</template>
          </el-table-column>
          <el-table-column label="平均" width="90" align="right">
            <template #default="{ row }"><strong>{{ num(row.mean) }}</strong></template>
          </el-table-column>
          <el-table-column label="中位数" width="90" align="right">
            <template #default="{ row }">{{ num(row.median) }}</template>
          </el-table-column>
          <el-table-column label="最高" width="80" align="right">
            <template #default="{ row }">{{ num(row.highest) }}</template>
          </el-table-column>
          <el-table-column label="最低" width="80" align="right">
            <template #default="{ row }">{{ num(row.lowest) }}</template>
          </el-table-column>
          <el-table-column label="标准差" width="90" align="right">
            <template #default="{ row }">{{ num(row.stdev) }}</template>
          </el-table-column>
          <el-table-column label="有分" prop="count" width="80" align="right" />
          <el-table-column label="待评测" prop="pending" width="80" align="right" />
          <el-table-column label="未解析" prop="unparsed" width="80" align="right" />
          <el-table-column label="未交" prop="missing" width="80" align="right" />
          <template #empty><div class="empty-block">无题目</div></template>
        </el-table>
      </SectionCard>

      <SectionCard v-if="grouped" title="分组" :meta="`${groups.length} 组`" flush>
        <el-table :data="groups">
          <el-table-column label="分组" min-width="120" fixed>
            <template #default="{ row }">{{ groupLabel(row.name) }}</template>
          </el-table-column>
          <el-table-column label="有成绩 / 人数" width="120" align="right">
            <template #default="{ row }">{{ row.count }} / {{ row.players }}</template>
          </el-table-column>
          <el-table-column label="平均总分" width="100" align="right">
            <template #default="{ row }"><strong>{{ num(row.mean) }}</strong></template>
          </el-table-column>
          <el-table-column label="中位数" width="90" align="right">
            <template #default="{ row }">{{ num(row.median) }}</template>
          </el-table-column>
          <el-table-column label="最高" width="80" align="right">
            <template #default="{ row }">{{ num(row.highest) }}</template>
          </el-table-column>
          <el-table-column label="最低" width="80" align="right">
            <template #default="{ row }">{{ num(row.lowest) }}</template>
          </el-table-column>
          <el-table-column
            v-for="p in problems"
            :key="p.ident"
            :label="`${p.title || p.ident} 平均`"
            min-width="110"
            align="right"
          >
            <template #default="{ row }">{{ groupMean(row, p.ident) }}</template>
          </el-table-column>
        </el-table>
      </SectionCard>

      <SectionCard title="排名" :meta="`${ranking.length} 人`" flush>
        <DataTable
          :rows="pageRows"
          :row-key="(row: RankingRowOut) => row.player_id"
          :loading="loading"
          :total="ranking.length"
          :page="page"
          :page-size="pageSize"
          empty-text="本场次无选手"
          @update:page="page = $event"
          @update:pageSize="((pageSize = $event), (page = 1))"
        >
          <template #columns>
            <el-table-column label="名次" width="80" align="right">
              <template #default="{ row }">{{ num(row.rank) }}</template>
            </el-table-column>
            <el-table-column v-if="grouped" label="组内名次" width="90" align="right">
              <template #default="{ row }">{{ num(row.group_rank) }}</template>
            </el-table-column>
            <el-table-column label="选手" min-width="150">
              <template #default="{ row }">
                <div class="mono">{{ row.player_no }}</div>
                <div class="cell-sub">{{ row.player_name || '—' }}</div>
              </template>
            </el-table-column>
            <el-table-column v-if="grouped" label="分组" min-width="100">
              <template #default="{ row }">{{ groupLabel(row.group) }}</template>
            </el-table-column>
            <el-table-column label="总分" width="100" align="right">
              <template #default="{ row }"><strong>{{ num(row.total) }}</strong></template>
            </el-table-column>
            <el-table-column label="没有分数的题" min-width="180">
              <template #default="{ row }">
                <span class="cell-sub">{{ unfinished(row) || '—' }}</span>
              </template>
            </el-table-column>
          </template>
        </DataTable>
      </SectionCard>
    </template>
    <div v-else-if="!error" v-loading="loading" class="empty-block">{{ contest.currentId ? '' : '未选择场次' }}</div>
  </PageShell>
</template>

<style scoped>
.stats {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: 12px;
  margin-bottom: 16px;
}
.charts {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(300px, 100%), 1fr));
  gap: 20px 28px;
}
.chart {
  margin: 0;
  min-width: 0;
}
.chart figcaption {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 4px;
  font-weight: 600;
}
.chart figcaption .muted {
  font-weight: 400;
  font-size: 12px;
}
.chart-empty {
  padding: 40px 0;
  text-align: center;
}
.muted {
  color: var(--sj-text-3);
}
.empty-block {
  padding: 32px 0;
  text-align: center;
  color: var(--sj-text-3);
}
</style>
