/**
 * 谱系边的**规格（EdgeSpec）** —— 纯函数，零运行时 import（编译产物可被 node 直接跑）。
 *
 * ── 边规格的职责（设计 §九 v3）─────────────────────────────────────────
 * 旧实现由 lineageLayout.ts 的 edgeStyleOf(child) 选择线型，只看子节点的
 * status / is_mainline 而不看父节点，导致灰虚线之后仍可能出现粗实线。
 * 当子节点 is_mainline=true 而父为终态时，必须同时考虑两端，才能保持线型语义。
 *
 * 本模块把线型变成**边的属性**，并且**由两端共同决定**：
 *   EdgeSpec = { from, to, source: 'parent' | 'merge', variant }
 * variant 取 v3 §九.2 的六档（含新增的 orphan），终态集合按 §九.3-1 修正为
 *   **{ rejected, parked }**（dropped **不在数据域内** —— models/lineage.py:45 是
 *   active/adopted/rejected/parked/suggested/merged）。
 *
 * ── 判定顺序（**优先级就是这段顺序，改它就是改契约**）────────────────────────────
 *   1. source = 'merge'                  → merge        （P2 扩展位；P1 默认不产出）
 *   2. child 是终态                       → terminal     （灰虚、无箭头、不得回接主线）
 *   3. 父**解析不到**（声明了父但视图内没有）→ orphan       （未归类：计数 + 标记，不画主线实线）
 *   4. child 非主线 且 它挂在一条**脱离主线的链**上 → orphan（同一档：掉出主线的尾部）
 *   5. 父主线（非终态）且 child 主线        → trunk        （粗实 + 箭头）
 *   6. 父主线（非终态）且 child 非主线      → branch       （灰虚 + 箭头：从实线分出去的那条）
 *   7. 其余（两端都非主线；**或父是终态而子回落主线**）→ branch-chain（灰虚细）
 *
 *   第 7 条里那个「父终态 ⇒ 子回落主线」是本需求的关键：D1 回落规则（services/lineage.py
 *   _inherited_is_mainline）**有意**让被否之后的新节点回到主线（治「被否沿链传染」那个 bug）。
 *   本模块**不动那条数据语义**（落库的 is_mainline 一字不改、既有两个后端测试继续通过），
 *   只让**渲染层**不再把「否决之后的延续」画成主线实线 ⇒ 两层各管一件事，互不写对方的状态。
 *
 * ── orphan 的两种来源（必须在同一档里，否则 R2 的计数会落空）────────────────────
 *   a) **声明了父但解析不到**（悬空 parent_id / 父被项目视图切掉）—— 边画不出来，只计数；
 *   b) **脱离主线的链**：从该节点沿可解析的父指针上溯，**遇不到任何主线节点**就到头
 *      （头部的父缺失/悬空）⇒ 整条链都不属于任何分支（后端哨兵 unassigned_mainline_count
 *      对应这类脱离主线的链）。若只按「两端都非主线 ⇒ branch-chain」处理，
 *      就会把未归类的链静默改成灰虚线，丢失独立的 orphan 语义与计数。
 *
 * ── 时间窗 stub **不是** parent 边（§九.3-3）────────────────────────────────────
 * 父被时间窗滤掉时（id 在本次树响应里、只是不在窗口内），画布画的是 warn 短虚线 stub，
 * **不产出 EdgeSpec** —— 否则 R5 检查器会把 stub 当成一条「虚边」而凭空多出「虚→实」转折。
 * 判据靠 opts.windowCutIds（= applyWindow 的 hidden.nodeIds）区分「窗口滤掉」与「真悬空」。
 *
 * ── 复核对齐（§九.3-3）───────────────────────────────────────────────────────
 * 「相邻」随 时间窗 / 折叠档 / expandedIds 变化 ⇒ 输出**必须带 meta**，把生效参数三元组
 * 写进去，否则「R1 成立」没有确定含义。故返回值是 EdgeSpec[] **且带 .meta**
 * （交叉类型：既是数组、也带 meta；不写成 { meta, specs } 是为了不偏离判据里写死的
 * buildEdgeSpecs(nodes, opts) => EdgeSpec[]）。
 */

/** 边的变体（v3 §九.2 六档 + v4 §十.1 的 bypass）。 */
export type EdgeVariant =
  | 'trunk' | 'branch' | 'branch-chain' | 'orphan' | 'merge' | 'terminal' | 'bypass'
