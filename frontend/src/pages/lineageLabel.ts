/**
 * 谱系**节点标签**的纯函数（卡：渲染层根因修复）—— 零运行时 import，可被 node 直跑守卫。
 *
 * ── 标签长度边界 ──────────────────────────────────────────────────────
 * 旧回退 `n.title || n.note || '(无标题)'` 没有长度上限：空 title 会直接取整段 note。
 * 长 note（如 2000 字填充串）因此可能被整段画成节点标签并遮挡画布。
 * 空标题属于允许的数据形态，回退路径本身必须有明确的截断边界。
 *
 * ── 本模块的口径 ──────────────────────────────────────────────────────────────
 *   1. **title 非空 ⇒ 原样返回**（长度仍由调用点的 truncate 管，保持既有行为不变）；
 *   2. title 为空 ⇒ 从 note 取**首个语义行**：跳过空行 → 剥掉 Markdown 前缀
 *      （`# 标题` / `> 引用` / `- * + 列表` / `1. 有序列表`）→ 折叠空白；
 *   3. 截到 **`NODE_LABEL_MAX = 40` 个字符 + 省略号**（阈值理由见常量注释）；
 *   4. **绝不返回空标签**：剥完仍是空 ⇒ 回退链末端的 `'(无标题)'`。
 *
 * ⚠️ **只作用于标签**：「决策记录」面板的正文仍渲染**完整 Markdown**
 * （LineagePage 里 `<Markdown compact>{sel.note}</Markdown>` 读的是原文，不经过本模块）。
 */

/** 标签上限（字符数）。
 *
 * 为什么是 40：卡片宽 186px、标签字号 11.8px ⇒ 单行约 14–15 个中文字，卡片可容纳 3 行左右；
 * 40 字 ≈ 3 行，正好「看得见足够上下文」又**不会撑破卡片**（旧实现在空标题时会灌进 2000 字）。
 * 比调用点原有的 truncate(…, 30) 略宽：30 常把一句正常的话切在半截，40 更像「标题」。
 */
export const NODE_LABEL_MAX = 40

/** 回退链末端：**绝不返回空标签**。 */
export const NODE_LABEL_EMPTY = '(无标题)'

/** Markdown 行首前缀：标题 / 引用 / 无序列表 / 有序列表。（剥掉后标签更像「标题」而非「符号+正文」） */
const MD_PREFIX_RE = /^(#{1,6}\s+|>\s+|[-*+]\s+|\d+[.)]\s+)/

/** 从一段自由文本取**首个语义行**并截断（返回 '' 表示「没有可用文本」）。 */
export function labelFromText(raw: string | null | undefined, max: number = NODE_LABEL_MAX): string {
  const text = String(raw ?? '')
  if (!text.trim()) return ''
  for (const rawLine of text.split(/\r\n?|\n/)) {
    const stripped = rawLine.trim().replace(MD_PREFIX_RE, '').replace(/\s+/g, ' ').trim()
    if (!stripped) continue
    return stripped.length > max ? stripped.slice(0, max) + '…' : stripped
  }
  return ''
}

/** 节点标签：title 优先，空了才用 note 的首个语义行；两者都空 ⇒ `'(无标题)'`。 */
export function nodeLabel(
  node: { title?: string | null; note?: string | null },
  max: number = NODE_LABEL_MAX,
): string {
  const title = String(node?.title ?? '').trim()
  if (title) return title
  return labelFromText(node?.note, max) || NODE_LABEL_EMPTY
}
