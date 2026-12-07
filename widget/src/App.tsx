/**
 * 渲染层入口页。窗口透明（无边框），body 背景由 widget-shell.css 置为 transparent，
 * 面板圆角/投影由原型 CSS 的 .w-body 负责。
 */
import { useEffect, useMemo, useState } from 'react'
import { CHECK_METHODS, CHECK_METHOD_LABEL, apiBase, asRecordEvidence, asUpstreamEvidence, createNote, createTask, doneTask, getInsights, getProjects, getTaskStats, getTasks, health, type CheckMethod, type Insight, type Project, type Task } from './api'
import { IconBell, IconBolt, IconCal, IconCheck, IconMinus, IconPin, IconSpark, IconUpgrade, IconX } from './icons'
import appIcon from '../assets/app-icon.png' /* Product brand icon. */
import CapturePane, { type RecentItem } from './panes/CapturePane'
import TodayPane from './panes/TodayPane'
import RemPane, { type Reminder } from './panes/RemPane'

type TabKey = 'cap' | 'today' | 'rem'

interface Toast { id: number; text: string; bad?: boolean }

/* Agent source chips display the supplied role name, with a generic fallback for an empty role. */
const byLabel = (src: string): { cls: string; text: string } => {
  if (src.startsWith('agent:')) {
    const who = src.slice('agent:'.length).trim()
    return { cls: 'chip agent', text: who || 'agent' }
  }
  if (src.startsWith('note:')) return { cls: 'chip note', text: '纸条' }
  return { cls: 'chip soft', text: '手动' }
}

