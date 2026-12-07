import { describe, expect, it } from 'vitest'
import { baselineVerdict, tagLagLabel } from './api'

/** Synthetic prerelease tags exercise visible baseline-drift conclusions. */
describe('基线过期提示（渲染层）', () => {
  const base = { local_version: '4.3.1-rc.3' }

  it('★ 基线落后本机 ⇒ 文案直说「落后」+ 差距（不再让人自己比）', () => {
    const v = baselineVerdict({ ...base, known_version: 'demo-v4.2.8-alpha.3', local_tag: 'demo-v4.3.1-rc.3' })
    expect(v.state).toBe('mismatch')
    expect(v.alarm).toBe(true)
    expect(v.text).toContain('落后本机')
    // demo-v4.2.8 → demo-v4.3.1：差 1 个小版本（0.1 → 0.2）
    expect(v.text).toContain('1 个小版本')
    // 修前这里是「…· 本机 tag demo-v4.3.1-rc.3」——没有结论
    expect(v.text).not.toBe('demo-v4.2.8-alpha.3（人工）· 本机 tag demo-v4.3.1-rc.3')
  });

  it('一致 ⇒ 不说落后', () => {
    const v = baselineVerdict({ ...base, known_version: 'demo-v4.2.8-rc.3', local_tag: 'demo-v4.2.8-rc.3' })
    expect(v.state).toBe('match')
    expect(v.alarm).toBe(false)
    expect(v.text).not.toContain('落后')
  });

  it('★ tag 命名不同（提不出可比数字）⇒ 只说「不一致」，**不编造差距**', () => {
    const v = baselineVerdict({ known_version: 'v1.0.0-rc.40', local_tag: 'demo-tools/v0.1.1', local_version: 'demo-tools/v0.1.1' })
    expect(v.state).toBe('mismatch')
    expect(v.text).toContain('不一致')
    expect(v.text).not.toContain('落后')
  });

  it('本机不新于基线 ⇒ 不说「落后」（可能只是命名不同）', () => {
    expect(tagLagLabel('v2.0.0', 'v1.0.0')).toBeNull()
    expect(tagLagLabel('v1.0.0', 'v1.0.0')).toBeNull()
  });

  it('无可比数字 ⇒ null（调用方退化成「不一致」）', () => {
    expect(tagLagLabel('demo-tools/v0.1.1', 'demo-v4.3.1')).toBeNull()
    expect(tagLagLabel('', 'v1.0.0')).toBeNull()
  });
});