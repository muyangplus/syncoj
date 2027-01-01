<script setup lang="ts">
/** 考生页设置：整页、登录、下载的开关，以及显示哪些内容、按什么顺序。所有场次共用。 */
import { ref, watch } from 'vue'

import { settingsApi } from '@/api'
import { describeError } from '@/api/crud'
import type { PlayerPageSettings, PlayerSectionSetting } from '@/api/types'
import { useMutation } from '@/composables/useMutation'
import { publicMode } from '@/publicMode'

const open = defineModel<boolean>({ required: true })

const LABELS: Record<PlayerSectionSetting['key'], string> = {
  contest: '场次与倒计时',
  notice: '考场公告',
  scores: '我的成绩',
  assets: '下发文件',
  files: '已收到的代码',
}

const form = ref<Required<PlayerPageSettings> | null>(null)
const loadError = ref<string | null>(null)
const loading = ref(false)

const playerUrl = `${publicMode.serverUrl || window.location.origin}/player`

function show(value: PlayerPageSettings): void {
  form.value = {
    enabled: value.enabled ?? true,
    login: value.login ?? true,
    download: value.download ?? true,
    sections: value.sections ?? [],
  }
}

watch(open, async (visible) => {
  if (!visible) return
  loading.value = true
  loadError.value = null
  form.value = null
  try {
    show(await settingsApi.playerPage())
  } catch (error) {
    loadError.value = describeError(error)
  } finally {
    loading.value = false
  }
})

function move(index: number, step: -1 | 1): void {
  const rows = form.value?.sections
  if (!rows) return
  const [row] = rows.splice(index, 1)
  rows.splice(index + step, 0, row)
}

const save = useMutation((payload: PlayerPageSettings) => settingsApi.savePlayerPage(payload), {
  success: '已保存，考生刷新页面后生效',
  onDone: () => {
    open.value = false
  },
})

/** 内容块留空 = 服务端按出厂的顺序与开关补齐。 */
const reset = useMutation(
  () => settingsApi.savePlayerPage({ enabled: true, login: true, download: true, sections: [] }),
  { success: '已恢复默认', onDone: show },
)
</script>

<template>
  <el-dialog v-model="open" title="考生页设置" width="min(520px, 94vw)">
    <el-alert v-if="loadError" type="error" :closable="false" show-icon :title="loadError" />
    <div v-loading="loading" class="body">
      <template v-if="form">
        <div class="row">
          <span>开放考生页</span>
          <el-switch v-model="form.enabled" aria-label="开放考生页" />
        </div>
        <div class="row">
          <span>准考证号登录</span>
          <el-switch v-model="form.login" :disabled="!form.enabled" aria-label="准考证号登录" />
        </div>
        <div class="row">
          <span>网页下载文件</span>
          <el-switch v-model="form.download" :disabled="!form.enabled" aria-label="网页下载文件" />
        </div>

        <h3 class="title">显示内容与顺序</h3>
        <ol class="sections">
          <li v-for="(item, index) in form.sections" :key="item.key" class="row">
            <span class="order">
              <el-button
                text
                size="small"
                :disabled="!form.enabled || index === 0"
                :aria-label="`上移${LABELS[item.key]}`"
                @click="move(index, -1)"
              >
                <el-icon><ArrowUp /></el-icon>
              </el-button>
              <el-button
                text
                size="small"
                :disabled="!form.enabled || index === form.sections.length - 1"
                :aria-label="`下移${LABELS[item.key]}`"
                @click="move(index, 1)"
              >
                <el-icon><ArrowDown /></el-icon>
              </el-button>
            </span>
            <span class="name" :class="{ off: !item.visible }">{{ LABELS[item.key] }}</span>
            <el-switch v-model="item.visible" :disabled="!form.enabled" :aria-label="`显示${LABELS[item.key]}`" />
          </li>
        </ol>
      </template>
    </div>
    <template #footer>
      <div class="foot">
        <div>
          <el-button :disabled="!form" :loading="reset.pending.value" @click="reset.run(undefined)">恢复默认</el-button>
          <el-button tag="a" :href="playerUrl" target="_blank" rel="noopener" text>打开考生页</el-button>
        </div>
        <el-button type="primary" :disabled="!form" :loading="save.pending.value" @click="form && save.run(form)">
          保存
        </el-button>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.body {
  min-height: 160px;
}
.row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: 40px;
}
.title {
  margin: 16px 0 4px;
  font-size: 13px;
  font-weight: 600;
  color: var(--sj-text-2);
}
.sections {
  margin: 0;
  padding: 0;
  list-style: none;
}
.sections .row {
  border-top: 1px solid var(--sj-border);
}
.order {
  display: flex;
  flex: none;
}
.order :deep(.el-button) {
  margin: 0;
  padding: 5px;
}
.name {
  flex: 1;
}
.name.off {
  color: var(--sj-text-3);
}
.foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
</style>
