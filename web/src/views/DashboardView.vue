<script setup lang="ts">
/** 工作台：考试流程走到哪一步、快捷操作、召集状态、最近事件。 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessageBox } from 'element-plus'

import { contestApi, deployApi, eventApi, judgingApi, machineApi, scoreApi } from '@/api'
import type {
  AnnounceStatusOut,
  BuiltinJudgeProgressOut,
  CleanupOut,
  EventOut,
  PreflightOut,
  ScoreMatrixOut,
  ScorePublicationOut,
} from '@/api/types'
import ContestFlow from '@/components/ContestFlow.vue'
import ContestSettingsDialog from '@/components/ContestSettingsDialog.vue'
import PageShell from '@/components/PageShell.vue'
import SectionCard from '@/components/SectionCard.vue'
import { useMutation } from '@/composables/useMutation'
import { usePolling } from '@/composables/usePolling'
import { useQuickActions } from '@/composables/useQuickActions'
import { useContestStore } from '@/stores/contest'
import { contestFlow, flowPhase } from '@/utils/contestFlow'
import {
  contestStatusLabel,
  contestStatusType,
  eventCategoryLabel,
  formatSince,
  formatTime,
} from '@/utils/format'

const router = useRouter()
const contest = useContestStore()
const { actions } = useQuickActions()

const pending = ref<number | null>(null)
const matrix = ref<ScoreMatrixOut | null>(null)
const judge = ref<BuiltinJudgeProgressOut | null>(null)
const preflight = ref<PreflightOut | null>(null)
const deploys = ref<number | null>(null)
const publication = ref<ScorePublicationOut | null>(null)
const cleanup = ref<CleanupOut | null>(null)
const events = ref<EventOut[]>([])
const announce = ref<AnnounceStatusOut | null>(null)
const error = ref<string | null>(null)
const now = ref(Date.now())

/** 切换场次时先清空：上一场的数字不能顶着新场次的名字留在页面上。 */
function clearContestData(): void {
  matrix.value = null
  judge.value = null
  preflight.value = null
  deploys.value = null
  publication.value = null
  cleanup.value = null
  events.value = []
}

async function load(): Promise<void> {
  const contestId = contest.currentId
  /** 回来得晚、场次已经换掉的结果丢弃。 */
  const keep =
    <T,>(apply: (value: T) => void) =>
    (value: T): void => {
      if (contest.currentId === contestId) apply(value)
    }
  const tasks: Promise<unknown>[] = [
    machineApi.pending({ limit: 1 }).then((page) => (pending.value = page.total)),
    machineApi.announceStatus().then((status) => (announce.value = status)),
  ]
  if (contestId) {
    tasks.push(
      // 场次到点会自动结束，人数也会变：不重取的话这里一直显示「进行中」
      contest.load(),
      scoreApi.matrix(contestId).then(keep((value) => (matrix.value = value))),
      judgingApi.progress(contestId).then(keep((value) => (judge.value = value))),
      contestApi.preflight(contestId).then(keep((value) => (preflight.value = value))),
      deployApi.list(contestId, { limit: 1 }).then(keep((page) => (deploys.value = page.total))),
      eventApi.list(contestId, { limit: 8 }).then(keep((page) => (events.value = page.items))),
    )
    if (phase.value === 'after') {
      tasks.push(
        scoreApi.publication(contestId).then(keep((value) => (publication.value = value))),
        contestApi.cleanup(contestId).then(keep((value) => (cleanup.value = value))),
      )
    }
  }
  const results = await Promise.allSettled(tasks)
  const failed = results.find((item) => item.status === 'rejected') as PromiseRejectedResult | undefined
  error.value = failed ? (failed.reason as Error).message : null
}

const phase = computed(() => (contest.current ? flowPhase(contest.current, now.value) : null))

watch(
  () => contest.currentId,
  () => {
    clearContestData()
    void load()
  },
)
// 刚结束：公布与清理两步要立刻有数据，不等下一轮
watch(phase, (value) => {
  if (value === 'after') void load()
})
const polling = usePolling(load, { interval: 10000 })

const ticker = window.setInterval(() => (now.value = Date.now()), 1000)
onBeforeUnmount(() => window.clearInterval(ticker))

// ---- 派生数字 ----

