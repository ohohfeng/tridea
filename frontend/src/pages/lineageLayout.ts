// 谱系画布布局（T-40a 初版 / E2 排布优化）。
// 纯函数，不依赖 React / DOM，便于单元验收。
//
// ── E2 布局背景 ───────────────────────────────────────────────────────
// 按 depth 无限向右延伸时，长链宽度随节点数线性增长，容易跨越多个视口。
// 每新增一层增加 X_STEP=240px；自动串链会不断累积这部分水平空间。
// 多条互不相交的单链还会各占一个 root 分区，
// 因而需要折叠、时间窗与单节点 root 收拢来控制画布规模。
//
// 布局提供以下可选机制；关闭时回到初版几何：
//   1. **折叠流水段**（`fold`）：连续同类型、首尾单链的节点段折成 1 个折叠节点。
//      默认只折 `complete`（≥3 连）—— reject/adopt **默认不折**，决策痕迹必须看得见。
//   2. **时间窗过滤**（`windowDays`）：近 7 / 30 天 / 全部。被滤掉的**节点数与断掉的
//      边数必须显式回报**（`hidden`），窗口外的直接父节点产出虚线锚点（`stubs`）——
//      **禁止静默藏数据**。
//   3. **多 root 收拢**（`parkSingleRoots`）：只有 1 个节点的 root 不再各占 266px 横向分区，
//      改为收进一条多列收拢区，避免单节点 root 各占一个完整水平分区。
//   4. **泳道改按分支聚合分组**（`branchLabelOf`）：传 `/api/lineage/branches` 的
//      `display_label` 映射；不传则退回按 `branch_label` 分组（初版行为）。
//
//   5. **折行兜底（E2-B，`wrap`）**：把画布从「横向无限」改成「一本可翻页的版」——
//      按全局阅读序线性化后每 K 列折一条「带」，跨带父子边走**正交转弯线**（出卡 → 列间隙 →
//      带间横槽 → 目标列间隙 → 进卡），全程只走间隙、不压任何卡片。**宽度从此有硬上界**。
//      **默认关闭**（不传 `options.wrap` 即关闭，与 E2 几何逐字一致）。
//
// ── E2-B 的几何代价（原型测量与布局约束）─────────────────────────────────
// 1. **带间横槽是纯开销**：每折一带留 `WRAP_BAND_GAP`=132px 空槽（原型 11 带 = 1,452px 纯空白，
//    总面积 ×1.23）。本实现按**带内泳道打包**（见下）把带高从 1,660px 压到实测 ~472px，
//    横槽总开销随之下降，但**仍是纯空白**。
// 2. **时间连续性断了**：现状「越往右越晚」是隐式时间轴；折行后第 K 列之后回到第 1 列，
//    读一条长链变成读一页文字 —— 读到行尾要「回车」。
// 3. **所有「x 单调递增」类断言失效**：折行后 x = 带内列号，不再随阅读序单调。
//    位置序改由 `PlacedNode.seq`（全局阅读序）表达，**判据要从「x 单调」改成「阅读序单调」**。
// 4. **泳道不能再用全局 y**：12 条泳道 × 132px = 1,452px 带内高 × 每条带（原型口径）会把
//    高度炸到 34,860px。本实现改为**带内打包**（只排该带实际出现的泳道，按 laneIdx 升序压成
//    0..m−1 行），实测同数据 34,860 → 5,952px。代价：**同一个泳道在不同带里的 y 可能不同**，
//    泳道引导线不再是一条贯穿全画的直线。
// 5. **带宽改为按内容现算**：单条带的带宽 =（该带内实际出现的泳道行数 − 1）× 132 + 76 + 横槽。
//    这也是「带高逐带不同」的原因（原型用常量 stride 是因为它只有 2 条泳道）。
import type { LineageNode } from '../services/api'
import { parseUtc } from '../services/date'
// 卡 R-20261001-05 / P1：边的**规格**（两端共同决定变体）抽成纯函数模块 —— 可被 node 直跑守卫。
import { buildEdgeSpecs, variantStyle } from './lineageEdgeSpec'
import type { EdgeSpecs, EdgeVariant } from './lineageEdgeSpec'

export const NODE_W = 186
export const NODE_H = 76
export const MAIN_LANE_Y = 320
export const LANE_H = 132
const X_BASE = 40
const X_STEP = 240
const ROOT_GAP = 80 // 多 root（多棵决策树）之间的水平间隔
const MAIN_LANE_IDX = 0 // 主线泳道在 lanes 中的索引（y = MAIN_LANE_Y + (i - MAIN_LANE_IDX) * LANE_H）
/** 泳道标签相对泳道 y 的上偏：`.tnode` 的盒子比 placed 的 y 高 2px（边框/盒模型），
 *  用 -24 时标签底边与卡片上边框净空实测为 0（相贴）；-26 还原 2px 净空。 */
const LANE_TAG_OFFSET = 26

/* ── E2 参数（显式公开给调用方与验收，不使用隐藏配置）──────────────────── */
/** 折叠范围：默认只折 `complete`。reject/adopt 不折 = 决策痕迹保持可见（硬约束①）。 */
export const FOLD_TYPES_DEFAULT: readonly string[] = ['complete']
/** 折叠最小段长：3 连以下不折（折 2 连会把画布变成折叠面板，收益不抵可读性损失）。 */
export const FOLD_MIN_RUN_DEFAULT = 3
/** 时间窗默认值（天）。默认 30 天 = 大概率不过滤任何东西，只做兜底（硬约束②）。 */
export const WINDOW_DAYS_DEFAULT = 30
/** 下拉可选项（null = 全部）。 */
export const WINDOW_OPTIONS: { value: number | null; label: string }[] = [
  { value: 7, label: '近 7 天' },
  { value: 30, label: '近 30 天' },
  { value: null, label: '全部' },
]
/** 单节点 root 收拢区的列数：每行最多 4 个，剩余节点继续换行。 */
export const SINGLE_ROOT_COLS = 4
/**
 * 收拢区的行距 = 泳道间距 `LANE_H`。
 *
 * ⚠️ **不能用 `NODE_H + 10`（实测踩过）**：生产卡片的实际高度是**内容自适应**的
 * （`.tnode` 只定宽 186px，标题最多 30 字 → 1~3 行），实测 76 / 90 / 92 / 106 / 108 px，
 * 不是布局常量 `NODE_H = 76`。用 86px 行距时收拢区出现 **10 对卡片重叠**（Playwright 实测）。
 * 复用 `LANE_H = 132` 的意义是：收拢区与既有泳道行**遵守同一个上界**，不引入新的风险面
 * （泳道行本来就在 132px 间距下跑，最大实测 108px 留 24px 净空）。
 */
const SINGLE_ROOT_ROW_H = LANE_H
const SINGLE_ROOT_GAP = 56 // 收拢区与主分区之间的纵向留白
/** 折行兜底的**告警**阈值（列）：单树折后仍超过它 → 该树宽度没有硬上界，`stats.wrapCandidates` 显式报警（不静默）。 */
export const WRAP_DEPTH_COLS = 24
/**
 * 折行兜底的宽度硬上界（px），用于验收判据①的机械比较。
 *
 * ⚠️ 它**不是** `wrapWidthBound(K)` 直接等于的值：那是由 K 反解出来的上界，
 * 本实现默认 K=7 得 1,746 ≤ 1,920 才满足判据。两条都要在：`wrapWidthBound` 是"现算的实际上界"，
 * 本常量是"必须满足的天花板"。`wrapMeta` 同时回报两者，页面上也不做静默比较。
 */
export const WRAP_MAX_WIDTH = 1920
/**
 * 默认每带列数 K。
 *
 * ⚠️ **不是 8**：卡面写「K=8 → 宽度上界 1920px」，但原型自己的公式是
 *   `X_BASE + (K−1)×X_STEP + NODE_W + 右键留白` = 40 + 7×240 + 186 + 80 = **1,986px > 1920**，
 * 与原型 README §1 的实测「B K=8 直行 **1,986** × 3,708」逐位一致 —— 卡面的 1920 是拿 K 当列数的
 * 笔误级误差。由上界反解：40 + (K−1)×240 + 186 + 80 ≤ 1920 ⇒ K ≤ 7 ⇒ **K = 7（1,746px）**。
 * 这条不靠信任、靠 `wrapWidthBound(k)` 现算（`computeLayout` 每次都写进 `wrapMeta.widthBound`）。
 */
