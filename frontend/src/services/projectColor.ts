/** 项目配色的唯一来源。
 *
 * 原型（docs/prototype/v4-ui/js/data.js）给每个项目**写死**一个颜色，
 * 卡片左侧色条（utils.js:40）与项目页完成度环（views/projects.js:18）都用它 ——
 * 语义是「颜色标识项目归属，同项目永远同色」。
 *
 * 我们库里没有颜色字段，此前各页面用「项目在列表里的下标」取色，
 * 导致项目增删、重排、乃至项目页切换筛选都会变色（同一项目两个颜色）。
 * 这里改成按 **项目 id 稳定派生**：同 id 永远同色，与顺序/筛选无关。
 * （若将来要做「可手选项目色」，把色值落库、本函数读库值即可，调用方不用改。）
 */
export const PROJ_COLORS = [
  'var(--sky)',
  'var(--mint)',
  'var(--taro)',
  'var(--warn)',
  'var(--pink)',
  'var(--ok)',
]

/** 未归类 / 无项目时的回落色（原型 utils.js:4 `proj()` 同语义） */
export const PROJ_COLOR_FALLBACK = 'var(--border2)'

/** 按项目 id 稳定取色（FNV 风格小哈希，纯函数、可预测） */
export function projColorOf(projectId: string | null | undefined): string {
  if (!projectId) return PROJ_COLOR_FALLBACK
  let h = 2166136261
  for (let i = 0; i < projectId.length; i += 1) {
    h ^= projectId.charCodeAt(i)
    h = Math.imul(h, 16777619) >>> 0
  }
  return PROJ_COLORS[h % PROJ_COLORS.length]
}
