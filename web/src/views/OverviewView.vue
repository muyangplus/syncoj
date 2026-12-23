<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessageBox } from 'element-plus'
import { useRoute, useRouter } from 'vue-router'

import { agentApi, authApi, machineApi, playerApi, rosterApi, scoreApi } from '@/api'
import type { AdminHealth } from '@/api'
import type {
  AgentRuntimeOut,
  BindingSuggestionOut,
  CodeRestoreOut,
  PlayerOut,
  PlayerProgressOut,
} from '@/api/types'
import BindingSuggestionsDialog from '@/components/BindingSuggestionsDialog.vue'
import ConfirmByNameDialog from '@/components/ConfirmByNameDialog.vue'
import DataTable from '@/components/DataTable.vue'
import DiagnosticsDialog from '@/components/DiagnosticsDialog.vue'
import FormDialog from '@/components/FormDialog.vue'
import OverviewTabs from '@/components/OverviewTabs.vue'
import PageShell from '@/components/PageShell.vue'
import SectionCard from '@/components/SectionCard.vue'
import StatCard from '@/components/StatCard.vue'
import PlayerImportDialog from '@/components/PlayerImportDialog.vue'
import RosterPersonPicker from '@/components/RosterPersonPicker.vue'
import { useList } from '@/composables/useList'
import { useMutation } from '@/composables/useMutation'
import { useRouteAction } from '@/composables/useRouteAction'
import { useContestStore } from '@/stores/contest'
import { clockOffsetLabel, formatBytes, formatSince, formatTime } from '@/utils/format'

const contest = useContestStore()
const route = useRoute()
const router = useRouter()

// 筛选与排序都由服务端做，结果覆盖全场；别的页面可以带 `?q=<考号>` 直接定位到人
const keyword = ref('')
/** 停手 300 毫秒才发请求，不逐字查 */
const search = ref('')
const onlyOffline = ref(false)
/** 默认离线优先：教师转一圈要找的是「谁的机器掉了」。 */
const sortMode = ref<'offline' | 'behind' | 'no'>('offline')

let typing = 0
watch(keyword, (value) => {
  window.clearTimeout(typing)
  typing = window.setTimeout(() => (search.value = value.trim()), 300)
})
watch(
  () => route.query.q,
  (value) => {
    if (typeof value !== 'string') return
    keyword.value = search.value = value
    onlyOffline.value = false
  },
  { immediate: true },
)
const filtering = computed(() => Boolean(search.value) || onlyOffline.value)

/**
 * 机器与成绩矩阵**跟着选手列表一起取**。
 *
 * 它们不是分页资源（一台机器的在线状态只有一份），而这一页要回答的是
 * "谁的座位该去看一眼" —— 三份数据必须来自同一个瞬间。分开轮询会出现
 * "选手显示在线、但机器那一列还是上一轮的名字"这种自相矛盾的画面，
 * 而教师在用的正是这种画面做判断。
 */
const agents = ref<AgentRuntimeOut[]>([])
const progress = ref<PlayerProgressOut[]>([])
/** 全场人数，不受筛选影响。 */
const playerTotal = ref(0)
const health = ref<AdminHealth | null>(null)

const list = useList<PlayerOut>({
  rowKey: (row) => row.id,
  loader: async ({ limit, offset, signal }) => {
    const contestId = contest.currentId
    // 还没选场次：列表空着但不报错 —— "没选场次"不是错误
    if (!contestId) return null
    const [players, agentRows, progressPage, serverHealth] = await Promise.all([
      playerApi.list(
        contestId,
        {
          limit,
          offset,
          q: search.value || undefined,
          online: onlyOffline.value ? false : undefined,
          order: sortMode.value,
        },
        signal,
      ),
      // 机器列表也走信封；一个场次的机器数量天然有界，一次取满
      agentApi.list(contestId, { limit: 500 }, signal),
      // 交题进度只有几个计数，一次取全场：「已交齐」才数得对。整张成绩矩阵只在成绩页拉
      scoreApi.progress(contestId, { limit: 500 }, signal),
      // 服务端级的总览：它跨所有场次，与这一页的统计口径不同，所以要分开说
      authApi.health().catch(() => null),
    ])
    agents.value = agentRows.items
    progress.value = progressPage.items
    playerTotal.value = progressPage.total
    health.value = serverHealth
    return players
  },
  // 5 秒一轮：教师盯着看"谁掉线了"，这是最需要新鲜度的一页
  interval: 5000,
  watches: [
    () => contest.currentId,
    () => search.value,
    () => onlyOffline.value,
    () => sortMode.value,
  ],
})

const agentByPlayer = computed(() => {
  const map = new Map<number, AgentRuntimeOut>()
  for (const agent of agents.value) map.set(agent.player_id, agent)
  return map
})

