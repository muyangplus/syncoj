<script setup lang="ts">
/** 并排看一对相似的代码，相同片段所在的行加底色。 */
import { computed, ref, watch } from 'vue'

import { similarityApi } from '@/api'
import type { SimilarityPairDetailOut } from '@/api/types'

const visible = defineModel<boolean>({ required: true })
const props = defineProps<{ contestId: number | null; pairId: number | null }>()

const detail = ref<SimilarityPairDetailOut | null>(null)
const loading = ref(false)
const error = ref<string | null>(null)
let generation = 0

watch(
  () => [visible.value, props.contestId, props.pairId] as const,
  async ([open, contestId, pairId]) => {
    const mine = ++generation
    detail.value = null
    error.value = null
    if (!open || !contestId || !pairId) return
    loading.value = true
    try {
      const result = await similarityApi.pair(contestId, pairId)
      if (mine === generation) detail.value = result
    } catch (err) {
      if (mine === generation) error.value = (err as Error).message
    } finally {
      if (mine === generation) loading.value = false
    }
  },
)

const sides = computed(() => {
  const value = detail.value
  if (!value) return []
  return [
    { player: value.pair.left, covered: value.pair.left_covered, file: value.left_file },
    { player: value.pair.right, covered: value.pair.right_covered, file: value.right_file },
  ].map((side) => ({
    ...side,
    rows: side.file.content.replace(/\r\n?/g, '\n').split('\n'),
    marked: new Set(side.file.lines ?? []),
  }))
})
</script>

<template>
  <el-dialog
    v-model="visible"
    :title="detail ? `${detail.pair.problem} · 相似度 ${detail.pair.similarity}%` : '对照代码'"
    width="min(1280px, 96vw)"
    top="5vh"
  >
    <el-alert v-if="error" type="error" :title="error" :closable="false" show-icon />
    <div v-loading="loading" class="sides">
      <section v-for="side in sides" :key="side.player.player_id" class="side">
        <header>
          <span class="mono">{{ side.player.player_no }}</span>
          {{ side.player.player_name || '' }}
          <span class="muted">
            {{ [side.player.group, side.player.seat && `座位 ${side.player.seat}`].filter(Boolean).join(' · ') }}
          </span>
          <span class="covered">相同部分占 {{ side.covered }}%</span>
        </header>
        <div class="path mono">{{ side.file.path }}</div>
        <div class="code" tabindex="0">
          <div
            v-for="(text, index) in side.rows"
            :key="index"
            class="code-line"
            :class="{ same: side.marked.has(index + 1) }"
          >
            <span class="code-no">{{ index + 1 }}</span><span class="code-text">{{ text || ' ' }}</span>
          </div>
        </div>
      </section>
    </div>
    <template #footer>
      <span v-if="detail" class="legend"><i class="swatch" />相同片段</span>
      <el-button type="primary" @click="visible = false">关闭</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.sides {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
  min-height: 160px;
}
@media (max-width: 760px) {
  .sides {
    grid-template-columns: minmax(0, 1fr);
  }
}
.side header {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 8px;
  font-weight: 600;
  color: var(--sj-text);
}
.side .muted,
.covered {
  font-weight: 400;
  font-size: 12.5px;
}
.covered {
  margin-left: auto;
  color: var(--sj-text-2);
}
.path {
  margin: 2px 0 8px;
  font-size: 12px;
  color: var(--sj-text-3);
  word-break: break-all;
}
.code {
  height: min(62vh, 720px);
  overflow: auto;
  border: 1px solid var(--sj-border);
  border-radius: var(--sj-radius-sm);
  background: var(--sj-surface);
  font-family: var(--sj-mono);
  font-size: 12px;
  line-height: 18px;
}
@media (max-width: 760px) {
  .code {
    height: 38vh;
  }
}
.code-line {
  display: flex;
  width: max-content;
  min-width: 100%;
}
.code-line.same {
  background: var(--sj-primary-soft);
}
.code-no {
  flex: none;
  width: 44px;
  padding-right: 8px;
  text-align: right;
  color: var(--sj-text-3);
  user-select: none;
}
.code-line.same .code-no {
  box-shadow: inset 3px 0 0 var(--sj-primary);
}
.code-text {
  padding-right: 12px;
  white-space: pre;
  tab-size: 4;
  color: var(--sj-text);
}
.legend {
  float: left;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  line-height: 32px;
  font-size: 12.5px;
  color: var(--sj-text-2);
}
.swatch {
  width: 14px;
  height: 14px;
  background: var(--sj-primary-soft);
  box-shadow: inset 3px 0 0 var(--sj-primary);
}
</style>
