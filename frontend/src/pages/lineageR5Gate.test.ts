import { describe, it, expect } from 'vitest'
import { buildEdgeSpecs } from './lineageEdgeSpec'
import { REAL_SNAPSHOT_NODES, REAL_SNAPSHOT_EXPECT } from './__fixtures__/lineageRealSnapshot'

/**
 * 卡 f73dc8ad：R5 的**机械判据**（细化后口径）+ P2 的 bypass 归零。
 *
 * ## 为什么需要这个文件
 *
 * `__fixtures__/lineageRealSnapshot.ts` 里那份 `REAL_SNAPSHOT_EXPECT`（含 r5WithBypass /
 * r5ExplainedByR3 / r5Unexplained / bypassCount / bypassAbsorbed 等 15+ 个精心实测的期望值）
 * **此前零引用** —— 实测 `grep -rn REAL_SNAPSHOT_EXPECT` 只命中它自己的定义处。
 * ⇒ 夹具建好了、**从未被断言过**（「写了守卫却没接线」的又一例）。
 *
 * ## 判据（成对）
 *
 * · **R5-a** 细化后口径：`r5Unexplained === 0`（**未被解释的**虚→实转折必须为 0）；
 * · **R5-b 成对** `r5ExplainedByR3 === 2`（**带解释的要计数且可见**）——
 *   否则「把所有转折都当已解释」也能让 R5-a 绿（判据退化）。
 * · **R5-c** 拓扑归零：`r5WithBypass === 0`（P2 的 bypass 直通边消掉了那两处）；
 * · **R5-d 成对** `r5IgnoringBypass === 2` —— 证明归零**是 bypass 的功劳**，
 *   而不是「本来就 0」（否则这条判据什么都没测）。
 */

const short = (xs: readonly string[]) => [...xs].map((x) => x.slice(0, 8)).sort()

const spec = buildEdgeSpecs(REAL_SNAPSHOT_NODES)
const m = spec.meta

describe('R5 细化后的机械判据（卡 f73dc8ad）', () => {
  it('R5-a：未被解释的虚→实转折必须为 0', () => {
    expect(m.virtualToSolidUnexplained).toBe(0)
  })

  it('R5-b 成对：带 R3 解释的必须计数且可见（=2，不是 0）', () => {
    expect(m.virtualToSolidExplainedByR3).toBe(2)
    // ★ **CR-3（自审角度 D，2026-10-08）：本行原是一条重言式** ——
    //    原文 `expect(explained + unexplained).toBe(ignoringBypass)`，
    //    而源码里 `unexplained = rawIgnoringBypass - explained` ⇒ 代入得
    //    `explained + (raw − explained) ≡ raw` —— **代数恒等，永不可能失败**。
    //    实测：把 `unexplained` 硬编码成 0（= 假修「把所有转折都当已解释」）⇒ 本文件 6 tests **全绿**。
    //    ⇒ 换成**非定义式**的断言：两个数**各自独立**对上夹具的实测值。
    //
    //    判据边界：换掉重言式之后，
    //       把 `unexplained` 硬编码成 0 的变异**仍然全绿** —— 因为**这份夹具的
    //       `unexplained` 本来就是 0**，硬编码 0 是**语义等价**的，本文件**结构上无法**区分。
    //       ⇒ 那个变异由**另一个判据面**抓：`node frontend/guard/lineage-edge-spec.guard.cjs`
    //         （它用含 `unexplainedAt: ['z1']` 的另一份夹具）实测 **exit 1**。
    //       ⇒ 要闭合它需要**一份 `unexplained > 0` 的真实快照**，不是改判据。
    expect(m.virtualToSolidExplainedByR3).toBe(REAL_SNAPSHOT_EXPECT.r5ExplainedByR3)
    expect(m.virtualToSolidUnexplained).toBe(REAL_SNAPSHOT_EXPECT.r5Unexplained)
  })

  it('R5-c：计 bypass 后归零（P2 的承诺）', () => {
    expect(m.virtualToSolid).toBe(0)
  })

  it('R5-d 成对：不计 bypass 时是 2 —— 证明归零是 bypass 的功劳', () => {
    expect(m.virtualToSolidIgnoringBypass).toBe(2)
  })

  it('bypass 派生边数 = 4，且吸收的是那两个回落点', () => {
    expect(m.counts.bypass).toBe(4)
    // ⚠️ 夹具存的是**短前缀**（8 位），meta 给的是**完整 UUID** ⇒ 必须归一化再比。
    //    完整 UUID 与其 8 位短前缀直接比较会得到格式差异，不能据此判定语义不符。
    //    这不是缺陷，是**两种表示**；判据要自己归一化，不能指望两边同格式。
    const short = (xs: readonly string[]) => [...xs].map((x) => x.slice(0, 8)).sort()
    expect(short(m.bypassAbsorbed)).toEqual(short(REAL_SNAPSHOT_EXPECT.bypassAbsorbed))
  })

  it('其余快照期望值（此前零断言）', () => {
    expect(m.counts.trunk).toBe(REAL_SNAPSHOT_EXPECT.counts.trunk)
    expect(m.counts.bypass).toBe(REAL_SNAPSHOT_EXPECT.counts.bypass)
    expect(m.counts.orphan).toBe(REAL_SNAPSHOT_EXPECT.counts.orphan)
    expect(m.counts.terminal).toBe(REAL_SNAPSHOT_EXPECT.counts.terminal)
    expect(m.mainlineSegmentCount).toBe(REAL_SNAPSHOT_EXPECT.mainlineSegmentCount)
    expect(short(m.r3ExplainedAt)).toEqual(short(REAL_SNAPSHOT_EXPECT.r3ExplainedAt))
  })
})
