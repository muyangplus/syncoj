<script setup lang="ts">
/** 并排对比一名选手同一个文件的两个版本（§12.17）。没改的长段折叠，点开才画。 */
import { computed, ref, watch } from 'vue'

import { judgingApi } from '@/api'
import type { SourceVersionOut, VersionDiffOut } from '@/api/types'
import { formatTime } from '@/utils/format'

const visible = defineModel<boolean>({ required: true })
const props = defineProps<{
  contestId: number | null
  playerId: number | null
  playerNo: string
  relPath: string | null
  /** 打开时选作「新版」的版本；null = 最新一版 */
  versionId: number | null
}>()

/** 改动上下各留几行没改的 */
const CONTEXT = 3

const versions = ref<SourceVersionOut[]>([])
const baseId = ref<number | null>(null)
const targetId = ref<number | null>(null)
const diff = ref<VersionDiffOut | null>(null)
const loading = ref(false)
const error = ref<string | null>(null)
const expanded = ref(new Set<number>())
let opened = 0
let compared = 0

watch(visible, async (open) => {
  const mine = ++opened
  versions.value = []
  baseId.value = null
  targetId.value = null
  diff.value = null
  error.value = null
  if (!open || !props.contestId || !props.playerId) return
  loading.value = true
  try {
    const all = await judgingApi.versions(props.contestId, props.playerId)
    if (mine !== opened) return
    versions.value = all.filter((item) => item.rel_path === props.relPath)
    const last = versions.value.length - 1
    const found = versions.value.findIndex((item) => item.id === props.versionId)
    // 最早的一版没有更早的可比，就和它的下一版比
    const target = Math.min(Math.max(found < 0 ? last : found, 1), last)
    targetId.value = versions.value[target]?.id ?? null
    baseId.value = versions.value[Math.max(target - 1, 0)]?.id ?? null
  } catch (err) {
    if (mine === opened) error.value = (err as Error).message
  } finally {
    if (mine === opened) loading.value = false
  }
})

watch([baseId, targetId], async ([base, target]) => {
  const mine = ++compared
  diff.value = null
  error.value = null
  expanded.value = new Set()
  if (!props.contestId || !base || !target) return
  loading.value = true
  try {
    const result = await judgingApi.diffVersions(props.contestId, base, target)
    if (mine === compared) diff.value = result
  } catch (err) {
    if (mine === compared) error.value = (err as Error).message
  } finally {
    if (mine === compared) loading.value = false
  }
})

interface Row {
  left: number | null
  right: number | null
  changed: boolean
}
interface Block {
  key: number
  /** 折叠起来的行数；0 = 直接显示 */
  folded: number
  rows: Row[]
}

const blocks = computed<Block[]>(() => {
  const value = diff.value
  if (!value) return []
  const result: Block[] = []
  let left = 0
  let right = 0
  const push = (rows: Row[], folded = false): void => {
    if (rows.length) result.push({ key: result.length, folded: folded ? rows.length : 0, rows })
  }
  const same = (count: number, first: boolean, last: boolean): void => {
    const rows: Row[] = Array.from({ length: count }, (_, i) => ({ left: left + i, right: right + i, changed: false }))
    left += count
    right += count
    const head = first ? 0 : CONTEXT
    const tail = last ? 0 : CONTEXT
    // 只折掉一两行没有意义
    if (count <= head + tail + 2) return push(rows)
    push(rows.slice(0, head))
    push(rows.slice(head, count - tail), true)
    push(rows.slice(count - tail))
  }
  value.changes.forEach((change, index) => {
    same(change.base_start - left, index === 0, false)
    push(
      Array.from({ length: Math.max(change.base_count, change.target_count) }, (_, i) => ({
        left: i < change.base_count ? left + i : null,
        right: i < change.target_count ? right + i : null,
        changed: true,
      })),
    )
    left += change.base_count
    right += change.target_count
  })
  if (value.changes.length) same(value.base_lines.length - left, false, true)
  return result
})

function expand(key: number): void {
  expanded.value = new Set(expanded.value).add(key)
}

function label(version: SourceVersionOut, index: number): string {
  const tags = [version.manual && '补交', version.current && '当前'].filter(Boolean).join('、')
  return `第 ${index + 1} 版 · ${formatTime(version.received_at)}${tags ? `（${tags}）` : ''}`
}