export const WRAP_BAND_COLS_DEFAULT = 7
/** 带间横槽高度（纯开销，见文件头代价 1）。 */
export const WRAP_BAND_GAP = 132
/**
 * 第一条带的顶部 y。
 * 取 `MAIN_LANE_Y − LANE_TAG_OFFSET`（= 294）而不是 0：泳道标签画在泳道行 y 之上 26px，
 * 若第一条带从 0 起，标签会被画到 y<0 被画布视口裁掉（E2 修过的同类缺陷）。
 * 未开折行时 MAIN_LANE_Y 仍是 320，两套几何各自自洽。
 */
const WRAP_BAND_TOP = MAIN_LANE_Y - LANE_TAG_OFFSET
/** 列间隙 = `X_STEP − NODE_W`；折行转弯线只在它的一半处走竖段。 */
const WRAP_GAP_MID = (X_STEP - NODE_W) / 2

/** 折行画布的宽度上界（由 K 反解，**唯一权威**；卡面/文档里的 1920 都要拿它对）。 */
export function wrapWidthBound(k: number): number {
  return X_BASE + (Math.max(2, Math.floor(k)) - 1) * X_STEP + NODE_W + 80
}
const CONTENT_PAD_Y = 20

export interface PlacedNode {
  id: string
  x: number
  y: number
  laneIdx: number
  /** 紧凑深度（折叠后）：折叠段算 1 步。普通节点 = 原 depth 沿链压缩后的值。 */
  depth: number
  /** 折叠节点的段信息；普通节点为 null。 */
  fold: FoldInfo | null
  /** 该节点落在「单节点 root 收拢区」里（y 不再由泳道决定）。 */
  parked: boolean
  /**
   * 该节点的直接父**不在当前视图内**（`null` = 父正常）。画布上用虚线锚点标注，
   * 不静默断链。取值即断链原因（见 `Stub.kind`）。
   */
  cutFrom: Stub['kind'] | null
  /** 折行模式下的带号（0 起）；未开折行 = null。 */
  band: number | null
  /** 折行模式下的带内列号（0..K−1）；未开折行 = null。**x 的单调性已被它取代**。 */
  col: number | null
  /**
   * 全局**阅读序**（root 分区序 → depth → created_at → id 的线性化序号）；未开折行 = null。
   * 「x 单调递增」类断言在折行后失效，判据改用它：**阅读序单调**。
   */
  seq: number | null
}

export interface FoldInfo {
  /** 折叠节点 id（= `fold:<段首节点 id>`），展开时用同一个 id 作为 key。 */
  id: string
  /** 被折叠的成员 id，按链序（段首 → 段尾）。展开后就是这些节点。 */
  memberIds: string[]
  count: number
  nodeType: string
  /** 段内主导 status（成员 status 不一致时取出现最多的那个）。 */
  status: string
  /** 段内 status 是否唯一（false → 卡片标注「以 X 为主」）。 */
  statusUniform: boolean
  isMainline: boolean
  branchLabel: string
  headId: string
  tailId: string
  parentId: string | null
  startedAt: string | null
  endedAt: string | null
}

export interface LaneTag {
  label: string
  y: number
  laneIdx: number
  /** mainline = 主线；branch = 分支聚合泳道；fallback = 未纳入任何分支的散节点。 */
  kind: 'mainline' | 'branch' | 'fallback'
  /** 该泳道上的节点数（含折叠节点，按其段首归属）。 */
  count: number
}

export interface Edge {
  d: string
  color: string
  w: number
  dash: string
  /** 箭头 marker：'arm'=accent 箭头（主线延续）、'arg'=mint 箭头（回归/复活连线）、null=无箭头 */
  marker: 'arm' | 'arg' | null
  /** 起点卡片 id（紧凑 id，折叠段用 `fold:<段首>`）—— 跨带高亮按它把链串起来。 */
  from: string
  /** 终点卡片 id。 */
  to: string
  /** 跨带转弯线（折行模式且两端不同带）。同带内 / 未开折行 = false。 */
  wrap: boolean
  /** 本条边的**变体**（来自 lineageEdgeSpec；渲染的虚实/颜色/箭头都由它映射）。 */
  variant: EdgeVariant
}

/** 时间窗外（或本次视图外）直接父节点的虚线锚点（画在子节点左侧）。 */
export interface Stub {
  /** 子节点 id（窗口内）。 */
  nodeId: string
  x: number
  y: number
  /**
   * 断链原因：
   *   window       = 父被**时间窗**滤掉（切换窗口就能找回来）
   *   outside-tree = 父不在本次树响应里（项目过滤把父切在视图外 / 悬空 parent_id）
   * 两者都要显式标注 —— **禁止静默藏数据**。
   */
  kind: 'window' | 'outside-tree'
}

export interface HiddenInfo {
  /** 被时间窗滤掉的节点数。 */
  nodes: number
  /** 因父被滤掉而断掉的父子边数（**不是**内部边：内部边随节点一起没了）。 */
  cutEdges: number
  /** 被滤掉的节点 id（供调用方做「显示全部」提示 / 调试）。 */
  nodeIds: string[]
}

/** E2-B 折行的运行态（可机械核对：`widthBound >=` 实际宽度才叫「有硬上界」）。 */
export interface WrapMeta {
  /** 本次是否启用折行。 */
  enabled: boolean
  /** 每带列数 K（未启用 = 0）。 */
  k: number
  /** 带总数（未启用 = 0）。 */
  bandCount: number
  /** 本次折行画布的**宽度上界**（= `wrapWidthBound(k)`，未启用 = null）。 */
  widthBound: number | null
  /** 实际宽度 ≤ 上界？**未启用恒 true**（不为没开的功能报红）。 */
  widthBoundRespected: boolean
  /** 上界是否也满足卡面口径 `WRAP_MAX_WIDTH`（1920）？未启用 = null（不适用）。 */
  withinSpecWidth: boolean | null
  /** 跨带转弯线条数。 */
  wrapEdges: number
  /** 全局阅读序的节点数（= 主分支卡片数；收拢区不参与折行）。 */
  seqCount: number
  /** 被折行影响的树（depth > K 的 root）；**这些树才需要转弯线**。 */
  wrappedRoots: { rootId: string; depth: number }[]
}

export interface LayoutStats {
  /** 画布上实际渲染的卡片数（折叠节点算 1 张）。 */
  placedCount: number
  /** 时间窗内、折叠前的真实节点数。 */
  rawInWindow: number
  /** 全量节点数（未过滤）。 */
  rawTotal: number
  /** 当前生成的折叠卡片数（= 未展开的段数）。全部展开时为 0。 */
  foldCount: number
  /** 候选折叠段总数（**不随展开状态变化**）——「全部展开/全部收起」的按钮与文案必须按它判，
   *  按 `foldCount` 判会在全部展开后让按钮消失（实测：点了「全部展开」就再也收不回来）。 */
  foldCandidateCount: number
  /** 当前处于展开态的段数。 */
  expandedFoldCount: number
  /** Σ(折叠段 count) —— 被折叠吸收的原始节点数。 */
  foldedNodes: number
  /** 画布上画的**全部**连线数（父子边 + 主线直通派生边 + 回归/复活跨线）。 */
  edgeCount: number
  /** 画布上画的父子边数。 */
  parentEdgesDrawn: number
  /** 画布上画的**主线直通（bypass）派生边**数（v4 §十.1）。 */
  bypassEdgeCount: number
  /** 画布上画的回归/复活跨线数（`merged_from` 反推）。 */
  mergeEdgeCount: number
  /** 段内边 = Σ(count − 1)：折叠吸收掉的父子边。 */
  innerEdges: number
  /** 两端都在时间窗内的原子父子边数。 */
  parentEdgesInside: number
  /** 时间窗相关的父子边总数 = parentEdgesInside + cutEdges。 */
  rawEdgeTotal: number
  /** 泳道条数（含主线标签）。 */
  laneCount: number
  /** 分支泳道条数（不含主线）—— 应等于 `/api/lineage/branches` 的 branches 长度。 */
  branchLaneCount: number
  rootCount: number
  /** 单节点 root 数（被收拢区的规模）。 */
  singleRootCount: number
  /** 收拢区省下的水平像素。 */
  parkedSavingPx: number
  /** 折后仍超过 `WRAP_DEPTH_COLS` 列的树（折行兜底的**候选**：告知「不折行的话这棵树有多宽」）。 */
  wrapCandidates: { rootId: string; depth: number }[]
  /**
   * E2-B 折行的运行态元信息。
   * `enabled=false` 时 `bands=0`、`widthBound=null`、`widthBoundRespected=true`（未启用即无上界可言，
   * 不产生告警）；启用后 `widthBoundRespected=false` 意味着**判据①被打破**，摘要必须报警。
   */
  wrapMeta: WrapMeta
  /** 被时间窗滤掉的节点数（与 `hidden.nodes` 同值，便于一次性读取）。 */
  hiddenNodes: number
  /** 因父被滤掉而断掉的边数。 */
  cutEdges: number
  /** 因父根本不在本次树响应里而断掉的边数（项目过滤 / 悬空 parent_id）。 */
  danglingParentEdges: number
  /** 时间窗下界（ISO）；`null` = 没开窗。 */
  cutoffIso: string | null
}

