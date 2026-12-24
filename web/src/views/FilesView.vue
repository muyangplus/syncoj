<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'

import { useRoute, useRouter } from 'vue-router'

import { fileApi, playerApi, problemApi } from '@/api'
import type { PlayerOut, ProblemOut, SourceFileOut } from '@/api/types'
import ConfirmByNameDialog from '@/components/ConfirmByNameDialog.vue'
import DataTable from '@/components/DataTable.vue'
import ManualSubmitDialog from '@/components/ManualSubmitDialog.vue'
import PageShell from '@/components/PageShell.vue'
import SectionCard from '@/components/SectionCard.vue'
import StatCard from '@/components/StatCard.vue'
import VersionDiffDialog from '@/components/VersionDiffDialog.vue'
import { useList } from '@/composables/useList'
import { useMutation } from '@/composables/useMutation'
import { useContestStore } from '@/stores/contest'
import { formatBytes, formatTime } from '@/utils/format'
import { writeClipboard } from '@/utils/clipboard'

const contest = useContestStore()
const router = useRouter()
const route = useRoute()

const playerFilter = ref<number | null>(null)
const includeDeleted = ref(false)
const keyword = ref('')
/** 归题筛选：``'all'`` / ``'matched'`` / ``'loose'`` / 具体题目标识。 */
const problemFilter = ref('all')
/** 默认最近更新在前：收卷时盯的是「谁还在改」；按路径适合核对「谁交了哪几题」。 */
const sortMode = ref<'recent' | 'path'>('recent')

/** 停手 300 毫秒才发请求，不逐字查 */
const search = ref('')
let typing = 0
watch(keyword, (value) => {
  window.clearTimeout(typing)
  typing = window.setTimeout(() => (search.value = value.trim()), 300)
})

// 从选手状态、座位图过来时只看这一个人
watch(
  () => route.query.player,
  (value) => {
    const id = Number(value)
    if (value && Number.isInteger(id)) playerFilter.value = id
  },
  { immediate: true },
)

const pickedProblem = computed(() =>
  ['all', 'matched', 'loose'].includes(problemFilter.value) ? undefined : problemFilter.value,
)
/** 全场未归类的文件数，不受筛选影响。 */
const looseTotal = ref(0)

const list = useList<SourceFileOut>({
  rowKey: (row) => row.id,
  loader: async ({ limit, offset, signal }) => {
    const contestId = contest.currentId
    // 还没选场次时返回 null —— 列表空着但**不报错**。"没选场次"不是错误
    if (!contestId) return null
    const [page, loose] = await Promise.all([
      fileApi.list(
        contestId,
        {
          limit,
          offset,
          playerId: playerFilter.value ?? undefined,
          includeDeleted: includeDeleted.value,
          q: search.value || undefined,
          problem: pickedProblem.value,
          matched: { matched: true, loose: false }[problemFilter.value],
          order: sortMode.value,
        },
        signal,
      ),
      fileApi.list(contestId, { limit: 1, matched: false }, signal),
    ])
    looseTotal.value = loose.total
    return page
  },
  // 8 秒一轮：考试进行中教师会盯着这一页看"谁交上来了"
  interval: 8000,
  watches: [
    () => contest.currentId,
    () => playerFilter.value,
    () => includeDeleted.value,
    () => search.value,
    () => problemFilter.value,
    () => sortMode.value,
  ],
})

/** 选手与题目只用来做筛选下拉。都很小，一次取完。 */
const players = ref<PlayerOut[]>([])
const problems = ref<ProblemOut[]>([])

async function loadOptions(): Promise<void> {
  const contestId = contest.currentId
  players.value = []
  problems.value = []
  if (!contestId) return
  // 筛选项拉不到不该把主列表也弄成错误状态：主列表自己会报它的问题
  const [playerItems, problemPage] = await Promise.allSettled([
    playerApi.all(contestId),
    problemApi.list(contestId, { limit: 500 }),
  ])
  if (contest.currentId !== contestId) return
  if (playerItems.status === 'fulfilled') players.value = playerItems.value
  if (problemPage.status === 'fulfilled') problems.value = problemPage.value.items
}

void loadOptions()
watch(
  () => contest.currentId,
  (_now, before) => {
    // 选手与题目都是上一场的，留着会让新场次看起来一份代码都没有。
    // before 为空是首次加载：地址里带来的 ?player= 要留住
    if (before) {
      playerFilter.value = null
      problemFilter.value = 'all'
    }
    void loadOptions()
  },
)

