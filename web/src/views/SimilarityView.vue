<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'

import { similarityApi } from '@/api'
import { ApiError } from '@/api/client'
import type { SimilarityPairOut } from '@/api/types'
import DataTable from '@/components/DataTable.vue'
import PageShell from '@/components/PageShell.vue'
import ScoreTabs from '@/components/ScoreTabs.vue'
import SectionCard from '@/components/SectionCard.vue'
import SimilarityPairDialog from '@/components/SimilarityPairDialog.vue'
import { useContestData } from '@/composables/useContestData'
import { useList } from '@/composables/useList'
import { useContestStore } from '@/stores/contest'
import { formatTime } from '@/utils/format'

const contest = useContestStore()

const { data: status, error, reload } = useContestData(
  (contestId) => similarityApi.status(contestId),
  { interval: 3000 },
)
const running = computed(() => status.value?.state === 'running')
const problems = computed(() => status.value?.problems ?? [])
const skipped = computed(() => status.value?.skipped ?? [])
const compared = computed(() => problems.value.reduce((sum, p) => sum + (p.compared ?? 0), 0))
function titleOf(ident: string): string {
  return problems.value.find((p) => p.ident === ident)?.title || ident
}
/** 只留了最高的那些对时说清楚，免得以为就这么多 */
const cut = computed(() => problems.value.filter((p) => (p.found ?? 0) > (p.listed ?? 0)))

/** `all` = 全部（el-select 把空串当成没选） */
const problem = ref('all')
const minSimilarity = ref(60)
const keyword = ref('')

const pairs = useList<SimilarityPairOut>({
  rowKey: (row) => row.id,
  loader: ({ limit, offset, signal }) => {
    const contestId = contest.currentId
    if (!contestId) return Promise.resolve(null)
    return similarityApi.pairs(
      contestId,
      {
        limit,
        offset,
        problem: problem.value === 'all' ? undefined : problem.value,
        min_similarity: minSimilarity.value,
        q: keyword.value.trim() || undefined,
      },
      signal,
    )
  },
  watches: [
    () => contest.currentId,
    () => problem.value,
    () => minSimilarity.value,
    () => keyword.value,
    // 新结果出来就重拉
    () => status.value?.finished_at,
  ],
})

watch(
  () => contest.currentId,
  () => {
    problem.value = 'all'
    keyword.value = ''
  },
)

const starting = ref(false)

async function start(force = false): Promise<void> {
  const contestId = contest.currentId
  if (!contestId) return
  starting.value = true
  try {
    await similarityApi.start(contestId, force)
    await reload()
  } catch (err) {
    if (err instanceof ApiError && err.code === 'contest_in_progress' && !force) {
      starting.value = false
      try {
        await ElMessageBox.confirm(
          `${err.message}。比对会占用服务器 CPU；本场未结束时，比对的是考到一半的代码。`,
          '仍要比对？',
          { type: 'warning', confirmButtonText: '仍要比对', cancelButtonText: '取消' },
        )
      } catch {
        return
      }
      await start(true)
      return
    }
    ElMessage.error((err as Error).message)
  } finally {
    starting.value = false
  }
}

const REASONS: Record<string, string> = {
  ambiguous: '多份源文件，分不出哪份',
  too_large: '超过 256 KB',
  too_short: '代码太短',
  unreadable: '内容已不在服务端',
}
const skippedOpen = ref(false)

const pairOpen = ref(false)
const pairId = ref<number | null>(null)

function open(row: SimilarityPairOut): void {
  pairId.value = row.id
  pairOpen.value = true
}
</script>

