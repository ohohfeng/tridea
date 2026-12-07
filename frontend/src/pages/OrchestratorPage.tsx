import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { Loader2 } from 'lucide-react'
import { V4Shell } from '../components/V4Shell'
import type { WorkStatus } from '../services/api'
import {
  getWorkItems, getWorkStats, getWriterLease, WORK_MONITOR_LIMIT,
  WORK_MONITOR_STATUSES, type WriterLeaseStatus,
} from '../services/workMonitorApi'
import { parseUtc } from '../services/date'

const STATUS_LABEL: Record<WorkStatus, string> = {
  pending: '待认领',
  running: '进行中',
  done: '已完成',
  failed: '失败',
  dead_letter: '死信（等人看）',
  conflict: '冲突',
}

const STATUS_CHIP: Record<WorkStatus, string> = {
  pending: 'chip soft',
  running: 'chip p2',
  done: 'chip done',
  failed: 'chip p1',
  dead_letter: 'chip p0',
  conflict: 'chip p1',
}

/** work_type → 标签/颜色（原型 QT 映射；未知类型回退灰色） */
const WORK_TYPE_META: Record<string, [string, string]> = {
  triage: ['分诊', 'var(--sky)'],
  advisor: ['建议', 'var(--action-bg)'],
  overlap: ['重叠', 'var(--taro)'],
  revive: ['复活', 'var(--mint)'],
}

/** 四层架构卡（原型 LAYERS 常量；L3 外部高亮） */
const LAYERS: { n: string; t: string; w: string; ext?: boolean; items: string[] }[] = [
  { n: 'L1', t: '数据层', w: 'tridea 内置 · 永远可用', items: ['tasks 任务卡', 'projects 项目档案', 'insights 建议卡', 'lineage 决策谱系', 'notes 漂流瓶'] },
  { n: 'L2', t: '规则引擎（确定性）', w: 'tridea 内置 · 零 token · 秒级 · 不依赖外部', items: ['判重 / 相似度', '排期拓扑排序', '完成度 · 稳定天数', '谱系节点写入', '新鲜度计算', '5 条提醒规则', '工作队列入队', 'embedding（基础设施）'] },
  { n: 'L3', t: '语义整理（LLM 判断）', w: '外部 agent —— Hermes / Codex / Claude Code / 任意 CLI agent', ext: true, items: ['语义归类', '建议生成', '重叠论证', '复活评估'] },
  { n: 'L4', t: '事实写入', w: '人 或 外部 agent 执行后写入 · 观点与事实分离', items: ['任务完成（必须带 note）', '代码改动', '永不自动执行'] },
]

function errMsg(e: any): string {
  const d = e?.response?.data?.detail
  if (typeof d === 'string') return d
  if (Array.isArray(d) && d.length) return d[0]?.msg || '请求失败'
  return e?.message || '网络异常，请稍后重试'
}

