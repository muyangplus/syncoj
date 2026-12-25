<script setup lang="ts">
/**
 * 系统更新：当前 / 最新版本、逐版本更新内容、更新设置。
 *
 * 安装会让服务端重启，所以装的过程中请求失败是预期的：一直轮询到它回来，
 * 版本变了就整页重载 —— 这一页的前端也是旧版本的。
 */
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'

import { updateApi } from '@/api'
import { describeError } from '@/api/crud'
import type { ChangelogOut, SelfUpdateOut, SelfUpdateSettings } from '@/api/types'
import { useMutation } from '@/composables/useMutation'
import { formatBytes, formatTime } from '@/utils/format'
import { renderMarkdown } from '@/utils/markdown'

const open = defineModel<boolean>({ required: true })
const emit = defineEmits<{ loaded: [value: SelfUpdateOut] }>()

const tab = ref<'changelog' | 'settings'>('changelog')
const status = ref<SelfUpdateOut | null>(null)
const entries = ref<ChangelogOut['entries']>([])
const expanded = ref<string[]>([])
const loadError = ref<string | null>(null)
const loading = ref(false)
const form = reactive<SelfUpdateSettings>({
  mode: 'auto',
  channel: 'stable',
  during_contest: false,
  source: 'auto',
  proxy_mode: 'auto',
  proxy_url: '',
})

const OFFICIAL = ['auto', 'github', 'site']
/** 只有指定从 GitHub 取的才选镜像：自动是所有线路一起比，官网没有镜像。 */
const mirrored = computed(
  () => form.source !== 'auto' && form.source !== 'site' && !form.source.trim().startsWith('https://'),
)
const mirrors = computed(() => status.value?.mirrors ?? [])
/** 下拉框里的一项：`auto` / `github` / `site` / `custom`（自己填）。 */
const source = computed<string>({
  get: () => (OFFICIAL.includes(form.source) ? form.source : 'custom'),
  set: (value) => {
    form.source = value === 'custom' ? '' : value
  },
})
/** 下拉框里的一项：`auto` / `direct` / `http` / `custom`，或者某个镜像的代号。 */
const proxy = computed<string>({
  get: () => {
    if (form.proxy_mode !== 'mirror') return form.proxy_mode
    // 存着的代号可能已经不在清单里：照样显示它，好让人改掉
    const known = [...mirrors.value.map((item) => item.id), status.value?.settings.proxy_url]
    return !form.proxy_url.includes(':') && form.proxy_url && known.includes(form.proxy_url) ? form.proxy_url : 'custom'
  },
  set: (value) => {
    if (value === 'auto' || value === 'direct' || value === 'http') {
      form.proxy_mode = value
      form.proxy_url = ''
    } else {
      form.proxy_mode = 'mirror'
      form.proxy_url = value === 'custom' ? '' : value
    }
  },
})

watch(mirrored, (can) => {
  if (!can && form.proxy_mode !== 'http') proxy.value = 'auto'
})
watch(
  () => form.channel,
  (channel) => {
    if (channel === 'beta' && form.source === 'site') form.source = 'auto'
  },
)

const phase = computed(() => status.value?.phase ?? 'idle')
const working = computed(() => phase.value === 'downloading' || phase.value === 'restarting')
const percent = computed(() => {
  const total = status.value?.total_bytes
  if (phase.value === 'restarting') return 100
  return total ? Math.min(100, Math.floor(((status.value?.downloaded_bytes ?? 0) / total) * 100)) : 0
})

function show(value: SelfUpdateOut): void {
  status.value = value
  emit('loaded', value)
}

async function loadChangelog(): Promise<void> {
  entries.value = (await updateApi.changelog()).entries
  const fresh = entries.value.filter((item) => !item.installed).map((item) => item.version)
  expanded.value = fresh.length ? fresh : entries.value.slice(0, 1).map((item) => item.version)
}

watch(open, async (visible) => {
  if (!visible) return
  loading.value = true
  loadError.value = null
  try {
    const value = await updateApi.status()
    show(value)
    Object.assign(form, value.settings)
    await loadChangelog()
    if (working.value) follow(value.current_version)
  } catch (error) {
    loadError.value = describeError(error)
  } finally {
    loading.value = false
  }
})

const check = useMutation(() => updateApi.check(), {
  success: (result: SelfUpdateOut) =>
    result.error ? '' : result.latest_version ? `有新版本 ${result.latest_version}` : '已是最新版本',
  onDone: async (result) => {
    show(result)
    await loadChangelog()
  },
})

