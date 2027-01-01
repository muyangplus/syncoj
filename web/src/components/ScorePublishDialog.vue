<script setup lang="ts">
/**
 * 公布 / 撤回考生可查的成绩（§13.3）。
 *
 * 考完之后考生只能靠准考证号 + 考生页密码登录，所以没设密码时在这里一起设 ——
 * 否则要先去场次设置里绕一圈。
 */
import { computed, ref, watch } from 'vue'

import { contestApi, scoreApi } from '@/api'
import { describeError } from '@/api/crud'
import type { ScorePublicationOut } from '@/api/types'
import { publicMode } from '@/publicMode'
import { useMutation } from '@/composables/useMutation'
import { formatTime } from '@/utils/format'

const props = defineProps<{ modelValue: boolean; contestId: number | null }>()
const emit = defineEmits<{ 'update:modelValue': [boolean] }>()

const state = ref<ScorePublicationOut | null>(null)
const failure = ref('')
const password = ref('')

watch(
  () => props.modelValue,
  async (open) => {
    if (!open || !props.contestId) return
    state.value = null
    failure.value = ''
    password.value = ''
    try {
      state.value = await scoreApi.publication(props.contestId)
    } catch (error) {
      failure.value = describeError(error)
    }
  },
)

const published = computed(() => Boolean(state.value?.published_at))
const needsPassword = computed(() => state.value !== null && !state.value.has_player_password)
const ready = computed(
  () => state.value?.over === true && (!needsPassword.value || password.value.trim().length >= 4),
)

const publish = useMutation(
  async () => {
    const contestId = props.contestId
    if (!contestId) throw new Error('未选择场次')
    if (needsPassword.value) {
      await contestApi.update(contestId, {
        player_password: password.value,
        clear_player_password: false,
        clear_default_roster: false,
      })
      if (state.value) state.value.has_player_password = true
    }
    return scoreApi.publish(contestId)
  },
  { success: '已公布', onDone: (result) => void (state.value = result) },
)

const withdraw = useMutation(
  async () => {
    if (!props.contestId) throw new Error('未选择场次')
    return scoreApi.withdraw(props.contestId)
  },
  { success: '已撤回', onDone: (result) => void (state.value = result) },
)

const playerUrl = `${publicMode.serverUrl || window.location.origin}/player`
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    title="公布成绩"
    width="480px"
    @update:model-value="(value: boolean) => emit('update:modelValue', value)"
  >
    <el-alert v-if="failure" type="error" :closable="false" show-icon :title="failure" />
    <div v-else v-loading="!state" class="body">
      <template v-if="state">
        <dl class="facts">
          <div>
            <dt>状态</dt>
            <dd>
              <el-tag :type="published ? 'success' : 'info'" effect="light">
                {{ published ? '已公布' : '未公布' }}
              </el-tag>
              <span v-if="published" class="cell-sub">{{ formatTime(state.published_at) }}</span>
            </dd>
          </div>
          <div>
            <dt>有成绩</dt>
            <dd>{{ state.scored }} / {{ state.players }} 人</dd>
          </div>
          <div v-if="published">
            <dt>考生页</dt>
            <dd><a :href="playerUrl" target="_blank" class="mono">{{ playerUrl }}</a></dd>
          </div>
        </dl>

        <el-alert v-if="!published && !state.over" type="warning" :closable="false" show-icon title="场次还没结束，不能公布" />
        <el-alert
          v-if="state.player_page_hidden"
          type="warning"
          :closable="false"
          show-icon
          title="考生页关掉了登录或「我的成绩」，考生查不到成绩"
        />
        <el-alert
          v-if="state.incomplete"
          type="warning"
          :closable="false"
          show-icon
          :title="`${state.incomplete} 人还有题未出分`"
        />
        <el-form v-if="!published && state.over && needsPassword" label-width="90px" @submit.prevent>
          <el-form-item label="考生页密码">
            <el-input
              v-model="password"
              type="password"
              show-password
              autocomplete="new-password"
              maxlength="128"
              placeholder="至少 4 位"
            />
          </el-form-item>
        </el-form>
        <el-alert
          v-if="!published && state.over"
          type="info"
          :closable="false"
          show-icon
          title="知道密码和他人考号的考生，也能看到他人的成绩"
        />
      </template>
    </div>

    <template #footer>
      <el-button @click="emit('update:modelValue', false)">关闭</el-button>
      <el-button v-if="published" type="danger" plain :loading="withdraw.pending.value" @click="withdraw.run(undefined)">
        撤回
      </el-button>
      <el-button
        v-else
        type="primary"
        :disabled="!ready"
        :loading="publish.pending.value"
        @click="publish.run(undefined)"
      >
        公布
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.body {
  display: grid;
  gap: 12px;
  min-height: 80px;
}
.facts {
  display: grid;
  gap: 8px;
  margin: 0;
}
.facts > div {
  display: flex;
  gap: 12px;
}
.facts dt {
  flex: none;
  width: 64px;
  color: var(--sj-text-3);
}
.facts dd {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0;
  min-width: 0;
  overflow-wrap: anywhere;
}
</style>
