<script setup lang="ts">
/**
 * 对外访问令牌：列出、签发（明文只显示一次）、吊销。
 *
 * 场次默认选当前场次、权限默认只有导入题目、有效期默认 7 天（只读 30 天）：范围最小的那一档不用改
 * 就是默认值，「全部场次」「不过期」要教师自己选。权限逐项勾，没有「全选」。
 */
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'

import { accessTokenApi } from '@/api'
import type { AccessTokenIssuedOut, AccessTokenOut, AccessTokenPermission } from '@/api/types'
import DataTable from '@/components/DataTable.vue'
import { useList } from '@/composables/useList'
import { useMutation } from '@/composables/useMutation'
import { useContestStore } from '@/stores/contest'
import { formatTime } from '@/utils/format'
import { writeClipboard } from '@/utils/clipboard'

const open = defineModel<boolean>({ required: true })
const contests = useContestStore()

const tokens = useList<AccessTokenOut>({
  immediate: false,
  rowKey: (row) => row.id,
  loader: ({ limit, offset, signal }) => accessTokenApi.list({ limit, offset }, signal),
})

type Mode = 'list' | 'form' | 'issued'
const mode = ref<Mode>('list')
const issued = ref<AccessTokenIssuedOut | null>(null)
const form = reactive({
  name: '',
  permissions: ['import'] as AccessTokenPermission[],
  scope: 'some' as 'some' | 'all',
  contestIds: [] as number[],
  days: 30,
})

interface Permission {
  value: AccessTokenPermission
  label: string
  /** 能碰到什么 */
  covers: string
  /** 不分场次，只能签发给全部场次（服务端 ALL_CONTESTS_ONLY） */
  whole?: boolean
}

const GROUPS: { label: string; kind: 'read' | 'write' | 'danger'; items: Permission[] }[] = [
  {
    label: '只读',
    kind: 'read',
    items: [
      { value: 'read_contests', label: '查看场次准备情况', covers: '题目、下发、考前检查、座位图' },
      { value: 'read_results', label: '读成绩和代码', covers: '成绩表、选手名单、代码原文' },
      { value: 'read_submissions', label: '读评测明细、回收的文件和查重', covers: '测试点、统计、代码打包、相似代码' },
      { value: 'export_problems', label: '导出题面和测试数据', covers: '题目包、数据包、题面附件' },
      { value: 'read_logs', label: '查看日志', covers: '场次日志；全部场次时含全站日志' },
      { value: 'read_rosters', label: '查看名单库', covers: '各份名单与人员', whole: true },
      { value: 'read_machines', label: '查看考试机', covers: '机器、配对、诊断包', whole: true },
      { value: 'read_system', label: '查看系统状态和设置', covers: '评测机、备份、参数、更新', whole: true },
    ],
  },
  {
    label: '写入',
    kind: 'write',
    items: [
      { value: 'import', label: '导入题目', covers: '预览和导入题目包' },
      { value: 'manage_contests', label: '新建和修改场次', covers: '时间、状态、复制、归档' },
      { value: 'manage_problems', label: '管理题目', covers: '登记、删除、评测设置、数据包、标程' },
      { value: 'manage_players', label: '管理名单和选手', covers: '导入、修改、删除、延时' },
      { value: 'manage_files', label: '下发文件', covers: '上传、下发、定时、恢复代码' },
      { value: 'run_judge', label: '运行评测和查重', covers: '排评测、验题、重扫、查重' },
    ],
  },
  {
    label: '高风险',
    kind: 'danger',
    items: [
      { value: 'edit_scores', label: '修改成绩和补交代码', covers: '录入、清空、导入成绩，替换选手代码' },
      { value: 'publish_scores', label: '公布和撤回成绩', covers: '考生立即看到或看不到成绩' },
      { value: 'delete_data', label: '删除场次和代码', covers: '删场次、删代码、清理考试机，不可恢复' },
      { value: 'manage_machines', label: '管理考试机', covers: '配对、作废、远程操作、卸载', whole: true },
      { value: 'manage_judges', label: '管理评测机', covers: '启停、装环境、吊销、卸载', whole: true },
      { value: 'manage_system', label: '修改运行设置和备份', covers: '心跳、云控配置、考生页、备份', whole: true },
    ],
  },
]
const PERMISSIONS = GROUPS.flatMap((group) => group.items.map((item) => ({ ...item, kind: group.kind })))

const DAYS = [
  { value: 1, label: '1 天' },
  { value: 7, label: '7 天' },
  { value: 30, label: '30 天' },
  { value: 180, label: '180 天' },
  { value: 0, label: '不过期' },
]

watch(open, (value) => {
  if (!value) return
  mode.value = 'list'
  issued.value = null
  void tokens.reload()
})

function startIssue(): void {
  form.name = ''
  form.permissions = ['import']
  form.scope = 'some'
  form.contestIds = contests.currentId ? [contests.currentId] : []
  daysPicked.value = false
  form.days = defaultDays.value
  mode.value = 'form'
}