export default function App() {
  const [tab, setTab] = useState<TabKey>('cap')
  const [tasks, setTasks] = useState<Task[]>([])
  /* 四格真值来自 `GET /api/tasks/stats`。`null` 表示取不到，四格显示「—」而非 0，
     与主界面同样区分「取不到」和「没有」。 */
  const [totals, setTotals] = useState<{ inbox: number; planned: number; doing: number; doneToday: number } | null>(null)
  /* 「今天完成」的卡 —— 供今日页折叠段渲染（那里是挂件里唯一能看到**复核徽标**的地方）。 */
  const [doneToday, setDoneToday] = useState<Task[]>([])
  const [insights, setInsights] = useState<Insight[]>([])
  const [projects, setProjects] = useState<Project[]>([])
  const [online, setOnline] = useState(false)
  const [pinned, setPinned] = useState(true)
  const [collapsed, setCollapsed] = useState(false)
  const [recent, setRecent] = useState<RecentItem[]>([])
  const [readIds, setReadIds] = useState<string[]>(() => {
    try { return JSON.parse(localStorage.getItem('widget-read-rem') || '[]') as string[] } catch { return [] }
  })
  const [toasts, setToasts] = useState<Toast[]>([])
  const [busy, setBusy] = useState(false)
  const [doneFor, setDoneFor] = useState<Task | null>(null)
  const [doneNote, setDoneNote] = useState('')
  /* 两枚**可选**复核凭据。默认空 = 与修前行为逐字一致（服务端是软规则，
     不填也能完成）；填了才进请求体。挂件上操作的是真人，`checked_by` 固定 'human'。 */
  const [doneMethod, setDoneMethod] = useState<CheckMethod | ''>('')
  const [doneEvidence, setDoneEvidence] = useState('')

  const toast = (text: string, bad = false) => {
    const id = Date.now() + Math.random()
    setToasts((t) => [...t, { id, text, bad }])
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), 2600)
  }

  const load = async () => {
    try {
      const ready = await health()
      setOnline(ready)
      if (!ready) return
      /* 按状态分别取列表（服务端过滤），避免把受 `size` 上限 200 约束的列表当成全库。
         四格数字另走 `stats` 真值（见下），这里的行只用于渲染列表。 */
      const [ir, pr, dr, ins, pjs] = await Promise.all([
        getTasks('inbox'), getTasks('planned'), getTasks('doing'),
        getInsights(), getProjects(),
      ])
      setTasks([...ir, ...pr, ...dr])
      setInsights(ins)
      setProjects(pjs)
      await loadTotals()
    } catch {
      setOnline(false)
    }
  }

  /* 四格真值 —— 三个 open 状态取后端 `total`（SQL 计数、不受 size 上限影响），
     「今天完成」与主界面**同一判据**（`completed_at || updated_at` ≥ 本地今天 0 点）。
     ⚠️ 时区：用本地 0 点（Asia/Shanghai ⇒ 本地 0 点 = 16:00Z），不另造基准。 */
  const loadTotals = async () => {
    try {
      const [i, p, d, dn, st] = await Promise.all([
        getTasks('inbox'), getTasks('planned'), getTasks('doing'), getTasks('done'), getTaskStats(),
      ])
      const sod = new Date(); sod.setHours(0, 0, 0, 0)
      /* ⚠️ 时区：后端存 **UTC naive**（无 Z 后缀），直接 `new Date()` 会当本地时间解析 ⇒ 差 8 小时。
         这里显式补 Z（与 `stamp` 同一处理，也与主界面 `parseUtc` 同口径）。 */
      const toMs = (iso: string | null | undefined) => {
        if (!iso) return 0
        const raw = /Z|[+-]\d{2}:?\d{2}$/.test(iso) ? iso : iso + 'Z'
        const ms = new Date(raw).getTime()
        return isNaN(ms) ? 0 : ms
      }
      /* 「今天完成」与主界面 `TodayPage.isTodayDone` 使用同一判据。
         计数与折叠段都使用过滤后的列表，不能把全量 done 传给今日完成段。 */
      const doneTodayList = dn.filter((t) => toMs(t.completed_at || t.updated_at) >= sod.getTime())
      setDoneToday(doneTodayList)
      setTotals({
        inbox: st.by_status.inbox ?? i.length,
        planned: st.by_status.planned ?? p.length,
        doing: st.by_status.doing ?? d.length,
        doneToday: doneTodayList.length,
      })
    } catch {
      setTotals(null)   // 取不到 ⇒ 四格写「—」
    }
  }

  useEffect(() => {
    void load()
    const timer = setInterval(() => void load(), 60000)
    return () => clearInterval(timer)
  }, [])

  useEffect(() => {
    if (!window.widget) return
    void window.widget.config().then(() => setPinned(true)).catch(() => undefined)
  }, [])

  /* 主进程已拦导航（will-navigate），这里再堵住「把文件拖进窗口」这条输入——
     Electron 默认会把拖入的文件当作导航目标，窗口就变成别的页面了（实测事故见 main.cjs guardNavigation）。 */
  useEffect(() => {
    const stop = (e: DragEvent) => { e.preventDefault(); e.stopPropagation() }
    window.addEventListener('dragover', stop)
    window.addEventListener('drop', stop)
    return () => {
      window.removeEventListener('dragover', stop)
      window.removeEventListener('drop', stop)
    }
  }, [])

  /* 透明区点击穿透与悬停：渲染层只上报面板相对窗口的内边距。
     窗口为投影留有 24px 透明边，透明区需要把点击穿透给下层程序。
     不能依赖 `setIgnoreMouseEvents(true,{forward:true})` 转发 mousemove 来恢复穿透状态。
     若上报屏幕坐标，窗口移动后矩形可能滞后最多 500ms，导致面板内的光标被误判在外。
     因此只上报相对窗口的 dx/dy/dw/dh（四周 24px），屏幕矩形由主进程结合
     `win.getBounds()` 现算。内边距随布局变化更新，无需定时重报或监听窗口移动。 */
    useEffect(() => {
      if (!window.widget?.panelInsets) return
      let last = ''
      const push = () => {
        const el = document.querySelector('.w-body')
        if (!el) return
        const r = el.getBoundingClientRect()
        const insets = {
          dx: Math.round(r.left),
          dy: Math.round(r.top),
          dw: Math.round(window.innerWidth - r.right),
          dh: Math.round(window.innerHeight - r.bottom),
        }
        const key = `${insets.dx},${insets.dy},${insets.dw},${insets.dh}`
        if (key === last) return
        last = key
        void window.widget?.panelInsets?.(insets)
      }
      push()
      const ro = new ResizeObserver(push)
      const el = document.querySelector('.w-body')
      if (el) ro.observe(el)
      window.addEventListener('resize', push)
      return () => {
        ro.disconnect()
        window.removeEventListener('resize', push)
      }
    }, [tab, collapsed])

  /* 贴边悬停展开/收回：**由主进程轮询光标驱动**，渲染层不再监听鼠标事件。
     原因：① 穿透态下渲染层收不到鼠标事件（forward:true 实测不生效）；
           ② 窗口收缩/展开本身会引发 mouseleave ⇒ 渲染层驱动的悬停会来回抖动。
     主进程 `hitTestTick()` 用同一份光标位置同时决定「穿透」与「悬停」，单一来源、无抖动。
     渲染层只被动接收 `edge-changed` 来收起/展开内容（见下一个 effect）。 */

  /* 贴边收缩时同步收起内容，只保留标题。
     主进程在贴边状态变化时推 `widget:edge-changed`，这里据此加/去 `html.collapsed`
     —— 复用现有 CSS（`html.collapsed .tab-float/.w-foot{display:none}`），零新增样式。
     ⚠️ 修前只缩窗口不改 DOM ⇒ 内容被**裁切**（验收实测 tab-float/foot 仍可见），不是「收起来」。 */
  useEffect(() => {
    if (!window.widget?.onEdgeChanged) return
    const apply = (st: { edge: string | null; hover: boolean }) => {
      const bar = !!st.edge && !st.hover
      document.documentElement.classList.toggle('collapsed', bar)
      setCollapsed(bar)
    }
    void window.widget.edgeState?.().then(apply)
    const off = window.widget.onEdgeChanged(apply)
    return () => { off?.() }
  }, [])

  /* 窗口尺寸自适应：量 `.widget`（含 24px padding 的整体）并直接上报，
     主进程按整体高度设置窗口，不再额外做 `+PAD*2` 换算，避免阴影被裁切。
     尺寸示例：需要 336px 的整体若只给 319px，会缺少 17px。
     首帧必须主动上报一次；高度变化 ≥2px 才更新的观察路径可能漏掉首帧、
     内容变矮或切 tab 回退，所以这些布局变化还需要强制上报兜底。 */
  useEffect(() => {
    if (!window.widget?.fit) return
    let last = -1
    const push = (force = false) => {
      const el = document.querySelector('.widget')
      if (!el) return
      const h = Math.round(el.getBoundingClientRect().height)
      if (force || Math.abs(h - last) >= 2) {
        last = h
        void window.widget?.fit(h)
      }
    }
    push(true)                       // 首帧强制上报
    const ro = new ResizeObserver(() => push())
    const el = document.querySelector('.widget')
    if (el) ro.observe(el)
    /* 切 tab / 折叠后 DOM 尺寸可能在同一帧内不触发 RO ⇒ 补一次延迟上报兜底。 */
    const t = window.setTimeout(() => push(true), 350)
    return () => {
      ro.disconnect()
      window.clearTimeout(t)
    }
  }, [tab])

  /* ---- 提醒使用建议（insights）的摘要视图----
     只列**未决策**建议（new + snoozed）：adopted/dismissed 已决策，不再提醒；
     上游更新（writer=agent:upstream-check）单独分组置顶显示版本号。 */
  const reminders = useMemo<Reminder[]>(() => {
    /* 提醒展示建议摘要。RemPane 按 new、snoozed、adopted/dismissed 分成三段，
       因此这里传入全部建议，红点只统计 new（见下）。 */
    const pending = insights
    const mapped = pending.map((i) => {
      /* evidence 元素可能是字符串或对象。直接读 `evidence[0].type` 在字符串上不抛错，
         却会读不到 checked_at / latest_version / project_slug。
         一律先经守卫窄化：不是对象就当作无元信息，不直接读取其结构化字段。 */
      const evObj = asRecordEvidence((i.evidence || [])[0])
      const evUp = asUpstreamEvidence((i.evidence || [])[0])
      const upstream = i.writer === 'agent:upstream-check' || evUp != null
      const when = ((evObj?.checked_at as string) || i.created_at || '').slice(5, 16).replace('T', ' ')
      const slug = (evObj?.project_slug as string) || ''
      const meta = upstream
        ? [slug, evUp?.latest_version ? `→ ${evUp.latest_version}` : '', when].filter(Boolean).join(' · ')
        : [i.writer, i.state === 'snoozed' ? '稍后' : '新', when].filter(Boolean).join(' · ')
      return {
        id: i.id,
        kind: upstream ? ('upstream' as const) : ('other' as const),
        title: i.title,
        meta,
        version: evUp?.latest_version,
        state: i.state,
        /* 「最近处理过」段按处理时间排序 ⇒ 必须带 `decided_at`（缺失回落 `created_at`）。 */
        decidedAt: i.decided_at || i.created_at,
      }
    })
    /* 排序：待拍板 → 已搁置 → 最近处理过；同一段内**非上游在前**（上游是只读信号）。 */
    const rank = (r: Reminder) => (r.state === 'new' ? 0 : r.state === 'snoozed' ? 1 : 2)
    return mapped.sort((a, b) => rank(a) - rank(b) || (a.kind === b.kind ? 0 : a.kind === 'other' ? -1 : 1))
  }, [insights])


  /* 红点口径改为**与主界面建议徽标同源** —— 都数 `state === 'new'`。
     旧实现用本地 readIds 判「看过没」，会出现「挂件有红点、主界面没数字」的矛盾
     （两处不同源）。readIds 保留仅用于「全部已读」按钮清点，不再参与计数。 */
  /* 红点 = **待我拍板** 的条数（只数 new）。已搁置与「最近处理过」**不计红点** ——
     否则红点又变成永远清不掉的噪音（那正是上一版的问题）。 */
  const unread = reminders.filter((r) => r.state === 'new').length

  useEffect(() => {
    if (tab === 'rem' && unread > 0) {
      const ids = [...new Set([...readIds, ...reminders.map((r) => r.id)])]
      setReadIds(ids)
      localStorage.setItem('widget-read-rem', JSON.stringify(ids.slice(-500)))
    }
  }, [tab, unread]) // eslint-disable-line react-hooks/exhaustive-deps

  /* ---- 捕获：存为纸条 / 存为任务 ---- */
  const save = async (asTask: boolean) => {
    const input = document.getElementById('capInput') as HTMLTextAreaElement | null
    const raw = (input?.value || '').trim()
    if (!raw) { toast('先写点什么', true); return }
    setBusy(true)
    try {
      if (asTask) {
        /* 存为任务只把裸标题放进收件箱，不解析 #项目名/-P0~P3/@明天/#想法 等行内记号。
           项目由后续内容判断流程归属，优先级与期限在主界面调整，避免把未识别的记号
           当成已经成功设置的元数据。 */
        await createTask({ title: raw })
        pushRecent({ kind: 'task', text: raw })
        toast('已存为任务')
      } else {
        await createNote(raw)
        pushRecent({ kind: 'note', text: raw })
        toast('已存为纸条（Inbox）')
      }
      if (input) {
        input.value = ''
        /* 派发 input 事件 → CapturePane 的 autoGrow 收到后把高度复位到 1 行（否则留着 8 行空框） */
        input.dispatchEvent(new Event('input', { bubbles: true }))
      }
      void load()
    } catch (e) {
      toast(`失败：${(e as Error).message}`, true)
    } finally {
      setBusy(false)
    }
  }

  const pushRecent = (r: Omit<RecentItem, 'time'>) => setRecent((prev) => [{ ...r, time: '刚刚' }, ...prev].slice(0, 6))

  const toggleDone = (t: Task) => {
    if (t.status === 'done') { toast('已完成卡需在主界面恢复', true); return }
    setDoneNote('')
    setDoneMethod('')
    setDoneEvidence('')
    setDoneFor(t)
  }

  const commitDone = async () => {
    if (!doneFor) return
    const note = doneNote.trim()
    if (!note) { toast('完成备注必填', true); return }
    /* 复核凭据（可选）：方法没选就不发 checked_by/check_method —— 服务端的判据是
       **两字段齐**才算已复核，只发一半会被记成"复核信息不全"（比不发更糟）。 */
    const refs = doneEvidence.split(/[,\s]+/).map((s) => s.trim()).filter(Boolean)
    const creds = doneMethod
      ? { checked_by: 'human', check_method: doneMethod, check_evidence: refs }
      : undefined
    try {
      await doneTask(doneFor.id, note, 'human', creds)
      setDoneFor(null)
      toast('已完成 ✓')
      void load()
    } catch (e) {
      toast(`失败：${(e as Error).message}`, true)
    }
  }

  const win = (fn: 'pin' | 'collapse' | 'minimize' | 'hide' | 'openMain' | 'insights') => async () => {
    if (!window.widget) { toast('窗口动作需在 Electron 内运行', true); return }
    if (fn === 'pin') setPinned(await window.widget.pin())
    else if (fn === 'collapse') {
      const next = !collapsed
      await window.widget.collapse(next)
      setCollapsed(next)
      document.documentElement.classList.toggle('collapsed', next)
      /* 折叠态高度也由内容量出（`.w-head` 实高 47 + 边框 ⇒ 面板 49，写死 44 会切投影）：
         等一帧让 CSS 生效后上报真实高度。 */
      window.setTimeout(() => {
        const el = document.querySelector('.widget')
        if (el) void window.widget?.fit?.(Math.round(el.getBoundingClientRect().height))
      }, 120)
    } else if (fn === 'minimize') await window.widget.minimize?.()
    else if (fn === 'hide') {
      /* 隐藏前先退出折叠态，避免下次显示时窗口仍是窄条高度而内容已展开，造成裁切。 */
      await window.widget.collapse(false)
      setCollapsed(false)
      document.documentElement.classList.remove('collapsed')
      await window.widget.hide()
    }
    else if (fn === 'insights') await window.widget.openMain('/#/insights')
    else await window.widget.openMain()
  }

  const projName = (id: string | null) => (id ? projects.find((p) => p.id === id)?.name || '未归类' : '未归类')

  /* 「最新动过」时间戳。后端存的是 **UTC naive**（无 Z 后缀），直接 `new Date()` 会当本地时间
     解析 ⇒ 差 8 小时。这里显式补 Z 再按本地显示（与主界面 `parseUtc` 同口径）。 */
  const stamp = (iso: string | null | undefined) => {
    if (!iso) return ''
    const raw = /Z|[+-]\d{2}:?\d{2}$/.test(iso) ? iso : iso + 'Z'
    const d = new Date(raw)
    if (isNaN(d.getTime())) return ''
    const now = Date.now()
    const diff = now - d.getTime()
    if (diff >= 0 && diff < 60_000) return '刚刚'
    if (diff >= 0 && diff < 3_600_000) return `${Math.floor(diff / 60_000)} 分钟前`
    if (diff >= 0 && diff < 86_400_000) return `${Math.floor(diff / 3_600_000)} 小时前`
    const p = (n: number) => String(n).padStart(2, '0')
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
  }

  return (
    <div className="widget">
      <div className="w-body">
        <div className="w-head">
          <span className="brand"><img className="lg" src={appIcon} alt="" width={22} height={22} draggable={false} /><span className="nm">tridea</span></span>
          <div className="seg">
            <button className={tab === 'cap' ? 'on' : ''} onClick={() => setTab('cap')}><IconBolt className="i" size={12} /> 速记</button>
            <button className={tab === 'today' ? 'on' : ''} onClick={() => setTab('today')}><IconCal className="i" size={12} /> 今日</button>
            <button className={(tab === 'rem' ? 'on' : '') + (unread > 0 ? ' has-new' : '')} onClick={() => setTab('rem')}>
              {/* 不再放 .tab-dot 占位（它把「提醒」撑得比另两个按钮宽）→ 未读改由背景色闪烁提示 */}
              <IconBell className="i" size={12} /> 提醒
            </button>
          </div>
          <div className="w-acts">
            <button className={'w-btn pin' + (pinned ? ' on' : '')} title="置顶" onClick={win('pin')}><IconPin className="i" size={13} /></button>
            {/* 最小化按钮隐藏挂件界面并收进托盘，与右侧关闭按钮同效；点托盘图标可以恢复。
                进程继续运行，彻底退出使用托盘右键菜单。 */}
            <button className="w-btn" title="最小化（关闭挂件界面，收进右下角；点托盘图标找回）" onClick={win('hide')}><IconMinus className="i" size={13} /></button>
            <button className="w-btn" title="关闭（收进右下角；点托盘图标找回。要彻底退出请用托盘右键菜单）" onClick={win('hide')}><IconX className="i" size={13} /></button>
          </div>
        </div>

        <div className="tab-float">
          <div className="tabwrap">
            <CapturePane active={tab === 'cap'} recent={recent} busy={busy} onSave={save} />
            <TodayPane
              active={tab === 'today'}
              open={tasks}
              totals={totals}
              doneToday={doneToday}
              projName={projName}
              byLabel={byLabel}
              checkIcon={<IconCheck size={11} />}
              onToggle={toggleDone}
              stamp={stamp}
            />
            <RemPane
              active={tab === 'rem'}
              reminders={reminders}
              onClearAll={() => { setReadIds(reminders.map((r) => r.id)); localStorage.setItem('widget-read-rem', JSON.stringify(reminders.map((r) => r.id))) }}
              onOpen={() => win('insights')()}
              onOpenInsights={() => win('insights')()}
              upstreamIcon={<IconUpgrade size={13} />}
              otherIcon={<IconSpark size={13} />}
            />
          </div>
        </div>

        <div className="w-foot">
          <span className="st-dot" style={{ background: online ? 'var(--ok)' : 'var(--danger)' }} />
          <span>{online ? `tridea 本体在线 · ${apiBase().replace('http://', '')}` : `离线 · ${apiBase().replace('http://', '')}`}</span>
          <button className="open" onClick={win('openMain')}>打开主界面 ↗</button>
        </div>
      </div>

      {/* 完成备注：复用原型 quickmask/quickbox（不用原生 prompt —— 原生弹窗与设计语言不符） */}
      {doneFor && (
        <div className="quickmask on" onClick={() => setDoneFor(null)}>
          <div className="quickbox" onClick={(e) => e.stopPropagation()}>
            <div style={{ fontSize: 12.5, fontWeight: 700, marginBottom: 6 }}>完成「{doneFor.title}」</div>
            <input
              autoFocus
              value={doneNote}
              onChange={(e) => setDoneNote(e.target.value)}
              placeholder="完成备注（必填，会写进卡上）"
              onKeyDown={(e) => {
                if (e.key === 'Enter') void commitDone()
                if (e.key === 'Escape') setDoneFor(null)
              }}
            />
            {/* 复核凭据（**可选**）。不选 = 与修前完全一样地完成；
                选了则按服务端口径带上 checked_by=human + method + 证据引用。 */}
            <label style={{ display: 'block', marginTop: 8, fontSize: 11.5, opacity: 0.85 }}>
              复核方法（可选）
              <select
                value={doneMethod}
                onChange={(e) => setDoneMethod(e.target.value as CheckMethod | '')}
                style={{ width: '100%', marginTop: 4 }}
              >
                <option value="">不填（记「未复核」）</option>
                {CHECK_METHODS.map((m) => (
                  <option key={m} value={m}>{CHECK_METHOD_LABEL[m]}</option>
                ))}
              </select>
            </label>
            {doneMethod && (
              <input
                value={doneEvidence}
                onChange={(e) => setDoneEvidence(e.target.value)}
                placeholder="复核证据引用（可选）：doc:... / commit:... / note:..."
                style={{ marginTop: 6 }}
              />
            )}
            <div className="foot">
              <button onClick={() => setDoneFor(null)}>取消</button>
              <button className="primary" onClick={() => void commitDone()}>标记完成</button>
            </div>
          </div>
        </div>
      )}

      <div className="toasts">
        {toasts.map((t) => (
          <div key={t.id} className="toast" style={{ borderColor: t.bad ? 'var(--danger)' : 'var(--border2)' }}>{t.text}</div>
        ))}
      </div>
    </div>
  )
}

declare global {
  interface Window {
    widget?: {
      pin: () => Promise<boolean>
      collapse: (collapsed: boolean) => Promise<boolean>
      fit: (panelHeight: number) => Promise<number | null>
      minimize: () => Promise<boolean>
      hide: () => Promise<boolean>
      /* 上下贴边：悬停展开/收回 + 状态查询。 */
      edgeHover?: (on: boolean) => Promise<boolean>
      edgeState?: () => Promise<{ edge: string | null; hover: boolean }>
      onEdgeChanged?: (cb: (st: { edge: string | null; hover: boolean }) => void) => (() => void)
      openMain: (path?: string) => Promise<string>
      /* 后两项是可观测性字段（托盘是否就绪 / 窗口是否可见），验收脚本用它断言
         「点 ✕ 后进程仍在」；渲染层本身不依赖它们。 */
      config: () => Promise<{ uiUrl: string; dev: boolean; version: string; tray: boolean; visible: boolean }>
      /* 透明区点击穿透（空气墙修复）。 */
      panelInsets?: (r: { dx: number; dy: number; dw: number; dh: number }) => Promise<boolean>
    }
  }
}
