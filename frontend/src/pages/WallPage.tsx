import { useState, useEffect, useRef, useMemo } from 'react'
import { useNavigate } from 'react-router-dom'
import { RefreshCw, MessageSquare, ArrowLeft, ChevronDown, AlertTriangle } from 'lucide-react'
import { NoteCard } from '../components/NoteCard'
import { getNotes, getNotesSummary, getProjects, updateNote, deleteNote, type Note, type Project } from '../services/api'
import { V4Shell } from '../components/V4Shell'
import { MarkdownInline } from '../components/Markdown'

// ── WS-T2：问题按项目视图（team task-10）────────────────────────────────────
// 契约（与后端 task-9 冻结，不许自创参数名）：
//   GET /api/notes?kind=issue&status=open&project=<id>&page=&size=
// 视图三态：全部纸条（默认，行为与改动前逐字一致）/ 未修问题 / 已修问题。
// 「问题」= kind==='issue' 的纸条；未修 = status ∈ {open, working}，已修 = status ∈ {fixed, wontfix}。
// 按项目聚合问题记录，供累计回看和后续建立修复任务。
type ViewMode = 'all' | 'issue-open' | 'issue-fixed'
const VIEW_OPTIONS: { key: ViewMode; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'issue-open', label: '问题（未修）' },
  { key: 'issue-fixed', label: '问题（已修）' },
]
// 未修含 working：它仍占着「要修」的位置，不该从待修视图里消失（否则又变回人肉记状态）。
const OPEN_STATUSES = ['open', 'working']
const DONE_STATUSES = ['fixed', 'wontfix']
const STATUS_LABEL: Record<string, string> = {
  open: '待修',
  working: '处理中',
  fixed: '已修',
  wontfix: '不修',
}

