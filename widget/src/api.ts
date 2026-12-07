/**
 * tridea 挂件的 API 客户端。
 * 契约来源：tridea rules/contract.md —— 走 HTTP API（不碰 db）；写操作 `by` 必传；
 * 分页参数是 size（写 page_size 会被静默忽略回落 50 条）。
 *
 * 与主界面的数据口径对齐：
 *   ① `Task` 包含复核凭据、updated_at、detail 与 evidence 等展示字段；
 *   ② 计数使用 `GET /api/tasks/stats` 的 SQL 结果；`size=200` 限制列表行数，不能代表全库；
 *   ③ 分组按状态，与主界面 services/today.ts 同口径，不再依赖 due_at 的日期分组。
 *      本客户端 Task 接口不包含 due_at，也不使用 todayCount/groupTodayTasks 路径。
 */
export type TaskStatus = 'inbox' | 'planned' | 'doing' | 'done' | 'dropped'

export interface Task {
  id: string
  title: string
  status: TaskStatus
  priority: number
  project_id: string | null
  completed_at: string | null
  updated_at: string | null
  created_at: string | null
  source: string
  detail?: string | null
  owner_hint?: string | null
  done_by?: string | null
  completed_note?: string | null
  /** 完成凭据：`checked_by` 与 `check_method` **齐**才算已复核（缺一 = 复核信息不全）。 */
  checked_by?: string | null
  check_method?: string | null
  checked_at?: string | null
  /** 后端注入的**卡面文案**（单一来源）—— 优先渲染它。 */
  review_state_label?: string | null
  /** 后端注入的复核态（`checked` / `same_source` / …）。 */
  review_state?: string | null
  /** 证据引用（**字符串数组**，前缀约定 `note:` / `doc:` / `commit:` / `file:`）。 */
  evidence?: string[] | null
}

export interface Note {
  id: string
  content: string
  author: string
  tags: string[]
  created_at: string
  consumed_at?: string | null
}

export interface Insight {
  id: string
  kind: string
  title: string
  rationale: string
  /** evidence 元素类型不统一，后端 schema 是 `list[unknown]`：
   *  普通建议可用字符串表示任务/纸条 id，上游检查可用结构化对象
   *  `{type, url, latest_version, checked_at, project_slug}`。
   *  字符串属性访问不抛错（`'x'.type === undefined`），直接读取会静默丢失元信息。
   *  state 过滤不能替代类型检查；一律通过下面的窄化函数取值，不直接读属性。 */
  evidence?: unknown[] | null
  risk_level?: string | null
  effort?: string | null
  state: 'new' | 'adopted' | 'snoozed' | 'dismissed'
  writer: string
  model: string
  confidence: number
  target_project_id: string | null
  created_at: string
  /** 决策时间/人（建议被 adopted/dismissed 时写入）—— 「最近处理过」段按它倒序。 */
  decided_at?: string | null
  decided_by?: string | null
  /** 修订链：修订次数与最近修订者。 */
  revision?: number
  revised_at?: string | null
}

/* ─── evidence 元素窄化────────────────────────────────────────
 * 口径**照主前端** `frontend/src/services/api.ts` 的 `asUpstreamEvidence`（不另造一套）。
 * 为什么必须窄化：后端 schema 是 `list[unknown]`，字符串与对象可以混存。
 * 直接读属性在字符串上不抛，但**静默丢字段** —— 比抛异常更坏（没人会发现）。
 * ⚠️ 判据是「**确实是非数组对象**」：`typeof 'x' === 'string'` ⇒ 一律 null；
 *    `Array.isArray` 也要排除（嵌套数组不是我们认的形状）。
 */
export interface UpstreamEvidence {
  type?: string
  url?: string
  latest_version?: string
  checked_at?: string
  project_slug?: string
}

/** 把 evidence 元素窄化成上游元信息；**不是对象就返回 null**（字符串 id 走这里）。 */
export function asUpstreamEvidence(ev: unknown): UpstreamEvidence | null {
  if (ev == null || typeof ev !== 'object' || Array.isArray(ev)) return null
  const o = ev as Record<string, unknown>
  if (o.type === 'upstream' || o.url != null || o.latest_version != null) return o as UpstreamEvidence
  return null
}

/** 把 evidence 元素窄化成「任意对象」；字符串/空一律 null。用于只关心"有没有结构化字段"的场合。 */
export function asRecordEvidence(ev: unknown): Record<string, unknown> | null {
  if (ev == null || typeof ev !== 'object' || Array.isArray(ev)) return null
  return ev as Record<string, unknown>
}

export interface Project {
  id: string
  name: string
  slug: string
}

/** `GET /api/tasks/stats` —— 全库真值计数（SQL 计数，不受 size 上限截断）。 */
export interface TaskStats {
  by_status: Record<string, number>
  open_total: number
  unchecked_done: { total: number; recent: number; old: number; recent_days: number }
}

