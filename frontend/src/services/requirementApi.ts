/**
 * req-ledger 需求真源台账 · 前端 API client + 类型定义（卡 c7324d5e，二批）。
 *
 * **API 唯一真相**（不在此复述语义，只对齐形状）：
 *   backend/app/schemas/requirement.py + backend/app/api/requirements.py
 *   （一批已落库：22fa869 + b7c378d）。
 *
 * 为什么不 import services/api.ts 的共享 axios 实例：
 *   那个实例是模块私有（`const api = axios.create(...)` 未导出），而本卡**只做新文件**
 *   （ProjectsPage.tsx 有在途修复禁碰，api.ts 同理不动）⇒ 这里自建一个最小实例：
 *   同 baseURL（'/api'，走 vite dev 的 `/api` 代理）+ 每请求带 `X-Tridea-Client: ui`
 *   （tridea 契约：浏览器侧显式标 UI 身份，避免 actor 归因歧义）。
 *   本模块**只读**（GET 两个端点）；台账的写端点（POST 追加 / PATCH status）属于
 *   一批 CLI 的职责，二批窗口不提供写入口 —— 想写走 `tridea req add|status`。
 */

import axios, { type AxiosError } from 'axios'
import { withSensitiveToken } from './api'

/** 与后端 `_serialize` 逐字段对齐的需求条目（verbatim **逐字**，前端不 strip 不规整）。 */
export interface RequirementEntry {
  id: number
  project_id: string
  /** R-YYYYMMDD-NN 兼容键，导入期使用；可为 null */
  r_id: string | null
  /** 用户原话逐字 —— 展示层必须原样渲染（pre-wrap），任何 trim/替换都是违规 */
  verbatim: string
  /** 一句话上下文，可为 null */
  context: string | null
  /** user-original | ai-suggestion+user-approved | user-confirmed-brief */
  source: string
  /** 取代者持有：指向被取代条目 id；null = 不取代任何条目 */
  supersedes_id: number | null
  /** active | superseded | sunk */
  status: string
  /** 状态变更留痕备注（如 "superseded by entry:N"），可为 null */
  status_note: string | null
  /** 用户说话时间（ISO 原样字符串，服务端不解析不规整）；可为 null */
  occurred_at: string | null
  created_at: string | null
  updated_at: string | null
}

/** GET /api/projects/{pid}/requirements 的响应（列表查询：status/q/after_id 游标/limit）。 */
export interface RequirementListResponse {
  items: RequirementEntry[]
  /** 满足全部过滤条件的总行数（不受本页截断） */
  total: number
  /** 本页行数 */
  count: number
  /** 有下一页时 = 本页最后一条 id（传回 after_id= 续读）；没有下一页 = null */
  next_after_id: number | null
  limit: number
  /** raw=原样 FTS5 MATCH；phrase=语法错降级短语匹配（可见不静默）；未搜索 = null */
  fts_mode: 'raw' | 'phrase' | null
}

/** GET /api/projects/{pid}/requirements/view 的响应（「当前有效需求」视图，仅 active）。 */
export interface RequirementViewResponse {
  format: 'json' | 'md'
  budget_chars: number
  used_chars: number
  /** 装箱之后还有剩余时 = 最后一条 id（传回 cursor= 续读）；否则 null */
  next_cursor: number | null
  total_active: number
  count: number
  items: RequirementEntry[]
  /** 仅 format=md 时存在 */
  markdown?: string
}

/** 台账状态词表（后端 app.constants.REQ_STATUSES 的前端受控副本）。 */
export const REQ_STATUS_VALUES = ['active', 'superseded', 'sunk'] as const
export type ReqStatus = (typeof REQ_STATUS_VALUES)[number]

/** UI 过滤档位：三态之外再加「全部」（后端 status=all / 缺省同义）。 */
export const REQ_FILTER_VALUES = ['all', ...REQ_STATUS_VALUES] as const
export type ReqFilter = (typeof REQ_FILTER_VALUES)[number]

/** source 词表（后端 app.constants.REQ_SOURCES 的前端受控副本，仅用于徽标文案核对）。 */
export const REQ_SOURCE_VALUES = [
  'user-original',
  'ai-suggestion+user-approved',
  'user-confirmed-brief',
] as const

const reqApi = axios.create({
  baseURL: '/api',
  headers: { 'Content-Type': 'application/json', 'X-Tridea-Client': 'ui' },
})

