/**
 * 需求真源台账 · 详情展示窗口（卡 c7324d5e，req-ledger 二批）。
 *
 * **只读窗口**：展示一批已落库的台账条目（GET /api/projects/{pid}/requirements），
 * 不提供任何写入口（追加/状态变更走 `tridea req add|status`，台账 INSERT-only 纪律）。
 *
 * 三态纪律（规格 §6「取不到 ≠ 没有」）：
 *   loading（加载中）/ error（取不到：404/断连/422 各有专属文案 + 重试）/ empty（确知没有）
 *   —— 错误绝不渲染成空态；搜索不命中与「项目本来没条目」文案分开。
 *
 * 功能：状态过滤（all/active/superseded/sunk）、FTS5 搜索框（q=，防抖 300ms）、
 *       游标「加载更多」（next_after_id 续读，无重无漏）、
 *       条目卡 = 状态色点 + source 徽标 + 时间 + r_id + **verbatim 逐字全文**（pre-wrap）+ 上下文 + 状态备注。
 *
 * 外壳与 InsightDetailModal 同款（遮罩 + .card + Esc/点遮罩关闭），不新造弹窗体系。
 * 导航入口与项目选择由调用方负责；本组件只负责详情窗口，不自行创建页面入口。
 * 条件挂载示例：`{open && <ReqLedgerWindow projectId={p.id} projectName={p.name} onClose={...} />}`。
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { X, RefreshCw, Loader2, AlertTriangle, Search } from 'lucide-react'
import {
  classifyReqError,
  listRequirements,
  REQ_FILTER_VALUES,
  type RequirementEntry,
  type ReqFilter,
  type ReqError,
} from '../services/requirementApi'
import { parseUtc } from '../services/date'

/** 状态展示词表与色点颜色（--ok/--warn/--danger 是仓内既有主题变量）。 */
const STATUS_LABEL: Record<string, string> = {
  active: '有效',
  superseded: '已取代',
  sunk: '已沉没',
}
const STATUS_DOT_COLOR: Record<string, string> = {
  active: 'var(--ok)',
  superseded: 'var(--warn)',
  sunk: 'var(--danger)',
}

