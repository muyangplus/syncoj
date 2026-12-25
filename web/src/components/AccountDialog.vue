<script setup lang="ts">
/** 登录与设备：记住的设备、改密码。 */
import { reactive, ref, watch } from 'vue'
import type { FormInstance, FormRules } from 'element-plus'

import { authApi } from '@/api'
import { describeError } from '@/api/crud'
import type { DeviceOut } from '@/api/types'
import { useMutation } from '@/composables/useMutation'
import { formatTime } from '@/utils/format'

const open = defineModel<boolean>({ required: true })

const devices = ref<DeviceOut[]>([])
const needsCurrent = ref(true)
const loading = ref(false)
const loadError = ref<string | null>(null)
const formRef = ref<FormInstance>()
const form = reactive({ current: '', next: '', again: '', signOutOthers: true })

const rules: FormRules = {
  current: [{ required: true, message: '请输入当前密码', trigger: 'blur' }],
  next: [
    { required: true, message: '请输入新密码', trigger: 'blur' },
    { min: 8, message: '至少 8 个字符', trigger: 'blur' },
  ],
  again: [
    {
      validator: (_rule, value, done) => done(value === form.next ? undefined : new Error('两次输入不一致')),
      trigger: 'blur',
    },
  ],
}

function clearForm(): void {
  Object.assign(form, { current: '', next: '', again: '' })
  formRef.value?.clearValidate()
}

async function load(): Promise<void> {
  loading.value = true
  loadError.value = null
  try {
    const [page, me] = await Promise.all([authApi.devices({ limit: 200 }), authApi.me()])
    devices.value = page.items
    needsCurrent.value = me.needs_current_password
  } catch (error) {
    loadError.value = describeError(error)
  } finally {
    loading.value = false
  }
}

watch(open, (visible) => {
  clearForm()
  if (visible) void load()
})

const remove = useMutation((id: number) => authApi.removeDevice(id), { onDone: load })

const change = useMutation(
  () =>
    authApi.changePassword({
      new_password: form.next,
      current_password: needsCurrent.value ? form.current : undefined,
      sign_out_others: form.signOutOthers,
    }),
  {
    onDone: async () => {
      clearForm()
      await load()
    },
  },
)

async function submit(): Promise<void> {
  if (await formRef.value?.validate().catch(() => false)) await change.run(undefined)
}
</script>

<template>
  <el-dialog v-model="open" title="登录与设备" width="min(640px, 94vw)">
    <el-alert v-if="loadError" type="error" :closable="false" show-icon :title="loadError" />
    <div v-loading="loading">
      <h4>记住的设备</h4>
      <el-table :data="devices" max-height="240" empty-text="没有记住的设备">
        <el-table-column label="设备" min-width="170">
          <template #default="{ row }">
            {{ row.label }}
            <el-tag v-if="row.current" size="small" effect="plain">当前</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="IP" min-width="120">
          <template #default="{ row }">{{ row.last_ip ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="最近使用" min-width="150">
          <template #default="{ row }">{{ formatTime(row.last_used_at) }}</template>
        </el-table-column>
        <el-table-column label="" width="70" align="right" fixed="right">
          <template #default="{ row }">
            <el-button link type="danger" :loading="remove.pending.value" @click="remove.run(row.id)">
              移除
            </el-button>
          </template>
        </el-table-column>
      </el-table>

      <h4>修改密码</h4>
      <el-form ref="formRef" :model="form" :rules="rules" label-width="90px" @submit.prevent="submit">
        <el-form-item v-if="needsCurrent" label="当前密码" prop="current">
          <el-input v-model="form.current" type="password" show-password autocomplete="current-password" />
        </el-form-item>
        <el-form-item label="新密码" prop="next">
          <el-input v-model="form.next" type="password" show-password autocomplete="new-password" />
        </el-form-item>
        <el-form-item label="再输一次" prop="again">
          <el-input v-model="form.again" type="password" show-password autocomplete="new-password" />
        </el-form-item>
        <el-form-item>
          <el-checkbox v-model="form.signOutOthers">同时退出其他设备</el-checkbox>
        </el-form-item>
        <el-form-item>
          <el-button type="primary" native-type="submit" :loading="change.pending.value">修改密码</el-button>
        </el-form-item>
      </el-form>
    </div>
  </el-dialog>
</template>

<style scoped>
h4 {
  margin: 0 0 8px;
}
.el-table + h4 {
  margin-top: 24px;
}
</style>
