/**
 * 谱系边规格（EdgeSpec）的**最小可读夹具** —— 覆盖 v3 §九 + v4 §十（bypass）的每一种形态。
 *
 * 谁消费它：frontend/guard/lineage-edge-spec.guard.cjs（node 直跑；见该文件头部注释）。
 * 夹具只放**数据**（节点 + opts + 期望的 EdgeSpec 列表 + 期望 meta），断言与公式放在守卫里 ——
 * 这样「改规则」与「改期望」是两处改动，不会一改就同时动，评审能看清是谁变了。
 *
 * 合成结构样本：1-2-3-4-5-6，从 2 分出一条支线，并覆盖 v4 §十 的主线直通：
 *   R1  root：m1-m2-m3-m4-…-m5-m6 主线（**中间夹着 rejected/分支** ⇒ 有 2 处需要 bypass 直通）
 *     · m4 → r1(rejected) → x1(mainline) → x2(mainline)   被否之后的回落（R3/R5 的落点）
 *     · m6 → pk1(parked, is_mainline=true) → pk2(mainline) R3 的核心：终态父之后的主线子不得画 trunk
 *     · m2 → b1 → b2 → f1                                  从主线分出去的分支
 *     · m6 → p1(parked)                                    终态（terminal）
 *   R2  root：f1(非主线) → z1(mainline) → z2(mainline)     **z1 是链头 ⇒ 它前面没有主线节点可直通**
 *                                                          ⇒ 该处转折**必须**留在 unexplained（判据可证伪）
 *   R3  root：d0(父悬空) → d1 → d2                        脱离主线的链（orphan）
 *   R4  root：w1(父被时间窗滤掉)                            **stub，不是 parent 边**
 *   R5  root：h1(无父,非主线) → h2                         脱离判定的**另一条退出口**
 *
 * ⚠️ 夹具里的 parent_id 是**紧凑 id**（与 computeLayout 内部一致：buildCompact 会重写父子链）；
 *    depth / root_id 是 bypass 派生（按列序、不跨树）的必要字段。
 */

import type { EdgeSpec, EdgeSpecNode, EdgeSpecOpts } from '../lineageEdgeSpec'

/** 悬空父：声明了父，但父既不在视图里、也不在 windowCutIds 里。 */
export const FIXTURE_DANGLING_PARENT_ID = 'GONE-parent'
/** 被时间窗滤掉的父：id 在 windowCutIds 里 ⇒ 画 stub，不产出 parent 边。 */
export const FIXTURE_WINDOW_CUT_PARENT_ID = 'CUT-parent'

const N = (
  id: string,
  parent_id: string | null,
  is_mainline: boolean,
  status: string,
  depth: number,
  root_id: string,
): EdgeSpecNode => ({ id, parent_id, is_mainline, status, depth, root_id, merged_from: [] })

export const FIXTURE_NODES: EdgeSpecNode[] = [
  // ── R1：主线段（列序 0…）──
  N('m1', null, true, 'active', 0, 'R1'),
  N('m2', 'm1', true, 'active', 1, 'R1'),
  N('m3', 'm2', true, 'active', 2, 'R1'),
  N('m4', 'm3', true, 'active', 3, 'R1'),
  N('m5', 'm4', true, 'active', 7, 'R1'),
  N('m6', 'm5', true, 'active', 8, 'R1'),
  // ── R1：从 m2 分出去的分支 ──
  N('b1', 'm2', false, 'active', 2, 'R1'),
  N('b2', 'b1', false, 'active', 3, 'R1'),
  // ── R1：终态 ──
  N('r1', 'm4', false, 'rejected', 4, 'R1'),
  N('p1', 'm6', false, 'parked', 11, 'R1'),
  // ── R1：被否之后的回落（父终态、子被 D1 回落成主线）⇒ 需要 bypass m4→x1 ──
  N('x1', 'r1', true, 'active', 5, 'R1'),
  N('x2', 'x1', true, 'active', 6, 'R1'),
  // ── R1：parked 且 is_mainline=true 的父 + 主线子（R3 核心）──
  N('pk1', 'm6', true, 'parked', 9, 'R1'),
  N('pk2', 'pk1', true, 'active', 10, 'R1'),
  // ── R2：链头 z1 前面没有主线节点 ⇒ 无 bypass ⇒ 转折留在 unexplained ──
  N('f1', 'b2', false, 'active', 4, 'R2'),
  N('z1', 'f1', true, 'active', 1, 'R2'),
  N('z2', 'z1', true, 'active', 2, 'R2'),
  // ── R3：脱离主线的链（头部父悬空）──
  N('d0', FIXTURE_DANGLING_PARENT_ID, false, 'active', 0, 'R3'),
  N('d1', 'd0', false, 'active', 1, 'R3'),
  N('d2', 'd1', false, 'active', 2, 'R3'),
  // ── R4：父被时间窗滤掉（stub）──
  N('w1', FIXTURE_WINDOW_CUT_PARENT_ID, false, 'active', 0, 'R4'),
  // ── R5：无父的非主线链头 + 它的子（脱离判定的另一条退出口）──
  N('h1', null, false, 'active', 0, 'R5'),
  N('h2', 'h1', false, 'active', 1, 'R5'),
]

