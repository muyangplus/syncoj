/**
 * 编译参数里的 C++ 标准与优化级别（§12.21）。库里仍是一串参数，界面把这两项拆出来单独选。
 */
interface FlagOption {
  value: string
  label: string
}

/** 空值 = 不写进参数，用评测机的默认命令 */
export const CPP_STANDARDS: FlagOption[] = [
  { value: '', label: 'C++14（默认）' },
  { value: '-std=c++11', label: 'C++11' },
  { value: '-std=c++17', label: 'C++17' },
  { value: '-std=c++20', label: 'C++20' },
  { value: '-std=c++23', label: 'C++23' },
]

export const OPTIMIZATIONS: FlagOption[] = [
  { value: '', label: 'O2（默认）' },
  { value: '-O0', label: '不开优化' },
  { value: '-O3', label: 'O3' },
]

/** 题目上已有、列表里没有的写法（如导入来的 `-std=gnu++17`）原样列出来，免得一保存就丢 */
export function withCurrent(options: FlagOption[], value: string): FlagOption[] {
  if (options.some((item) => item.value === value)) return options
  return [...options, { value, label: value.replace(/^-(std=)?/, '') }]
}

/** 同一类写了几个时编译器取最后一个，这里也一样 */
export function splitFlags(raw: string): { std: string; optimization: string; other: string } {
  let std = ''
  let optimization = ''
  const other: string[] = []
  for (const flag of raw.split(/\s+/).filter(Boolean)) {
    if (/^-std=(c|gnu)\+\+/.test(flag)) std = flag
    else if (/^-O/.test(flag)) optimization = flag
    else other.push(flag)
  }
  return { std, optimization, other: other.join(' ') }
}

export function joinFlags(std: string, optimization: string, other: string): string {
  return [std, optimization, ...other.split(/\s+/)].filter(Boolean).join(' ')
}
