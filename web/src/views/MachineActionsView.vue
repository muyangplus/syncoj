<script setup lang="ts">
/** 远程操作：在选手的桌面里打开考生页、启动程序，或把调试信息取回来。单台与批量同一套按钮。 */
import { computed, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'

import { machineApi } from '@/api'
import { ApiError } from '@/api/client'
import { describeError } from '@/api/crud'
import type { MachineActionIn, MachineActionRowOut, MachineAppOut } from '@/api/types'
import DataTable from '@/components/DataTable.vue'
import DiagnosticsDialog from '@/components/DiagnosticsDialog.vue'
import FormDialog from '@/components/FormDialog.vue'
import PageShell from '@/components/PageShell.vue'
import SectionCard from '@/components/SectionCard.vue'
import { useList } from '@/composables/useList'
import { usePolling } from '@/composables/usePolling'
import { formatSince, formatTime } from '@/utils/format'

type Kind = MachineActionIn['kind']
type LastAction = NonNullable<MachineActionRowOut['last_action']>

const STATES: Record<LastAction['state'], { label: string; type: 'primary' | 'success' | 'danger' | 'info' }> = {
  pending: { label: '等待机器', type: 'primary' },
  done: { label: '已打开', type: 'success' },
  failed: { label: '没打开', type: 'danger' },
  expired: { label: '已作废', type: 'info' },
}

const machines = useList<MachineActionRowOut>({
  loader: ({ limit, offset, signal }) => machineApi.actionMachines({ limit, offset }, signal),
  rowKey: (row) => row.agent_id,
  pageSize: 500,
})
// 不用 useList 自带的轮询：它在有勾选时停下，而这里勾着机器时正要看结果
usePolling(machines.poll, { immediate: false })

const keyword = ref('')
const onlineOnly = ref(false)
const visible = computed(() => {
  const word = keyword.value.trim().toLowerCase()
  return machines.rows.value.filter(
    (row) =>
      (!onlineOnly.value || row.online) &&
      (!word ||
        [row.hostname, row.machine_id, row.player_no, row.player_name, row.seat].some((text) =>
          text?.toLowerCase().includes(word),
        )),
  )
})
const onlineCount = computed(() => machines.rows.value.filter((row) => row.online).length)

function nameOf(row: MachineActionRowOut): string {
  return row.hostname || row.machine_id
}

function ageOf(row: MachineActionRowOut): string {
  if (!row.diagnostics_at) return '—'
  return formatSince((Date.now() - Date.parse(row.diagnostics_at)) / 1000)
}

function actionText(action: LastAction): string {
  return action.kind === 'open_player' ? '打开考生页' : `启动「${action.app_name ?? ''}」`
}

// ---- 发起 ----
const sending = ref(false)

/** 发出去了返回 true；教师在确认框里点了取消、或服务端拒绝，返回 false。 */
async function send(kind: Kind, ids: number[], appId?: string, duringContest = false): Promise<boolean> {
  if (sending.value || !ids.length) return false
  sending.value = true
  try {
    const ack = await machineApi.act({
      kind,
      agent_ids: ids,
      app_id: appId ?? null,
      during_contest: duringContest,
    })
    ElMessage.success(ack.detail ?? '已通知')
    void machines.poll()
    return true
  } catch (err) {
    if (!(err instanceof ApiError && err.code === 'machine_in_contest') || duringContest) {
      ElMessage.error(describeError(err))
      return false
    }
    try {
      await ElMessageBox.confirm(`${err.message}。`, '比赛进行中，仍要打开？', {
        type: 'warning',
        confirmButtonText: '仍要打开',
        cancelButtonText: '取消',
      })
    } catch {
      return false
    }
  } finally {
    sending.value = false
  }
  return send(kind, ids, appId, true)
}

// ---- 启动程序 ----
const launchOpen = ref(false)
const targets = ref<number[]>([])
const apps = ref<MachineAppOut[]>([])
const appsLoading = ref(false)
const appId = ref('')

/** 所选机器里至少有一台装了的程序，装得多的在前。 */
const choices = computed(() => {
  const wanted = new Set(targets.value)
  return apps.value
    .map((app) => ({ ...app, count: (app.agent_ids ?? []).filter((id) => wanted.has(id)).length }))
    .filter((app) => app.count > 0)
    .sort((a, b) => b.count - a.count)
})
const chosen = computed(() => choices.value.find((app) => app.id === appId.value) ?? null)

async function openLaunch(ids: number[]): Promise<void> {
  targets.value = ids
  appId.value = ''
  launchOpen.value = true
  appsLoading.value = true
  try {
    apps.value = (await machineApi.apps()).items
  } catch (err) {
    ElMessage.error(describeError(err))
  } finally {
    appsLoading.value = false
  }
}

async function launch(): Promise<void> {
  if (await send('launch_app', targets.value, appId.value)) launchOpen.value = false
}

// ---- 调试信息 ----
const diagOpen = ref(false)
const diagRow = ref<MachineActionRowOut | null>(null)

function openDiagnostics(row: MachineActionRowOut): void {
  diagRow.value = row
  diagOpen.value = true
}
</script>

<template>
  <PageShell title="远程操作" :error="machines.error.value" retryable @retry="machines.reload">
    <template #toolbar>
      <el-button :loading="machines.loading.value" @click="machines.reload">
        <el-icon><Refresh /></el-icon>刷新
      </el-button>
    </template>

    <SectionCard
      title="考试机"
      :meta="`在线 ${onlineCount} / ${machines.total.value} 台`"
      flush
    >
      <template #extra>
        <el-checkbox v-model="onlineOnly">只看在线</el-checkbox>
        <el-input v-model="keyword" placeholder="座位 / 考号 / 姓名 / 机器" clearable style="width: 220px">
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
        <span class="muted">已选 {{ machines.selectedKeys.value.length }} 台</span>
        <el-button
          type="primary"
          :disabled="!machines.hasSelection.value || sending"
          @click="send('open_player', machines.selected.value.map((row) => row.agent_id))"
        >
          打开考生页
        </el-button>
        <el-button
          :disabled="!machines.hasSelection.value || sending"
          @click="openLaunch(machines.selected.value.map((row) => row.agent_id))"
        >
          启动程序
        </el-button>
        <el-button
          :disabled="!machines.hasSelection.value || sending"
          @click="send('diagnostics', machines.selected.value.map((row) => row.agent_id))"
        >
          取调试信息
        </el-button>
      </template>

      <DataTable
        :rows="visible"
        :row-key="(row: MachineActionRowOut) => row.agent_id"
        :loading="machines.loading.value"
        :total="machines.total.value"
        :page="machines.page.value"
        :page-size="machines.pageSize.value"
        selectable
        :filtered="onlineOnly || !!keyword.trim()"
        empty-text="没有考试机"
        empty-filtered-text="无匹配的考试机"
        @update:page="machines.setPage"
        @update:page-size="machines.setPageSize"
        @selection-change="machines.onSelectionChange"
      >
        <template #columns>
          <el-table-column label="座位" width="80">
            <template #default="{ row }">{{ row.seat || '—' }}</template>
          </el-table-column>
          <el-table-column label="机器" min-width="130">
            <template #default="{ row }">
              <span class="mono">{{ nameOf(row) }}</span>
              <div class="cell-sub">Agent {{ row.agent_version || '—' }}</div>
            </template>
          </el-table-column>
          <el-table-column label="选手" min-width="100">
            <template #default="{ row }">
              <template v-if="row.player_no">
                {{ row.player_name || '—' }}
                <div class="cell-sub mono">{{ row.player_no }}</div>
              </template>
              <span v-else class="muted">未配对</span>
            </template>
          </el-table-column>
          <el-table-column label="状态" min-width="150">
            <template #default="{ row }">
              <el-tag :type="row.online ? 'success' : 'info'" size="small">
                {{ row.online ? '在线' : '离线' }}
              </el-tag>
              <div v-if="row.running_contest" class="cell-sub">正在比赛：{{ row.running_contest }}</div>
            </template>
          </el-table-column>
          <el-table-column label="最近一次操作" min-width="240">
            <template #default="{ row }">
              <template v-if="row.last_action">
                <el-tag :type="STATES[(row.last_action as LastAction).state].type" size="small">
                  {{ STATES[(row.last_action as LastAction).state].label }}
                </el-tag>
                {{ actionText(row.last_action) }}
                <div class="cell-sub">
                  {{ formatTime(row.last_action.created_at) }}
                  <template v-if="row.last_action.detail && row.last_action.detail !== row.last_action.app_name"> · {{ row.last_action.detail }}</template>
                </div>
              </template>
              <span v-else class="muted">—</span>
            </template>
          </el-table-column>
          <el-table-column label="调试信息" width="110">
            <template #default="{ row }">
              <span v-if="row.diagnostics_pending">等待机器</span>
              <template v-else>{{ ageOf(row) }}</template>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="220" fixed="right">
            <template #default="{ row }">
              <el-button link type="primary" size="small" @click="send('open_player', [row.agent_id])">
                打开考生页
              </el-button>
              <el-button link type="primary" size="small" @click="openLaunch([row.agent_id])">
                启动程序
              </el-button>
              <el-button link type="primary" size="small" @click="openDiagnostics(row)">
                调试信息
              </el-button>
            </template>
          </el-table-column>
        </template>
      </DataTable>
    </SectionCard>

    <FormDialog
      v-model="launchOpen"
      title="启动程序"
      confirm-text="启动"
      :submitting="sending"
      :disabled="!chosen"
      @submit="launch"
    >
      <el-form v-if="appsLoading || choices.length" label-width="72px" @submit.prevent>
        <el-form-item label="程序">
          <el-select
            v-model="appId"
            filterable
            :loading="appsLoading"
            placeholder="选择程序"
            style="width: 100%"
          >
            <el-option v-for="app in choices" :key="app.id" :label="app.name" :value="app.id">
              <span>{{ app.name }}</span>
              <span class="app-count">{{ app.count }} / {{ targets.length }} 台</span>
            </el-option>
          </el-select>
        </el-form-item>
        <el-form-item v-if="chosen" label="机器">
          {{ chosen.count }} 台
          <template v-if="chosen.count < targets.length">
            （{{ targets.length - chosen.count }} 台没有，跳过）
          </template>
        </el-form-item>
      </el-form>
      <el-empty v-else description="所选机器还没有报上程序清单" :image-size="64">
        <el-button type="primary" :loading="sending" @click="send('diagnostics', targets)">
          取调试信息
        </el-button>
      </el-empty>
    </FormDialog>

    <DiagnosticsDialog
      v-model="diagOpen"
      :agent-id="diagRow?.agent_id ?? 0"
      :label="diagRow ? nameOf(diagRow) : ''"
    />
  </PageShell>
</template>

<style scoped>
.app-count {
  float: right;
  margin-left: 16px;
  color: var(--sj-text-3);
  font-size: 12px;
}
</style>
