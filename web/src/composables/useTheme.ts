import { computed, ref, watch } from 'vue'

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

function setMode(value: ThemeMode): void {
  mode.value = value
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