/**
 * 边的来源：
 *   parent = parent_id 派生的父子边（**作者写下的关系**）
 *   merge  = 显式并入（P2；P1 恒 0）
 *   bypass = **渲染层补的**「主线直通」派生边（v4 §十.1）—— **不声称**两端有作者写下的父子关系，
 *            只表达「主线在这一段是连续的」。数据侧若补了真实直连，它会自然消失（不写库）。
 */
export type EdgeSpecSource = 'parent' | 'merge' | 'bypass'

export interface EdgeSpec {
  from: string
  to: string
  source: EdgeSpecSource
  variant: EdgeVariant
}

/** 终态集合（v3 §九.3-1 修正：**parked 在内**、**dropped 不在数据域内**）。 */
export const TERMINAL_STATUSES: readonly string[] = ['rejected', 'parked']
/** 数据域（models/lineage.py:45）—— 守卫断言 TERMINAL_STATUSES ⊆ 本表。 */
export const LINEAGE_STATUS_DOMAIN: readonly string[] = [
  'active', 'adopted', 'rejected', 'parked', 'suggested', 'merged',
]
/** R5 的虚实划分：实 = {trunk, **bypass**, merge}；虚 = 其余。**stub 不参与 R5 计数**。 */
export const SOLID_VARIANTS: readonly string[] = ['trunk', 'bypass', 'merge']

/** 本模块需要的最小节点形状（结构性兼容 LineageNode；**只读**）。 */
export interface EdgeSpecNode {
  id: string
  parent_id: string | null
  status: string
  is_mainline: boolean
  merged_from?: string[]
  /** 列序（画布 x 的主要依据）。**bypass 的「相邻」= 每个 root 内按它排序后的相邻**。 */
  depth?: number
  /** 所属树。bypass **不跨树**连（不同 root 的主线不是一个序列）。 */
  root_id?: string | null
}

export interface EdgeSpecOpts {
  /** 时间窗天数（元信息用；不参与判定 —— 判定吃的是已经滤过的 nodes）。 */
  windowDays?: number | null
  /** 折叠档（元信息用）。⚠️ 与 lineageLayout.LayoutOptions.fold 同陷阱：传 `false` 会被当成**默认折叠**（静默退化）。 */
  fold?: { types?: string[]; minRun?: number } | null
  /** 已展开的折叠段 id（元信息用）。 */
  expandedIds?: Iterable<string> | null
  /**
   * 被**时间窗**滤掉的节点 id（= applyWindow 的 hidden.nodeIds）。
   * 声明了父、但父在这个集合里 ⇒ 那是 stub，**不产出 parent 边**。
   */
  windowCutIds?: Iterable<string> | null
  /** P2 扩展位：是否产出 source='merge' 的边（默认 false —— P1 渲染仍走既有 merge 循环）。 */
  includeMerge?: boolean
}

export interface EdgeSpecMeta {
  /* ── 生效参数（复核对齐用；判据必须钉这三项）── */
  windowDays: number | null
  foldTypes: string[]
  foldMinRun: number
  expandedIds: string[]
  includeMerge: boolean
  /** 判定时可见（折叠 + 时间窗之后）的节点数。 */
  nodeCount: number
  /** 被时间窗滤掉的节点数（仅计数；stub 不产出边）。 */
  windowCutCount: number

  /* ── 变体计数 ── */
  counts: {
    trunk: number
    branch: number
    branchChain: number
    orphan: number
    merge: number
    terminal: number
    bypass: number
    total: number
  }
  /** bypass（主线直通**派生**边）的条数 == 相邻主线对数量（不含已被真实父子边连上的那些对）。 */
  bypassCount: number
  /** 被 bypass 覆盖掉的那一对对（便于逐个复核）。 */
  bypassPairs: { from: string; to: string }[]

  /* ── 断链三态（R2）── */
  breaks: {
    /** 视图内 parent_id 为空（链头 / 分叉点未知）。 */
    unknown: string[]
    /** 声明了父、但父既不在视图内也不是被时间窗滤掉的（悬空 / 被项目视图切掉）。 */
    dangling: string[]
    /** 父被时间窗滤掉 ⇒ 画 stub，**不是** parent 边（R5 必须排除）。 */
    windowStub: string[]
  }

  /* ── 主线分段（R1b / R1c）── */
  mainlineSegments: { headId: string; size: number }[]
  mainlineSegmentCount: number
  /** 段间断点数 = max(0, 段数 − 1)：每一处都必须有显式断点表达。 */
  breakpoints: number
  /** 链头数（= 主线段头数）—— R1c：渲染段数必须等于数据的链头数（不得为凑一条线而编造）。 */
  chainHeadCount: number

