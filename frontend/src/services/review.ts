/**
 * T-54 / E85：**完成态复核凭据**的展示口径 —— 单一来源。
 *
 * 为什么要抽出来（卡 8b2a262f + 1ef6522d 同源）：
 *   · 任务板（`TasksPage.tsx`）本来就有这套文案与配色，但**今日页没有** ⇒
 *     同一个完成态在两张页面上显示的信息量不一样（今日页那张卡看着"已完成"，
 *     看不出**是谁用什么方法验的**、甚至连"压根没复核"也看不出来）；
 *   · 本来想"复制一份过去"，但本仓已经吃过一次同类亏（`CHECK_METHODS` 前后端两份
 *     清单只靠注释互指，卡 e3002e2c 刚补上机械断言）。
 *   ⇒ 与其制造第二份副本，不如把口径收敛到这里一处，两页共用。
 *
 * 判据（与后端 `tasks_ext.py` 的落库语义一致）：
 *   · `checked_by` 与 `check_method` **齐**才算已复核 —— 谁 + 怎么验的，缺一不可；
 *   · 只有一半 = **复核信息不全**（不是"未复核"：已经有半条线索，别当成没人碰过）。
 */

export type ReviewState = 'checked' | 'partial' | 'none'

/** 三态判据（**唯一实现**：文案、配色、DOM 属性三处都派生自它）。 */
export function reviewState(t: { checked_by?: string | null; check_method?: string | null }): ReviewState {
  if (t.checked_by && t.check_method) return 'checked'
  if (t.checked_by || t.check_method) return 'partial'
  return 'none'
}

/** 卡面复核状态：在凭据完整度之外，明确展示后端提供的同源复核标记。
 *
 * 与 `reviewState` 的区别（**两者都要，别合并**）：
 *   · `reviewState` 只看 `checked_by`/`check_method` 两列 —— 回答"凭据齐不齐"；
 *   · 本函数**优先读后端注入的 `review_state`** —— 它额外知道"复核是不是同源"
 *     （后端从 `activity.detail.same_source_check` 推出来，见 tasks_ext._attach_review_state）。
 *
 * 修前卡面只有前者 ⇒ 「自己开卡+自己实现+自己复核+自己结算」的卡显示 **"已复核"**，
 * 与真·独立复核**长得一模一样**（同源这个事实只躺在 activity 里）。
 *
 * 缺 `review_state` 的旧响应（widget / 缓存）⇒ 回落到列判据，**行为与修前逐字一致**。
 */
export type ReviewFaceState = 'checked' | 'same_source' | 'partial' | 'none'

export function reviewFaceState(t: {
  checked_by?: string | null
  check_method?: string | null
  review_state?: string | null
}): ReviewFaceState {
  if (t.review_state === 'same_source') return 'same_source'
  if (t.review_state === 'checked') return 'checked'
  if (t.review_state === 'partial' || t.review_state === 'unchecked') return 'partial'
  if (t.review_state === 'none') return 'none'
  return reviewState(t)
}

/** 完成态复核徽标文案（纯文字，无 emoji）。 */
export function reviewLabel(t: {
  checked_by?: string | null
  check_method?: string | null
  review_state?: string | null
  /** ★ CR-6（2026-10-05）：**后端是文案的单一来源**。 */
  review_state_label?: string | null
}): string {
  // ★ CR-6（增量复核发现，2026-10-05）：
  //
  // 修前这里**自己硬编码**「已复核 · <method> · <actor>」，而 P-02 把后端文案改成了
  // 「已复核（**非同源声明**）」—— **后端那个字段从未到达用户眼前**
  // （`grep -rn 非同源声明 frontend/src` ⇒ NOT FOUND）。
  // ⇒ 「把肯定句改成举证」那次修正**只改到了后端字段**，用户看到的仍是旧的肯定句形态。
  //
  // 修法：**优先渲染后端注入的 `review_state_label`**（后端已是唯一判据来源，
  // 它才知道 `partial_evidence` 等前端看不到的事实）。前端只在**旧响应**（无该字段，
  // 如挂件缓存 / 老版本后端）时回落到本地拼装 —— 与 `reviewFaceState` 的回落口径一致。
  if (t.review_state_label) return t.review_state_label
  switch (reviewFaceState(t)) {
    case 'same_source':
      // 「同源」必须**读得出来**：不能只说"已复核"，也不能只标"作者自证"而不给出是谁。
      return `同源复核（作者自证）· ${t.check_method} · ${t.checked_by}`
    case 'checked':
      return `已复核 · ${t.check_method} · ${t.checked_by}`
    case 'partial':
      return '复核信息不全'
    default:
      return '未复核'
  }
}

/** 徽标配色：复用既有 chip 类（mint=已复核 / lemon=信息不全 / soft=未复核），不新造颜色。 */
export function reviewChipCls(t: { checked_by?: string | null; check_method?: string | null; review_state?: string | null }): string {
  switch (reviewFaceState(t)) {
    case 'same_source':
      // 「同源」用**警示色**（chip p1 = lemon）—— 必须一眼看得出与真·独立复核不同，
      // 但也不能像 `none` 那样看着"没人管"（毕竟确实复核过，只是复核者==实现者）。
      return 'chip p1'
    case 'checked':
      return 'chip done'
    case 'partial':
      return 'chip p1'
    default:
      return 'chip soft'
  }
}

/**
 * tooltip：未复核/信息不全时**把缺什么写清楚**（页面上只显示三五个字，原因放这里）。
 * 已复核时给出带时间的完整凭据（`checked_at` 由服务端落库）。
 *
 * ⚠️ **这三条文案是逐字移植自任务板原内联实现，不是重写**（E85 独立复核抓到过一次重写：
 * 当时 `none` 那条被我改成了新措辞，复核者用 576 组真值表 A/B 测得 **144/576 分歧**
 * ——整个 `none` 态的 tooltip 变了，还丢掉了"会被计入任务页顶部计数"这句解释）。
 * 抽取公共模块的验收标准是「两边同源、行为不变」，所以文案必须**一字不动**；
 * 现在由 `backend/tests/test_review_tooltip_parity.py` 机械守住。
 */
export function reviewTitle(t: { checked_by?: string | null; check_method?: string | null; checked_at?: string | null; review_state?: string | null }): string {
  const state = reviewFaceState(t)
  if (state === 'same_source') {
    // 同源：**把"为什么它不算独立复核"讲清楚**（否则读者只会看到"已复核"两个字）。
    return `同源复核（作者自证）：复核人 ${t.checked_by} 与实现者是同一个 actor —— 作者自证不算独立复核；若结算二次检测已开启，服务端会 422 拒绝`
  }
  if (state === 'checked') {
    return `复核：${t.checked_by} · 方法 ${t.check_method}${t.checked_at ? ' · ' + t.checked_at : ''}`
  }
  if (state === 'partial') {
    return `复核信息不全（checked_by=${t.checked_by ?? '—'} / check_method=${t.check_method ?? '—'}）—— 谁用什么方法验过还答不上来`
  }
  // ⚠️ 逐字保持原样（含"会被计入任务页顶部计数"那句解释）——见上方注释
  return '未复核：完成时未提交复核人与复核方法（未复核的完成卡会被计入任务页顶部计数）'
}

/** 复核未完成的判据（与 reviewLabel 同一口径：两字段没齐即计入）。 */
export const isUncheckedDone = (t: { status: string; checked_by?: string | null; check_method?: string | null }) =>
  t.status === 'done' && reviewState(t) !== 'checked'
