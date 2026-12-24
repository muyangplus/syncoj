/**
 * 写剪贴板。写不进去就抛错，由调用方提示手动复制。
 *
 * 管理端多半是局域网里的 http 地址，浏览器在那里不给 `navigator.clipboard`，
 * 这时退回到「选中一个文本框再执行复制」。
 */
export async function writeClipboard(text: string): Promise<void> {
  if (navigator.clipboard) {
    await navigator.clipboard.writeText(text)
    return
  }
  const active = document.activeElement as HTMLElement | null
  // 对话框会把焦点抢回自己里面，文本框要放进当前这个对话框才选得中
  const host = active?.closest('[role="dialog"]') ?? document.body
  const area = document.createElement('textarea')
  area.value = text
  area.readOnly = true
  area.style.cssText = 'position:fixed;top:0;left:0;opacity:0;pointer-events:none'
  host.appendChild(area)
  try {
    area.focus({ preventScroll: true })
    area.select()
    if (!document.execCommand('copy')) throw new Error('复制失败')
  } finally {
    area.remove()
    active?.focus({ preventScroll: true })
  }
}
