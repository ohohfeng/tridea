import type { ReactNode } from 'react'
import { createContext, useContext, useEffect, useState, useSyncExternalStore } from 'react'
import { Link, matchPath, useLocation } from 'react-router-dom'
import {
  Sun, ListTodo, FolderKanban, Lightbulb, Inbox, GitBranch,
  TerminalSquare, Cpu, Workflow, Layers, Settings, FileText, FolderTree,
} from 'lucide-react'
import { getNotes, getProjects, getPendingInsightCount } from '../services/api'
import { ensureTaskStats, getTaskStatsSnapshot, invalidateTaskStats, subscribeTaskStats } from '../services/taskStatsStore'
import { NAV_GROUPS, CRUMB_MAP, type PageMeta } from '../pagemeta'
/* E36/task-73：`todayCount` 已退役；徽标口径为 `status=doing` 的 total。
   计数统一读取状态统计；`parseUtc` / `formatStamp` 等时间戳相关能力保留。 */
import { QuickCapture } from './QuickCapture'
// T-58：写操作令牌全局提示条（挂在壳里 → 任何页面发生写鉴权失败都能当场自救）
import { WriteTokenGate } from '../pages/WriteTokenGate'

/**
 * 路由 → 图标（仅导航可见项需要）
 * ⚠️ 每个 inNav 页面都必须在此登记，否则 NavItem 收到 undefined 图标会整页崩
 * （React: "Element type is invalid ... got: undefined"）。
 * /combos 曾因漏登记导致全站白屏 —— 新增侧栏项时务必同步这里。
 */
/**
 * 导航项图标兜底：ICONS 漏登记时退化为通用圆点，而不是把 undefined 交给 React
 * （undefined 组件会抛 "Element type is invalid" 并让整页白屏 —— 曾因 /combos 漏登记踩过）。
 *
 * ⚠️ 定义位置必须在 NAV_MAIN/NAV_TOOLS/NAV_LEGACY 之前：那三个是模块层级的
 * `?? FALLBACK_ICON` 求值，写在本文件后半段会命中 TDZ，整站白屏
 * （2026-11-04 实测：加一个未登记图标的侧栏项 ⇒ Cannot access 'ag' before initialization）。
 */
const FALLBACK_ICON = Sun

const ICONS: Record<string, typeof Sun> = {
  '/': Sun,
  '/tasks': ListTodo,
  '/projects': FolderKanban,
  '/insights': Lightbulb,
  '/inbox': Inbox,
  '/lineage': GitBranch,
  '/cli': TerminalSquare,
  '/orch': Cpu,
  '/flow': Workflow,
  '/files': FolderTree,
  '/combos': Layers,
  '/specs': FileText,
  '/settings': Settings,
}

/**
 * v4 工作台壳 —— 对齐 docs/prototype/v4-ui-preview.html 的设计语言：
 * 左侧边栏（分组/计数徽标/底部提示）+ topbar（面包屑/主题 seg/快速捕获）+ content 区。
 * 三主题（马卡龙/深色玻璃/极简白）变量组逐项抄原型 19-33 行，与右上角切换器联动。
 */

export type ThemeName = 'macaron' | 'dark' | 'plain'

export const THEMES: { id: ThemeName; label: string }[] = [
  { id: 'macaron', label: '马卡龙' },
  { id: 'dark', label: '深色玻璃' },
  { id: 'plain', label: '极简白' },
]

export const THEME_STORAGE_KEY = 'v4-theme'

/* ── 主题 external store（P5-3 F1 修复）─────────────────────────────────
 * 架构是「每个页面文件自带 V4Shell」——跨路由就是跨 V4Shell 实例，React Context
 * 挂在单个实例上管不到全局（SettingsPage 的 useTheme 甚至在其自身 V4Shell 之外）。
 * 因此用模块级单例 + useSyncExternalStore：所有实例共享同一份主题，任何一处切换
 * 全部实例同步重渲，CSS 变量由 :root[data-theme] 驱动，即时全树生效。 */
let themeListeners: (() => void)[] = []
function readStoredTheme(): ThemeName {
  return (localStorage.getItem(THEME_STORAGE_KEY) as ThemeName) || 'macaron'
}
let currentTheme: ThemeName = readStoredTheme()
function writeTheme(t: ThemeName) {
  currentTheme = t
  localStorage.setItem(THEME_STORAGE_KEY, t)
  document.documentElement.setAttribute('data-theme', t)
  themeListeners.forEach((l) => l())
}
function subscribeTheme(l: () => void) {
  themeListeners.push(l)
  return () => {
    themeListeners = themeListeners.filter((x) => x !== l)
  }
}

