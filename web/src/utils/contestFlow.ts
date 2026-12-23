/**
 * 一场考试从登记题目到清理机器的八步，工作台顶上那一排。
 *
 * 只做一件事：把几个接口的数字换成「每一步到哪了、点进去去哪」。
 * 不发请求也不碰界面，数据由工作台取好传进来；还没取到的一律当作未知，不猜。
 */
import type { RouteLocationRaw } from 'vue-router'

import type {
  BuiltinJudgeProgressOut,
  CleanupOut,
  ContestOut,
  PreflightOut,
  ScorePublicationOut,
} from '@/api/types'
import { formatTime } from '@/utils/format'

export type FlowPhase = 'before' | 'during' | 'after'

export interface FlowInput {
  contest: ContestOut
  now: number
  preflight: PreflightOut | null
  /** 全库待配对的机器数 */
  pending: number | null
  deploys: number | null
  cells: { total: number; submitted: number; scored: number; unparsed: number } | null
  judge: BuiltinJudgeProgressOut | null
  publication: ScorePublicationOut | null
  cleanup: CleanupOut | null
}

export interface FlowStep {
  key: string
  label: string
  icon: string
  value: string
  sub: string
  /** todo 还没做；warn 有问题要处理；done 好了 */
  state: 'todo' | 'warn' | 'done'
  /** 现在该做的那一步 */
  current: boolean
  progress: number | null
  to: RouteLocationRaw
}

type Draft = Omit<FlowStep, 'current' | 'progress'> & { progress?: number | null }

export function flowPhase(contest: ContestOut, now: number): FlowPhase {
  if (contest.status === 'closed' || contest.status === 'archived') return 'after'
  const end = contest.last_ends_at ?? contest.ends_at
  if (end && now >= new Date(end).getTime()) return 'after'
  if (contest.status === 'draft') return 'before'
  if (contest.starts_at && now < new Date(contest.starts_at).getTime()) return 'before'
  return 'during'
}

function ratio(part: number, whole: number): number | null {
  return whole ? Math.round((part / whole) * 100) : null
}

function problemStep({ preflight }: FlowInput): Draft {
  const count = preflight?.problem_count
  const missing = preflight?.problems ?? []
  const stds = preflight?.stds ?? []
  const [first] = [...missing, ...stds]
  return {
    key: 'problems',
    label: '题目',
    icon: 'Files',
    value: count === undefined ? '—' : `${count} 题`,
    sub: !preflight
      ? ''
      : !count
        ? '未登记'
        : missing.length
          ? `${missing.length} 题缺数据包`
          : stds.length
            ? `${stds.length} 题标程未通过`
            : '已登记',
    state: !count ? 'todo' : first ? 'warn' : 'done',
    to: first
      ? { name: 'judge', query: { do: 'problem', problem: first.ident } }
      : { name: 'contests', query: { do: 'problems' } },
  }
}

function playerStep({ contest }: FlowInput): Draft {
  const count = contest.player_count
  return {
    key: 'players',
    label: '选手',
    icon: 'User',
    value: `${count} 人`,
    sub: count ? contest.default_roster_name || '已添加' : '未添加',
    state: count ? 'done' : 'todo',
    to: { name: 'overview' },
  }
}

function machineStep({ preflight, pending }: FlowInput, phase: FlowPhase): Draft {
  const lonely = preflight?.players_without_machine?.length ?? 0
  const troubled = preflight?.machines?.length ?? 0
  const online = preflight ? preflight.machine_count - preflight.offline_count : 0
  const step = {
    key: 'machines',
    label: '机器',
    icon: 'Monitor',
    value: preflight ? `${online} / ${preflight.player_count}` : '—',
    to: { name: 'preflight' },
  }
  if (!preflight) return { ...step, sub: '', state: 'todo' }
  if (phase === 'after') {
    return { ...step, sub: '在线', state: preflight.machine_count ? 'done' : 'todo' }
  }
  if (!preflight.machine_count) {
    return {
      ...step,
      sub: pending ? `${pending} 台待配对` : '未配对',
      state: 'todo',
      to: { name: 'machines' },
    }
  }
  if (lonely) return { ...step, sub: `${lonely} 人没有机器`, state: 'warn' }
  if (troubled) return { ...step, sub: `${troubled} 台有问题`, state: 'warn' }
  return { ...step, sub: '全部在线', state: 'done' }
}