const chosen = computed(() => PERMISSIONS.filter((item) => form.permissions.includes(item.value)))
const risky = computed(() => chosen.value.filter((item) => item.kind === 'danger'))

/** 没动过有效期就跟着权限走：能写的 7 天，只读的 30 天 */
const daysPicked = ref(false)
const defaultDays = computed(() => (chosen.value.every((item) => item.kind === 'read') ? 30 : 7))
watch(defaultDays, (value) => {
  if (!daysPicked.value) form.days = value
})
watch(
  () => form.scope,
  (scope) => {
    if (scope === 'some') form.permissions = chosen.value.filter((item) => !item.whole).map((item) => item.value)
  },
)

const ready = computed(
  () => !!form.name.trim() && form.permissions.length > 0 && (form.scope === 'all' || form.contestIds.length > 0),
)

const issue = useMutation(
  () =>
    accessTokenApi.issue({
      name: form.name.trim(),
      contest_ids: form.scope === 'all' ? null : form.contestIds,
      expires_days: form.days || null,
      permissions: form.permissions,
    }),
  {
    success: '已签发',
    onDone: (result) => {
      issued.value = result
      mode.value = 'issued'
      void tokens.reload()
    },
  },
)

const revoke = useMutation((row: AccessTokenOut) => accessTokenApi.revoke(row.id), {
  success: '已吊销',
  onDone: () => tokens.reload(),
})