const cells = computed(() => {
  const rows = matrix.value?.rows ?? []
  const declared = new Set((matrix.value?.columns ?? []).filter((c) => c.declared).map((c) => c.ident))
  let total = 0
  let submitted = 0
  let scored = 0
  for (const row of rows) {
    for (const cell of row.cells ?? []) {
      if (!declared.has(cell.problem)) continue
      total += 1
      if (cell.submitted || cell.parse_status !== 'missing') submitted += 1
      if (cell.parse_status === 'ok' || cell.parse_status === 'manual') scored += 1
    }
  }
  return { total, submitted, scored, unparsed: matrix.value?.unparsed ?? 0 }
})

const steps = computed(() =>
  contest.current
    ? contestFlow({
        contest: contest.current,
        now: now.value,
        preflight: preflight.value,
        pending: pending.value,
        deploys: deploys.value,
        cells: matrix.value ? cells.value : null,
        judge: judge.value,
        publication: publication.value,
        cleanup: cleanup.value,
      })
    : [],
)

// ---- 场次时间 ----

const window_ = computed(() => {
  const c = contest.current
  if (!c) return null
  const start = c.starts_at ? new Date(c.starts_at).getTime() : null
  const end = c.ends_at ? new Date(c.ends_at).getTime() : null
  const last = c.last_ends_at ? new Date(c.last_ends_at).getTime() : end
  return { start, end, last }
})

function span(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000))
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
}

const clock = computed(() => {
  const w = window_.value
  if (!w) return null
  // 提前结束的场次，结束时间还没到
  if (phase.value === 'after' && (!w.last || now.value < w.last)) return null
  if (w.start && now.value < w.start) return { label: '距开考', value: span(w.start - now.value) }
  if (w.end && now.value < w.end) return { label: '距结束', value: span(w.end - now.value) }
  if (w.last && now.value < w.last) return { label: '延时选手距结束', value: span(w.last - now.value) }
  if (w.end) return { label: '已结束', value: formatTime(new Date(w.end).toISOString()) }
  return null
})

// ---- 开始 / 结束场次 ----

const settingsOpen = ref(false)

const setStatus = useMutation(
  (status: 'running' | 'closed') => {
    const id = contest.currentId
    if (!id) throw new Error('未选择场次')
    return contestApi.update(id, {
      status,
      clear_default_roster: false,
      clear_player_password: false,
    })
  },
  {
    success: (saved) => `「${saved.name}」${contestStatusLabel(saved.status)}`,
    onDone: () => polling.refresh(),
  },
)

/** 动手前要看一眼的实时数字；没有就不列。 */
function openIssues(): string[] {
  const report = preflight.value
  if (!report) return []
  const lonely = report.players_without_machine?.length ?? 0
  return [
    !report.problem_count && '没有题目',
    !report.player_count && '没有选手',
    report.problems?.length && `${report.problems.length} 题缺数据包`,
    lonely && `${lonely} 名选手没有机器`,
    report.offline_count && `${report.offline_count} 台机器离线`,
  ].filter((line): line is string => Boolean(line))
}

/** 同一份名单的场次同时进行时，机器认不出该进哪一场。 */
function rivals(): string[] {
  const mine = contest.current
  if (!mine?.default_roster_id) return []
  return contest.contests
    .filter(
      (item) =>
        item.id !== mine.id &&
        item.default_roster_id === mine.default_roster_id &&
        (item.status === 'running' || item.status === 'frozen'),
    )
    .map((item) => `「${item.name}」用同一份名单且没有结束，机器要逐台指定场次`)
}

async function askStart(): Promise<void> {
  const starts = contest.current?.starts_at
  const early = starts && new Date(starts).getTime() > Date.now()
  const issues = [...rivals(), ...openIssues()]
  const effect = early
    ? `考试机进入本场，${formatTime(starts).slice(5, 16)} 开始收代码。`
    : '考试机进入本场并开始收代码。'
  try {
    await ElMessageBox.confirm(
      issues.length ? `${effect}待处理：${issues.join('、')}。` : effect,
      '开始场次？',
      {
        type: issues.length ? 'warning' : 'info',
        confirmButtonText: '开始场次',
        cancelButtonText: '取消',
      },
    )
  } catch {
    return
  }
  await setStatus.run('running')
}

