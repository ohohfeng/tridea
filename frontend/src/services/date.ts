// 时区统一（P3 遗留 #1 修复）
// 约定：后端统一存/出 UTC（aware 或补 Z 的 naive）。前端拿到 ISO 文本后用本模块解析，
// 按用户本地时区显示，避免 naive UTC 被 JS 当本地时间解析导致偏 8h（分组/显示错位）。
//
// 兼容后端治理完成前后的过渡：带时区后缀（Z / ±HH:MM）原样解析，否则补 'Z' 当作 UTC。

const TZ_SUFFIX = /[zZ]$|[+-]\d{2}:?\d{2}$/

/** 将后端 UTC 文本解析为 Date（内部始终是 UTC 瞬时，getHours 等按本地时区取值）。 */
export function parseUtc(text: string): Date {
  if (!text) return new Date(NaN)
  const trimmed = text.trim()
  return new Date(TZ_SUFFIX.test(trimmed) ? trimmed : trimmed + 'Z')
}

const pad = (n: number) => String(n).padStart(2, '0')

/** 按本地时区格式化 Date 为 `YYYY-MM-DD HH:mm`。 */
export function fmtLocal(date: Date): string {
  if (isNaN(date.getTime())) return ''
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}
