import { computed, nextTick, ref, watch } from 'vue'

/** 存储键与判定规则在 index.html 的首屏脚本里还有一份，改这里时一起改。 */
const KEY = 'syncoj.theme'

/** 用户的选择；`system` 不落存储，等于没选过。 */
export type ThemeMode = 'light' | 'dark' | 'system'

function readMode(): ThemeMode {
  try {
    const saved = window.localStorage.getItem(KEY)
    if (saved === 'light' || saved === 'dark') return saved
  } catch {
    /* 隐私模式 */
  }
  return 'system'
}

const media = window.matchMedia?.('(prefers-color-scheme: dark)')
const systemDark = ref(media?.matches ?? false)
media?.addEventListener?.('change', (event) => {
  systemDark.value = event.matches
})

const mode = ref<ThemeMode>(readMode())

/** 实际生效的明暗。 */
const theme = computed<'light' | 'dark'>(() => {
  if (mode.value !== 'system') return mode.value
  return systemDark.value ? 'dark' : 'light'
})

watch(
  theme,
  (value) => document.documentElement.classList.toggle('dark', value === 'dark'),
  { immediate: true, flush: 'sync' },
)

// 另一个标签页改了选择，这里跟上（key 为 null 是整个存储被清空）
window.addEventListener('storage', (event) => {
  if (event.key === KEY || event.key === null) mode.value = readMode()
})

interface ViewTransitionDocument {
  startViewTransition?: (update: () => Promise<void>) => { ready: Promise<void> }
}

/** 新主题从 `origin`（点的那个按钮）铺开。浏览器不支持、或用户要求减弱动态效果时直接切。 */
function reveal(value: ThemeMode, origin: HTMLElement): void {
  const doc = document as unknown as ViewTransitionDocument
  const before = theme.value
  const after = value === 'system' ? (systemDark.value ? 'dark' : 'light') : value
  const still = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
  if (!doc.startViewTransition || still || before === after) {
    mode.value = value
    return
  }
  const box = origin.getBoundingClientRect()
  const x = box.left + box.width / 2
  const y = box.top + box.height / 2
  const radius = Math.hypot(Math.max(x, window.innerWidth - x), Math.max(y, window.innerHeight - y))
  const transition = doc.startViewTransition(async () => {
    mode.value = value
    await nextTick()
  })
  transition.ready
    .then(() => {
      document.documentElement.animate(
        { clipPath: [`circle(0 at ${x}px ${y}px)`, `circle(${radius}px at ${x}px ${y}px)`] },
        { duration: 420, easing: 'ease-out', pseudoElement: '::view-transition-new(root)' },
      )
    })
    .catch(() => undefined) // 动画没起来（例如标签页在后台）：主题已经切好了
}

function setMode(value: ThemeMode, origin?: HTMLElement | null): void {
  if (origin) reveal(value, origin)
  else mode.value = value
  try {
    if (value === 'system') window.localStorage.removeItem(KEY)
    else window.localStorage.setItem(KEY, value)
  } catch {
    /* 隐私模式 */
  }
}

/** 明暗主题：默认跟随系统，也可固定为浅色或深色。 */
export function useTheme() {
  return { mode, theme, setMode }
}