  /* ── R5 ── */
  /**
   * 沿 parent 链的「虚 → 实」相邻转折次数，**计 bypass 后**的 R5（= **判据口径**：
   * 一个转折点若有实线 bypass 直通进入，观感上主线并没有断 ⇒ 不计）。
   * 目标为 0（§十.2 第 2 条）；计算排除 merge 边与 stub。
   */
  virtualToSolid: number
  /**
   * R5 的三种计数口径：
   *   rawIgnoringBypass = 不计 bypass 的转折数（v3 口径）
   *   explained         = **可由 R3 解释**的转折数：转折点那个节点，其入边之所以是虚，
   *                       是因为**它的父是终态**（R3 明令这条不得为实）—— 与 R1a（段内必须实）
   *                       天然互斥，属「判据自身的不动点」，不是缺陷
   *   unexplained       = **rawIgnoringBypass − explained** ⇒ R5 要归零的那个数（判据：必须为 0）
   *
   * ⚠️ 恒等式是 `rawIgnoringBypass === explained + unexplained`（**两者同口径**）；
   *    不要把它和 `virtualToSolid`（计 bypass 后的剩余）相加 —— 那是**另一个口径**。
   * R3 与 R1a 可要求同一处分别为虚、为实，因此 raw 不能仅靠样式归零；
   * 拓扑归零靠 §十 的 bypass 派生边（P1.5 已落地）。
   */
  virtualToSolidUnexplained: number
  virtualToSolidExplainedByR3: number
  /** 被 R3 解释掉的转折点节点 id（可逐个复核）。 */
  r3ExplainedAt: string[]
  /**
   * 不计 bypass 的 R5 计数（v3 口径）。
   * 与 virtualToSolid 的差就是 bypass **拓扑上解决掉**的那几次（§十.2 第 2 条）。
   */
  virtualToSolidIgnoringBypass: number
  /** 因为有一条**实线 bypass 进入**而不再构成「虚→实」的转折点节点 id。 */
  bypassAbsorbed: string[]
}

/** 规范形状：既是 EdgeSpec[]，也带 meta。 */
export type EdgeSpecs = EdgeSpec[] & { meta: EdgeSpecMeta }

export function isTerminalStatus(status: string): boolean {
  return TERMINAL_STATUSES.indexOf(status) >= 0
}

/** 单条 parent 边的判定（**唯一实现**；buildEdgeSpecs 与渲染侧都走它）。 */
export function classifyParentEdge(
  parent: EdgeSpecNode | null,
  child: EdgeSpecNode,
  detachedFromMainline: boolean,
): EdgeVariant {
  if (isTerminalStatus(child.status)) return 'terminal'
  if (parent === null) return 'orphan'
  if (!child.is_mainline && detachedFromMainline) return 'orphan'
  const parentTerminal = isTerminalStatus(parent.status)
  if (!parentTerminal && parent.is_mainline && child.is_mainline) return 'trunk'
  if (!parentTerminal && parent.is_mainline && !child.is_mainline) return 'branch'
  return 'branch-chain'
}

/**
 * 该节点是否挂在一条**脱离主线的链**上：沿可解析的父指针上溯，遇不到任何主线节点就到头。
 * （循环防御：重复访问即视为不可判 ⇒ false，绝不挂死。）
 */
function makeDetachedLookup(byId: Map<string, EdgeSpecNode>): (n: EdgeSpecNode) => boolean {
  const memo = new Map<string, boolean>()
  return (start: EdgeSpecNode): boolean => {
    if (start.is_mainline) return false
    const seen = new Set<string>()
    let cur: EdgeSpecNode | undefined = start
    while (cur) {
      if (cur.is_mainline) return false
      const cached = memo.get(cur.id)
      if (cached !== undefined) return cached
      if (seen.has(cur.id)) return false // 环：不判（宁可不画，不猜）
      seen.add(cur.id)
      if (!cur.parent_id) break
      const up = byId.get(cur.parent_id)
      if (!up) break
      cur = up
    }
    for (const id of seen) memo.set(id, true)
    return true
  }
}

