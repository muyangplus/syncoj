/** 拼 CSV 并触发下载。带逗号、引号、换行的格子会加引号。 */

type Cell = string | number | null | undefined

function escapeCell(value: Cell): string {
  const text = value === null || value === undefined ? '' : String(value)
  return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text
}

export function downloadCsv(filename: string, rows: Cell[][]): void {
  // 加 BOM，否则 Excel 打开中文会乱码
  const text = '\ufeff' + rows.map((row) => row.map(escapeCell).join(',')).join('\r\n')
  const url = URL.createObjectURL(new Blob([text], { type: 'text/csv;charset=utf-8' }))
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.click()
  URL.revokeObjectURL(url)
}
