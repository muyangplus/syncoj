<script setup lang="ts">
/**
 * 云控配置：集中设置、随心跳下发给全部机器的几项。
 *
 * 每一项先选"云控 / 机器自己的"：没勾的项提交 `null`，机器用自己 agent.ini 里的值。
 */
import { reactive, ref, watch } from 'vue'

import { settingsApi } from '@/api'
import { describeError } from '@/api/crud'
import type { MachineConfig } from '@/api/types'
import FormDialog from '@/components/FormDialog.vue'
import { useMutation } from '@/composables/useMutation'

const open = defineModel<boolean>({ required: true })
const emit = defineEmits<{ loaded: [value: MachineConfig] }>()

type Key = keyof MachineConfig

const LABELS: { key: Key; label: string }[] = [
  { key: 'scan_roots', label: '回收目录' },
  { key: 'scan_prefix', label: '上报前缀' },
  { key: 'deploy_root', label: '下发目录' },
  { key: 'pairing_show_on_desktop', label: '配对码写到桌面' },
  { key: 'pairing_file_name', label: '配对码文件名' },
  { key: 'upgrade_mode', label: '自动升级' },
  { key: 'log_level', label: '日志级别' },
]

/** 勾上某一项时先填的值，与 agent.ini 的出厂值一致。 */
const FACTORY = {
  scan_roots: '{desktop}/{player_no}',
  scan_prefix: 'none',
  deploy_root: '{desktop}',
  pairing_show_on_desktop: true,
  pairing_file_name: '配对码.txt',
  upgrade_mode: 'apply' as NonNullable<MachineConfig['upgrade_mode']>,
  log_level: 'INFO' as NonNullable<MachineConfig['log_level']>,
}

const managed = reactive<Record<Key, boolean>>({
  scan_roots: false,
  scan_prefix: false,
  deploy_root: false,
  pairing_show_on_desktop: false,
  pairing_file_name: false,
  upgrade_mode: false,
  log_level: false,
})
const form = reactive({ ...FACTORY })
const loading = ref(false)
const loadError = ref<string | null>(null)

function fill(value: MachineConfig): void {
  for (const { key } of LABELS) managed[key] = value[key] != null
  Object.assign(form, FACTORY, {
    ...Object.fromEntries(Object.entries(value).filter(([, item]) => item != null)),
    scan_roots: value.scan_roots?.join('\n') ?? FACTORY.scan_roots,
  })
  emit('loaded', value)
}

watch(open, async (visible) => {
  if (!visible) return
  loading.value = true
  loadError.value = null
  try {
    fill(await settingsApi.machineConfig())
  } catch (error) {
    loadError.value = describeError(error)
  } finally {
    loading.value = false
  }
})

const save = useMutation(
  () =>
    settingsApi.saveMachineConfig({
      scan_roots: managed.scan_roots
        ? form.scan_roots.split('\n').map((line) => line.trim()).filter(Boolean)
        : null,
      scan_prefix: managed.scan_prefix ? form.scan_prefix : null,
      deploy_root: managed.deploy_root ? form.deploy_root : null,
      pairing_show_on_desktop: managed.pairing_show_on_desktop
        ? form.pairing_show_on_desktop
        : null,
      pairing_file_name: managed.pairing_file_name ? form.pairing_file_name : null,
      upgrade_mode: managed.upgrade_mode ? form.upgrade_mode : null,
      log_level: managed.log_level ? form.log_level : null,
    }),
  {
    success: '已保存，机器下一次心跳时生效',
    onDone: async (result) => {
      fill(result)
      open.value = false
    },
  },
)
</script>

<template>
  <FormDialog
    v-model="open"
    title="云控配置"
    :submitting="save.pending.value"
    :disabled="loading || loadError !== null"
    confirm-text="保存"
    @submit="save.run(undefined)"
  >
    <el-alert
      v-if="loadError"
      type="error"
      :closable="false"
      show-icon
      :title="loadError"
      style="margin-bottom: 12px"
    />
    <el-alert
      type="warning"
      :closable="false"
      show-icon
      title="对全部机器生效；改回收目录或前缀后，旧路径下的代码会显示为已消失"
      style="margin-bottom: 12px"
    />

    <el-form v-loading="loading" label-width="130px">
      <el-form-item v-for="item in LABELS" :key="item.key" :label="item.label">
        <div class="row">
          <el-switch
            v-model="managed[item.key]"
            :aria-label="`云控${item.label}`"
            active-text="云控"
            inactive-text="机器自己的"
            inline-prompt
            :width="92"
          />
          <template v-if="managed[item.key]">
            <el-input
              v-if="item.key === 'scan_roots'"
              v-model="form.scan_roots"
              type="textarea"
              :autosize="{ minRows: 1, maxRows: 6 }"
              placeholder="每行一个目录"
            />
            <el-switch
              v-else-if="item.key === 'pairing_show_on_desktop'"
              v-model="form.pairing_show_on_desktop"
              aria-label="配对码写到桌面"
            />
            <el-select v-else-if="item.key === 'upgrade_mode'" v-model="form.upgrade_mode">
              <el-option label="自动切换到新版本" value="apply" />
              <el-option label="只下载，不切换" value="stage" />
              <el-option label="不升级" value="off" />
            </el-select>
            <el-select v-else-if="item.key === 'log_level'" v-model="form.log_level">
              <el-option v-for="level in ['DEBUG', 'INFO', 'WARNING', 'ERROR']" :key="level" :value="level" />
            </el-select>
            <el-input v-else v-model="form[item.key]" />
          </template>
        </div>
      </el-form-item>
    </el-form>
  </FormDialog>
</template>

<style scoped>
.row {
  display: flex;
  gap: 12px;
  align-items: flex-start;
  width: 100%;
}
.row > .el-switch {
  flex: none;
}
</style>
