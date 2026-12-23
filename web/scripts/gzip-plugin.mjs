/**
 * 构建时给 dist/assets 下的文本产物各写一份 `.gz`，由服务端直接发给支持 gzip 的浏览器
 * （server/syncoj_server/main.py 的 _HashedAssets）。压缩只在构建时做一次，运行时不占 CPU。
 */

import { readFileSync, readdirSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { gzipSync } from 'node:zlib'

const TEXT = /\.(js|css|txt|svg|json)$/
/** 太小的文件压了也省不下一个数据包 */
const MIN_BYTES = 1024

export function gzipAssets() {
  let dir = ''
  return {
    name: 'syncoj-gzip-assets',
    apply: 'build',
    configResolved(config) {
      dir = join(config.root, config.build.outDir, config.build.assetsDir)
    },
    closeBundle() {
      for (const name of readdirSync(dir)) {
        if (!TEXT.test(name)) continue
        const data = readFileSync(join(dir, name))
        if (data.length >= MIN_BYTES) writeFileSync(join(dir, `${name}.gz`), gzipSync(data, { level: 9 }))
      }
    },
  }
}