const DEFAULT_BASE = 'http://127.0.0.1:8010'
const KEY = 'widget-api-base'

/* ── 写操作令牌─────────────────────────────────────────
 * 与主前端 `WRITE_TOKEN_STORAGE_KEY`**同键名**（`frontend/src/services/api.ts`）。
 * ⚠️ Electron 与浏览器 localStorage **不共享** —— 主界面设置页存下的令牌**不会**
 * 自动出现在挂件里。启用令牌后需在挂件内写入该键，例如 devtools 里执行：
 *     localStorage.setItem('tridea-write-token', '<token>')
 * 取不到该键 ⇒ **不发这个头**（与接闸前逐字节一致；开放模式下服务端本就不看它）。
 * 🚫 绝不把 token 硬编码进源码/构建产物（bundle 里的 token 等于公开的 token）。
 */
const WRITE_TOKEN_STORAGE_KEY = 'tridea-write-token'

export function apiBase(): string {
  return localStorage.getItem(KEY) || DEFAULT_BASE
}
export function setApiBase(v: string): void {
  localStorage.setItem(KEY, v.trim() || DEFAULT_BASE)
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  /* 敏感实例可开 TRIDEA_REQUIRE_READ_TOKEN 让读也要令牌，
     故**所有方法**都带（含 GET）。普通实例后端读路径不看该头 ⇒ 无令牌时逐字节不变。 */
  let token = ''
  try {
    token = (localStorage.getItem(WRITE_TOKEN_STORAGE_KEY) ?? '').trim()
  } catch {
    /* 隐私模式 / 配额满 ⇒ 当未配置（不发头），不能因为存储失败把写操作炸掉 */
  }
  if (token) headers['X-Tridea-Token'] = token
  const res = await fetch(apiBase() + path, {
    ...init,
    headers: { ...headers, ...((init?.headers as Record<string, string> | undefined) ?? {}) },
  })
  if (!res.ok) {
    let detail = `${res.status}`
    try {
      const j = (await res.json()) as { detail?: unknown }
      if (j?.detail) detail = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail)
    } catch {
      /* 响应体非 JSON：保留状态码 */
    }
    throw new Error(detail)
  }
  return (await res.json()) as T
}

const items = <T,>(r: { items?: T[] } | T[]): T[] => (Array.isArray(r) ? r : (r.items ?? []))

export async function health(): Promise<boolean> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 2000)
  try {
    const result = await req<{ status: string; app: string; ready: boolean; db: { state: string } }>(
      '/api/health/ready', { signal: controller.signal },
    )
    return result.app === 'Tridea' && result.ready === true && result.status === 'ok' && result.db?.state === 'ok'
  } finally {
    clearTimeout(timer)
  }
}
/** 列表：可按状态分别取（`size=200` 只是「取回多少行」；**真值计数一律用 `getTaskStats`**）。 */
export const getTasks = (status?: TaskStatus) =>
  req<{ items: Task[] }>(`/api/tasks?size=200${status ? `&status=${status}` : ''}`).then(items<Task>)
/** 真值计数（全库、不受 size 上限截断）—— 四格数字的唯一来源。 */
export const getTaskStats = () => req<TaskStats>('/api/tasks/stats')
export const getNotes = () => req<{ items: Note[] }>('/api/notes?size=200').then(items<Note>)
export const getInsights = () => req<{ items: Insight[] }>('/api/insights?size=200').then(items<Insight>)
export const getProjects = () => req<{ items: Project[] }>('/api/projects?size=200').then(items<Project>)

export const createNote = (content: string) =>
  req<Note>('/api/notes', {
    method: 'POST',
    body: JSON.stringify({ content, author: 'local-user', tags: ['挂件'] }),
  })

export const createTask = (body: {
  title: string
  priority?: number
  project_id?: string | null
}) =>
  req<Task>('/api/tasks', {
    method: 'POST',
    body: JSON.stringify({ status: 'inbox', ...body }),
  })

/* ─────────────────────────────────────────────────────────────
   完成态复核凭据的展示口径 —— **受控副本**。
   源头是主界面 `frontend/src/services/review.ts`。挂件是独立工程，
   使用独立 package.json，不 import 主界面源码，因此保留一份受控副本；
   判据与文案**逐字对齐**，并由 `backend/tests/test_widget_review_parity.py` 机械守住
   （与 `CHECK_METHODS` 的既有做法同款：注释互指 + 机械断言）。
   ───────────────────────────────────────────────────────────── */
export type ReviewState = 'checked' | 'partial' | 'none'

/** 三态判据（与主界面 `services/review.ts::reviewState` 同口径）。 */
export function reviewState(t: { checked_by?: string | null; check_method?: string | null }): ReviewState {
  if (t.checked_by && t.check_method) return 'checked'
  if (t.checked_by || t.check_method) return 'partial'
  return 'none'
}

