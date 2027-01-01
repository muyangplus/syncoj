<script setup lang="ts">
/**
 * 对外访问令牌：列出、签发（明文只显示一次）、吊销。
 *
 * 场次默认选当前场次、权限默认只有导入题目、有效期默认 30 天：范围最小的那一档不用改就是默认值，
 * 「全部场次」「不过期」要教师自己选。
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

const PERMISSIONS: { value: AccessTokenPermission; label: string }[] = [
  { value: 'import', label: '导入题目' },
  { value: 'read_results', label: '读成绩和代码' },
]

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
  form.days = 30
  mode.value = 'form'
}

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

function permissionText(row: AccessTokenOut): string {
  return PERMISSIONS.filter((item) => row.permissions.includes(item.value))
    .map((item) => item.label)
    .join('、')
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
    :width="mode === 'list' ? 'min(980px, calc(100vw - 32px))' : 'min(560px, calc(100vw - 32px))'"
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
          <template #default="{ row }">{{ permissionText(row) }}</template>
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
      <el-form-item label="权限">
        <el-checkbox-group v-model="form.permissions">
          <el-checkbox v-for="item in PERMISSIONS" :key="item.value" :value="item.value">{{ item.label }}</el-checkbox>
        </el-checkbox-group>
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
      <el-form-item label="有效期">
        <el-radio-group v-model="form.days">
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
