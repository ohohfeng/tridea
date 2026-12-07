/**
 * AI/agent 写的正文，统一在这里渲染成 markdown。
 *
 * 共用渲染入口的原因：任务与建议正文可包含 Markdown，直接输出纯文本会显示标记。
 * 支持的内容包括粗体、行内代码、代码块、表格与列表。
 * task.detail 与 insight.rationale 均可能携带这些格式，
 * 因此详情页和卡片预览需使用同一套 Markdown 规则，
 * 避免将 `**加粗示例**` 等内容按普通字符串呈现。
 *
 * 为什么是共用组件而不是在各页各写一遍：
 *   prose 类名清单原本只存在于 SpecPage，若各页再抄一份，就会出现第三例「同一套口径各写各的」
 *   （前两例：侧栏徽标/今日统计卡的计数口径、InsightsPage 的 isPending 口径）。
 *   故 PROSE_CLASSES 为**单一来源**，所有渲染点都从这里取。
 *
 * 依赖：只用仓库里已有的 react-markdown + remark-gfm（**不引新依赖**）。
 * react-markdown 默认不渲染原始 HTML → 天然免疫 agent 正文里的 <script> 注入。
 */
import React from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

/** prose 主题类。颜色一律走 CSS 变量，三套主题（马卡龙/深色/极简）自动跟随。 */
export const PROSE_CLASSES = `prose prose-sm max-w-none
  break-words [overflow-wrap:anywhere]
  prose-headings:text-[var(--text)] prose-headings:font-semibold
  prose-p:text-[var(--text)] prose-p:leading-relaxed
  prose-li:text-[var(--text)]
  prose-strong:text-[var(--text)]
  prose-a:text-[var(--accent-ink)] prose-a:no-underline hover:prose-a:underline prose-a:[overflow-wrap:anywhere] prose-a:break-all
  prose-code:text-[var(--accent-ink)] prose-code:bg-[var(--surface2)] prose-code:px-1 prose-code:py-0.5 prose-code:rounded
  prose-pre:bg-[var(--surface2)] prose-pre:border prose-pre:border-[var(--border)]
  prose-hr:border-[var(--border)]
  prose-table:border prose-table:border-[var(--border)]
  prose-thead:border-b prose-thead:border-[var(--border)]
  prose-th:text-[var(--text)] prose-th:px-3 prose-th:py-2 prose-th:bg-[var(--surface2)]
  prose-td:border prose-td:border-[var(--border)] prose-td:px-3 prose-td:py-2
  prose-tr:border-b prose-tr:border-[var(--border)]`

/** 卡片/条目内的紧凑版：压掉 prose 默认的大段间距，否则小卡片会被撑开、与相邻元素脱节。 */
export const PROSE_COMPACT = `prose-p:my-1 prose-ul:my-1 prose-ol:my-1 prose-li:my-0.5
  /* AI 写正文习惯「一行一个 · 事实」用单个换行：markdown 把软换行当空格，不开 pre-line 会糊成一坨 */
  prose-p:whitespace-pre-line prose-li:whitespace-pre-line
  prose-pre:my-2 prose-headings:mt-3 prose-headings:mb-1 prose-table:my-2`

/**
 * 容错插件：CommonMark 的 flanking 规则下，`**` 紧跟汉字、后面又紧跟标点时**不算合法的强调起始符**，
 * 这类文本会原样显示 `**`，例如以下合成格式样本：
 *   `请查看**"演示说明"中的要点**——再继续操作`
 * 试过的错方案，别再走一遍：① 在 `**` 后插零宽空格（U+200B）—— remark 的分隔符判定仍不认；
 * ② 把标点前后当普通文本处理 —— 都不行。
 * 正解：在 **AST 层**把 text 节点里残留的 `**X**` 直接配成 `strong` 节点，绕开 flanking 规则。
 * 只处理 text 节点 ⇒ 行内代码/代码块（inlineCode / code 节点）里的 `**` 一个字都不动。
 */
function remarkFixBold() {
  return (tree: MdNode) => {
    const walk = (node: MdNode) => {
      if (!node || !Array.isArray(node.children)) return
      const kids: MdNode[] = []
      for (const child of node.children) {
        if (child.type === 'text' && typeof child.value === 'string' && child.value.includes('**')) {
          const parts = child.value.split(/\*\*([^\s][\s\S]*?[^\s]|[^\s])\*\*/g)
          parts.forEach((part, i) => {
            if (i % 2 === 0) { if (part) kids.push({ type: 'text', value: part }) }
            else kids.push({ type: 'strong', children: [{ type: 'text', value: part }] })
          })
        } else { walk(child); kids.push(child) }
      }
      node.children = kids
    }
    walk(tree)
  }
}

interface MdNode {
  type?: string
  value?: string
  children?: MdNode[]
}
/** 行内映射：一律返回 fragment，不留块级节点 */
const Frag = ({ children }: { children?: React.ReactNode }) => <>{children}</>
const INLINE_COMPONENTS = {
  p: Frag,
  h1: Frag, h2: Frag, h3: Frag, h4: Frag, h5: Frag, h6: Frag,
  pre: Frag, blockquote: Frag, table: Frag, thead: Frag, tbody: Frag, tr: Frag, th: Frag,
  li: Frag,
  ul: ({ children }: { children?: React.ReactNode }) => (
    <>{React.Children.map(children, (c, i) => <span key={i}>· {c}</span>)}</>
  ),
  ol: ({ children }: { children?: React.ReactNode }) => (
    <>{React.Children.map(children, (c, i) => <span key={i}>{i + 1}. {c}</span>)}</>
  ),
  td: ({ children }: { children?: React.ReactNode }) => <>{children} </>,
  /* 行内代码要与块级版长得一样（底色 + accent 字色），否则列表里代码看不出是代码 */
  code: ({ children }: { children?: React.ReactNode }) => (
    <code className="px-1 py-0.5 rounded" style={{ background: 'var(--surface2)', color: 'var(--accent-ink)' }}>{children}</code>
  ),
  hr: () => <span className="opacity-40">—</span>,
}
export default function Markdown({
  children,
  compact = false,
  className = '',
}: {
  children: string
  /** 在卡片/列表条目里用（紧凑间距）；整页正文（如 Spec）不用 */
  compact?: boolean
  className?: string
}) {
  return (
    <div className={`${PROSE_CLASSES}${compact ? ' ' + PROSE_COMPACT : ''}${className ? ' ' + className : ''}`}>
      <ReactMarkdown remarkPlugins={[remarkGfm, remarkFixBold]}>{children}</ReactMarkdown>
    </div>
  )
}

/**
 * 行内版：**只输出行内元素**（不产生任何块级包裹节点）。给「预览态」用 —— 外面已经有容器、
 * 且容器上挂着按行计数的截断（漂流瓶列表 `.bottle-clamp` 是 `display:-webkit-inline-box` +
 * `-webkit-line-clamp:8`，删除确认预览是 `line-clamp-2`）。块级子元素会破坏这类截断，
 * 所以这里把标题/列表/表格/代码块退化成文本流：只保证「不再看到 `**` 和反引号」。
 * 完整结构（表格、代码块、列表缩进）由详情/墙页的块级 <Markdown> 负责。
 */
export function MarkdownInline({ children }: { children: string }) {
  return (
    <ReactMarkdown remarkPlugins={[remarkGfm, remarkFixBold]} components={INLINE_COMPONENTS}>
      {children}
    </ReactMarkdown>
  )
}
