import { useEffect, type ReactNode } from 'react'
import { X } from 'lucide-react'
import Markdown from './Markdown'
import { asConstraintEvidence, asUpstreamEvidence, compareLinkVerdict, splitVersionSource, type Insight } from '../services/api'
import { releaseBodyForMarkdown } from '../services/releaseHtml'
import { parseUtc } from '../services/date'

/** 更新时间 / 检测时间的短格式（与 InsightsPage.fmtTime 同口径，避免两处漂移）。 */
function fmtTime(iso?: string | null): string | null {
  if (!iso) return null
  const d = parseUtc(iso)
  if (isNaN(d.getTime())) return iso
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

/** 外链统一形态（release 页 / compare 页） */
function ExtLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <a href={href} target="_blank" rel="noreferrer" style={{ color: 'var(--accent-ink)', textDecoration: 'none' }}>
      {children}
    </a>
  )
}

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div style={{ display: 'flex', gap: 8, alignItems: 'baseline', fontSize: 12, lineHeight: 1.7 }}>
      <span style={{ color: 'var(--muted)', flex: '0 0 auto', minWidth: 68 }}>{label}</span>
      <span style={{ minWidth: 0, color: 'var(--text)' }}>{children}</span>
    </div>
  )
}

/**
 * 查看详情弹窗承载完整发布正文与理由，卡片只保留摘要。
 *
 * 内容（只读，不写任何数据）：
 * - 更新说明 `latest_body`（markdown）；后端截断过（`latest_body_truncated`）→ **显式提示**
 *   「已截断」+「查看完整更新说明」外链（`latest_html_url`）
 * - compare 链接（本机 ↔ 上游差异）
 * - 完整理由（rationale）—— **已剥掉处置约束那一段**（见 InsightsPage 的精确相等剥除）：
 *   弹窗开着时若不剥，同页就会出现第二份约束原文，「只显示一次」的不变量在任何交互态下都会破。
 *   信息不丢：页面顶部说明条承载原文（这里给一行指路）。
 * - 检测时间（checked_at）
 *
 * 外壳与 RevisionsModal / LineageNoteModal 同款（同遮罩 + .card + 底部操作行），不新造弹窗体系。
 */