function fmtTime(iso?: string | null): string | null {
  if (!iso) return null
  const d = parseUtc(iso)
  if (isNaN(d.getTime())) return iso
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

/** 错误文案：四类分说（404 / 断连 / 搜索词 / 其余 HTTP），共用"取不到 ≠ 没有"的口径。 */
function errorText(err: ReqError): string {
  switch (err.kind) {
    case 'not-found':
      return '项目不存在（404）——台账取不到，不是没有数据。'
    case 'network':
      return '连不上服务——后端未启动或网络不可达，不是没有数据。'
    case 'bad-query':
      return '搜索词语法不合法（422）——换个更简单的关键词再试。'
    default:
      return `服务返回错误${err.status != null ? `（HTTP ${err.status}）` : ''}——台账取不到，不是没有数据。`
  }
}

const PAGE_LIMIT = 50

/**
 * 真源台账详情窗口。由调用方条件挂载（本卡不碰 ProjectsPage.tsx）。
 */
export function ReqLedgerWindow({
  projectId,
  projectName,
  onClose,
}: {
  projectId: string
  /** 仅用于标题展示；缺省不挡功能 */
  projectName?: string
  onClose: () => void
}) {
  // phase 是窗口的**单一事实**：loading / ready / error / empty 互斥（data-req-phase 上屏可断言）
  const [phase, setPhase] = useState<'loading' | 'ready' | 'error' | 'empty'>('loading')
  const [entries, setEntries] = useState<RequirementEntry[]>([])
  const [total, setTotal] = useState(0)
  const [cursor, setCursor] = useState<number | null>(null) // 服务端 next_after_id
  const [filter, setFilter] = useState<ReqFilter>('all')
  const [qInput, setQInput] = useState('')
  const [q, setQ] = useState('') // 防抖后的生效搜索词
  const [error, setError] = useState<ReqError | null>(null)
  const [loadingMore, setLoadingMore] = useState(false)
  // fetch 序号：竞态守卫 —— 过滤/搜索切换后，旧请求晚到不得覆盖新状态
  const fetchSeq = useRef(0)
  const qInputRef = useRef(qInput)
  qInputRef.current = qInput

  // 搜索防抖：输入停 300ms 才真正生效（生效值 ≠ 输入值，避免每键一请求）
  useEffect(() => {
    const t = setTimeout(() => {
      const next = qInput.trim()
      setQ((prev) => (prev === next ? prev : next))
    }, 300)
    return () => clearTimeout(t)
  }, [qInput])

  const load = useCallback(async (opts: {
    status: ReqFilter
    q: string
    afterId?: number
    append: boolean
  }) => {
    const seq = ++fetchSeq.current
    if (opts.append) setLoadingMore(true)
    else setPhase('loading')
    try {
      const resp = await listRequirements(projectId, {
        status: opts.status,
        q: opts.q,
        after_id: opts.afterId,
        limit: PAGE_LIMIT,
      })
      if (seq !== fetchSeq.current) return // 已被更新的一次请求取代，丢弃
      // ⚠️ 服务端 total 语义：满足**全部过滤条件**的行数 —— 而 after_id 也在过滤条件里
      // （api/requirements.py 的 count_stmt 含 after_id filter）。即第二页响应的 total 是
      // 「游标之后还剩多少」，不是全量。append 时**保留首屏取得的真总数**，
      // 否则「加载更多」后计数行会显示 成 "已显示 60 / 共 10 条"（DOM 探针 A3 实测抓到）。
      if (!opts.append) setTotal(resp.total)
      setCursor(resp.next_after_id)
      setEntries((prev) => {
        const next = opts.append ? [...prev, ...resp.items] : resp.items
        // 防御性去重（按 id）：服务端游标本就不会重，这里兜一层防重复键告警
        const seen = new Set<number>()
        return next.filter((e) => (seen.has(e.id) ? false : (seen.add(e.id), true)))
      })
      setPhase(resp.items.length === 0 && !opts.append ? 'empty' : 'ready')
      setError(null)
    } catch (e) {
      if (seq !== fetchSeq.current) return
      setError(classifyReqError(e))
      setPhase('error')
    } finally {
      if (seq === fetchSeq.current) setLoadingMore(false)
    }
  }, [projectId])

  // 首屏 + 过滤/搜索变化：从头加载（不 append）
  useEffect(() => {
    void load({ status: filter, q, append: false })
  }, [load, filter, q])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  const retry = () => {
    setEntries([])
    void load({ status: filter, q, append: false })
  }

  const loadMore = () => {
    if (cursor == null || loadingMore) return
    void load({ status: filter, q, afterId: cursor, append: true })
  }

  const loaded = entries.length
  const remaining = Math.max(total - loaded, 0)

  return (
    <div
      onClick={onClose}
      data-req-mask
      style={{
        position: 'fixed', inset: 0, background: 'rgba(20,16,26,.42)', zIndex: 60,
        display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 20,
      }}
    >
      <div
        className="card"
        data-req-window
        data-req-phase={phase}
        onClick={(e) => e.stopPropagation()}
        style={{
          width: '100%', maxWidth: 760, maxHeight: '84vh', display: 'flex', flexDirection: 'column',
          background: 'var(--surface-overlay)', border: '1px solid var(--border)', borderRadius: 'var(--radius)',
          boxShadow: 'var(--shadow-lg)',
        }}
      >
        {/* 标题行 */}
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '16px 20px 10px' }}>
          <div style={{ fontSize: 15, fontWeight: 650, color: 'var(--text)', minWidth: 0, flex: 1 }} data-req-title>
            需求真源台账{projectName ? ` · ${projectName}` : ''}
          </div>
          <button className="btn ghost" onClick={onClose} aria-label="关闭台账窗口" data-req-close style={{ flex: '0 0 auto' }}>
            <X className="w-3.5 h-3.5" />
          </button>
        </div>

        {/* 工具行：状态过滤 + 搜索框 */}
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', padding: '0 20px 10px' }}>
          <div role="group" aria-label="状态过滤" data-req-filters style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
            {REQ_FILTER_VALUES.map((v) => (
              <button
                key={v}
                data-req-filter={v}
                aria-pressed={filter === v}
                onClick={() => setFilter(v)}
                className={filter === v ? 'btn' : 'btn ghost'}
                style={{ fontSize: 11.5, padding: '3px 9px' }}
              >
                {v === 'all' ? '全部' : STATUS_LABEL[v] ?? v}
              </button>
            ))}
          </div>
          <div style={{ flex: 1, minWidth: 160, position: 'relative' }}>
            <Search className="w-3.5 h-3.5" style={{ position: 'absolute', left: 9, top: '50%', transform: 'translateY(-50%)', color: 'var(--muted)', pointerEvents: 'none' }} />
            <input
              data-req-search
              value={qInput}
              onChange={(e) => setQInput(e.target.value)}
              placeholder="搜索原话或上下文（FTS5）…"
              aria-label="搜索台账"
              style={{
                width: '100%', boxSizing: 'border-box', fontSize: 12, padding: '5px 9px 5px 27px',
                borderRadius: 999, border: '1px solid var(--border)', background: 'var(--surface2)', color: 'var(--text)',
                outline: 'none',
              }}
            />
          </div>
        </div>

        {/* 主体：四态互斥（loading / error / empty / ready 列表） */}
        <div style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: '0 20px', borderTop: '1px solid var(--border)' }}>
          {phase === 'loading' && (
            <div data-req-loading style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '28px 4px', color: 'var(--muted)', fontSize: 12.5 }}>
              <Loader2 className="w-4 h-4 animate-spin" />
              正在加载台账…
            </div>
          )}

          {phase === 'error' && error != null && (
            <div data-req-error style={{ padding: '24px 4px' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, color: 'var(--danger)', fontSize: 13, fontWeight: 600 }}>
                <AlertTriangle className="w-4 h-4" />
                台账取不到
              </div>
              <div data-req-error-text style={{ marginTop: 6, fontSize: 12.5, color: 'var(--muted)', lineHeight: 1.7 }}>
                {errorText(error)}
                {error.detail ? `（${error.detail}）` : ''}
              </div>
              {/* inline-flex 与 .btn 同款（V4Shell 作用域外兜底：图标+文字不叠行，DOM 探针截图实测） */}
              <button data-req-retry className="btn ghost" onClick={retry}
                      style={{ marginTop: 10, fontSize: 12, display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <RefreshCw className="w-3.5 h-3.5" />
                重试
              </button>
            </div>
          )}

          {phase === 'empty' && (
            <div data-req-empty style={{ padding: '28px 4px', fontSize: 12.5, color: 'var(--muted)', lineHeight: 1.8 }}>
              {q ? (
                <>
                  没有命中的台账条目。
                  <div style={{ fontSize: 11.5 }}>换个关键词试试 —— 搜索走 FTS5 全文（原话 + 上下文）。</div>
                </>
              ) : (
                <>
                  该项目还没有台账条目。
                  <div style={{ fontSize: 11.5 }}>用 <code>tridea req add</code> 追加用户原话（逐字）后这里就会出现。</div>
                </>
              )}
            </div>
          )}

          {phase === 'ready' && (
            <div data-req-list style={{ display: 'flex', flexDirection: 'column', gap: 10, padding: '12px 0' }}>
              {entries.map((e) => (
                <div
                  key={e.id}
                  data-req-item={e.id}
                  data-req-status={e.status}
                  style={{
                    border: '1px solid var(--border)', borderRadius: 'var(--radius-sm)',
                    padding: '10px 12px', background: 'var(--surface2)',
                  }}
                >
                  {/* 元信息行：状态色点 + 状态词 + source 徽标 + r_id + 时间 */}
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', fontSize: 11.5 }}>
                    <span
                      data-req-status-dot
                      title={STATUS_LABEL[e.status] ?? e.status}
                      style={{
                        width: 9, height: 9, borderRadius: 999, flex: '0 0 auto',
                        background: STATUS_DOT_COLOR[e.status] ?? 'var(--muted)',
                      }}
                    />
                    <span data-req-status-label style={{ color: 'var(--text)', fontWeight: 600 }}>
                      {STATUS_LABEL[e.status] ?? e.status}
                    </span>
                    <span
                      data-req-source
                      title={`source：${e.source}`}
                      style={{
                        fontSize: 10.5, padding: '1px 8px', borderRadius: 999,
                        background: 'var(--accent-soft)', color: 'var(--text)',
                        fontFamily: 'ui-monospace,Consolas,monospace',
                      }}
                    >
                      {e.source}
                    </span>
                    {e.r_id && (
                      <span data-req-rid style={{ color: 'var(--muted)', fontFamily: 'ui-monospace,Consolas,monospace', fontSize: 10.5 }}>
                        {e.r_id}
                      </span>
                    )}
                    {e.supersedes_id != null && (
                      <span data-req-supersedes style={{ color: 'var(--warn)', fontSize: 10.5 }}>
                        取代 entry:{e.supersedes_id}
                      </span>
                    )}
                    <span data-req-time style={{ marginLeft: 'auto', color: 'var(--muted)', fontSize: 10.5 }}>
                      {fmtTime(e.occurred_at ?? e.created_at) ?? '—'}
                    </span>
                  </div>

                  {/* verbatim 逐字全文：pre-wrap 原样渲染，任何空白/引号都不得被规整 */}
                  <div
                    data-req-verbatim
                    style={{
                      marginTop: 7, fontSize: 13, lineHeight: 1.75, color: 'var(--text)',
                      whiteSpace: 'pre-wrap', wordBreak: 'break-word',
                    }}
                  >
                    {e.verbatim}
                  </div>

                  {e.context && (
                    <div data-req-context style={{ marginTop: 6, fontSize: 11.5, color: 'var(--muted)', lineHeight: 1.7 }}>
                      <span style={{ color: 'var(--muted)' }}>上下文：</span>{e.context}
                    </div>
                  )}
                  {e.status_note && (
                    <div data-req-status-note style={{ marginTop: 6, fontSize: 11, color: 'var(--muted)', lineHeight: 1.7, fontFamily: 'ui-monospace,Consolas,monospace' }}>
                      备注：{e.status_note}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>

        {/* 底部：计数 + 加载更多（游标续读） */}
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '12px 20px 16px', flexWrap: 'wrap' }}>
          {phase === 'ready' && (
            <>
              <span data-req-count style={{ fontSize: 11.5, color: 'var(--muted)' }}>
                已显示 {loaded} / 共 {total} 条
              </span>
              {cursor != null && remaining > 0 && (
                <button data-req-more className="btn ghost" onClick={loadMore} disabled={loadingMore} style={{ fontSize: 12 }}>
                  {loadingMore ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : null}
                  {loadingMore ? '加载中…' : `加载更多（还有 ${remaining} 条）`}
                </button>
              )}
            </>
          )}
          <span style={{ marginLeft: 'auto', fontSize: 11, color: 'var(--muted)' }}>
            只读 · Esc 关闭 · 追加/变更走 tridea req
          </span>
        </div>
      </div>
    </div>
  )
}
