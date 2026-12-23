import type { Router } from 'vue-router'

const idle: (task: () => void) => number =
  typeof window.requestIdleCallback === 'function'
    ? (task) => window.requestIdleCallback(task, { timeout: 3000 })
    : (task) => window.setTimeout(task, 300)
const cancelIdle: (handle: number) => void =
  typeof window.cancelIdleCallback === 'function'
    ? (handle) => window.cancelIdleCallback(handle)
    : (handle) => window.clearTimeout(handle)

/**
 * 空闲时逐个加载这些页面的代码分块（一次一个，不与正在用的页面抢带宽）。
 * 返回停止函数。取不到就算了：真点进去时路由会再取一次，并走它自己的失败处理。
 */
export function prefetchPages(router: Router, names: string[]): () => void {
  const loaders = names.flatMap((name) => {
    const page = router.getRoutes().find((route) => route.name === name)?.components?.default
    // 还没加载过的懒加载页面是个函数，加载过的已被路由换成组件对象
    return typeof page === 'function' ? [page as () => Promise<unknown>] : []
  })
  let stopped = false
  let handle = 0

  function next(): void {
    const loader = loaders.shift()
    if (!loader || stopped) return
    handle = idle(() => {
      void loader()
        .catch(() => {
          loaders.length = 0 // 服务端多半在重启或刚更新过，别接着撞
        })
        .finally(next)
    })
  }

  const starter = window.setTimeout(next, 1500)
  return () => {
    stopped = true
    window.clearTimeout(starter)
    cancelIdle(handle)
  }
}