export function InsightDetailModal({
  insight,
  rationaleWithoutConstraint,
  constraintStripped,
  evidenceLabels,
  onClose,
}: {
  insight: Insight
  /** 已剥除处置约束段落的理由正文（由页面统一计算，保证与卡面同一判据） */
  rationaleWithoutConstraint: string
  /** 是否真的剥掉了段落 —— 剥掉才显示「约束见页面说明条」的指路行 */
  constraintStripped: boolean
  /** 机读依据的**人读标签**（由页面用同一份 evidenceLabel() 算好；缺省则退化为「依据 N」） */
  evidenceLabels?: string[]
  onClose: () => void
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  const up = insight.evidence.map(asUpstreamEvidence).find((x) => x != null) ?? null
  /* 机读依据按索引逐条保留，默认折叠；标签由页面传入，不复制判据。
     constraint 只显示 key，原文由页面说明条唯一承载。 */
  const evLabels = (evidenceLabels || []).slice()
  const evidenceRaw = insight.evidence.map((ev, i) => {
    const c = asConstraintEvidence(ev)
    return {
      label: evLabels[i] || `依据 ${i + 1}`,
      tip: c
        ? '处置约束 · ' + (c.key || 'constraint') + '（原文见页面顶部说明条 —— 同一段只显示一次）'
        : typeof ev === 'string'
          ? ev
          : JSON.stringify(ev),
      isConstraint: !!c,
    }
  })
  const srcRaw = (up?.local_version_source || '').trim()
  const src = splitVersionSource(srcRaw)
  // 有版本时显示来源主干，缺版本时保留原因。
  const local = (up?.local_version || '').trim()
  const srcShown = !local && src.reason ? src.reason : src.trunk
  const published = fmtTime(up?.latest_published_at)
  const checked = fmtTime(up?.checked_at)
  const body = (up?.latest_body || '').trim()
  // E52/task-52：已决策的历史卡不渲染项目级 compare 链接（判据见 api.ts:compareLinkVerdict）
  const compare = compareLinkVerdict(insight.state, !!up?.latest_compare_url)
  // E53/task-53：release 正文是「markdown + 内嵌原始 HTML」的混合体（GitHub 原文，**不可信外部内容**）。
  // 先做 HTML→markdown 白名单转换（services/releaseHtml.ts），再交给既有的 <Markdown>；
  // 全程没有 dangerouslySetInnerHTML，原始 HTML 从不进 DOM（机制与夹具见 E53 报告）。
  const bodyMd = releaseBodyForMarkdown(body)
  /**
   * 正文里的链接点击**不许把整页导航跑偏**（E53 硬要求）：
   * - `#锚点`：本应用是 **HashRouter** ⇒ `#cn-v0.1.7-alpha.2` 会被当成**路由**跳走。
   *   这里拦掉导航；若弹窗内**恰好**有同名 id 就就地滚动（更无害），否则什么都不做。
   * - `http(s)`：与弹窗其它外链同一约定（新标签页打开），不在当前页把 SPA 顶掉。
   */
  const onBodyClick = (e: React.MouseEvent<HTMLDivElement>) => {
    const a = (e.target as HTMLElement).closest?.('a[href]') as HTMLAnchorElement | null
    if (!a) return
    const href = a.getAttribute('href') || ''
    if (href.startsWith('#')) {
      e.preventDefault()
      e.stopPropagation()
      const id = href.slice(1)
      const el = id ? document.getElementById(id) : null
      if (el) el.scrollIntoView({ block: 'center' })
      return
    }
    if (/^https?:\/\//i.test(href)) {
      e.preventDefault()
      e.stopPropagation()
      window.open(href, '_blank', 'noopener,noreferrer')
    }
  }

  return (
    <div
      onClick={onClose}
      data-insight-detail-mask
      style={{
        position: 'fixed', inset: 0, background: 'rgba(20,16,26,.42)', zIndex: 60,
        display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 20,
      }}
    >
      <div
        className="card"
        data-insight-detail
        onClick={(e) => e.stopPropagation()}
        style={{
          width: '100%', maxWidth: 640, maxHeight: '82vh', overflowY: 'auto',
          background: 'var(--surface-overlay)', border: '1px solid var(--border)', borderRadius: 'var(--radius)',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'flex-start', gap: 8, padding: '18px 20px 4px' }}>
          <div style={{ fontSize: 15, fontWeight: 650, color: 'var(--text)', minWidth: 0, flex: 1 }} data-insight-detail-title>
            {insight.title}
          </div>
          <button className="btn ghost" onClick={onClose} aria-label="关闭详情" data-insight-detail-close style={{ flex: '0 0 auto' }}>
            <X className="w-3.5 h-3.5" />
          </button>
        </div>

        {/* 版本对（与卡面同口径；缺数据如实标注） */}
        {up && (
          <div style={{ padding: '0 20px 8px' }}>
            <Row label="版本">
              <span style={{ fontFamily: 'ui-monospace,Consolas,monospace', fontSize: 11.5 }} data-insight-detail-verpair>
                本机 {up.local_version || '未采集'}
              </span>
              {/* 来源同样按全角括号约定：主干上屏、括号里的"为什么"进 tooltip（与卡面同一实现） */}
              {srcShown ? (
                <span
                  data-insight-detail-src
                  data-insight-detail-src-reason={src.reason ? '1' : '0'}
                  title={`来源：${srcRaw}`}
                  style={{ fontSize: 10.5, marginLeft: 4, color: 'var(--muted)', cursor: 'help' }}
                >
                  （{srcShown}）
                </span>
              ) : null}
              <span style={{ fontFamily: 'ui-monospace,Consolas,monospace', fontSize: 11.5 }}>
                {' → '}上游 {up.latest_version || '未记录'}
              </span>
            </Row>
          </div>
        )}

        <div style={{ padding: '6px 20px 0', borderTop: '1px solid var(--border)', marginTop: 6, paddingTop: 12 }}>
          <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--text)', marginBottom: 6 }}>更新说明</div>
          {body ? (
            /* E53：点击委托在**容器**上（`<Markdown>` 不接 components 覆盖，这里是最小改动点）；
               `data-insight-detail-body-html` = 原始正文是否含 HTML 标签（取证用，不影响渲染）。 */
            <div
              data-insight-detail-body
              data-insight-detail-body-md={bodyMd !== body ? '1' : '0'}
              onClick={onBodyClick}
            >
              <Markdown compact className="ins-body">{bodyMd}</Markdown>
              {up?.latest_body_truncated && (
                <div
                  data-insight-detail-truncated
                  style={{
                    marginTop: 6, padding: '6px 9px', borderRadius: 8, fontSize: 11.5, lineHeight: 1.6,
                    background: 'var(--accent-soft)', color: 'var(--warn-ink)',
                  }}
                >
                  ⚠️ 已截断：以上只是更新说明的一部分。
                  {/* 外链独立成块：375 下与前面文字同行会被挤到折行（实测 avail≈0 → lines=2），
                      独立一行后既不被挤，也更好点。 */}
                  <div style={{ marginTop: 4 }}>
                    {up.latest_html_url ? (
                      <a href={up.latest_html_url} target="_blank" rel="noreferrer" style={{ color: 'var(--accent-ink)', textDecoration: 'none', display: 'inline-block' }}>
                        查看完整更新说明 →
                      </a>
                    ) : (
                      <span>未采集到 release 页面地址，无法跳转查看完整内容。</span>
                    )}
                  </div>
                </div>
              )}
            </div>
          ) : (
            <div data-insight-detail-body-empty style={{ fontSize: 12, color: 'var(--muted)', lineHeight: 1.7 }}>
              未采集到更新说明原文（本条只有版本信号）。
            </div>
          )}
          <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 2 }}>
            {published && (
              <Row label="发布时间">
                <span style={{ fontSize: 11.5, color: 'var(--muted)' }}>{published}</span>
              </Row>
            )}
            {checked && (
              <Row label="检测时间">
                <span style={{ fontSize: 11.5, color: 'var(--muted)' }} data-insight-detail-checked>
                  {checked}
                </span>
              </Row>
            )}
            <Row label="差异对比">
              {compare.hidden ? (
                /* E52/task-52：已决策的历史卡**不渲染** compare 链接 —— 它是项目级的
                   （"我们当前所在 → 上游当前最新"），一张描述 alpha.1 的老卡链到 alpha.2 观感矛盾。
                   **只收掉链接**：版本对 / 检测时间 / 决策理由 / 上游仓库一律照旧（见下几行）。
                   钩子 `data-ver-compare-hidden`（值 = 状态）让复核能机械区分"隐藏了"与"本来没有链接"。 */
                <span
                  style={{ fontSize: 11.5, color: 'var(--muted)' }}
                  data-insight-detail-compare-hidden={compare.reason || '1'}
                  data-ver-compare-hidden={compare.reason || '1'}
                >
                  历史卡（{compare.reason === 'adopted' ? '已采纳' : '已忽略'}）：不显示变更对比链接
                  ——它指向「项目当前最新」，与本卡版本不是同一件事（该项目**活卡**上可查看）。
                </span>
              ) : up?.latest_compare_url ? (
                <span style={{ fontSize: 11.5 }} data-insight-detail-compare>
                  <ExtLink href={up.latest_compare_url}>本机 ↔ 上游 变更对比 →</ExtLink>
                </span>
              ) : (
                <span style={{ fontSize: 11.5, color: 'var(--muted)' }} data-insight-detail-compare-missing>
                  未采集（compare 链接由后端拼装；缺 key 时此处不猜）
                </span>
              )}
            </Row>
            {up?.url && (
              <Row label="上游仓库">
                <span style={{ fontSize: 11.5 }}>
                  <ExtLink href={up.url}>{up.url}</ExtLink>
                </span>
              </Row>
            )}
          </div>

          {/* 机读依据与元信息默认折叠，API 与审计所需条目全部保留。 */}
          <details data-insight-detail-machineread style={{ marginTop: 10 }}>
            <summary
              data-insight-detail-machineread-summary
              style={{ cursor: 'pointer', fontSize: 11.5, color: 'var(--muted)', width: 'fit-content' }}
            >
              机读依据与元信息（{evidenceRaw.length} 条 · 给 agent 与审计用，用户可略过）
            </summary>
            <div style={{ marginTop: 6, display: 'flex', flexDirection: 'column', gap: 4 }}>
              {evidenceRaw.map((e, i) => (
                <div
                  key={i}
                  data-insight-detail-ev-item
                  data-insight-detail-ev-constraint={e.isConstraint ? '1' : '0'}
                  title={e.tip}
                  style={{
                    fontSize: 11, lineHeight: 1.7, color: 'var(--muted)', cursor: 'help',
                    fontFamily: 'ui-monospace,Consolas,monospace', borderBottom: '1px dotted var(--border2)',
                  }}
                >
                  {e.label}
                </div>
              ))}
              <div data-insight-detail-meta style={{ fontSize: 11, color: 'var(--muted)', marginTop: 2, lineHeight: 1.7 }}>
                {[
                  insight.confidence != null ? `置信度 ${Math.round(insight.confidence * 100)}%` : null,
                  insight.effort ? `预估 ${insight.effort}` : null,
                  insight.risk_level ? `风险档 ${insight.risk_level}` : null,
                  insight.model ? `模型 ${insight.model}` : null,
                  `写入方 ${insight.writer}`,
                ].filter(Boolean).join(' · ')}
              </div>
              {insight.risk && (
                <div data-insight-detail-risk style={{ fontSize: 11, color: 'var(--muted)', lineHeight: 1.7 }}>
                  风险原文：{insight.risk}
                </div>
              )}
            </div>
          </details>
        </div>

        <div style={{ padding: '14px 20px 0' }}>
          <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--text)', marginBottom: 6 }}>完整理由</div>
          {rationaleWithoutConstraint.trim() ? (
            <Markdown compact className="ins-body">{rationaleWithoutConstraint}</Markdown>
          ) : (
             /* 理由段落若已全部移入页面说明条，提示其当前位置；动态事实来自 evidence。 */
            <div style={{ fontSize: 12, color: 'var(--muted)', lineHeight: 1.7 }} data-insight-detail-reason-in-notice>
              本卡的理由只有「只读信号 + 处置约束」两段，它们已在页面顶部的说明条里（默认折叠）——
              同一段只显示一次。版本、检测时间等**会变的事实**见上方「更新说明」与「检测时间」两行。
            </div>
          )}
          {constraintStripped && (
            <div style={{ marginTop: 6, fontSize: 11.5, color: 'var(--muted)', lineHeight: 1.7 }} data-insight-detail-constraint-note>
              与处置约束、只读信号有关的段落已在此处省略：原文在页面顶部的说明条里（默认折叠），同一段只显示一次。
            </div>
          )}
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '14px 20px 18px', flexWrap: 'wrap' }}>
          <button className="btn" onClick={onClose}>关闭</button>
          <span className="ml-auto self-center text-[11px]" style={{ color: 'var(--muted)' }}>
            只读预览 · Esc 关闭
          </span>
        </div>
      </div>
    </div>
  )
}