/** 复制正文用的小工具。只服务于这个页面的对话框，不值得单独成模块。 */
async function copyText(text: string): Promise<void> {
  if (!text) return
  try {
    await writeClipboard(text)
    ElMessage.success('已复制')
  } catch {
    ElMessage.warning('复制失败，请手工选取')
  }
}

/** 本页字节合计。**精确值** —— 核对代码时"1.2 KB"答不了"是不是这一份"。 */
const pageBytes = computed(() => list.rows.value.reduce((sum, file) => sum + file.size, 0))
const filtered = computed(
  () => Boolean(search.value) || problemFilter.value !== 'all' || playerFilter.value !== null,
)

// --------------------------------------------------------------------------- //
// 看一份代码
//
// "收代码的系统收完之后教师只能去磁盘上翻 source/" 是最刺眼的缺口。
// 这里让他一次点击就看到内容 —— 不落地到下载目录，也不依赖服务端的
// Content-Disposition。
// --------------------------------------------------------------------------- //

const viewerOpen = ref(false)
const viewerTitle = ref('')
const viewerText = ref('')
const viewerLoading = ref(false)
const viewerError = ref<string | null>(null)

/** 超过这个大小就不往界面上贴了：几 MB 的代码贴进 <pre> 会把浏览器卡住。 */
const VIEW_LIMIT_BYTES = 512 * 1024

/** 第几次打开：点了另一份之后，前一份晚到的正文要丢掉。 */
let viewing = 0

async function view(row: SourceFileOut): Promise<void> {
  const mine = ++viewing
  viewerLoading.value = false
  viewerOpen.value = true
  viewerTitle.value = `${row.player_no} · ${row.rel_path}`
  viewerText.value = ''
  viewerError.value = null

  if (row.size > VIEW_LIMIT_BYTES) {
    viewerError.value = `文件过大（${row.size} 字节），超过 ${formatBytes(VIEW_LIMIT_BYTES)} 预览上限`
    return
  }
  if (!row.content_stored) {
    viewerError.value = '缺内容：未完成上传'
    return
  }

  viewerLoading.value = true
  try {
    const text = await fileApi.content(row.id)
    if (mine === viewing) viewerText.value = text
  } catch (err) {
    if (mine === viewing) viewerError.value = (err as Error).message
  } finally {
    if (mine === viewing) viewerLoading.value = false
  }
}

const downloadFile = useMutation(async (row: SourceFileOut) => {
  const name = row.rel_path.split('/').pop() || 'code.txt'
  await fileApi.download(row.id, name)
  return { detail: `已下载 ${name}` }
}, {})

// ---- 补交与版本对比 ----

const submitOpen = ref(false)

const diffOpen = ref(false)
const diffRow = ref<SourceFileOut | null>(null)

function openDiff(row: SourceFileOut): void {
  diffRow.value = row
  diffOpen.value = true
}

// --------------------------------------------------------------------------- //
// 删除与清空
// --------------------------------------------------------------------------- //

/** 单条删除在服务端是**硬删**：行没了，勾上`含已删除`也看不到（ADR-0003 的 2026-11 修订）。 */
const removeFile = useMutation((row: SourceFileOut) => fileApi.remove(row.id), {
  onDone: () => list.reload(),
})

async function askRemove(row: SourceFileOut): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `将删除 ${row.player_no} 的 ${row.rel_path} 台账记录，不可恢复；机器上仍有该文件时，下一轮扫描会重新回收。`,
      '删除台账记录？',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  await removeFile.run(row)
}

const clearOpen = ref(false)
const clearPurge = ref(false)

const clearFiles = useMutation(
  () => {
    const contestId = contest.currentId
    if (!contestId) throw new Error('未选择场次')
    return fileApi.clear(contestId, contest.current?.slug ?? '', {
      purge: clearPurge.value,
      playerId: playerFilter.value ?? undefined,
    })
  },
  {
    onDone: async () => {
      clearOpen.value = false
      clearPurge.value = false
      await list.reload()
    },
  },
)

// --------------------------------------------------------------------------- //
// 导出
// --------------------------------------------------------------------------- //

const exporting = ref(false)

async function exportZip(): Promise<void> {
  const contestId = contest.currentId
  if (!contestId) return
  exporting.value = true
  try {
    // 导出**默认带上已删除的代码**：考场现实是"选手确实交过，只是后来被清了"，
    // 复核成绩时这份历史比干净的数据重要
    await fileApi.exportZip(contestId, {
      playerId: playerFilter.value ?? undefined,
      problem: pickedProblem.value,
      includeDeleted: true,
    })
    ElMessage.success('已开始导出')
  } catch (err) {
    ElMessage.error((err as Error).message)
  } finally {
    exporting.value = false
  }
}