export interface Layout {
  placed: PlacedNode[]
  lanes: LaneTag[]
  edges: Edge[]
  width: number
  /** 内容高度（bbox + 上下留白）。初版只暴露 width，E2 起高度也参与验收。 */
  height: number
  /**
   * 内容包围盒（含泳道标签，不含画布留白）。给「渲染结果 == 布局声明」这类
   * DOM 对账用：页面上量 `.world > *` 的 offset 盒应当落在这个框里。
   */
  bbox: { minX: number; minY: number; maxX: number; maxY: number }
  folds: FoldInfo[]
  /**
   * 当前**处于展开态**的折叠段（引擎不会给它们生成折叠节点，所以画布上没有可点的
   * 折叠卡片）。必须回传，否则「点了展开就再也收不回去」——调用方要据此在段的左端
   * 画一个就地「收起」抓手。实测：只靠折叠卡片做开关时，展开后卡片消失 → 死路。
   */
  expandedFolds: FoldInfo[]
  /** 被折叠的成员 id → 折叠节点 id（「从卡跳画布并定位」要据此自动展开所在段）。 */
  memberToFold: Record<string, string>
  stubs: Stub[]
  hidden: HiddenInfo
  /**
   * 折行模式下每条带的几何（未开折行 = 空数组）。页面据此画带分隔线与带号。
   * `height` 逐带不同（带内泳道数不同，见文件头代价 4/5）。
   */
  bands: BandInfo[]
  stats: LayoutStats
  /**
   * 本次布局**实际生效**的边规格列表（含 meta：时间窗天数 / 折叠档 / expandedIds）。
   * 用途：① 渲染的虚实由它决定（不再是「只看子节点」的 edgeStyleOf）；② 复核与守卫
   * 要对着**同一份参数**判「相邻」，否则 R1/R5 没有确定含义（设计 §九.3-3）。
   */
  edgeSpecs: EdgeSpecs
}

/** 单条「带」（折行模式）的几何。 */
export interface BandInfo {
  /** 带号（0 起）。 */
  band: number
  /** 带内容顶边（第一行卡片的 y）。 */
  top: number
  /** 带内容高（行数−1）×LANE_H + NODE_H，**不含**下方横槽。 */
  contentHeight: number
  /** 本带实际出现的泳道行数。 */
  rows: number
  /** 本带出现的泳道（按 laneIdx 升序，与带内行序一致）。 */
  laneIdxs: number[]
}

export interface LayoutOptions {
  /** 分支泳道映射：节点 id → `display_label`（来自 `/api/lineage/branches`）。 */
  branchLabelOf?: Map<string, string> | Record<string, string> | null
  /** 分支泳道的稳定顺序（`display_label` 数组，按 `/api/lineage/branches` 的返回序）。 */
  branchOrder?: string[] | null
  /**
   * 折叠配置；传 `null` 关闭折叠（回到初版几何）。
   *
   * ⚠️ **API 陷阱（Reviewer 实测，会静默退化）**：传 `false` **不等于**关闭折叠 ——
   * 判据是 `options.fold === null ? null : { types: options.fold?.types ?? DEFAULT … }`，
   * 所以 `false` 会走进"默认折叠"分支（`false?.types` = undefined ⇒ 用 DEFAULT）。
   * **真要关折叠**只有两种写法：传 `null`，或传空配置 `{ types: [], minRun: 0 }`。
   * （复算/守卫里若写成 `fold: false`，会得到一张与预期不同的画布而**没有任何报错**。）
   */
  fold?: { types?: string[]; minRun?: number } | null
  /** 已展开的折叠段 id（= `FoldInfo.id`）。默认空 = 全部折叠。 */
  expanded?: Set<string> | string[] | null
  /** 时间窗天数；`null` = 全部。默认 `WINDOW_DAYS_DEFAULT`。 */
  windowDays?: number | null
  /** 时间窗基准时刻（ISO）。不传则取**全量节点里最新的 created_at**（见 §时间窗语义）。 */
  windowAnchor?: string | null
  /** 是否把单节点 root 收进收拢区。默认 true。 */
  parkSingleRoots?: boolean
  /**
   * E2-B **折行兜底**（宽度硬上界）。**默认关闭** ——
   * 不传 / 传 `null` / `undefined` = 关闭，几何与 E2 逐字一致；传对象 = 启用。
   *
   * - `k`：每带列数，默认 `WRAP_BAND_COLS_DEFAULT = 7`（→ `wrapWidthBound` = 1,746 ≤ 1,920）。
   *   注意 K=8 会得到 1,986px，**超出**判据①的上界（见常量注释）。
   * - `serpentine`：偶数带反向（`→←`），省一次「回车」的横向跳；默认 false（直行）。
   */
  wrap?: { k?: number; serpentine?: boolean } | null
}

/* ══════════════════════════════════════════════════════════════════════════
 * 小工具
 * ══════════════════════════════════════════════════════════════════════════ */

/** 分支组偏移：第 0 组在上、第 1 组在下、第 2 组在上……主线夹在中间。 */
function branchOffset(g: number): number {
  const k = Math.floor(g / 2) + 1
  return g % 2 === 0 ? -k : k
}

const laneY = (laneIdx: number) => MAIN_LANE_Y + (laneIdx - MAIN_LANE_IDX) * LANE_H

/** 取节点时间；解析不出来返回 null（**不**因解析失败丢节点）。 */
function timeOf(n: LineageNode): Date | null {
  if (!n.created_at) return null
  const d = parseUtc(n.created_at)
  return isNaN(d.getTime()) ? null : d
}

function lookupLabel(
  map: LayoutOptions['branchLabelOf'],
  id: string,
): string | undefined {
  if (!map) return undefined
  if (map instanceof Map) return map.get(id)
  return (map as Record<string, string>)[id]
}

/* ══════════════════════════════════════════════════════════════════════════
 * 1) 时间窗过滤
 * ══════════════════════════════════════════════════════════════════════════
 * §时间窗语义：基准取「全量节点里最新的 created_at」，不是系统时钟。
 * 理由：画布是只读历史视图；若按系统时钟，团队三周没动就会得到一张**空画布**，
 * 而「近 30 天」的意图是「看最近的活动」。基准随数据移动，永远不会静默空屏。
 * 需要按真实时钟过滤的调用方显式传 `windowAnchor`。
 * 边界：`created_at` 缺失/解析失败 → **保留**（不因数据脏而丢节点）。
 */
function applyWindow(nodes: LineageNode[], opt: LayoutOptions) {
  const days = opt.windowDays === undefined ? WINDOW_DAYS_DEFAULT : opt.windowDays
  const total = nodes.length
  if (!days || days <= 0) {
    return {
      kept: nodes,
      keptIds: new Set(nodes.map((n) => n.id)),
      hidden: { nodes: 0, cutEdges: 0, nodeIds: [] as string[] },
      cutoff: null as Date | null,
    }
  }

  let anchorMs: number | null = null
  if (opt.windowAnchor) {
    const d = parseUtc(opt.windowAnchor)
    if (!isNaN(d.getTime())) anchorMs = d.getTime()
  }
  if (anchorMs === null) {
    for (const n of nodes) {
      const t = timeOf(n)
      if (t && (anchorMs === null || t.getTime() > anchorMs)) anchorMs = t.getTime()
    }
  }
  if (anchorMs === null) {
    // 全库都没有可用时间 → 不能凭一个不存在的基准把数据全滤掉
    return {
      kept: nodes,
      keptIds: new Set(nodes.map((n) => n.id)),
      hidden: { nodes: 0, cutEdges: 0, nodeIds: [] as string[] },
      cutoff: null as Date | null,
    }
  }

  const cutoffMs = anchorMs - (days - 1) * 86400000
  const cutoff = new Date(cutoffMs)
  const kept: LineageNode[] = []
  const hiddenIds: string[] = []
  for (const n of nodes) {
    const t = timeOf(n)
    if (!t || t.getTime() >= cutoffMs) kept.push(n)
    else hiddenIds.push(n.id)
  }
  const hiddenSet = new Set(hiddenIds)
  const keptIds = new Set(kept.map((n) => n.id))
  // 断链 = 子留、父被滤掉（父和子都被滤掉的不算「断」，它是整段一起走了）
  let cutEdges = 0
  for (const n of kept) {
    if (n.parent_id && hiddenSet.has(n.parent_id)) cutEdges++
  }
  return {
    kept,
    keptIds,
    hidden: { nodes: total - kept.length, cutEdges, nodeIds: hiddenIds },
    cutoff,
  }
}

