<script setup lang="ts">
/**
 * 打印成绩单（§13.5）：全场一张，或每人一张。
 *
 * 分数取成绩矩阵，总分与名次取统计接口，这里只排版。纸面颜色写死黑白：
 * 管理端开着深色模式时，纸上不能跟着变深。
 */
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'

import { scoreApi } from '@/api'
import { useContestData } from '@/composables/useContestData'
import { useContestStore } from '@/stores/contest'
import type { ScoreCellOut } from '@/api/types'
import { formatTime } from '@/utils/format'

const contest = useContestStore()
const router = useRouter()

/** 一小时才轮询一次：排版途中数字自己变，印出来的几页会对不上。要新数据就点刷新。 */
const { data, loading, error, reload } = useContestData(
  async (contestId) => {
    const [matrix, stats] = await Promise.all([scoreApi.matrix(contestId), scoreApi.stats(contestId)])
    return { matrix, stats, at: new Date().toISOString() }
  },
  { interval: 3600_000 },
)

const loadError = ref<string | null>(null)
onMounted(async () => {
  if (contest.contests.length) return
  try {
    await contest.load()
  } catch (err) {
    loadError.value = (err as Error).message
  }
})

const mode = ref<'sheet' | 'cards'>('sheet')
const order = ref<'rank' | 'no'>('rank')
/** `all` = 全场，否则 `g:<分组名>`（分组名可以是空串）。 */
const picked = ref('all')
const showRank = ref(true)
const perPage = ref(4)

const columns = computed(() =>
  (data.value?.matrix.columns ?? []).map((column) => ({
    ident: column.ident,
    title: column.title || column.ident,
    full: data.value?.stats.problems?.find((item) => item.ident === column.ident)?.full_score ?? null,
  })),
)
const groups = computed(() => (data.value?.stats.groups ?? []).map((item) => item.name))
const grouped = computed(() => groups.value.some(Boolean))
const fullScore = computed(() => data.value?.stats.full_score ?? null)

const people = computed(() => {
  const cellsOf = new Map(
    (data.value?.matrix.rows ?? []).map((row) => [
      row.player_id,
      new Map((row.cells ?? []).map((cell) => [cell.problem, cell])),
    ]),
  )
  const rows = (data.value?.stats.ranking ?? [])
    .filter((row) => picked.value === 'all' || row.group === picked.value.slice(2))
    .map((row) => ({ ...row, scores: columns.value.map((c) => cellText(cellsOf.get(row.player_id)?.get(c.ident))) }))
  if (order.value === 'no') rows.sort((a, b) => (a.player_no < b.player_no ? -1 : a.player_no > b.player_no ? 1 : 0))
  return rows
})

/** 没有分数的格子写明原因，不印成 0，也不留白。 */
function cellText(cell: ScoreCellOut | undefined): string {
  if (!cell || cell.parse_status === 'missing') return cell?.submitted ? '待评测' : '未交'
  if (cell.parse_status === 'unparsed' || cell.score === null || cell.score === undefined) return '未解析'
  return String(cell.score)
}

const pages = computed(() => {
  const out = []
  for (let i = 0; i < people.value.length; i += perPage.value) out.push(people.value.slice(i, i + perPage.value))
  return out
})

const title = computed(() => contest.current?.name ?? '')
const date = computed(() => (contest.current?.starts_at ? formatTime(contest.current.starts_at).slice(0, 10) : ''))
const incomplete = computed(() => people.value.filter((row) => row.pending || row.unparsed).length)

function print(): void {
  window.print()
}
</script>

