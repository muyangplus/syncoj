/// <reference types="vite/client" />

declare module '*.vue' {
  import type { DefineComponent } from 'vue'
  const component: DefineComponent<{}, {}, any>
  export default component
}

/** 源码里用到的 Element Plus 图标（scripts/element-plugin.mjs 生成） */
declare module 'virtual:used-icons' {
  import type { Component } from 'vue'
  const icons: Record<string, Component>
  export = icons
}

/** 构建时由 vite.config.ts 从 package.json 注入的版本号 */
declare const __APP_VERSION__: string