/* ══════════════════════════════════════════════════════════════════════════
 * 2) 折叠流水段
 * ══════════════════════════════════════════════════════════════════════════
 * 折叠单元 = 「连续同 node_type、且中间每个节点都只有 1 个子节点」的极大段。
 * 只在**时间窗内**的节点上找段 —— 顺序不能反：先折后滤会让 `×N` 的 N 把窗口外
 * 的卡也算进去，卡片上的「×23」与实际展开的 9 张对不上（假数字比没数字更坏）。
 * 另外：父被窗口滤掉的节点在 `children` 表里自然成「段首」，所以**折叠段永不跨断点**。
 */
interface Compacted {
  nodes: LineageNode[]
  /** 折叠段（compact id → 段信息）。 */
  foldByCompactId: Map<string, FoldInfo>
  /** 原始节点 id → compact id。 */
  compactIdOf: Map<string, string>
  folds: FoldInfo[]
  /** 全部候选折叠段（含当前展开的），用于回传「展开态段」给调用方做收起抓手。 */
  allFolds: FoldInfo[]
  memberToFold: Record<string, string>
  foldedNodes: number
}

function buildCompact(
  nodes: LineageNode[],
  expandedIds: Set<string>,
  foldCfg: { types: string[]; minRun: number } | null,
): Compacted {
  if (!foldCfg) {
    // 不折叠也要走同一套「重写父子链 + 归一化列号」——否则「展开全部段」与「关闭折叠」
    // 会得到两张不同的画布（实测：近 7 天窗口下前者 6,196px、后者 16,756px）。
    const identity = new Map(nodes.map((n) => [n.id, n.id]))
    const clones = nodes.map((n) => {
      const c = { ...n }
      rewriteParent(c, identity) // 恒等（本批内父指针不变），只为两条路径共用同一段代码
      return c
    })
    normalizeDepth(clones)
    return {
      nodes: clones,
      foldByCompactId: new Map(),
      compactIdOf: identity,
      folds: [],
      allFolds: [],
      memberToFold: {},
      foldedNodes: 0,
    }
  }
  const types = new Set(foldCfg.types)
  const byId = new Map(nodes.map((n) => [n.id, n]))
  const children = new Map<string, string[]>()
  for (const n of nodes) {
    if (!n.parent_id) continue
    const arr = children.get(n.parent_id)
    if (arr) arr.push(n.id)
    else children.set(n.parent_id, [n.id])
  }

  // union-find：把「同类型 + 单链」的相邻节点并成一段
  const parent = new Map<string, string>(nodes.map((n) => [n.id, n.id]))
  const find = (x: string): string => {
    let r = x
    while (parent.get(r) !== r) r = parent.get(r)!
    while (parent.get(x) !== r) {
      const nx = parent.get(x)!
      parent.set(x, r)
      x = nx
    }
    return r
  }
  const union = (a: string, b: string) => {
    const ra = find(a)
    const rb = find(b)
    if (ra !== rb) parent.set(ra, rb)
  }

  for (const n of nodes) {
    if (!types.has(n.node_type)) continue
    const cs = children.get(n.id) ?? []
    if (cs.length !== 1) continue // 「首尾单链」：本节点必须恰好 1 个后继
    const c = byId.get(cs[0])
    if (!c || !types.has(c.node_type) || c.node_type !== n.node_type) continue
    union(n.id, c.id)
  }

  const groups = new Map<string, LineageNode[]>()
  for (const n of nodes) {
    if (!types.has(n.node_type)) continue
    const r = find(n.id)
    const arr = groups.get(r)
    if (arr) arr.push(n)
    else groups.set(r, [n])
  }

  const foldCandidates: FoldInfo[] = []
  for (const members of groups.values()) {
    if (members.length < foldCfg.minRun) continue
    // 组内必须是**纯链**（每个成员至多 1 个子节点也在组内）——有分叉就不折，
    // 否则折叠会遮住真实分支；是否纯链必须按当前节点结构判断。
    const idset = new Set(members.map((m) => m.id))
    let pure = true
    for (const m of members) {
      if ((children.get(m.id) ?? []).filter((c) => idset.has(c)).length > 1) {
        pure = false
        break
      }
    }
    if (!pure) continue
    const sorted = members.slice().sort((a, b) => a.depth - b.depth)
    const head = sorted[0]
    const tail = sorted[sorted.length - 1]
    const counts = new Map<string, number>()
    for (const m of sorted) counts.set(m.status, (counts.get(m.status) ?? 0) + 1)
    let dom: string = head.status
    let best = -1
    for (const [s, c] of counts) {
      if (c > best) {
        best = c
        dom = s
      }
    }
    foldCandidates.push({
      id: `fold:${head.id}`,
      memberIds: sorted.map((m) => m.id),
      count: sorted.length,
      nodeType: head.node_type,
      status: dom,
      statusUniform: counts.size === 1,
      isMainline: head.is_mainline,
      branchLabel: head.branch_label ?? '',
      headId: head.id,
      tailId: tail.id,
      parentId: head.parent_id,
      startedAt: head.created_at,
      endedAt: tail.created_at,
    })
  }

  const activeFolds = foldCandidates.filter((f) => !expandedIds.has(f.id))
  const memberToFold: Record<string, string> = {}
  const foldByCompactId = new Map<string, FoldInfo>()
  const compactNodes: LineageNode[] = []

  for (const f of activeFolds) {
    // 折叠节点沿用**段首**的其余字段（status/branch_label/is_mainline 都用段首，
    // 这样泳道归属、主线配色、边样式与折叠前段首那一步完全一致）。
    const head = byId.get(f.headId)!
    compactNodes.push({
      ...head,
      id: f.id,
      parent_id: f.parentId,
      depth: head.depth,
    })
    foldByCompactId.set(f.id, f)
    for (const mid of f.memberIds) memberToFold[mid] = f.id
  }
  for (const n of nodes) {
    if (memberToFold[n.id]) continue // 已被折叠段吸收
    // ⚠️ **必须克隆**：下面的「重写父子链 / 重算紧凑 depth」会就地写这些字段。
    // 直接 push 原对象会把紧凑 depth 与紧凑 parent_id 写回**调用方的 nodes 数组**
    // （React state！），表现为：第二次调用拿到的 depth 已经是折叠后的值 → 边凭空消失、
    // 出现假的「父不在视图内」锚点。实测由 `docs/prototype/lineage-layout/` 的
    // E2 验收探针抓到（同一份数据连跑 7 个场景后第 6/7 个场景开始报重叠与丢边）。
    compactNodes.push({ ...n })
  }

  // 重写父子链：指向被折叠成员的一律改指折叠节点
  const compactIdOf = new Map<string, string>()
  for (const n of nodes) compactIdOf.set(n.id, memberToFold[n.id] ?? n.id)
  for (const c of compactNodes) rewriteParent(c, compactIdOf)
  normalizeDepth(compactNodes)

  return {
    nodes: compactNodes,
    foldByCompactId,
    compactIdOf,
    folds: activeFolds,
    allFolds: foldCandidates,
    memberToFold,
    foldedNodes: activeFolds.reduce((s, f) => s + f.count, 0),
  }
}

/** 把父指针改指紧凑节点（折叠段成员 → 折叠节点）；自环清理成根。 */
function rewriteParent(n: LineageNode, compactIdOf: Map<string, string>) {
  const p = n.parent_id
  n.parent_id = p ? compactIdOf.get(p) ?? p : null
  if (n.parent_id === n.id) n.parent_id = null
}

/**
 * 归一化列号：把 depth 重算成「沿链
 * 从 0 起的列号」。
 *
 * 为什么**每条路径都要跑**（不只是折叠时）：
 *   1. 折叠后段占 1 列，后续节点必须整体左移，否则宽度一点没省（这是折叠能压宽度的前提）；
 *   2. 时间窗会截断链首（留下的一截起始 depth 可能是 20），不归一化就会在画布左侧留下
 *      一大片**永远走不到的空白**；
 *   3. 更重要的是**两条路径必须一致**：只归一化折叠路径的话，「展开全部段」与「关闭折叠」
 *      会得到两张不同的画布（实测：近 7 天窗口下前者 6,196px / 后者 16,756px，差 10,560px）。
 *
 * 语义代价：x 表示列号而非绝对步号；当 depth 与链位置逐位一致时，
 * 全量视图下归一化是恒等变换。存在 depth 缺口或启用时间窗后，
 * 画布按列阅读；需要绝对步号时查看节点详情。
 */