function variantStyleOf(variant: EdgeVariant): {
  color: string
  w: number
  dash: string
  marker: 'arm' | 'arg' | null
} {
  switch (variant) {
    case 'trunk':
      return { color: 'var(--accent)', w: 2.6, dash: '0', marker: 'arm' }
    case 'branch':
      // §九.2 只给 branch 写「灰虚」、给 terminal 写「灰虚、无箭头」⇒ 两者的差别就是箭头。
      return { color: 'var(--muted)', w: 1.6, dash: '5 4', marker: 'arg' }
    case 'branch-chain':
      return { color: 'var(--muted)', w: 1.4, dash: '5 4', marker: null }
    case 'orphan':
      // 专用样式（**不得静默变灰虚**）：warn 色 + 中等线宽，**线型仍是实线**。
      // orphan 档保持实线；它表达脱离主线或父缺失的链，
      // 与已否决的 terminal 灰虚线含义不同，不能静默合并两者。
      // 未归类关系通过专用计数与断点标记呈现，段内边仍保持可辨认的实线。
      // 这样既能保留链内连续性，也不会把未知关系冒充主线父子关系。
      return { color: 'var(--warn)', w: 2.0, dash: '0', marker: null }
    case 'bypass':
      // §十.1：**实线**、颜色随主线、**比 trunk 略细一档**（2.0 < 2.6）；**无箭头** ——
      // 「派生直通」与「作者写下的父子边（带箭头）」因此一眼可分（图例里写明这条边界）。
      return { color: 'var(--accent)', w: 2.0, dash: '0', marker: null }
    case 'merge':
      // §九.2 / R4：并入画**实线 + 箭头**（P2 生效；P1 不产出 merge 边，故今天形态不变）。
      return { color: 'var(--mint)', w: 1.8, dash: '0', marker: 'arg' }
    case 'terminal':
    default:
      return { color: 'var(--muted)', w: 1.6, dash: '5 4', marker: null }
  }
}

/** variant → 画法（颜色 / 线宽 / dash / 箭头）。渲染与守卫共用同一张表。 */
export function variantStyle(variant: EdgeVariant): {
  color: string
  w: number
  dash: string
  marker: 'arm' | 'arg' | null
} {
  return variantStyleOf(variant)
}

/**
 * 主线的**极大连通段**：在 is_mainline 节点上沿 parent→child 连边，连不上的就是新段头。
 * 返回段头与段规模（R1b / R1c 用）。
 */
function mainlineSegments(nodes: EdgeSpecNode[]): { headId: string; size: number }[] {
  const mainlineIds = new Set<string>()
  for (const n of nodes) if (n.is_mainline) mainlineIds.add(n.id)
  const childCount = new Map<string, number>()
  const heads: EdgeSpecNode[] = []
  for (const n of nodes) {
    if (!n.is_mainline) continue
    const p = n.parent_id
    const linked = !!p && mainlineIds.has(p)
    if (linked && p) childCount.set(p, (childCount.get(p) ?? 0) + 1)
    else heads.push(n)
  }
  const byId = new Map(nodes.map((n) => [n.id, n]))
  return heads.map((h) => {
    let size = 0
    let cur: EdgeSpecNode | undefined = h
    const seen = new Set<string>()
    while (cur && !seen.has(cur.id)) {
      seen.add(cur.id)
      size++
      // 段内下一跳取第一个主线子节点；该遍历仅用于计数，不改写子节点关系。
      const next = nodes.find((n) => n.is_mainline && n.parent_id === cur!.id)
      cur = next ? byId.get(next.id) : undefined
    }
    return { headId: h.id, size }
  })
}

/**
 * 沿 parent 链数「虚 → 实」相邻转折（排除 merge 边与 stub —— stub 根本不产出 spec）。
 * 同时分出可由 R3 解释的转折，避免将判据自身要求的形态当成缺陷：
 * 转折点在节点 X（即「进入 X 的边是虚、离开 X 的边是实」），若 X 的父是**终态**，
 * 那么进入 X 的边按 R3 不得为实、离开 X 的边按 R1a 必须为实 ⇒ 该转折是判据不动点。
 */
