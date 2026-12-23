<script setup lang="ts">
/** 异常通知：企业微信 / 钉钉群机器人，以及哪些异常要发。 */
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'

import { notifyApi } from '@/api'
import { describeError } from '@/api/crud'
import type { NotifySettingsOut, NotifySettingsUpdate, NotifyTestOut } from '@/api/types'
import { useMutation } from '@/composables/useMutation'
import { formatTime } from '@/utils/format'

const open = defineModel<boolean>({ required: true })

const CHANNELS = { wecom: '企业微信', dingtalk: '钉钉' } as const

const current = ref<NotifySettingsOut | null>(null)
const loadError = ref<string | null>(null)
const loading = ref(false)
/** 地址与密钥只写不读：留空 = 不改。 */
const secrets = reactive({ wecom_url: '', dingtalk_url: '', dingtalk_secret: '' })
const form = reactive({ disk: true, backup: true, offline: true, offline_count: 5 })

const configured = computed(() => Boolean(current.value?.wecom || current.value?.dingtalk))

function show(value: NotifySettingsOut): void {
  current.value = value
  form.disk = value.disk
  form.backup = value.backup
  form.offline = value.offline
  form.offline_count = value.offline_count
  Object.assign(secrets, { wecom_url: '', dingtalk_url: '', dingtalk_secret: '' })
}

watch(open, async (visible) => {
  if (!visible) return
  loading.value = true
  loadError.value = null
  try {
    show(await notifyApi.settings())
  } catch (error) {
    loadError.value = describeError(error)
  } finally {
    loading.value = false
  }
})

const save = useMutation(
  () => {
    const payload: NotifySettingsUpdate = { ...form, offline_count: form.offline_count || 5 }
    if (secrets.wecom_url.trim()) payload.wecom_url = secrets.wecom_url
    if (secrets.dingtalk_url.trim()) payload.dingtalk_url = secrets.dingtalk_url
    if (secrets.dingtalk_secret.trim()) payload.dingtalk_secret = secrets.dingtalk_secret
    return notifyApi.save(payload)
  },
  { success: '已保存', onDone: show },
)

const clear = useMutation(
  (channel: keyof typeof CHANNELS) =>
    notifyApi.save(channel === 'wecom' ? { wecom_url: '' } : { dingtalk_url: '' }),
  { success: '已清除', onDone: show },
)

const test = useMutation(() => notifyApi.test(), {
  success: '',
  onDone: async (result: NotifyTestOut) => {
    const failed = result.results.filter((item) => item.error)
    if (failed.length) ElMessage.error(failed.map((item) => item.error).join('；'))
    else ElMessage.success(`已发送到${result.results.map((item) => CHANNELS[item.channel]).join('、')}`)
    const latest = await notifyApi.settings()
    if (current.value) Object.assign(current.value, { sent_at: latest.sent_at, error: latest.error })
  },
})
</script>

<template>
  <el-dialog v-model="open" title="异常通知" width="min(620px, 94vw)">
    <el-alert v-if="loadError" type="error" :closable="false" show-icon :title="loadError" />
    <div v-loading="loading" class="body">
      <template v-if="current">
        <el-alert v-if="current.error" type="error" :closable="false" show-icon :title="current.error" />
        <el-form label-position="top" @submit.prevent>
          <el-form-item label="企业微信群机器人地址">
            <div class="line">
              <el-input
                v-model="secrets.wecom_url"
                autocomplete="off"
                :placeholder="current.wecom ? `已配置 ${current.wecom}` : 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key='"
                aria-label="企业微信群机器人地址"
              />
              <el-button v-if="current.wecom" :loading="clear.pending.value" @click="clear.run('wecom')">清除</el-button>
            </div>
          </el-form-item>
          <el-form-item label="钉钉群机器人地址">
            <div class="line">
              <el-input
                v-model="secrets.dingtalk_url"
                autocomplete="off"
                :placeholder="current.dingtalk ? `已配置 ${current.dingtalk}` : 'https://oapi.dingtalk.com/robot/send?access_token='"
                aria-label="钉钉群机器人地址"
              />
              <el-button v-if="current.dingtalk" :loading="clear.pending.value" @click="clear.run('dingtalk')">清除</el-button>
            </div>
          </el-form-item>
          <el-form-item label="钉钉安全设置：加签密钥，或把自定义关键词设为 SyncOJ">
            <el-input
              v-model="secrets.dingtalk_secret"
              autocomplete="off"
              :placeholder="current.dingtalk_signed ? '已配置' : 'SEC…'"
              aria-label="钉钉加签密钥"
            />
          </el-form-item>
          <el-form-item label="通知哪些异常">
            <div class="kinds">
              <el-checkbox v-model="form.disk">服务端磁盘不足</el-checkbox>
              <el-checkbox v-model="form.backup">备份失败</el-checkbox>
              <div class="offline">
                <el-checkbox v-model="form.offline">机器大量掉线</el-checkbox>
                <template v-if="form.offline">
                  <span>10 分钟内</span>
                  <el-input-number
                    v-model="form.offline_count"
                    :min="1"
                    :max="1000"
                    size="small"
                    class="count"
                    aria-label="掉线台数"
                  />
                  <span>台</span>
                </template>
              </div>
            </div>
          </el-form-item>
        </el-form>
      </template>
    </div>
    <template #footer>
      <div class="foot">
        <span class="muted">{{ current?.sent_at ? `最近发送：${formatTime(current.sent_at)}` : '' }}</span>
        <div>
          <el-button :disabled="!configured" :loading="test.pending.value" @click="test.run(undefined)">
            发送测试
          </el-button>
          <el-button type="primary" :disabled="!current" :loading="save.pending.value" @click="save.run(undefined)">
            保存
          </el-button>
        </div>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.body {
  min-height: 160px;
}
.line {
  display: flex;
  gap: 8px;
  width: 100%;
}
.kinds {
  display: flex;
  flex-direction: column;
}
.offline {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 8px;
}
.count {
  width: 104px;
}
.foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.muted {
  color: var(--sj-text-3);
  font-size: 13px;
}
</style>
