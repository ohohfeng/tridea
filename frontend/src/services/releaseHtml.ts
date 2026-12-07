/**
 * 上游 release 正文的**渲染前消毒**（E53/task-53）。
 *
 * 问题：GitHub release 正文可混合 Markdown 与原始 HTML，
 * 例如通用格式 `<h3>小节标题</h3>`。本仓的 `<Markdown>`
 * 使用 react-markdown 9 且没有 `rehype-raw`，因此原始 HTML 会转义为纯文本。
 * 直接渲染这类正文时，页面会显示 `<h3 …>` 等标记，需要在渲染前转换。
 * 后端刻意不洗正文（存 release 原文、截断 ≤4000）⇒ 修在渲染侧。
 *
 * ## 机制（**两层**，且不引新依赖）
 * 1. **本模块**：HTML → markdown。只认**白名单标签**；属性**一律丢弃**，仅 `a@href` / `img@src`
 *    按**协议白名单**（http/https/mailto，以及 `a` 的 `#锚点`）取值。产物交给既有 `<Markdown>`。
 * 2. **react-markdown 默认行为兜底**：容器里没有 `rehype-raw` ⇒ 任何漏网的 `<` 只会被**转义成
 *    文本**（探针实测），永远不会变成 DOM 节点；链接协议另有它自带的 `urlTransform` 再拦一次
 *    （实测 `[x](javascript:alert(1))` → `<a href="">`）。
 *
 * ⇒ **全程无 `dangerouslySetInnerHTML`**（全仓 grep 为 0），原始 HTML **从不**进 DOM。
 *
 * ## 三条不能破的约束（都有对应断言）
 * - **不可信内容**：属性丢弃 + 协议白名单 ⇒ `on*` / `style` / `srcdoc` / `data:` / `javascript:`
 *   **连表达的机会都没有**；`script/style/iframe/...` 连**内容**一起丢。
 * - **不误伤尖括号占位符**：`<your-key>` / `<openai-key>`（不在任何标签集合里）**原样保留**
 *   —— 只有"已知 HTML 标签名"才会被当标签处理。
 * - **代码区一个字符不动**：先切出 fenced / 行内代码再处理。
 *
 * 已知简化（够用且不装）：嵌套列表按**扁平**渲染（不追求缩进保真）；`<table>` 转 GFM 管道表；
 * 未闭合标签按"吃到末尾"容错。
 */

interface Attrs { [k: string]: string }

/** 白名单标签 → markdown。`inner` 是**已渲染好的内层 markdown**。 */
const RENDER: Record<string, (inner: string, attrs: Attrs) => string> = {
  h1: (i) => `\n\n#### ${i.trim()}\n\n`,
  h2: (i) => `\n\n#### ${i.trim()}\n\n`,
  h3: (i) => `\n\n##### ${i.trim()}\n\n`,
  h4: (i) => `\n\n##### ${i.trim()}\n\n`,
  h5: (i) => `\n\n##### ${i.trim()}\n\n`,
  h6: (i) => `\n\n##### ${i.trim()}\n\n`,
  p: (i) => `\n\n${i.trim()}\n\n`,
  div: (i) => `\n\n${i.trim()}\n\n`,
  section: (i) => `\n\n${i.trim()}\n\n`,
  article: (i) => `\n\n${i.trim()}\n\n`,
  details: (i) => `\n\n${i.trim()}\n\n`,
  summary: (i) => `\n\n**${i.trim()}**\n\n`,
  span: (i) => i,
  strong: (i) => `**${i}**`,
  b: (i) => `**${i}**`,
  em: (i) => `*${i}*`,
  i: (i) => `*${i}*`,
  del: (i) => `~~${i}~~`,
  s: (i) => `~~${i}~~`,
  ins: (i) => `_${i}_`,
  u: (i) => `_${i}_`,
  kbd: (i) => `\`${i}\``,
  samp: (i) => `\`${i}\``,
  sub: (i) => i,
  sup: (i) => i,
  blockquote: (i) => `\n\n${i.trim().split('\n').map((l) => `> ${l}`).join('\n')}\n\n`,
  pre: (i) => `\n\n\`\`\`\n${i.replace(/\n+$/, '')}\n\`\`\`\n\n`,
  code: (i) => (i.includes('\n') ? `\n\n\`\`\`\n${i.replace(/\n+$/, '')}\n\`\`\`\n\n` : `\`${i}\``),
  /* 列表：`li` 产出占位符，`ul`/`ol` 各自把占位符改写成项目符号或序号（与嵌套深度无关） */
  li: (i) => `\u0001LI\u0001${i.trim()}\n`,
  ul: (i) => `\n\n${i.replace(/\u0001LI\u0001/g, '- ').trim()}\n\n`,
  ol: (i) => {
    let k = 0
    return `\n\n${i.replace(/\u0001LI\u0001/g, () => `${(k += 1)}. `).trim()}\n\n`
  },
  dl: (i) => `\n\n${i.trim()}\n\n`,
  dt: (i) => `\n\n**${i.trim()}**\n`,
  dd: (i) => `\n- ${i.trim()}\n`,
  /* 表格：单元格用 \u0001 前缀分隔，`tr` 组装成 GFM 管道行（首行后补分隔线） */
  th: (i) => `\u0001${i}`,
  td: (i) => `\u0001${i}`,
  tr: (i) => {
    const cells = i.split('\u0001').slice(1).map((c) => c.replace(/[\n|]/g, ' ').trim())
    return `\n|${cells.map((c) => ` ${c} `).join('|')}|\n|${cells.map(() => ' --- ').join('|')}|`
  },
  table: (i) => `\n\n${i.trim()}\n\n`,
  thead: (i) => i,
  tbody: (i) => i,
  tfoot: (i) => i,
  caption: (i) => `\n\n*${i.trim()}*\n\n`,
  figure: (i) => `\n\n${i.trim()}\n\n`,
  figcaption: (i) => `\n\n*${i.trim()}*\n\n`,
  a: (i, attrs) => {
    const href = safeUrl(attrs.href, true)
    // 协议不在白名单（javascript: / data: / vbscript: …）⇒ 只留文字，**不留链接**
    return href ? `[${i.trim() || href}](${href})` : i
  },
  img: (_i, attrs) => {
    const src = safeUrl(attrs.src, false)
    return src ? `![${attrs.alt || '图片'}](${src})` : ''
  },
  br: () => '  \n',
  hr: () => '\n\n---\n\n',
  wbr: () => '',
  html: (i) => i, head: () => '', body: (i) => i, title: () => '', main: (i) => i,
  nav: (i) => i, header: (i) => i, footer: (i) => i, aside: (i) => i, label: (i) => i,
  abbr: (i) => i, cite: (i) => `*${i}*`, q: (i) => `“${i}”`, var: (i) => `\`${i}\``,
  mark: (i) => i, small: (i) => i, big: (i) => i, time: (i) => i, output: (i) => i,
  progress: (i) => i, meter: (i) => i, fieldset: (i) => i, legend: (i) => `\n\n**${i.trim()}**\n`,
  picture: (i) => i, ruby: (i) => i, rt: () => '', rp: () => '', bdi: (i) => i, bdo: (i) => i,
  center: (i) => `\n\n${i.trim()}\n\n`, font: (i) => i, col: () => '', colgroup: (i) => i,
  menu: (i) => `\n\n${i.trim()}\n\n`, dir: (i) => `\n\n${i.trim()}\n\n`,
}

