<script setup lang="ts" generic="T">
/**
 * 带分页的表格。
 *
 * 它包住的是每个列表页都会重复的那十几行：`el-table` 的样式参数、选择列、
 * 空状态、分页器。列本身仍然由页面用 `<el-table-column>` 写在自己的
 * `<template #columns>` 里 —— 列是页面最私有的部分，抽象它不是省事而是找麻烦。
 *
 * **选择列的两个属性不是可选项**：
 *
 * * `row-key` —— 没有它，el-table 只能按对象引用认行，而每一轮刷新回来的
 *   都是新对象，勾选会当场消失
 * * `reserve-selection` —— 没有它，翻页或数据被替换时勾选一样会丢
 *
 * 这两条合起来才让"勾 10 个人 → 翻页核对 → 回来批量删"这条真实流程可行。
 */
import { computed } from 'vue'

const props = defineProps<{
  rows: T[]
  rowKey: (row: T) => string | number
  loading?: boolean
  selectable?: boolean
  /** 总条数。分页器用它算页数，**不是** `rows.length`。 */
  total?: number
  page?: number
  pageSize?: number
  /**
   * 数据已经就绪但一条都没有时的说明。
   *
   * 写**下一步做什么**，不要写"暂无数据"：空列表几乎总是"还没做上一件事"
   * （还没签发密钥、还没导名单、还没应用名单），一句"暂无数据"只是把
   * "接下来该点哪里"留给教师自己推。
   */
  emptyText?: string
  /** 空状态的行动按钮文案。给了就显示按钮并 emit `empty-action`。 */
  emptyActionText?: string
  /**
   * 筛选之后为空、但**不过滤**其实有数据时用这句。
   *
   * 两者必须分开：把"筛掉了"说成"没有数据"，教师会去查系统为什么不收代码，
   * 而真正的原因只是筛选框里还留着一个上一位教师输的条件。
   */
  emptyFilteredText?: string
  /** 当前是否处于筛选状态（决定空状态用哪句话）。 */
  filtered?: boolean
  /** 按行加 class（例如风险标注的左边框）。 */
  rowClass?: (row: T) => string
}>()

const emit = defineEmits<{
  'update:page': [number]
  'update:pageSize': [number]
  'selection-change': [T[]]
  'empty-action': []
}>()

const PAGE_SIZES = [20, 50, 100, 200, 500]

/** 条数不到最小一档、又停在第一页时，分页器没有任何可做的事，不占一行。 */
const paginated = computed(
  () =>
    props.total !== undefined &&
    props.pageSize !== undefined &&
    (props.total > PAGE_SIZES[0] || (props.page ?? 1) > 1),
)

/** 只有一页时不给「前往第几页」。 */
const pagerLayout = computed(() =>
  (props.total ?? 0) > (props.pageSize ?? 0)
    ? 'total, sizes, prev, pager, next, jumper'
    : 'total, sizes',
)

function rowClassName(data: { row: T }): string {
  return props.rowClass ? props.rowClass(data.row) : ''
}
</script>

<template>
  <div>
    <el-table
      :data="rows"
      :row-key="rowKey"
      :row-class-name="rowClassName"
      v-loading="loading && rows.length > 0"
      @selection-change="(picked: T[]) => emit('selection-change', picked)"
    >
      <el-table-column v-if="selectable" type="selection" reserve-selection width="44" />
      <slot name="columns" />

      <template #empty>
        <!-- 第一次加载：骨架行，不先闪一下「无数据」 -->
        <div v-if="loading" class="skeleton" aria-busy="true">
          <div v-for="line in 6" :key="line" class="skeleton-row">
            <span class="sj-skeleton" />
            <span class="sj-skeleton" />
            <span class="sj-skeleton" />
            <span class="sj-skeleton" />
          </div>
        </div>
        <div v-else class="empty-block">
          <slot name="empty">
            <p class="empty-text">
              {{ (filtered && emptyFilteredText) || emptyText || '无数据' }}
            </p>
            <el-button
              v-if="emptyActionText && !(filtered && emptyFilteredText)"
              type="primary"
              plain
              @click="emit('empty-action')"
            >
              {{ emptyActionText }}
            </el-button>
          </slot>
        </div>
      </template>
    </el-table>

    <div v-if="paginated" class="pager">
      <el-pagination
        background
        :layout="pagerLayout"
        :total="total ?? 0"
        :current-page="page ?? 1"
        :page-size="pageSize ?? 50"
        :page-sizes="PAGE_SIZES"
        @current-change="(value: number) => emit('update:page', value)"
        @size-change="(value: number) => emit('update:pageSize', value)"
      />
    </div>
  </div>
</template>

<style scoped>
.pager {
  display: flex;
  justify-content: flex-end;
  padding: 12px 16px;
  border-top: 1px solid var(--sj-border);
}

@media (max-width: 760px) {
  .pager :deep(.el-pagination) {
    flex-wrap: wrap;
    justify-content: flex-end;
    row-gap: 8px;
  }
  .pager :deep(.el-pagination__jump) {
    display: none;
  }
}

.skeleton {
  line-height: normal;
}
.skeleton-row {
  display: grid;
  grid-template-columns: 1.2fr 2fr 1.4fr 0.8fr;
  gap: 32px;
  padding: 18px 12px;
}
.skeleton-row + .skeleton-row {
  border-top: 1px solid var(--sj-border);
}
.skeleton-row:nth-child(even) .sj-skeleton {
  width: 72%;
}

.empty-block {
  padding: 32px 0;
}

.empty-text {
  margin: 0 0 12px;
  color: var(--sj-text-3);
}
</style>