/** 供设置页「外观」区块与 topbar 切换器读写当前主题（全实例共享单例）。 */
export function useTheme(): [ThemeName, (t: ThemeName) => void] {
  const theme = useSyncExternalStore(subscribeTheme, () => currentTheme)
  return [theme, writeTheme]
}

/** 侧栏显示名（部分页导航文案与面包屑标题不同，照原型）
 *  ⚠️ 必须在 NAV_MAIN/NAV_TOOLS/NAV_LEGACY 之前声明：
 *  那些常量在模块求值时即调用 navLabel()，若本常量在其后声明会触发 TDZ
 *  （dev 模式 ESM 不做变量提升 → 白屏 "Cannot access before initialization"）。 */
const NAV_LABEL_OVERRIDE: Record<string, string> = {
  '/insights': '建议',
  '/inbox': '漂流瓶 Inbox',
  // 侧栏名 ≠ 面包屑名（照最新原型 docs/prototype/v4-ui/index.html 的侧栏文案；
  // 面包屑仍用页面 h1，如 /flow 的 h1 是「端到端流程」）
  '/cli': 'CLI / Agent',
  '/flow': '流程总览',
}
function navLabel(p: PageMeta): string {
  return NAV_LABEL_OVERRIDE[p.path] ?? p.title
}

// 导航与面包屑统一从页面注册表派生（Frontend 单一事实源：src/pagemeta.ts）
const NAV_MAIN = NAV_GROUPS[0].items.map((p) => ({
  to: p.path, icon: ICONS[p.path] ?? FALLBACK_ICON, label: navLabel(p), cnt: p.countKey,
}))
const NAV_TOOLS = NAV_GROUPS[1].items.map((p) => ({
  to: p.path, icon: ICONS[p.path] ?? FALLBACK_ICON, label: navLabel(p), cnt: p.countKey,
}))
const NAV_LEGACY = NAV_GROUPS[2].items.map((p) => ({
  to: p.path, icon: ICONS[p.path] ?? FALLBACK_ICON, label: navLabel(p), cnt: p.countKey,
}))

const CRUMB = CRUMB_MAP

function isActive(pathname: string, to: string): boolean {
  if (to === '/') return pathname === '/'
  return pathname === to || pathname.startsWith(to + '/')
}

/** 面包屑解析：精确命中 → 路由匹配（含大小写别名与动态段）→ 前缀回退。 */
function resolveCrumb(pathname: string): { t: string; s?: string } {
  if (CRUMB[pathname]) return CRUMB[pathname]
  const matched = Object.keys(CRUMB).find((path) => matchPath(path, pathname))
  if (matched) return CRUMB[matched]
  const hit = Object.keys(CRUMB)
    .filter((k) => k !== '/' && pathname.startsWith(k + '/'))
    .sort((a, b) => b.length - a.length)[0]
  return hit ? CRUMB[hit] : { t: '' }
}

/**
 * 导航项图标兜底：ICONS 漏登记时退化为通用圆点，而不是把 undefined 交给 React
 * （undefined 组件会抛 "Element type is invalid" 并让整页白屏 —— 曾因 /combos 漏登记踩过）。
 */
/* (removed duplicate) */

/**
 * 侧栏计数徽标：模块级缓存 + React Context 单一数据源。
 *  1) 模块级 cache 跨路由复用，同一会话内不重复拉取
 *  2) Context 替代全局副作用，卸载自动清理
 *  3) 失败静默（allSettled），不阻塞页面渲染
 */
const navCountsCache: Record<string, number> = {}
let navCountsInflight: Promise<void> | null = null
const navCountsListeners = new Set<() => void>()

const NavCountsContext = createContext<Record<string, number>>({})

/**
 * 拉取侧栏计数徽标。
 * @param force 为 true 时先丢弃 module 级缓存与 inflight，强制打到后端
 *   （保存纸条/任务后必须 force，否则拿到的是本会话首帧的旧数字）。
 */