/** 连**内容**一起丢的标签（不可信内容里的脚本 / 样式 / 嵌入对象 / 表单）。 */
const DROP_WITH_CONTENT = new Set([
  'script', 'style', 'iframe', 'object', 'embed', 'noscript', 'template', 'svg', 'math',
  'form', 'input', 'textarea', 'select', 'option', 'button', 'link', 'meta', 'base',
  'audio', 'video', 'source', 'track', 'canvas', 'portal', 'frame', 'frameset', 'applet',
])

/** 无内容标签（不会配对闭合）。 */
const VOID = new Set(['br', 'hr', 'img', 'wbr', 'input', 'source', 'track', 'col', 'link', 'meta', 'base'])

/** 已知 HTML 标签名（**只有**这些会被当标签；不在其中的 `<…>` **原样保留**）。 */
const KNOWN = new Set([...Object.keys(RENDER), ...DROP_WITH_CONTENT])

type Token =
  | { kind: 'text'; text: string }
  | { kind: 'open'; name: string; attrs: Attrs; selfClosing: boolean }
  | { kind: 'close'; name: string }

/**
 * 协议白名单。`allowHash` 只给 `a`：`#anchor`（release 正文里的中/英跳转）保留原样，
 * 由**弹窗上的点击委托**拦掉导航 —— 本应用是 **HashRouter**，`#cn-…` 会被当成路由！
 */
