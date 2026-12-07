/**
 * 需求台账 · 派生视图（批次 1，只读页 + 卡 c0eec5ac「全部项目」聚合模式）。
 *
 * 数据源：GET /api/projects/{pid}/requirements/derived（方案 A 归并结果的持久化读取口）
 * 与 GET /api/requirements/derived/needs-review（跨项目需复核聚合队列，下拉选「全部项目」）。
 * 三条铁律（与 B-mini 交付一致，本页不得违反）：
 *   1. **只读**：本页零写入口；裁决/状态变更走 CLI（req status），派生表不是第二真源。
 *   2. **claim 是索引**：组卡上的 claim 是 ≤80 字摘要；点开组看 members[].verbatim 逐字原文，
 *      不得把 claim 当原文引用。
 *   3. **三态纪律**（同 ReqLedgerWindow）：loading / error（404=项目不存在、断连=服务不可达）
 *      / empty（确知没有）—— 错误绝不渲染成空态。
 * 聚合模式的过滤 chips 计数取后端 counts facet（口径与单项目页逐字一致 ⇒ 四档
 * = 各项目页过滤计数之和，后端测试钉死）；聚合页不带客户端搜索（分页后语义不完整）。
 */
import { useCallback, useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { AlertTriangle, ChevronDown, ChevronRight, Loader2, RefreshCw, Search } from 'lucide-react'
import { V4Shell } from '../components/V4Shell'
import {
  classifyReqError,
  requirementsDerived,
  requirementsNeedsReview,
  type DerivedFlag,
  type DerivedGroup,
  type DerivedViewResponse,
  type NeedsReviewFlagFilter,
  type NeedsReviewGroup,
  type NeedsReviewResponse,
} from '../services/requirementApi'
import { getProjects, type Project } from '../services/api'
import { parseUtc } from '../services/date'

function errMsg(e: any): string {
  const d = e?.response?.data?.detail
  if (typeof d === 'string') return d
  if (Array.isArray(d) && d.length) return d[0]?.msg || '请求失败'
  return e?.message || '网络异常，请稍后重试'
}

function fmtTime(iso?: string | null): string | null {
  if (!iso) return null
  const d = parseUtc(iso)
  if (isNaN(d.getTime())) return iso
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

/** flags → 徽标配色（conflict 红 / vague 琥珀 / noise 灰）。 */
const FLAG_CHIP: Record<DerivedFlag, string> = {
  conflict: 'chip p0',
  vague: 'chip p1',
  noise: 'chip soft',
}
const FLAG_LABEL: Record<DerivedFlag, string> = {
  conflict: '冲突',
  vague: '含糊',
  noise: '噪声',
}
const STATE_LABEL: Record<string, string> = {
  current: '当前有效',
  superseded: '已取代',
  unresolved: '未决',
}
const RELATION_LABEL: Record<string, string> = {
  standalone: '独立',
  duplicate: '重复',
  revision: '修订',
}
const MEMBER_STATUS_DOT: Record<string, string> = {
  active: 'var(--ok)',
  superseded: 'var(--warn)',
  sunk: 'var(--danger)',
}

type FlagFilter = 'all' | 'flagged' | DerivedFlag
const FILTERS: { key: FlagFilter; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'flagged', label: '需复核' },
  { key: 'conflict', label: '冲突' },
  { key: 'vague', label: '含糊' },
  { key: 'noise', label: '噪声' },
]

function matchFilter(g: DerivedGroup, f: FlagFilter): boolean {
  if (f === 'all') return true
  if (f === 'flagged') return g.flags.length > 0
  return g.flags.includes(f)
}

function matchQuery(g: DerivedGroup, q: string): boolean {
  const s = q.trim().toLowerCase()
  if (!s) return true
  if (g.claim.toLowerCase().includes(s)) return true
  return (g.members || []).some((m) => (m.verbatim || '').toLowerCase().includes(s))
}

/** 聚合模式的下拉哨兵值（深链 ?project=__all__ 等价；见 pickProject）。 */
const ALL_PROJECTS = '__all__'

/** 聚合页过滤 chips：flag 档位与后端 needs-review API 一一对应，计数取 counts facet。 */
const AGG_FILTERS: { key: NeedsReviewFlagFilter; label: string }[] = [
  { key: 'flagged', label: '需复核' },
  { key: 'conflict', label: '冲突' },
  { key: 'vague', label: '含糊' },
  { key: 'noise', label: '噪声' },
]

/** 组卡（单项目页与「全部项目」聚合页共用同一实现；claim 是索引，详情展开看逐字原文）。 */
function GroupCard({ group, projectName, open, onToggle }: {
  group: DerivedGroup
  /** 聚合模式带项目名徽标；单项目页不传（顶部 select 已标明项目）。 */
  projectName?: string
  open: boolean
  onToggle: () => void
}) {
  const flagged = group.flags.length > 0
  return (
    <div className="card p-4" data-testid={`req-derived-group-${group.id}`}>
      <div
        className="flex items-start gap-2"
        style={{ cursor: 'pointer' }}
        onClick={onToggle}
      >
        {open ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ fontWeight: 600, lineHeight: 1.45 }}>{group.claim || '（无 claim）'}</div>
          <div className="flex flex-wrap items-center gap-[6px] mt-[6px]">
            {projectName && <span className="chip soft">{projectName}</span>}
            {group.flags.map((f) => (
              <span key={f} className={FLAG_CHIP[f]} title={group.flag_reason || undefined}>
                {FLAG_LABEL[f]}
              </span>
            ))}
            <span className="chip soft">{STATE_LABEL[group.state] || group.state}</span>
            <span className="chip soft">{RELATION_LABEL[group.relation] || group.relation}</span>
            <span className="chip soft">{group.member_ids.length} 条</span>
            <span style={{ color: 'var(--muted)', fontSize: 12 }}>
              {group.member_ids.map((i) => `#${i}`).join(' ')}
            </span>
            {flagged && group.flag_reason && (
              <span style={{ color: 'var(--muted)', fontSize: 12 }}>· {group.flag_reason}</span>
            )}
          </div>
        </div>
      </div>
      {open && (
        <div className="flex flex-col gap-[8px] mt-[10px]" style={{ borderTop: '1px solid var(--border)', paddingTop: 10 }}>
          {(group.members || []).map((m) => (
            <div key={m.id} className="flex items-start gap-2">
              <span
                style={{
                  width: 8, height: 8, borderRadius: 99, marginTop: 6, flexShrink: 0,
                  background: MEMBER_STATUS_DOT[m.status || ''] || 'var(--muted)',
                }}
              />
              <div style={{ minWidth: 0, flex: 1 }}>
                <div style={{ fontSize: 12, color: 'var(--muted)' }}>
                  #{m.id} · {fmtTime(m.created_at) || '时间未知'} · {m.status || '?'}
                </div>
                <div style={{ whiteSpace: 'pre-wrap', lineHeight: 1.55 }}>{m.verbatim}</div>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

export function RequirementsDerivedPage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const [projects, setProjects] = useState<Project[]>([])
  const [pid, setPid] = useState<string>('')
  const [derived, setDerived] = useState<DerivedViewResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<ReturnType<typeof classifyReqError> | null>(null)
  const [filter, setFilter] = useState<FlagFilter>('all')
  const [query, setQuery] = useState('')
  const [expanded, setExpanded] = useState<Set<number>>(new Set())
  // 「全部项目」聚合模式（value=__all__）：服务端 flag 过滤 + 分页（客户端搜索不适用）
  const [agg, setAgg] = useState<NeedsReviewResponse | null>(null)
  const [aggItems, setAggItems] = useState<NeedsReviewGroup[]>([])
  const [aggFlag, setAggFlag] = useState<NeedsReviewFlagFilter>('flagged')
  const [aggLoadingMore, setAggLoadingMore] = useState(false)
  const isAll = pid === ALL_PROJECTS

  // 首次：拉项目列表，缺省选第一个；深链 ?project=<id> 优先（__all__ = 聚合模式）
  useEffect(() => {
    let dead = false
    ;(async () => {
      try {
        const pr = await getProjects({ size: 100 })
        if (dead) return
        setProjects(pr.items)
        const want = searchParams.get('project')
        const initial =
          want === ALL_PROJECTS
            ? ALL_PROJECTS
            : want && pr.items.some((p) => p.id === want)
              ? want
              : pr.items[0]?.id || ''
        setPid(initial)
      } catch (e) {
        if (!dead) setError(classifyReqError(e))
      }
    })()
    return () => { dead = true }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const loadDerived = useCallback(async (projectId: string) => {
    if (!projectId) return
    setLoading(true)
    setError(null)
    setExpanded(new Set())
    try {
      const data = await requirementsDerived(projectId)
      setDerived(data)
    } catch (e) {
      setDerived(null)
      setError(classifyReqError(e))
    } finally {
      setLoading(false)
    }
  }, [])

  const loadAggregate = useCallback(async (flag: NeedsReviewFlagFilter) => {
    setLoading(true)
    setError(null)
    setExpanded(new Set())
    setAggItems([])
    try {
      const data = await requirementsNeedsReview({ flag, page: 1, size: 50 })
      setAgg(data)
      setAggItems(data.items)
    } catch (e) {
      setAgg(null)
      setError(classifyReqError(e))
    } finally {
      setLoading(false)
    }
  }, [])

  const loadMoreAgg = useCallback(async () => {
    if (!agg?.has_more || aggLoadingMore) return
    setAggLoadingMore(true)
    try {
      const data = await requirementsNeedsReview(
        { flag: agg.flag, page: agg.page + 1, size: agg.size })
      setAgg(data)
      setAggItems((prev) => [...prev, ...data.items])
    } catch (e) {
      // 「加载更多」失败不清空已有页（错误绝不渲染成空态）；err 卡置顶 + 保留 items
      setError(classifyReqError(e))
    } finally {
      setAggLoadingMore(false)
    }
  }, [agg, aggLoadingMore])

  useEffect(() => {
    if (!pid) return
    if (pid === ALL_PROJECTS) loadAggregate(aggFlag)
    else loadDerived(pid)
  }, [pid, aggFlag, loadAggregate, loadDerived])

  const pickProject = (id: string) => {
    setPid(id)
    setSearchParams(id ? { project: id } : {}, { replace: true })
  }

  const groups = derived?.groups || []
  const list = groups.filter((g) => matchFilter(g, filter) && matchQuery(g, query))
  const countBy = (f: FlagFilter) => groups.filter((g) => matchFilter(g, f)).length
  const chipStyle = (f: FlagFilter) =>
    filter === f
      ? { background: 'var(--accent-soft)', color: 'var(--accent-ink)', borderColor: 'var(--accent)' }
      : undefined

  const toggle = (id: number) => {
    setExpanded((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const err = error ? (
    <div className="card flex items-center gap-3 p-4" data-testid="req-derived-error">
      <AlertTriangle size={18} style={{ color: 'var(--danger)' }} />
      <div>
        <div style={{ fontWeight: 600 }}>
          {error.kind === 'not-found'
            ? '项目不存在（404）'
            : error.kind === 'network'
              ? '连不上后端 —— 服务不可达'
              : `请求失败${error.status ? `（HTTP ${error.status}）` : ''}`}
        </div>
        {error.detail && <div style={{ color: 'var(--muted)', fontSize: 13 }}>{error.detail}</div>}
      </div>
      <button
        className="chip soft"
        style={{ cursor: 'pointer', marginLeft: 'auto' }}
        onClick={() => (isAll ? loadAggregate(aggFlag) : pid && loadDerived(pid))}
      >
        重试
      </button>
    </div>
  ) : null

  return (
    <V4Shell>
      {/* 项目选择 + 刷新 + run 元信息 */}
      <div className="flex flex-wrap items-center gap-2 mt-[14px] mb-[10px]">
        <select
          value={pid}
          onChange={(e) => pickProject(e.target.value)}
          style={{ padding: '6px 10px', borderRadius: 8, border: '1px solid var(--border)', background: 'var(--card)' }}
          data-testid="req-derived-project"
        >
          <option value={ALL_PROJECTS}>全部项目（需复核）</option>
          {projects.map((p) => (
            <option key={p.id} value={p.id}>{p.name}</option>
          ))}
        </select>
        <button
          className="chip soft"
          style={{ cursor: 'pointer', display: 'inline-flex', alignItems: 'center', gap: 6 }}
          onClick={() => pid && loadDerived(pid)}
          disabled={loading}
        >
          {loading ? <Loader2 size={14} className="animate-spin" /> : <RefreshCw size={14} />} 刷新
        </button>
        {!isAll && derived?.run && (
          <span style={{ color: 'var(--muted)', fontSize: 13 }}>
            run {derived.run.run_id}（{derived.run.mode}）· 源 {derived.run.source_rows} 条 ·
            {' '}{fmtTime(derived.run.finished_at) || ''} 导入
          </span>
        )}
      </div>

      {err}

      {!error && !isAll && derived && (
        <>
          {/* 统计 + 过滤 chip 行 */}
          <div className="flex flex-wrap items-center gap-2 mb-[14px]">
            {FILTERS.map((f) => (
              <button
                key={f.key}
                className="chip soft"
                style={{ cursor: 'pointer', ...chipStyle(f.key) }}
                onClick={() => setFilter(f.key)}
                data-testid={`req-derived-filter-${f.key}`}
              >
                {f.label} {countBy(f.key)}
              </button>
            ))}
            <span style={{ color: 'var(--muted)', fontSize: 13 }}>
              {derived.totals.groups} 组 / {derived.totals.entries} 条 · 需复核 {derived.totals.flagged_groups} 组
            </span>
            <div style={{ marginLeft: 'auto', position: 'relative' }}>
              <Search size={14} style={{ position: 'absolute', left: 8, top: 8, color: 'var(--muted)' }} />
              <input
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="搜 claim / 原文"
                style={{ padding: '6px 10px 6px 28px', borderRadius: 8, border: '1px solid var(--border)', background: 'var(--card)', width: 220 }}
              />
            </div>
          </div>

          {/* 组列表 */}
          {list.length === 0 ? (
            <div className="card p-6" data-testid="req-derived-empty">
              {groups.length === 0
                ? '该项目还没有派生结果 —— 跑一次归并（req_ledger_derived_view.py）并同步后显示。'
                : '当前过滤/搜索条件下没有命中的组。'}
            </div>
          ) : (
            <div className="flex flex-col gap-[10px]">
              {list.map((g) => (
                <GroupCard
                  key={g.id}
                  group={g}
                  open={expanded.has(g.id)}
                  onToggle={() => toggle(g.id)}
                />
              ))}
            </div>
          )}
        </>
      )}

      {/* 「全部项目」聚合模式：服务端 flag 过滤 + 分页；计数取 counts facet（= 各项目页之和） */}
      {!error && isAll && agg && (
        <>
          <div className="flex flex-wrap items-center gap-2 mb-[14px]">
            {AGG_FILTERS.map((f) => (
              <button
                key={f.key}
                className="chip soft"
                style={{ cursor: 'pointer', ...chipStyle(f.key) }}
                onClick={() => setAggFlag(f.key)}
                data-testid={`req-agg-filter-${f.key}`}
              >
                {f.label} {agg.counts[f.key]}
              </button>
            ))}
            <span style={{ color: 'var(--muted)', fontSize: 13 }}>
              {agg.projects} 个项目 · 需复核 {agg.counts.flagged} 组（冲突 {agg.counts.conflict} /
              {' '}含糊 {agg.counts.vague} / 噪声 {agg.counts.noise}）· 只读
            </span>
          </div>

          {aggItems.length === 0 ? (
            <div className="card p-6" data-testid="req-agg-empty">
              {agg.total === 0
                ? '全部项目都没有待复核的派生旗标组 —— conflict / vague / noise 出现时进这里。'
                : '当前过滤档位下没有命中的组。'}
            </div>
          ) : (
            <div className="flex flex-col gap-[10px]">
              {aggItems.map((g) => (
                <GroupCard
                  key={g.id}
                  group={g}
                  projectName={g.project_name}
                  open={expanded.has(g.id)}
                  onToggle={() => toggle(g.id)}
                />
              ))}
              {agg.has_more && (
                <button
                  className="chip soft"
                  style={{ cursor: 'pointer', alignSelf: 'center', display: 'inline-flex', alignItems: 'center', gap: 6 }}
                  onClick={loadMoreAgg}
                  disabled={aggLoadingMore}
                  data-testid="req-agg-more"
                >
                  {aggLoadingMore ? <Loader2 size={14} className="animate-spin" /> : null}
                  加载更多（第 {agg.page + 1} 页 / 共 {Math.ceil(agg.total / agg.size)} 页）
                </button>
              )}
            </div>
          )}
        </>
      )}

      {!error && loading && !isAll && !derived && (
        <div className="card flex items-center gap-3 p-6" data-testid="req-derived-loading">
          <Loader2 size={18} className="animate-spin" /> 加载派生视图…
        </div>
      )}
      {!error && loading && isAll && !agg && (
        <div className="card flex items-center gap-3 p-6" data-testid="req-agg-loading">
          <Loader2 size={18} className="animate-spin" /> 加载跨项目需复核队列…
        </div>
      )}
    </V4Shell>
  )
}