export function WallPage() {
  const [notes, setNotes] = useState<Note[]>([])
  // S15：total 来自接口全量计数 —— 页头计数不再用已载入条数（>50 时少报）
  const [total, setTotal] = useState(0)
  // S15：加载更多 —— 后端按 created_at 倒序分页（size=50），跨页去重后追加
  const [page, setPage] = useState(1)
  const [loadingMore, setLoadingMore] = useState(false)
  const [exhausted, setExhausted] = useState(false)
  const pageRef = useRef(1)
  const [loading, setLoading] = useState(true)
  // WS-T2：请求失败与「没有数据」分开 —— 空态三态可分（没有 / 取不到 / 还没开始）。
  const [loadError, setLoadError] = useState<string | null>(null)
  const [view, setView] = useState<ViewMode>('all')
  const [projects, setProjects] = useState<Project[]>([])
  const [deleteTarget, setDeleteTarget] = useState<Note | null>(null)
  const navigate = useNavigate()

  /** 视图 → 后端查询参数（按冻结契约；kind/status_in 只在问题视图下才发）。
   *  2026-10-26（卡 44468b86）：未修 = open+working、已修 = fixed+wontfix，必须多值筛 ——
   *  原来只发 status=open / status=fixed，会让 working / wontfix 静默从视图里消失。 */
  const queryFor = (v: ViewMode) =>
    v === 'issue-open' ? { kind: 'issue', status_in: 'open,working' }
      : v === 'issue-fixed' ? { kind: 'issue', status_in: 'fixed,wontfix' }
        : {}

  const loadNotes = async () => {
    setLoading(true)
    setLoadError(null)
    // 刷新回第一页（更早的想法靠「加载更多」再看，与首载行为一致）
    pageRef.current = 1
    setPage(1)
    setExhausted(false)
    try {
      const q = queryFor(view)
      const res = await getNotes(1, 50, q)
      setNotes(res.items)
      setTotal(res.total)
    } catch (e) {
      console.error(e)
      // 空态归因：没内容是 items 空，取不到是这里 —— 两者文案与动作都不同。
      setLoadError(e instanceof Error ? e.message : '网络异常，请稍后重试')
    } finally {
      setLoading(false)
    }
  }

  // 切换视图 = 一次显式加载（不复用旧列表过滤：口径必须是后端筛选，前端再筛会把
  // 「已显示前 N 条」的截断语义搅乱）；累计数需来自后端全量统计。
  useEffect(() => {
    loadNotes()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [view])

  // 项目名映射（chips 与聚合行都要用）。失败不阻塞墙本身：降级成「未知名项目」。
  useEffect(() => {
    getProjects({ size: 100 })
      .then((r) => setProjects(r.items))
      .catch((e) => console.error(e))
  }, [])

  /**
   * 按项目累计数（仅问题视图）。口径：按 project_id 分组；
   * 未归属的 issue（契约规定 kind=issue 必填 project_id，但存量/外部写入仍可能有漏）
   * 单独归一行「未归属项目」—— 不让它静默消失，也不把它塞进某个项目冒充实测。
   */
  const projectGroups = useMemo(() => {
    const nameOf = (id: string | null) =>
      (id && projects.find((p) => p.id === id)?.name) || '未知名项目'
    const m = new Map<string, { id: string | null; name: string; open: number; done: number; total: number }>()
    for (const n of notes) {
      if (n.kind !== 'issue') continue
      const key = n.project_id || '__none__'
      const g = m.get(key) ?? { id: n.project_id, name: nameOf(n.project_id), open: 0, done: 0, total: 0 }
      if (DONE_STATUSES.includes(n.status || '')) g.done += 1
      else g.open += 1
      g.total += 1
      m.set(key, g)
    }
    // 按累计数降序，便于查看问题较多的项目。
    return [...m.values()].sort((a, b) => b.total - a.total)
  }, [notes, projects])

  /* 2026-10-21（独立复核 CHANGES_REQUIRED 的整改）：按项目累计改走**后端聚合端点**。
     本页分组只统计已加载的 50 条，翻页会漂移 —— 回答不了「哪个项目攒够 N 条了」。
     聚合失败时退回本页分组，并在文案里**明说是本页口径**（不谎称全库）。 */
  const [summaryRows, setSummaryRows] = useState<
    { project_id: string | null; open: number; fixed: number; other: number; total: number }[] | null
  >(null)
  useEffect(() => {
    let alive = true
    getNotesSummary({ kind: 'issue' })
      .then((r) => { if (alive) setSummaryRows(r.items || []) })
      .catch(() => { if (alive) setSummaryRows(null) })
    return () => { alive = false }
  }, [])
  const summaryTotal = summaryRows ? summaryRows.reduce((a, b) => a + b.total, 0) : null
  const groupedRows = summaryRows
    ? summaryRows.map((r) => ({
        id: r.project_id,
        name: (r.project_id && projects.find((p) => p.id === r.project_id)?.name) || '未知名项目',
        open: r.open,
        done: r.fixed,
        total: r.total,
      }))
    : projectGroups

  const projectName = (id: string | null) =>
    (id && projects.find((p) => p.id === id)?.name) || '未知名项目'

  // S15：追加下一页（去重；翻到的页无新数据时视为取尽，隐藏按钮防死循环）
  const handleLoadMore = async () => {
    if (loadingMore || exhausted) return
    setLoadingMore(true)
    try {
      const next = page + 1
      const res = await getNotes(next, 50, queryFor(view))
      setTotal(res.total)
      const seen = new Set(notes.map((n) => n.id))
      const fresh = res.items.filter((n) => !seen.has(n.id))
      if (fresh.length > 0) setNotes((prev) => [...prev, ...fresh])
      else setExhausted(true)
      pageRef.current = next
      setPage(next)
    } catch (e) {
      console.error(e)
      setLoadError(e instanceof Error ? e.message : '网络异常，请稍后重试')
    } finally {
      setLoadingMore(false)
    }
  }

  useEffect(() => {
    let lastCount = -1
    let stableTicks = 0
    const POLL_INTERVAL = 5000
    const MAX_STABLE_TICKS = 6
    let cancelled = false

    const poll = async () => {
      if (cancelled) return
      try {
        const res = await getNotes(1, 50, queryFor(view))
        if (cancelled) return
        setLoadError(null)
        setTotal(res.total)
        // 已加载多页时不整体覆盖（会把第 2+ 页截回），用首页 + 旧尾页去重合并保持倒序
        setNotes((prev) => {
          if (pageRef.current <= 1) return res.items
          const firstPageIds = new Set(res.items.map((n) => n.id))
          return [...res.items, ...prev.filter((n) => !firstPageIds.has(n.id))]
        })
        if (res.items.length === lastCount) {
          stableTicks += 1
        } else {
          lastCount = res.items.length
          stableTicks = 0
        }
      } catch (e) {
        console.error(e)
      }
      if (cancelled) return
      if (stableTicks >= MAX_STABLE_TICKS) return
      timer = window.setTimeout(poll, POLL_INTERVAL)
    }

    let timer = window.setTimeout(poll, POLL_INTERVAL)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [view])

  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === 'visible') loadNotes()
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [view])

  const isIssueView = view !== 'all'

  /** kind/status chip：只对 issue 纸条显示（普通纸条不挂生命周期徽标）。 */
  const issueChips = (note: Note) => {
    if (note.kind !== 'issue') return null
    const done = DONE_STATUSES.includes(note.status || '')
    return (
      <>
        <span className="chip">问题</span>
        <span className={done ? 'chip done' : 'chip p1'} data-status={note.status || ''}>
          {STATUS_LABEL[note.status || ''] || (note.status || '待修')}
        </span>
      </>
    )
  }

  const handleDelete = async (id: string) => {
    await deleteNote(id)
    setNotes((prev) => prev.filter((n) => n.id !== id))
    setDeleteTarget(null)
  }

  const handleUpdate = async (id: string, data: { content: string }) => {
    const updated = await updateNote(id, data)
    setNotes((prev) => prev.map((n) => (n.id === id ? updated : n)))
  }

  return (
    <V4Shell>
      <div className="flex items-center justify-between mb-6">
        <span className="text-[12.5px]" style={{ color: 'var(--muted)' }}>
          {view === 'all'
            ? `${total || notes.length} 个瓶中信`
            : `问题累计（按项目回看）· ${total || notes.length} 条`}
        </span>
        {/* /wall 从 Inbox 等页面进入，刷新旁保留返回入口。 */}
        <div style={{ display: 'flex', gap: 8 }}>
          <button onClick={() => navigate(-1)} className="btn">
            <ArrowLeft className="w-4 h-4" />
            返回
          </button>
          <button
            onClick={loadNotes}
            className="btn"
          >
            <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
            刷新
          </button>
        </div>
      </div>

      {/* WS-T2 视图切换：全部 / 问题(未修) / 问题(已修)。
          机读属性 data-view 供 visual-check/DOM 断言；与后端的 AND 语义见 queryFor。 */}
      <div className="flex flex-wrap items-center gap-2 mb-4" data-view={view}>
        {VIEW_OPTIONS.map((o) => (
          <button
            key={o.key}
            className="chip"
            data-view-option={o.key}
            aria-pressed={view === o.key}
            onClick={() => setView(o.key)}
            style={{
              cursor: 'pointer',
              ...(view === o.key
                ? { background: 'var(--accent-soft)', color: 'var(--accent-ink)', borderColor: 'var(--accent)' }
                : {}),
            }}
          >
            {o.label}
          </button>
        ))}
        <span className="text-xs" style={{ color: 'var(--muted)' }}>
          「问题」= 挂账的 issue 纸条；未修含处理中，已修含确认不修
        </span>
      </div>

      {/* 按项目累计问题，便于回看记录并识别可整理为修复任务的条目。
          行按累计数降序；无归属记录单列，不归入其它项目冒充统计。 */}
      {isIssueView && !loading && !loadError && projectGroups.length > 0 && (
        <div
          className="mb-4"
          data-issue-project-summary
          style={{
            background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)',
            boxShadow: 'var(--shadow)', padding: '12px 14px',
          }}
        >
          <div className="text-xs mb-2" style={{ color: 'var(--muted)' }}>
            {/* 2026-10-21：有聚合就报**全库**口径；取不到时退回本页口径并明说（不谎称全库） */}
            {summaryRows
              ? `按项目累计（全库 ${summaryTotal} 条 · 后端聚合）`
              : `按项目累计（本页已载入 ${notes.length} 条，共 ${total} 条 · 后端聚合暂不可用）`}
          </div>
          <div className="flex flex-wrap gap-2">
            {groupedRows.map((g) => (
              <span key={g.id ?? '__none__'} className="chip soft whitespace-nowrap shrink-0" data-project-row={g.id ?? '__none__'}>
                {g.name} · <b style={{ color: 'var(--danger-ink)' }}>{g.open} 条未修</b>
                {g.done > 0 && <> / {g.done} 条已修</>}
              </span>
            ))}
          </div>
        </div>
      )}

      {loading ? (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
          {Array.from({ length: 6 }).map((_, i) => (
            <div key={i} className="animate-pulse" style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '16px' }}>
              <div className="h-16 rounded mb-3" style={{ background: 'var(--surface2)' }} />
              <div className="h-4 rounded w-2/3" style={{ background: 'var(--surface2)' }} />
            </div>
          ))}
        </div>
      ) : loadError ? (
        /* 取不到（不是「没有」）：可重试，别用空态文案把失败说成没数据 */
        <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', boxShadow: 'var(--shadow)', padding: '3rem' }} className="text-center" data-wall-error>
          <AlertTriangle className="w-12 h-12 mx-auto mb-4" style={{ color: 'var(--danger)' }} />
          <p style={{ color: 'var(--text)' }}>取不到纸条数据</p>
          <p className="text-sm mt-1" style={{ color: 'var(--muted)' }}>
            这不代表一条都没有 —— 是请求失败；服务恢复后点「刷新」重试
          </p>
          <p className="text-xs mt-2" style={{ color: 'var(--muted)' }}>{loadError}</p>
        </div>
      ) : notes.length === 0 ? (
        /* 没有：入口文案按视图区分（问题视图要说清怎么挂账，不是「去写第一个想法」） */
        <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', boxShadow: 'var(--shadow)', padding: '3rem' }} className="text-center" data-wall-empty={view}>
          <MessageSquare className="w-12 h-12 mx-auto mb-4" style={{ color: 'var(--muted)' }} />
          {view === 'all' ? (
            <>
              <p style={{ color: 'var(--muted)' }}>还没有任何想法漂流瓶</p>
              <p className="text-sm mt-1" style={{ color: 'var(--muted)' }}>
                去「写纸条」页面，扔出你的第一个瓶中信吧
              </p>
            </>
          ) : view === 'issue-open' ? (
            <>
              <p style={{ color: 'var(--muted)' }}>现在没有未修的问题记录</p>
              <p className="text-sm mt-1" style={{ color: 'var(--muted)' }}>
                遇到坑时挂账：CLI <code>note add</code> 带 <code>--kind issue --status open -p &lt;项目&gt;</code>
              </p>
            </>
          ) : (
            <>
              <p style={{ color: 'var(--muted)' }}>还没有已修 / 不修的问题记录</p>
              <p className="text-sm mt-1" style={{ color: 'var(--muted)' }}>
                问题修完后把状态改成 fixed / wontfix，这里才会出现
              </p>
            </>
          )}
        </div>
      ) : (
        <>
        {total > notes.length && !exhausted && (
          <div className="text-xs mb-3 px-3 py-2 rounded" style={{ background: 'var(--surface)', border: '1px solid var(--border)', color: 'var(--muted)' }}>
            已显示前 {notes.length} 条（共 {total} 条）—— 最早的想法未展示，点下方「加载更多」继续查看
          </div>
        )}
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
          {notes.map((note) => (
            <NoteCard
              key={note.id}
              note={note}
              onDelete={() => setDeleteTarget(note)}
              onUpdate={handleUpdate}
              headerChips={issueChips(note)}
              footerMeta={note.kind === 'issue' ? projectName(note.project_id) : null}
            />
          ))}
        </div>
        {total > notes.length && (
          <div className="text-center mt-4">
            <button onClick={handleLoadMore} className="btn" disabled={loadingMore}>
              {loadingMore ? <RefreshCw className="w-4 h-4 animate-spin" /> : <ChevronDown className="w-4 h-4" />}
              {loadingMore ? '加载中…' : `加载更多（已显示 ${notes.length} / 共 ${total} 条）`}
            </button>
          </div>
        )}
        </>
      )}
      {deleteTarget && (
        <div className="fixed inset-0 z-50 flex items-center justify-center" style={{ background: 'rgba(58,53,64,.45)' }} onClick={() => setDeleteTarget(null)}>
          <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', boxShadow: 'var(--shadow-lg)' }} className="p-6 max-w-sm w-full mx-4" onClick={(e) => e.stopPropagation()}>
            <h3 className="text-base font-medium mb-2" style={{ color: 'var(--text)' }}>确认删除</h3>
            <p className="text-sm mb-1" style={{ color: 'var(--muted)' }}>删除后纸条不再参与组合，依赖它的已有组合会自动失效。</p>
            <p className="text-sm mb-5 line-clamp-2" style={{ color: 'var(--muted)' }}><MarkdownInline>{deleteTarget.content}</MarkdownInline></p>
            <div className="flex justify-end gap-3">
              <button
                onClick={() => setDeleteTarget(null)}
                className="btn"
              >
                取消
              </button>
              <button
                onClick={() => handleDelete(deleteTarget.id)}
                className="btn"
                style={{ background: 'var(--danger)', borderColor: 'var(--danger)', color: '#fff' }}
              >
                确认删除
              </button>
            </div>
          </div>
        </div>
      )}
    </V4Shell>
  )
}