const save = useMutation(() => updateApi.saveSettings({ ...form }), {
  success: '已保存',
  onDone: async (result) => {
    show(result)
    Object.assign(form, result.settings)
    await loadChangelog()
  },
})

const install = useMutation(
  (payload: { version: string; force: boolean }) => updateApi.install(payload.version, payload.force),
  {
    success: '',
    onDone: (result) => {
      show(result)
      follow(result.current_version)
    },
  },
)

async function confirmInstall(): Promise<void> {
  const current = status.value
  if (!current?.latest_version) return
  try {
    await ElMessageBox.confirm(
      `${current.busy_reason ? `${current.busy_reason}。` : ''}安装 ${current.latest_version} 会重启服务端，期间管理端与考试机短暂断开。`,
      '安装更新',
      { type: 'warning', confirmButtonText: current.busy_reason ? '仍然安装' : '安装并重启' },
    )
  } catch {
    return
  }
  await install.run({ version: current.latest_version, force: !!current.busy_reason })
}

let timer: number | null = null
function stopFollowing(): void {
  if (timer !== null) window.clearTimeout(timer)
  timer = null
}

function follow(from: string): void {
  stopFollowing()
  timer = window.setTimeout(async () => {
    try {
      const value = await updateApi.status()
      show(value)
      if (value.current_version !== from) {
        window.location.reload()
        return
      }
      if (value.phase === 'idle') {
        timer = null
        const failed = value.error ?? (value.last_result?.ok === false ? value.last_result.error : null)
        if (failed) ElMessage.error(failed)
        return
      }
    } catch {
      /* 服务端正在重启 */
    }
    follow(from)
  }, 1500)
}
onBeforeUnmount(stopFollowing)
</script>

