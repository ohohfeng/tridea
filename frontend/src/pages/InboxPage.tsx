import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, Archive, ArrowRight, ArrowUpRight, Check, Inbox, Loader2, Pencil, RefreshCw, X, PenLine } from 'lucide-react'
import { Link } from 'react-router-dom'
import { V4Shell } from '../components/V4Shell'
import { invalidateTaskStats } from '../services/taskStatsStore'
import {
  createNote,
  createTask,
  generateCombo,
  getChatConfig,
  getNotes,
  getProjects,
  getTasks,
  type Note,
  type Project,
  type Task,
} from '../services/api'

import { parseUtc } from '../services/date'
import { MarkdownInline } from '../components/Markdown'
import { NoteViewModal } from '../components/NoteViewModal'

const PRIORITY_LABELS = ['P0', 'P1', 'P2', 'P3']

// T-52：归属优先级 chip —— 映射与 TasksPage.tsx 的 PRIORITY_CHIP 一致（仓内只有 p0/p1 配色，
// P2/P3 落回灰底 soft；不新造颜色变量）。
const PRIORITY_CHIP = (p: number) => (p <= 0 ? 'chip p0' : p === 1 ? 'chip p1' : 'chip soft')

const pad = (n: number) => String(n).padStart(2, '0')

function formatStamp(iso: string): string {
  const d = parseUtc(iso)
  if (isNaN(d.getTime())) return iso
  const now = new Date()
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`
  const dayKey = (x: Date) => `${x.getFullYear()}-${pad(x.getMonth() + 1)}-${pad(x.getDate())}`
  if (dayKey(d) === dayKey(now)) return `今天 ${hm}`
  if (d.getFullYear() === now.getFullYear()) return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`
}

function errMsg(e: any): string {
  const d = e?.response?.data?.detail
  if (typeof d === 'string') return d
  if (Array.isArray(d) && d.length) return d[0]?.msg || '请求失败'
  return e?.message || '网络异常，请稍后重试'
}