export const FIXTURE_OPTS: EdgeSpecOpts = {
  windowDays: 30,
  fold: { types: ['complete'], minRun: 3 },
  expandedIds: [],
  windowCutIds: [FIXTURE_WINDOW_CUT_PARENT_ID],
  includeMerge: false,
}

/** 期望的边规格（顺序无关；守卫按 (from,to,source) 建索引比对）。 */
export const FIXTURE_EXPECTED_SPECS: EdgeSpec[] = [
  // parent 边（20 条）
  { from: 'm1', to: 'm2', source: 'parent', variant: 'trunk' },
  { from: 'm2', to: 'm3', source: 'parent', variant: 'trunk' },
  { from: 'm3', to: 'm4', source: 'parent', variant: 'trunk' },
  { from: 'm4', to: 'm5', source: 'parent', variant: 'trunk' },
  { from: 'm5', to: 'm6', source: 'parent', variant: 'trunk' },
  { from: 'm2', to: 'b1', source: 'parent', variant: 'branch' },
  { from: 'b1', to: 'b2', source: 'parent', variant: 'branch-chain' },
  { from: 'm4', to: 'r1', source: 'parent', variant: 'terminal' },
  { from: 'm6', to: 'p1', source: 'parent', variant: 'terminal' },
  { from: 'm6', to: 'pk1', source: 'parent', variant: 'terminal' },
  { from: 'pk1', to: 'pk2', source: 'parent', variant: 'branch-chain' },
  { from: 'r1', to: 'x1', source: 'parent', variant: 'branch-chain' },
  { from: 'x1', to: 'x2', source: 'parent', variant: 'trunk' },
  { from: FIXTURE_DANGLING_PARENT_ID, to: 'd0', source: 'parent', variant: 'orphan' },
  { from: 'd0', to: 'd1', source: 'parent', variant: 'orphan' },
  { from: 'd1', to: 'd2', source: 'parent', variant: 'orphan' },
  { from: 'h1', to: 'h2', source: 'parent', variant: 'orphan' },
  { from: 'b2', to: 'f1', source: 'parent', variant: 'branch-chain' },
  { from: 'f1', to: 'z1', source: 'parent', variant: 'branch-chain' },
  { from: 'z1', to: 'z2', source: 'parent', variant: 'trunk' },
  // bypass 派生边（2 条 = R1 的「相邻主线对」里**没有**真实父子边的那两对）
  { from: 'm4', to: 'x1', source: 'bypass', variant: 'bypass' },
  { from: 'x2', to: 'm5', source: 'bypass', variant: 'bypass' },
]

/** 期望的元信息（逐项钉住；改规则必须同时改这里，评审才看得见「谁变了」）。 */
export const FIXTURE_EXPECTED_META = {
  counts: {
    trunk: 7, branch: 1, branchChain: 5, orphan: 4, merge: 0, terminal: 3, bypass: 2,
    total: 22,
  },
  breaks: {
    unknown: ['m1', 'h1'],
    dangling: ['d0'],
    windowStub: ['w1'],
  },
  // 主线段：m1..m6+pk1+pk2 ｜ x1..x2（父 r1 非主线）｜ z1..z2（父 f1 非主线）⇒ 3 段
  mainlineSegmentCount: 3,
  breakpoints: 2,
  chainHeadCount: 3,
  /** bypass：R1 里「相邻主线对」共 9 对，其中 7 对已有父子边（不重复产线）⇒ **2 条派生边**。 */
  bypassCount: 2,
  bypassAbsorbed: ['x1'],
  /** R5（**计 bypass**）：只剩 z1 一处 —— 它是链头（前面没有主线节点可直通），不是缺陷。 */
  virtualToSolid: 1,
  /** R5（**不计 bypass**，v3 口径）：x1 与 z1 两处 ⇒ bypass 拓扑上消掉了 x1 那一处。 */
  virtualToSolidIgnoringBypass: 2,
  virtualToSolidExplainedByR3: 1,
  virtualToSolidUnexplained: 1,
  /** 被 R3 解释的转折点 = x1（父 r1 是 rejected）；**z1 不在里面**（父 f1 非终态）。 */
  r3ExplainedAt: ['x1'],
  unexplainedAt: ['z1'],
  nodeCount: 23,
}