/**
 * 每位选手的「交题进度」。
 *
 * 巡检时要回答的是**"谁的座位该去看一眼"**，光看"回收了几个文件"答不了 ——
 * 交了一堆草稿和一个都没交，文件数看起来可能一样。
 *
 * 只统计**清单里登记过的题目**：未登记的题目可能只是历史遗留，
 * 拿它去质问选手是错的（和成绩页的口径保持一致）。
 */
const progressByPlayer = computed(() => {
  const map = new Map<
    number,
    { submitted: number; missing: number; pending: number; total: number }
  >()
  // 「交了没评测」与「根本没交」由服务端分开数好 —— 前者不用管，后者要去找人
  for (const row of progress.value) {
    map.set(row.player_id, {
      submitted: row.submitted,
      missing: row.missing,
      pending: row.pending,
      total: row.total,
    })
  }
  return map
})

const rows = computed(() =>
  list.rows.value.map((player) => ({
    player,
    agent: agentByPlayer.value.get(player.id) ?? null,
    progress: progressByPlayer.value.get(player.id) ?? null,
  })),
)

/**
 * 清空选手的影响面。
 *
 * 最后一行跟着那个勾选框走 —— 关掉保护是会改变后果的动作，
 * 那一行必须在按下之前就变成红字含义的句子，而不是按完才从结果里看出来。
 */
const clearPlayersImpact = computed(() => [
  `将删除本场次 ${playerTotal.value} 名选手，不可恢复`,
  clearKeepWithSubmissions.value
    ? '有代码或成绩的选手保留'
    : '有代码或成绩的选手一并删除',
  '机器不受影响',
])

/** 删除单个选手的影响面。有几分提交是按成绩矩阵算出来的，不是猜的。 */
const deletePlayerImpact = computed(() => {
  const player = deleteTarget.value
  if (!player) return []
  const progress = progressByPlayer.value.get(player.id)
  const submitted = progress ? progress.submitted + progress.pending : 0
  return [
    `将删除 ${player.player_no} 在本场次的代码台账与成绩，不可恢复`,
    submitted ? `已提交 ${submitted} 道题` : '无提交',
    '机器不受影响',
  ]
})

const summary = computed(() => {
  const total = playerTotal.value
  const online = agents.value.filter((agent) => agent.online).length
  const complete = progress.value.filter((row) => row.total > 0 && row.missing === 0).length
  return { total, online, offline: Math.max(0, total - online), complete }
})

/**
 * 表格行的标识。
 *
 * 表格里的行是"选手 + 机器 + 进度"拼出来的合成对象，而它的身份只取决于选手
 * —— 所以 rowKey 取选手 id。用合成对象的引用当 key 是不行的：每一轮 5 秒
 * 刷新都会重建这些对象。
 */
const tableRowKey = (row: { player: PlayerOut }) => row.player.id

// --------------------------------------------------------------------------- //
// 选手：编辑 / 删除 / 清空
// --------------------------------------------------------------------------- //

const importVisible = ref(false)

/** 人数变了：顶栏与场次页里的人数跟着更新。 */
async function refreshPlayers(): Promise<void> {
  await list.reload()
  await contest.load().catch(() => undefined)
}

/** 最近一次「按默认名单补人」的回执。 */
const rosterReceipt = ref('')

/**
 * 按当前场次的默认名单补人。
 *
 * 放在**空状态**里，因为这里正是教师发现"怎么一个人都没有"的地方。此前这里写的
 * 是一句"也可以从「名单库」建一份名单，再用「应用到场次」"——那是解释，不是出路：
 * 它把人指向另一个页面，然后就没有下一步了。
 *
 * `prune` 固定 false：这个按钮只补人不删人。
 */
const fillFromDefaultRoster = useMutation(
  (rosterId: number) => {
    const id = contest.currentId
    if (id === null) throw new Error('未选择场次')
    return rosterApi.applyToContest(id, { roster_id: rosterId, prune: false })
  },
  {
    success: (report) => {
      const bits: string[] = []
      if (report.created) bits.push(`新建 ${report.created} 人`)
      if (report.updated) bits.push(`更新 ${report.updated} 人`)
      if (report.kept) bits.push(`保留 ${report.kept} 人`)
      rosterReceipt.value = bits.length ? `已补人：${bits.join('、')}` : '无改动'
      return rosterReceipt.value
    },
    onDone: refreshPlayers,
  },
)

const editOpen = ref(false)
const editTarget = ref<PlayerOut | null>(null)
const editForm = ref({ player_no: '', name: '', seat: '', group_name: '' })

function askEdit(player: PlayerOut): void {
  editTarget.value = player
  editForm.value = {
    player_no: player.player_no,
    name: player.name ?? '',
    seat: player.seat ?? '',
    group_name: player.group_name ?? '',
  }
  editOpen.value = true
}