export function InboxPage() {
  const [notes, setNotes] = useState<Note[]>([])
  const [tasks, setTasks] = useState<Task[]>([])
  const [projects, setProjects] = useState<Project[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  // promote 小表单：一次只开一个 note
  const [openId, setOpenId] = useState<string | null>(null)
  // 超长纸条默认截断，点「查看原文」显示全文。
  // 全文使用独立弹窗，不在多栏列表中内联展开，
  // 避免单张卡片变高后将同列后续卡片整体顶开。
  const [viewNote, setViewNote] = useState<Note | null>(null)
  // 「查看原文」按视觉截断判定：逐条测量 scrollHeight>clientHeight，
  // 禁用字符数猜测（窄容器内短而宽内容不足 8 行就已显示全，字符数判定会误报按钮）
  const clampEls = useRef<Map<string, HTMLSpanElement>>(new Map())
  const [clampedIds, setClampedIds] = useState<Set<string>>(new Set())
  const [title, setTitle] = useState('')
  const [projectId, setProjectId] = useState('')
  // 注意：promote 下拉的 option value 是索引（见下方 PRIORITY_LABELS.map((label, i))），提交用 parseInt()
  // —— 与 compose 下拉的「标签 value」约定不同，勿互相照抄。默认 '3' = P3。
  const [priority, setPriority] = useState('3')
  const [submitting, setSubmitting] = useState(false)

  // T-44 消费闭环：多张纸条可合并提升为一个任务，引用不要求一对一。
  // 引用关系落 tasks.evidence（["note:<id>", ...]），source 仍填首张保持 promoteMap 兼容。
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set())
  const [merging, setMerging] = useState(false)

  const [toast, setToast] = useState<string | null>(null)
  const toastTimer = useRef<number | undefined>(undefined)

  // 融合成 Combo：显式触发单条纸条的 combo 生成（对齐原型 data-combo 按钮，非自动扇出）
  const [comboing, setComboing] = useState<string | null>(null)

  // —— 写纸条卡（迁移自原型 inbox.js 的 ✍ 写纸条 交互卡）——
  const [compose, setCompose] = useState('')
  const [alsoTask, setAlsoTask] = useState(false)
  const [composeProject, setComposeProject] = useState('')
  // 注意：compose 下拉的 option value 是标签（'P0'..'P3'），提交用 PRIORITY_LABELS.indexOf()
  // 默认值必须是合法标签 'P2'（原型 inbox.js:24 的 selected）。早期写成索引 '2' 会双错：
  // ① 受控 select 匹配不到 option → 浏览器回退选中首项 P0；② indexOf('2')===-1 → 非法优先级入库。
  const [composePriority, setComposePriority] = useState<string>(PRIORITY_LABELS[2])
  const [savingNote, setSavingNote] = useState(false)

  const showToast = (m: string) => {
    setToast(m)
    window.clearTimeout(toastTimer.current)
    toastTimer.current = window.setTimeout(() => setToast(null), 2600)
  }

  const load = async () => {
    setLoading(true)
    setError(null)
    try {
      const [nr, tr, pr] = await Promise.all([getNotes(1, 100), getTasks({ size: 200 }), getProjects({ size: 100 })])
      setNotes(nr.items)
      setTasks(tr.items)
      setProjects(pr.items)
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

  useEffect(() => () => window.clearTimeout(toastTimer.current), [])

  // 38e4914c：clamp 判定逐条实测（notes 加载/展开切换/open 表单/窗口 resize 后重测）；
  // 提升表单打开中的纸条不测（弹窗是独立层，不改变列表盒模型）；集合相等即跳过 setState 防循环
  useLayoutEffect(() => {
    const measure = () => {
      const next = new Set<string>()
      for (const n of notes) {
        if (openId === n.id) continue
        const el = clampEls.current.get(n.id)
        if (el && el.scrollHeight > el.clientHeight + 1) next.add(n.id)
      }
      setClampedIds((prev) => {
        if (prev.size === next.size && [...next].every((id) => prev.has(id))) return prev
        return next
      })
    }
    measure()
    window.addEventListener('resize', measure)
    return () => window.removeEventListener('resize', measure)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [notes, openId])

  // 单向 promote 关联：task.source === "note:<id>"，Note 本体永不删改。
  // T-44：多纸条任务的完整关联在 task.evidence（["note:<id>", ...]），一并扫——
  // 每张被合并的纸条都该亮「已提升」徽标，不只是 source 首张。
  const promoteMap = useMemo(() => {
    const m = new Map<string, { count: number; lastAt: string | null }>()
    const bump = (noteId: string, createdAt: string) => {
      const cur = m.get(noteId) ?? { count: 0, lastAt: null }
      cur.count += 1
      if (!cur.lastAt || parseUtc(createdAt).getTime() > parseUtc(cur.lastAt).getTime()) cur.lastAt = createdAt
      m.set(noteId, cur)
    }
    for (const t of tasks) {
      // 同一任务里 source 与 evidence 可能引用同一张纸条（合并提升时 source=首张 + evidence 全量），
      // 每任务每纸条只计一次（Set 去重），否则首张会显示「已提升 2 次」
      const refs = new Set<string>()
      const src = t.source || ''
      if (src.startsWith('note:')) refs.add(src.slice('note:'.length))
      for (const ev of (t.evidence as string[]) || []) {
        if (typeof ev === 'string' && ev.startsWith('note:')) refs.add(ev.slice('note:'.length))
      }
      for (const noteId of refs) bump(noteId, t.created_at)
    }
    return m
  }, [tasks])

  const openForm = (note: Note) => {
    setError(null)
    setOpenId(note.id)
    setTitle(note.content.trim().slice(0, 50))
    // T-52：纸条已有归属则用它预填下拉（用户仍可自由改，不锁死不禁用）；
    // 没有归属保持现状（'' / '3'），不替用户猜。
    // 项目 id 在 projects 里查不到时不预填 —— 受控 select 匹配不到 option 会显示空白，
    // 且提交会把幽灵 id 带进任务（查不到的项目名在卡上仍显示「未知名项目」）。
    const hitProject = !!note.project_id && projects.some((p) => p.id === note.project_id)
    setProjectId(hitProject ? (note.project_id as string) : '')
    const p = note.priority
    setPriority(typeof p === 'number' && Number.isInteger(p) && p >= 0 && p <= 3 ? String(p) : '3')
  }

  /**
   * 写纸条（原型 inbox.js）：保存纸条 → POST /api/notes；
   * 勾选「同时存为任务」时附带建任务（P0-P3 映射 int 0-3，单向关联 note:<id>）。
   */
  const saveNote = async () => {
    const text = compose.trim()
    if (!text || savingNote) return
    setSavingNote(true)
    setError(null)
    try {
      const note = await createNote(text)
      if (alsoTask) {
        await createTask({
          title: text.slice(0, 80),
          project_id: composeProject || null,
          priority: PRIORITY_LABELS.indexOf(composePriority),
          source: `note:${note.id}`,
        })
        void invalidateTaskStats()
      }
      setNotes((prev) => [note, ...prev.filter((n) => n.id !== note.id)])
      setCompose('')
      setAlsoTask(false)
      showToast(alsoTask ? '已保存纸条，并已建任务' : '已保存，进入漂流瓶')
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setSavingNote(false)
    }
  }

  /**
   * 融合成 Combo（原型 inbox.js 的 data-combo 按钮）：显式调 POST /combos/generate，
   * 把单条纸条作为 parent 触发一次 combo 生成。v4 关掉了自动扇出，这里只走人工/显式触发。
   */
  /**
   * 「融合成 Combo」—— 对齐原型 interactions.js:50 的真实语义：
   *   const parents=[n, NOTES.find(x=>x.id!==cb.dataset.combo)].filter(Boolean)
   * 即「当前纸条 + 另一条不同的纸条」组成 ≥2 个 parent 再提交。
   * 原型注释原文：「对齐真实语义：POST /api/combos/generate —— ≥2 个 parent」。
   * 早期实现只传 [note.id] 会被后端 400（需 ≥2），属未对齐，勿回退。
   */
  const fuseCombo = async (note: Note) => {
    if (comboing) return
    setComboing(note.id)
    setError(null)
    try {
      const partner = notes.find((x) => x.id !== note.id)
      if (!partner) {
        setError('至少需要 2 条纸条才能融合成 Combo')
        return
      }
      // 空 key 守卫：Chat API Key 由浏览器配置提供，缺失时需在前端给出提示。
      // 空 key 请求可能导致后端空 client → 哨兵 dict → 422，因此先拦截并引导去设置页。
      const chat = getChatConfig()
      if (!chat.chat_api_key?.trim()) {
        setError('请先在设置页填写 Chat API Key，再融合 Combo')
        return
      }
      await generateCombo([note.id, partner.id])
      showToast('已提交融合，Combo 生成中…')
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setComboing(null)
    }
  }

  const promote = async (note: Note) => {
    const trimmed = title.trim()
    if (!trimmed || submitting) return
    setSubmitting(true)
    setError(null)
    try {
      const task = await createTask({
        title: trimmed,
        project_id: projectId || null,
        priority: parseInt(priority, 10),
        source: `note:${note.id}`,
      })
      void invalidateTaskStats()
      // 本地并入 tasks，计数/角标即时刷新；note 保留不动
      setTasks((prev) => [task, ...prev.filter((x) => x.id !== task.id)])
      setOpenId(null)
      showToast(`已提升为任务 · ${PRIORITY_LABELS[task.priority] ?? 'P?'}`)
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setSubmitting(false)
    }
  }

  /**
   * T-44 消费闭环：多选纸条 → 合并提升为一个任务。
   * 引用写 tasks.evidence（["note:<id>", ...]，后端结算扫它）；source 取首张（兼容 promoteMap）。
   * 已沉淀（consumed_at 非空）的纸条在勾选时就被排除，后端 422 是第二道闸。
   */
  const toggleSelect = (note: Note) => {
    if (note.consumed_at) return
    setSelectedIds((prev) => {
      const next = new Set(prev)
      if (next.has(note.id)) next.delete(note.id)
      else next.add(note.id)
      return next
    })
  }

  const mergePromote = async () => {
    const ids = [...selectedIds]
    if (ids.length < 2 || !title.trim() || merging) return
    setMerging(true)
    setError(null)
    try {
      const task = await createTask({
        title: title.trim(),
        project_id: projectId || null,
        priority: parseInt(priority, 10),
        source: `note:${ids[0]}`,
        evidence: ids.map((id) => `note:${id}`),
      })
      void invalidateTaskStats()
      setTasks((prev) => [task, ...prev.filter((x) => x.id !== task.id)])
      setSelectedIds(new Set())
      setOpenId(null)
      showToast(`已合并 ${ids.length} 张纸条提升为任务`)
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setMerging(false)
    }
  }

  return (
    <V4Shell>
      {/* task-3（ready 消费面）指路条：本页只是纸条分拣/沉淀；**任务的「待分拣」列在看板页**。
          静态提示（不拉接口），与上面「查看全部纸条」同款 Link 写法（no-underline + accent）。 */}
      <div
        data-inbox-signpost="1"
        className="text-[11.8px]"
        style={{ color: 'var(--muted)', background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius-sm)', padding: '8px 12px', margin: '0 0 4px' }}
      >
        本页是纸条分拣页；任务的待分拣列在
        <Link to="/tasks" className="no-underline" style={{ display: 'inline-flex', alignItems: 'center', gap: 3, fontSize: 11.8, color: 'var(--accent-ink)', margin: '0 4px' }}>
          看板
          <ArrowRight className="w-3 h-3" />
        </Link>
        页
      </div>

      {/* ✍ 写纸条交互卡（照原型 docs/prototype/v4-ui/js/views/inbox.js） */}
      <div className="card rise" style={{ margin: '16px 0' }}>
        <div style={{ display: 'flex', alignItems: 'center', marginBottom: 10 }}>
          <b style={{ fontSize: 13.5, display: 'inline-flex', alignItems: 'center', gap: 6 }}><PenLine className="w-4 h-4" style={{ color: 'var(--muted)' }} /> 写纸条</b>
          <span style={{ fontSize: 11.5, color: 'var(--muted)', marginLeft: 8 }}>
            embedding 换 nemotron-3-embed-1b（2048 维）
          </span>
        </div>
        <div className="mini-form">
          <textarea
            value={compose}
            onChange={(e) => setCompose(e.target.value)}
            maxLength={2000}
            placeholder="随手记一个想法……（保存后进入漂流瓶）"
          />
          <div style={{ display: 'flex', alignItems: 'center', gap: 14, marginTop: 10, flexWrap: 'wrap' }}>
            <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12.5, cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={alsoTask}
                onChange={(e) => setAlsoTask(e.target.checked)}
                style={{ accentColor: 'var(--accent)' }}
              />
              同时存为任务（默认关）
            </label>
            {alsoTask && (
              <span style={{ display: 'inline-flex', gap: 8, alignItems: 'center' }}>
                <select
                  className="inp"
                  value={composeProject}
                  onChange={(e) => setComposeProject(e.target.value)}
                  style={{ width: 'auto', padding: '5px 9px', fontSize: 12 }}
                >
                  <option value="">未归类</option>
                  {projects.map((p) => (
                    <option key={p.id} value={p.id}>{p.name}</option>
                  ))}
                </select>
                <select
                  className="inp"
                  value={composePriority}
                  onChange={(e) => setComposePriority(e.target.value)}
                  style={{ width: 'auto', padding: '5px 9px', fontSize: 12 }}
                >
                  {PRIORITY_LABELS.map((p) => (
                    <option key={p} value={p}>{p}</option>
                  ))}
                </select>
              </span>
            )}
            <div className="spacer" />
            <button
              className="btn primary"
              onClick={saveNote}
              disabled={!compose.trim() || savingNote}
              style={!compose.trim() || savingNote ? { opacity: 0.5 } : undefined}
            >
              {savingNote ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Pencil className="w-3.5 h-3.5" />}
              保存纸条
            </button>
          </div>
        </div>
      </div>

      {/* 选中条使用悬浮胶囊：若留在文档流中，
          选中数变化会改变行宽并推动下方列表。fixed 吸底居中后，
          不占文档流、滚动时持续可用；刷新按钮保留在原行。 */}
      <div className="flex items-center justify-end mt-3" style={{ gap: 10 }}>
        <button className="btn" onClick={load} disabled={loading}>
          <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} /> 刷新
        </button>
      </div>

      {error && (
        <div className="mb-4 px-4 py-2.5 rounded-[10px] text-[12.5px] flex items-center gap-2" style={{ background: 'var(--danger-soft)', color: 'var(--danger)' }}>
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span className="flex-1">{error}</span>
          {error.includes('API Key') ? (
            <button
              onClick={() => { window.location.hash = '#/settings' }}
              className="btn"
              style={{ padding: '3px 10px' }}
            >去设置</button>
          ) : (
            <button onClick={load} className="btn" style={{ padding: '3px 10px' }}>重试</button>
          )}
        </div>
      )}

      {/* 纸条列表区块标题行：右侧入口 → /wall（入口移到 Inbox，对齐 pagemeta.ts:43 副标题） */}
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', margin: '20px 0 12px' }}>
        <h2 style={{ fontSize: 14, fontWeight: 600, color: 'var(--text)', margin: 0 }}>纸条列表</h2>
        <Link to="/wall" className="no-underline" style={{ display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: 12.5, color: 'var(--accent-ink)' }}>
          查看全部纸条
          <ArrowRight className="w-3.5 h-3.5" />
        </Link>
      </div>

      {loading ? (
        <div className="flex items-center justify-center py-16" style={{ color: 'var(--muted)' }}>
          <Loader2 className="w-5 h-5 animate-spin mr-2" /> 加载中…
        </div>
      ) : notes.length === 0 ? (
        <div className="empty">
          <Inbox className="w-8 h-8 mx-auto mb-3 block" style={{ color: 'var(--border2)' }} />
          <p>漂流瓶是空的</p>
          <p className="mt-1">在上面「写纸条」记下第一个想法</p>
        </div>
      ) : (
        <>
          {/* 双层结构：外层 .bottle 只管 float 浮动动画，内层 .bottle-in 管 hover 位移
             —— 若合并到同一元素，float 会覆盖 hover transform，导致「划走不复位」（原型已修过的 bug，不得回退） */}
          <div style={{ columns: '272px 3', columnGap: 14 }}>
          {notes.map((note) => {
            const info = promoteMap.get(note.id)
            const open = openId === note.id
            // T-44：已沉淀 = 所有行动路径终态（task done/dropped、建议 dismissed）
            const consumed = !!note.consumed_at
            const selected = selectedIds.has(note.id)
            return (
              <div key={note.id} className={`bottle${selected ? ' selected' : ''}`}>
                <div
                  className="bottle-in"
                  style={{ cursor: consumed ? 'default' : 'pointer' }}
                  onClick={(e) => {
                    // 点击纸条本体 toggle 选中，勾选框不单独占位；
                    // 按钮/输入/标签点击不触发选中（stopPropagation 语义用 closest 守卫实现）
                    const t = e.target as HTMLElement
                    if (t.closest('button, input, select, textarea, a, label, [data-nosel]')) return
                    toggleSelect(note)
                  }}
                >
                  {/* 时间戳不独占 meta 行，内联跟随正文紧凑呈现。 */}
                  <div className="bottle-text" style={{ color: 'var(--text)', whiteSpace: 'pre-wrap', wordBreak: 'break-word', position: 'relative' }}>
                    {/* d0950e73：超长内容视觉截断（clamp 8 行，open 提升表单展开时不截断）
                       38e4914c：按钮按**视觉截断实测**出现（clampedIds，scrollHeight>clientHeight），
                       不用字符数猜测（窄容器里短而宽的内容不足 8 行就已显示全，会误报按钮）
                       2026-09-20：截断处交给浏览器自带省略号，按钮挪到正文下方独立一行 */}
                    <span
                      ref={(el) => { if (el) clampEls.current.set(note.id, el); else clampEls.current.delete(note.id) }}
                      className={`bottle-clamp${open ? '' : ' clamp'}`}
                    >
                      {/* 行内版渲染：外层 .bottle-clamp 靠 -webkit-line-clamp 数行，块级子元素会破坏截断 */}
                      <MarkdownInline>{note.content}</MarkdownInline>
                    </span>
                    {clampedIds.has(note.id) && !open && (
                      /* 截断态：正文在行边界干净切断（不带句尾省略号），省略号放在按钮正前方，
                         「…… 查看原文」同一行（nowrap 不换行）；点开走 NoteViewModal 弹窗看全文 */
                      <span className="note-more">
                        <span aria-hidden="true">……</span>
                        <button onClick={() => setViewNote(note)}>查看原文</button>
                      </span>
                    )}
                  </div>

                  {/* 「已提升 N 次」与提升按钮、已沉淀标记在按钮行互斥显示，
                     meta 行不重复渲染同一状态。 */}
                  {(note.tags || []).length > 0 && (
                    <div className="task-meta" data-nosel>
                      {(note.tags || []).map((tag) => (
                        <span key={tag} className="tag">#{tag}</span>
                      ))}
                    </div>
                  )}

                  {/* T-52 纸条归属（后端/外部 agent 判断后写回）：项目名 + 优先级 +「AI 判断」。
                      纯文字 chip、复用公共 .chip 配色习惯（形如 InsightsPage 的 KIND_CHIP/RISK_CHIP）；
                      data-nosel：点 chip 不触发纸条勾选（与 tags 行同约定）。 */}
                  <div className="task-meta" data-nosel style={{ flexWrap: 'wrap' }}>
                    {note.project_id ? (
                      <span className="chip soft">
                        {projects.find((p) => p.id === note.project_id)?.name || '未知名项目'}
                      </span>
                    ) : note.judged_by ? (
                      /* 判过但没给项目：agent 看过、判定它不属于现有任何项目线（独立想法/灵感来源） */
                      <span className="chip soft" title={`已由 ${note.judged_by} 判断：不属于现有项目线`}>
                        独立想法
                      </span>
                    ) : (
                      <span className="chip soft" title="还没有 agent 判断过它属于哪条线；巡逻轮会顺手判">
                        未归类
                      </span>
                    )}
                    {typeof note.priority === 'number' && (
                      <span className={PRIORITY_CHIP(note.priority)}>
                        {PRIORITY_LABELS[note.priority] ?? `P${note.priority}`}
                      </span>
                    )}
                    {(note.judged_by || '').startsWith('agent:') && (
                      <span className="chip agent" title={note.judged_by || ''}>
                        AI 判断
                      </span>
                    )}
                    {note.judged_by === 'human' && (
                      <span className="chip" title="人工判断">
                        人工判断
                      </span>
                    )}
                  </div>

                  {open && (
                    <div className="mt-3 p-4 space-y-3 rounded-[10px]" style={{ background: 'var(--surface2)', border: '1px solid var(--border)' }}>
                      <div>
                        <label className="block text-[11px] mb-1" style={{ color: 'var(--muted)' }}>任务标题 *（已预填前 50 字）</label>
                        <input
                          value={title}
                          onChange={(e) => setTitle(e.target.value)}
                          placeholder="要做什么？"
                          className="w-full px-3 py-2 text-sm rounded-[10px] border focus:outline-none"
                          style={{ borderColor: 'var(--border2)', background: 'var(--surface)', color: 'var(--text)' }}
                        />
                      </div>
                      <div className="flex flex-wrap items-center gap-3">
                        <div className="flex-1 min-w-[160px]">
                          <label className="block text-[11px] mb-1" style={{ color: 'var(--muted)' }}>归属项目</label>
                          <select
                            value={projectId}
                            onChange={(e) => setProjectId(e.target.value)}
                            className="w-full px-2.5 py-2 text-sm rounded-[10px] border focus:outline-none"
                            style={{ borderColor: 'var(--border2)', background: 'var(--surface)', color: 'var(--text)' }}
                          >
                            <option value="">未归类</option>
                            {projects.map((p) => (
                              <option key={p.id} value={p.id}>
                                {p.name}
                              </option>
                            ))}
                          </select>
                        </div>
                        <div>
                          <label className="block text-[11px] mb-1" style={{ color: 'var(--muted)' }}>优先级</label>
                          <select
                            value={priority}
                            onChange={(e) => setPriority(e.target.value)}
                            className="px-2.5 py-2 text-sm rounded-[10px] border focus:outline-none"
                            style={{ borderColor: 'var(--border2)', background: 'var(--surface)', color: 'var(--text)' }}
                          >
                            {PRIORITY_LABELS.map((label, i) => (
                              <option key={label} value={i}>
                                {label}
                              </option>
                            ))}
                          </select>
                        </div>
                      </div>
                      {info && (
                        <p className="text-[11.5px] px-3 py-2 rounded-lg" style={{ background: 'var(--lemon)', color: '#7A6520' }}>
                          该想法已于 {formatStamp(info.lastAt!)} 提升过 {info.count} 次 —— 可反复提升，原纸条始终保留
                        </p>
                      )}
                      <div className="flex items-center gap-2">
                        <button
                          onClick={() => promote(note)}
                          disabled={!title.trim() || submitting}
                          className="btn primary"
                          style={!title.trim() || submitting ? { opacity: 0.5 } : undefined}
                        >
                          {submitting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <ArrowUpRight className="w-3.5 h-3.5" />}
                          确认提升
                        </button>
                        <button onClick={() => setOpenId(null)} className="btn ghost">
                          <X className="w-3.5 h-3.5" /> 取消
                        </button>
                      </div>
                    </div>
                  )}

                  {/* 3ac69796：时间戳在按钮行（提升/融合/时间并排，行高一致）。
                     状态互斥替换：未提升时显示「提升为任务」按钮；
                     已提升未沉淀=「已提升 N 次」chip 顶替按钮位（点击仍可反复提升，原纸条始终保留；
                     N=引用该纸条的任务数，多任务合并时 >1）；已沉淀=「已沉淀」chip。
                     后端 422 仍是第二道闸（拦 CLI/agent）。 */}
                  <div style={{ marginTop: 11, display: 'flex', gap: 8, alignItems: 'center' }}>
                    {consumed ? (
                      <span className="chip soft" style={{ padding: '6px 12px', fontSize: 11 }}>
                        <Archive className="w-3 h-3" strokeWidth={2} />
                        已沉淀
                      </span>
                    ) : info ? (
                      <button
                        onClick={() => openForm(note)}
                        disabled={open || submitting}
                        className="chip done"
                        style={{ padding: '6px 12px', fontSize: 11, cursor: 'pointer', border: 'none' }}
                        title={`已于 ${formatStamp(info.lastAt!)} 提升；想法可反复提升，点击再次提升`}
                      >
                        <Check className="w-3 h-3" strokeWidth={3} />
                        已提升 {info.count} 次
                      </button>
                    ) : (
                      <button
                        onClick={() => openForm(note)}
                        disabled={open || submitting}
                        className="btn primary"
                        style={open || submitting ? { opacity: 0.5 } : undefined}
                      >
                        <ArrowUpRight className="w-3.5 h-3.5" />
                        提升为任务
                      </button>
                    )}
                    <button
                      onClick={() => fuseCombo(note)}
                      disabled={comboing === note.id}
                      className="btn"
                      title="显式触发——不自动扇出"
                      style={comboing === note.id ? { opacity: 0.5 } : undefined}
                    >
                      {comboing === note.id ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : null}
                      融合成 Combo
                    </button>
                    <span className="bottle-stamp" style={{ marginLeft: 4 }}>· {formatStamp(note.created_at)}</span>
                  </div>
                </div>
              </div>
            )
          })}
          </div>
        </>
      )}

      {/* 底部说明（照原型 inbox.js 的 note-tip） */}
      <div className="note-tip">
        <b>这条链路原样保留：</b>写纸条 → embedding → 自动/手动 Combo 融合 → App Spec 生成（去「组合 Combos」页体验）。
        新增的只有「提升为任务」这一个出口。v4 关掉的是<b>自动扇出</b>，以控制组合数量的增长；
        现在 Combo 只能被人点按钮或外部 agent 走 CLI 显式触发。
      </div>

      <style>{`
        /* —— 漂流瓶：双层结构（外层 .bottle 只管 float 浮动，内层 .bottle-in 管 hover 位移）——
           逐字照原型 docs/prototype/v4-ui/css/base.css:128-136，不得合并（否则划走不复位） */
        /* d0950e73：瀑布流布局由容器行内 style 接管（columns:272px 3）——.grid className 会被
           Tailwind preflight 的 display:grid 覆盖（multi-columns 容器不能是 grid 容器），勿用 className 方案 */
        /* float 持续浮动动画已移除：持续 translateY 会让文字
           每帧落在不同亚像素位置，关闭旋转后仍可能影响字形清晰度。
           双层结构保留：静止时正文清晰，hover 位移仍由内层 .bottle-in 承担。
           选中态语义不变，边框强调仍保留。 */
        .v4shell .bottle{break-inside:avoid;margin-bottom:14px}
        /* 选中态：**不能改 border 宽度** —— 原来 border 1px→2px，内容盒左右各少 1px（border-box 下外框不变），
           从而改变换行点、卡片高度以及同列后续卡片的位置。
           改成用 outline 画环：outline 不参与布局，卡片尺寸/换行/邻卡位置一个像素都不动。
           outline-offset:-2px 让环贴在边框内侧，视觉上等同于原来的 2px 强调边框（圆角同样跟随）。 */
        .v4shell .bottle.selected .bottle-in{outline:2px solid var(--accent);outline-offset:-2px}
        .v4shell .bottle-in{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);
          padding:15px 16px;box-shadow:var(--shadow);transition:transform .2s,box-shadow .2s;position:relative}
        .v4shell .bottle:hover .bottle-in{transform:translateY(-4px);box-shadow:var(--shadow-lg)}
        .v4shell .bottle-text{font-size:13.2px;line-height:1.65;margin-bottom:11px}
        /* 正文行盒高度 —— max-height 必须一丝不差地等于 8 个行盒，否则会露出半截行。
           来源：.bottle-text 的 13.2px × 1.65 = 21.78px（改字号/行高必须同步改这里） */
        .v4shell{--bottle-lh:21.78px}
        /* z-index/层：弹窗见 components/NoteViewModal（z 60，与 DoneNoteModal 同壳） */
        /* d0950e73：超长纸条视觉截断（8 行；open 展开提升表单时不截断；截断点后紧跟时间戳不丢）
           截断方案需满足以下可读性约束：
           ① 不用任何「盖住/擦掉最后一行」的做法（贴色块在深色玻璃主题下必露馅，mask 擦字仍是覆盖观感）；
           ② 也不用 -webkit-line-clamp —— 它会在**正文句尾**收一个省略号，读起来像句号，
              「查看原文」被挤到下一行成了孤行。
           现在：块级盒 + max-height(8 行) + overflow:hidden ⇒ 正文在行边界干净切断、不带任何符号；
           省略号移到下一行的按钮前面（「…… 查看原文」在同一行，见 .note-more）。 */
        .v4shell .bottle-clamp.clamp{display:block;max-height:calc(8 * var(--bottle-lh));overflow:hidden}
        /* 截断提示行：「……」+「查看原文」同一行、右对齐（white-space:nowrap 保证不换行） */
        .v4shell .note-more{display:flex;align-items:center;justify-content:flex-end;gap:6px;
          margin:3px 0 0;font-size:11px;color:var(--muted);white-space:nowrap}
        .v4shell .note-more button{background:none;border:none;padding:0;cursor:pointer;
          font-size:11px;color:var(--muted);text-decoration:underline;white-space:nowrap}
        /* 61d3900e：勾选框已移除（点击纸条本体选中），has-check 缩进随之退役 */
        /* 3ac69796：时间戳位于按钮行尾（muted 小字、不折行、与按钮同行高） */
        .v4shell .bottle-stamp{font-size:11px;color:var(--muted);white-space:nowrap}
        .v4shell .task-meta{display:flex;align-items:center;gap:8px;font-size:11px;color:var(--muted)}

        .v4shell .mini-form textarea{width:100%;min-height:78px;resize:vertical;padding:10px 12px;
          border-radius:var(--radius-sm);border:1px solid var(--border2);background:var(--surface);
          color:var(--text);font-size:13px;font-family:inherit;line-height:1.6}
        .v4shell .mini-form textarea:focus{outline:none;border-color:var(--accent)}
        .v4shell .spacer{flex:1}
        .v4shell .inp{width:auto}
      `}</style>

      {/* 悬浮选中条（fixed 吸底居中，z 层按 Z-INDEX overlay 惯例）：随窗口滚动恒在 */}
      {selectedIds.size > 0 && (
        <div
          className="fixed left-1/2 z-50"
          style={{
            bottom: 22,
            transform: 'translateX(-50%)',
            display: 'flex',
            alignItems: 'center',
            gap: 10,
            flexWrap: 'wrap',
            justifyContent: 'center',
            maxWidth: 'min(92vw, 720px)',
            padding: '10px 16px',
            background: 'var(--surface)',
            border: '1px solid var(--accent)',
            borderRadius: 18,
            boxShadow: 'var(--shadow-lg)',
          }}
          onClick={(e) => e.stopPropagation()}
        >
          <b style={{ fontSize: 12.5, whiteSpace: 'nowrap' }}>已选 {selectedIds.size} 张纸条</b>
          <input
            value={selectedIds.size >= 2 ? title : ''}
            onChange={(e) => setTitle(e.target.value)}
            disabled={selectedIds.size < 2}
            placeholder={selectedIds.size < 2 ? '再选 1 张即可合并提升' : '合并后任务标题 *'}
            className="px-3 py-1.5 text-sm rounded-[10px] border"
            style={{ borderColor: 'var(--border2)', background: 'var(--surface)', color: 'var(--text)', flex: '1 1 200px', minWidth: 170 }}
          />
          <button
            onClick={mergePromote}
            disabled={selectedIds.size < 2 || !title.trim() || merging}
            className="btn primary"
            style={selectedIds.size < 2 || !title.trim() || merging ? { opacity: 0.5 } : undefined}
          >
            {merging ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <ArrowUpRight className="w-3.5 h-3.5" />}
            合并提升为任务
          </button>
          <button onClick={() => setSelectedIds(new Set())} className="btn ghost">
            <X className="w-3.5 h-3.5" /> 清空
          </button>
        </div>
      )}

      {toast && (
        <div className="fixed top-5 left-1/2 -translate-x-1/2 z-50 px-5 py-2.5 rounded-2xl bg-emerald-500 text-white text-sm font-medium shadow-lg shadow-emerald-200">
          {toast}
        </div>
      )}
      {/* 纸条全文弹窗（独立层，不动列表布局） */}
      {viewNote && <NoteViewModal note={viewNote} onClose={() => setViewNote(null)} />}
    </V4Shell>
  )
}