function countVirtualToSolid(
  specs: EdgeSpec[],
  childOf: Map<string, EdgeSpecNode>,
): {
  raw: number
  rawIgnoringBypass: number
  explained: number
  unexplained: number
  explainedAt: string[]
  absorbed: number
  absorbedAt: string[]
} {
  // 一个节点可能有**多条**入边（父子边 + bypass）⇒ 用多重映射，不能只留最后一条。
  const incoming = new Map<string, EdgeSpec[]>()
  for (const s of specs) {
    const arr = incoming.get(s.to)
    if (arr) arr.push(s)
    else incoming.set(s.to, [s])
  }
  const solidIn = (id: string) =>
    (incoming.get(id) ?? []).some((x) => SOLID_VARIANTS.indexOf(x.variant) >= 0)
  const bypassIn = (id: string) => (incoming.get(id) ?? []).some((x) => x.source === 'bypass')

  let raw = 0
  let rawIgnoringBypass = 0
  let explained = 0
  let absorbed = 0
  const explainedAt: string[] = []
  const absorbedAt: string[] = []
  for (const s of specs) {
    if (s.source !== 'parent') continue // 只在**数据链**上判转折（bypass/merge 是补充表达）
    if (SOLID_VARIANTS.indexOf(s.variant) < 0) continue // 只有"实"可能是转折的右端
    // 左端：进入 s.from 的**父子边**是否全为虚（v3 口径，bypass 不参与 ⇒ 得到 rawIgnoringBypass）
    const prevParent = (incoming.get(s.from) ?? []).filter((x) => x.source === 'parent')
    // 只判**相邻的两条边**：链头（没有任何入边的节点）不是"虚→实"转折（它前面本来就没有线）。
    if (prevParent.length === 0) continue
    const prevVirtual = !prevParent.some((x) => SOLID_VARIANTS.indexOf(x.variant) >= 0)
    if (!prevVirtual) continue
    rawIgnoringBypass++
    const node = childOf.get(s.from)
    const parentOfNode = node && node.parent_id ? childOf.get(node.parent_id) : undefined
    if (parentOfNode && isTerminalStatus(parentOfNode.status)) {
      explained++
      explainedAt.push(s.from)
    }
    // bypass 兜住（有实线直通进入该点）⇒ 观感上主线没断，不计入当前口径
    if (bypassIn(s.from) && solidIn(s.from)) {
      absorbed++
      absorbedAt.push(s.from)
      continue
    }
    raw++
  }
  return {
    raw,
    rawIgnoringBypass,
    explained,
    unexplained: rawIgnoringBypass - explained,
    explainedAt,
    absorbed,
    absorbedAt,
  }
}

/**
 * **主线直通（bypass）派生边**（v4 §十.1）—— 渲染层补线，**不写库**。
 *
 * 规则：把**每个 root 内**的主线节点按**列序**（depth，同 depth 按 id）排成序列，
 * 对**相邻的两点**产出一条 bypass —— **即使它们在 parent_id 链上不相邻**
 * （中间夹着 rejected / 分支节点）。**已有父子边相连的那一对不重复产线。**
 *
 * 只为已有父子边挑样式，无法补上主线被分支或终态夹断时缺少的直通关系。
 * bypass 在渲染层表达相邻主线节点间的连续性，不回写原始数据。
 * 语义边界：不声称两端有作者写下的父子关系；图上可达也不等于运行时影响。
 */
/**
 * ── P3 待验证的几何场景（本模块不扩展净空规则）──────────────────────────
 *   ① 跨带 elbow：bypass 在折行（`wrap`）模式下需要核对转弯线路径。
 *      默认关闭折行不代表跨带分支已验证，应使用覆盖该分支的输入检查。
 *   ② **orphan 段两侧各画一条**：一段脱离主线的链，其左右两个相邻主线节点会各派生一条 bypass
 *      ⇒ 结构上可能与 orphan 的 warn 实线叠加，视觉上形成重复主线。
 *      该邻接情形需要单独覆盖，属于 P3 的净空/叠加规则范围。
 *   ③ terminal 链可能斜穿直线 bypass，需要显式检查交叉与通道净空，
 *      属于 P3「净空断言」范围（§3.4 的空走廊规则）。
 */
function deriveBypass(nodes: readonly EdgeSpecNode[]): EdgeSpec[] {
  const groups = new Map<string, EdgeSpecNode[]>()
  for (const n of nodes) {
    if (!n.is_mainline) continue
    const key = n.root_id ?? ''
    const arr = groups.get(key)
    if (arr) arr.push(n)
    else groups.set(key, [n])
  }
  const out: EdgeSpec[] = []
  for (const arr of groups.values()) {
    arr.sort((a, b) => (a.depth ?? 0) - (b.depth ?? 0) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0))
    for (let i = 0; i + 1 < arr.length; i++) {
      const a = arr[i]
      const b = arr[i + 1]
      if (b.parent_id === a.id) continue // 已有父子边 ⇒ 不重复产线
      out.push({ from: a.id, to: b.id, source: 'bypass', variant: 'bypass' })
    }
  }
  return out
}