const savePlayer = useMutation(
  () => {
    const target = editTarget.value
    if (!target) throw new Error('没有选中选手')
    const form = editForm.value
    if (!form.player_no.trim()) throw new Error('考号不能为空')
    return playerApi.update(target.id, {
      player_no: form.player_no.trim(),
      name: form.name.trim() || null,
      seat: form.seat.trim() || null,
      group_name: form.group_name.trim() || null,
    })
  },
  {
    success: '已保存',
    onDone: async () => {
      editOpen.value = false
      editTarget.value = null
      await list.reload()
      await contest.load()
    },
  },
)

// ---- 单独延时 ----

const extendOpen = ref(false)
const extendTarget = ref<PlayerOut | null>(null)
const extendMinutes = ref(0)

const contestEndsAt = computed(() => contest.current?.ends_at ?? null)

/** 加上延时之后这名选手的结束时间。 */
function endsWith(minutes: number): string {
  if (!contestEndsAt.value) return ''
  const end = new Date(contestEndsAt.value).getTime() + minutes * 60_000
  return formatTime(new Date(end).toISOString()).slice(5, 16)
}

function askExtend(player: PlayerOut): void {
  extendTarget.value = player
  extendMinutes.value = player.extra_minutes ?? 0
  extendOpen.value = true
}

const saveExtension = useMutation(
  () => {
    const target = extendTarget.value
    if (!target) throw new Error('没有选中选手')
    return playerApi.extend(target.id, extendMinutes.value ?? 0)
  },
  {
    success: (player) =>
      player.extra_minutes
        ? `${player.player_no} 延时到 ${endsWith(player.extra_minutes)}`
        : `${player.player_no} 不延时`,
    onDone: async () => {
      extendOpen.value = false
      extendTarget.value = null
      await list.reload()
      // 场次可能刚被重新打开，延时人数也变了
      await contest.load()
    },
  },
)

const deleteTarget = ref<PlayerOut | null>(null)
const deleteOpen = ref(false)

function askDelete(player: PlayerOut): void {
  deleteTarget.value = player
  deleteOpen.value = true
}

const deletePlayer = useMutation(() => {
  const target = deleteTarget.value
  if (!target) throw new Error('没有选中选手')
  return playerApi.remove(target.id, target.player_no)
}, {
  onDone: async () => {
    deleteOpen.value = false
    deleteTarget.value = null
    await list.reload()
    await contest.load()
  },
})

const clearOpen = ref(false)
const clearKeepWithSubmissions = ref(true)

const clearPlayers = useMutation(() => {
  const contestId = contest.currentId
  if (!contestId) throw new Error('未选择场次')
  return playerApi.clear(
    contestId,
    contest.current?.slug ?? '',
    clearKeepWithSubmissions.value,
  )
}, {
  onDone: async () => {
    clearOpen.value = false
    clearKeepWithSubmissions.value = true
    await list.reload()
    await contest.load()
  },
})

// --------------------------------------------------------------------------- //
// 机器：解除绑定 / 改派 / 指定场次 / 作废
//
// 这些都在这一页而不是「机器配对」页：配对页管的是**还没有归属**的机器，
// 而这里的每一台都已经属于名单上的某个人 —— 屏幕上显示的归属就是下面这些人。
// --------------------------------------------------------------------------- //

const unbindTarget = ref<AgentRuntimeOut | null>(null)
/** 只解这份名单里的绑定；`undefined` = 全部名单。 */
const unbindRosterId = ref<number | undefined>(undefined)

const unbind = useMutation(() => {
  const target = unbindTarget.value
  if (!target) throw new Error('没有选中机器')
  return agentApi.unbind(target.agent_id, unbindRosterId.value)
}, {
  onDone: async () => {
    unbindTarget.value = null
    await list.reload()
  },
})

/** 本场所用名单里的那条绑定（场次没指定名单时没有）。 */
function contestBinding(agent: AgentRuntimeOut) {
  const rosterId = contest.current?.default_roster_id
  return rosterId ? (agent.bindings ?? []).find((item) => item.roster_id === rosterId) : undefined
}

async function askUnbind(agent: AgentRuntimeOut, onlyThisRoster = false): Promise<void> {
  const binding = onlyThisRoster ? contestBinding(agent) : undefined
  const remaining = (agent.bindings ?? []).length - (binding ? 1 : (agent.bindings ?? []).length)
  try {
    await ElMessageBox.confirm(
      remaining > 0
        ? `解除 ${binding?.roster_name} 里的绑定；其他 ${remaining} 份名单的绑定不变。`
        : `${agent.player_no} 的机器将回到待配对列表，凭据保留。`,
      '解除绑定？',
      { type: 'warning', confirmButtonText: '解除绑定', cancelButtonText: '取消' },
    )
  } catch {
    // 取消：别把目标留着 —— 留着它会让下一次确认作用在这台机器上
    unbindTarget.value = null
    return
  }
  unbindTarget.value = agent
  unbindRosterId.value = binding?.roster_id
  await unbind.run(undefined)
}

