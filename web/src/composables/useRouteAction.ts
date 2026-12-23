import { onMounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import type { LocationQuery } from 'vue-router'

import { useContestStore } from '@/stores/contest'

type Handler = (query: LocationQuery) => void

/**
 * 别的页面带 `?do=<动作>` 跳过来时，直接打开对应的弹窗，再把参数从地址里去掉
 * （否则刷新一次又弹一次）。
 *
 * `needsContest` 里的动作等当前场次就绪再执行：整页打开时场次列表是异步取回来的。
 * 挂载之后才执行：弹窗组件靠「从关到开」这一下去取名单、清空表单，
 * 一出生就是开着的弹窗等不到它，名单下拉会是空的。
 */
export function useRouteAction(
  handlers: Record<string, Handler>,
  needsContest: string[] = [],
): void {
  const route = useRoute()
  const router = useRouter()
  const contest = useContestStore()

  function run(): void {
    const action = route.query.do
    if (typeof action !== 'string' || !(action in handlers)) return
    if (needsContest.includes(action) && !contest.current) return
    handlers[action](route.query)
    void router.replace({ query: { ...route.query, do: undefined, problem: undefined } })
  }

  let mounted = false
  onMounted(() => {
    mounted = true
    run()
  })
  watch(
    () => [route.query.do, contest.current?.id],
    () => mounted && run(),
  )
}