/* 敏感身份令牌（卡：敏感前端入口）：需求台账的读端点同样**按身份过滤**
   （普通身份连敏感项目是否存在都看不到，见 backend/app/sensitivity.py 的 visible_* 条件）
   ⇒ 有令牌时必须带；否则「特权视角」在这一页会**静默退回普通视图**（不报错、只是看不到），
   那是最难查的一类不一致。只复用令牌助手，不 import 主实例（理由见文件头）。
   未配置令牌时 `withSensitiveToken` 原样返回 ⇒ 请求逐字节不变。 */
reqApi.interceptors.request.use(withSensitiveToken)

export interface ReqListOptions {
  /** active | superseded | sunk | all；缺省 = 全部（与后端一致） */
  status?: ReqFilter
  /** FTS5 全文检索（verbatim+context）；空串/纯空白 = 不搜索 */
  q?: string
  /** 游标：只返回 id 更大的行（「加载更多」续读） */
  after_id?: number
  /** 单页行数（服务端夹 1..PAGE_SIZE_MAX=200） */
  limit?: number
}

/** 把列表查询选项拼装成 query 参数（**纯函数**，可独立测试；q 空白 = 不发 q）。
 *  status=all 不发参数（服务端缺省 = 全部，与显式 all 同义）；q 只在非空白时发。 */
export function buildListParams(opts: ReqListOptions = {}): Record<string, unknown> {
  const params: Record<string, unknown> = {}
  const status = opts.status ?? 'all'
  if (status !== 'all') params.status = status
  const q = (opts.q ?? '').trim()
  if (q) params.q = q
  if (opts.after_id != null) params.after_id = opts.after_id
  if (opts.limit != null) params.limit = opts.limit
  return params
}

/** 列表查询。q 为空白时**不发 q 参数**（服务端 q=None = 不走 FTS）。 */
export async function listRequirements(
  projectId: string,
  opts: ReqListOptions = {},
): Promise<RequirementListResponse> {
  const { data } = await reqApi.get(
    `/projects/${encodeURIComponent(projectId)}/requirements`,
    { params: buildListParams(opts) },
  )
  return data
}

export interface ReqViewOptions {
  /** 预算字符数（服务端 ge=1；整条装箱，条目边界截断） */
  budget_chars?: number
  /** 上次响应的 next_cursor，续读 */
  cursor?: number
  format?: 'json' | 'md'
}

/** 把视图查询选项拼装成 query 参数（**纯函数**，可独立测试；缺省项不占参数位）。 */
export function buildViewParams(opts: ReqViewOptions = {}): Record<string, unknown> {
  const params: Record<string, unknown> = {}
  if (opts.budget_chars != null) params.budget_chars = opts.budget_chars
  if (opts.cursor != null) params.cursor = opts.cursor
  if (opts.format != null) params.format = opts.format
  return params
}

/** 「当前有效需求」视图（仅 active，时间倒序）。 */
export async function requirementsView(
  projectId: string,
  opts: ReqViewOptions = {},
): Promise<RequirementViewResponse> {
  const { data } = await reqApi.get(
    `/projects/${encodeURIComponent(projectId)}/requirements/view`,
    { params: buildViewParams(opts) },
  )
  return data
}

/* ── 错误分类：窗口的三态纪律（「取不到 ≠ 没有」）的机读判据 ───────────────────
 *   - not-found：项目不存在（后端 404）→ 明确告诉用户"项目找不到"，不是空台账
 *   - network：连不上后端（vite 代理拒了 / 后端挂了）→ 服务不可达，不是没有数据
 *   - bad-query：FTS5 语法两条形态都错（后端 422）→ 搜索词问题，可改词重试
 *   - http：其余 HTTP 错误 → 带状态码展示
 * 组件据此渲染**不同的**错误文案；任何一种错误都不得渲染成空态。 */
export type ReqErrorKind = 'not-found' | 'network' | 'bad-query' | 'http'

export interface ReqError {
  kind: ReqErrorKind
  status?: number
  /** 后端 detail（如有），原样透传给 UI 展示 */
  detail?: string
}

export function classifyReqError(err: unknown): ReqError {
  const axErr = err as AxiosError<{ detail?: string }>
  if (axErr?.isAxiosError) {
    const status = axErr.response?.status
    const detail = axErr.response?.data?.detail
    if (status === 404) return { kind: 'not-found', status, detail }
    if (status === 422) return { kind: 'bad-query', status, detail }
    if (status != null) return { kind: 'http', status, detail }
    return { kind: 'network' }
  }
  return { kind: 'http' }
}

