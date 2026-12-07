import { describe, expect, it } from 'vitest'
import { reviewLabel, reviewFaceState } from './review'

/**
 * ★ CR-6（增量复核第 2 轮，2026-10-05）：**断言渲染层，不是后端字段**。
 *
 * 修前的形态（复核者实测）：
 * ```
 * 后端 tasks_ext.py:716  "checked": "已复核（非同源声明）"   ← 从未到达用户眼前
 * 前端 review.ts:59      "已复核 · <method> · <actor>"       ← 用户实际看到的
 * grep -rn 非同源声明 frontend/src widget/src  ->  NOT FOUND
 * ```
 * ⇒ **P-02 那次"把肯定句改成举证"的文案修正只改到后端字段，前端从未跟进。**
 *
 * **为什么既有测试没抓到**：`backend/tests/test_review_state.py:91` 断言的是
 * **后端字段** `review_state_label`，而不是渲染层 —— 典型的两层脱节。
 * 所以本文件的每一条都落在 **`reviewLabel()` 的返回值**上（那才是用户看到的）。
 */
describe('卡面徽标文案（渲染层）', () => {
  const base = { checked_by: 'agent:reviewer', check_method: 'test' }

  it('★ 后端给了 label ⇒ 必须原样渲染（单一来源）', () => {
    const label = reviewLabel({ ...base, review_state: 'checked', review_state_label: '已复核（非同源声明）' })
    expect(label).toBe('已复核（非同源声明）')
    // 修前这里会返回 '已复核 · test · agent:reviewer'（自己拼的旧肯定句）
    expect(label).not.toContain('已复核 · ')
  });

  it('★ CR-5：证据不完整必须与证据完整**看起来不同**', () => {
    const full = reviewLabel({ ...base, review_state: 'checked', review_state_label: '已复核（非同源声明）' })
    const partial = reviewLabel({
      ...base,
      review_state: 'checked',
      review_state_label: '已复核（非同源声明·证据不完整）',
    })
    expect(partial).not.toBe(full)
    expect(partial).toContain('证据不完整')
  });

  it('同源：后端 label 原样渲染（不再自己拼）', () => {
    const label = reviewLabel({ ...base, review_state: 'same_source', review_state_label: '同源复核（作者自证）' })
    expect(label).toBe('同源复核（作者自证）')
  });

  it('旧响应（无 review_state_label）⇒ 回落本地拼装（行为与修前一致）', () => {
    expect(reviewLabel({ ...base, review_state: 'checked' })).toBe('已复核 · test · agent:reviewer')
    expect(reviewLabel({ ...base, review_state: 'same_source' })).toContain('同源复核（作者自证）')
    expect(reviewLabel({ checked_by: null, check_method: null })).toBe('未复核')
  });

  it('reviewFaceState 仍优先读后端 review_state（判据未被动过）', () => {
    expect(reviewFaceState({ ...base, review_state: 'same_source' })).toBe('same_source')
    expect(reviewFaceState({ ...base, review_state: 'checked' })).toBe('checked')
  });
});