// 改派之后的同名建议（其他名单里与新的人同名、还没机器的条目）
const suggestOpen = ref(false)
const suggestAgent = ref<AgentRuntimeOut | null>(null)
const suggestions = ref<BindingSuggestionOut[]>([])

async function offerSuggestions(agent: AgentRuntimeOut): Promise<void> {
  try {
    const page = await machineApi.suggestions(agent.agent_id)
    suggestAgent.value = agent
    suggestions.value = page.items
    suggestOpen.value = page.items.length > 0
  } catch {
    // 建议拿不到不影响改派本身
  }
}

const rebindOpen = ref(false)
const rebindTarget = ref<AgentRuntimeOut | null>(null)
const rebindEntryId = ref<number | null>(null)
// 弹窗只挂载一次：每次打开重拉名单与条目
const rebindPicker = ref<InstanceType<typeof RosterPersonPicker> | null>(null)
watch(rebindOpen, (open) => {
  if (open) void rebindPicker.value?.reload()
})

function askRebind(agent: AgentRuntimeOut): void {
  rebindTarget.value = agent
  rebindEntryId.value = null
  rebindOpen.value = true
}

const rebind = useMutation(() => {
  const target = rebindTarget.value
  if (!target) throw new Error('没有选中机器')
  if (!rebindEntryId.value) throw new Error('请选择选手')
  return agentApi.rebind(target.agent_id, rebindEntryId.value)
}, {
  onDone: async () => {
    const target = rebindTarget.value
    rebindOpen.value = false
    rebindTarget.value = null
    rebindEntryId.value = null
    await list.reload()
    if (target) await offerSuggestions(target)
  },
})

const contestOpen = ref(false)
const contestTarget = ref<AgentRuntimeOut | null>(null)
/** `null` = 回到自动解析。 */
const contestChoice = ref<number | null>(null)

function askSetContest(agent: AgentRuntimeOut): void {
  contestTarget.value = agent
  // 现在的归属就是"自动解析"出来的，所以默认值也应当是"自动"：
  // 预填成当前场次会让教师以为它已经被显式指定过
  contestChoice.value = null
  contestOpen.value = true
}

const setContest = useMutation(() => {
  const target = contestTarget.value
  if (!target) throw new Error('没有选中机器')
  return agentApi.setContest(target.agent_id, contestChoice.value)
}, {
  onDone: async () => {
    contestOpen.value = false
    contestTarget.value = null
    await list.reload()
  },
})

const revokeOpen = ref(false)
const revokeTarget = ref<AgentRuntimeOut | null>(null)

function askRevokeAgent(agent: AgentRuntimeOut): void {
  revokeTarget.value = agent
  revokeOpen.value = true
}

const revokeAgent = useMutation(() => {
  const target = revokeTarget.value
  if (!target) throw new Error('没有选中机器')
  return agentApi.revoke(target.agent_id, target.hostname || target.machine_id)
}, {
  onDone: async () => {
    revokeOpen.value = false
    revokeTarget.value = null
    await list.reload()
  },
})

// 恢复代码：换机时自动进行，这里是手动再来一次
const restoreOpen = ref(false)
const restoreTarget = ref<PlayerOut | null>(null)
const restoreIncludeDeleted = ref(false)

function askRestore(player: PlayerOut): void {
  restoreTarget.value = player
  restoreIncludeDeleted.value = false
  restoreOpen.value = true
}

const restoreCode = useMutation(() => {
  const target = restoreTarget.value
  if (!target) throw new Error('没有选中选手')
  return playerApi.restoreCode(target.id, restoreIncludeDeleted.value)
}, {
  success: (result) => `将恢复 ${result.total} 个文件`,
  onDone: async () => {
    restoreOpen.value = false
    restoreTarget.value = null
    await list.reload()
  },
})

function restoreTag(state: CodeRestoreOut): { type: 'success' | 'warning' | 'danger' | 'primary'; text: string } {
  const count = `${state.restored}/${state.total}`
  if (state.status === 'pending') {
    return state.error
      ? { type: 'warning', text: `恢复代码无响应 ${count}` }
      : { type: 'primary', text: `恢复代码中 ${count}` }
  }
  if (state.status === 'failed') return { type: 'danger', text: `恢复代码失败 ${state.failed}` }
  return state.kept
    ? { type: 'warning', text: `已恢复 ${count}` }
    : { type: 'success', text: `已恢复 ${count}` }
}