function normalizeDepth(compactNodes: LineageNode[]) {
  const byId = new Map(compactNodes.map((n) => [n.id, n]))
  const children = new Map<string, string[]>()
  for (const n of compactNodes) {
    if (!n.parent_id) continue
    const arr = children.get(n.parent_id)
    if (arr) arr.push(n.id)
    else children.set(n.parent_id, [n.id])
  }
  const seen = new Set<string>()
  // 「根」= 没有父，或父不在本批（被折叠/被窗口滤掉）
  const roots = compactNodes.filter((n) => !n.parent_id || !byId.has(n.parent_id))
  for (const r of roots) {
    const stack: { id: string; d: number }[] = [{ id: r.id, d: 0 }]
    while (stack.length) {
      const { id, d } = stack.pop()!
      const n = byId.get(id)
      if (!n || seen.has(id)) continue
      seen.add(id)
      n.depth = d
      for (const ch of children.get(id) ?? []) stack.push({ id: ch, d: d + 1 })
    }
  }
  for (const n of compactNodes) if (!seen.has(n.id)) n.depth = 0
}

/* ══════════════════════════════════════════════════════════════════════════
 * 主入口
 * ══════════════════════════════════════════════════════════════════════════ */
export function computeLayout(nodes: LineageNode[], options: LayoutOptions = {}): Layout {
  const foldCfg =
    options.fold === null
      ? null
      : {
          types: options.fold?.types ?? [...FOLD_TYPES_DEFAULT],
          minRun: options.fold?.minRun ?? FOLD_MIN_RUN_DEFAULT,
        }
  const expandedIds = new Set<string>(
    options.expanded ? (options.expanded instanceof Set ? [...options.expanded] : options.expanded) : [],
  )
  const parkSingleRoots = options.parkSingleRoots ?? true

  // ── 1) 时间窗 ──
  const win = applyWindow(nodes, options)
  const keptNodes = win.kept
  /** 本次树响应里出现过的原始节点 id（用来区分「窗口滤掉」与「本来就不在视图里」）。 */
  const rawIdSet = new Set(nodes.map((n) => n.id))
  // ── 2) 折叠 + 列号归一化（两条路径都跑，见 normalizeDepth 注释）──
  const c = buildCompact(keptNodes, expandedIds, foldCfg)
  const compactNodes = c.nodes
  /**
   * 紧凑节点 id 集合。断链判定**必须**用这个而不是 `compactIdOf` 的键集：
   * `n.parent_id` 在 `buildCompact` 里已经被改写成**紧凑 id**，而被折叠成员的父亲会被
   * 改写成 `fold:<段首 id>` —— 那是 `compactIdOf` 的**值**、不是**键**，用 `has()` 查必然
   * 落空，于是「父落在折叠段里」的正常节点会被误判成「父不在视图内」。
   * 实测症状：默认视图（无时间窗）下凭空冒出 2 个 `outside-tree` 虚线锚点，摘要里报
   * 「2 条边是父不在当前项目视图内」——**假的断链告警**，比不报更坏。
   */
  const compactIdSet = new Set(compactNodes.map((n) => n.id))

  // ── 3) 泳道分配（E2：优先按 /api/lineage/branches 的 display_label 分组）──
  // 兜底链：branches 映射命中 → 用 display_label；未命中且 branch_label 非空 → 用它；
  // 都没有 → 归入 `''` 兜底组（初版行为）。主线节点恒为 laneIdx 0。
  const groupKeyOf = (n: LineageNode): string => {
    if (n.is_mainline) return ''
    const fromApi = lookupLabel(options.branchLabelOf, n.id)
    if (fromApi) return fromApi
    return n.branch_label ?? ''
  }
  const groupOrder: string[] = []
  const groupSeen = new Set<string>()
  // 3a) 先按调用方给的稳定顺序（branches 返回序）占位，保证换时间窗时泳道不抖动
  for (const lab of options.branchOrder ?? []) {
    if (lab && !groupSeen.has(lab)) {
      groupSeen.add(lab)
      groupOrder.push(lab)
    }
  }
  // 3b) 再补实际出现但不在 order 里的组（按首次出现）
  for (const n of compactNodes) {
    if (n.is_mainline) continue
    const key = groupKeyOf(n)
    if (!key) continue
    if (!groupSeen.has(key)) {
      groupSeen.add(key)
      groupOrder.push(key)
    }
  }
  const hasFallbackGroup = compactNodes.some((n) => !n.is_mainline && !groupKeyOf(n))
  const allGroups = hasFallbackGroup ? [...groupOrder, ''] : groupOrder
  const groupLaneIdx = new Map<string, number>()
  allGroups.forEach((key, g) => groupLaneIdx.set(key, MAIN_LANE_IDX + branchOffset(g)))

  const laneIdxOf = (n: LineageNode): number =>
    n.is_mainline ? MAIN_LANE_IDX : groupLaneIdx.get(groupKeyOf(n)) ?? MAIN_LANE_IDX


  // ── 4) root 分区 + 单节点 root 收拢 ──
  // ⚠️ 顺序约束：`parkSingleRootOf` 必须先于 §3.5 被用到 —— 函数声明提升让它两处都可用，
  //    但**语义**上「谁的节点进收拢区」只在 §4 决定一次，折行打包（§3.5）只是读取。
  const rootOf = (n: LineageNode) => n.root_id ?? n.id
  const rootOrder: string[] = []
  const rootMaxDepth = new Map<string, number>()
  const rootRawCount = new Map<string, number>() // **折叠前、窗口内**的真实节点数
  for (const n of compactNodes) {
    const r = rootOf(n)
    if (!rootMaxDepth.has(r)) {
      rootOrder.push(r)
      rootMaxDepth.set(r, n.depth)
      rootRawCount.set(r, 0)
    }
    rootMaxDepth.set(r, Math.max(rootMaxDepth.get(r)!, n.depth))
  }
  for (const n of keptNodes) {
    const r = rootOf(n)
    rootRawCount.set(r, (rootRawCount.get(r) ?? 0) + 1)
  }

  // 「单节点 root」= 窗口内真实节点数 == 1（不是"折叠后剩 1 个"——折出来的一步
  // 仍属于一条长链，收进收拢区会让它的归属消失）。
  const isSingleRoot = (r: string) => (rootRawCount.get(r) ?? 0) === 1
  const bigRoots = rootOrder.filter((r) => !(parkSingleRoots && isSingleRoot(r)))
  const singleRoots = parkSingleRoots ? rootOrder.filter(isSingleRoot) : []
  /** 该节点是否进收拢区（**单一语义来源**：§3.5 的折行打包与 §5 的落点都读这里）。 */
  const parkSingleRootOf = (n: LineageNode) => parkSingleRoots && isSingleRoot(rootOf(n))

  /* ══════════════════════════════════════════════════════════════════════════
   * 3.5) E2-B 折行打包计划（**默认关闭**：`options.wrap` 未传 ⇒ plan=null，几何与 E2 逐字一致）
   * ══════════════════════════════════════════════════════════════════════════
   * 阅读序 = root 分区序 → depth → created_at → id。
   * ⚠️ 末尾必须带 **id 兜底**：`Array.prototype.sort` 在 V8 上虽稳定，但 created_at 相同的节点
   * 之间若只按 depth 比，顺序会随输入数组顺序漂移 —— 而输入顺序是「后端返回序」，
   * 换一次请求就可能变 → 同一份数据两个画布。加 id 让阅读序**全序且与环境无关**。
   */
  const wrapCfg = options.wrap ?? null
  const wrapK = wrapCfg ? Math.max(2, Math.floor(wrapCfg.k ?? WRAP_BAND_COLS_DEFAULT)) : 0
  const wrapSerpentine = !!wrapCfg?.serpentine

  /** 主分支紧密节点（不含收拢区）；折行只作用在它上面。 */
  const wrapPlan = (() => {
    if (!wrapCfg) return null
    const rootIndexOf = new Map<string, number>()
    // root 分区序沿用「compactNodes 首次出现序」（与 §4 的 rootOrder 同源，但这里先算好给阅读序用）
    for (const n of compactNodes) {
      const r = n.root_id ?? n.id
      if (!rootIndexOf.has(r)) rootIndexOf.set(r, rootIndexOf.size)
    }
    const main = compactNodes.filter((n) => !parkSingleRootOf(n))
    const sorted = main.slice().sort((a, b) => {
      const ra = rootIndexOf.get(a.root_id ?? a.id)!
      const rb = rootIndexOf.get(b.root_id ?? b.id)!
      if (ra !== rb) return ra - rb
      if (a.depth !== b.depth) return a.depth - b.depth
      const ta = a.created_at ?? ''
      const tb = b.created_at ?? ''
      if (ta !== tb) return ta < tb ? -1 : 1
      return a.id < b.id ? -1 : a.id > b.id ? 1 : 0
    })
    const seqOf = new Map<string, number>()
    sorted.forEach((n, i) => seqOf.set(n.id, i))
    // 每 K 个一折；**同一 (带, 列) 至多一个节点** ⇒ 天然无重叠（原型 layoutB 的核心不变量）
    const bandOf = new Map<string, number>()
    const colOf = new Map<string, number>()
    sorted.forEach((n, i) => {
      const band = Math.floor(i / wrapK)
      const p = i % wrapK
      colOf.set(n.id, wrapSerpentine && band % 2 === 1 ? wrapK - 1 - p : p)
      bandOf.set(n.id, band)
    })
    const bandCount = sorted.length ? Math.max(...bandOf.values()) + 1 : 0
    // 带内泳道打包：只排**该带实际出现的泳道**，按 laneIdx 升序压成 0..m−1 行。
    // 这是把原型 34,860px 的高度压下来的关键（原型用的是全局 laneMin..laneMax 常量 stride）。
    const lanesInBand: number[][] = Array.from({ length: bandCount }, () => [])
    const bandLaneSet: Set<number>[] = Array.from({ length: bandCount }, () => new Set<number>())
    for (const n of sorted) {
      const b = bandOf.get(n.id)!
      const li = laneIdxOf(n)
      if (!bandLaneSet[b].has(li)) {
        bandLaneSet[b].add(li)
        lanesInBand[b].push(li)
      }
    }
    for (const arr of lanesInBand) arr.sort((a, b) => a - b)
    // 带宽逐带不同：bandH = (行数−1) × LANE_H + NODE_H + 横槽
    const bandTop: number[] = []
    const bandH: number[] = []
    let accY = WRAP_BAND_TOP
    for (let b = 0; b < bandCount; b++) {
      const rows = Math.max(1, lanesInBand[b].length)
      bandH.push((rows - 1) * LANE_H + NODE_H + WRAP_BAND_GAP)
      bandTop.push(accY)
      accY += bandH[b]
    }
    // 泳道 → 带内行号
    const rowOf = new Map<string, number>() // `${band}:${laneIdx}` → row
    for (let b = 0; b < bandCount; b++) lanesInBand[b].forEach((li, row) => rowOf.set(`${b}:${li}`, row))
    // 内容底：最后一条带去横槽（横槽只在带**间**，末尾那条后面没有下一带要跨）
    const lastBandContentBottom = bandCount
      ? bandTop[bandCount - 1] +
        (Math.max(1, lanesInBand[bandCount - 1].length) - 1) * LANE_H + NODE_H
      : WRAP_BAND_TOP
    return { sorted, seqOf, bandOf, colOf, bandCount, lanesInBand, bandTop, bandH, rowOf, lastBandContentBottom }
  })()

  const yInBand = (band: number, laneIdx: number): number =>
    wrapPlan!.bandTop[band] + (wrapPlan!.rowOf.get(`${band}:${laneIdx}`) ?? 0) * LANE_H

  const rootOffset = new Map<string, number>()
  let acc = 0
  for (const r of bigRoots) {
    rootOffset.set(r, acc)
    acc += rootMaxDepth.get(r)! * X_STEP + NODE_W + ROOT_GAP
  }
  // 收拢区位置：
  //   未开折行 → 接在主分区之后（主树仍在 x=40 原位，`home()` / 深链定位不受影响）
  //   开了折行 → 主分区已经不是「一条横线」，收拢区改贴**最后一条带的下方**、从左端起，
  //              与带内网格对齐（横向占 parkCols 列，实测 4 列 = 1,026px ≤ 上界，不破坏判据①）
  const parkX = X_BASE + (wrapPlan ? 0 : acc)
  const parkCols = Math.max(1, SINGLE_ROOT_COLS)
  // 收拢区纵向放在所有泳道下方，绝不再与泳道抢 y
  let laneMinIdx = MAIN_LANE_IDX
  let laneMaxIdx = MAIN_LANE_IDX
  for (const n of compactNodes) {
    const li = laneIdxOf(n)
    laneMinIdx = Math.min(laneMinIdx, li)
    laneMaxIdx = Math.max(laneMaxIdx, li)
  }
  const parkY0 = wrapPlan
    ? wrapPlan.lastBandContentBottom + SINGLE_ROOT_GAP
    : laneY(laneMaxIdx) + NODE_H + SINGLE_ROOT_GAP

  // ── 5) 落点 ──
  const placed: PlacedNode[] = []
  const parkRowOf = new Map<string, number>()
  singleRoots.forEach((r, i) => parkRowOf.set(r, i))

  for (const n of compactNodes) {
    const r = rootOf(n)
    const fold = c.foldByCompactId.get(n.id) ?? null
    // 断链原因分两类（都要显式标注，不许静默丢）：
    //   window       = 父被时间窗滤掉（原始节点集里存在，只是不在窗口内）
    //   outside-tree = 父根本不在本次树响应里（项目过滤把父切在视图外 / 悬空 parent_id）
    const parentInRaw = !!n.parent_id && rawIdSet.has(n.parent_id)
    const cutFrom: Stub['kind'] | null =
      !n.parent_id || compactIdSet.has(n.parent_id)
        ? null
        : parentInRaw
          ? 'window'
          : 'outside-tree'
    const li = laneIdxOf(n)
    if (parkRowOf.has(r)) {
      const i = parkRowOf.get(r)!
      placed.push({
        id: n.id,
        x: parkX + (i % parkCols) * X_STEP,
        y: parkY0 + Math.floor(i / parkCols) * SINGLE_ROOT_ROW_H,
        laneIdx: li,
        depth: n.depth,
        fold,
        parked: true,
        cutFrom,
        // 收拢区**不参与折行**（它不是主分区的一条链，而是 28 个单节点树排成的方阵）——
        // 若把它也线性化进阅读序，会把「一棵树的一条链」切碎成几段塞进不同带，
        // 转弯线数量暴涨且语义全无。故 parked 行的 band/col/seq 恒为 null。
        band: null,
        col: null,
        seq: null,
      })
      continue
    }
    if (wrapPlan) {
      // ── E2-B 折行落点：x = 带内列号 × X_STEP（**不再是 depth**），y = 该带内该泳道的行 ──
      const band = wrapPlan.bandOf.get(n.id)!
      const col = wrapPlan.colOf.get(n.id)!
      placed.push({
        id: n.id,
        x: X_BASE + col * X_STEP,
        y: yInBand(band, li),
        laneIdx: li,
        depth: n.depth,
        fold,
        parked: false,
        cutFrom,
        band,
        col,
        seq: wrapPlan.seqOf.get(n.id)!,
      })
      continue
    }
    placed.push({
      id: n.id,
      x: X_BASE + (rootOffset.get(r) ?? 0) + n.depth * X_STEP,
      y: laneY(li),
      laneIdx: li,
      depth: n.depth,
      fold,
      parked: false,
      cutFrom,
      band: null,
      col: null,
      seq: null,
    })
  }
  const placedById = new Map(placed.map((p) => [p.id, p]))

  // ── 6) 泳道标签（动态，无节点不产泳道；主线只在真有主线节点时才产）──
  // 偏移用 LANE_TAG_OFFSET(-26)：`.tnode` 的盒子比 placed 的 y 高 2px（边框/盒模型），
  // 用 -24 时标签底边与卡片上边框净空实测为 0（相贴）；-26 还原 2px 净空。
  const countByLane = new Map<number, number>()
  for (const p of placed) countByLane.set(p.laneIdx, (countByLane.get(p.laneIdx) ?? 0) + 1)

  /**
   * 泳道标签的 y。
   *
   * 折行模式下泳道**不再是一条贯穿全画的横线**（带内打包让同一个 laneIdx 在不同带里落到不同行），
   * 所以标签改为挂在「该泳道**首次出现**的那条带上」—— 一个泳道**只此一个**标签，
   * 不会重复刷屏；读者顺着标签找第一次出现，后续带里按 laneIdx 顺序认行。
   */
  const laneTagY = (li: number): number => {
    if (!wrapPlan) return laneY(li) - LANE_TAG_OFFSET
    for (let b = 0; b < wrapPlan.bandCount; b++) {
      const row = wrapPlan.rowOf.get(`${b}:${li}`)
      if (row !== undefined) return wrapPlan.bandTop[b] + row * LANE_H - LANE_TAG_OFFSET
    }
    return WRAP_BAND_TOP - LANE_TAG_OFFSET
  }

  const lanes: LaneTag[] = []
  if (compactNodes.some((n) => n.is_mainline)) {
    lanes.push({
      label: '主线',
      y: laneTagY(MAIN_LANE_IDX),
      laneIdx: MAIN_LANE_IDX,
      kind: 'mainline',
      count: countByLane.get(MAIN_LANE_IDX) ?? 0,
    })
  }
  allGroups.forEach((key) => {
    const li = groupLaneIdx.get(key)!
    lanes.push({
      label: key || '分支（未纳入聚合）',
      y: laneTagY(li),
      laneIdx: li,
      kind: key ? 'branch' : 'fallback',
      count: countByLane.get(li) ?? 0,
    })
  })

  // ── 7) 边：按 parent_id 连父右中 → 子左中 ──
  // 样式语义以**原型实际渲染**为准（`docs/prototype/v4-ui/js/views/lineage.js:113-117`
  // 的 paintTree，并用原型基线截图 `_verify/_base/proto-lineage.png` 复核过）：
  //   子主线            → 粗实线 accent（主线延续）
  //   子 rejected/parked → 灰虚线（未采纳 / 搁置）
  //   子 suggested      → 绿虚线（建议 / ghost）
  //   其余（活跃分支）   → **绿细实线 mint**
  // ⚠️ 原型图例把「分支（细线）」的色块画成 accent，但实际渲染的分支边是 mint——
  //    图例色块是原型自身的疏漏，这里以渲染结果为准。
  // ── 边的**规格**（卡 R-20261001-05 / P1）───────────────────────────────────
  // 旧实现在这里有个 edgeStyleOf(child)：**只看子节点**的 status / is_mainline，
  // 仅凭子节点即可让灰虚线之后再次出现粗实线，无法表达父节点的终态约束。
  // T-49b 的 `status` 优先于 `is_mainline` 规则负责另一层语义：
  // 防止终态节点因继承了 is_mainline=1 而被画成主线延续。
  // 该优先级继续保留在 lineageEdgeSpec 的判定顺序中（终态优先）。
  //
  // 现在的判据由**两端**共同决定，且吃的是**实际可见视图**（折叠 + 时间窗之后），
  // 参数三元组（windowDays / 折叠档 / expandedIds）随 meta 一起回传，供复核对齐。
  const specs = buildEdgeSpecs(compactNodes, {
    windowDays: win.cutoff ? (options.windowDays === undefined ? WINDOW_DAYS_DEFAULT : options.windowDays) : null,
    fold: foldCfg ? { types: foldCfg.types, minRun: foldCfg.minRun } : null,
    expandedIds: [...expandedIds],
    windowCutIds: win.hidden.nodeIds,
  })
  const variantByTo = new Map<string, EdgeVariant>()
  for (const s of specs) if (s.source === 'parent') variantByTo.set(s.to, s.variant)
  const curve = (x1: number, y1: number, x2: number, y2: number) =>
    `M${x1},${y1} C${x1 + 90},${y1} ${x2 - 90},${y2} ${x2},${y2}`

  /**
   * 正交**转弯线**（移植原型 `layoutB` 的 `elbow`，:632）：只在「列间隙」与「带间横槽」里走，
   * 全程不进入任何卡片的矩形 —— 这是判据②「转弯线不压卡片」的实现依据。
   *
   * 路径 6 段：① 出父卡侧边 → ② 到父外侧列间隙中线 → ③ 竖下到带间横槽 →
   *            ④ 横槽内走到子侧列间隙中线 → ⑤ 竖到子行中线 → ⑥ 进子卡。
   *
   * `gutY` = 本条线用的横槽 y。**同一条带的槽里会挤多条线**，所以按 `idx` 做 ±9px 阶梯错位
   * （原型 `(edges.length % 3 − 1) × 9`）—— 竖段仍在列间隙里，横向轨道下移 9px **不会**碰到卡片
   * （带内最后一行卡片底边到槽顶还隔着 WRAP_BAND_GAP=132px）。
   */
  const elbow = (pc: PlacedNode, cc: PlacedNode, gutY: number) => {
    const dir = cc.x > pc.x ? 1 : -1 // 目标在右边还是左边（蛇形带会反向）
    const x1 = dir > 0 ? pc.x + NODE_W : pc.x
    const x2 = dir > 0 ? cc.x : cc.x + NODE_W
    const y1 = pc.y + NODE_H / 2
    const y2 = cc.y + NODE_H / 2
    const g1 = dir > 0 ? pc.x + NODE_W + WRAP_GAP_MID : pc.x - WRAP_GAP_MID
    const g2 = dir > 0 ? cc.x - WRAP_GAP_MID : cc.x + NODE_W + WRAP_GAP_MID
    return [
      `M${x1},${y1}`,
      `L${g1},${y1}`,
      `L${g1},${gutY}`,
      `L${g2},${gutY}`,
      `L${g2},${y2}`,
      `L${x2},${y2}`,
    ].join(' ')
  }

  /** 跨带父子边的横槽 y：父带底边 + 半个横槽（再按 idx 阶梯错位）。 */
  const gutterY = (parentBand: number, idx: number) =>
    wrapPlan!.bandTop[parentBand] +
    (Math.max(1, wrapPlan!.lanesInBand[parentBand].length) - 1) * LANE_H +
    NODE_H +
    WRAP_BAND_GAP / 2 +
    ((idx % 3) - 1) * 9

  const edges: Edge[] = []
  for (const n of compactNodes) {
    if (!n.parent_id) continue
    const pc = placedById.get(n.parent_id)
    const cc = placedById.get(n.id)
    if (!pc || !cc) continue // 父被窗口滤掉 → 由 stubs 显式标注，不在这里静默丢
    // 跨带判定：两端都有 band 且不同带（收拢区的 band=null ⇒ 恒判「同带」，走贝塞尔，
    // 因为它与主分区本来就不共享网格）。
    const crossBand = !!wrapPlan && pc.band !== null && cc.band !== null && pc.band !== cc.band
    const d = crossBand
      ? elbow(pc, cc, gutterY(pc.band!, edges.length))
      : curve(pc.x + NODE_W, pc.y + NODE_H / 2, cc.x, cc.y + NODE_H / 2)
    // 变体来自规格表（与 placedById 同源：两端都可解析才有规格）——缺规格即"父不在视图内"，
    // 由上面的 `!pc` 分支拦住；这里不静默兜底成某个样式（宁可不画，也不画错）。
    const variant = variantByTo.get(n.id)
    if (!variant) continue
    const st = variantStyle(variant)
    edges.push({ d, ...st, from: n.parent_id, to: n.id, wrap: crossBand, variant })
  }
  const parentEdgesDrawn = edges.length
  // ── 7b) **主线直通（bypass）派生边**（v4 §十.1）──
  // 与父子边同一张规格表（`specs`），所以"哪一对主线相邻"由纯函数决定、这里只管画。
  // 两端都要在视图内（与父子边同源口径：placedById 里没有 = 画不出，不猜几何）。
  let bypassEdgeCount = 0
  for (const s of specs) {
    if (s.source !== 'bypass') continue
    const pc = placedById.get(s.from)
    const cc = placedById.get(s.to)
    if (!pc || !cc) continue
    const cb = !!wrapPlan && pc.band !== null && cc.band !== null && pc.band !== cc.band
    edges.push({
      d: cb
        ? elbow(pc, cc, gutterY(pc.band!, edges.length))
        : curve(pc.x + NODE_W, pc.y + NODE_H / 2, cc.x, cc.y + NODE_H / 2),
      ...variantStyle('bypass'),
      from: s.from,
      to: s.to,
      wrap: cb,
      variant: 'bypass',
    })
    bypassEdgeCount++
  }

  // 回归 / 复活连线（原型 `LIN_LINKS`）
  // 原型把「合并回主线 / 复活」建模成**独立的跨节点绿虚线**，而不是父边：
  //   `lineage.js:27` LIN_LINKS=[{from:'n9',to:'n10'}]，渲染见 `:119-124`
  //   → mint / 1.8 / dash '6 4' / 带 mint 箭头。
  // 后端把同一条关系存在**目标节点的 `merged_from` 数组**里
  // （`backend/app/api/lineage.py:215` 合并节点 `merged_from=[branch.id]`），故由它反推跨线。
  // ⚠️ 后端 merge 同时把**被合并分支自身**置 `merged_from=[自身]`（`:194`）——
  //    那是「已合并」标记、不是跨线；不排除会画出自环。
  let mergeEdgeCount = 0
  for (const n of compactNodes) {
    const cc = placedById.get(n.id)
    if (!cc) continue
    for (const src of n.merged_from) {
      if (src === n.id) continue // 自我标记，非跨线
      const sc = placedById.get(src)
      if (!sc) continue // 来源节点不在本批次内
      // 跨带时同样走转弯线（横槽取**两端带号较大者**的底边 —— 否则线要往上穿进别人的带内）。
      const cbm = !!wrapPlan && sc.band !== null && cc.band !== null && sc.band !== cc.band
      const cb = cbm ? Math.max(sc.band!, cc.band!) : 0
      edges.push({
        d: cbm
          ? elbow(sc, cc, gutterY(cb, edges.length))
          : curve(sc.x + NODE_W, sc.y + NODE_H / 2, cc.x, cc.y + NODE_H / 2),
        color: 'var(--mint)',
        w: 1.8,
        dash: '6 4',
        marker: 'arg',
        from: src,
        to: n.id,
        wrap: cbm,
        // ⚠️ 如实标注：这条边今天仍是 **P2 之前**的形态（mint 虚线 '6 4'），**没有**走
        // variantStyle('merge')（那档是 §九.2/R4 的「实线 + 箭头」）。标 variant='merge'
        // 是为了让**规格表覆盖到所有边**（不留未标注的边），不是声称它已经实线化。
        // P2 落地时把上面四个样式字段换成 `...variantStyle('merge')` 即可（守卫 C13 已钉住那档）。
        // 只有 merged_from 引用了本批可见来源节点时才会走到该分支，需单独覆盖验证。
        variant: 'merge' as const,
      })
      mergeEdgeCount++
    }
  }

  // ── 8) 窗口外父节点锚点 ──
  const stubs: Stub[] = []
  for (const p of placed) {
    if (p.cutFrom) stubs.push({ nodeId: p.id, x: p.x, y: p.y + NODE_H / 2, kind: p.cutFrom })
  }

  // ── 9) 量测 ──
  // 量测口径对**两种几何都成立**：不遍历泳道标签加 minX（折行下 minX 恒为 X_BASE，
  // 原实现那句 `minX = Math.min(minX, 40)` 在折行下会把 minX 拉成 40 —— 同值，无害，
  // 但语义上它是「多 root 分区的左边界」，折行下不存在分区，故改成按 mode 分支）。
  let maxX = 0
  let minX = X_BASE
  let minY = Infinity
  let maxY = -Infinity
  for (const p of placed) {
    maxX = Math.max(maxX, p.x)
    minX = Math.min(minX, p.x)
    minY = Math.min(minY, p.y)
    maxY = Math.max(maxY, p.y + NODE_H)
  }
  if (!isFinite(minY)) {
    minY = MAIN_LANE_Y
    maxY = MAIN_LANE_Y + NODE_H
  }
  // 泳道标签在泳道 y 之上 LANE_TAG_OFFSET，必须计入内容框（否则首页会把它裁掉）
  for (const l of lanes) {
    minY = Math.min(minY, l.y)
    minX = Math.min(minX, 40)
  }
  // 宽度：折行模式下**收口到上界** —— 内容实际最大 x 可能只用到第 4 列（K=7 时空间有富余），
  // 若按内容算宽度，上界就变成「碰运气」而不是「结构性保证」。判据①要的是**硬上界**，
  // 所以启用折行时宽度恒 = wrapWidthBound(K)（且不小于 600 的老下限）。
  const widthBound = wrapPlan ? wrapWidthBound(wrapK) : null
  const width = widthBound ?? Math.max(600, maxX + NODE_W + 80)
  const height = Math.max(NODE_H, maxY - minY) + CONTENT_PAD_Y * 2

  // ── 10) 守恒账（验收用，页面也显示）──
  // 节点守恒（**精确恒等式**）：E2 不丢任何节点 ——
  //   窗口内真实节点数 = 画布卡片数 + Σ(折叠段 count − 1)
  // 边守恒（**精确恒等式**）：原子父子边只有两种去处，没有第三种 ——
  //   窗口内父子边(两端都在窗口内) = 画布上画的父子边 + Σ(折叠段 count − 1)
  // 折叠段的映射是**双射**：纯链里除段首外每个成员的父亲都在段内，所以段首那条入边
  // 是唯一的跨段边 → Σ 不会重复计数（纯链性已由 compact() 的 `pure` 检查保证）。
  let parentEdgesInside = 0
  {
    const rawById = new Map(keptNodes.map((n) => [n.id, n]))
    for (const n of keptNodes) {
      if (n.parent_id && rawById.has(n.parent_id)) parentEdgesInside++
    }
  }
  const innerEdges = c.folds.reduce((s, f) => s + (f.count - 1), 0)
  const cutEdges = win.hidden.cutEdges
  const danglingParentEdges = stubs.filter((s) => s.kind === 'outside-tree').length
  const rawEdgeTotal = parentEdgesInside + cutEdges + danglingParentEdges

  const wrapCandidates: { rootId: string; depth: number }[] = []
  for (const r of bigRoots) {
    const d = rootMaxDepth.get(r)!
    if (d > WRAP_DEPTH_COLS) wrapCandidates.push({ rootId: r, depth: d })
  }
  // 「折行真的在替谁兜底」：折后单树仍 > K 列的树（**这些树才产生转弯线**）。
  const wrappedRoots: { rootId: string; depth: number }[] = []
  if (wrapPlan) {
    for (const r of bigRoots) {
      const d = rootMaxDepth.get(r)!
      if (d > wrapK) wrappedRoots.push({ rootId: r, depth: d })
    }
  }
  const wrapEdges = edges.reduce((s, e) => s + (e.wrap ? 1 : 0), 0)
  const wrapMeta: WrapMeta = {
    enabled: !!wrapPlan,
    k: wrapK,
    bandCount: wrapPlan ? wrapPlan.bandCount : 0,
    widthBound,
    widthBoundRespected: widthBound === null ? true : width <= widthBound,
    withinSpecWidth: widthBound === null ? null : widthBound <= WRAP_MAX_WIDTH,
    wrapEdges,
    seqCount: wrapPlan ? wrapPlan.sorted.length : 0,
    wrappedRoots,
  }
  // 收拢区省下的水平像素：初版每个单节点 root 独占 (NODE_W + ROOT_GAP)=266px，
  // 现在整块只占 parkCols*X_STEP + NODE_W。
  const parkBlockW = singleRoots.length > 0 ? parkCols * X_STEP + NODE_W : 0
  const parkedSavingPx = singleRoots.length * (NODE_W + ROOT_GAP) - parkBlockW

  return {
    placed,
    lanes,
    edges,
    width,
    height,
    bbox: { minX, minY, maxX: maxX + NODE_W, maxY },
    folds: c.folds,
    expandedFolds: c.allFolds.filter((f) => expandedIds.has(f.id)),
    memberToFold: c.memberToFold,
    stubs,
    hidden: win.hidden,
    bands: wrapPlan
      ? wrapPlan.bandTop.map((top, b) => ({
          band: b,
          top,
          contentHeight: (Math.max(1, wrapPlan.lanesInBand[b].length) - 1) * LANE_H + NODE_H,
          rows: Math.max(1, wrapPlan.lanesInBand[b].length),
          laneIdxs: wrapPlan.lanesInBand[b].slice(),
        }))
      : [],
    stats: {
      placedCount: placed.length,
      rawInWindow: keptNodes.length,
      rawTotal: nodes.length,
      foldCount: c.folds.length,
      foldCandidateCount: c.allFolds.length,
      expandedFoldCount: c.allFolds.length - c.folds.length,
      foldedNodes: c.foldedNodes,
      edgeCount: edges.length,
      parentEdgesDrawn,
      bypassEdgeCount,
      mergeEdgeCount,
      innerEdges,
      parentEdgesInside,
      rawEdgeTotal,
      laneCount: lanes.length,
      branchLaneCount: allGroups.length,
      rootCount: rootOrder.length,
      singleRootCount: singleRoots.length,
      parkedSavingPx,
      wrapCandidates,
      wrapMeta,
      hiddenNodes: win.hidden.nodes,
      cutEdges,
      danglingParentEdges,
      cutoffIso: win.cutoff ? win.cutoff.toISOString() : null,
    },
    // P1：本次生效的边规格（含参数三元组 meta）—— 渲染的虚实由它决定，复核也对着它判。
    edgeSpecs: specs,
  }
}
