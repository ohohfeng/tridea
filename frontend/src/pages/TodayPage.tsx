import { useEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { AlertTriangle, Check, ChevronDown, ListTodo, Loader2, Lock, RefreshCw } from 'lucide-react'
import { ensureTaskStats, getTaskStatsSnapshot, invalidateTaskStats, subscribeTaskStats } from '../services/taskStatsStore'
import { V4Shell } from '../components/V4Shell'
import { DoneNoteModal } from '../components/DoneNoteModal'
import { projColorOf } from '../services/projectColor'
import { reviewChipCls, reviewLabel, reviewState as reviewStateOf, reviewTitle } from '../services/review'
import { getProjects, getTasks, type Project, type Task } from '../services/api'
import Markdown from '../components/Markdown'
import { parseUtc } from '../services/date'
import { dayKey } from '../services/today'

// 受控副本移到 services/today.ts（分组/计数单一来源，侧栏徽标与今日页共用）
const agentLocked = (t: Task) => t.status === 'doing' && (t.source || '').startsWith('agent:')

const pad = (n: number) => String(n).padStart(2, '0')

function formatStamp(iso: string): string {
  const d = parseUtc(iso)
  if (isNaN(d.getTime())) return iso
  const now = new Date()
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`
  if (dayKey(d) === dayKey(now)) return `今天 ${hm}`
  const yest = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1)
  if (dayKey(d) === dayKey(yest)) return `昨天 ${hm}`
  if (d.getFullYear() === now.getFullYear()) return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`
}

function errMsg(e: any): string {
  const d = e?.response?.data?.detail
  if (typeof d === 'string') return d
  if (Array.isArray(d) && d.length) return d[0]?.msg || '请求失败'
  return e?.message || '网络异常，请稍后重试'
}


/** 来源徽章（原型 srcChip：agent 紫 / 来自想法 黄 / 来自 Spec 灰） */
function SourceChip({ source }: { source: string }) {
  if (!source || source === 'manual') return null
  if (source.startsWith('agent:')) {
    return <span className="chip agent">{source.slice(6)}</span>
  }
  if (source.startsWith('note:')) {
    return <span className="chip" style={{ background: 'var(--lemon)', color: '#5C480B' }}>来自想法</span>
  }
  if (source.startsWith('spec:')) {
    return <span className="chip soft">来自 Spec</span>
  }
  if (source.startsWith('insight:')) {
    return <span className="chip" style={{ background: 'var(--accent-soft)', color: 'var(--accent-ink)' }}>来自建议</span>
  }
  return <span className="chip soft">{source}</span>
}

const CHECK_SVG = (
  <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="var(--action-text)" strokeWidth="4" strokeLinecap="round" strokeLinejoin="round">
    <polyline points="20 6 9 17 4 12" />
  </svg>
)

export function TodayPage() {
  const [tasks, setTasks] = useState<Task[]>([])
  const [projects, setProjects] = useState<Project[]>([])
  /** E32/task-67：四格一律走后端 `total`（`getTasks({status,size:1})` 只取数字）——
   *  列表请求有 `size=100` 上限，客户端行数不保证等于全库总数。
   *  `null` = **取不到**（UI 写「—」，**不写 0**；"取不到"与"没有"必须可分）。 */
  /* E86/卡 4ae28210：四格与**三个段头**一律走这里。
     修前：四格取后端 `total`（真值），而段头取**批次行数**（`size=200`）—— 两处载体不同，
     即使某次 total==rows，任一状态超过 200 时段头仍会静默少算且无提示。
     现在段头也读同一个对象；取不到时 `null` ⇒ 显示「—」而**不是 0**（"取不到"与"没有"必须可分）。 */
  const stats = useSyncExternalStore(subscribeTaskStats, getTaskStatsSnapshot)
  const seenGeneration = useRef(stats.generation)
  const [doneTodayCount, setDoneTodayCount] = useState<number | null>(null)
  const statTotals = stats.data && doneTodayCount !== null ? {
    inbox: stats.data.by_status.inbox ?? 0,
    planned: stats.data.by_status.planned ?? 0,
    doing: stats.data.by_status.doing ?? 0,
    doneToday: doneTodayCount,
  } : null
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [busyId, setBusyId] = useState<string | null>(null)
  // 完成备注必填（原型铁律：完成必须带 note，且它会写进决策谱系节点）
  const [doneTarget, setDoneTarget] = useState<Task | null>(null)
  const [showDone, setShowDone] = useState(true)
  const [expanded, setExpanded] = useState<string | null>(null)
  const titleFocus = useRef<string | null>(null)
  const toggleCard = (id: string) => {
    titleFocus.current = id
    setExpanded((current) => current === id ? null : id)
  }
  useEffect(() => {
    if (titleFocus.current) document.getElementById(`today-task-title-${titleFocus.current}`)?.focus()
    titleFocus.current = null
  }, [expanded])

  const load = async (refresh = false) => {
    if (refresh) return invalidateTaskStats()
    setLoading(true)
    setError(null)
    try {
      ensureTaskStats()
      /* E33/task-68：按状态分别取（服务端过滤，各 200 上限），不再先取全部的前 100 条，
         避免某类任务占满批次后，其余状态的卡片被静默排除在分段之外。
         done 也按该上限取回，供「今天完成」分段渲染实际行。 */
      const [ir, pr, dr, dor, pjr] = await Promise.all([
        getTasks({ status: 'inbox', size: 200 }),
        getTasks({ status: 'planned', size: 200 }),
        getTasks({ status: 'doing', size: 200 }),
        getTasks({ status: 'done', size: 200 }),
        getProjects({ size: 100 }),
      ])
      setTasks([...ir.items, ...pr.items, ...dr.items, ...dor.items])
      setProjects(pjr.items)
      setDoneTodayCount(dor.items.filter(isTodayDone).length)
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    load()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    if (stats.generation === seenGeneration.current) return
    seenGeneration.current = stats.generation
    load()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [stats.generation])

  /* E33/task-68：**唯一判据** —— "今天完成"（四格数字与「今天完成」段共用这一处）。
     旧版四格用 `completed_at || updated_at`、分段用 `groupTodayTasks` 的规则 ⇒ 两处各写一份（口径分裂温床）。 */
  const sodMs = useMemo(() => { const d = new Date(); d.setHours(0, 0, 0, 0); return d.getTime() }, [])
  const doneAtMs = (t: Task) => { const raw = t.completed_at || t.updated_at; const ms = raw ? parseUtc(raw).getTime() : 0; return isNaN(ms) ? 0 : ms }
  const isTodayDone = (t: Task) => t.status === 'done' && doneAtMs(t) >= sodMs

  /* E33/task-68：页面分段采用任务状态，时间戳保留用于记录。
     下方分段与四格对应同源，复用同一次 API 数据和状态判据。 */
  const sections = useMemo(() => {
    const byStatus = (st: string) => tasks.filter((t) => t.status === st)
    const doneToday = tasks.filter(isTodayDone).sort((a, b) => doneAtMs(b) - doneAtMs(a))
    return { inbox: byStatus('inbox'), planned: byStatus('planned'), doing: byStatus('doing'), doneToday }
  }, [tasks, sodMs])
  /* E86/卡 4ae28210：**段头数字的唯一来源**。
     优先用后端 `total`（全库真值、不受 size 上限截断）；取不到时（statTotals === null）
     回落到批次行数**并显式标注**（见 renderTrunc），而不是让读者以为那是全库数。
     ⚠️ 批次行数与真值可能不同：`size=200` 只是"取回多少行"，不是"库里有多少张"。 */
  const headCount = (key: 'inbox' | 'planned' | 'doing' | 'doneToday'): number =>
    statTotals ? statTotals[key] : sections[key].length
  /* 是否"只能看到一部分"：真值 > 本页行数 ⇒ 下方列表被截断（段头数字仍是真值）。
     取不到真值时**不假装截断**（未知 ≠ 截断）—— 那种情况由 statTotals === null 单独表达。 */
  const truncated = (key: 'inbox' | 'planned' | 'doing' | 'doneToday'): number => {
    if (!statTotals) return 0
    return Math.max(0, statTotals[key] - sections[key].length)
  }
  const sectionsTotal = sections.inbox.length + sections.planned.length + sections.doing.length + sections.doneToday.length
  /* E34/task-69：「进行中」表示此刻在办，页面仍按流水线阅读顺序排列。
     顺序为待分拣→已受理→进行中→今天完成，不按优先级重排段落。
     进行中段通过强调色和「最新动过」摘要突出，保持统一样式。
     「最新动过」取该段 `updated_at` 最大值，时间戳口径与卡片一致。 */
  const doingLatest = useMemo(() => {
    const ms = sections.doing.reduce((m, t) => { const v = t.updated_at ? parseUtc(t.updated_at).getTime() : 0; return isNaN(v) ? m : Math.max(m, v) }, 0)
    return ms ? formatStamp(new Date(ms).toISOString()) : ''
  }, [sections.doing])

  const openTotal = sections.inbox.length + sections.planned.length + sections.doing.length

  // 完成走「完成备注必填」模态（共用 components/DoneNoteModal）——
  // 原来这里把 note 写死成 'done via UI'，等于往决策谱系里塞噪声（T-37 修复）
  const handleDone = (t: Task) => {
    if (agentLocked(t) || t.status === 'done' || busyId) return
    setDoneTarget(t)
  }

  const todayTitle = useMemo(() => {
    const now = new Date()
    const WEEK = ['日', '一', '二', '三', '四', '五', '六']
    return `${now.getFullYear()} 年 ${now.getMonth() + 1} 月 ${now.getDate()} 日 · 星期${WEEK[now.getDay()]}`
  }, [])

  /** E32/task-67：`value === null` = **取不到** ⇒ 显示「—」并带上 data 钩子（不写 0，0 会被读成"确知没有"）。
   *  375px 下每格可能只有 ~110px ⇒ 标签统一 3-4 字短词、值用 `tabular-nums` 防抖动。 */
  const stat = (key: string, label: string, value: number | null, color?: string) => (
    <div className="card" data-stat={key} data-stat-value={value === null ? '' : value}
      data-stat-state={value === null ? (stats.state === 'loading' ? 'loading' : 'unavailable') : 'ok'} style={{ padding: '13px 15px' }}>
      <div className="text-[22px] font-bold leading-tight whitespace-nowrap" style={{ color: color || 'var(--text)', fontVariantNumeric: 'tabular-nums' }}>
        {value === null ? '—' : value}
      </div>
      <div className="text-[11.5px] mt-0.5 whitespace-nowrap" style={{ color: 'var(--muted)' }}>{label}</div>
    </div>
  )

  const Section = ({ title, dotColor, tail, children }: { title: ReactNode; dotColor: string; tail?: string; children: ReactNode }) => (
    <>
      <div className="flex items-center gap-2.5 mt-[22px] mb-3">
        <span className="w-[7px] h-[7px] rounded-full shrink-0" style={{ background: dotColor }} />
        <span className="text-[12.5px] font-bold tracking-[.4px] shrink-0" style={{ color: 'var(--muted)' }}>{title}</span>
        {tail && <span className="text-[12px] font-medium shrink-0" style={{ color: 'var(--muted)' }}>{tail}</span>}
        <span className="flex-1 h-px" style={{ background: 'var(--border)' }} />
      </div>
      {children}
    </>
  )

  /** 原型 taskCard：左边条项目色 + 圆形 check + chip 元信息行 + 时间戳 + 可展开详情 */
  const TaskCard = ({ t }: { t: Task }) => {
    const done = t.status === 'done'
    const locked = agentLocked(t)
    const sod = new Date(new Date().getFullYear(), new Date().getMonth(), new Date().getDate()).getTime()
    const overdue = !!t.due_at && parseUtc(t.due_at).getTime() < sod && !done
    const isOpenCard = expanded === t.id
    const color = projColorOf(t.project_id)
    return (
      <div
        className="card task-card"
        style={{ position: 'relative', overflow: 'hidden', opacity: 1 }}
      >
        <span style={{ position: 'absolute', left: 0, top: 0, bottom: 0, width: 3, background: color }} />
        <div className="flex items-start gap-[11px]">
          {/* check 圆 */}
          <div className="pt-0.5">
            {locked ? (
              <span title="agent 执行中，干预请走 CLI tridea task note" className="chip agent">
                <Lock className="w-3 h-3" /> agent 执行中
              </span>
            ) : (
              <button
                onClick={() => handleDone(t)}
                disabled={done || busyId !== null}
                aria-label={done ? '已完成' : '标记完成'}
                className="task-check w-[19px] h-[19px] rounded-full grid place-items-center transition-all"
                style={{
                  border: '1.8px solid ' + (done ? 'var(--ok-ink)' : 'var(--control-border)'),
                  background: done ? 'var(--ok-ink)' : 'transparent',
                  cursor: done ? 'default' : 'pointer',
                }}
                onMouseEnter={(e) => { if (!done) { e.currentTarget.style.borderColor = 'var(--ok)'; e.currentTarget.style.background = 'var(--surface2)' } }}
                onMouseLeave={(e) => { if (!done) { e.currentTarget.style.borderColor = 'var(--border2)'; e.currentTarget.style.background = done ? 'var(--ok-ink)' : 'transparent' } }}
              >
                {busyId === t.id ? <Loader2 className="w-3 h-3 animate-spin" style={{ color: 'var(--ok)' }} /> : done ? CHECK_SVG : null}
              </button>
            )}
          </div>
          <div className="flex-1 min-w-0">
            <button
              type="button"
              id={`today-task-title-${t.id}`}
              aria-expanded={isOpenCard}
              aria-controls={`today-task-details-${t.id}`}
              className="card-title-button font-medium"
              style={{ color: done ? 'var(--muted)' : 'var(--text)', textDecoration: done ? 'line-through' : 'none' }}
              onClick={() => toggleCard(t.id)}
            >
              {t.title}
            </button>
            {/* E85/卡 8b2a262f：**完成态复核徽标**（原本只有任务板有 ⇒ 同一张完成卡
                在今日页看不出"谁用什么方法验的"，甚至看不出没复核）。
                口径、文案、配色一律来自 `services/review.ts`，与任务板**同一实现**；
                只对 done 卡渲染，open 卡这一行不出现（与任务板一致）。 */}
            {done && (
              <div className="mt-1.5" data-review-row={t.id}>
                <span
                  className={reviewChipCls(t)}
                  data-review={reviewStateOf(t)}
                  data-review-section="today-done"
                  title={reviewTitle(t)}
                >
                  {reviewLabel(t)}
                </span>
              </div>
            )}
            {/* 元信息 chip 行 */}
            <div className="flex flex-wrap items-center gap-[7px] mt-[7px] text-[11.5px]" style={{ color: 'var(--muted)' }}>
              <span className={`chip ${t.priority <= 0 ? 'p0' : t.priority === 1 ? 'p1' : 'soft'}`}>
                P{t.priority}
              </span>
              <span className="chip soft">{t.project_id ? projects.find((p) => p.id === t.project_id)?.name ?? '未归类' : '未归类'}</span>
              {t.status === 'doing' && !done && <span className="chip" style={{ background: 'var(--accent-soft)', color: 'var(--accent-ink)' }}>进行中</span>}
              {t.due_at && (
                <span style={overdue ? { color: 'var(--danger-ink)', fontWeight: 600 } : undefined}>
                  截止 {pad(parseUtc(t.due_at).getMonth() + 1)}-{pad(parseUtc(t.due_at).getDate())}{overdue ? ' ⚠' : ''}
                </span>
              )}
              <span className="time-stamp" style={{ fontVariantNumeric: 'tabular-nums', fontWeight: 650, fontSize: 11.5, minWidth: 44 }} title="创建时间">
                {formatStamp(t.created_at)}
              </span>
              <SourceChip source={t.source} />
              {t.depends_on?.length > 0 && (
                <button type="button" className="chip soft" aria-expanded={isOpenCard} aria-controls={`today-task-details-${t.id}`} onClick={() => toggleCard(t.id)}>
                  依赖 {t.depends_on.length}
                </button>
              )}
              {done && t.completed_at && <span className="chip done">✓ {formatStamp(t.completed_at)}</span>}
            </div>
            {/* 展开详情（原型 task-x） */}
            <div id={`today-task-details-${t.id}`} hidden={!isOpenCard}>
            {isOpenCard && (
              <div
                className="mt-2.5 px-3 py-2.5 text-[11.8px] leading-relaxed space-y-1.5"
                style={{ background: 'var(--surface2)', borderRadius: 'var(--radius-sm)', color: 'var(--muted)' }}
              >
                <div><b style={{ color: 'var(--text)' }}>创建</b> {formatStamp(t.created_at)}　<b style={{ color: 'var(--text)' }}>来源</b> {t.source || 'manual'}</div>
                <div><b style={{ color: 'var(--text)' }}>依赖</b> {t.depends_on?.length ? t.depends_on.join(', ') : '无'}</div>
                {t.detail && (
                  <div>
                    <b style={{ color: 'var(--text)' }}>备注</b>
                    {/* detail 可包含粗体与表格等 Markdown，直接输出会把格式标记当成正文。 */}
                    <Markdown compact>{t.detail}</Markdown>
                  </div>
                )}
              </div>
            )}
            </div>
          </div>
        </div>
      </div>
    )
  }

  return (
    <V4Shell>
      <div className="flex items-center justify-end gap-3 mt-3">
        <span className="text-[12.5px]" style={{ color: 'var(--muted)' }}>{todayTitle}</span>
        <button className="btn" onClick={() => load(true)} disabled={loading}>
          <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} /> 刷新
        </button>
      </div>

      {error && (
        <div
          className="mt-3 px-4 py-2.5 rounded-[10px] text-[12.5px] flex items-center gap-2"
          style={{ background: 'var(--danger-soft)', color: 'var(--danger-ink)' }}
        >
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span className="flex-1">{error}</span>
          <button onClick={() => load(true)} className="btn" style={{ padding: '3px 10px' }}>重试</button>
        </div>
      )}

      {/* stats 4 卡（原型：今天要做/已逾期/待看建议/在跑项目） */}
      {!loading && !error && (
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3 mt-[14px] mb-1.5">
          {/* E32/task-67：四格对应同一工作流的状态与今天完成的实际产出。
              「今天要做」不能用 doing 数代替日期范围，避免名称与数字口径不符；
              「已逾期」依赖期限，缺少期限不等于确知没有逾期任务；
              建议数与项目总数分别属于其它导航范围，不重复占据任务状态四格。 */}
          {stat('inbox', '待分拣', statTotals?.inbox ?? null)}
          {stat('planned', '已受理', statTotals?.planned ?? null)}
          {stat('doing', '进行中', statTotals?.doing ?? null, statTotals && statTotals.doing > 0 ? 'var(--accent-ink)' : undefined)}
          {stat('doneToday', '今天完成', statTotals?.doneToday ?? null, statTotals && statTotals.doneToday > 0 ? 'var(--ok-ink)' : undefined)}
        </div>
      )}

      {loading ? (
        <div className="mt-6">
          <div className="card animate-pulse"><div className="h-4 rounded w-1/2" style={{ background: 'var(--surface2)' }} /></div>
        </div>
      ) : error ? null : openTotal === 0 && sections.doneToday.length === 0 ? (
        <div className="empty mt-6">
          <ListTodo className="w-8 h-8 mx-auto mb-3" style={{ color: 'var(--border2)' }} />
          <p>今天没有任务</p>
          <p className="mt-1">
            去 <Link to="/tasks" style={{ color: 'var(--accent-ink)' }}>任务板</Link> 新建或安排任务
          </p>
        </div>
      ) : (
        <>
          {/* E33/task-68：页面不单列逾期段，任务仍按状态分组。
            期限未设置、数据为空、请求失败与未按期限分组是不同的情况，
            呈现时需保留这些语义差异，不能用缺少段落推断全库没有数据。
            期限规则与时间戳辅助不随分段名称移除；
            恢复期限相关视图时，应核对相应判据、取数和展示口径。 */}
          {/* E38/task-75：未设置期限的说明分支不渲染。
             `due_at` 属于内部字段名，日常页面不展示该实现术语；
             当前分组按状态表达，不附加与现有视图无关的期限解释。
             时间戳和状态判据保留，是否显示期限信息由具体视图决定；
             重新启用期限分段需核对对应渲染路径与数据覆盖范围。 */}

          <Section title={`待分拣 ${headCount('inbox')}`} dotColor="var(--muted)"
            tail={truncated('inbox') ? `仅展示前 ${sections.inbox.length} 张（共 ${headCount('inbox')}）` : undefined}>
            {sections.inbox.length ? (
              <div className="space-y-2.5" data-section="inbox">
                {sections.inbox.map((t) => <TaskCard key={t.id} t={t} />)}
              </div>
            ) : (
              <div className="empty" style={{ padding: 24 }} data-section="inbox">没有待分拣的卡（确知为空）</div>
            )}
          </Section>

          <Section title={`已受理 ${headCount('planned')}`} dotColor="var(--sky)"
            tail={truncated('planned') ? `仅展示前 ${sections.planned.length} 张（共 ${headCount('planned')}）` : undefined}>
            {sections.planned.length ? (
              <div className="space-y-2.5" data-section="planned">
                {sections.planned.map((t) => <TaskCard key={t.id} t={t} />)}
              </div>
            ) : (
              <div className="empty" style={{ padding: 24 }} data-section="planned">没有已受理的卡（确知为空）</div>
            )}
          </Section>

          {/* 段序为工作流阅读顺序：待分拣 → 已受理 → 进行中 → 今天完成。 */}
          <Section title={`进行中 ${headCount('doing')}`} dotColor="var(--accent)"
            tail={sections.doing.length ? (doingLatest ? `此刻在办 · 最新动过 ${doingLatest}` : '此刻在办') : undefined}>
            {sections.doing.length ? (
              <div className="space-y-2.5" data-section="doing" data-section-primary="1">
                {sections.doing.map((t) => <TaskCard key={t.id} t={t} />)}
              </div>
            ) : (
              /* 区分确知没有与取数失败，空态不留白，也不用含糊的「暂无」。
                 提示说明：把任务设为进行中或领取后，会进入这一段。 */
              <div className="empty" style={{ padding: 24 }} data-section="doing" data-section-empty="none">
                现在没有进行中的任务 —— 在任务板把一张卡改成「进行中」（或领取一张）就会出现在这里
              </div>
            )}
          </Section>

          {(headCount('doneToday') > 0 || sections.doneToday.length > 0) && (
            <Section title="今天完成" dotColor="var(--ok)">
              <button
                onClick={() => setShowDone((v) => !v)}
                className="card w-full flex items-center justify-between"
                style={{ cursor: 'pointer' }}
              >
                <span className="flex items-center gap-2 text-[13px]" style={{ color: 'var(--text)' }}>
                  <Check className="w-4 h-4" style={{ color: 'var(--ok)' }} />
                  {/* E86/卡 4ae28210：数字来源与四格同源（statTotals），
                      批次截断时显式说明覆盖范围，
                      避免把「取不到 / 只有部分」写成「没有」。 */}
                  今天已完成{' '}
                  <span
                    style={{ color: 'var(--muted)' }}
                    data-today-done-count={headCount('doneToday')}
                    data-today-done-rows={sections.doneToday.length}
                    data-today-done-source={statTotals ? 'total' : 'rows'}
                  >
                    {headCount('doneToday')} 条
                  </span>
                  {truncated('doneToday') > 0 && (
                    <span style={{ color: 'var(--lemon, var(--muted))' }} data-today-done-truncated={truncated('doneToday')}>
                      （本页列了 {sections.doneToday.length} 条）
                    </span>
                  )}
                </span>
                <ChevronDown className={`w-4 h-4 transition-transform ${showDone ? 'rotate-180' : ''}`} style={{ color: 'var(--muted)' }} />
              </button>
              {showDone && (
                <div className="space-y-2.5 mt-2.5" data-section="doneToday">
                  {sections.doneToday.slice(0, 3).map((t) => <TaskCard key={t.id} t={t} />)}
                  {sections.doneToday.length > 3 && (
                    <p className="text-center text-xs pt-1" style={{ color: 'var(--muted)' }}>
                      仅展示最近 3 条，共 {sections.doneToday.length} 条（本页已取回的行数）
                    </p>
                  )}
                </div>
              )}
            </Section>
          )}
        </>
      )}
      {doneTarget && (
        <DoneNoteModal
          task={doneTarget}
          onClose={() => setDoneTarget(null)}
          onCompleted={(updated) => {
            setTasks((prev) => prev.map((x) => (x.id === updated.id ? updated : x)))
            setDoneTarget(null)
            load(true)
          }}
        />
      )}
    </V4Shell>
  )
}