function safeUrl(raw: string | undefined, allowHash: boolean): string | null {
  if (!raw) return null
  const v = raw.trim().replace(/[\u0000-\u001f\u007f<>"'`]/g, '')
  if (!v) return null
  if (allowHash && v.startsWith('#')) return v
  if (/^https?:\/\//i.test(v)) return v
  if (/^mailto:[^\s]+$/i.test(v)) return v
  return null
}

/** 只取 href / src / alt —— 其余属性（含 `on*`、`style`）**根本不进内存**。 */
function parseAttrs(raw: string): Attrs {
  const out: Attrs = {}
  for (const m of raw.matchAll(/([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*("([^"]*)"|'([^']*)'|([^\s"'>]+))/g)) {
    const name = m[1].toLowerCase()
    if (name === 'href' || name === 'src' || name === 'alt') out[name] = m[3] ?? m[4] ?? m[5] ?? ''
  }
  return out
}

/** 找标签的 `>`：**要跳过引号内的 `>`**（属性值里可能塞 `<script>` / `>`，例如 `href="data:text/html,<script>…"`）。 */
function findTagEnd(src: string, lt: number): number {
  let i = lt + 1
  let quote = ''
  while (i < src.length) {
    const ch = src[i]
    if (quote) { if (ch === quote) quote = '' }
    else if (ch === '"' || ch === "'") quote = ch
    else if (ch === '>') return i
    i += 1
  }
  return -1
}

/** 词法：注释整段丢；未知标签原样当文本；已知标签产 open/close token。 */
function tokenize(src: string): Token[] {
  const tokens: Token[] = []
  const push = (t: Token) => { if (t.kind !== 'text' || t.text) tokens.push(t) }
  let i = 0
  while (i < src.length) {
    const lt = src.indexOf('<', i)
    if (lt < 0) { push({ kind: 'text', text: src.slice(i) }); break }
    push({ kind: 'text', text: src.slice(i, lt) })
    if (src.startsWith('<!--', lt)) {
      const end = src.indexOf('-->', lt + 4)
      i = end < 0 ? src.length : end + 3
      continue
    }
    const gt = findTagEnd(src, lt)
    if (gt < 0) { push({ kind: 'text', text: src.slice(lt) }); break }
    const rawTag = src.slice(lt + 1, gt)
    const m = /^(\/?)\s*([a-zA-Z][a-zA-Z0-9-]*)/.exec(rawTag)
    const name = m ? m[2].toLowerCase() : ''
    if (!m || !KNOWN.has(name)) {                       // 未知 ⇒ **原样保留**（`<your-key>` 走这里）
      push({ kind: 'text', text: src.slice(lt, gt + 1) })
      i = gt + 1
      continue
    }
    i = gt + 1
    if (m[1] === '/') push({ kind: 'close', name })
    else push({ kind: 'open', name, attrs: parseAttrs(rawTag), selfClosing: VOID.has(name) || /\/\s*$/.test(rawTag) })
  }
  return tokens
}

/** 跳过某个"丢弃型"标签的整段内容（含嵌套同名）。 */
function skipElement(tokens: Token[], from: number, name: string): number {
  let i = from
  let depth = 1
  while (i < tokens.length) {
    const t = tokens[i]
    if (t.kind === 'open' && t.name === name && !t.selfClosing) depth += 1
    else if (t.kind === 'close' && t.name === name) { depth -= 1; if (depth === 0) return i + 1 }
    i += 1
  }
  return tokens.length
}

/** 递归渲染：把 open…close 之间的内容折叠成 markdown。 */
function renderRange(tokens: Token[], from: number, closeName: string | null): { md: string; next: number } {
  let md = ''
  let i = from
  while (i < tokens.length) {
    const t = tokens[i]
    if (t.kind === 'text') { md += t.text; i += 1; continue }
    if (t.kind === 'close') {
      if (closeName && t.name === closeName) return { md, next: i + 1 }
      i += 1; continue                                   // 孤立闭合：忽略
    }
    if (DROP_WITH_CONTENT.has(t.name)) { i = skipElement(tokens, i + 1, t.name); continue }
    const fn = RENDER[t.name]
    if (!fn) { i += 1; continue }
    if (t.selfClosing) { md += fn('', t.attrs); i += 1; continue }
    const inner = renderRange(tokens, i + 1, t.name)
    md += fn(inner.md, t.attrs)
    i = inner.next
  }
  return { md, next: i }                                 // 未闭合：容错吃到底
}

/**
 * 把「markdown + 内嵌 HTML」的 release 正文转成**纯 markdown**（原始 HTML 一个都不留）。
 * 纯函数：无副作用、无 IO，可直接单测。
 */
export function releaseHtmlToMarkdown(input: string): string {
  if (!input) return ''
  const src = input.replace(/\r\n?/g, '\n')

  // ① 先把代码区整段切出来（fenced 优先，再行内），避免里面的 `<...>` 被当标签
  const vault: string[] = []
  const stash = (s: string) => `\u0002${vault.push(s) - 1}\u0002`
  let work = src.replace(/^([ \t]*)(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:\n\1\2[^\n]*|$)/gm, (m) => stash(m))
  work = work.replace(/`[^`\n]*`/g, (m) => stash(m))

  // ② + ③ 词法 → 递归渲染 → 还原代码区
  const md = renderRange(tokenize(work), 0, null).md
  const restored = md.replace(/\u0002(\d+)\u0002/g, (_m, d: string) => vault[Number(d)] ?? '')
  return restored
    .replace(/[ \t]+\n/g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .replace(/^\n+/, '')
    .replace(/\s+$/, '')
}

/** 便利导出：给 `<Markdown>` 用的取值函数（调用点保持一行）。 */
export function releaseBodyForMarkdown(body: string | null | undefined): string {
  return releaseHtmlToMarkdown(body || '')
}

/** 取证钩子（不参与渲染）：这段正文里是否含**原始 HTML 标签** —— "改前/改后"对照用。 */
export function looksLikeHtmlBody(body: string | null | undefined): boolean {
  return /<\/?(?:h[1-6]|p|div|ul|ol|li|a|br|hr|strong|em|code|pre|table|tr|td|th|details|summary|img|iframe|script|style)\b[^>]*>/i.test(body || '')
}