async function askFinish(): Promise<void> {
  const lines = ['考试机不再收代码和文件，没传完的代码收不上来。']
  if (clock.value && phase.value === 'during') lines.push(`${clock.value.label} ${clock.value.value}。`)
  const offline = preflight.value?.offline_count
  if (offline) lines.push(`${offline} 台机器离线。`)
  try {
    await ElMessageBox.confirm(lines.join(''), '结束场次？', {
      type: 'warning',
      confirmButtonText: '结束场次',
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  await setStatus.run('closed')
}

async function announceNow(): Promise<void> {
  await actions[0].run()
  await polling.refresh()
}

function since(iso: string): string {
  return formatSince((now.value - new Date(iso).getTime()) / 1000)
}

const ACTION_TONE: Record<string, string> = {
  机器: 'primary',
  考务: 'success',
  代码与评测: 'warning',
}

function eventTone(level: string): string {
  if (level === 'error') return 'danger'
  if (level === 'warning') return 'warning'
  return 'info'
}

function eventDot(level: string): string {
  if (level === 'error') return 'danger'
  if (level === 'warning') return 'warning'
  return 'idle'
}
</script>

<template>
  <PageShell title="工作台" :error="error" retryable @retry="polling.refresh">
    <template #sub>
      <div v-if="contest.current" class="contest-line">
        <span class="contest-name">{{ contest.current.name }}</span>
        <el-tag size="small" :type="contestStatusType(contest.current.status)">
          {{ contestStatusLabel(contest.current.status) }}
        </el-tag>
        <span class="mono muted">{{ contest.current.slug }}</span>
      </div>
    </template>
    <template #toolbar>
      <div v-if="clock" class="clock">
        <span class="clock-label">{{ clock.label }}</span>
        <span class="clock-value">{{ clock.value }}</span>
      </div>
      <template v-if="contest.current">
        <el-button @click="settingsOpen = true">
          <el-icon><Setting /></el-icon>场次设置
        </el-button>
        <el-button
          v-if="contest.current.status === 'draft'"
          type="primary"
          :loading="setStatus.pending.value"
          @click="askStart"
        >
          <el-icon><VideoPlay /></el-icon>开始场次
        </el-button>
        <el-button
          v-else-if="contest.current.status === 'running' || contest.current.status === 'frozen'"
          type="danger"
          plain
          :loading="setStatus.pending.value"
          @click="askFinish"
        >
          <el-icon><SwitchButton /></el-icon>结束场次
        </el-button>
      </template>
    </template>

    <ContestFlow v-if="steps.length" :steps="steps" />

    <div class="grid">
      <SectionCard title="快捷操作">
        <div class="actions">
          <button
            v-for="action in actions"
            :key="action.key"
            type="button"
            class="action"
            :class="ACTION_TONE[action.group]"
            :disabled="action.needsContest && !contest.currentId"
            @click="action.run()"
          >
            <span class="action-icon"><el-icon><component :is="action.icon" /></el-icon></span>
            <span class="action-label">{{ action.label }}</span>
          </button>
        </div>
      </SectionCard>

      <SectionCard title="召集机器">
        <template #extra>
          <el-button size="small" type="primary" plain @click="announceNow">
            立即召集
          </el-button>
        </template>
        <dl v-if="announce" class="kv">
          <dt>周期广播</dt>
          <dd>
            <el-tag size="small" :type="announce.enabled ? 'success' : 'info'">
              {{ announce.enabled ? '已开启' : '已关闭' }}
            </el-tag>
            <span class="muted"> UDP {{ announce.port }}</span>
          </dd>
          <dt>广播地址</dt>
          <dd class="mono">{{ announce.last_url || '—' }}</dd>
          <dt>上次广播</dt>
          <dd>{{ announce.last_sent_at ? since(announce.last_sent_at) : '尚未广播' }}</dd>
          <template v-if="announce.last_error">
            <dt>错误</dt>
            <dd class="error-text">{{ announce.last_error }}</dd>
          </template>
        </dl>
        <div v-else class="muted">—</div>
      </SectionCard>

      <SectionCard title="最近事件" class="span-2" flush>
        <template #extra>
          <el-button link type="primary" @click="router.push({ name: 'events' })">全部事件</el-button>
        </template>
        <TransitionGroup v-if="events.length" tag="ul" name="event" class="events">
          <li v-for="item in events" :key="item.id">
            <span class="status-dot" :class="eventDot(item.level)" />
            <el-tag size="small" :type="eventTone(item.level)" effect="plain">
              {{ eventCategoryLabel(item.category) }}
            </el-tag>
            <span v-if="item.player_no" class="mono">{{ item.player_no }}</span>
            <span class="event-msg">{{ item.message }}</span>
            <span class="event-time">{{ formatTime(item.ts) }}</span>
          </li>
        </TransitionGroup>
        <div v-else class="empty-block">{{ contest.currentId ? '无事件' : '未选场次' }}</div>
      </SectionCard>
    </div>

    <ContestSettingsDialog
      v-model="settingsOpen"
      :contest="contest.current"
      @saved="polling.refresh"
      @changed="polling.refresh"
    />
  </PageShell>
</template>

<style scoped>
.contest-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
}
.contest-name {
  color: var(--sj-text-2);
}
.clock {
  display: flex;
  align-items: baseline;
  gap: 10px;
  padding: 6px 16px;
  border-radius: var(--sj-radius);
  background: var(--sj-surface);
  border: 1px solid var(--sj-border);
  box-shadow: var(--sj-shadow);
}
.clock-label {
  font-size: 13px;
  color: var(--sj-text-3);
}
.clock-value {
  font-family: var(--sj-mono);
  font-size: 22px;
  font-weight: 600;
}

.grid {
  display: grid;
  grid-template-columns: minmax(0, 2fr) minmax(0, 1fr);
  gap: 16px;
}
.grid > :deep(.section-card + .section-card) {
  margin-top: 0;
}
.span-2 {
  grid-column: 1 / -1;
}
@media (max-width: 1100px) {
  .grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

.actions {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
  gap: 10px;
}
.action {
  all: unset;
  box-sizing: border-box;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px;
  border: 1px solid var(--sj-border);
  border-radius: var(--sj-radius-sm);
  cursor: pointer;
  transition:
    border-color var(--sj-fast),
    background-color var(--sj-fast),
    transform var(--sj-normal) var(--sj-ease);
}
.action:hover:not(:disabled) {
  border-color: var(--sj-primary);
  background: var(--sj-primary-soft);
}
.action:active:not(:disabled) {
  transform: scale(0.98);
}
.action:hover:not(:disabled) .action-icon {
  transform: scale(1.08);
}
.action:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.action:focus-visible {
  outline: 2px solid var(--sj-primary);
}
.action-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  border-radius: 9px;
  font-size: 16px;
  flex-shrink: 0;
  transition: transform var(--sj-normal) var(--sj-ease);
}
.primary .action-icon { background: var(--sj-primary-soft); color: var(--sj-primary); }
.success .action-icon { background: var(--sj-success-soft); color: var(--sj-success); }
.warning .action-icon { background: var(--sj-warning-soft); color: var(--sj-warning); }
.action-label {
  font-size: 13.5px;
  font-weight: 500;
}

.kv {
  display: grid;
  grid-template-columns: 80px 1fr;
  gap: 10px 12px;
  margin: 0;
  font-size: 13px;
}
.kv dt {
  color: var(--sj-text-3);
}
.kv dd {
  margin: 0;
  word-break: break-all;
}

.events {
  list-style: none;
  margin: 0;
  padding: 0;
}
.events li {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 20px;
  border-bottom: 1px solid var(--sj-border);
  font-size: 13px;
}
.events li:last-child {
  border-bottom: none;
}
/* 新事件从上方滑入，其余的平滑让位 */
.event-enter-active,
.event-move {
  transition:
    opacity var(--sj-slow) var(--sj-ease),
    transform var(--sj-slow) var(--sj-ease);
}
.event-enter-from {
  opacity: 0;
  transform: translateY(-10px);
}
.event-leave-active {
  display: none;
}
.event-msg {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
@media (max-width: 520px) {
  .actions {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .events li {
    flex-wrap: wrap;
    padding: 10px 14px;
    gap: 6px 10px;
  }
  .event-msg {
    flex-basis: 100%;
    order: 1;
    white-space: normal;
  }
  .event-time {
    margin-left: auto;
  }
}
.event-time {
  color: var(--sj-text-3);
  font-size: 12px;
  white-space: nowrap;
}
</style>