/** 某个筛选条件下有多少条 —— 清空确认文案里要写出真实数量，不能只写"全部"。 */
const scopeLabel = computed(() => {
  const parts: string[] = []
  const player = players.value.find((item) => item.id === playerFilter.value)
  parts.push(player ? `选手 ${player.player_no}` : '全部选手')
  if (clearPurge.value) parts.push('全部记录')
  else parts.push('已消失的记录')
  return parts.join(' · ')
})
</script>

<template>
  <PageShell title="代码台账" :error="list.error.value" retryable @retry="list.reload">
    <template #toolbar>
      <el-button :loading="list.loading.value" @click="list.reload">
        <el-icon><Refresh /></el-icon>刷新
      </el-button>
      <el-button type="primary" :loading="exporting" :disabled="!list.total.value" @click="exportZip">
        <el-icon><Download /></el-icon>导出 zip
      </el-button>
      <el-button :disabled="!players.length" @click="submitOpen = true">
        <el-icon><Upload /></el-icon>补交代码
      </el-button>
      <el-dropdown trigger="click">
        <el-button>
          更多<el-icon class="el-icon--right"><ArrowDown /></el-icon>
        </el-button>
        <template #dropdown>
          <el-dropdown-menu>
            <el-dropdown-item @click="clearOpen = true">
              <span class="danger-item">清理台账</span>
            </el-dropdown-item>
          </el-dropdown-menu>
        </template>
      </el-dropdown>
    </template>

    <div class="stat-grid">
      <StatCard
        label="台账记录"
        :value="`${list.total.value} 条`"
        :sub="filtered ? '符合筛选' : '全场'"
        icon="Document"
      />
      <StatCard
        label="本页字节"
        :value="pageBytes.toLocaleString()"
        :sub="formatBytes(pageBytes)"
        icon="Coin"
        tone="success"
      />
      <StatCard
        label="未归类"
        :value="`${looseTotal} 个`"
        sub="全场"
        icon="Warning"
        :tone="looseTotal ? 'warning' : 'info'"
        @click="problemFilter = problemFilter === 'loose' ? 'all' : 'loose'"
      />
    </div>

    <SectionCard title="文件" :meta="`共 ${list.total.value} 条`" flush>
      <template #extra>
        <el-select
          v-model="playerFilter"
          placeholder="全部选手"
          clearable
          filterable
          style="width: 160px"
        >
          <el-option
            v-for="player in players"
            :key="player.id"
            :label="`${player.player_no}${player.name ? ' ' + player.name : ''}`"
            :value="player.id"
          />
        </el-select>
        <el-select v-model="problemFilter" style="width: 130px">
          <el-option label="全部归属" value="all" />
          <el-option label="已归题" value="matched" />
          <el-option label="未归类" value="loose" />
          <el-option v-for="p in problems" :key="p.id" :label="p.title ? `${p.ident} ${p.title}` : p.ident" :value="p.ident" />
        </el-select>
        <el-select v-model="sortMode" style="width: 118px">
          <el-option label="最近更新" value="recent" />
          <el-option label="按路径" value="path" />
        </el-select>
        <el-input
          v-model="keyword"
          placeholder="路径、考号或姓名"
          clearable
          style="width: 190px"
        >
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
        <el-checkbox v-model="includeDeleted">含已删除</el-checkbox>
      </template>

      <DataTable
        :rows="list.rows.value"
        :row-key="(row: SourceFileOut) => row.id"
        :loading="list.loading.value"
        :total="list.total.value"
        :page="list.page.value"
        :page-size="list.pageSize.value"
        @update:page="list.setPage"
        @update:pageSize="list.setPageSize"
      >
        <template #columns>
          <el-table-column label="考号" width="110" prop="player_no" />

          <el-table-column label="路径" min-width="220">
            <template #default="{ row }">
              <span class="mono" :class="{ deleted: row.deleted_at }">{{ row.rel_path }}</span>
              <el-tag v-if="row.manual" size="small" type="warning" effect="plain" class="manual-tag">补交</el-tag>
            </template>
          </el-table-column>

          <el-table-column label="归属" width="100">
            <template #default="{ row }">
              <el-tag v-if="row.problem" effect="plain">{{ row.problem }}</el-tag>
              <el-tag v-else type="warning" effect="plain">未归类</el-tag>
            </template>
          </el-table-column>

          <!-- 精确字节数用于核对，可读形式放 tooltip -->
          <el-table-column label="字节数" width="80" align="right">
            <template #default="{ row }">
              <el-tooltip :content="formatBytes(row.size)">
                <span class="mono">{{ row.size }}</span>
              </el-tooltip>
            </template>
          </el-table-column>

          <el-table-column label="修订" width="70" align="right">
            <template #default="{ row }">
              <span>#{{ row.revision }}</span>
            </template>
          </el-table-column>

          <el-table-column label="内容哈希" width="130">
            <template #default="{ row }">
              <el-tooltip :content="row.sha256">
                <span class="mono muted">{{ row.sha256.slice(0, 12) }}…</span>
              </el-tooltip>
            </template>
          </el-table-column>

          <el-table-column label="最近出现 / 首次回收" width="160">
            <template #default="{ row }">
              <div class="time">{{ formatTime(row.last_seen_at) }}</div>
              <div class="cell-sub">{{ formatTime(row.first_seen_at) }}</div>
            </template>
          </el-table-column>

          <el-table-column label="状态" width="90">
            <template #default="{ row }">
              <el-tag v-if="row.deleted_at" type="danger" effect="plain">已消失</el-tag>
              <el-tag v-else-if="row.content_stored" type="success" effect="light">已归档</el-tag>
              <el-tag v-else type="warning" effect="plain">缺内容</el-tag>
            </template>
          </el-table-column>

          <el-table-column label="操作" width="188" fixed="right">
            <template #default="{ row }">
              <el-button link type="primary" size="small" @click="view(row)">查看</el-button>
              <el-button link type="primary" size="small" :disabled="!row.revision" @click="openDiff(row)">
                对比
              </el-button>
              <el-button
                link
                type="primary"
                size="small"
                :loading="downloadFile.pending.value"
                @click="downloadFile.run(row)"
              >
                下载
              </el-button>
              <el-button link type="danger" size="small" @click="askRemove(row)">删除</el-button>
            </template>
          </el-table-column>
        </template>

        <template #empty>
          <div>{{ filtered ? '无匹配的代码' : '无代码' }}</div>
          <el-button v-if="!filtered" link type="primary" style="margin-top: 8px" @click="router.push({ name: 'overview' })">
            查看选手状态
          </el-button>
        </template>
      </DataTable>
    </SectionCard>

    <el-dialog v-model="viewerOpen" :title="viewerTitle" width="760px">
      <el-alert v-if="viewerError" type="warning" :closable="false" show-icon :title="viewerError" />
      <div v-else v-loading="viewerLoading" class="viewer">
        <pre class="viewer-text">{{ viewerText }}</pre>
      </div>
      <template #footer>
        <el-button @click="viewerOpen = false">关闭</el-button>
        <el-button type="primary" :disabled="!viewerText" @click="copyText(viewerText)">复制全文</el-button>
      </template>
    </el-dialog>

    <ManualSubmitDialog
      v-model="submitOpen"
      :contest-id="contest.currentId"
      :players="players"
      :player-id="playerFilter"
      @done="list.reload"
    />
    <VersionDiffDialog
      v-model="diffOpen"
      :contest-id="contest.currentId"
      :player-id="diffRow?.player_id ?? null"
      :player-no="diffRow?.player_no ?? ''"
      :rel-path="diffRow?.rel_path ?? null"
      :version-id="null"
    />

    <!-- 清理台账：服务端硬删；confirm 为场次标识 -->
    <ConfirmByNameDialog
      v-model="clearOpen"
      title="清理代码台账？"
      :expected="contest.current?.slug ?? ''"
      :submitting="clearFiles.pending.value"
      confirm-text="清理"
      :impact="[`当前范围 ${list.total.value} 条记录`, `清理：${scopeLabel}`]"
      detail="将删除台账记录，不可恢复；不会删除机器上的文件。"
      @confirm="clearFiles.run(undefined)"
    >
      <el-checkbox v-model="clearPurge">连同未消失的记录</el-checkbox>
      <el-alert
        v-if="clearPurge"
        type="error"
        :closable="false"
        show-icon
        style="margin-top: 8px"
        title="机器上仍存在的文件会在下一轮扫描重新回收。"
      />
    </ConfirmByNameDialog>
  </PageShell>
</template>

<style scoped>
@media (min-width: 761px) {
  .stat-grid {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
.time {
  font-size: 12px;
  line-height: 1.5;
}

.mono.deleted {
  color: var(--sj-text-3);
  text-decoration: line-through;
}

.manual-tag {
  margin-left: 6px;
}

.danger-item {
  color: var(--sj-danger);
}

.viewer {
  max-height: 60vh;
  overflow: auto;
  background: var(--sj-surface-2);
  border: 1px solid var(--sj-border);
  border-radius: var(--sj-radius-sm);
  padding: 12px;
}

.viewer-text {
  margin: 0;
  font-family: var(--sj-mono);
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-all;
}
</style>