function fetchNavCounts(force = false): Promise<void> {
  if (force) navCountsInflight = null
  if (navCountsInflight) return navCountsInflight
  navCountsInflight = Promise.allSettled([
    getProjects({ size: 100 }).then((d) => { navCountsCache.projects = d.items.length }),
    /* 徽标口径 = 与「建议」页渲染口径一致的未处置数（见 api.ts 的 getPendingInsightCount 注释） */
    getPendingInsightCount().then((n) => { navCountsCache.insights = n }),
    /* 用 total 而非 items.length：后者被默认分页（50）截断，纸条超 50 条徽标就少数。
       口径 = 全部纸条；纸条既可提升为任务，也可被 Combo 融合，
       只数未处理纸条会把徽标错误收窄为任务卡待办数。 */
    getNotes().then((d) => { navCountsCache.inbox = d.total ?? d.items.length }),
  ]).then(() => { navCountsListeners.forEach((listener) => listener()) })
  return navCountsInflight
}

/** 让页面在数据变化（增删任务/建议等）后主动刷新徽标 */
export function refreshNavCounts() {
  return Promise.all([fetchNavCounts(true), invalidateTaskStats()]).then(() => undefined)
}

function NavItem({ to, icon: Icon, label, cnt }: { to: string; icon: typeof Sun; label: string; cnt?: string }) {
  const { pathname } = useLocation()
  const on = isActive(pathname, to)
  const counts = useContext(NavCountsContext)
  const taskStats = useSyncExternalStore(subscribeTaskStats, getTaskStatsSnapshot)
  const n = cnt === 'tasks' ? taskStats.data?.open_total
    : cnt === 'today' ? taskStats.data?.by_status.doing
    : cnt ? counts[cnt] : undefined
  const unknown = (cnt === 'tasks' || cnt === 'today') && taskStats.state !== 'ready'
  const historicalN = cnt === 'tasks' ? taskStats.staleData?.open_total : cnt === 'today' ? taskStats.staleData?.by_status.doing : undefined
  const unknownTitle = `${label}（${taskStats.state === 'loading' ? '计数读取中' : '计数暂不可用'}${historicalN === undefined ? '' : `；上次 ${historicalN}，非当前值`}）`
  return (
    <Link
      to={to}
      title={unknown ? unknownTitle : typeof n === 'number' ? `${label}（${n}）` : label}
      aria-current={on ? 'page' : undefined}
      className="nav-item flex items-center gap-2.5 px-3 py-[9px] rounded-[10px] text-[13.5px] select-none transition-all
        border border-transparent no-underline"
      style={{
        background: on ? 'var(--surface)' : 'transparent',
        color: on ? 'var(--text)' : 'var(--muted)',
        fontWeight: on ? 600 : 400,
        boxShadow: on ? 'var(--shadow)' : 'none',
        borderColor: on ? 'var(--border)' : 'transparent',
      }}
      onMouseEnter={(e) => { if (!on) e.currentTarget.style.background = 'var(--surface)' }}
      onMouseLeave={(e) => { if (!on) e.currentTarget.style.background = on ? 'var(--surface)' : 'transparent' }}
    >
      <Icon className="w-4 h-4 shrink-0" />
      <span className="nav-lbl truncate">{label}</span>
      {(unknown || (typeof n === 'number' && n > 0)) && (
        <span
          className="nav-cnt ml-auto text-[11px] font-semibold px-[7px] rounded-full shrink-0"
          style={{ background: 'var(--accent-soft)', color: 'var(--accent-ink)' }}
        >
          {unknown ? '—' : n}
        </span>
      )}
    </Link>
  )
}