function restoreDetail(state: CodeRestoreOut): string {
  const bits = [state.trigger === 'auto' ? '换机自动恢复' : '手动恢复', `到位 ${state.restored}`]
  if (state.kept) bits.push(`保留本机内容 ${state.kept}`)
  if (state.failed) bits.push(`失败 ${state.failed}`)
  if (state.error) bits.push(state.error)
  return bits.join(' · ')
}

// 诊断包：与「待配对机器」那一页共用同一个对话框组件
const diagOpen = ref(false)
const diagTarget = ref<AgentRuntimeOut | null>(null)
function askDiagnostics(agent: AgentRuntimeOut): void {
  diagTarget.value = agent
  diagOpen.value = true
}

const uninstallOpen = ref(false)
const uninstallTarget = ref<AgentRuntimeOut | null>(null)

function askUninstall(agent: AgentRuntimeOut): void {
  uninstallTarget.value = agent
  uninstallOpen.value = true
}

/**
 * 远程卸载。
 *
 * 服务端只是**记下这次请求**，真正的授权随下一轮心跳下发，所以这里没有"已删除"
 * 这种即时结果 —— 回执原文把它说清楚了，界面不要自己另编一句。
 */
const uninstallAgent = useMutation(() => {
  const target = uninstallTarget.value
  if (!target) throw new Error('没有选中机器')
  return agentApi.uninstall(target.agent_id, target.hostname || target.machine_id)
}, {
  onDone: () => {
    uninstallOpen.value = false
    uninstallTarget.value = null
  },
})

/** 单行操作走一个下拉：都放在表格里会把这一行挤到看不清数据，删除也不该挨着常用的按钮。 */
function handleCommand(
  command: string,
  row: { player: PlayerOut; agent: AgentRuntimeOut | null },
): void {
  if (command === 'edit') return askEdit(row.player)
  if (command === 'delete') return askDelete(row.player)
  const agent = row.agent
  // 其余都是对机器的操作，没有机器时菜单里不列
  if (!agent) return
  if (command === 'unbind') void askUnbind(agent)
  else if (command === 'unbind-roster') void askUnbind(agent, true)
  else if (command === 'rebind') askRebind(agent)
  else if (command === 'contest') askSetContest(agent)
  else if (command === 'revoke') askRevokeAgent(agent)
  else if (command === 'uninstall') askUninstall(agent)
  else if (command === 'diagnostics') askDiagnostics(agent)
  else if (command === 'restore') askRestore(row.player)
}

useRouteAction({ import: () => (importVisible.value = true) }, ['import'])
</script>

