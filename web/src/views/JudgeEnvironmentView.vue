<script setup lang="ts">
/**
 * 环境管理（§12.22）：每台评测机上 g++、Python 3、JDK、Kotlin 的现状与版本；勾选后安装，
 * 由这里装的可以更新、卸载；重新检测 = 重启评测机。系统里原有的只显示。
 */
import { computed, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'

import { judgingApi } from '@/api'
import type { JudgeComponentState, JudgeEnvironmentIn, JudgeWorkerOut } from '@/api/types'
import JudgeTabs from '@/components/JudgeTabs.vue'
import PageShell from '@/components/PageShell.vue'
import SectionCard from '@/components/SectionCard.vue'
import { usePolling } from '@/composables/usePolling'

type Component = JudgeEnvironmentIn['components'][number]
type Action = JudgeEnvironmentIn['action']

const COMPONENTS: { name: Component; label: string; language: string; judges: string }[] = [
  { name: 'gxx', label: 'g++', language: '', judges: 'C / C++' },
  { name: 'python', label: 'Python 3', language: 'python', judges: 'Python' },
  { name: 'java', label: 'JDK', language: 'java', judges: 'Java 与 Kotlin' },
  { name: 'kotlin', label: 'Kotlin', language: 'kotlin', judges: 'Kotlin' },
]
const LABEL = Object.fromEntries(COMPONENTS.map((c) => [c.name, c.label])) as Record<Component, string>
const ACTION_LABEL: Record<Action, string> = { install: '安装', update: '更新', remove: '卸载' }

const workers = ref<JudgeWorkerOut[]>([])
const error = ref<string | null>(null)
const loading = ref(false)

async function load(): Promise<void> {
  workers.value = (await judgingApi.workers()).items
  error.value = null
}

async function reload(): Promise<void> {
  loading.value = true
  try {
    await load()
  } catch (err) {
    error.value = (err as Error).message
  } finally {
    loading.value = false
  }
}

usePolling(
  async () => {
    try {
      await load()
    } catch (err) {
      if (!workers.value.length) error.value = (err as Error).message
    }
  },
  { interval: 3000 },
)

function stateOf(row: JudgeWorkerOut, name: Component): JudgeComponentState | undefined {
  return row.environment?.components?.[name]
}

function busy(row: JudgeWorkerOut): boolean {
  return row.desired !== 'run' || row.environment?.setup === 'running'
}

function manageable(row: JudgeWorkerOut): boolean {
  return row.online && row.setup_control && !busy(row)
}

/** 装了却没通过启动自检。g++ 不自检。 */
function broken(row: JudgeWorkerOut, component: (typeof COMPONENTS)[number]): boolean {
  return Boolean(component.language) && row.online && !row.languages?.includes(component.language)
}

function status(row: JudgeWorkerOut): { label: string; type: 'success' | 'warning' | 'danger' | 'info'; note: string } {
  if (!row.online) return { label: '离线', type: 'info', note: '' }
  if (!row.environment) return { label: '版本太旧', type: 'info', note: '重跑一次安装命令' }
  if (row.environment.setup === 'running') return { label: '进行中', type: 'warning', note: row.environment.message ?? '' }
  if (row.desired === 'setup') return { label: '等待开始', type: 'warning', note: '' }
  if (row.desired === 'restart') return { label: '检测中', type: 'warning', note: '' }
  if (row.environment.setup === 'failed') return { label: '失败', type: 'danger', note: row.environment.message ?? '' }
  if (!row.setup_control) return { label: '只能查看', type: 'info', note: row.local ? '服务端不是 root' : '重跑一次安装命令' }
  if (!stateOf(row, 'gxx')) return { label: '缺 g++', type: 'warning', note: '不领任务' }
  return { label: '就绪', type: 'success', note: '' }
}

// ---- 勾选安装 ----

const picked = ref(new Set<string>())
const key = (row: JudgeWorkerOut, name: Component) => `${row.id}:${name}`

function toggle(row: JudgeWorkerOut, name: Component, on: boolean): void {
  const next = new Set(picked.value)
  if (on) next.add(key(row, name))
  else next.delete(key(row, name))
  // Kotlin 要用 JDK：一起勾上；去掉 JDK 时 Kotlin 也去掉
  if (name === 'kotlin' && on && !stateOf(row, 'java')) next.add(key(row, 'java'))
  if (name === 'java' && !on) next.delete(key(row, 'kotlin'))
  picked.value = next
}

/** 已装上的、暂时不能操作的不算。 */
const plan = computed(() =>
  workers.value
    .filter(manageable)
    .map((row) => ({
      row,
      components: COMPONENTS.map((c) => c.name).filter((n) => picked.value.has(key(row, n)) && !stateOf(row, n)),
    }))
    .filter((item) => item.components.length),
)
const planned = computed(() => plan.value.reduce((sum, item) => sum + item.components.length, 0))

const submitting = ref(false)

async function send(jobs: { row: JudgeWorkerOut; components: Component[] }[], action: Action): Promise<void> {
  submitting.value = true
  const results = await Promise.allSettled(
    jobs.map(({ row, components }) => judgingApi.manageEnvironment(row.id, { action, components })),
  )
  const failed: string[] = []
  const next = new Set(picked.value)
  results.forEach((result, index) => {
    const { row, components } = jobs[index]!
    if (result.status === 'rejected') failed.push(`${row.name}：${(result.reason as Error).message}`)
    else components.forEach((name) => next.delete(key(row, name)))
  })
  picked.value = next
  submitting.value = false
  if (failed.length) ElMessage.error(failed.join('；'))
  else ElMessage.success(`已下令${ACTION_LABEL[action]}`)
  await reload()
}

async function installPicked(): Promise<void> {
  const jobs = plan.value
  try {
    await ElMessageBox.confirm(
      jobs.map(({ row, components }) => `${row.name}：${components.map((n) => LABEL[n]).join('、')}`).join('；') +
        '。评完手上的任务后开始，期间不领任务。',
      `安装 ${planned.value} 项？`,
      { type: 'info', confirmButtonText: '安装', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  await send(jobs, 'install')
}

async function manage(row: JudgeWorkerOut, component: (typeof COMPONENTS)[number], action: Action): Promise<void> {
  const effect =
    action === 'remove'
      ? `评完手上的任务后卸载，之后这台评测机不能评 ${component.judges}。`
      : '评完手上的任务后开始，期间不领任务。'
  try {
    await ElMessageBox.confirm(effect, `${ACTION_LABEL[action]} ${row.name} 的 ${component.label}？`, {
      type: action === 'remove' ? 'warning' : 'info',
      confirmButtonText: ACTION_LABEL[action],
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  await send([{ row, components: [component.name] }], action)
}

async function recheck(row: JudgeWorkerOut): Promise<void> {
  try {
    await judgingApi.restartWorker(row.id)
    ElMessage.success('评完手上的任务后重启检测')
    await load()
  } catch (err) {
    ElMessage.error((err as Error).message)
  }
}
</script>

<template>
  <PageShell title="评测" :error="error" retryable @retry="reload">
    <template #sub><JudgeTabs /></template>
    <template #toolbar>
      <el-button :loading="loading" @click="reload">
        <el-icon><Refresh /></el-icon>刷新
      </el-button>
      <el-button type="primary" :disabled="!planned" :loading="submitting" @click="installPicked">
        <el-icon><Download /></el-icon>安装选中{{ planned ? ` ${planned} 项` : '' }}
      </el-button>
    </template>

    <SectionCard title="环境管理" :meta="`${workers.length} 台评测机`" flush>
      <el-table :data="workers" row-key="id">
        <el-table-column label="评测机" min-width="150">
          <template #default="{ row }">
            <div class="name">{{ row.name }}</div>
            <div class="sub">{{ row.hostname || '—' }}{{ row.platform ? ` · ${row.platform}` : '' }}</div>
          </template>
        </el-table-column>
        <el-table-column label="状态" min-width="190">
          <template #default="{ row }">
            <el-tag size="small" :type="status(row).type" effect="light">{{ status(row).label }}</el-tag>
            <div v-if="status(row).note" class="sub note">{{ status(row).note }}</div>
          </template>
        </el-table-column>
        <el-table-column v-for="component in COMPONENTS" :key="component.name" :label="component.label" min-width="140">
          <template #default="{ row }">
            <span v-if="!row.environment" class="muted">—</span>
            <template v-else-if="stateOf(row, component.name)">
              <div class="version">
                {{ stateOf(row, component.name)?.version || '已装' }}
                <el-tag v-if="!stateOf(row, component.name)?.managed" size="small" type="info" effect="plain">系统</el-tag>
                <el-tag v-if="broken(row, component)" size="small" type="danger" effect="plain">自检未通过</el-tag>
              </div>
              <div v-if="stateOf(row, component.name)?.managed" class="actions">
                <el-button
                  v-if="stateOf(row, component.name)?.updatable"
                  link
                  type="primary"
                  size="small"
                  :disabled="!manageable(row)"
                  @click="manage(row, component, 'update')"
                >
                  更新
                </el-button>
                <el-button
                  v-if="component.name !== 'python'"
                  link
                  type="danger"
                  size="small"
                  :disabled="!manageable(row)"
                  @click="manage(row, component, 'remove')"
                >
                  卸载
                </el-button>
              </div>
            </template>
            <el-checkbox
              v-else
              :model-value="picked.has(key(row, component.name))"
              :disabled="!manageable(row)"
              :aria-label="`${row.name} 安装 ${component.label}`"
              @change="(on: string | number | boolean) => toggle(row, component.name, Boolean(on))"
            >
              未装
            </el-checkbox>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="100" fixed="right">
          <template #default="{ row }">
            <el-button
              link
              type="primary"
              size="small"
              :disabled="!row.online || !row.remote_control || busy(row)"
              @click="recheck(row)"
            >
              重新检测
            </el-button>
          </template>
        </el-table-column>
        <template #empty>
          <div class="empty">
            无评测机
            <router-link :to="{ name: 'judge' }">去添加</router-link>
          </div>
        </template>
      </el-table>
    </SectionCard>
  </PageShell>
</template>

<style scoped>
.name {
  font-weight: 500;
}
.sub {
  margin-top: 2px;
  font-size: 12px;
  color: var(--sj-text-3);
}
.note {
  overflow-wrap: anywhere;
}
.version {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-variant-numeric: tabular-nums;
}
.actions {
  margin-top: 2px;
}
.muted {
  color: var(--sj-text-3);
}
.empty {
  padding: 16px 0;
}
</style>