/**
 * 由**实际可见视图**（折叠 + 时间窗之后的 compact 节点）产出边的规格列表。
 *
 * ⚠️ 传入的节点上 parent_id 已经是**紧凑 id**（buildCompact 会重写父子链），
 *    因此解析父指针用的是同一个数组 —— 这与画布循环 placedById 的口径一致。
 */
export function buildEdgeSpecs(
  nodes: readonly EdgeSpecNode[],
  opts: EdgeSpecOpts = {},
): EdgeSpecs {
  const list = nodes.slice()
  const byId = new Map<string, EdgeSpecNode>(list.map((n) => [n.id, n]))
  const windowCut = new Set<string>(opts.windowCutIds ? Array.from(opts.windowCutIds) : [])
  const detached = makeDetachedLookup(byId)

  const specs: EdgeSpec[] = []
  const unknown: string[] = []
  const dangling: string[] = []
  const windowStub: string[] = []

  for (const n of list) {
    if (!n.parent_id) {
      unknown.push(n.id) // 视图内没有父（链头 / 分叉点未知）—— 边不存在，只计数
      continue
    }
    const parent = byId.get(n.parent_id)
    if (!parent) {
      if (windowCut.has(n.parent_id) || windowCut.has(n.id)) {
        // 父被时间窗滤掉 ⇒ 那是 stub（画布用 warn 短虚线标注），**不是 parent 边**。
        windowStub.push(n.id)
      } else {
        dangling.push(n.id)
        specs.push({ from: n.parent_id, to: n.id, source: 'parent', variant: 'orphan' })
      }
      continue
    }
    specs.push({
      from: n.parent_id,
      to: n.id,
      source: 'parent',
      variant: classifyParentEdge(parent, n, detached(n)),
    })
  }

  // ── 主线直通（bypass）：渲染层派生，永远产出（不是可选项）──
  const bypassSpecs = deriveBypass(list)
  for (const s of bypassSpecs) specs.push(s)

  let merge = 0
  if (opts.includeMerge) {
    for (const n of list) {
      for (const src of n.merged_from ?? []) {
        if (src === n.id) continue // 自我标记（后端 merge 会写 merged_from=[自身]）不是跨线
        if (!byId.has(src)) continue
        specs.push({ from: src, to: n.id, source: 'merge', variant: 'merge' })
        merge++
      }
    }
  }

  const counts = {
    trunk: 0, branch: 0, branchChain: 0, orphan: 0, merge: 0, terminal: 0, bypass: 0,
    total: specs.length,
  }
  for (const s of specs) {
    if (s.variant === 'trunk') counts.trunk++
    else if (s.variant === 'branch') counts.branch++
    else if (s.variant === 'branch-chain') counts.branchChain++
    else if (s.variant === 'orphan') counts.orphan++
    else if (s.variant === 'merge') counts.merge++
    else if (s.variant === 'terminal') counts.terminal++
    else if (s.variant === 'bypass') counts.bypass++
  }

  const segs = mainlineSegments(list)
  const r5 = countVirtualToSolid(specs, byId)
  const meta: EdgeSpecMeta = {
    windowDays: opts.windowDays === undefined ? null : opts.windowDays,
    foldTypes: opts.fold ? (opts.fold.types ?? []) : [],
    foldMinRun: opts.fold ? (opts.fold.minRun ?? 0) : 0,
    expandedIds: opts.expandedIds ? Array.from(opts.expandedIds).slice().sort() : [],
    includeMerge: !!opts.includeMerge,
    nodeCount: list.length,
    windowCutCount: windowCut.size,
    counts,
    breaks: { unknown, dangling, windowStub },
    mainlineSegments: segs,
    mainlineSegmentCount: segs.length,
    breakpoints: Math.max(0, segs.length - 1),
    chainHeadCount: segs.length,
    virtualToSolid: r5.raw,
    virtualToSolidUnexplained: r5.unexplained,
    virtualToSolidExplainedByR3: r5.explained,
    r3ExplainedAt: r5.explainedAt,
    virtualToSolidIgnoringBypass: r5.rawIgnoringBypass,
    bypassAbsorbed: r5.absorbedAt,
    bypassCount: bypassSpecs.length,
    bypassPairs: bypassSpecs.map((s) => ({ from: s.from, to: s.to })),
  }

  ;(specs as EdgeSpecs).meta = meta
  return specs as EdgeSpecs
}
