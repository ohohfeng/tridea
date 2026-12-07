/**
 * req-ledger 二批（卡 c7324d5e）· 台账条目夹具。
 *
 * 两个用途：
 *   ① vitest 用例（requirementApi.test.ts）的静态数据源（vitest 缺失=e61d8b73 在册，到位后可跑）；
 *   ② DOM 探针的**期望值来源** —— 探针播种时用同一份 verbatim 原文，
 *      断言「上屏文本 === 夹具原文」逐字一致（含全角引号「」与折行）。
 *
 * 数据形状与 backend/app/api/requirements.py::_serialize 逐字段对齐
 * （requirementApi.ts 的 RequirementEntry）。id 取小整数便于手算游标翻页期望。
 */

import type { RequirementEntry } from '../../services/requirementApi'

export const FIXTURE_PROJECT_ID = '00000000-0000-0000-0000-00000000c732'

/** 逐字原文（含全角引号、半角标点混排、折行 —— 任何规整都会被断言抓到）。 */
export const VERBATIM_MAIN = '【合成需求】纸舟图书馆 Demo 的借阅页必须显示「可借阅」状态，并提供 catalog search。'
export const VERBATIM_QUOTES = '【合成需求】纸舟图书馆 Demo 的借阅按钮先显示「预约登记」，提交后显示「预约已登记」。'
export const VERBATIM_MULTILINE = `【合成需求】纸舟图书馆 Demo 的预约结果分三行展示：
书名「纸月航线」；预约号 DEMO-BOOK-001。
——演示角色 demo-reader`

/**
 * 6 条夹具：3 active（1/3/5）+ superseded 链（2 被 3 取代、4 被 5 取代）+ 1 sunk（6）。
 * supersedes_id 全部指向**更小**的 id（与 POST supersedes_r_id 的"新取代旧"方向一致）。
 */
export const FIXTURE_ENTRIES: RequirementEntry[] = [
  {
    id: 1,
    project_id: FIXTURE_PROJECT_ID,
    r_id: 'R-20261014-01',
    verbatim: VERBATIM_MAIN,
    context: '合成场景：纸舟图书馆 Demo 的书目检索与借阅状态。',
    source: 'user-original',
    supersedes_id: null,
    status: 'active',
    status_note: null,
    occurred_at: '2026-10-14T09:30:00+08:00',
    created_at: '2026-10-14T01:30:00.000000Z',
    updated_at: null,
  },
  {
    id: 2,
    project_id: FIXTURE_PROJECT_ID,
    r_id: 'R-20261014-02',
    verbatim: '【合成需求】纸舟图书馆 Demo 的书目列表先按书名排序。',
    context: '合成场景：纸舟图书馆 Demo 的书目默认排序，旧方案。',
    source: 'user-original',
    supersedes_id: null,
    status: 'superseded',
    status_note: 'superseded by entry:3',
    occurred_at: '2026-10-14T10:00:00+08:00',
    created_at: '2026-10-14T02:00:00.000000Z',
    updated_at: '2026-10-14T02:05:00.000000Z',
  },
  {
    id: 3,
    project_id: FIXTURE_PROJECT_ID,
    r_id: 'R-20261014-03',
    verbatim: '【合成需求】纸舟图书馆 Demo 的书目列表改按上架时间倒序，同日按书名排序。',
    context: '合成场景：纸舟图书馆 Demo 的书目默认排序，取代 entry:2。',
    source: 'ai-suggestion+user-approved',
    supersedes_id: 2,
    status: 'active',
    status_note: null,
    occurred_at: '2026-10-14T10:05:00+08:00',
    created_at: '2026-10-14T02:05:00.000000Z',
    updated_at: null,
  },
  {
    id: 4,
    project_id: FIXTURE_PROJECT_ID,
    r_id: 'R-20261015-01',
    verbatim: VERBATIM_QUOTES,
    context: '合成场景：纸舟图书馆 Demo 的预约按钮文案，旧方案。',
    source: 'user-original',
    supersedes_id: null,
    status: 'superseded',
    status_note: 'superseded by entry:5',
    occurred_at: '2026-10-15T08:00:00+08:00',
    created_at: '2026-10-15T00:00:00.000000Z',
    updated_at: '2026-10-15T00:10:00.000000Z',
  },
  {
    id: 5,
    project_id: FIXTURE_PROJECT_ID,
    r_id: 'R-20261015-02',
    verbatim: VERBATIM_MULTILINE,
    context: '合成场景：纸舟图书馆 Demo 的预约结果扩充为三行展示，取代 entry:4。',
    source: 'user-confirmed-brief',
    supersedes_id: 4,
    status: 'active',
    status_note: null,
    occurred_at: '2026-10-15T08:10:00+08:00',
    created_at: '2026-10-15T00:10:00.000000Z',
    updated_at: null,
  },
  {
    id: 6,
    project_id: FIXTURE_PROJECT_ID,
    r_id: null,
    verbatim: '【合成需求】纸舟图书馆 Demo 的书目卡片增加「漂流书架」分类。',
    context: '合成场景：纸舟图书馆 Demo 的分类方案已取消。',
    source: 'user-original',
    supersedes_id: null,
    status: 'sunk',
    status_note: '合成场景：改为演示标签检索',
    occurred_at: null,
    created_at: '2026-10-13T00:00:00.000000Z',
    updated_at: '2026-10-13T06:00:00.000000Z',
  },
]

/** 各状态的期望计数（过滤断言的期望值，别在测试里现算 —— 现算是循环论证）。 */
export const EXPECTED_COUNTS = {
  all: 6,
  active: 3,
  superseded: 2,
  sunk: 1,
} as const

/** FTS 搜索用例：命中词 → 期望命中的条目 id 集合（按一批 FTS5 的词法手算，可复核）。 */
export const EXPECTED_SEARCH = {
  'catalog search': [1],
  '「预约登记」': [4],
  '不存在的词xyzq': [],
} as const