export function reviewLabel(t: {
  checked_by?: string | null
  check_method?: string | null
  /** 后端是文案的单一来源（与主界面 services/review.ts 同款修法）。 */
  review_state_label?: string | null
}): string {
  // 优先渲染后端注入的 label，使复核状态说明与主界面同源。
  // 旧响应缺少该字段时才回落到本地凭据文案。
  if (t.review_state_label) return t.review_state_label
  switch (reviewState(t)) {
    case 'checked':
      return `已复核 · ${t.check_method} · ${t.checked_by}`
    case 'partial':
      return '复核信息不全'
    default:
      return '未复核'
  }
}

/** 徽标配色：复用既有 chip 类（done=mint / p1=lemon / soft），不新造颜色。 */
export function reviewChipCls(t: { checked_by?: string | null; check_method?: string | null; review_state?: string | null }): string {
  // same_source 优先使用警示色 chip p1，即使复核凭据齐全也不能显示为普通已复核。
  // 该分支与主界面保持同一同源提示口径，独立于 evidence 的存在性判定。
  // 其余情况再按 reviewState 的三态选择配色。
  if (t.review_state === 'same_source') return 'chip p1'
  switch (reviewState(t)) {
    case 'checked':
      return 'chip done'
    case 'partial':
      return 'chip p1'
    default:
      return 'chip soft'
  }
}

export function reviewTitle(t: { checked_by?: string | null; check_method?: string | null; checked_at?: string | null; review_state?: string | null }): string {
  // 同源复核先于凭据齐全的普通复核处理，使 tooltip 与 reviewChipCls 的警示色一致。
  // reviewState 只看 checked_by/check_method，不能单独解释作者自证。
  // 挂件没有主界面的 reviewFaceState（含 checked_unknown_reviewer 等），这里单独处理 same_source。
  if (t.review_state === 'same_source') {
    return `同源复核（作者自证）：复核人 ${t.checked_by} 与实现者是同一个 actor —— 作者自证不算独立复核`
  }
  const state = reviewState(t)
  if (state === 'checked') {
    return `复核：${t.checked_by} · 方法 ${t.check_method}${t.checked_at ? ' · ' + t.checked_at : ''}`
  }
  if (state === 'partial') {
    return `复核信息不全：缺${t.checked_by ? '' : '复核人'}${!t.checked_by && !t.check_method ? '、' : ''}${t.check_method ? '' : '复核方法'}`
  }
  /* ⚠️ 文案**故意与主界面不同**（这是有意的，不是漂移）：
     主界面那条 none 态 tooltip 的末句解释的是**任务页**的计数 ——
     而挂件**没有任务页、也没有那个顶部计数**，照抄会把不适用的解释搬过来。
     ⇒ 挂件只说"缺什么"，不解释主界面的计数规则。
     另：主界面三条 tooltip 文案由 `backend/tests/test_review_tooltip_parity.py` **逐字冻结**
     （只许在 frontend/src/services/review.ts 一处出现）—— 挂件这里保持不同文案，
     那条守卫扫 widget/src 时不会命中 ✓（它抓的正是"搬副本"，本处不是副本）。 */
  return '未复核：完成时未提交复核人与复核方法'
}

/** 复核方法白名单 —— **与前端主界面 `frontend/src/services/api.ts` 同一份值域**，
 *  源头是后端 `constants.CHECK_METHODS`（主界面那条已由
 *  `backend/tests/test_check_methods_parity.py` 机械守住；挂件这份在下面的
 *  `CHECK_METHOD_LABEL` 里给出了中文说明，值域不允许私自增删）。 */
export const CHECK_METHODS = ['test', 'probe', 'dom', 'pixel', 'readback', 'manual'] as const
export type CheckMethod = (typeof CHECK_METHODS)[number]

export const CHECK_METHOD_LABEL: Record<CheckMethod, string> = {
  test: 'test · 自动化测试',
  probe: 'probe · 独立脚本 / 探针',
  dom: 'dom · DOM / 几何断言',
  pixel: 'pixel · 截图 / 像素比对',
  readback: 'readback · 从真实对象读回',
  manual: 'manual · 人工目视',
}

/** 完成卡：done 是唯一入口，note 必填、by 必传（漏传会静默记成 human）。
 *
 *  checked_by/check_method/check_evidence 三个可选字段与主界面同口径透传。
 *  未填写时仍可提交，前端不做硬拦；是否接受由服务端当前规则和
 *  TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK 配置决定，与 DoneNoteModal 保持一致。
 */
export const doneTask = (
  id: string,
  note: string,
  by = 'human',
  creds?: { checked_by?: string | null; check_method?: CheckMethod | '' | null; check_evidence?: string[] | null },
) => {
  const body: Record<string, unknown> = { note, by }
  if (creds?.checked_by) body.checked_by = creds.checked_by
  if (creds?.check_method) body.check_method = creds.check_method
  if (creds?.check_evidence?.length) body.check_evidence = creds.check_evidence
  return req<Task>(`/api/tasks/${id}/done`, {
    method: 'POST',
    body: JSON.stringify(body),
  })
}