export function V4Shell({ children }: { children: ReactNode }) {
  const { pathname } = useLocation()
  const crumb = resolveCrumb(pathname)
  // 主题 external store 单例：所有 V4Shell 实例/设置页共享（见文件顶部 F1 注记）。
  // html data-theme 首帧对齐 + 随切换同步（:root[data-theme] 变量组由它驱动）。
  const [theme, setTheme] = useTheme()
  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme)
  }, [theme])
  const [counts, setCounts] = useState<Record<string, number>>(() => ({ ...navCountsCache }))
  const [qcOpen, setQcOpen] = useState(false)
  const [projects, setProjects] = useState<{ id: string; name: string }[]>([])

  // 主题持久化 + <html data-theme> 由 useTheme 统一负责（见文件顶部），
  // 这里不再重复写，也不在卸载时移除 —— 否则设置页等子路由会瞬间丢主题底色。
  useEffect(() => {
    const update = () => setCounts({ ...navCountsCache })
    navCountsListeners.add(update)
    fetchNavCounts()
    ensureTaskStats()
    const revalidate = () => { ensureTaskStats() }
    window.addEventListener('focus', revalidate)
    return () => {
      navCountsListeners.delete(update)
      window.removeEventListener('focus', revalidate)
    }
  }, [])

  /**
   * Ctrl/Cmd + K 全局唤起快速捕获（侧栏底部提示里已写明的交互）。
   * 侧栏原来只把这句话当文案印出来、没接任何键盘监听 —— 这里补上实现。
   */
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        setQcOpen((v) => !v)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  // 弹层打开时才拉项目列表（供「同时存为任务」下拉用），避免常驻请求
  useEffect(() => {
    if (!qcOpen || projects.length) return
    let dead = false
    getProjects()
      .then((r: any) => {
        if (dead) return
        const list = Array.isArray(r) ? r : (r?.items ?? [])
        setProjects(list.map((p: any) => ({ id: p.id, name: p.name })))
      })
      .catch(() => {})
    return () => { dead = true }
  }, [qcOpen, projects.length])

  /** 保存成功后刷新侧栏计数徽标（新纸条会影响 Inbox/建议等计数） */
  const refreshCounts = () => {
    refreshNavCounts()
  }

  return (
    <NavCountsContext.Provider value={counts}>
    <div
      className="v4shell flex min-h-screen w-full"
      data-theme={theme}
      style={{ background: 'var(--bg)', color: 'var(--text)' }}
    >
      <style>{`
        .v4shell .card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);
          padding:15px 16px;box-shadow:var(--shadow);transition:transform .18s,box-shadow .18s}
        .v4shell .chip{padding:1.5px 8px;border-radius:20px;font-size:12px;font-weight:600;border:1px solid transparent;display:inline-flex;align-items:center;gap:4px}
        .v4shell .chip.soft{background:var(--surface2);color:var(--muted);border-color:var(--border)}
        .v4shell .chip.done{background:var(--mint);color:#16432E}
        .v4shell .chip.p1{background:var(--lemon);color:#5C480B}
        .v4shell .chip.p0{background:rgba(232,144,124,.16);color:var(--danger-ink)}
        .v4shell .chip.agent{background:var(--taro);color:#40264F}
        /* .tag：原型 base.css:102 —— 纸条/卡片上的小标签（浅底浅边、随主题走） */
        .v4shell .tag{font-size:10.5px;padding:1.5px 7px;border-radius:6px;background:var(--surface2);
          border:1px solid var(--border);color:var(--muted);display:inline-flex;align-items:center;
          white-space:nowrap}
        /* .task-meta：原型 base.css:60 —— 卡片底部的元信息行（标签 + 右侧说明）。
           ⚠️ T-39 审计发现它漏移植：组合卡的「源自 N 个碎片 · 时间」原本靠内联样式硬凑。
           补齐后按原型写法 display:flex，子元素用 margin-left:auto 右对齐即可。 */
        .v4shell .task-meta{display:flex;align-items:center;gap:7px;margin-top:7px;flex-wrap:wrap;
          font-size:11.5px;color:var(--muted)}
        /* 主题感知工具类：替代旧深色硬编码（text-gray-200 / bg-gray-800 等）。
           旧 v4 是深色底，这些 Tailwind 灰阶在米白底上会看不见 —— 一律改用主题变量。 */
        .v4shell .t-text{color:var(--text)}
        .v4shell .t-muted{color:var(--muted)}
        .v4shell .t-accent{color:var(--accent-ink)}
        .v4shell .t-surface2{background:var(--surface2)}
        .v4shell .t-line{background:var(--border)}
        .v4shell .btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:7px 13px;border-radius:var(--radius-sm);
          border:1px solid var(--control-border);background:var(--surface);color:var(--text);cursor:pointer;
          font-size:13px;min-height:32px;transition:all .16s;white-space:nowrap;flex-shrink:0}
        .v4shell .btn:hover{transform:translateY(-1px);box-shadow:var(--shadow)}
        .v4shell .btn.primary{background:var(--action-bg);border-color:var(--action-bg);color:var(--action-text);font-weight:600}
        .v4shell .btn.ghost{background:transparent;border-color:transparent;color:var(--muted)}
        .v4shell .empty{text-align:center;color:var(--muted);padding:40px;font-size:13px}
        /* —— 原型公共类（195/213-215/242/294-295）：跨页复用，禁止各页重复造 —— */
        .v4shell .note-tip{margin-top:13px;font-size:13px;color:var(--muted);background:var(--surface);
          border:1px solid var(--border);border-radius:var(--radius-sm);padding:11px 13px;line-height:1.65}
        .v4shell .note-tip code{background:var(--surface2);padding:2px 6px;border-radius:6px;font-size:11.5px}
        .v4shell .inp{border:1px solid var(--control-border);border-radius:var(--radius-sm);background:var(--surface);
          color:var(--text);font-size:13px;padding:9px 12px;outline:0;transition:border .18s;font-family:inherit;width:100%}
        .v4shell .inp:focus{border-color:var(--accent-ink)}
        .v4shell .inp::placeholder{color:var(--muted)}
        .v4shell .rise{animation:v4rise .3s ease both}
        @keyframes v4rise{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
        .v4shell .lnkc{color:var(--accent-ink);cursor:pointer;font-size:11.5px;font-weight:600;background:none;border:0;padding:0}
        .v4shell .lnkc:hover{text-decoration:underline}
        .v4shell .seg{display:inline-flex;gap:2px}
        .v4shell .seg button{cursor:pointer;font-family:inherit}
        .v4shell .stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:14px 0}
        .v4shell .stat{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);
          padding:13px 15px;box-shadow:var(--shadow)}
        .v4shell .stat .num{font-size:22px;font-weight:750;letter-spacing:-.5px}
        .v4shell .stat .lbl{font-size:12px;color:var(--muted);margin-top:2px}
        /* —— 建议卡（原型 base.css:112-126）：此前整族漏移植。
           InsightsPage 的 JSX 一直在用 .ins-title/.ins-body/.evidence/.ev/.risk-row/.ins-actions，
           但样式表里没有这些规则，于是：
             · .ins-title 无 display:flex → 标题退化为块级，字号继承根 16px（原型 14px）
             · .ins-body 同上（原型 12.5px + muted）
             · .ins-actions 无 flex/gap → JSX 换行处的空白被编译器吃掉，两个 .btn 直接贴边（gap=0）
             · .evidence 无 gap → ev 标签相贴
           此处 1:1 对齐原型，归位到公共样式表；页面内不得再造同名规则。 */
        .v4shell .ins{border-left:3px solid var(--sky)}
        .v4shell .ins.k-overlap{border-left-color:var(--warn)}
        .v4shell .ins.k-redirect{border-left-color:var(--taro)}
        .v4shell .ins.k-risk{border-left-color:var(--danger)}
        .v4shell .ins.k-optimize{border-left-color:var(--mint)}
        .v4shell .ins-title{font-weight:680;font-size:14px;display:flex;gap:8px;align-items:flex-start}
        .v4shell .ins-body{font-size:14px;color:var(--muted);margin-top:7px;line-height:1.6}
        .v4shell .evidence{margin-top:10px;display:flex;gap:6px;flex-wrap:wrap}
        .v4shell .ev{font-size:12px;padding:2px 8px;border-radius:6px;background:var(--surface2);border:1px dashed var(--border2);
          color:var(--muted);cursor:pointer;font-family:ui-monospace,Consolas,monospace}
        .v4shell .ev:hover{background:var(--accent-soft);color:var(--accent-ink);border-style:solid}
        .v4shell .risk-row{margin-top:11px;padding:9px 11px;border-radius:var(--radius-sm);background:var(--surface2);
          font-size:13px;display:flex;gap:8px;align-items:flex-start}
        /* flex-wrap：窄宽时让右侧元信息整行换下，而不是把按钮挤到词内折行 */
        .v4shell .ins-actions{display:flex;gap:8px;margin-top:12px;flex-wrap:wrap}
        /* 卡 05899e6c（2026-09-16）：窄视口壳层止血——≤900px 侧栏折叠为 56px 图标轨、
           顶栏标题 truncate 不竖排、副标题/提示块隐藏；≤560px 由文档横向滚动兜底（不压碎内容） */
        @media (max-width:900px){
          .v4shell aside{width:56px;padding-left:6px;padding-right:6px}
          .v4shell aside .logo-txt,
          .v4shell aside .nav-lbl,
          .v4shell aside .nav-hint{display:none}
          .v4shell aside a{justify-content:center;padding-left:0;padding-right:0;gap:0}
          .v4shell aside .nav-item{position:relative}
          /* 角标 = 7px 圆点（数字退到 title 悬停提示）：居中图标 16px 占 x14-30，圆点占 x44-51，两轴均不相交 */
          .v4shell aside .nav-cnt{position:absolute;top:3px;right:5px;margin:0;padding:0;width:7px;height:7px;border-radius:50%;font-size:0;line-height:0;overflow:hidden}
          .v4shell .crumb-sub{display:none}
          .v4shell header{padding-left:12px;padding-right:12px;gap:8px}
          .v4shell .content{padding-left:12px;padding-right:12px}
        }
      `}</style>

      {/* 侧栏 */}
      <aside
        className="w-[212px] shrink-0 border-r flex flex-col gap-1 sticky top-0 h-screen overflow-y-auto px-3.5 py-5"
        style={{ background: 'var(--bg2)', borderColor: 'var(--border)' }}
      >
        <Link to="/" className="flex items-center gap-2 px-2 pb-4 text-[15.5px] font-semibold no-underline" style={{ color: 'var(--text)', letterSpacing: '.2px' }}>
          {/* 品牌徽标使用应用图标资源，与侧栏文字组合显示。 */}
          <img
            src="/app-icon.png"
            alt=""
            width={28}
            height={28}
            draggable={false}
            className="w-7 h-7 rounded-[9px]"
          />
          <span className="logo-txt">Tridea <span className="text-[11px] font-medium" style={{ color: 'var(--muted)' }}>v4.0</span></span>
        </Link>

        {NAV_MAIN.map((n) => <NavItem key={n.to} {...n} />)}
        <div className="h-px my-3 mx-1.5" style={{ background: 'var(--border)' }} />
        {NAV_TOOLS.map((n) => <NavItem key={n.to} {...n} />)}
        <div className="h-px my-3 mx-1.5" style={{ background: 'var(--border)' }} />
        {NAV_LEGACY.map((n) => <NavItem key={n.to} {...n} />)}

        <div className="nav-hint mt-auto pt-4 px-3 text-[11px] leading-relaxed" style={{ color: 'var(--muted)' }}>
          按 <kbd className="px-1 py-0.5 rounded border text-[10px]" style={{ borderColor: 'var(--border2)', background: 'var(--surface2)' }}>Ctrl</kbd>
          +<kbd className="px-1 py-0.5 rounded border text-[10px]" style={{ borderColor: 'var(--border2)', background: 'var(--surface2)' }}>K</kbd> 快速捕获
          <br />点右上角切换 UI 风格
        </div>
      </aside>

      {/* 主区 */}
      <div className="flex-1 min-w-0 flex flex-col">
        <header
          className="h-[58px] border-b flex items-center gap-3 px-[22px] sticky top-0 z-20"
          style={{ background: 'var(--bg2)', borderColor: 'var(--border)' }}
        >
          <div className="page-heading min-w-0 flex-1 flex items-baseline gap-2">
            <h1 className="text-[15px] font-semibold whitespace-nowrap truncate shrink-0">{crumb.t}</h1>
            {crumb.s && <span className="crumb-sub text-[12.5px] font-normal truncate" title={crumb.s} style={{ color: 'var(--muted)' }}>{crumb.s}</span>}
          </div>
          {/* 三主题切换 seg（对齐原型 topbar 402-406 行） */}
          <div className="seg theme-switcher shrink-0 flex items-center rounded-full p-[3px] gap-[2px]" style={{ background: 'var(--surface2)', border: '1px solid var(--border)' }}>
            {THEMES.map((t) => (
              <button
                key={t.id}
                type="button"
                aria-pressed={theme === t.id}
                onClick={() => setTheme(t.id)}
                className="px-2.5 py-[4px] rounded-full text-[11.5px] font-medium cursor-pointer transition-all border"
                style={
                  theme === t.id
                    ? { background: 'var(--surface)', color: 'var(--text)', borderColor: 'var(--control-border)', boxShadow: 'var(--shadow)' }
                    : { background: 'transparent', color: 'var(--muted)', borderColor: 'transparent' }
                }
              >
                {t.label}
              </button>
            ))}
          </div>
          <button className="btn primary" onClick={() => setQcOpen(true)}>
            ＋ 快速捕获
          </button>
        </header>

        <div className="content flex-1 w-full px-[26px] pt-[22px] pb-[60px]" style={{ maxWidth: 1180 }}>
          {/* T-58：写操作令牌的全局提示条（未存令牌且未发生 401 时**不渲染任何节点**） */}
          <WriteTokenGate />
          {children}
        </div>
      </div>

      <QuickCapture
        open={qcOpen}
        projects={projects}
        onSaved={refreshCounts}
        onClose={() => setQcOpen(false)}
      />
    </div>
    </NavCountsContext.Provider>
  )
}