<template>
  <PageShell title="成绩" :error="error" retryable @retry="reload">
    <template #sub><ScoreTabs /></template>
    <template #toolbar>
      <el-button
        type="primary"
        :loading="running || starting"
        :disabled="!contest.currentId"
        @click="start()"
      >
        {{ running ? '比对中' : status?.finished_at ? '重新比对' : '开始比对' }}
      </el-button>
    </template>

    <el-alert
      v-if="status?.state === 'failed'"
      type="error"
      show-icon
      :closable="false"
      :title="`比对失败：${status.error || '无原因'}`"
      class="notice"
    />
    <el-alert
      v-for="p in cut"
      :key="p.ident"
      type="info"
      show-icon
      :closable="false"
      :title="`${p.title || p.ident}：共 ${p.found} 对，只列出相似度最高的 ${p.listed} 对`"
      class="notice"
    />

    <SectionCard
      title="相似的代码"
      :meta="status?.finished_at ? `比对 ${compared} 份 · ${formatTime(status.finished_at)}` : ''"
      flush
    >
      <template v-if="status?.finished_at" #extra>
        <el-button v-if="skipped.length" link type="primary" @click="skippedOpen = true">
          {{ skipped.length }} 份未比对
        </el-button>
        <el-input v-model.lazy="keyword" clearable placeholder="考号或姓名" style="width: 150px" />
        <el-select v-model="problem" style="width: 150px" aria-label="题目">
          <el-option label="全部题目" value="all" />
          <el-option v-for="p in problems" :key="p.ident" :label="p.title || p.ident" :value="p.ident" />
        </el-select>
        <el-select v-model="minSimilarity" style="width: 120px" aria-label="相似度下限">
          <el-option v-for="n in [30, 40, 50, 60, 70, 80, 90]" :key="n" :label="`≥ ${n}%`" :value="n" />
        </el-select>
      </template>

      <DataTable
        :rows="pairs.rows.value"
        :row-key="(row: SimilarityPairOut) => row.id"
        :loading="pairs.loading.value"
        :total="pairs.total.value"
        :page="pairs.page.value"
        :page-size="pairs.pageSize.value"
        :filtered="Boolean(status?.finished_at)"
        :empty-text="running ? '比对中' : '还没有比对'"
        empty-filtered-text="没有符合条件的代码"
        @update:page="pairs.setPage"
        @update:pageSize="pairs.setPageSize"
      >
        <template #columns>
          <el-table-column label="相似度" width="130">
            <template #default="{ row }">
              <div class="ratio">
                <span class="ratio-value">{{ row.similarity }}%</span>
                <span class="ratio-track"><span :style="{ width: `${row.similarity}%` }" /></span>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="题目" min-width="110">
            <template #default="{ row }">{{ titleOf(row.problem) }}</template>
          </el-table-column>
          <el-table-column v-for="side in (['left', 'right'] as const)" :key="side" label="选手" min-width="170">
            <template #default="{ row }">
              <div>
                <span class="mono">{{ row[side].player_no }}</span> {{ row[side].player_name || '' }}
              </div>
              <div class="cell-sub">
                {{ [row[side].group, row[side].seat && `座位 ${row[side].seat}`].filter(Boolean).join(' · ') || '—' }}
              </div>
            </template>
          </el-table-column>
          <el-table-column label="相同部分占各自代码" width="160">
            <template #default="{ row }">{{ row.left_covered }}% / {{ row.right_covered }}%</template>
          </el-table-column>
          <el-table-column label="文件" width="100">
            <template #default="{ row }">
              <span class="cell-sub">{{ row.identical ? '完全相同' : '—' }}</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="80" fixed="right">
            <template #default="{ row }">
              <el-button link type="primary" size="small" @click="open(row)">对照</el-button>
            </template>
          </el-table-column>
        </template>
      </DataTable>
    </SectionCard>

    <SimilarityPairDialog v-model="pairOpen" :contest-id="contest.currentId" :pair-id="pairId" />

    <el-dialog v-model="skippedOpen" title="未比对的代码" width="min(560px, 94vw)">
      <el-table :data="skipped" max-height="420">
        <el-table-column label="选手" prop="player_no" width="130" />
        <el-table-column label="题目" width="130">
          <template #default="{ row }">{{ titleOf(row.problem) }}</template>
        </el-table-column>
        <el-table-column label="原因">
          <template #default="{ row }">{{ REASONS[row.reason] ?? row.reason }}</template>
        </el-table-column>
      </el-table>
    </el-dialog>
  </PageShell>
</template>

<style scoped>
.notice {
  margin-bottom: 12px;
}
.ratio {
  display: flex;
  align-items: center;
  gap: 8px;
}
.ratio-value {
  width: 42px;
  font-weight: 600;
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.ratio-track {
  flex: 1;
  height: 4px;
  border-radius: 999px;
  background: var(--sj-info-soft);
  overflow: hidden;
}
.ratio-track span {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: var(--sj-primary);
}
</style>
