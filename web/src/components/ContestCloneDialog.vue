<script setup lang="ts">
/** 复制场次：题目、评测设置、数据包与名单由服务端带过去，这里只填新场次自己的几项。 */
import { computed, reactive, watch } from 'vue'

import { contestApi } from '@/api'
import type { ContestOut } from '@/api/types'
import FormDialog from '@/components/FormDialog.vue'
import { useMutation } from '@/composables/useMutation'

const props = defineProps<{
  modelValue: boolean
  source: ContestOut | null
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  cloned: [contest: ContestOut]
}>()

const visible = computed({
  get: () => props.modelValue,
  set: (value: boolean) => emit('update:modelValue', value),
})

const form = reactive({
  name: '',
  slug: '',
  startsAt: null as Date | null,
  endsAt: null as Date | null,
  copyPlayers: true,
})

watch(visible, (open) => {
  if (!open) return
  form.name = `${props.source?.name ?? ''} 副本`.slice(0, 200)
  form.slug = ''
  form.startsAt = null
  form.endsAt = null
  form.copyPlayers = true
})

const clone = useMutation(
  () => {
    if (!props.source) throw new Error('没有选中场次')
    return contestApi.clone(props.source.id, {
      name: form.name.trim(),
      slug: form.slug.trim() || null,
      starts_at: form.startsAt ? form.startsAt.toISOString() : null,
      ends_at: form.endsAt ? form.endsAt.toISOString() : null,
      copy_players: form.copyPlayers,
    })
  },
  {
    success: (contest) => `已复制为「${contest.name}」，状态为筹备中`,
    onDone: (contest) => {
      visible.value = false
      emit('cloned', contest)
    },
  },
)
</script>

<template>
  <FormDialog
    v-model="visible"
    :title="`复制场次「${source?.name ?? ''}」`"
    :submitting="clone.pending.value"
    :disabled="!form.name.trim()"
    confirm-text="复制"
    @submit="clone.run(undefined)"
  >
    <el-form label-width="90px">
      <el-form-item label="名称" required>
        <el-input v-model="form.name" maxlength="200" />
      </el-form-item>
      <el-form-item label="标识">
        <el-input v-model="form.slug" :placeholder="`留空自动生成，例如 ${source?.slug ?? ''}-copy`" maxlength="64" />
      </el-form-item>
      <el-form-item label="开考时间">
        <el-date-picker v-model="form.startsAt" type="datetime" placeholder="不限" style="width: 100%" />
      </el-form-item>
      <el-form-item label="结束时间">
        <el-date-picker v-model="form.endsAt" type="datetime" placeholder="不限" style="width: 100%" />
      </el-form-item>
      <el-form-item label="选手">
        <el-checkbox v-model="form.copyPlayers">复制 {{ source?.player_count ?? 0 }} 名选手</el-checkbox>
      </el-form-item>
    </el-form>
  </FormDialog>
</template>
