/**
 * Element Plus 与图标按需打包。
 *
 * 1. 模板里的 `<el-xxx>` 与 `v-loading`：Vue 编译器把它们编成按名字查全局注册表的
 *    `_resolveComponent("el-xxx")` / `_resolveDirective("loading")`，这里换成直接 import。
 *    没有这一步就得 `app.use(ElementPlus)`，整个组件库都进首屏。
 *    写错的组件名在构建时报错（该名字没有导出）。
 * 2. 图标：页面里大量是 `:is="icon"`，名字是运行时的字符串，只能全局注册。
 *    `virtual:used-icons` 只导出源码里出现过名字的那些。扫描宁多勿少：
 *    `<Name` 与引号里的 `Name` 只要是图标名就算用到。开发模式下导出全部，新用一个图标不必重启。
 */

import { readFileSync, readdirSync, statSync } from 'node:fs'
import { createRequire } from 'node:module'
import { join } from 'node:path'

const VIRTUAL_ID = 'virtual:used-icons'
const RESOLVED_ID = '\0' + VIRTUAL_ID
const ICONS = '@element-plus/icons-vue'

const camelize = (name) => name.replace(/(^|-)([a-z])/g, (_m, _dash, letter) => letter.toUpperCase())

function sources(dir, out = []) {
  for (const name of readdirSync(dir)) {
    const full = join(dir, name)
    if (statSync(full).isDirectory()) sources(full, out)
    else if (/\.(vue|ts)$/.test(name) && !name.endsWith('.d.ts')) out.push(full)
  }
  return out
}

/** `src/` 里用到的图标名，按字母序。 */
export function usedIcons(srcDir, known) {
  const used = new Set()
  for (const file of sources(srcDir)) {
    for (const match of readFileSync(file, 'utf8').matchAll(/[<'"`]([A-Z][A-Za-z0-9]*)/g)) {
      if (known.has(match[1])) used.add(match[1])
    }
  }
  return [...used].sort()
}

export function elementOnDemand({ srcDir }) {
  let build = false
  return {
    name: 'syncoj-element-on-demand',
    configResolved(config) {
      build = config.command === 'build'
    },
    resolveId(id) {
      return id === VIRTUAL_ID ? RESOLVED_ID : undefined
    },
    load(id) {
      if (id !== RESOLVED_ID) return undefined
      if (!build) return `export * from '${ICONS}'`
      const known = new Set(Object.keys(createRequire(import.meta.url)(ICONS)))
      return `export { ${usedIcons(srcDir, known).join(', ')} } from '${ICONS}'`
    },
    transform(code, id) {
      if (!/\.vue($|\?)/.test(id)) return undefined
      const names = new Set()
      const next = code
        .replace(/_resolveComponent\("(el-[a-z-]+)"\)/g, (_m, tag) => {
          names.add(camelize(tag))
          return `__${camelize(tag)}`
        })
        .replace(/_resolveDirective\("loading"\)/g, () => {
          names.add('ElLoadingDirective')
          return '__ElLoadingDirective'
        })
      if (!names.size) return undefined
      const imports = [...names].map((name) => `${name} as __${name}`).join(', ')
      return { code: `${next}\nimport { ${imports} } from 'element-plus'\n`, map: null }
    },
  }
}