<template>
  <el-dialog v-model="open" title="系统更新" width="min(680px, 94vw)">
    <el-alert v-if="loadError" type="error" :closable="false" show-icon :title="loadError" />
    <div v-loading="loading" class="body">
      <template v-if="status">
        <div class="head">
          <div>
            <div class="version">
              {{ status.current_version }}
              <template v-if="status.latest_version">
                <el-icon><Right /></el-icon>{{ status.latest_version }}
              </template>
              <el-tag v-else-if="status.checked_at && !status.error" type="success" effect="plain">已是最新</el-tag>
            </div>
            <div class="muted">
              上次检查：{{ status.checked_at ? formatTime(status.checked_at) : '从未' }}
              <template v-if="status.downloaded">
                · 已下载<template v-if="status.download_host">（{{ status.download_host }}）</template>
              </template>
            </div>
          </div>
          <div class="actions">
            <el-button :loading="check.pending.value" :disabled="working" @click="check.run(undefined)">
              检查更新
            </el-button>
            <el-button
              v-if="status.latest_version"
              type="primary"
              :loading="install.pending.value || working"
              :disabled="!!status.install_blocker"
              @click="confirmInstall"
            >
              安装并重启
            </el-button>
          </div>
        </div>

        <div v-if="working" class="progress">
          <el-progress :percentage="percent" :indeterminate="phase === 'restarting'" />
          <span class="muted">
            {{ phase === 'restarting' ? '正在安装并重启' : `正在下载 ${formatBytes(status.downloaded_bytes)}` }}
          </span>
        </div>
        <el-alert v-if="status.error" type="error" :closable="false" show-icon :title="status.error" />
        <el-alert
          v-if="status.last_result && !status.last_result.ok"
          type="error"
          :closable="false"
          show-icon
          :title="`安装 ${status.last_result.version} 失败，已换回 ${status.last_result.previous}`"
          :description="status.last_result.error ?? undefined"
        />
        <el-alert
          v-if="status.latest_version && status.install_blocker"
          type="warning"
          :closable="false"
          show-icon
          :title="`不能在这里安装：${status.install_blocker}`"
        />
        <el-alert
          v-else-if="status.auto_waiting"
          type="info"
          :closable="false"
          show-icon
          :title="`自动更新已暂停：${status.auto_waiting}`"
        />

        <el-tabs v-model="tab">
          <el-tab-pane label="更新内容" name="changelog">
            <el-collapse v-model="expanded" class="log">
              <el-collapse-item v-for="item in entries" :key="item.version" :name="item.version">
                <template #title>
                  <span class="log-version">{{ item.version }}</span>
                  <el-tag v-if="!item.installed" size="small" type="primary" effect="plain">新</el-tag>
                  <el-tag v-else-if="item.version === status.current_version" size="small" type="info" effect="plain">
                    当前
                  </el-tag>
                  <span v-if="item.published_at" class="muted log-date">{{ item.published_at.slice(0, 10) }}</span>
                </template>
                <!-- renderMarkdown 已消毒 -->
                <div class="notes" v-html="renderMarkdown(item.notes || '无')" />
              </el-collapse-item>
            </el-collapse>
            <el-empty v-if="!entries.length" description="没有更新内容" :image-size="60" />
          </el-tab-pane>

          <el-tab-pane label="更新设置" name="settings">
            <el-form label-width="110px" @submit.prevent>
              <el-form-item label="自动更新">
                <el-radio-group v-model="form.mode">
                  <el-radio-button value="auto">自动安装</el-radio-button>
                  <el-radio-button value="download">只下载</el-radio-button>
                  <el-radio-button value="off">关闭</el-radio-button>
                </el-radio-group>
              </el-form-item>
              <el-form-item label="更新通道">
                <el-radio-group v-model="form.channel">
                  <el-radio-button value="stable">正式版</el-radio-button>
                  <el-radio-button value="beta">测试版</el-radio-button>
                </el-radio-group>
              </el-form-item>
              <el-form-item v-if="form.mode !== 'off'" label="比赛过程中">
                <el-switch
                  v-model="form.during_contest"
                  active-text="照常"
                  inactive-text="暂停"
                  aria-label="比赛过程中照常自动更新"
                />
              </el-form-item>
              <el-form-item label="来源">
                <el-select v-model="source" aria-label="来源">
                  <el-option value="auto" label="自动" />
                  <el-option value="github" label="GitHub" />
                  <el-option v-if="form.channel === 'stable'" value="site" label="官网" />
                  <el-option value="custom" label="其他" />
                </el-select>
              </el-form-item>
              <el-form-item v-if="source === 'custom'" label="来源地址">
                <el-input v-model="form.source" placeholder="所有者/仓库名，或 https:// 发布接口地址" />
              </el-form-item>
              <el-form-item :label="mirrored ? 'GitHub 镜像' : '代理'">
                <el-select v-model="proxy" :aria-label="mirrored ? 'GitHub 镜像' : '代理'">
                  <el-option value="auto" :label="mirrored ? '自动' : '不用'" />
                  <template v-if="mirrored">
                    <el-option value="direct" label="直连" />
                    <el-option
                      v-for="item in mirrors"
                      :key="item.id"
                      :value="item.id"
                      :label="item.name"
                    />
                    <el-option value="custom" label="其他镜像" />
                  </template>
                  <el-option value="http" label="HTTP 代理" />
                </el-select>
              </el-form-item>
              <el-form-item v-if="proxy === 'custom' && mirrored" label="镜像地址">
                <el-input v-model="form.proxy_url" placeholder="https://镜像地址/" />
              </el-form-item>
              <el-form-item v-else-if="proxy === 'http'" label="代理地址">
                <el-input v-model="form.proxy_url" placeholder="http://127.0.0.1:7890" />
              </el-form-item>
              <el-form-item>
                <el-button type="primary" :loading="save.pending.value" @click="save.run(undefined)">保存</el-button>
              </el-form-item>
            </el-form>
          </el-tab-pane>
        </el-tabs>
      </template>
    </div>
  </el-dialog>
</template>

<style scoped>
.body {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-height: 160px;
}
.head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.version {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 18px;
  font-weight: 650;
}
.muted {
  color: var(--sj-text-3);
  font-size: 13px;
  font-weight: normal;
}
.actions .el-button + .el-button {
  margin-left: 8px;
}
.log {
  max-height: 46vh;
  overflow-y: auto;
}
.log-version {
  margin-right: 8px;
  font-weight: 600;
}
.log-date {
  margin-left: 8px;
}
.notes {
  color: var(--sj-text);
  font-size: 14px;
  line-height: 1.7;
  overflow-wrap: anywhere;
}
.notes :deep(h2),
.notes :deep(h3),
.notes :deep(h4) {
  margin: 10px 0 4px;
  font-size: 14px;
  font-weight: 600;
}
.notes :deep(ul),
.notes :deep(ol) {
  margin: 4px 0;
  padding-left: 20px;
}
.notes :deep(p) {
  margin: 4px 0;
}
.notes :deep(a) {
  color: var(--sj-primary-text);
}
.notes :deep(code) {
  padding: 1px 4px;
  border-radius: 4px;
  background: var(--sj-surface-2);
  font-family: var(--sj-mono);
  font-size: 0.92em;
}
</style>
