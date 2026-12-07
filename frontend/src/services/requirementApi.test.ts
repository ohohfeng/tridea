/**
 * req-ledger 二批（卡 c7324d5e）· 纯函数与夹具用例（vitest 风格）。
 *
 * ⚠️ **运行前提**：仓内 vitest 缺失（issue e61d8b73 在册，禁止本卡自行安装）——
 * 本文件与仓内既有 *.test.ts（actorHeader.test.ts 等）同一形态，vitest 到位后即可跑。
 * 本卡的**当场证据**由 DOM 探针承担（vite dev + 隔离后端 + playwright-core，见交付报告）；
 * 这里的用例是纯函数层回归网：`buildListParams` / `buildViewParams` / `classifyReqError`
 * 不碰网络，落地即可执行。
 */

import { describe, expect, it } from 'vitest'
import {
  buildListParams,
  buildViewParams,
  classifyReqError,
  REQ_FILTER_VALUES,
  type ReqError,
} from './requirementApi'
import {
  EXPECTED_COUNTS,
  EXPECTED_SEARCH,
  FIXTURE_ENTRIES,
  VERBATIM_MAIN,
  VERBATIM_MULTILINE,
  VERBATIM_QUOTES,
} from '../pages/__fixtures__/reqLedgerFixture'

describe('buildListParams（query 拼装纯函数）', () => {
  it('缺省 = 全部：不发 status（服务端缺省即全部）', () => {
    expect(buildListParams({})).toEqual({})
    expect(buildListParams({ status: 'all' })).toEqual({})
  })

  it('三态过滤各发一次 status', () => {
    expect(buildListParams({ status: 'active' })).toEqual({ status: 'active' })
    expect(buildListParams({ status: 'superseded' })).toEqual({ status: 'superseded' })
    expect(buildListParams({ status: 'sunk' })).toEqual({ status: 'sunk' })
  })

  it('q 空白/纯空格 = 不发 q（服务端 q=None = 不走 FTS）；非空原样发', () => {
    expect(buildListParams({ q: '' })).toEqual({})
    expect(buildListParams({ q: '   ' })).toEqual({})
    expect(buildListParams({ q: ' npm run build ' })).toEqual({ q: 'npm run build' })
  })

  it('游标与 limit：数值原样透传（服务端负责夹取）', () => {
    expect(buildListParams({ after_id: 6, limit: 2 })).toEqual({ after_id: 6, limit: 2 })
  })

  it('组合形态：过滤 + 搜索 + 游标同给（服务端 AND 语义）', () => {
    expect(buildListParams({ status: 'active', q: '构建', after_id: 3, limit: 50 })).toEqual({
      status: 'active',
      q: '构建',
      after_id: 3,
      limit: 50,
    })
  })
})

describe('buildViewParams（视图 query 拼装纯函数）', () => {
  it('缺省 = 空参数（服务端默认 budget_chars=5000 / format=json）', () => {
    expect(buildViewParams({})).toEqual({})
  })

  it('显式项原样透传', () => {
    expect(buildViewParams({ budget_chars: 800, cursor: 5, format: 'md' })).toEqual({
      budget_chars: 800,
      cursor: 5,
      format: 'md',
    })
  })
})

/** 造一个形似 axios 错误的对象（classifyReqError 只看 isAxiosError/response.status/data.detail）。 */
function axErr(status?: number, detail?: string): unknown {
  return {
    isAxiosError: true,
    response: status != null ? { status, data: detail ? { detail } : undefined } : undefined,
  }
}

describe('classifyReqError（「取不到 ≠ 没有」的机读判据）', () => {
  it('404 → not-found（项目不存在）', () => {
    const e = classifyReqError(axErr(404, 'Project not found')) as ReqError
    expect(e.kind).toBe('not-found')
    expect(e.status).toBe(404)
    expect(e.detail).toBe('Project not found')
  })

  it('422 → bad-query（FTS 两种形态都语法错）', () => {
    const e = classifyReqError(axErr(422, 'q 不是合法 FTS5 查询')) as ReqError
    expect(e.kind).toBe('bad-query')
  })

  it('有连接但其他 HTTP 状态 → http（带状态码）', () => {
    const e = classifyReqError(axErr(500)) as ReqError
    expect(e.kind).toBe('http')
    expect(e.status).toBe(500)
  })

  it('无响应（断连/DNS）→ network（绝不许渲染成空态）', () => {
    const e = classifyReqError(axErr(undefined)) as ReqError
    expect(e.kind).toBe('network')
    expect(e.status).toBeUndefined()
  })

  it('非 axios 的野错误 → http 兜底（仍要进错误态，不许吞）', () => {
    expect((classifyReqError(new Error('boom')) as ReqError).kind).toBe('http')
    expect((classifyReqError(undefined) as ReqError).kind).toBe('http')
  })
})

describe('夹具自洽（DOM 探针的期望值来源，先自证再当尺子）', () => {
  it('状态计数与 EXPECTED_COUNTS 一致（两处手写互核）', () => {
    const c = { all: FIXTURE_ENTRIES.length, active: 0, superseded: 0, sunk: 0 }
    for (const e of FIXTURE_ENTRIES) {
      expect(REQ_FILTER_VALUES).toContain(e.status)
      if (e.status === 'active') c.active++
      else if (e.status === 'superseded') c.superseded++
      else if (e.status === 'sunk') c.sunk++
    }
    expect(c).toEqual(EXPECTED_COUNTS)
  })

  it('supersedes 链方向正确：取代者 id > 被取代者 id，且被取代者状态 = superseded', () => {
    const byId = new Map(FIXTURE_ENTRIES.map((e) => [e.id, e]))
    for (const e of FIXTURE_ENTRIES) {
      if (e.supersedes_id != null) {
        expect(e.id).toBeGreaterThan(e.supersedes_id)
        const old = byId.get(e.supersedes_id)
        expect(old).toBeDefined()
        expect(old!.status).toBe('superseded')
      }
    }
  })

  it('逐字原文保留全角引号与折行（展示层 pre-wrap 的对偶判据）', () => {
    expect(VERBATIM_MAIN).toBe('【合成需求】纸舟图书馆 Demo 的借阅页必须显示「可借阅」状态，并提供 catalog search。')
    expect(VERBATIM_MAIN).toContain('「可借阅」')
    expect(VERBATIM_QUOTES).toBe('【合成需求】纸舟图书馆 Demo 的借阅按钮先显示「预约登记」，提交后显示「预约已登记」。')
    expect(VERBATIM_QUOTES).toContain('「预约登记」')
    expect(VERBATIM_MULTILINE).toBe('【合成需求】纸舟图书馆 Demo 的预约结果分三行展示：\n书名「纸月航线」；预约号 DEMO-BOOK-001。\n——演示角色 demo-reader')
    expect(VERBATIM_MULTILINE.includes('\n')).toBe(true)
    // 夹具里的 verbatim 与期望引用必须是同一引用（防手抄漂移）
    expect(FIXTURE_ENTRIES.find((e) => e.id === 4)!.verbatim).toBe(VERBATIM_QUOTES)
  })

  it('搜索期望集里的 id 都存在（防夹具改动后期望悬空）', () => {
    const ids = new Set(FIXTURE_ENTRIES.map((e) => e.id))
    for (const hits of Object.values(EXPECTED_SEARCH)) {
      for (const id of hits) expect(ids.has(id)).toBe(true)
    }
  })
})
