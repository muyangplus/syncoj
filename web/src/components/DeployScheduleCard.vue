<script setup lang="ts">
/** 还没到点的定时下发。没有就整块不显示；发出后服务端把它转成下发任务。 */
import { onBeforeUnmount, ref, watch } from 'vue'
import { ElMessageBox } from 'element-plus'

import { deployApi } from '@/api'
import type { DeployScheduleOut } from '@/api/types'
import DataTable from '@/components/DataTable.vue'
import SectionCard from '@/components/SectionCard.vue'
import { useList } from '@/composables/useList'
import { useMutation } from '@/composables/useMutation'
import { useContestStore } from '@/stores/contest'
import { formatTime, formatUntil } from '@/utils/format'

const emit = defineEmits<{ released: [] }>()

const contest = useContestStore()

const list = useList<DeployScheduleOut>({
  rowKey: (row) => row.id,
  loader: ({ limit, offset, signal }) => {
    const contestId = contest.currentId
    if (!contestId) return Promise.resolve(null)
    return deployApi.schedules(contestId, { limit, offset }, signal)
  },
  pageSize: 20,
  interval: 10000,
  watches: [() => contest.currentId],
})

// 条数变少 = 有一条发出去了（或撤了），下面的任务列表跟着刷
watch(
  () => list.total.value,
  (total, before) => {
    if (total < before) emit('released')
  },
)

const now = ref(Date.now())
const clock = window.setInterval(() => (now.value = Date.now()), 1000)
onBeforeUnmount(() => window.clearInterval(clock))

const cancel = useMutation((row: DeployScheduleOut) => deployApi.unschedule(row.id), {
  onDone: () => list.reload(),
  // 撤晚了（已经发出）：列表立刻对上实际情况
  onError: () => void list.reload(),
})

async function askCancel(row: DeployScheduleOut): Promise<void> {
  try {
    await ElMessageBox.confirm('到点后不再下发此文件。', `撤销定时下发「${row.filename}」？`, {
      type: 'warning',
      confirmButtonText: '撤销定时',
      cancelButtonText: '返回',
    })
  } catch {
    return
  }
  await cancel.run(row)
}

defineExpose({ reload: () => list.reload() })
</script>

<template>
  <SectionCard
    v-if="list.total.value || list.error.value"
    title="定时下发"
    :meta="`${list.total.value} 条待发`"
    flush
  >
    <el-alert v-if="list.error.value" type="error" :closable="false" :title="String(list.error.value)" />
    <DataTable
      :rows="list.rows.value"
      :row-key="(row: DeployScheduleOut) => row.id"
      :loading="list.loading.value"
      :total="list.total.value"
      :page="list.page.value"
      :page-size="list.pageSize.value"
      empty-text="无定时下发"
      @update:page="list.setPage"
      @update:pageSize="list.setPageSize"
    >
      <template #columns>
        <el-table-column label="文件" min-width="180">
          <template #default="{ row }">
            <span class="mono">{{ row.filename }}</span>
          </template>
        </el-table-column>

        <el-table-column label="目标" width="190">
          <template #default="{ row }">
            <el-tag effect="plain">{{ row.target_desc }}</el-tag>
            <div class="cell-sub">目录：{{ row.dest_dir || '桌面' }}</div>
          </template>
        </el-table-column>

        <el-table-column label="下发时间" min-width="260">
          <template #default="{ row }">
            <div>
              <span class="mono">{{ row.release_at ? formatTime(row.release_at) : '待定' }}</span>
              <el-tag v-if="row.before_start" type="danger" effect="light" class="time-tag">早于开考</el-tag>
            </div>
            <div class="cell-sub">
              {{
                row.anchor === 'start'
                  ? row.offset_minutes
                    ? `开考后 ${row.offset_minutes} 分钟`
                    : '开考时'
                  : '指定时间'
              }}<template v-if="row.release_at && !row.hold_reason"> · {{ formatUntil(row.release_at, now) }}</template>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="状态" min-width="180">
          <template #default="{ row }">
            <el-tag v-if="row.hold_reason" type="warning" effect="light">暂缓：{{ row.hold_reason }}</el-tag>
            <el-tag v-else type="info" effect="plain">等待</el-tag>
          </template>
        </el-table-column>

        <el-table-column label="操作" width="100" fixed="right">
          <template #default="{ row }">
            <el-button link type="danger" size="small" :loading="cancel.pending.value" @click="askCancel(row)">
              撤销
            </el-button>
          </template>
        </el-table-column>
      </template>
    </DataTable>
  </SectionCard>
</template>

<style scoped>
.time-tag {
  margin-left: 6px;
}
</style>