async function askRevoke(row: AccessTokenOut): Promise<void> {
  try {
    await ElMessageBox.confirm(`「${row.name}」立即失效，不可恢复。`, '吊销访问令牌？', {
      type: 'warning',
      confirmButtonText: '吊销',
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  await revoke.run(row)
}

async function copy(text: string): Promise<void> {
  try {
    await writeClipboard(text)
    ElMessage.success('已复制')
  } catch {
    ElMessage.warning('复制失败，请手动选中复制')
  }
}

function scopeText(row: AccessTokenOut): string {
  if (!row.contest_ids) return '全部场次'
  if (!row.contest_ids.length) return '场次已删除'
  return row.contest_ids
    .map((id) => contests.contests.find((item) => item.id === id)?.name ?? `#${id}`)
    .join('、')
}

function permissionLabels(row: AccessTokenOut): string[] {
  return PERMISSIONS.filter((item) => row.permissions.includes(item.value)).map((item) => item.label)
}

const STATUS: Record<AccessTokenOut['status'], { label: string; type: 'success' | 'info' | 'warning' }> = {
  active: { label: '有效', type: 'success' },
  expired: { label: '已过期', type: 'warning' },
  revoked: { label: '已吊销', type: 'info' },
}

const title = computed(() => ({ list: '访问令牌', form: '签发访问令牌', issued: `访问令牌 · ${issued.value?.name ?? ''}` })[mode.value])
</script>

<template>
  <el-dialog
    v-model="open"
    :title="title"
    :width="mode === 'list' ? 'min(980px, calc(100vw - 32px))' : 'min(760px, calc(100vw - 32px))'"
    :close-on-click-modal="mode === 'list'"
  >
    <DataTable
      v-if="mode === 'list'"
      :rows="tokens.rows.value"
      :row-key="(row: AccessTokenOut) => row.id"
      :loading="tokens.loading.value"
      :total="tokens.total.value"
      :page="tokens.page.value"
      :page-size="tokens.pageSize.value"
      empty-text="还没有访问令牌"
      @update:page="tokens.setPage"
      @update:page-size="tokens.setPageSize"
    >
      <template #columns>
        <el-table-column label="名称" min-width="140">
          <template #default="{ row }">
            <div>{{ row.name }}</div>
            <div class="sub">{{ row.created_by }} · {{ formatTime(row.created_at) }}</div>
          </template>
        </el-table-column>
        <el-table-column label="场次" min-width="150">
          <template #default="{ row }">{{ scopeText(row) }}</template>
        </el-table-column>
        <el-table-column label="权限" min-width="120">
          <template #default="{ row }">
            <el-tooltip v-if="permissionLabels(row).length > 2" placement="top">
              <template #content>
                <div v-for="label in permissionLabels(row)" :key="label">{{ label }}</div>
              </template>
              <span tabindex="0">{{ permissionLabels(row)[0] }}等 {{ permissionLabels(row).length }} 项</span>
            </el-tooltip>
            <template v-else>{{ permissionLabels(row).join('、') }}</template>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag :type="STATUS[row.status as AccessTokenOut['status']].type" effect="plain">
              {{ STATUS[row.status as AccessTokenOut['status']].label }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="到期" width="170">
          <template #default="{ row }">{{ row.expires_at ? formatTime(row.expires_at) : '不过期' }}</template>
        </el-table-column>
        <el-table-column label="最近使用" width="180">
          <template #default="{ row }">
            <template v-if="row.last_used_at">
              <div>{{ formatTime(row.last_used_at) }}</div>
              <div class="sub">{{ row.last_used_ip }} · 共 {{ row.use_count }} 次</div>
            </template>
            <span v-else class="sub">未使用</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="80" fixed="right">
          <template #default="{ row }">
            <el-button link type="danger" size="small" :disabled="row.status === 'revoked'" @click="askRevoke(row)">
              吊销
            </el-button>
          </template>
        </el-table-column>
      </template>
    </DataTable>

    <el-form v-else-if="mode === 'form'" label-position="top" @submit.prevent="ready && issue.run(undefined)">
      <el-form-item label="名称">
        <el-input v-model="form.name" maxlength="64" placeholder="如：张老师的工作台" autofocus />
      </el-form-item>
      <el-form-item label="场次">
        <el-radio-group v-model="form.scope">
          <el-radio value="some">指定场次</el-radio>
          <el-radio value="all">全部场次</el-radio>
        </el-radio-group>
        <el-select
          v-if="form.scope === 'some'"
          v-model="form.contestIds"
          multiple
          filterable
          placeholder="选择场次"
          class="contests"
        >
          <el-option v-for="item in contests.active" :key="item.id" :label="item.name" :value="item.id" />
        </el-select>
      </el-form-item>
      <el-form-item label="权限">
        <el-checkbox-group v-model="form.permissions" class="permissions">
          <fieldset v-for="group in GROUPS" :key="group.kind" :class="['group', group.kind]">
            <legend>{{ group.label }}</legend>
            <el-checkbox
              v-for="item in group.items"
              :key="item.value"
              :value="item.value"
              :disabled="item.whole && form.scope === 'some'"
            >
              <span class="name">{{ item.label }}</span>
              <span class="covers">{{ item.covers }}{{ item.whole ? ' · 仅全部场次' : '' }}</span>
            </el-checkbox>
          </fieldset>
        </el-checkbox-group>
        <el-alert
          v-if="risky.length"
          type="error"
          :closable="false"
          show-icon
          class="risk"
          :title="`令牌泄露时，拿到的人可以：${risky.map((item) => item.label).join('、')}`"
        />
      </el-form-item>
      <el-form-item label="有效期">
        <el-radio-group v-model="form.days" @change="daysPicked = true">
          <el-radio-button v-for="item in DAYS" :key="item.value" :value="item.value">{{ item.label }}</el-radio-button>
        </el-radio-group>
      </el-form-item>
    </el-form>

    <template v-else-if="issued">
      <el-alert type="warning" :closable="false" show-icon title="令牌仅显示这一次，关闭后无法再查看" />
      <pre class="token">{{ issued.token }}</pre>
    </template>

    <template #footer>
      <template v-if="mode === 'list'">
        <el-button @click="open = false">关闭</el-button>
        <el-button type="primary" @click="startIssue">
          <el-icon><Plus /></el-icon>签发
        </el-button>
      </template>
      <template v-else-if="mode === 'form'">
        <el-button @click="mode = 'list'">返回</el-button>
        <el-button type="primary" :disabled="!ready" :loading="issue.pending.value" @click="issue.run(undefined)">
          签发
        </el-button>
      </template>
      <template v-else>
        <el-button @click="mode = 'list'">完成</el-button>
        <el-button type="primary" @click="copy(issued?.token ?? '')">
          <el-icon><DocumentCopy /></el-icon>复制
        </el-button>
      </template>
    </template>
  </el-dialog>
</template>

<style scoped>
.sub {
  font-size: 12px;
  color: var(--sj-text-3);
}
.contests {
  width: 100%;
  margin-top: 8px;
}
.permissions {
  display: grid;
  gap: 12px;
  width: 100%;
  line-height: 1.4;
}
.group {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 8px 16px;
  min-width: 0;
  margin: 0;
  padding: 6px 14px 12px;
  border: 1px solid var(--sj-border);
  border-radius: var(--sj-radius-sm);
}
.group legend {
  padding: 0 6px;
  font-size: 12px;
  color: var(--sj-text-3);
}
.group.danger {
  border-color: var(--el-color-danger-light-5);
}
.group.danger legend {
  color: var(--el-color-danger);
}
.group :deep(.el-checkbox) {
  align-items: flex-start;
  height: auto;
  margin: 0;
  white-space: normal;
}
.group :deep(.el-checkbox__input) {
  margin-top: 2px;
}
.name,
.covers {
  display: block;
}
.covers {
  font-size: 12px;
  font-weight: 400;
  color: var(--sj-text-3);
}
.risk {
  margin-top: 10px;
}
.token {
  margin: 14px 0 0;
  padding: 12px;
  border: 1px solid var(--sj-border);
  border-radius: var(--sj-radius-sm);
  background: var(--sj-surface-2);
  color: var(--sj-text);
  font-family: var(--sj-mono);
  font-size: 13px;
  white-space: pre-wrap;
  word-break: break-all;
  user-select: all;
}
</style>
