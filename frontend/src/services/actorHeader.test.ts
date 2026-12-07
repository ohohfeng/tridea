import { describe, expect, it, beforeEach } from 'vitest'
import { actorHeaderValue } from './actorHeader'
import { getOperator, setOperator, clearOperator } from './api'

/**
 * 卡 ca1e750a ①（2026-10-05）：完成入口的 actor 必须来自**本机操作者**，不再是硬编码 human。
 *
 * 为什么要有这条（P-02 第 3 轮复核实测）：前端 `by` 与 `checked_by` 恒相等时，
 * 按 P-02 的「实现者集合任一相等即拒」判据 ⇒ **UI 完成入口结构性 422**。
 * 判据落在「操作者 -> 身份取值」这条纯链上（可复跑、不依赖浏览器）。
 *
 * ⚠️ `getOperator` 走 `localStorage`，而 vitest 默认 node 环境**没有它**
 *   ⇒ 不装 jsdom 的前提下，这里注入一个最小内存实现（**不引入新依赖**）。
 *   这本身也是一条判据：若哪天实现改用别的存储，本文件会红。
 */
beforeEach(() => {
  const mem = new Map<string, string>()
  ;(globalThis as unknown as { localStorage: Storage }).localStorage = {
    getItem: (k: string) => mem.get(k) ?? null,
    setItem: (k: string, v: string) => void mem.set(k, String(v)),
    removeItem: (k: string) => void mem.delete(k),
    clear: () => mem.clear(),
    key: () => null,
    get length() { return mem.size },
  } as unknown as Storage
  clearOperator()
})

describe('操作者 -> 身份取值（卡 ca1e750a ①）', () => {
  it('未配置时返回空（调用方不应发身份，保持老行为）', () => {
    expect(getOperator()).toBe('')
    expect(actorHeaderValue(getOperator())).toBe('')
  });

  it('agent:<name> 原样透传（agent 场景必须保留身份，不能被降级成 human）', () => {
    setOperator('agent:boss')
    expect(getOperator()).toBe('agent:boss')
    expect(actorHeaderValue(getOperator())).toBe('agent:boss')
  });

  it('裸名按真人记 human（不降级成 unattributed，也不打成 422）', () => {
    setOperator('张三')
    expect(actorHeaderValue(getOperator())).toBe('human')
  });

  it('显式 human 保持 human', () => {
    setOperator('human')
    expect(actorHeaderValue(getOperator())).toBe('human')
  });

  it('★ 关键：配了 agent 身份后，by 与「复核者=human」不再恒相等（这正是 UI 卡死的原因）', () => {
    setOperator('agent:boss')
    const by = actorHeaderValue(getOperator())
    // 修前 by 恒为 'human' ⇒ 与 checked_by='human' 恒相等 ⇒ 被 P-02 判据拒（结构性 422）
    expect(by).not.toBe('human')
    expect(by).toBe('agent:boss')
  });
});
// ─────────────────────────────────────────────────────────────────────────────
// ★ 源码层判据：DoneNoteModal **必须**用 modalActor()，不能再用硬编码 'human'
//
// 为什么单独一条（我自己踩过）：上面那 5 条测的是「操作者 -> 身份取值」这条**纯函数链**，
// 而真正的回归是**调用点**不用它 —— 那种情况下纯函数全绿、UI 照样卡死。
// ⇒ 判据必须落在**调用点**上（"测试覆盖不到调用点"是本项目已栽过的坑）。
// ─────────────────────────────────────────────────────────────────────────────
// ⚠️ 用 `import.meta.url` 而不是 `__dirname`（本仓是 ESM + bundler 解析，
//    `tsc --noEmit` 下 `__dirname` 会报 TS2304；vitest 能跑但 `npm run build` 会红）。
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, resolve } from 'node:path'

describe('DoneNoteModal 的 actor 调用点（卡 ca1e750a ①）', () => {
  const here = dirname(fileURLToPath(import.meta.url))
  const src = readFileSync(resolve(here, '../components/DoneNoteModal.tsx'), 'utf8')
  // 去掉注释行再查（注释里会提到旧值，不算命中）
  const code = src
    .split('\n')
    .filter((l: string) => !l.trim().startsWith('*') && !l.trim().startsWith('//'))
    .join('\n')

  it('不再硬编码 by: human', () => {
    expect(code).not.toMatch(/by:\s*MODAL_ACTOR/)
    expect(code).not.toMatch(/const\s+MODAL_ACTOR\s*=\s*'human'/)
  });

  it('by 与 implementerOf 都走 modalActor()', () => {
    expect(code).toMatch(/by:\s*modalActor\(\)/)
    expect(code).toMatch(/implementerOf[^\n]*modalActor\(\)/)
  });

  it('modalActor 读 getOperator（未配置才回落 human）', () => {
    expect(code).toMatch(/function\s+modalActor\s*\(\s*\)/)
    expect(code).toMatch(/getOperator\(\)/)
  });
});