<template>
  <div class="print-page">
    <header class="controls">
      <el-button @click="router.push({ name: 'scores' })"><el-icon><Back /></el-icon>返回</el-button>
      <el-radio-group v-model="mode" aria-label="版式">
        <el-radio-button value="sheet">全场一张</el-radio-button>
        <el-radio-button value="cards">每人一张</el-radio-button>
      </el-radio-group>
      <el-select v-if="mode === 'cards'" v-model="perPage" style="width: 130px" aria-label="每页人数">
        <el-option v-for="n in [1, 2, 4]" :key="n" :label="`每页 ${n} 人`" :value="n" />
      </el-select>
      <el-select v-model="order" style="width: 130px" aria-label="排序">
        <el-option label="按名次" value="rank" />
        <el-option label="按考号" value="no" />
      </el-select>
      <el-select v-if="grouped" v-model="picked" style="width: 150px" aria-label="分组">
        <el-option label="全场" value="all" />
        <el-option v-for="name in groups" :key="name" :label="name || '未分组'" :value="`g:${name}`" />
      </el-select>
      <el-checkbox v-model="showRank">显示名次</el-checkbox>
      <el-button :loading="loading" @click="reload"><el-icon><RefreshRight /></el-icon>刷新</el-button>
      <el-button type="primary" :disabled="!people.length" @click="print">
        <el-icon><Printer /></el-icon>打印
      </el-button>
      <el-alert v-if="error || loadError" type="error" :closable="false" show-icon :title="(error || loadError) ?? ''" />
      <el-alert v-if="incomplete" type="warning" :closable="false" show-icon :title="`${incomplete} 人还有题未出分`" />
    </header>

    <div v-if="!people.length" v-loading="loading" class="empty">{{ loading ? '' : '无成绩数据' }}</div>

    <article v-else-if="mode === 'sheet'" class="paper">
      <h1>{{ title }} 成绩单</h1>
      <p class="meta">
        <span v-if="date">{{ date }}</span>
        <span v-if="picked !== 'all'">{{ picked.slice(2) || '未分组' }}</span>
        <span>{{ people.length }} 人</span>
        <span v-if="fullScore">满分 {{ fullScore }}</span>
        <span>数据截至 {{ formatTime(data?.at) }}</span>
      </p>
      <table>
        <thead>
          <tr>
            <th v-if="showRank">名次</th>
            <th>考号</th>
            <th>姓名</th>
            <th v-if="grouped">分组</th>
            <th v-for="c in columns" :key="c.ident" class="num">
              {{ c.title }}<small v-if="c.full">（{{ c.full }}）</small>
            </th>
            <th class="num">总分</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in people" :key="row.player_id">
            <td v-if="showRank">{{ row.rank ?? '—' }}</td>
            <td>{{ row.player_no }}</td>
            <td>{{ row.player_name }}</td>
            <td v-if="grouped">{{ row.group }}</td>
            <td v-for="(text, i) in row.scores" :key="i" class="num">{{ text }}</td>
            <td class="num"><strong>{{ row.total ?? '—' }}</strong></td>
          </tr>
        </tbody>
      </table>
    </article>

    <template v-else>
      <article v-for="(group, p) in pages" :key="p" class="paper cards">
        <section v-for="row in group" :key="row.player_id" class="card" :style="{ height: `${Math.floor(267 / perPage)}mm` }">
          <h2>{{ title }} 成绩单</h2>
          <p class="meta">
            <span>考号 <strong>{{ row.player_no }}</strong></span>
            <span v-if="row.player_name">姓名 <strong>{{ row.player_name }}</strong></span>
            <span v-if="row.group">分组 {{ row.group }}</span>
            <span v-if="date">{{ date }}</span>
          </p>
          <table>
            <thead>
              <tr>
                <th v-for="c in columns" :key="c.ident" class="num">
                  {{ c.title }}<small v-if="c.full">（{{ c.full }}）</small>
                </th>
                <th class="num">总分<small v-if="fullScore">（{{ fullScore }}）</small></th>
                <th v-if="showRank" class="num">名次</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td v-for="(text, i) in row.scores" :key="i" class="num">{{ text }}</td>
                <td class="num"><strong>{{ row.total ?? '—' }}</strong></td>
                <td v-if="showRank" class="num">{{ row.rank ?? '—' }}</td>
              </tr>
            </tbody>
          </table>
        </section>
      </article>
    </template>
  </div>
</template>

<style scoped>
.print-page {
  min-height: 100%;
  padding: 16px;
  background: var(--sj-bg);
}
.controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  max-width: 1000px;
  margin: 0 auto 16px;
}
.controls .el-button {
  margin-left: 0;
}
.empty {
  padding: 60px 0;
  text-align: center;
  color: var(--sj-text-3);
}

/* 纸面：颜色写死，不跟深色模式 */
.paper {
  max-width: 210mm;
  margin: 0 auto 16px;
  padding: 15mm 12mm;
  overflow-x: auto;
  background: #fff;
  color: #000;
  box-shadow: var(--sj-shadow-lg);
}
h1,
h2 {
  margin: 0 0 6px;
  text-align: center;
  font-size: 20px;
}
h2 {
  font-size: 16px;
}
.meta {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 2px 18px;
  margin: 0 0 10px;
  font-size: 13px;
}
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
th,
td {
  padding: 4px 6px;
  border: 1px solid #000;
  text-align: left;
  overflow-wrap: anywhere;
}
th small {
  font-weight: 400;
}
.num {
  text-align: right;
}
.cards {
  padding-block: 0;
}
.card {
  box-sizing: border-box;
  padding: 8mm 0;
}
/* 裁切线 */
.card + .card {
  border-top: 1px dashed #666;
}

@page {
  margin: 15mm 12mm;
}
@media print {
  .controls {
    display: none;
  }
  .print-page {
    padding: 0;
    background: #fff;
  }
  .paper {
    max-width: none;
    margin: 0;
    padding: 0;
    overflow: visible;
    box-shadow: none;
  }
  .cards:not(:last-child) {
    break-after: page;
  }
  /* 表头每页重复，一行不拆到两页 */
  thead {
    display: table-header-group;
  }
  tr,
  .card {
    break-inside: avoid;
  }
}
</style>