function deployStep({ deploys }: FlowInput): Draft {
  return {
    key: 'deploys',
    label: '下发',
    icon: 'UploadFilled',
    value: deploys === null ? '—' : `${deploys} 次`,
    sub: deploys ? '题面与公告' : '未下发',
    state: deploys ? 'done' : 'todo',
    to: { name: 'deploys' },
  }
}

function examStep({ contest, cells }: FlowInput, phase: FlowPhase): Draft {
  const step = { key: 'exam', label: '考试', icon: 'Timer', to: { name: 'overview' } }
  if (phase === 'before') {
    return {
      ...step,
      value: contest.status === 'draft' ? '筹备中' : '未开考',
      sub: contest.starts_at ? `${formatTime(contest.starts_at).slice(5, 16)} 开考` : '未定时间',
      state: 'todo',
    }
  }
  return {
    ...step,
    value: phase === 'after' ? '已结束' : contest.status === 'frozen' ? '已封榜' : '进行中',
    sub: cells ? `已交 ${cells.submitted} / ${cells.total}` : '',
    state: phase === 'after' ? 'done' : 'todo',
    progress: cells ? ratio(cells.submitted, cells.total) : null,
  }
}

function judgeStep({ cells, judge }: FlowInput): Draft {
  const waiting = (judge?.queued ?? 0) + (judge?.running ?? 0)
  const failed = judge?.failed ?? 0
  const unparsed = cells?.unparsed ?? 0
  const complete = !!cells && cells.submitted > 0 && cells.scored >= cells.submitted
  return {
    key: 'judge',
    label: '评测',
    icon: 'Cpu',
    value: cells ? `${cells.scored} / ${cells.submitted}` : '—',
    sub: failed
      ? `${failed} 个任务失败`
      : unparsed
        ? `${unparsed} 格未解析`
        : waiting
          ? `评测中，剩 ${waiting} 个`
          : '已出 / 已交',
    state: failed || unparsed ? 'warn' : complete && !waiting ? 'done' : 'todo',
    progress: cells ? ratio(cells.scored, cells.submitted) : null,
    // 外部评测器的结果读不懂，要在成绩页看原因、补录
    to: { name: !failed && unparsed ? 'scores' : 'judge' },
  }
}

function publishStep({ publication }: FlowInput, phase: FlowPhase): Draft {
  const at = publication?.published_at
  let waiting = '结束后可公布'
  // 提前结束的场次，要等原定的结束时间过了才能公布
  if (phase === 'after' && publication) waiting = publication.over ? '考生不可见' : '到点后可公布'
  return {
    key: 'publish',
    label: '成绩',
    icon: 'Trophy',
    value: at ? '已公布' : '未公布',
    sub: at ? formatTime(at).slice(5, 16) : waiting,
    state: at ? 'done' : 'todo',
    to: phase === 'after' ? { name: 'scores', query: { do: 'publish' } } : { name: 'scores' },
  }
}

function cleanupStep({ cleanup }: FlowInput, phase: FlowPhase): Draft {
  const machines = cleanup?.machines ?? []
  const count = (state: string) => machines.filter((row) => row.state === state).length
  const [done, blocked, failed] = [count('done'), count('blocked'), count('failed')]
  return {
    key: 'cleanup',
    label: '清理',
    icon: 'Brush',
    value: phase === 'after' && cleanup ? `${done} / ${machines.length}` : '—',
    sub:
      phase !== 'after'
        ? '结束后可清理'
        : blocked
          ? `${blocked} 台有文件没回收`
          : failed
            ? `${failed} 台失败`
            : machines.length
              ? '台已清理'
              : '没有用过机器',
    state: blocked || failed ? 'warn' : machines.length && done === machines.length ? 'done' : 'todo',
    to: { name: 'cleanup' },
  }
}

export function contestFlow(input: FlowInput): FlowStep[] {
  const phase = flowPhase(input.contest, input.now)
  const drafts: Draft[] = [
    problemStep(input),
    playerStep(input),
    machineStep(input, phase),
    deployStep(input),
    examStep(input, phase),
    judgeStep(input),
    publishStep(input, phase),
    cleanupStep(input, phase),
  ]
  const open = (key: string) => drafts.some((step) => step.key === key && step.state !== 'done')
  // 下发、公布、清理都是可选的，不拿它们当「现在该做的」
  let current: string | undefined = 'exam'
  if (phase === 'before') current = ['problems', 'players', 'machines'].find(open) ?? 'exam'
  if (phase === 'after') current = input.cells?.submitted && open('judge') ? 'judge' : undefined
  return drafts.map((step) => ({
    ...step,
    progress: step.progress ?? null,
    current: step.key === current,
  }))
}
