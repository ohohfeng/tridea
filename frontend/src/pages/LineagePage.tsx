import { useEffect, useMemo, useRef, useState, type MouseEvent as ReactMouseEvent } from 'react'
import { useSearchParams } from 'react-router-dom'
import { V4Shell } from '../components/V4Shell'
import { parseUtc } from '../services/date'
import { getLineageTree, getLineageBranches, getProjects, getTasks, updateLineageNode, reviveLineageNode, forkLineageNode, mergeLineageNode, type LineageNode, type LineageNodeType, type LineageStatus } from '../services/api'
import Markdown from '../components/Markdown'
import {
  computeLayout,
  NODE_W,
  NODE_H,
  MAIN_LANE_Y,
  WINDOW_DAYS_DEFAULT,
  WINDOW_OPTIONS,
  WRAP_DEPTH_COLS as WRAP_DEPTH_COLS_UI,
  WRAP_BAND_COLS_DEFAULT,
  wrapWidthBound,
  type PlacedNode,
  type Layout,
} from './lineageLayout'
import { LineageNoteModal } from '../components/LineageNoteModal'

// node_type → 中文语义 / 颜色（对照原型 ST + 任务映射）
const NODE_META: Record<LineageNodeType, { typeLabel: string; color: string }> = {
  // promote=sky（提升想法，建议态）
  promote: { typeLabel: '提升想法', color: 'var(--sky)' },
  // complete=mint（完成）
  complete: { typeLabel: '完成任务', color: 'var(--mint)' },
  // adopt=accent（采纳，主线步数语义）
  adopt: { typeLabel: '采纳建议', color: 'var(--accent)' },
  // reject=warn（否决，未采纳）
  reject: { typeLabel: '否决方案', color: 'var(--warn)' },
  // fork=mint（从此分叉出的候选方案，原型 type:'候选方案'）
  fork: { typeLabel: '候选方案', color: 'var(--mint)' },
  // revise=taro（T-53 建议原地修订落谱系；--taro 未被上面五类占用，且是既有主题变量，非新造色）
  revise: { typeLabel: '修订建议', color: 'var(--taro)' },
}

/**
 * 兜底：后端将来再加 node_type 时，前端**不能白屏**。
 * ⚠️ 血泪教训（T-40b 实测）：`NODE_META[n.node_type]` 直接取属性，只要后端出现一个
 * 前端未登记的类型（当时是新增的 fork），`m.typeLabel` 就抛 TypeError，
 * React 整棵树卸载 → **谱系画布 0 节点、整页空白**（已用 Playwright 复现）。
 * 所以一切按 node_type 取元数据的地方都必须走这个兜底。
 */
const FALLBACK_META = { typeLabel: '未知类型', color: 'var(--muted)' }
function metaOf(t: string) {
  return NODE_META[t as LineageNodeType] ?? FALLBACK_META
}

/**
 * 状态标签：**只此一处**按 status 取（对齐原型 `linDetail()` 的 `ST[n.status]`，`lineage.js:78`）。
 * ⚠️ 不要再用 node_type 取状态标签：两者会错配（如 merge 落的节点是
 * node_type='adopt' + status='merged'，用 node_type 会显示成「已采纳」）。
 * 也不要把它塞回 NODE_META —— 那正是「同一语义两处定义、迟早分叉」的老病灶。
 */
const STATUS_LABEL: Record<LineageStatus, string> = {
  active: '活跃',
  adopted: '采纳',
  rejected: '未采纳',
  parked: '搁置',
  suggested: '建议',
  merged: '已合并',
}
function statusLabelOf(s: string): string {
  return STATUS_LABEL[s as LineageStatus] ?? s
}

/**
 * E2：「上游不在当前视图内」的卡内标记。
 * 画在卡片**内部**而不是画布上 —— 原先画在卡片左侧（SVG 文本 + 右对齐），实测默认视图下
 * 卡片落在世界最左列时文字整段跑到 x<0，被画布视口裁得只剩最后一个字（截图 07 的「点」）。
 */
function CutChip({ kind }: { kind: 'window' | 'outside-tree' }) {
  return (
    <span
      className="cutchip"
      title={
        kind === 'window'
          ? '这张卡的上一步在时间窗之外（把时间窗切到「全部」就能看到父节点）'
          : '这张卡的上一步不在当前项目视图内（清空项目筛选才能看到父节点）'
      }
    >
      ⇤ {kind === 'window' ? '窗口外上游' : '上游不在本视图'}
    </span>
  )
}

// 关联任务的实时状态标签（与 TasksPage 的 STATUS_LABEL 语义一致；局部副本避免跨页耦合）
// E29/task-61：inbox/planned 的展示名为「待分拣 / 已受理」，
// **状态值一个字节未动**（它们是 policy + CLI + 挂件 + agent 规程共用的契约）。
// 此处必须与 TasksPage 同步，否则同一个状态在两个页面显示不同名字。
const TASK_STATUS_LABEL: Record<string, string> = {
  inbox: '待分拣', planned: '已受理', doing: '进行中', done: '已完成', dropped: '已废弃',
}

// ====== 工具函数 ======
// 标签回退（title → note 首行 → '(无标题)'，**有长度上限**）抽成纯函数模块，便于 node 直跑守卫。
import { nodeLabel } from './lineageLabel'
function truncate(s: string, n: number): string {
  return s.length > n ? s.slice(0, n) + '…' : s
}

// 标签回退**有长度上限**（卡：渲染层根因修复）—— 实现在纯函数模块里，可由 node 直跑守卫。
// 旧实现是 `n.title || n.note || '(无标题)'`（无上限）⇒ 空标题 + 长 note 时整段笔记被当标签画出来
// 空标题与长 note 都是允许的输入，必须在标签回退路径限制长度，避免长正文遮住画布。
// ⚠️ 只作用于**标签**：右栏「决策记录」仍渲染完整 Markdown（那边读的是 sel.note 原文）。
function nodeTitle(n: LineageNode): string {
  return nodeLabel(n)
}