/* ── 派生视图（批次 1，只读）──────────────────────────────────────────────
 * GET /api/projects/{pid}/requirements/derived —— 方案 A 归并结果的持久化读取口。
 * claim 只是索引（≤80 字摘要）；详情看 members[].verbatim（后端随组下发，逐字原文）。
 * flags 是「请人看一眼」的队列（conflict/vague/noise），不是裁决结果。 */

export type DerivedFlag = 'conflict' | 'vague' | 'noise'

export interface DerivedMember {
  id: number
  verbatim: string | null
  occurred_at: string | null
  created_at: string | null
  status: string | null
}

export interface DerivedGroup {
  id: number
  group_key: string
  claim: string
  state: string
  relation: string
  flags: DerivedFlag[]
  flag_reason: string | null
  quote: string | null
  quote_literal: boolean | null
  confidence: string
  member_ids: number[]
  members: DerivedMember[]
}

export interface DerivedRunInfo {
  run_id: string
  mode: string
  model: string
  started_at: string | null
  finished_at: string | null
  source_rows: number
  sends: number
  status: string
  imported_at: string | null
}

export interface DerivedViewResponse {
  project: { id: string; name: string }
  run: DerivedRunInfo | null
  state: { last_max_entry_id: number; last_run_id: string | null; updated_at: string | null } | null
  groups: DerivedGroup[]
  totals: { groups: number; entries: number; flagged_groups: number }
}

/** 派生视图（只读；404=项目不存在，按 classifyReqError 分型）。 */
export async function requirementsDerived(projectId: string): Promise<DerivedViewResponse> {
  const { data } = await reqApi.get(
    `/projects/${encodeURIComponent(projectId)}/requirements/derived`,
  )
  return data
}

/* ── 跨项目需复核聚合（卡 c0eec5ac，只读）──────────────────────────────────
 * GET /api/requirements/derived/needs-review —— conflict/vague/noise 旗标组按项目聚合。
 * 选组口径与单项目 /derived 逐字一致 ⇒ counts 四档 == 各项目页过滤计数之和
 * （后端 test_req_needs_review.py 钉死；本模块只是形状对齐，不复述语义）。 */

export type NeedsReviewFlagFilter = 'flagged' | 'conflict' | 'vague' | 'noise'

/** 聚合组卡 = DerivedGroup 全字段 + 项目归属（member id 全库唯一，claim 仍是索引）。 */
export interface NeedsReviewGroup extends DerivedGroup {
  run_id: string
  project_id: string
  project_name: string
  member_count: number
}

export interface NeedsReviewResponse {
  items: NeedsReviewGroup[]
  /** 满足 flag 过滤的总组数（全项目，不受本页截断） */
  total: number
  /** 本页组数 */
  count: number
  page: number
  size: number
  has_more: boolean
  /** 四档 facet（全项目口径）—— 聚合页过滤 chips 的计数来源 */
  counts: { flagged: number; conflict: number; vague: number; noise: number }
  /** 有派生状态的项目数 */
  projects: number
  flag: NeedsReviewFlagFilter
}

export interface NeedsReviewOptions {
  /** flagged（缺省，任何非空旗标）| conflict | vague | noise */
  flag?: NeedsReviewFlagFilter
  /** 页码（1 起，缺省 1） */
  page?: number
  /** 单页组数（缺省 50，上限 200） */
  size?: number
}

/** 把聚合查询选项拼装成 query 参数（**纯函数**；缺省项不占参数位，与后端缺省同义）。 */
export function buildNeedsReviewParams(opts: NeedsReviewOptions = {}): Record<string, unknown> {
  const params: Record<string, unknown> = {}
  if (opts.flag != null) params.flag = opts.flag
  if (opts.page != null) params.page = opts.page
  if (opts.size != null) params.size = opts.size
  return params
}

/** 跨项目需复核聚合队列（只读；错误按 classifyReqError 分型）。 */
export async function requirementsNeedsReview(
  opts: NeedsReviewOptions = {},
): Promise<NeedsReviewResponse> {
  const { data } = await reqApi.get(
    '/requirements/derived/needs-review',
    { params: buildNeedsReviewParams(opts) },
  )
  return data
}