function fmtTime(iso: string | null): string {
  if (!iso) return '—'
  const d = parseUtc(iso)
  if (isNaN(d.getTime())) return iso
  return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

interface ReadState<T> {
  key: string
  data: T | null
  loading: boolean
  error: string | null
  updatedAt: number | null
}

/** 每条读链各自取消、重试；序号守卫也拦住不遵守 abort 的迟到响应。 */
function useMonitorRead<T>(key: string, read: (signal: AbortSignal) => Promise<T>) {
  const [state, setState] = useState<ReadState<T>>({ key, data: null, loading: true, error: null, updatedAt: null })
  const sequence = useRef(0)
  const active = useRef<AbortController | null>(null)
  const refresh = useCallback(async () => {
    const id = ++sequence.current
    active.current?.abort()
    const controller = new AbortController()
    active.current = controller
    setState((previous) => ({
      key, data: previous.key === key ? previous.data : null,
      updatedAt: previous.key === key ? previous.updatedAt : null, loading: true, error: null,
    }))
    try {
      const data = await read(controller.signal)
      if (!controller.signal.aborted && sequence.current === id) {
        setState({ key, data, loading: false, error: null, updatedAt: Date.now() })
      }
    } catch (error: unknown) {
      if (!controller.signal.aborted && sequence.current === id) {
        setState((previous) => ({ ...previous, loading: false, error: errMsg(error) }))
      }
    }
  }, [key, read])
  useEffect(() => {
    void refresh()
    return () => { ++sequence.current; active.current?.abort() }
  }, [refresh])
  // 筛选刚变化、effect 尚未执行时也不展示上一筛选的行或错误。
  return { ...(state.key === key ? state : { key, data: null, loading: true, error: null, updatedAt: null }), refresh }
}

function isStale(state: ReadState<unknown>, now: number): boolean {
  return !!state.error || state.loading || (state.updatedAt !== null && now - state.updatedAt >= 60_000)
}

function ReadFeedback({ label, state, now }: { label: string; state: ReadState<unknown>; now: number }) {
  return (
    <div className="text-[11.5px] leading-relaxed" aria-live="polite" data-read-state={state.error ? 'error' : state.loading ? 'loading' : 'ready'}>
      {state.error && <div role="alert" style={{ color: 'var(--danger-ink)' }}>{label}读取失败：{state.error}。当前状态未知。</div>}
      {state.loading && <div className="flex items-center gap-1.5" style={{ color: 'var(--muted)' }}><Loader2 aria-hidden="true" className="w-3.5 h-3.5 animate-spin" />{label}加载中…</div>}
      {state.updatedAt !== null && (
        <div style={{ color: 'var(--muted)' }}>
          {isStale(state, now) ? '显示上次结果' : '读取于'} {fmtTime(new Date(state.updatedAt).toISOString())}
          {isStale(state, now) && ' · 非实时，请刷新确认'}
        </div>
      )}
    </div>
  )
}

function LeaseResult({ lease, stale, now }: { lease: WriterLeaseStatus; stale: boolean; now: number }) {
  if (lease.holder === null) return <span>{stale ? '上次未持有租约；当前状态未知' : '未持有写者租约'}</span>
  const expires = lease.expires_at ? parseUtc(lease.expires_at).getTime() : NaN
  const expired = lease.is_expired === true || (Number.isFinite(expires) && expires <= now)
  if (expired) return <span>{stale ? '上次租约已到期' : '租约已到期'} · {lease.holder} · 请刷新确认</span>
  if (!Number.isFinite(expires) || lease.remaining_seconds === 0) return <span>租约有效期未知 · {lease.holder} · 请刷新确认</span>
  return <span>{stale ? '上次由' : '由'} <b style={{ color: 'var(--text)' }}>{lease.holder}</b> 持有{stale ? '；当前状态未知' : `（剩约 ${Math.max(0, Math.ceil((expires - now) / 1000))} 秒）`}</span>
}

export function OrchestratorPage() {
  const [statusFilter, setStatusFilter] = useState<'' | WorkStatus>('')
  const [now, setNow] = useState(Date.now)
  const readList = useCallback((signal: AbortSignal) => getWorkItems(statusFilter, signal), [statusFilter])
  const stats = useMonitorRead('stats', getWorkStats)
  const queue = useMonitorRead(`list:${statusFilter}`, readList)
  const lease = useMonitorRead('lease', getWriterLease)
  useEffect(() => {
    // 只更新结果年龄/租约剩余时间，不轮询网络，不领取或执行工作。
    const timer = window.setInterval(() => setNow(Date.now()), 15_000)
    return () => window.clearInterval(timer)
  }, [])
  const visible = queue.data?.items ?? []
  const countBy = (status: WorkStatus) => stats.data?.by_status[status]
  const unknownCount = stats.data ? stats.data.total - WORK_MONITOR_STATUSES.reduce((sum, status) => sum + stats.data!.by_status[status], 0) : 0

  return (
    <V4Shell>
      <section aria-label="工作项全库统计" data-work-stats>
        <div className="flex flex-wrap items-center gap-2 mt-3 text-[11.5px]" style={{ color: 'var(--muted)' }}>
          <span>{stats.data ? `全库 ${stats.data.total} 项` : '全库计数未知'} · 只读监控</span>
          {unknownCount > 0 && <span>含 {unknownCount} 项未知状态，见全部列表</span>}
          <button type="button" className="btn sm ml-auto" disabled={stats.loading} onClick={() => void stats.refresh()}>{stats.error ? '重试统计' : '刷新统计'}</button>
        </div>
        <ReadFeedback label="统计" state={stats} now={now} />
      <div className="grid grid-cols-3 md:grid-cols-6 gap-3 mt-2 mb-1.5">
        {WORK_MONITOR_STATUSES.map((s) => {
          const on = statusFilter === s
          const hot = (s === 'dead_letter' || s === 'conflict') && (countBy(s) ?? 0) > 0
          return (
            <button
              key={s}
              type="button"
              aria-pressed={on}
              aria-label={`${STATUS_LABEL[s]}：${countBy(s) ?? "未知"}`}
              onClick={() => setStatusFilter(on ? '' : s)}
              className="text-left cursor-pointer transition-all"
              style={{
                background: 'var(--surface)', border: `1px solid ${on ? 'var(--accent)' : 'var(--border)'}`,
                borderRadius: 'var(--radius)', padding: '13px 15px', boxShadow: 'var(--shadow)',
                outlineColor: 'var(--focus-ring)',
              }}
            >
              <div className="text-[22px] font-bold leading-tight" style={{ color: hot ? 'var(--danger-ink)' : on ? 'var(--accent-ink)' : 'var(--text)' }}>
                {countBy(s) ?? "—"}
              </div>
              <div className="text-[11.5px] mt-0.5" style={{ color: 'var(--muted)' }}>{STATUS_LABEL[s]}</div>
            </button>
          )
        })}
      </div>
      </section>

      {/* 队列与租约优先；窄窗口改为上下布局。 */}
      <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_300px] gap-[18px] mt-4 items-start">
        {/* 左：整理工作队列 */}
        <div>
          <div data-work-queue role="region" aria-label="整理工作队列" aria-busy={queue.loading} style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', boxShadow: 'var(--shadow)', overflow: 'hidden' }}>
            <div className="px-[15px] py-[11px] border-b flex flex-wrap items-center gap-2" style={{ borderColor: 'var(--border)' }}>
              <b className="text-[13px]">整理工作队列</b>
              <span className="chip soft">{statusFilter ? STATUS_LABEL[statusFilter] : '全部状态'}</span>
              {statusFilter && <button type="button" className="btn sm" onClick={() => setStatusFilter('')}>查看全部</button>}
              <button type="button" className="btn sm ml-auto" disabled={queue.loading} onClick={() => void queue.refresh()}>{queue.error ? '重试队列' : '刷新队列'}</button>
            </div>
            <div className="px-[15px] py-2 border-b" style={{ borderColor: 'var(--border)' }}>
              <ReadFeedback label="队列" state={queue} now={now} />
              <div className="text-[11.5px] mt-1" style={{ color: 'var(--muted)' }}>
                {queue.data ? `本批 ${visible.length} 条` : '本批行数未知'}
                {stats.data && ` · ${statusFilter ? '此状态' : '全库'}统计 ${statusFilter ? stats.data.by_status[statusFilter] : stats.data.total} 项`}
                {` · 按创建时间倒序，最多 ${WORK_MONITOR_LIMIT} 条`}
              </div>
            </div>
            <div className="max-h-[420px] overflow-y-auto">
            {queue.data === null ? (
              <div className="empty">{queue.error ? '工作项列表未知，请重试队列。' : '正在读取工作项…'}</div>
            ) : visible.length === 0 ? (
              <div className="empty">
                {isStale(queue, now) ? '上次读取为 0 条；当前队列未知，请刷新确认。'
                  : statusFilter ? `本次读取没有「${STATUS_LABEL[statusFilter]}」状态的工作项` : '本次读取队列为空，可由人或 agent 通过 CLI 入队。'}
              </div>
            ) : (
              visible.map((w) => {
                const statusLabel = STATUS_LABEL[w.status as WorkStatus] ?? `未知状态（${w.status}）`
                const [lb, col] = WORK_TYPE_META[w.work_type] ?? [w.work_type, 'var(--muted)']
                const qiBg =
                  w.status === 'running' ? 'rgba(181,234,215,.22)'
                  : w.status === 'dead_letter' ? 'var(--danger-soft)'
                  : 'transparent'
                return (
                  <div
                    key={w.id}
                    data-work-row
                     className="flex flex-wrap items-center gap-2.5 px-[15px] py-2.5 border-b last:border-b-0 text-[12.2px]"
                    style={{ borderColor: 'var(--border)', background: qiBg }}
                  >
                    <span
                      className="text-[10.5px] font-semibold px-2 py-0.5 rounded-full max-w-[100px] truncate shrink-0"
                       title={w.work_type}
                      style={{ background: col, color: w.work_type === 'advisor' ? 'var(--action-text)' : 'var(--text)' }}
                    >
                      {lb}
                    </span>
                    <div className="flex-1 min-w-[100px]">
                      {/* S13：裸 uuid 人读不懂 —— 展示短 id（前 8 位），title 悬浮给完整 target_type:id */}
                      <div
                        className="truncate"
                        title={`${w.target_type}:${w.target_id}`}
                        style={{ color: w.status === 'done' ? 'var(--muted)' : 'var(--text)', textDecoration: w.status === 'done' ? 'line-through' : 'none' }}
                      >
                        {`${w.target_type}:${w.target_id.length > 8 ? w.target_id.slice(0, 8) + '…' : w.target_id}`}
                      </div>
                      <div className="text-[10.8px] mt-0.5" style={{ color: 'var(--muted)' }}>
                        {statusLabel}
                        {' · '}第 {w.attempts} 次尝试{w.tokens_used != null && ` · ${w.tokens_used} tokens`}
                      </div>
                      {w.result && <div className="text-[10.8px] mt-0.5 truncate" title={w.result} style={{ color: 'var(--muted)' }}>{w.result}</div>}
                    </div>
                    <span className={`${STATUS_CHIP[w.status as WorkStatus] ?? 'chip soft'} whitespace-nowrap max-w-full truncate`} title={statusLabel}>{statusLabel}</span>
                    <span className="text-[10.5px] shrink-0" style={{ color: 'var(--muted)', fontVariantNumeric: 'tabular-nums' }}>
                      {fmtTime(w.updated_at)}
                    </span>
                  </div>
                )
              })
            )}
            </div>
          </div>

        </div>

        <section className="card min-w-0" aria-label="写者租约" data-writer-lease aria-busy={lease.loading}>
          <div className="flex flex-wrap items-center gap-2 mb-2">
            <b className="text-[13px]">写者租约</b>
            <button type="button" className="btn sm ml-auto" disabled={lease.loading} onClick={() => void lease.refresh()}>{lease.error ? '重试租约' : '刷新租约'}</button>
          </div>
          <ReadFeedback label="租约" state={lease} now={now} />
          <div className="mt-3 px-3 py-2 text-[12px] leading-relaxed break-all" style={{ borderRadius: 'var(--radius-sm)', background: 'var(--surface2)', border: '1px solid var(--border)', color: 'var(--muted)' }}>
            {lease.data ? <LeaseResult lease={lease.data} stale={isStale(lease, now)} now={now} />
              : lease.error ? '写者租约未知，请重试。' : '正在读取写者租约…'}
          </div>
          <p className="text-[11.5px] leading-relaxed mt-3" style={{ color: 'var(--muted)' }}>仅展示最近一次读取结果。领取与写入由人或外部 agent 主动执行。</p>
          <Link to="/insights" className="inline-block mt-2 text-[12px] no-underline" style={{ color: 'var(--accent-ink)' }}>查看生成的建议 →</Link>
        </section>
      </div>
      <details className="card mt-5" data-orchestrator-help>
        <summary className="cursor-pointer text-[13px] font-semibold">架构与 CLI 接入说明</summary>
      {/* L1-L4 四层架构卡 */}
      <div className="flex flex-col gap-2.5 mt-4">
        {LAYERS.map((L) => (
          <div
            key={L.n}
            style={{
              background: 'var(--surface)', border: `1px solid ${L.ext ? 'var(--accent)' : 'var(--border)'}`,
              borderRadius: 'var(--radius)', boxShadow: L.ext ? '0 0 0 3px rgba(232,144,124,.12), var(--shadow)' : 'var(--shadow)',
              overflow: 'hidden',
            }}
          >
            <div className="flex items-center gap-3 px-[15px] py-3">
              <span
                className="w-[26px] h-[26px] rounded-[9px] grid place-items-center text-[11px] font-bold shrink-0"
                style={{ color: L.ext ? 'var(--action-text)' : 'var(--text)', background: L.ext ? 'var(--action-bg)' : 'var(--surface2)' }}
              >
                {L.n}
              </span>
              <div className="min-w-0">
                <div className="text-[13.5px] font-semibold" style={{ color: 'var(--text)' }}>{L.t}</div>
                <div className="text-[11px] mt-0.5" style={{ color: 'var(--muted)' }}>{L.w}</div>
              </div>
              <span
                className="ml-auto text-[10.5px] font-semibold px-[9px] py-0.5 rounded-full shrink-0"
                style={L.ext
                  ? { background: 'var(--action-bg)', color: 'var(--action-text)' }
                  : { background: 'var(--surface2)', color: 'var(--ok-ink)' }}
              >
                {L.ext ? '外部' : '内置'}
              </span>
            </div>
            <div className="px-[15px] pb-3 flex flex-wrap gap-1.5">
              {L.items.map((it) => {
                const strong = it.startsWith('工作队列') || it.startsWith('embedding') || it.startsWith('永不自动')
                return (
                  <span
                    key={it}
                    className="text-[11.2px] px-[9px] py-[3px] rounded-[7px]"
                    style={{ background: 'var(--surface2)', border: '1px solid var(--border)', color: strong ? 'var(--text)' : 'var(--muted)', fontWeight: strong ? 600 : 400 }}
                  >
                    {it}
                  </span>
                )
              })}
            </div>
          </div>
        ))}
      </div>

          {/* note-tip 说明条 */}
          <div
            className="mt-3 text-[11.8px] leading-relaxed"
            style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius-sm)', padding: '10px 13px', color: 'var(--muted)' }}
          >
            <b style={{ color: 'var(--text)' }}>为什么要有队列：</b>
            本页只读监控 CLI 工作项，与任务卡分开。人或 agent 通过 CLI 入队，
            <code className="mx-0.5 px-1 rounded" style={{ background: 'var(--surface2)', fontFamily: 'ui-monospace,Consolas,monospace' }}>work claim</code>
            领取带 5 分钟租约；过期项在下一次领取时回收。本页不领取、不执行。
          </div>
        <div className="mt-4 text-[12px] leading-relaxed break-words" style={{ background: 'var(--surface2)', border: '1px solid var(--border)', borderRadius: 'var(--radius-sm)', padding: '12px 14px', color: 'var(--text)', fontFamily: 'ui-monospace,Consolas,monospace' }}>
          <div>tridea work claim --by agent:hermes</div>
          <div>tridea insight add --writer agent:hermes …</div>
          <div className="mt-2" style={{ color: 'var(--muted)' }}>tridea skill 可导出完整接入说明；work claim 领取工作项，task claim 领取任务卡。</div>
        </div>
      </details>
    </V4Shell>
  )
}