function fmtDate(iso: string | null): string {
  if (!iso) return '—'
  const d = parseUtc(iso)
  if (isNaN(d.getTime())) return iso
  const p = (x: number) => String(x).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

function errMsg(e: any): string {
  const d = e?.response?.data?.detail
  if (typeof d === 'string') return d
  if (Array.isArray(d) && d.length) return d[0]?.msg || '请求失败'
  return e?.message || '网络异常，请稍后重试'
}

function ActorInline({ actor }: { actor: string | null }) {
  if (!actor) return <>-</>
  if (actor.startsWith('agent:')) return <span className="chip agent">{actor.slice(6)}</span>
  return <>{actor}</>
}

// ====== 页面 ======
export function LineagePage() {
  const [nodes, setNodes] = useState<LineageNode[]>([])
  /** E2 泳道数据源：`/api/lineage/branches` 的 node_ids → display_label 映射 + 稳定顺序。 */
  const [branches, setBranches] = useState<{ labelOf: Map<string, string>; order: string[] }>({
    labelOf: new Map(),
    order: [],
  })
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [view, setView] = useState<{ x: number; y: number; s: number }>({ x: 24, y: -64, s: 1 })
  /** E2 时间窗（天）；`null` = 全部。默认 30 天，保留较宽的初始范围。 */
  const [windowDays, setWindowDays] = useState<number | null>(WINDOW_DAYS_DEFAULT)
  /** 卡 2444f38c：画布诊断数字（像素/屏数/收拢省下的 px）默认**不再常驻**显示 ——
   *  它们用于验收与诊断，不作为日常使用的常驻信息。
   *  ⚠️ 只隐藏**人读文本**；`data-testid="layout-summary"` 与 `data-stats` **原样保留**，
   *  自动化（视觉检查/探针）仍读得到 —— 这一点是卡面的硬要求，不能顺手删。 */
  const [showLayoutStats, setShowLayoutStats] = useState(false)
  /** E2 已展开的折叠段 id（`FoldInfo.id`）。空集 = 全部折叠（默认）。 */
  const [expandedFolds, setExpandedFolds] = useState<Set<string>>(new Set())
  /**
   * E2-B 折行兜底开关。**默认关闭** —— 不勾选时 `computeLayout` 收到的 `wrap` 是 `undefined`，
   * 几何与 E2 逐字一致（62 组组合对拍已证）。勾选后画布宽度被封在 `wrapWidthBound(K)`。
   */
  const [wrapOn, setWrapOn] = useState(false)
  /**
   * 跨带高亮的**焦点卡**（只由「用户点卡」写入）。
   *
   * ⚠️ 为什么不复用 `selectedId`（实测踩过）：页面加载时会**自动选中第一张卡**
   * （`setSelectedId(items[0].id)`，加载逻辑里既有行为）。若高亮直接绑 `selectedId`，
   * 一旦开启折行就可能压暗其它链，即使用户尚未主动选择焦点卡。
   * 所以压暗只跟**用户的动作**走：点卡 → 点亮它那条链；点空白 → 取消。
   */
  const [chainFocus, setChainFocus] = useState<string | null>(null)
  // 项目筛选：全部 / 单个项目。支持 URL 深链（项目卡「谱系」入口带 ?project=<id>）；
  // URL 与下拉双向同步（setSearchParams 不触发额外渲染开销，组件内 state 保持单一来源）
  const [searchParams, setSearchParams] = useSearchParams()
  const urlProject = searchParams.get('project') ?? ''
  /** E2：「从卡跳画布并定位」的节点深链。命中的节点若落在折叠段里，自动展开该段。 */
  const urlNode = searchParams.get('node') ?? ''
  const [projectFilter, setProjectFilter] = useState<string>(urlProject)
  const [projects, setProjects] = useState<{ id: string; name: string }[]>([])
  // 关联任务的实时状态（source_ref → task），谱系节点 status 不回写任务状态（方案A：决策账），
  // 任务真实进展在此单独展示，两者语义分离
  const [taskStatusMap, setTaskStatusMap] = useState<Map<string, { status: string; title: string }>>(new Map())

  // 从项目卡深链跳入时（?project=...），同步下拉选中值
  useEffect(() => {
    setProjectFilter(urlProject)
  }, [urlProject])

  const canvasRef = useRef<HTMLDivElement>(null)
  const dragRef = useRef<{ x: number; y: number; ox: number; oy: number; s: number } | null>(null)
  const draggedRef = useRef(false)

  // 画布布局：纯函数 computeLayout。
  // E2：x 仍按 depth（**没有**改成时间桶），新增的是折叠 + 时间窗 + 单节点 root 收拢 +
  // 泳道按分支聚合分组；四个新特性都可关，关掉即回到初版几何（已有 A1 断言守着）。
  const layout: Layout = useMemo(
    () =>
      computeLayout(nodes, {
        branchLabelOf: branches.labelOf,
        branchOrder: branches.order,
        expanded: expandedFolds,
        windowDays,
        // ⚠️ 关闭时必须传 **undefined**（不是 false/null 之外的东西）：
        //    computeLayout 判 `options.wrap ?? null` ⇒ 只有 undefined/null 才是「不启用」。
        wrap: wrapOn ? {} : undefined,
      }),
    [nodes, branches, expandedFolds, windowDays, wrapOn],
  )
  const placedById = useMemo(() => new Map<string, PlacedNode>(layout.placed.map((p) => [p.id, p])), [layout])
  const byId = useMemo(() => new Map<string, LineageNode>(nodes.map((n) => [n.id, n])), [nodes])
  /** 折叠段 id → 段信息（卡片渲染 / 详情面板用）。 */
  const foldById = useMemo(() => new Map(layout.folds.map((f) => [f.id, f])), [layout])
  /** 被折叠成员 id → 折叠段 id（「从卡跳画布」定位时据此自动展开所在段）。 */
  const memberToFold = layout.memberToFold

  /**
   * ── E2-B 跨带高亮 ──
   * 折行之后「一条链」在画布上被切成 21 段、每段占一个带；没有高亮就只能一段段找。
   * 这里从选中卡片出发，沿**父子边双向**走满整条连通链（同时覆盖上下游），
   * 得到 chainIds —— 链上的卡片/边保持原样，链外压暗（opacity .28，与原型 page-runtime:248 同值）。
   *
   * **只在折行模式下生效**：未开折行时返回 null，页面渲染路径与 E2 逐字一致（不引入新视觉）。
   * 被折叠的成员会被映射到它所属的折叠卡（否则选了成员、画布上没有对应卡 → 高亮恒为空）。
   */
  const chainIds = useMemo<Set<string> | null>(() => {
    if (!layout.stats.wrapMeta.enabled || !chainFocus) return null
    const start = memberToFold[chainFocus] ?? chainFocus
    if (!layout.placed.some((p) => p.id === start)) return null
    const adj = new Map<string, string[]>()
    const link = (a: string, b: string) => {
      const arr = adj.get(a)
      if (arr) arr.push(b)
      else adj.set(a, [b])
    }
    for (const e of layout.edges) {
      link(e.from, e.to)
      link(e.to, e.from)
    }
    const seen = new Set<string>([start])
    const stack = [start]
    while (stack.length) {
      const cur = stack.pop()!
      for (const nx of adj.get(cur) ?? []) {
        if (!seen.has(nx)) {
          seen.add(nx)
          stack.push(nx)
        }
      }
    }
    return seen
  }, [layout, chainFocus, memberToFold])

  const { ww, wh } = useMemo(() => {
    let maxY = -Infinity
    for (const p of layout.placed) maxY = Math.max(maxY, p.y + NODE_H)
    if (!isFinite(maxY)) maxY = MAIN_LANE_Y + NODE_H
    return { ww: layout.width, wh: Math.max(640, maxY + 80) }
  }, [layout])

  // 加载数据
  useEffect(() => {
    let alive = true
    const load = async () => {
      setLoading(true)
      setError(null)
      try {
        // 项目下拉选项（一次性）
        try {
          const pj = await getProjects({ size: 100 })
          if (alive) setProjects(pj.items.map((p) => ({ id: p.id, name: p.name })))
        } catch { /* 项目列表失败不阻塞谱系加载 */ }

        const tree = await getLineageTree({ project_id: projectFilter || undefined })
        if (!alive) return
        const items = tree.nodes
        setNodes(items)
        setSelectedId(items.length ? items[0].id : null)

        // E2：分支聚合（只读）→ 泳道分组。**失败不阻塞画布**：退回按 branch_label 分组
        // （初版行为，存量数据会退化成 1 条泳道），并在下方给出「未接入」提示。
        try {
          const bj = await getLineageBranches({ project_id: projectFilter || undefined })
          if (alive) {
            const labelOf = new Map<string, string>()
            for (const b of bj.branches) for (const id of b.node_ids) labelOf.set(id, b.display_label)
            setBranches({ labelOf, order: bj.branches.map((b) => b.display_label) })
          }
        } catch {
          if (alive) setBranches({ labelOf: new Map(), order: [] })
        }

        // 雷2 方案A（谱系=决策账）：节点 status 只表达决策结果，任务的实际进展
        // 在这里实时拉取补充展示。source_ref 存的是裸 task.id / insight.id
        // （tasks_ext.py:225 / insights.py:191），只取 task 类的回查状态。
        const taskIds = [...new Set(items.map((n) => n.source_ref).filter(Boolean))] as string[]
        if (taskIds.length) {
          try {
            const tj = await getTasks({ size: 200 })
            const m = new Map<string, { status: string; title: string }>()
            for (const t of tj.items) {
              if (taskIds.includes(t.id)) m.set(t.id, { status: t.status, title: t.title })
            }
            if (alive) setTaskStatusMap(m)
          } catch { /* 任务状态拉取失败不阻塞谱系展示 */ }
        } else if (alive) {
          setTaskStatusMap(new Map())
        }
      } catch (e: any) {
        if (alive) setError(errMsg(e))
      } finally {
        if (alive) setLoading(false)
      }
    }
    load()
    return () => {
      alive = false
    }
  }, [projectFilter])

  // 拖拽平移（window 级监听，支持拖出画布）
  useEffect(() => {
    const move = (e: MouseEvent) => {
      if (!dragRef.current) return
      const dx = e.clientX - dragRef.current.x
      const dy = e.clientY - dragRef.current.y
      if (Math.abs(dx) + Math.abs(dy) > 4) draggedRef.current = true
      const { ox, oy } = dragRef.current
      setView((v) => ({ ...v, x: ox + dx, y: oy + dy }))
    }
    const up = () => {
      if (dragRef.current) {
        dragRef.current = null
        canvasRef.current?.classList.remove('grabbing')
      }
    }
    window.addEventListener('mousemove', move)
    window.addEventListener('mouseup', up)
    return () => {
      window.removeEventListener('mousemove', move)
      window.removeEventListener('mouseup', up)
    }
  }, [])

  // 滚轮缩放（以鼠标位置为中心；passive:false 才能 preventDefault）
  useEffect(() => {
    const el = canvasRef.current
    if (!el) return
    const onWheel = (e: WheelEvent) => {
      e.preventDefault()
      const r = el.getBoundingClientRect()
      const mx = e.clientX - r.left
      const my = e.clientY - r.top
      setView((v) => {
        const ns = Math.min(2, Math.max(0.4, v.s * (1 - e.deltaY * 0.0015)))
        return {
          x: mx - (mx - v.x) * (ns / v.s),
          y: my - (my - v.y) * (ns / v.s),
          s: ns,
        }
      })
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [])

  /** 把某个节点居中显示（不缩放，保持当前比例）。 */
  const centerOn = (id: string) => {
    const el = canvasRef.current
    const p = placedById.get(id)
    if (!el || !p) return
    const r = el.getBoundingClientRect()
    setView((v) => ({ ...v, x: r.width / 2 - (p.x + NODE_W / 2) * v.s, y: r.height / 2 - (p.y + NODE_H / 2) * v.s }))
  }

  /** 一键展开 / 收起一个折叠段。 */
  const toggleFold = (foldId: string) => {
    setExpandedFolds((prev) => {
      const next = new Set(prev)
      if (next.has(foldId)) next.delete(foldId)
      else next.add(foldId)
      return next
    })
  }

  /**
   * E2：「从卡跳画布并定位」= `#/lineage?node=<id>`。
   * 目标节点若落在折叠段里 → **先自动展开它所在的段**（否则画布上根本没有这个节点，
   * 「定位」会静默失败），再选中并居中。用 ref 记住已处理的 (node, fold) 组合，避免死循环。
   */
  const deepLinkRef = useRef('')
  useEffect(() => {
    if (!urlNode || !nodes.length) return
    if (!nodes.some((n) => n.id === urlNode)) return
    const foldId = memberToFold[urlNode]
    const stamp = `${urlNode}|${foldId ?? ''}|${foldId && !expandedFolds.has(foldId) ? 'closed' : 'open'}`
    if (deepLinkRef.current === stamp) return
    if (foldId && !expandedFolds.has(foldId)) {
      // 先展开：展开后 placedById 才含该节点，下一轮再选中/居中
      deepLinkRef.current = `${urlNode}|${foldId}|opened`
      setExpandedFolds((prev) => new Set(prev).add(foldId))
      return
    }
    deepLinkRef.current = stamp
    setSelectedId(urlNode)
    centerOn(urlNode)
  }, [urlNode, nodes, memberToFold, expandedFolds, placedById])

  const onCanvasMouseDown = (e: ReactMouseEvent) => {
    if (e.button !== 0) return
    draggedRef.current = false
    dragRef.current = { x: e.clientX, y: e.clientY, ox: view.x, oy: view.y, s: view.s }
    canvasRef.current?.classList.add('grabbing')
  }

  const zoomBy = (factor: number) => {
    const el = canvasRef.current
    if (!el) return
    const r = el.getBoundingClientRect()
    const cx = r.width / 2
    const cy = r.height / 2
    setView((v) => {
      const ns = Math.min(2, Math.max(0.4, v.s * factor))
      return { x: cx - (cx - v.x) * (ns / v.s), y: cy - (cy - v.y) * (ns / v.s), s: ns }
    })
  }

  const fit = () => {
    const el = canvasRef.current
    if (!el || layout.placed.length === 0) return
    const r = el.getBoundingClientRect()
    let minX = Infinity
    let maxX = -Infinity
    let minY = Infinity
    let maxY = -Infinity
    for (const p of layout.placed) {
      minX = Math.min(minX, p.x)
      maxX = Math.max(maxX, p.x + NODE_W)
      minY = Math.min(minY, p.y)
      maxY = Math.max(maxY, p.y + NODE_H)
    }
    const w = maxX - minX
    const h = maxY - minY
    const s = Math.min(r.width / (w + 80), r.height / (h + 80), 1.4)
    const ns = Math.max(0.4, s)
    setView({ x: -minX * ns + (r.width - w * ns) / 2, y: -minY * ns + (r.height - h * ns) / 2, s: ns })
  }

  const home = () => {
    const el = canvasRef.current
    if (!el) return
    const r = el.getBoundingClientRect()
    setView({ x: 24, y: r.height / 2 - MAIN_LANE_Y - NODE_H / 2, s: 1 })
  }

  const onAct = () => alert('功能在 P3.5 接入')

  // ── 写操作：复用 DoneNoteModal 同款「必填理由」模态（禁止 window.prompt / 硬编码理由）──
  // pending 持有当前待填理由的动作；点击需理由的按钮只打开模态，不直接提交
  const [pending, setPending] = useState<{ kind: 'revive' | 'fork' | 'merge'; nodeId: string } | null>(null)
  const [toastMsg, setToastMsg] = useState<{ text: string; warn?: boolean } | null>(null)
  const toastTimer = useRef<number | undefined>(undefined)
  const showToast = (text: string, warn = false) => {
    setToastMsg({ text, warn })
    window.clearTimeout(toastTimer.current)
    toastTimer.current = window.setTimeout(() => setToastMsg(null), 2600)
  }

  // 写成功后重新拉整棵树并选中新节点（原型 selNode=nid 行为）
  const refreshTree = async (selectId?: string) => {
    const tree = await getLineageTree({ project_id: projectFilter || undefined })
    setNodes(tree.nodes)
    if (selectId) setSelectedId(selectId)
  }

  // 采纳 / 暂不采纳：走 PATCH（无需理由，status 即决策结果），直接落库
  const doUpdate = async (id: string, patch: { status?: LineageStatus; branch_label?: string; title?: string }) => {
    try {
      await updateLineageNode(id, patch)
      await refreshTree(id)
      showToast(patch.status === 'adopted' ? '已采纳为下一步' : '已标记暂不采纳')
    } catch (e: any) {
      showToast(errMsg(e), true)
    }
  }

  type ActKind = 'revive' | 'fork' | 'adopt' | 'dismiss2' | 'merge' | 'revivable'
  type ActBtn = { label: string; cls: string; kind: ActKind }

  const onActClick = (a: ActBtn, node: LineageNode) => {
    switch (a.kind) {
      case 'revive':
      case 'fork':
      case 'merge':
        // 三个写动作都需先填理由；打开模态，不直接提交
        setPending({ kind: a.kind, nodeId: node.id })
        break
      case 'adopt':
        doUpdate(node.id, { status: 'adopted' })
        break
      case 'dismiss2':
        doUpdate(node.id, { status: 'rejected' })
        break
      case 'revivable': {
        // 兜底：切到最后一个 rejected/parked 节点；没有则提示
        const t = nodes.filter((n) => n.status === 'rejected' || n.status === 'parked').slice(-1)[0]
        if (!t) showToast('这条主线上还没有可复活的分支', true)
        else setSelectedId(t.id)
        break
      }
    }
  }

  // 统计（对齐原型 lineage.js:42-45）
  const total = nodes.length
  const mainlineN = nodes.filter((n) => n.is_mainline).length // 主线步数
  const branchN = nodes.filter((n) => !n.is_mainline).length // 分支 / 候选
  const unadoptedN = nodes.filter((n) => n.status === 'rejected' || n.status === 'parked').length // 未采纳 / 搁置（可复活）

  const sel = nodes.find((n) => n.id === selectedId) || null
  const selParent = sel?.parent_id ? byId.get(sel.parent_id) ?? null : null
  /** E2：选中的是折叠段卡片（它的 id 是合成 id，不在 `nodes` 里）。 */
  const selFold = selectedId ? foldById.get(selectedId) ?? null : null

  // 详情操作按钮（按节点 status / is_mainline 分支，对齐原型 lineage.js:79-89 的四套动作组）
  const acts: ActBtn[] = !sel
    ? []
    : sel.status === 'rejected' || sel.status === 'parked'
      ? [
          { label: '复活此分支', cls: 'primary', kind: 'revive' },
          { label: '从此分叉', cls: '', kind: 'fork' },
        ]
      : sel.status === 'suggested'
        ? [
            { label: '采纳为下一步', cls: 'primary', kind: 'adopt' },
            { label: '暂不采纳', cls: 'ghost', kind: 'dismiss2' },
          ]
        : sel.is_mainline
          ? [
              { label: '从此分叉（新增候选）', cls: 'primary', kind: 'fork' },
              { label: '查看可复活分支', cls: '', kind: 'revivable' },
            ]
          : sel.status === 'merged'
            // 已合并分支不可再 merge（cf3755bc preflight §3 收窄一格）：后端对
            // status='merged' 无防重入闸，重复 merge 会再落一条主线 adopt 节点；
            // 本期只做前端隐藏，后端 422 防重入属契约变更不在本期。
            ? [{ label: '从此分叉', cls: '', kind: 'fork' }]
            : [
                { label: '合并回主线', cls: 'primary', kind: 'merge' },
                { label: '从此分叉', cls: '', kind: 'fork' },
              ]

  return (
    <V4Shell>
      <style>{`
        .lineage .stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:14px 0 6px}
        .lineage .stat{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:13px 15px;box-shadow:var(--shadow)}
        .lineage .stat .n{font-size:23px;font-weight:750;line-height:1.1;color:var(--text)}
        .lineage .stat .l{font-size:11.5px;margin-top:3px;color:var(--muted)}
        .lineage .wrap2{display:grid;grid-template-columns:minmax(0,1fr) 296px;gap:18px;align-items:start;margin-top:18px}
        .lineage .canvas{position:relative;height:548px;overflow:hidden;border:1px solid var(--border);border-radius:var(--radius);
          background:var(--bg2);cursor:grab;user-select:none;box-shadow:var(--shadow)}
        .lineage .canvas.grabbing{cursor:grabbing}
        .lineage .world{position:absolute;left:0;top:0;transform-origin:0 0;will-change:transform}
        .lineage .grid-bg{position:absolute;left:-1500px;top:-1200px;width:6000px;height:4000px;
          background-image:radial-gradient(circle,var(--border2) 1px,transparent 1px);background-size:26px 26px;opacity:.55}
        .lineage .lane-tag{position:absolute;left:0;font-size:10.5px;color:var(--muted);font-weight:700;letter-spacing:.5px;
          padding:2px 8px;border-radius:20px;background:var(--surface);border:1px solid var(--border)}
        .lineage .lane-tag>span{color:var(--text)}
        .lineage .canvas-hud{position:absolute;right:12px;bottom:12px;display:flex;gap:6px;z-index:5}
        .lineage .hud{background:var(--surface);border:1px solid var(--border);border-radius:9px;width:28px;height:28px;display:grid;
          place-items:center;cursor:pointer;font-size:13px;color:var(--muted);box-shadow:var(--shadow);transition:all .16s}
        .lineage .hud:hover{color:var(--text);transform:translateY(-1px)}
        .lineage .hud.wide{width:auto;padding:0 10px;font-size:11px;font-weight:600}
        .lineage .canvas-tip{position:absolute;left:12px;bottom:12px;font-size:10.5px;color:var(--muted);z-index:5;
          background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:4px 9px}
        .lineage .tnode{position:absolute;width:186px;background:var(--surface);border:1.5px solid var(--border);border-radius:12px;
          padding:9px 11px;box-shadow:var(--shadow);cursor:pointer;transition:transform .18s,box-shadow .18s;z-index:2}
        .lineage .tnode:hover{transform:translateY(-2px);box-shadow:var(--shadow-lg)}
        .lineage .tnode.main{border-color:var(--accent);border-width:2px}
        .lineage .tnode.sel{box-shadow:0 0 0 3px var(--accent-soft),var(--shadow-lg);transform:translateY(-2px)}
        .lineage .tnode.rejected{border-style:dashed;opacity:.9}
        .lineage .tnode.rejected .ti{color:var(--muted)}
        .lineage .tnode.parked{border-style:dashed;border-color:var(--warn)}
        .lineage .tnode.ghost{background:var(--surface2);border-style:dashed}
        .lineage .tnode .ty{font-size:9.5px;color:var(--muted);font-weight:750;letter-spacing:.4px}
        .lineage .tnode .ti{font-size:11.8px;font-weight:640;line-height:1.35;margin-top:3px}
        .lineage .tnode .tm{font-size:10px;color:var(--muted);margin-top:6px;display:flex;align-items:center;gap:5px}
        .lineage .ds{width:6px;height:6px;border-radius:50%;flex-shrink:0}
        .lineage .legend{display:flex;gap:15px;flex-wrap:wrap;font-size:11.5px;color:var(--muted);margin-top:16px;
          padding-top:13px;border-top:1px solid var(--border)}
        .lineage .legend span{display:inline-flex;align-items:center;gap:6px}
        .lineage .lg{width:18px;height:0;border-top:2.5px solid var(--accent);display:inline-block}
        .lineage .lg.b{height:12px;width:0;border:0;border-left:2.5px solid var(--accent)}
        .lineage .lg.d{border-top-style:dashed;border-color:var(--muted)}
        .lineage .lg.g{border-color:var(--mint)}
        .lineage .detail{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:16px;
          box-shadow:var(--shadow);position:sticky;top:78px;
          /* E2 修复：详情面板原先**没有高度上限**，长备注（Markdown 正文可任意长）会把面板
             撑到 2000px+，而 .wrap2 是 grid（align-items:start）→ 行高 = 最高子项
             → **整页被撑到 2596px（2.9 屏）**，position:sticky 也就完全失效了
             （比视口还高的 sticky 元素粘不住任何东西）。
             实测：用 ?node= 定位到「带长备注的节点」时 .detail=2230px / 文档高 2596px
             （默认态 961px）。加视口上限 + 内部滚动后，面板回到「贴住视口」的既定设计意图。
             注意：这段 CSS 在 JSX 模板字符串里，注释里**不能出现反引号**（会把模板串截断）。 */
          max-height:calc(100vh - 96px);overflow-y:auto;overscroll-behavior:contain}
        .lineage .detail .dh{font-weight:700;font-size:14px;line-height:1.45}
        .lineage .detail .dr{margin-top:11px;padding:10px 12px;border-radius:var(--radius-sm);background:var(--surface2);
          font-size:11.8px;line-height:1.65}
        .lineage .detail .dl{margin-top:12px;display:flex;flex-direction:column;gap:7px;font-size:11.8px;color:var(--muted)}
        .lineage .detail .dl b{color:var(--text);font-weight:600}
        .lineage .lnkc{color:var(--accent-ink);cursor:pointer;font-size:11.5px;font-weight:600}
        .lineage .lnkc:hover{text-decoration:underline}
        .lineage .cv-empty-wrap{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;pointer-events:none;z-index:2}
        .lineage .cv-loading,.lineage .cv-error{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
          font-size:13px;color:var(--muted);background:var(--bg2);z-index:3}
        .lineage .cv-error{color:var(--danger)}
        /* ── E2：折叠段卡片 ── */
        .lineage .tnode.fold{border:2px dashed var(--accent);background:var(--accent-soft);cursor:zoom-in}
        .lineage .tnode.fold.opened{cursor:zoom-out}
        .lineage .tnode.fold .tm{color:var(--text)}
        .lineage .foldbadge{position:absolute;right:7px;top:5px;font-size:10px;font-weight:800;color:var(--accent-ink);
          background:var(--surface);border:1px solid var(--accent);border-radius:20px;padding:0 6px;line-height:15px}
        /* ── E2：时间窗 / 排布摘要条 ── */
        .lineage .e2bar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:12px;
          background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:9px 12px;box-shadow:var(--shadow)}
        .lineage .e2bar .lbl{font-size:11px;color:var(--muted);font-weight:700;letter-spacing:.3px}
        .lineage .e2bar select{font-size:11.5px;padding:4px 8px;border-radius:9px;border:1px solid var(--border2);
          background:var(--surface);color:var(--text)}
        .lineage .e2bar .sep{width:1px;height:20px;background:var(--border)}
        .lineage .e2sum{font-size:11.5px;color:var(--muted);line-height:1.7}
        /* 卡 2444f38c：诊断数字的展开开关 —— 与 wrapToggle 同一族（小、无边框感、可点），
           但**不加 input**，所以只需 hover 反馈。行内 button 要显式 reset，否则会继承 UA 的
           字体/内边距把这一行撑高（实测过：复选框撑高 3px 的前例）。 */
        .lineage .statsToggle{display:inline;white-space:nowrap;font-size:11.5px;font-weight:650;
          font-family:inherit;color:var(--muted);background:none;border:0;padding:0;margin:0;
          cursor:pointer;text-decoration:underline dotted;text-underline-offset:2px}
        .lineage .statsToggle:hover{color:var(--text)}
        .lineage .e2sum b{color:var(--text);font-weight:650}
        .lineage .e2sum .warn{color:var(--warn-ink);font-weight:700}
        .lineage .e2sum .ok{color:var(--ok-ink);font-weight:700}
        /* E2-B 折行开关：并进「折叠段」组尾部（见 JSX 注释，窄屏不多占一行） */
        .lineage .wrapToggle{display:inline;white-space:nowrap;font-size:11px;font-weight:700;
          letter-spacing:.3px;color:var(--muted);cursor:pointer}
        /* 复选框必须**钉死尺寸并垂直居中**：默认 UA 尺寸（13px）比这一行的行高还高，
           会把 line box 撑高 3px（实测：1440 帧 e2bar 98 → 101、整页 981 → 984）。
           钉成 11px + vertical-align:middle 后行盒不被撑高。 */
        .lineage .wrapToggle input{width:11px;height:11px;margin:0 3px 0 0;vertical-align:middle;
          cursor:pointer;accent-color:var(--accent)}
        .lineage .tnode.cut{border-style:dashed}
        /* ── E2-B 跨带高亮：链外压暗（opacity .28 = 原型 page-runtime.js:248 同值）── */
        .lineage .tnode.dim{opacity:.28}
        .lineage .tnode.dim:hover{opacity:1}
        /* ── E2-B：带分隔线（折行模式）──
           画在带底边 = 带内最后一行卡片下沿；下方还有 132px 横槽给转弯线走。
           用虚线 + 低对比，避免与"边"混淆（边是实线/带箭头）。 */
        .lineage .bandline{position:absolute;left:0;right:0;height:0;border-top:1px dashed var(--border2);
          pointer-events:none;z-index:1}
        /* 带号放**右端**，不放左端：左端 x=8 起、徽标约 35px 宽 → 8..43，
           而第一列卡片从 x=40 起 ⇒ **实测 3~4px 重叠（4 处）**。
           右端从 world 右边 −8 起，落在最后一列卡片右边之外的空档里（K=7 时 1666..1746），实测 0 重叠。 */
        .lineage .bandline .bandno{position:absolute;right:8px;top:3px;font-size:9.5px;font-weight:800;
          letter-spacing:.5px;color:var(--muted);background:var(--surface);border:1px solid var(--border);
          border-radius:20px;padding:0 7px;line-height:15px}
        /* E2：断链标记放在**卡片内部**，不放画布上。
           原先画在卡片左侧（SVG <text> + textAnchor=end），实测在默认视图下：
           卡片若落在世界最左列（x=41），标签右端对齐 41−50=−9 → 文字整段跑到 x<0，
           被画布视口的 overflow:hidden **裁掉，只剩最后一个字**（截图 07 可见「点」）。
           放进卡片内则任何 x、任何缩放都不会被裁。 */
        .lineage .cutchip{font-size:9px;font-weight:800;color:var(--warn);background:var(--surface2);
          border:1px dashed var(--warn);border-radius:20px;padding:0 5px;line-height:14px;margin-left:5px;white-space:nowrap}
        /* 展开态折叠段的就地「收起」抓手 */
        .lineage .e2collapse{position:absolute;font-size:10.5px;font-weight:700;color:var(--accent-ink);
          background:var(--surface);border:1px dashed var(--accent);border-radius:8px;padding:2px 7px;cursor:zoom-out;z-index:3}
        .lineage .e2collapse:hover{background:var(--accent-soft)}
      `}</style>

      <div className="lineage">
        <div className="flex items-center justify-end gap-2 mb-1">
          {/* 项目切换：谱系按项目隔离查看（不选 = 全部项目的节点混排） */}
          <select
            value={projectFilter}
            onChange={(e) => {
              setProjectFilter(e.target.value)
              // 同步 URL：保持深链可分享/可回退
              setSearchParams(e.target.value ? { project: e.target.value } : {}, { replace: true })
            }}
            disabled={loading}
            className="text-[11.5px] px-2.5 py-1.5 rounded-[10px] border focus:outline-none ml-auto self-center"
            style={{ borderColor: 'var(--border2)', background: 'var(--surface)', color: 'var(--text)' }}
            title="按项目筛选决策树"
          >
            <option value="">全部项目</option>
            {projects.map((p) => (
              <option key={p.id} value={p.id}>{p.name}</option>
            ))}
          </select>
        </div>

        {/* 统计条 4 白卡 */}
        <div className="stats">
          <div className="stat">
            <div className="n">{total}</div>
            <div className="l">节点总数</div>
          </div>
          <div className="stat">
            <div className="n" style={{ color: 'var(--accent-ink)' }}>{mainlineN}</div>
            <div className="l">主线步数</div>
          </div>
          <div className="stat">
            <div className="n" style={{ color: 'var(--accent-ink)' }}>{branchN}</div>
            <div className="l">分支 / 候选</div>
          </div>
          <div className="stat">
            <div className="n" style={{ color: 'var(--warn-ink)' }}>{unadoptedN}</div>
            <div className="l">未采纳 / 搁置（可复活）</div>
          </div>
        </div>

        {/* E2 排布控制 + 现算摘要：所有数字都由 computeLayout 现算，无硬编码 */}
        {(() => {
          const s = layout.stats
          // P1（卡 R-20261001-05）：边规格的 meta —— 未归类边与主线断点要**显式可见**，
          // 不许"静默变虚"（设计 §九.2 orphan / §九.1 R1b-R1c）。
          const specMeta = layout.edgeSpecs.meta
          const wScreens = layout.width / 1920
          const hScreens = layout.height / 1080
          const windowLabel =
            WINDOW_OPTIONS.find((o) => o.value === windowDays)?.label ?? `近 ${windowDays} 天`
          const hiddenKind = layout.stubs.filter((x) => x.kind === 'outside-tree').length
          return (
            <div className="e2bar">
              <span className="lbl">时间窗</span>
              <select
                value={String(windowDays)}
                onChange={(e) => setWindowDays(e.target.value === 'null' ? null : Number(e.target.value))}
                disabled={loading}
                title="以「最新一条谱系记录」为基准往前 N 天（不是系统时钟）—— 团队停更时也看得到最近的活动"
              >
                {WINDOW_OPTIONS.map((o) => (
                  <option key={String(o.value)} value={String(o.value)}>
                    {o.label}
                  </option>
                ))}
              </select>
              <span className="sep" />
              <span className="lbl">折叠段</span>
              <span className="e2sum">
                共 <b>{s.foldCandidateCount}</b> 段 · 当前压掉 <b>{s.innerEdges}</b> 步
                {s.expandedFoldCount > 0 && <> · 已展开 {s.expandedFoldCount} 段</>}
                {/* 按钮可见性按**候选段数**判（不是当前折叠卡数）：全部展开后折叠卡为 0，
                    若按 foldCount 判，按钮会连同「收起」一起消失 = 点开就收不回。 */}
                {s.foldCandidateCount > 0 && (
                  <>
                    {' '}
                    <button
                      className="btn ghost"
                      style={{ padding: '2px 8px', fontSize: 11 }}
                      onClick={() =>
                        setExpandedFolds((prev) =>
                          prev.size > 0 ? new Set() : new Set(layout.expandedFolds.concat(layout.folds).map((f) => f.id)),
                        )
                      }
                    >
                      {s.expandedFoldCount > 0 ? '全部收起' : `全部展开（${s.foldCandidateCount} 段）`}
                    </button>
                  </>
                )}
              </span>
              <span className="sep" />
              <div
                className="e2sum"
                // ⚠️ 窄屏（375）实测：写死 minWidth:320 会让这一格**溢出错层**（父 .e2bar 只有 295
                // 宽 ⇒ 子撑到 320 起、right 401 > vw 375），而格内的 warn 标记会跟着被记成
                // "span.warn 横向溢出" HARD（P1 视觉复核抓到的那一条）。
                // min(320px, 100%) = 宽屏保持 320 的原意、窄屏退让到父宽 ⇒ 不再有元素越出视口。
                style={{ flex: 1, minWidth: 'min(320px, 100%)' }}
                data-testid="layout-summary"
                data-stats={JSON.stringify({
                  width: layout.width,
                  height: layout.height,
                  bbox: layout.bbox,
                  wScreens: Number(wScreens.toFixed(3)),
                  hScreens: Number(hScreens.toFixed(3)),
                  ...s,
                })}
              >
                {/* ── E2-B 折行兜底开关 ──
                    位置经过实测选择：**放在现算摘要这一行里**，不新起控制组。
                    理由（375px 同帧对照实测）：工具栏本来就折行，另行放一个带 .sep 的控制组会
                    多占一行 → e2bar 208 → 238px、整页 1644 → 1674px，并让**跨页壳一致性**
                    从此多一条 HARD。放进这段已折成 6 行的摘要文本里，标签自身不新增行高。 */}
                <label
                  className="wrapToggle"
                  title={`把画布从「横向无限」改成「一本可翻页的版」：按阅读序每 ${wrapWidthBound(WRAP_BAND_COLS_DEFAULT)}px 折一条带，跨带父子边走转弯线（只在列间隙/带间横槽里走，不压卡片）。勾选后宽度有硬上界 ${wrapWidthBound(WRAP_BAND_COLS_DEFAULT).toLocaleString('en-US')}px；代价：时间连续性断（读到行尾要「回车」）、带间横槽是纯空白、同一泳道在不同带里 y 可能不同。`}
                >
                  <input
                    type="checkbox"
                    checked={wrapOn}
                    disabled={loading}
                    data-testid="wrap-toggle"
                    onChange={(e) => {
                      setWrapOn(e.target.checked)
                      setChainFocus(null) // 关掉折行 → 跨带高亮一并清零，不留隐藏状态
                    }}
                  />
                  折行
                </label>{' '}
                <button
                  type="button"
                  className="statsToggle"
                  data-testid="layout-stats-toggle"
                  aria-expanded={showLayoutStats}
                  title="画布尺寸与诊断数字（像素 / 屏数 / 收拢省下的空间）—— 给验收与排障用，日常不必常看"
                  onClick={() => setShowLayoutStats((v) => !v)}
                >
                  画布诊断{showLayoutStats ? ' ▾' : ' ▸'}
                </button>{' '}
                {/* 卡片/泳道这类**日常关心**的量始终显示；像素/屏数/收拢 px 属诊断，默认收起。 */}
                卡片 <b>{s.placedCount}</b> / 窗口内 <b>{s.rawInWindow}</b> / 全量 <b>{s.rawTotal}</b> · 泳道{' '}
                <b>{s.laneCount}</b>（主线 + <b>{s.branchLaneCount}</b> 分支）
                {showLayoutStats && (
                  <>
                    {' · '}画布 <b>{layout.width.toLocaleString('en-US')}</b> ×{' '}
                    <b>{layout.height.toLocaleString('en-US')}</b> px（<b>{wScreens.toFixed(2)}</b> 屏 ×{' '}
                    <b>{hScreens.toFixed(2)}</b> 屏 @1920×1080） · 收拢 {s.singleRootCount} 个单节点树（省{' '}
                    {s.parkedSavingPx.toLocaleString('en-US')} px）
                  </>
                )}
                <br />
                时间窗「{windowLabel}」：
                {s.hiddenNodes === 0 && layout.stubs.length === 0 ? (
                  <span className="ok"> 未滤掉任何节点</span>
                ) : (
                  <>
                    <span className="warn">
                      {' '}
                      滤掉 {s.hiddenNodes} 个节点 / 断掉 {s.cutEdges + s.danglingParentEdges} 条父子边
                    </span>
                    （其中 {s.cutEdges} 条是窗口外父节点、{hiddenKind} 条是父不在当前项目视图内；画布左侧已用虚线标注）
                  </>
                )}
                {/* ── P1 边规格标记（卡 R-20261001-05）──
                    orphan = 脱离主线的链（后端哨兵 unassigned_mainline_count 那批）/ 父已解析不到：
                    **专用样式 + 计数**，不静默变灰虚（设计 §九.2）。
                    主线断点 = 主线段数 − 1：分段必须看得见，不许靠"看起来连着"蒙混（§九.1 R1b/R1c）。 */}
                {specMeta.counts.orphan > 0 && (
                  <>
                    <br />
                    <span
                      className="warn"
                      // 这两个标记承载「未归类 N 条边」的可数信息，
                      // 这个**可数证据** ⇒ 与主线直通那条口径一致：可读性优先于配色。
                      // macaron 下 .warn(--warn) 实测对比度 1.79 < 3（同「深字深底糊字」一类），
                      // 故显式用 --text（三主题 11.91 / 14.15 / 17.74）。字号/字重/文案一字未动。
                      style={{ color: 'var(--text)' }}
                      data-lineage-orphan-count={specMeta.counts.orphan}
                      title={
                        '脱离主线的链（不属于任何分支）或父已不存在 —— 与主线的关系未知，' +
                        '故画成 warn 色**实线**（宽 2.0，与主线的 accent 粗实线一眼可分）并计数；' +
                        '不并入主线实线，也**不**改成虚线。父悬空 ' + specMeta.breaks.dangling.length +
                        ' 个 / 无父 ' + specMeta.breaks.unknown.length + ' 个'
                      }
                    >
                      {' '}
                      未归类 {specMeta.counts.orphan} 条边（脱离主线的链 / 父已不存在，已用 warn 色实线（宽 2.0）标出）
                    </span>
                  </>
                )}
                {specMeta.bypassCount > 0 && (
                  <>
                    {' '}
                    <span
                      className="ok"
                      data-lineage-bypass-count={specMeta.bypassCount}
                      // ⚠️ 颜色用 --text 而**不是** .ok 的 --ok：后者在本栏底色下的实测对比度只有
                      // **2.01**（macaron/dark；复核者的 soft 项「span.ok contrast 2.01」），低于 3。
                      // 这块文案承载的是「主线直通 N 条」这个**可数证据**，可读性优先于配色；
                      // 语义由文案 + data-lineage-bypass-count 属性承担。字号不变（同栏 11.5px）。
                      style={{ color: 'var(--text)' }}
                      title="主线直通派生边（渲染层补线，不写库）：同一棵树里相邻主线节点之间、没有作者父子边的那几对"
                    >
                      主线直通 {specMeta.bypassCount} 条（派生）
                    </span>
                  </>
                )}
                {specMeta.breakpoints > 0 && (
                  <>
                    <br />
                    <span
                      className="warn"
                      // 同上：颜色保证可读性，字号、字重和文案保持一致。
                      style={{ color: 'var(--text)' }}
                      data-lineage-mainline-breaks={specMeta.breakpoints}
                      title="主线被终态节点（rejected / parked）打断的处数：这些位置的线不再是主线实线"
                    >
                      {' '}
                      主线断点 {specMeta.breakpoints} 处（共 {specMeta.mainlineSegmentCount} 段）
                    </span>
                  </>
                )}
                {/* ── E2-B 折行兜底状态（**三态可分**，不再是一句「尚未实现」的挂账红字）──
                    ① 已启用 → 绿字报「上界 N px / 带数 M / 转弯线 X 条」，并自证 width ≤ bound；
                    ② 未启用 + 有超阈树 → 红字说清「谁超了、差多少、开了能压到多少」；
                    ③ 未启用 + 无超阈树 → 什么都不说（不制造无信息量的告警）。 */}
                {s.wrapMeta.enabled ? (
                  <span className="ok">
                    <br />
                    ✅ 折行兜底已启用：每带 {s.wrapMeta.k} 列 → 宽度上界{' '}
                    {s.wrapMeta.widthBound?.toLocaleString('en-US')} px（现算 {layout.width.toLocaleString('en-US')} px
                    {s.wrapMeta.widthBoundRespected ? '，未越界' : '，**已越界**'}
                    {s.wrapMeta.withinSpecWidth === false && '，**且超过 1920px 口径**'}）· {s.wrapMeta.bandCount} 条带 ·
                    跨带转弯线 {s.wrapMeta.wrapEdges} 条 ·{' '}
                    {s.wrapMeta.wrappedRoots.length} 棵树因超 {s.wrapMeta.k} 列被折
                    {s.wrapMeta.wrappedRoots.length > 0 && <>（最深 {s.wrapMeta.wrappedRoots[0].depth} 列）</>}
                  </span>
                ) : (
                  s.wrapCandidates.length > 0 && (
                    <span className="warn">
                      <br />
                      ⚠️ 有 {s.wrapCandidates.length} 棵树的列数超过 {WRAP_DEPTH_COLS_UI}（最深{' '}
                      {s.wrapCandidates[0].depth} 列）—— 该树宽度没有硬上界。勾选上方「折行兜底」即可压到{' '}
                      {wrapWidthBound(WRAP_BAND_COLS_DEFAULT).toLocaleString('en-US')} px 以内。
                    </span>
                  )
                )}
              </div>
            </div>
          )
        })()}

        <div className="wrap2">
          <div>
            <div
              className="canvas"
              ref={canvasRef}
              onMouseDown={onCanvasMouseDown}
            >
              <div
                className="world"
                data-world="1"
                style={{ width: ww, height: wh, transform: `translate(${view.x}px,${view.y}px) scale(${view.s})` }}
                onClick={(e) => {
                  // 点空白 = 取消跨带高亮（拖拽结束不该被当成点击）
                  if (draggedRef.current) return
                  if ((e.target as HTMLElement).closest('.tnode')) return
                  setChainFocus(null)
                }}
              >
                <div className="grid-bg" />
                {/* ── E2-B 带分隔线 + 带号 ──
                    折行把画布变成「一本可翻页的版」，没有带边界读者会以为第 K 列后面还有内容。
                    分隔线画在**带间横槽的中线**（转弯线的轨道所在），不压任何卡片。 */}
                {layout.bands.map((b) => (
                  <div
                    key={`band-${b.band}`}
                    className="bandline"
                    data-band={b.band}
                    data-band-rows={b.rows}
                    style={{ top: b.top + b.contentHeight }}
                    title={`第 ${b.band + 1} 带 · ${b.rows} 条泳道 · ${b.laneIdxs.length} 行（带内只排本带实际出现的泳道）`}
                  >
                    <span className="bandno">带 {b.band + 1}</span>
                  </div>
                ))}
                {/* 泳道标签（主线 + 各分支聚合，E2 起按 /api/lineage/branches 的 display_label 分组） */}
                {layout.lanes.map((l) => (
                  <div
                    key={l.label + l.y}
                    className="lane-tag"
                    style={{ top: l.y, left: 40, borderColor: l.kind === 'mainline' ? 'var(--accent)' : 'var(--border)' }}
                    title={`${l.kind === 'mainline' ? '主线' : l.kind === 'branch' ? '分支聚合' : '未纳入分支聚合的散节点'} · ${l.count} 张卡`}
                  >
                    {l.label}
                    <span style={{ marginLeft: 5 }}>{l.count}</span>
                  </div>
                ))}
                <svg
                  width={ww}
                  height={wh}
                  style={{ position: 'absolute', left: 0, top: 0, overflow: 'visible', pointerEvents: 'none' }}
                >
                  <defs>
                    <marker id="arm" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto">
                      <path d="M0,0 L6,3 L0,6 Z" style={{ fill: 'var(--accent)' }} />
                    </marker>
                    <marker id="arg" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto">
                      <path d="M0,0 L6,3 L0,6 Z" style={{ fill: 'var(--mint)' }} />
                    </marker>
                  </defs>
                  {layout.edges.map((c, i) => {
                    // 跨带高亮：链上的边全亮（含转弯线），链外压暗到 .28
                    const dimmed = chainIds ? !(chainIds.has(c.from) && chainIds.has(c.to)) : false
                    return (
                      <path
                        key={i}
                        d={c.d}
                        fill="none"
                        strokeWidth={c.w}
                        markerEnd={c.marker ? `url(#${c.marker})` : undefined}
                        data-edge-wrap={c.wrap ? '1' : '0'}
                        data-edge-dim={dimmed ? '1' : '0'}
                        data-edge-variant={c.variant}
                        style={{ stroke: c.color, strokeDasharray: c.dash, opacity: dimmed ? 0.28 : 1 }}
                      />
                    )
                  })}
                  {/* E2 时间窗边界：窗口外/视图外的父节点画一小截虚线（说「上游还在，只是不在这张图里」），
                      文字标记则放在卡片内部（见 .cutchip）—— 画在外面的标签会被画布视口裁掉。 */}
                  {layout.stubs.map((st) => (
                    <g key={`stub-${st.nodeId}`} data-stub={st.kind} data-stub-node={st.nodeId}>
                      <title>{st.kind === 'window' ? '父节点在时间窗之外（切换时间窗即可看到）' : '父节点不在当前项目视图内'}</title>
                      <path
                        d={`M${st.x},${st.y} L${Math.max(2, st.x - 46)},${st.y}`}
                        fill="none"
                        strokeWidth={1.6}
                        strokeDasharray="4 4"
                        style={{ stroke: 'var(--warn)' }}
                      />
                      <circle cx={Math.max(2, st.x - 46)} cy={st.y} r={2.4} style={{ fill: 'var(--warn)' }} />
                    </g>
                  ))}
                </svg>

                {/* E2 展开态的折叠段：折叠卡片已经消失（成员各自成卡），必须给一个
                    就地「收起」抓手 —— 否则点开就再也收不回去（实测的死路）。 */}
                {layout.expandedFolds.map((f) => {
                  const ps = f.memberIds.map((id) => placedById.get(id)).filter(Boolean) as PlacedNode[]
                  if (!ps.length) return null
                  const left = Math.min(...ps.map((p) => p.x))
                  const top = Math.min(...ps.map((p) => p.y))
                  return (
                    <button
                      key={`open-${f.id}`}
                      className="e2collapse"
                      data-expanded-fold={f.id}
                      title={`收起这段（${f.count} 步 ${metaOf(f.nodeType).typeLabel}）`}
                      style={{ left, top: top - 26, position: 'absolute' }}
                      onClick={(e) => {
                        e.stopPropagation()
                        toggleFold(f.id)
                      }}
                    >
                      ⤡ 收起这 {f.count} 步
                    </button>
                  )
                })}
                {layout.placed.map((p) => {
                  // 折叠段的 id 是合成 id（`fold:<段首 id>`），**不在 `nodes` 里** ——
                  // 先按 p.fold 分支处理，否则 `byId.get(p.id)` 拿不到节点 → 整张卡渲染成 null
                  // （实测：3 个折叠段全都不显示，画布只剩 41 张卡）。
                  const f = p.fold
                  const n = f ? byId.get(f.headId) : byId.get(p.id)
                  if (!n) return null
                  const isOpen = !!f && expandedFolds.has(p.id)
                  const status = f ? f.status : n.status
                  const isMain = f ? f.isMainline : n.is_mainline
                  const cls = ['tnode']
                  if (isMain) cls.push('main')
                  // ghost = 待评估候选，按 **status** 判（原型 `nodeClass()`：`n.status==='suggested'`），
                  // 不要按 node_type —— 否则 fork 出的候选（node_type='fork'）不会走 ghost 样式。
                  else if (status === 'suggested') cls.push('ghost')
                  if (status === 'rejected') cls.push('rejected')
                  if (status === 'parked') cls.push('parked')
                  if (p.id === selectedId) cls.push('sel')
                  if (f) cls.push('fold')
                  if (p.cutFrom) cls.push('cut')
                  // 跨带高亮：链外卡片压暗（与边的 .28 同值）
                  if (chainIds && !chainIds.has(p.id)) cls.push('dim')
                  // ── 折叠段卡片：×N + 起止日期 + 类型，点击就地展开/收起 ──
                  if (f) {
                    return (
                      <div
                        key={p.id}
                        className={cls.join(' ')}
                        data-node={p.id}
                        data-fold={p.id}
                        data-fold-count={f.count}
                        data-band={p.band ?? undefined}
                        data-col={p.col ?? undefined}
                        data-seq={p.seq ?? undefined}
                        title={`折叠段：${f.count} 个「${metaOf(f.nodeType).typeLabel}」节点连续串链，中间没有分叉。点击${isOpen ? '收起' : '展开'}逐张查看。成员 ${f.memberIds.length} 个`}
                        style={{ left: p.x, top: p.y, width: NODE_W }}
                        onClick={(e) => {
                          if (draggedRef.current) return
                          e.stopPropagation()
                          // ⚠️ 只加跨带高亮焦点，**不改**既有的折叠点击语义
                          //    （原先这里只 toggleFold，不写 selectedId；顺手改会让详情面板行为变化）
                          setChainFocus((prev) => (prev === p.id ? null : p.id))
                          toggleFold(p.id)
                        }}
                      >
                        <div className="ty" style={{ color: 'var(--accent-ink)' }}>
                          折叠段 · {metaOf(f.nodeType).typeLabel} ×{f.count}
                          {p.cutFrom && <CutChip kind={p.cutFrom} />}
                        </div>
                        <div className="ti">
                          {fmtDate(f.startedAt)} → {fmtDate(f.endedAt)}
                        </div>
                        <div className="tm">
                          <span className="ds" style={{ background: metaOf(f.nodeType).color }} />
                          {statusLabelOf(f.status)}
                          {!f.statusUniform ? '（混合）' : ''} · {f.count} 步串成 1 步
                        </div>
                        <span className="foldbadge">{isOpen ? '−' : `×${f.count}`}</span>
                      </div>
                    )
                  }
                  const m = metaOf(n.node_type)
                  return (
                    <div
                      key={p.id}
                      className={cls.join(' ')}
                      data-node={p.id}
                      data-band={p.band ?? undefined}
                      data-col={p.col ?? undefined}
                      data-seq={p.seq ?? undefined}
                      data-parked={p.parked ? '1' : undefined}
                      style={{ left: p.x, top: p.y, width: NODE_W }}
                      onClick={() => {
                        if (!draggedRef.current) {
                          setSelectedId(p.id)
                          // 跨带高亮只跟用户动作走（见 chainFocus 注释）
                          setChainFocus((prev) => (prev === p.id ? null : p.id))
                        }
                      }}
                    >
                      <div className="ty">
                        {m.typeLabel}
                        {n.branch_label ? ` · 分支 ${n.branch_label}` : ''}
                        {p.cutFrom && <CutChip kind={p.cutFrom} />}
                      </div>
                      <div className="ti">{truncate(nodeTitle(n), 30)}</div>
                      <div className="tm">
                        <span className="ds" style={{ background: m.color }} />
                        {statusLabelOf(n.status)} · {fmtDate(n.created_at)}
                      </div>
                    </div>
                  )
                })}
              </div>

              {loading && <div className="cv-loading">加载中…</div>}
              {error && <div className="cv-error">加载失败：{error}</div>}
              {!loading && !error && nodes.length === 0 && (
                <div className="cv-empty-wrap">
                  <div className="empty">
                    谱系还是空的 —— 采纳建议/完成任务/提升想法时会自动写入决策节点
                  </div>
                </div>
              )}

              <div className="canvas-tip" onMouseDown={(e) => e.stopPropagation()}>
                拖动画布平移 · 滚轮缩放 · 点击节点看决策记录
              </div>
              <div className="canvas-hud" onMouseDown={(e) => e.stopPropagation()}>
                <div className="hud" onClick={() => zoomBy(1 / 1.15)}>−</div>
                <div className="hud wide">{Math.round(view.s * 100)}%</div>
                <div className="hud" onClick={() => zoomBy(1.15)}>＋</div>
                <div className="hud wide" onClick={fit}>适应全部</div>
                <div className="hud wide" onClick={home}>回到主线</div>
              </div>
            </div>

            {/* 图例 */}
            <div className="legend">
              <span><i className="lg" />主线（粗实线）</span>
              <span><i className="lg b" />分支（细线）</span>
              <span><i className="lg d" />未采纳 / 搁置（虚线）</span>
              <span><i className="lg g" />复活 · 回归主线（绿虚线）</span>
              {/* v4 §十.3：图例必须写清**语义边界** —— bypass 是**渲染层补的派生线**，
                  只表达「主线在这一段是连续的」，**不声称**两端有作者写下的父子关系
                  （图上的可达关系不能直接推断为作者写下的关系或运行时影响）。
                  形态：与主线同色、**实线**、比主线**略细**、**无箭头** ⇒ 与作者写下的父子边（带箭头）一眼可分。 */}
              <span
                data-legend="bypass"
                title="主线直通（派生线）：把同一棵树里相邻的两个主线节点连起来 —— 即使它们在作者写下的父子链上不相邻（中间夹着被否/分支节点）。它只说明「主线在这一段是连续的」，不代表两端有父子关系；数据侧补上真实直连（或断链修好）后它会自然消失。"
              >
                <i
                  className="lg"
                  style={{ borderTopWidth: 2, borderTopStyle: 'solid', borderColor: 'var(--accent)' }}
                />
                主线直通（派生实线 · 略细 · 无箭头）
              </span>
            </div>
          </div>

          {/* 节点详情面板 */}
          <div className="detail">
            {selFold ? (
              <>
                <div className="dh">折叠段 · {metaOf(selFold.nodeType).typeLabel} ×{selFold.count}</div>
                <div style={{ marginTop: 8, display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                  <span className="chip soft">{statusLabelOf(selFold.status)}</span>
                  <span className="chip soft">{selFold.isMainline ? '主线' : `分支 ${selFold.branchLabel || '-'}`}</span>
                  <span className="chip soft">{selFold.count} 步串成 1 步</span>
                </div>
                <div className="dr">
                  <b style={{ color: 'var(--text)' }}>为什么折叠：</b>
                  这 {selFold.count} 个「{metaOf(selFold.nodeType).typeLabel}」节点在链上首尾直连、
                  中间没有分叉，逐张铺开只会把画布无谓地撑长。折叠后它们合成 1 步，
                  <b style={{ color: 'var(--text)' }}>展开即可逐张查看</b>（节点与边一个都没丢）。
                </div>
                <div className="dl">
                  <div><b>起止</b> {fmtDate(selFold.startedAt)} → {fmtDate(selFold.endedAt)}</div>
                  <div><b>成员数</b> {selFold.memberIds.length}</div>
                  <div>
                    <b>段首</b>{' '}
                    {(() => {
                      const h = byId.get(selFold.headId)
                      return h ? nodeTitle(h) : '—'
                    })()}
                  </div>
                  <div>
                    <b>段尾</b>{' '}
                    {(() => {
                      const t = byId.get(selFold.tailId)
                      return t ? nodeTitle(t) : '—'
                    })()}
                  </div>
                </div>
                <div style={{ display: 'flex', gap: 8, marginTop: 14, flexWrap: 'wrap' }}>
                  <button className="btn primary" onClick={() => toggleFold(selFold.id)}>
                    {expandedFolds.has(selFold.id) ? '收起这段' : '展开这段（逐张查看）'}
                  </button>
                  <button
                    className="btn"
                    onClick={() => {
                      const h = byId.get(selFold.headId)
                      if (h) {
                        // 展开后选中段首节点（展开是异步 state，先记下要选谁）
                        setSelectedId(selFold.headId)
                        if (!expandedFolds.has(selFold.id)) toggleFold(selFold.id)
                      }
                    }}
                  >
                    展开并定位段首
                  </button>
                </div>
              </>
            ) : !sel ? (
              <>
                <div className="dh" style={{ color: 'var(--muted)', fontWeight: 500 }}>选择画布中的节点</div>
                <div style={{ marginTop: 8, color: 'var(--muted)', fontSize: 12 }}>
                  点击左侧谱系节点，查看它的决策记录与可执行操作。
                </div>
              </>
            ) : (
              <>
                <div className="dh">{nodeTitle(sel)}</div>
                <div style={{ marginTop: 8, display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                  <span className={`chip ${sel.status === 'rejected' || sel.status === 'parked' ? 'p1' : 'done'}`}>
                    {statusLabelOf(sel.status)}
                  </span>
                  <span className="chip soft">{metaOf(sel.node_type).typeLabel}</span>
                  <span className="chip soft">{sel.is_mainline ? '主线' : `分支 ${sel.branch_label || '-'}`}</span>
                </div>
                <div className="dr">
                  <b style={{ color: 'var(--text)' }}>决策记录：</b>
                  {sel.note ? <Markdown compact>{sel.note}</Markdown> : '—'}
                </div>
                <div className="dl">
                  <div><b>时间</b> {fmtDate(sel.created_at)}</div>
                  <div>
                    <b>关联</b>{' '}
                    {sel.source_ref ? (
                      <>
                        <span className="lnkc" onClick={onAct}>{sel.source_ref}</span>
                        {(() => {
                          // 方案A：任务实时状态在此展示（不回写节点 status）；
                          // source_ref 也可能是 insight id，查不到就不显示，不误标
                          const t = taskStatusMap.get(sel.source_ref)
                          if (!t) return null
                          const lbl = TASK_STATUS_LABEL[t.status] ?? t.status
                          return <span className="chip soft" style={{ marginLeft: 6 }}>任务：{lbl}</span>
                        })()}
                      </>
                    ) : (
                      '—'
                    )}
                  </div>
                  <div><b>角色</b> <ActorInline actor={sel.actor} /></div>
                  <div><b>父节点</b> {selParent ? nodeTitle(selParent) : '—'}</div>
                </div>
                <div style={{ display: 'flex', gap: 8, marginTop: 14, flexWrap: 'wrap' }}>
                  {acts.map((a) => (
                    <button
                      key={a.label}
                      className={`btn ${a.cls}`}
                      onClick={() => sel && onActClick(a, sel)}
                    >
                      {a.label}
                    </button>
                  ))}
                </div>
              </>
            )}
          </div>
        </div>
      </div>

      {/* 必填理由模态：revive / fork / merge 三个写动作统一入口 */}
      {pending && (
        <LineageNoteModal
          title={
            pending.kind === 'revive'
              ? '复活此分支（必填理由）'
              : pending.kind === 'fork'
                ? '从此分叉（必填理由）'
                : '合并回主线（必填理由）'
          }
          desc={
            pending.kind === 'revive'
              ? '基于被否决/搁置分支重新推进 —— 写清原否决理由与新条件。'
              : pending.kind === 'fork'
                ? '提出一个待评估的新候选方向。'
                : '将分支结论回归主线，保留原分支并画回归虚线。'
          }
          submitLabel={
            pending.kind === 'revive' ? '确认复活' : pending.kind === 'fork' ? '确认分叉' : '确认合并'
          }
          onClose={() => setPending(null)}
          onSubmit={async (note) => {
            const id = pending.nodeId
            if (pending.kind === 'revive') {
              const r = await reviveLineageNode(id, note, 'human')
              await refreshTree(r.id)
              showToast('已复活 → 长出新分支')
            } else if (pending.kind === 'fork') {
              const r = await forkLineageNode(id, note, 'human')
              await refreshTree(r.id)
              showToast('已从此节点分叉出新候选方案')
            } else {
              const r = await mergeLineageNode(id, note, 'human')
              await refreshTree(r.id)
              showToast('已合并回主线')
            }
          }}
        />
      )}

      {/* 操作反馈 toast */}
      {toastMsg && (
        <div
          style={{
            position: 'fixed', left: '50%', bottom: 32, transform: 'translateX(-50%)', zIndex: 70,
            background: toastMsg.warn ? 'var(--danger-ink)' : 'var(--action-bg)', color: toastMsg.warn ? 'var(--bg)' : 'var(--action-text)',
            padding: '10px 18px', borderRadius: 10, fontSize: 13, fontWeight: 600,
            boxShadow: 'var(--shadow-lg)',
          }}
        >
          {toastMsg.text}
        </div>
      )}
    </V4Shell>
  )
}