<template>
  <PageShell
    title="选手状态"
    :error="list.error.value"
    retryable
    @retry="list.reload"
  >
    <template #sub>
      <OverviewTabs />
      <p v-if="health" class="cell-sub server-line">
        <span class="status-dot" :class="health.ok ? 'online' : 'offline'" />
        服务端{{ health.ok ? '正常' : '异常' }} · 全库机器 {{ health.agents_online }} /
        {{ health.agents_total }} 台在线 · 数据目录 <code>{{ health.data_root }}</code>
      </p>
    </template>

    <template #toolbar>
      <el-button type="primary" @click="importVisible = true">
        <el-icon><Plus /></el-icon>导入选手
      </el-button>
      <el-button :loading="list.loading.value" @click="list.reload">
        <el-icon><Refresh /></el-icon>刷新
      </el-button>
      <el-dropdown trigger="click" @command="(command: string) => command === 'clear' && (clearOpen = true)">
        <el-button>
          更多<el-icon class="el-icon--right"><ArrowDown /></el-icon>
        </el-button>
        <template #dropdown>
          <el-dropdown-menu>
            <el-dropdown-item command="clear" class="danger-item" :disabled="!playerTotal">
              清空选手
            </el-dropdown-item>
          </el-dropdown-menu>
        </template>
      </el-dropdown>
    </template>

    <div class="stat-grid">
      <StatCard
        label="在线"
        :value="`${summary.online} / ${summary.total}`"
        sub="选手"
        icon="Connection"
        tone="success"
        :progress="summary.total ? (summary.online / summary.total) * 100 : 0"
        @click="onlyOffline = false"
      />
      <StatCard
        label="离线"
        :value="summary.offline"
        sub="选手"
        icon="Warning"
        :tone="summary.offline ? 'warning' : 'info'"
        @click="onlyOffline = true"
      />
      <StatCard
        label="已交齐"
        :value="summary.complete"
        :sub="`共 ${summary.total} 人`"
        icon="CircleCheck"
        tone="primary"
        @click="sortMode = 'behind'"
      />
      <StatCard
        label="已配对机器"
        :value="agents.length"
        sub="台"
        icon="Monitor"
        tone="info"
      />
    </div>

    <SectionCard title="选手" :meta="`${list.total.value} 人`" flush>
      <template #extra>
        <el-input
          v-model="keyword"
          placeholder="考号、姓名或座位"
          clearable
          style="width: 190px"
        >
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
        <el-select v-model="sortMode" style="width: 118px">
          <el-option label="离线优先" value="offline" />
          <el-option label="落后优先" value="behind" />
          <el-option label="按考号" value="no" />
        </el-select>
        <el-checkbox v-model="onlyOffline">只看离线</el-checkbox>
      </template>

      <DataTable
        :rows="rows"
        :row-key="tableRowKey"
        :loading="list.loading.value"
        :total="list.total.value"
        :page="list.page.value"
        :page-size="list.pageSize.value"
        @update:page="list.setPage"
        @update:pageSize="list.setPageSize"
      >
        <template #columns>
          <el-table-column label="选手" min-width="130">
            <template #default="{ row }">
              <div class="mono">{{ row.player.player_no }}</div>
              <div class="cell-sub">
                {{ row.player.name || '—' }}<template v-if="row.player.seat"> · {{ row.player.seat }}</template>
              </div>
              <el-tag v-if="row.player.extra_minutes" type="warning" effect="plain" size="small">
                延时 {{ row.player.extra_minutes }} 分钟
              </el-tag>
            </template>
          </el-table-column>

          <el-table-column label="状态" width="78">
            <template #default="{ row }">
              <el-tag :type="row.player.online ? 'success' : 'info'" effect="light">
                {{ row.player.online ? '在线' : '离线' }}
              </el-tag>
            </template>
          </el-table-column>

          <el-table-column label="最后心跳" width="160">
            <template #default="{ row }">
              <div>{{ formatSince(row.agent?.seconds_since_tick, '从未') }}</div>
              <div v-if="row.player.last_tick_at" class="cell-sub">
                {{ formatTime(row.player.last_tick_at) }}
              </div>
            </template>
          </el-table-column>

          <el-table-column label="代码文件" width="84" align="right">
            <template #default="{ row }">
              <span :class="{ muted: row.player.file_count === 0 }">{{ row.player.file_count }}</span>
            </template>
          </el-table-column>

          <el-table-column label="交题进度" width="134">
            <template #default="{ row }">
              <el-tooltip
                v-if="row.progress"
                :content="
                  `已出成绩 ${row.progress.submitted} 题 · ` +
                  `待评测 ${row.progress.pending} 题 · ` +
                  `未交 ${row.progress.missing} 题`
                "
              >
                <span class="progress">
                  <el-tag v-if="row.progress.missing > 0" type="warning" effect="plain">
                    未交 {{ row.progress.missing }}
                  </el-tag>
                  <el-tag v-else type="success" effect="plain">已交齐</el-tag>
                  <span class="cell-sub mono">
                    {{ row.progress.submitted + row.progress.pending }}/{{ row.progress.total }}
                  </span>
                </span>
              </el-tooltip>
              <span v-else class="muted">—</span>
            </template>
          </el-table-column>

          <el-table-column label="机器" min-width="180">
            <template #default="{ row }">
              <template v-if="row.agent">
                <div class="mono">{{ row.agent.hostname || '—' }}</div>
                <el-tooltip :content="row.agent.scan_root || ''" :disabled="!row.agent.scan_root">
                  <div class="cell-sub">
                    <span class="mono">{{ row.agent.machine_id?.slice(0, 16) }}</span>
                    · Agent {{ row.agent.agent_version || '未知' }}
                  </div>
                </el-tooltip>
                <div v-if="(row.agent.bindings ?? []).length > 1" class="cell-sub">
                  <div v-for="item in row.agent.bindings" :key="item.roster_id">
                    {{ item.roster_name }} · {{ item.player_no }}{{ item.name ? ` · ${item.name}` : '' }}
                  </div>
                </div>
              </template>
              <span v-else class="muted">未配对</span>
              <el-tooltip
                v-if="row.player.code_restore"
                :content="restoreDetail(row.player.code_restore)"
              >
                <el-tag :type="restoreTag(row.player.code_restore).type" effect="plain" size="small">
                  {{ restoreTag(row.player.code_restore).text }}
                </el-tag>
              </el-tooltip>
            </template>
          </el-table-column>

          <el-table-column label="磁盘剩余" width="88" align="right">
            <template #default="{ row }">
              <span class="cell-sub">{{ formatBytes(row.agent?.disk_free ?? null) }}</span>
            </template>
          </el-table-column>

          <el-table-column label="异常" min-width="120">
            <template #default="{ row }">
              <el-tooltip v-if="row.agent?.last_error" :content="row.agent.last_error">
                <span class="error-text">{{ row.agent.last_error }}</span>
              </el-tooltip>
              <div v-if="row.agent?.scan_missing?.length" class="scan-missing">
                缺选手目录：<span class="mono">{{ row.agent.scan_missing.join('、') }}</span>
              </div>
              <div v-if="row.agent?.scan_skipped" class="scan-missing">
                已跳过 {{ row.agent.scan_skipped }} 个不符合题目预设的文件
              </div>
              <div v-if="clockOffsetLabel(row.agent?.clock_offset)" class="scan-missing">
                {{ clockOffsetLabel(row.agent?.clock_offset) }}
              </div>
              <span
                v-if="
                  !row.agent?.last_error &&
                  !row.agent?.scan_missing?.length &&
                  !row.agent?.scan_skipped &&
                  !clockOffsetLabel(row.agent?.clock_offset)
                "
                class="muted"
              >
                —
              </span>
            </template>
          </el-table-column>

          <el-table-column label="操作" width="170" fixed="right">
            <template #default="{ row }">
              <el-button
                link
                type="primary"
                size="small"
                :disabled="!contestEndsAt"
                @click="askExtend(row.player)"
              >
                延时
              </el-button>
              <el-button
                link
                type="primary"
                size="small"
                :disabled="!row.player.file_count"
                @click="router.push({ name: 'files', query: { player: row.player.id } })"
              >
                代码
              </el-button>
              <el-dropdown
                trigger="click"
                @command="(command: string) => handleCommand(command, row)"
              >
                <el-button link type="primary" size="small">
                  更多<el-icon class="el-icon--right"><ArrowDown /></el-icon>
                </el-button>
                <template #dropdown>
                  <el-dropdown-menu>
                    <!-- 命令名必须与 handleCommand 里的分支一致 -->
                    <el-dropdown-item command="edit">编辑选手</el-dropdown-item>
                    <template v-if="row.agent">
                      <el-dropdown-item command="diagnostics" divided>诊断机器</el-dropdown-item>
                      <el-dropdown-item command="restore">恢复代码</el-dropdown-item>
                      <el-dropdown-item command="rebind">改派机器</el-dropdown-item>
                      <el-dropdown-item command="contest">指定场次</el-dropdown-item>
                      <el-dropdown-item
                        v-if="contestBinding(row.agent) && (row.agent.bindings ?? []).length > 1"
                        command="unbind-roster"
                      >
                        解除本场名单的绑定
                      </el-dropdown-item>
                      <el-dropdown-item command="unbind">解除全部绑定</el-dropdown-item>
                      <el-dropdown-item command="revoke" divided class="danger-item">作废机器</el-dropdown-item>
                      <el-dropdown-item command="uninstall" class="danger-item">卸载 Agent</el-dropdown-item>
                    </template>
                    <el-dropdown-item command="delete" :divided="!row.agent" class="danger-item">
                      删除选手
                    </el-dropdown-item>
                  </el-dropdown-menu>
                </template>
              </el-dropdown>
            </template>
          </el-table-column>
        </template>

        <template #empty>
          <template v-if="!filtering">
            <el-empty description="本场次无选手" :image-size="64">
              <div class="empty-actions">
                <el-button
                  v-if="contest.current?.default_roster_id"
                  type="primary"
                  :loading="fillFromDefaultRoster.pending.value"
                  @click="fillFromDefaultRoster.run(contest.current?.default_roster_id as number)"
                >
                  按默认名单「{{ contest.current?.default_roster_name }}」补人
                </el-button>
                <el-button @click="importVisible = true">导入选手</el-button>
              </div>
            </el-empty>
          </template>
          <template v-else>无匹配选手</template>
        </template>
      </DataTable>
    </SectionCard>

    <PlayerImportDialog
      v-model="importVisible"
      :contest-id="contest.currentId"
      @imported="refreshPlayers"
    />

    <FormDialog
      v-model="editOpen"
      title="编辑选手"
      :submitting="savePlayer.pending.value"
      @submit="savePlayer.run(undefined)"
    >
      <el-form label-width="90px">
        <el-form-item label="考号">
          <el-input v-model="editForm.player_no" maxlength="64" placeholder="例如 S001" />
        </el-form-item>
        <el-form-item label="姓名">
          <el-input v-model="editForm.name" maxlength="64" />
        </el-form-item>
        <el-form-item label="座位">
          <el-input v-model="editForm.seat" maxlength="32" placeholder="例如 A-12" />
        </el-form-item>
        <el-form-item label="分组">
          <el-input v-model="editForm.group_name" maxlength="64" />
        </el-form-item>
      </el-form>
      <el-alert
        type="info"
        :closable="false"
        show-icon
        title="修改考号不会重命名磁盘上的旧目录"
      />
    </FormDialog>

    <FormDialog
      v-model="extendOpen"
      :title="`延时 ${extendTarget?.player_no ?? ''}`"
      width="420px"
      :submitting="saveExtension.pending.value"
      @submit="saveExtension.run(undefined)"
    >
      <el-form label-width="90px" @submit.prevent>
        <el-form-item label="延时">
          <el-input-number v-model="extendMinutes" :min="0" :max="1440" :step="5" :precision="0" />
          <span class="extend-unit">分钟</span>
        </el-form-item>
        <el-form-item label="结束时间">
          <span class="mono">{{ endsWith(extendMinutes ?? 0) }}</span>
        </el-form-item>
      </el-form>
    </FormDialog>

    <ConfirmByNameDialog
      v-model="deleteOpen"
      title="删除选手？"
      :expected="deleteTarget?.player_no ?? ''"
      :submitting="deletePlayer.pending.value"
      confirm-text="删除"
      :impact="deletePlayerImpact"
      @confirm="deletePlayer.run(undefined)"
    />

    <ConfirmByNameDialog
      v-model="clearOpen"
      title="清空选手？"
      :expected="contest.current?.slug ?? ''"
      :submitting="clearPlayers.pending.value"
      confirm-text="清空"
      :impact="clearPlayersImpact"
      @confirm="clearPlayers.run(undefined)"
    >
      <el-checkbox v-model="clearKeepWithSubmissions">保留有代码或成绩的选手</el-checkbox>
      <el-alert
        v-if="!clearKeepWithSubmissions"
        type="error"
        :closable="false"
        show-icon
        title="提交将一并删除，不可恢复"
      />
    </ConfirmByNameDialog>

    <FormDialog
      v-model="rebindOpen"
      title="改派机器"
      :submitting="rebind.pending.value"
      :disabled="!rebindEntryId"
      confirm-text="改派"
      @submit="rebind.run(undefined)"
    >
      <RosterPersonPicker
        ref="rebindPicker"
        v-model="rebindEntryId"
        :default-roster-id="contest.current?.default_roster_id ?? null"
      />
    </FormDialog>

    <BindingSuggestionsDialog
      v-model="suggestOpen"
      :agent-id="suggestAgent?.agent_id ?? null"
      :label="suggestAgent?.hostname || suggestAgent?.player_no"
      :suggestions="suggestions"
      @done="list.reload()"
    />

    <FormDialog
      v-model="contestOpen"
      title="指定场次"
      :submitting="setContest.pending.value"
      confirm-text="保存"
      @submit="setContest.run(undefined)"
    >
      <el-form label-width="80px">
        <el-form-item label="场次">
          <el-select v-model="contestChoice" clearable placeholder="自动匹配" style="width: 260px">
            <el-option
              v-for="item in contest.active"
              :key="item.id"
              :label="`${item.name}（${item.slug}）`"
              :value="item.id"
            />
          </el-select>
        </el-form-item>
      </el-form>
    </FormDialog>

    <ConfirmByNameDialog
      v-model="revokeOpen"
      title="作废机器？"
      :expected="revokeTarget?.hostname || revokeTarget?.machine_id || ''"
      :submitting="revokeAgent.pending.value"
      confirm-text="作废"
      detail="将作废这台机器的凭据，不可恢复；需重新注册并配对。"
      @confirm="revokeAgent.run(undefined)"
    />

    <ConfirmByNameDialog
      v-model="uninstallOpen"
      title="卸载 Agent？"
      :expected="uninstallTarget?.hostname || uninstallTarget?.machine_id || ''"
      :submitting="uninstallAgent.pending.value"
      confirm-text="卸载"
      detail="机器下次心跳时将删除程序、服务单元与注册密钥，不可恢复。"
      :impact="['授权 15 分钟内有效']"
      @confirm="uninstallAgent.run(undefined)"
    />

    <FormDialog
      v-model="restoreOpen"
      :title="`恢复 ${restoreTarget?.player_no ?? ''} 的代码？`"
      :submitting="restoreCode.pending.value"
      confirm-text="恢复"
      @submit="restoreCode.run(undefined)"
    >
      <p>机器上的旧版本将替换为最新回收的版本；改过的文件保留。</p>
      <el-checkbox v-model="restoreIncludeDeleted">包括已消失的文件</el-checkbox>
    </FormDialog>

    <DiagnosticsDialog
      v-model="diagOpen"
      :agent-id="diagTarget?.agent_id ?? 0"
      :label="diagTarget?.hostname || diagTarget?.machine_id || ''"
    />
  </PageShell>
</template>

<style scoped>
.extend-unit {
  margin-left: 8px;
}

.server-line {
  margin: 4px 0 0;
}
.progress {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  white-space: nowrap;
}

.empty-actions {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  flex-wrap: wrap;
}

.muted {
  color: var(--sj-text-3);
}

.error-text {
  color: var(--sj-danger);
  font-size: 12px;
  display: inline-block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  vertical-align: middle;
}

.scan-missing {
  color: var(--sj-warning);
  font-size: 12px;
  line-height: 1.5;
  word-break: break-all;
}

.danger-item {
  color: var(--el-color-danger);
}
</style>