const sameText = computed(() => {
  if (!diff.value || diff.value.changes.length) return ''
  return diff.value.identical ? '两版内容相同' : '只有换行符不同'
})
</script>

<template>
  <el-dialog
    v-model="visible"
    :title="`${playerNo} · ${relPath ?? ''} · 对比版本`"
    width="min(1280px, 96vw)"
    top="5vh"
    append-to-body
  >
    <div class="pickers">
      <el-select v-model="baseId" aria-label="旧版" placeholder="旧版" :disabled="!versions.length">
        <el-option v-for="(item, index) in versions" :key="item.id" :label="label(item, index)" :value="item.id" />
      </el-select>
      <el-select v-model="targetId" aria-label="新版" placeholder="新版" :disabled="!versions.length">
        <el-option v-for="(item, index) in versions" :key="item.id" :label="label(item, index)" :value="item.id" />
      </el-select>
    </div>
    <el-alert v-if="error" type="error" :title="error" :closable="false" show-icon />
    <div v-loading="loading" class="body">
      <template v-if="diff">
        <el-empty v-if="sameText" :description="sameText" :image-size="64" />
        <template v-else>
          <div class="summary">
            <span class="added">+{{ diff.added }} 行</span>
            <span class="removed">−{{ diff.removed }} 行</span>
          </div>
          <div class="code" tabindex="0">
            <template v-for="block in blocks" :key="block.key">
              <button v-if="block.folded && !expanded.has(block.key)" class="fold" type="button" @click="expand(block.key)">
                展开 {{ block.folded }} 行未改动
              </button>
              <template v-else>
                <div v-for="(row, index) in block.rows" :key="index" class="line">
                  <span class="no">{{ row.left === null ? '' : row.left + 1 }}</span>
                  <span
                    class="text"
                    :class="{ 'is-removed': row.changed && row.left !== null, 'is-blank': row.left === null }"
                  >{{ row.left === null ? '' : diff.base_lines[row.left] }}</span>
                  <span class="no">{{ row.right === null ? '' : row.right + 1 }}</span>
                  <span
                    class="text"
                    :class="{ 'is-added': row.changed && row.right !== null, 'is-blank': row.right === null }"
                  >{{ row.right === null ? '' : diff.target_lines[row.right] }}</span>
                </div>
              </template>
            </template>
          </div>
        </template>
      </template>
      <el-empty v-else-if="!loading && !error && !versions.length" description="无代码版本" :image-size="64" />
    </div>
    <template #footer>
      <el-button type="primary" @click="visible = false">关闭</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.pickers {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 10px;
}
.body {
  min-height: 160px;
}
.summary {
  display: flex;
  gap: 12px;
  margin-bottom: 6px;
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
}
.added {
  color: var(--sj-success);
}
.removed {
  color: var(--sj-danger);
}
.code {
  max-height: min(62vh, 720px);
  overflow: auto;
  border: 1px solid var(--sj-border);
  border-radius: var(--sj-radius-sm);
  background: var(--sj-surface);
  font-family: var(--sj-mono);
  font-size: 12px;
  line-height: 18px;
}
.line {
  display: grid;
  grid-template-columns: 44px minmax(0, 1fr) 44px minmax(0, 1fr);
}
.no {
  padding-right: 8px;
  text-align: right;
  color: var(--sj-text-3);
  user-select: none;
}
.text {
  min-height: 18px;
  padding: 0 8px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  tab-size: 4;
  color: var(--sj-text);
}
.text.is-removed {
  background: var(--sj-danger-soft);
  box-shadow: inset 3px 0 0 var(--sj-danger);
}
.text.is-added {
  background: var(--sj-success-soft);
  box-shadow: inset 3px 0 0 var(--sj-success);
}
.text.is-blank {
  background: var(--sj-surface-2);
}
.fold {
  display: block;
  width: 100%;
  padding: 3px 0;
  border: 0;
  background: var(--sj-surface-2);
  color: var(--sj-text-2);
  font: inherit;
  cursor: pointer;
}
.fold:hover {
  color: var(--sj-primary-text);
}
@media (max-width: 760px) {
  .line {
    grid-template-columns: 28px minmax(0, 1fr) 28px minmax(0, 1fr);
  }
  .no {
    padding-right: 4px;
  }
  .text {
    padding: 0 4px;
  }
}
</style>
