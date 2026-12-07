import axios, { type InternalAxiosRequestConfig } from 'axios'

const API_BASE = '/api'

const api = axios.create({
  baseURL: API_BASE,
  headers: { 'Content-Type': 'application/json' },
})

/* ══════════════════════════════════════════════════════════════════════════════
 * T-58 写操作令牌（X-Tridea-Token）—— 前端只做「钥匙孔」，不做「挂在门上的钥匙」
 * ══════════════════════════════════════════════════════════════════════════════
 *
 * **后端语义**（权威：`backend/app/api/tasks_ext.py::require_write_token`）：
 *   - 服务端未配置 `TRIDEA_TOKEN` → 开放模式，写操作放行；
 *   - 配置了 → 写操作必须带 `X-Tridea-Token` 且值匹配，否则 **401**
 *     （`detail = "Missing or invalid X-Tridea-Token"`）；
 *   - **普通实例读操作免 token**；但**敏感隔离实例（vault）**可开
 *     `TRIDEA_REQUIRE_READ_TOKEN=1`（默认关闭）让 `/api/**` 的 GET/HEAD
 *     也要令牌（`backend/app/read_auth.py`）⇒ 前端**有令牌时读也带头**，否则 vault 页面全 401。
 * CLI 同规则：`agent.json` 有 token 就带、没有就不带，松紧由服务端决定。
 *
 * **前端因此只做三件事**：用户粘贴 → 存本机 `localStorage` → **有令牌时对所有请求带头**
 * （写 + 读都带；普通实例后端读路径完全忽略该头，无副作用）。
 *
 * 🚫 **铁律：绝不把 token 写进构建产物。** 静态 bundle 里的 token 等于发给所有能打开
 * 页面的人（F12 一眼可见），鉴权当场失效。所以本文件里**没有任何** token 的硬编码或
 * 构建期注入路径 —— `import.meta.env.VITE_*` 一个都不用（构建期注入同样会落进 bundle）。
 * 「产物里没有凭据」由构建后的哨兵扫描机械证明，不靠人眼。
 *
 * ✅ **未存 token 时行为逐字不变**：请求拦截器原样 `return config`，不创建 headers 对象、
 * 不改任何字段，未配置令牌时请求维持原有开放模式。这条有两版对照
 * 的机械证据（见 `docs/taskboard/t58-write-token.md`）。
 *
 * ⚠️ 边界如实说明：`localStorage` 是本页既有的"浏览器本地秘密"边界（Chat/Embedding 的
 * API Key 本来就存在 `localStorage` 里），不是本次新引入的信任模型；本卡**不**做任何
 * 越界持久化（不落盘文件、不进 URL、不进 cookie、不进日志）。
 *
 * 📍 **第二层（本文件下方）**：敏感身份令牌 `X-Tridea-Sensitive-Token` 是同一形态的
 * 另一把钥匙孔，但它管的是「看得见什么」（读侧），与写令牌是叠加的两层；两边共享
 * 「用户粘贴 → localStorage → 有值才带头 + 零构建期注入」的全部纪律，**别把它们混成一把**。
 */

/** 本机浏览器保存写令牌的键。 */
export const WRITE_TOKEN_STORAGE_KEY = 'tridea-write-token'
/** 写操作鉴权头名（与后端 `Header(alias="X-Tridea-Token")` 逐字一致）。 */
export const WRITE_TOKEN_HEADER = 'X-Tridea-Token'
/** 需要"把操作者写进请求体"的方法（**只有写**；读操作不带 `by`）。 */
const WRITE_METHODS = new Set(['post', 'put', 'patch', 'delete'])

/* 客户端标识与操作者声明使用独立通道：X-Tridea-Client 标识 UI；
 * by 只随写请求发送，未设置时不注入。项目写请求用 X-Actor，任务写请求用 body.by。
 * 这些声明不等同于服务端身份认证。 */
import { actorHeaderValue } from './actorHeader'

export const CLIENT_HEADER = 'X-Tridea-Client'
export const CLIENT_ID = 'ui'
/** 本机浏览器保存"操作者名"的键（存法与写令牌同一套：localStorage + 订阅广播）。 */
export const OPERATOR_STORAGE_KEY = 'tridea-operator'

/** 读取本机保存的操作者名；空串 = **未设置**（不是 human —— 未设置时请求里不加该字段）。 */
export function getOperator(): string {
  return readStorage(OPERATOR_STORAGE_KEY).trim()
}

/** 保存操作者声明（例如 `agent:demo-maintainer`）。空串 = 清除。 */
export function setOperator(v: string): void {
  writeStorage(OPERATOR_STORAGE_KEY, v.trim())
  notifyWriteTokenChange()
}

/** 清除操作者名 ⇒ 写请求恢复"不带 by"。 */
export function clearOperator(): void {
  writeStorage(OPERATOR_STORAGE_KEY, '')
  notifyWriteTokenChange()
}

/** 写操作被 401 拒绝时给用户看的文案（**可自救**：说清原因 + 指明去哪输入）。 */
export const WRITE_TOKEN_REQUIRED_MSG =
  '服务端要求写操作令牌：本次写入被拒绝（401）。请在「设置 → 接入与令牌」中保存或更换令牌，再重试。'

/** localStorage 可能在隐私模式/配额满时抛异常 —— 一律吞掉并降级为"未配置"。 */
function readStorage(key: string): string {
  try {
    return localStorage.getItem(key) ?? ''
  } catch {
    return ''
  }
}
function writeStorage(key: string, value: string): boolean {
  try {
    if (value) localStorage.setItem(key, value)
    else localStorage.removeItem(key)
    return true
  } catch {
    return false
  }
}

/** 读取本机保存的写令牌；空串 = 未配置。**只读，任何地方都不许打印它的值。** */
export function getWriteToken(): string {
  return readStorage(WRITE_TOKEN_STORAGE_KEY).trim()
}

/** 是否已配置写令牌（UI 只显示这个布尔，不显示值）。 */
export function hasWriteToken(): boolean {
  return getWriteToken().length > 0
}

/** 保存写令牌（用户粘贴的明文，只进 localStorage）。 */
export function setWriteToken(token: string): boolean {
  if (!writeStorage(WRITE_TOKEN_STORAGE_KEY, token.trim())) return false
  notifyWriteTokenChange()
  return true
}

/** 清除成功后，写请求恢复不带本机令牌。 */
export function clearWriteToken(): boolean {
  return setWriteToken('')
}

/* ══════════════════════════════════════════════════════════════════════════════
 * 敏感身份令牌（X-Tridea-Sensitive-Token）—— 第二层「钥匙孔」：这一层管「看得见什么」
 * ══════════════════════════════════════════════════════════════════════════════
 *
 * 后端语义（唯一权威：`backend/app/sensitivity.py`）：
 * 同一实例内按服务端令牌识别身份并过滤敏感数据。
 *   - 请求头 `X-Tridea-Sensitive-Token` **逐字**匹配服务端环境变量 `TRIDEA_SENSITIVE_TOKEN`
 *     ⇒ 特权身份：敏感项目及其子行可见（项目 / 任务 / 纸条 / 需求 / 建议 / 谱系 / 文件 /
 *     活动 / 统计 / 搜索 … 全部读路径按同一判据过滤）；
 *   - 缺失 / 空 / 不匹配 ⇒ **普通视图**：连敏感项目**是否存在**都看不到（列表被过滤，
 *     单行读返回与「不存在」逐字相同的 404）；
 *   - **fail-closed**：服务端没配 `TRIDEA_SENSITIVE_TOKEN` 时**谁都不是特权**
 *     （不是"没配就放行"）⇒ 缺省部署与改动前逐字相同；
 *   - 与写令牌（`X-Tridea-Token`）是**叠加的两层**：一个回答「能不能写」，一个回答
 *     「能不能看见敏感数据」，可由不同 agent 分别持有、互不影响。敏感令牌缺失或错误
 *     **不是**写令牌失效（见下方响应拦截器，两个分支互斥）。
 *
 * **与写令牌的实现差别只有一处**：敏感令牌是**读侧**凭据 —— 不带头就看不到敏感行，
 * 所以**所有方法都带**（含 GET/HEAD；写令牌现在也是所有方法都带，这里只是同一结论）。
 *
 * 🚫 **铁律（与写令牌同一条）：绝不把 token 写进构建产物。** 本文件里**只有**
 * 「用户粘贴的运行期值 → localStorage」这一条路径：没有硬编码、没有 `import.meta.env.VITE_*`
 * 构建期注入（注入同样会落进静态 bundle，F12 一眼可见）、不进 URL / cookie / 日志。
 * 产物里只出现**键名与头名**，不出现任何令牌值 —— 由构建后的哨兵扫描机械证明。
 *
 * ✅ **未存令牌时行为逐字不变**：`withSensitiveToken()` 原样 `return config`，不创建
 * headers 对象、不改任何字段 ⇒ 请求与本次改动前逐字节相同。
 */

/** 本机浏览器保存敏感身份令牌的键。 */
export const SENSITIVE_TOKEN_STORAGE_KEY = 'tridea-sensitive-token'
/** 敏感身份鉴权头名（与后端 `sensitivity.SENSITIVE_TOKEN_HEADER` 逐字一致）。 */
export const SENSITIVE_TOKEN_HEADER = 'X-Tridea-Sensitive-Token'
/** 非特权访问敏感路径时后端的 **403 定值 detail**（后端 `PRIVILEGE_REQUIRED_DETAIL`）。
 *  ⚠️ 后端保证它与具体数据无关（不出现「该项目是敏感项目」这类可探测信息）⇒ 前端也
 *  只能拿它当"需要特权令牌"这一件事的判据，**不得**据此推断目标是否存在。 */
export const SENSITIVE_PRIVILEGE_REQUIRED_DETAIL = 'Sensitive access requires a privileged token'
/** 敏感令牌缺失 / 错误时给用户看的文案（**可自救**：说清原因 + 指明去哪输入 + 不臆断目标存在）。 */
export const SENSITIVE_TOKEN_REQUIRED_MSG =
  '敏感数据需要特权令牌：本次请求被拒绝（403）。请在「设置 → 接入与令牌 → 敏感身份令牌」保存本机令牌后重试；未配置时只能看到普通视图。'

/** 读取本机保存的敏感身份令牌；空串 = 未配置。**只读，任何地方都不许打印它的值。** */
export function getSensitiveToken(): string {
  return readStorage(SENSITIVE_TOKEN_STORAGE_KEY).trim()
}

/** 是否已配置敏感身份令牌（UI 只显示这个布尔 / 掩码，不显示值）。 */
export function hasSensitiveToken(): boolean {
  return getSensitiveToken().length > 0
}

/**
 * 令牌的**显示掩码**：只给「是否已配置 / 前 4 + 后 4 位」，**完整值永不回显**。
 * 短于 12 位时连片段都不显示 —— 否则「前 4 + 后 4」几乎等于把整个值贴出来（等于回显）。
 * ⚠️ 这个函数的返回值**只许进 UI**，不许进日志 / 错误 / 上报。
 */
export function sensitiveTokenHint(): string {
  const token = getSensitiveToken()
  if (!token) return ''
  if (token.length < 12) return '已配置（值较短，不显示片段）'
  return `${token.slice(0, 4)}…${token.slice(-4)}`
}

/** 保存敏感身份令牌（用户粘贴的明文，只进 localStorage）。返回是否写入成功。 */
export function setSensitiveToken(token: string): boolean {
  if (!writeStorage(SENSITIVE_TOKEN_STORAGE_KEY, token.trim())) return false
  notifySensitiveTokenChange()
  return true
}

/** 清除本机敏感身份令牌 ⇒ 之后的请求不再带该头（服务端身份由 env 决定，未改变）。 */
export function clearSensitiveToken(): boolean {
  return setSensitiveToken('')
}

/* ── 极简订阅：同页多组件同步 + 跨标签页同步 ── */
type Listener = () => void
const tokenListeners = new Set<Listener>()
const authRequiredListeners = new Set<Listener>()
let authRequiredPending = false

function notifyWriteTokenChange() {
  tokenListeners.forEach((cb) => cb())
}
export function notifyWriteAuthRequired() {
  authRequiredPending = true
  authRequiredListeners.forEach((cb) => cb())
}

/** 订阅"令牌是否已配置"的变化（保存/清除/其它标签页改动）。返回取消订阅函数。 */
export function subscribeWriteToken(cb: Listener): () => void {
  tokenListeners.add(cb)
  return () => tokenListeners.delete(cb)
}

/** 订阅"某个写操作刚被 401 拒绝"的广播（用于全局自助提示条）。返回取消订阅函数。 */
export function subscribeWriteAuthRequired(cb: Listener): () => void {
  authRequiredListeners.add(cb)
  return () => authRequiredListeners.delete(cb)
}

/** 取走"刚发生过写鉴权失败"的待处理标记（取一次即清，避免重复弹）。 */
export function consumeWriteAuthRequired(): boolean {
  const v = authRequiredPending
  authRequiredPending = false
  return v
}

/* ── 敏感身份令牌的订阅（与写令牌**同一套机制**：同页广播 + 跨标签页 storage 同步） ──
 * 为什么要"令牌变了"的通知：头是**每次请求现取**的，但页面已经取到的数据不会自己变
 * ⇒ 保存/清除后必须让调用方知道"该重新取数了"。设置页据此同步状态并触发整页重载
 * （见 SettingsPage 的 scheduleSensitiveReload）；其他入口也可以订阅同一个广播，
 * 不必各自轮询 localStorage。 */
const sensitiveTokenListeners = new Set<Listener>()

function notifySensitiveTokenChange() {
  sensitiveTokenListeners.forEach((cb) => cb())
}

/** 订阅"敏感身份令牌是否已配置"的变化（保存/清除/其它标签页改动）。返回取消订阅函数。 */
export function subscribeSensitiveToken(cb: Listener): () => void {
  sensitiveTokenListeners.add(cb)
  return () => sensitiveTokenListeners.delete(cb)
}

if (typeof window !== 'undefined') {
  // 别的标签页改了令牌 → 本页状态跟着变（storage 事件只在"其它"文档触发，正好）
  window.addEventListener('storage', (e) => {
    if (e.key === WRITE_TOKEN_STORAGE_KEY || e.key === null) notifyWriteTokenChange()
    if (e.key === SENSITIVE_TOKEN_STORAGE_KEY || e.key === null) notifySensitiveTokenChange()
  })
}

/**
 * 把敏感身份令牌附到**任意** axios 请求 config 上（三个 axios 实例共用同一实现）。
 *
 * 为什么必须共用而不是只在主实例写一遍：`requirementApi.ts`（需求台账）与
 * `workMonitorApi.ts`（工作队列监控）各有自己的**模块私有** axios 实例，而它们的读端点
 * 同样按身份过滤（`backend/app/sensitivity.py` 的 `visible_*` 条件）——只给主实例带头，
 * 会让「特权视角」在这两个页面上**静默退回普通视图**（看不到敏感数据、也不报错，
 * 是最难查的一类不一致）。
 *
 * 未配置令牌 ⇒ **原样返回**：不创建 headers 对象、不改任何字段，请求逐字节不变。
 * ⚠️ 断言值只进请求头，不许进日志 / URL / 请求体。
 */
export function withSensitiveToken(config: InternalAxiosRequestConfig): InternalAxiosRequestConfig {
  const token = getSensitiveToken()
  if (!token) return config // ← 未配置：原样返回（**一字不加**）
  /* 敏感令牌是**读侧**凭据 ⇒ 所有方法都带（含 GET/HEAD）。只有"已保存令牌"时才走到这里。 */
  const headers = config.headers ?? {}
  // 与写令牌拦截器同一写法：AxiosHeaders 走 `set()`，普通对象退回直接赋值（两法等价，
  // 选 `set()` 只为它走登记/归一路径；别把它当成"直接赋值会丢头"的 bug 修复，见上方注释）。
  const set = (headers as { set?: (k: string, v: string) => void }).set
  if (typeof set === 'function') set.call(headers, SENSITIVE_TOKEN_HEADER, token)
  else (headers as Record<string, string>)[SENSITIVE_TOKEN_HEADER] = token
  config.headers = headers
  return config
}

/* ── 请求拦截：**只有写方法、且确实存了令牌**时才加头 ── */
/* 客户端标识 + 操作者身份（独立拦截器：上面那条令牌拦截在"未配置令牌"时会提前 return，
   所以新头不能塞进去）。三条硬纪律：① 客户端头**每请求都带**；② `by` **只进写请求体**；
   ③ 未设置操作者 ⇒ **连字段都不加**（零行为变化，探针逐字节对照守）。 */
api.interceptors.request.use((config) => {
  const headers = config.headers ?? {}
  const set = (headers as { set?: (k: string, v: string) => void }).set
  if (typeof set === 'function') set.call(headers, CLIENT_HEADER, CLIENT_ID)
  else (headers as Record<string, string>)[CLIENT_HEADER] = CLIENT_ID
  config.headers = headers

  const operator = getOperator()
  if (!operator) return config                    // ← 未设置：原样返回（**不加 by**）
  const method = String(config.method ?? 'get').toLowerCase()
  if (!WRITE_METHODS.has(method)) return config   // ← 读操作绝不带 by
  /* 建卡（`POST /tasks`）不注入 `by`，身份通道使用 `source`。
     TaskCreate 采用 `extra="forbid"`，额外传入 `by` 会触发 422。
     改卡、状态、归属、优先级与步骤等其它写请求仍按原规则带 `by`。 */
  const url = String(config.url ?? '')
  const pathOnly = url.split('?')[0]
  // 设置审计只接受服务端令牌绑定的身份，不提交浏览器自报的 by。
  if (method === 'put' && pathOnly === '/settings/schedule') return config
  /* 项目写（POST /projects、PATCH /projects/{id}、归档 = PATCH status）：
     身份走 **X-Actor 头**，且**不往 body 塞 by**（extra="forbid" ⇒ 塞了直接 422）。 */
  if (/(^|\/)projects(\/|$)/.test(pathOnly)) {
    const actor = actorHeaderValue(operator)
    if (actor) {
      const h = config.headers ?? {}
      const setH = (h as { set?: (k: string, v: string) => void }).set
      if (typeof setH === 'function') setH.call(h, 'X-Actor', actor)
      else (h as Record<string, string>)['X-Actor'] = actor
      config.headers = h
    }
    return config
  }
  if (method === 'post' && /(^|\/)tasks\/?$/.test(pathOnly)) return config
  const body = config.data
  if (body == null) return config                 // 无 body 的写（如 delete）不带
  try {
    if (typeof body === 'string') {
      const obj = JSON.parse(body)
      if (obj && typeof obj === 'object' && !('by' in obj)) obj.by = operator
      config.data = JSON.stringify(obj)
    } else if (typeof body === 'object' && !('by' in (body as Record<string, unknown>))) {
      ;(body as Record<string, unknown>).by = operator
    }
  } catch {
    /* body 不是 JSON（比如 FormData）⇒ 不动它：宁可少带身份，也不许把请求体改坏 */
  }
  return config
})

api.interceptors.request.use((config) => {
  const token = getWriteToken()
  if (!token) return config // ← 未配置：原样返回，请求逐字节不变
  /* **所有方法都带**（含 GET/HEAD）。理由：敏感 vault 实例可开
     `TRIDEA_REQUIRE_READ_TOKEN`（默认关闭）让读也要令牌；普通实例的后端读路径
     根本不看这个头 ⇒ 对普通用户零副作用。只在"已保存令牌"时才走到这里。 */
  const headers = config.headers ?? {}
  // 这里用 AxiosHeaders 的 `set()`（axios v1 的 headers 是该实例），普通对象时退回直接赋值。
  // ⚠️ 注意：**这不是"直接赋值会丢头"的修复** —— 实测两种写法都会上线（AxiosHeaders.toJSON()
  // 遍历自有属性，两者都算）。选 `set()` 只为它走登记/归一路径（同名字段大小写不同时不至于各留
  // 一份），语义更严格。两种写法的等价性有负向对照守住（探针 N1~N4），别把它当成 bug 修复改写。
  const set = (headers as { set?: (k: string, v: string) => void }).set
  if (typeof set === 'function') set.call(headers, WRITE_TOKEN_HEADER, token)
  else (headers as Record<string, string>)[WRITE_TOKEN_HEADER] = token
  config.headers = headers
  return config
})

/* ── 敏感身份令牌：**所有方法都带**（读侧凭据；未配置 ⇒ 原样返回，请求逐字节不变） ── */
api.interceptors.request.use(withSensitiveToken)

/* ── 响应拦截：写操作 401 时把文案换成**可自救**的，并广播给全局提示条 ──
 * 只碰「写方法 + 401」这一格：403 / 422 等照旧语义，不与本卡混。
 * 改写 `response.data.detail` 是为了让**既有页面**（它们统一读 `e.response.data.detail`）
 * 不改一行代码就能显示可自救的文案；额外挂 `isWriteTokenRequired` 供需要区分的调用方使用。
 *
 * ⚠️ **敏感身份令牌的错误 ≠ 写令牌失效**（本卡新增）：非特权访问敏感路径时后端回
 * **403 + 定值 detail** `Sensitive access requires a privileged token`
 * （`backend/app/sensitivity.py::PRIVILEGE_REQUIRED_DETAIL`，与具体数据无关：
 * 它不透露目标是否存在，前端也不得据此推断）。处理口径：
 *   ① **不触发**写令牌的全局引导条 —— 那条只认「写方法 + 401」，且下面加了显式互斥守卫；
 *   ② 不被改写成写令牌文案：单独接住并换成**独立**的自救文案（指向敏感令牌输入框）；
 *   ③ 只打 `isSensitivePrivilegeRequired` 标记，语义不变（页面统一读 detail 即可显示）。
 * 两个分支状态码互斥（403 vs 401），先判敏感 403 再判写 401，顺序即"绝不互相覆盖"的保证。
 */
api.interceptors.response.use(
  (res) => res,
  (error) => {
    const status = error?.response?.status
    const data = error?.response?.data
    const detail = data && typeof data === 'object' ? data.detail : undefined
    // ① 敏感特权错误（403 定值）：独立文案 + 独立标记。
    if (status === 403 && detail === SENSITIVE_PRIVILEGE_REQUIRED_DETAIL) {
      error.isSensitivePrivilegeRequired = true
      error.userMessage = SENSITIVE_TOKEN_REQUIRED_MSG
      data.detail = SENSITIVE_TOKEN_REQUIRED_MSG
    }
    const method = String(error?.config?.method ?? '').toLowerCase()
    // ② 写令牌失效（写方法 + 401）：T-58 行为逐字保留；显式排除敏感分支，防将来误扩。
    if (status === 401 && WRITE_METHODS.has(method) && !error?.isSensitivePrivilegeRequired) {
      error.isWriteTokenRequired = true
      error.userMessage = WRITE_TOKEN_REQUIRED_MSG
      if (data && typeof data === 'object') data.detail = WRITE_TOKEN_REQUIRED_MSG
      notifyWriteAuthRequired()
    }
    return Promise.reject(error)
  },
)

export interface Note {
  id: string
  content: string
  author: string
  tags: string[]
  embedding_status: 'missing' | 'pending' | 'processing' | 'ready' | 'failed' | 'inactive'
  embedding_content_hash: string | null
  embedding_error: string | null
  is_active: boolean
  // WS-T1：问题纸条具有独立生命周期，普通纸条保持原有形状。
  // kind=note 时 status 恒 null（普通纸条没有生命周期）；kind=issue 时 status 必填。
  /** 'note' = 普通纸条；'issue' = 挂账的问题（按项目累计回看） */
  kind: string
  /** 'open' | 'working' | 'fixed' | 'wontfix'；普通纸条恒 null */
  status: string | null
  /** T-44 消费闭环：非空 = 已沉淀（所有行动路径终态），不再参与新的建议/任务；融合与搜索不受限 */
  consumed_at: string | null
  consumed_reason: string | null
  // T-52 纸条归属：外部 agent（附带人工）判断后由后端写回；5 个字段都可为 null（未判断/未归属）
  /** 归属项目 id（null = 未归属） */
  project_id: string | null
  /** 优先级 0=P0 最高 … 3=P3 最低 */
  priority: number | null
  /** 判断置信度 0-1 */
  judge_confidence: number | null
  /** 判断者："human" | "agent:<name>" */
  judged_by: string | null
  /** 判断时间（ISO） */
  judged_at: string | null
  created_at: string
  updated_at: string
}

export type ProjectStatus = 'active' | 'developing' | 'stable' | 'idle' | 'blocked' | 'archived'
export type TaskStatus = 'inbox' | 'planned' | 'doing' | 'done' | 'dropped'

export interface Project {
  id: string
  name: string
  slug: string
  repo_path: string | null
  status: ProjectStatus
  completion: number
  tech_stack: string[]
  direction: string | null
  pain_points: string | null
  last_activity_at: string | null
  last_review_at: string | null
  tags: string[]
  // T-33：项目锁 + 上游跟踪
  is_locked: boolean
  upstream_url: string | null
  upstream_latest_version: string | null
  upstream_known_version: string | null
  upstream_checked_at: string | null
  /** 派生：latest 有值 且 != known（后端算好，前端直接用；加锁恒 false） */
  upstream_has_update: boolean
  // T-33b：任务统计（完成度环自动推导用；无任务时 completion_derived 为 null）
  task_total: number
  task_done: number
  completion_derived: number | null
  /** 由 last_incident_at 推算；无事故 ⇒ null。 */
  stability_days_derived: number | null
  /** 该项目最近一次 activity（从 activity_log join 出来）。 */
  last_activity_at_derived: string | null
  stability_days: number | null
  created_at: string
  updated_at: string
}

/** 后端注入的完成态复核状态（与 review.ts 的 ReviewState **不是**同一个东西，见该文件注释）。 */
export type ReviewStateFromApi = 'none' | 'unchecked' | 'partial' | 'same_source' | 'checked'

export interface Task {
  id: string
  title: string
  detail: string
  project_id: string | null
  status: TaskStatus
  priority: number // DB 存 int 0-3，显示层映射 P0-P3
  estimate_hours: number | null
  due_at: string | null
  planned_at: string | null
  depends_on: string[]
  source: string
  evidence: unknown[]
  risk: string
  risk_level: string
  completed_at: string | null
  /** T-35：完成备注（原型铁律：完成必带 note，空标记被拒绝） */
  completed_note?: string
  /** 完成者：human 人工标记 / agent:xxx 认领完成 */
  done_by?: string | null
  /** T-54：复核人（human | agent:<name>；结算时随 done 提交，缺省 = 未复核） */
  checked_by?: string | null
  /** T-54：复核方法（test|probe|dom|pixel|readback|manual） */
  check_method?: string | null
  /** T-54：复核时间（服务端落库） */
  checked_at?: string | null
  /** 卡级归属（human | agent:<name> | env:<machine>；null=未指定） */
  owner_hint?: string | null
  /** 写作用域（advisory 列表；空=无约束） */
  write_scopes?: string[] | null
  /** doing 卡的写作用域冲突对（后端注入；仅 doing 卡非空） */
  scope_conflicts?: { task_id: string; title: string; scopes: string[] }[]
  /** T-51：步骤进度摘要（后端注入；total===0 时前端隐藏进度条） */
  step_summary?: StepSummary
  /** 完成态复核的后端派生状态，由响应注入，不是持久化字段。
   *  取值 none | unchecked | partial | same_source | checked，展示规则见 review.ts。 */
  review_state?: ReviewStateFromApi
  review_state_label?: string
  /** ready 消费面（接缝契约，键名与后端 TaskResponse 逐字一致）：
   *  waiting_on：human=等拍板、condition=等条件；非 null 时该卡**不在 ready 集合**
   *  （解除 = PATCH waiting_on=null 或 CLI --wait none）。后端默认 null。 */
  waiting_on?: string | null
  /** ready 消费面：与该卡同项目/语义相近的 open 卡（相似度检索，后端注入；
   *  默认 []。ratio ∈ [0,1]，越大越相近）。 */
  similar_open?: { id: string; title: string; ratio: number }[]
  created_at: string
  updated_at: string
}

// T-51：任务步骤（task_steps 表，AI-first 结构化进度）
export interface StepSummary {
  done: number
  in_progress: number
  pending: number
  failed: number
  total: number
}

export type TaskStepStatus = 'pending' | 'in_progress' | 'done' | 'failed'

export interface TaskStep {
  id: string
  task_id: string
  seq: number
  title: string
  status: TaskStepStatus
  assignee?: string | null
  started_at?: string | null
  completed_at?: string | null
  created_at: string
}

export interface Combo {
  id: string
  content: string
  content_en: string
  parent_ids: string[]
  combo_level: number
  value_score: number
  combo_type: string
  source: string
  is_active: boolean
  stale_reason: string | null
  source_job_id: string | null
  created_at: string
  category: string
  practicality_score: number
  tags: string[]
  score_breakdown: Record<string, number>
  score_version: number
  rescore_status: 'pending' | 'success' | 'failed'
  rescored_at: string | null
}

export interface AppSpec {
  id: string
  combo_id: string | null
  name: string
  spec_markdown: string
  doc_path: string | null
  feasibility_score: number
  verified_sources: string[]
  status: string
  created_at: string
  attempt_count: number
  attempt_history: Array<{round: number; score: number; issues: string[]}>
  search_engine_used: string
  improvement_notes: string
  user_prompt: string
  thread_id: string
  parent_spec_id: string | null
  source_job_id: string | null
  /** T-48（P4-1）：归属项目 id（null = 无归属的记录型方案） */
  project_id: string | null
  truncated?: boolean  // v2.6: LLM 输出被 max_tokens 截断
  role: string  // v2.6: 生成角色
  open_fusion_used: boolean
  external_concepts: Array<{
    name: string
    kind: string
    purpose: string
    registry?: string
    verified?: boolean
  }>
  total_input_tokens: number
  total_output_tokens: number
  estimated_cost_usd: number | null
}

/** 列表页摘要项（S7 残留修复）：GET /api/ai/specs 的 items 不再含 spec_markdown 全文，
 *  只含后端产出的 summary 纯文本；完整原文经 getSpec(id) 详情接口获取。 */
export interface AppSpecListItem {
  id: string
  combo_id: string | null
  name: string
  summary: string
  doc_path: string | null
  feasibility_score: number
  status: string
  created_at: string
  attempt_count: number
  user_prompt: string
  thread_id: string
  parent_spec_id: string | null
  project_id: string | null
  role: string
  truncated?: boolean
}

export type JobStatus = 'queued' | 'running' | 'cancel_requested' | 'succeeded' | 'failed' | 'cancelled'

export interface Job {
  id: string
  job_type: string
  status: JobStatus
  progress: number
  stage: string
  result: {
    result_type?: string
    result_id?: string
    summary?: string
    rounds_used?: number
    truncated?: boolean
    comparison?: { prev_score: number; new_score: number; verdict: 'improved' | 'degraded' | 'kept' }
  }
  result_type: string | null
  result_id: string | null
  error_code: string | null
  error_message: string | null
  attempt: number
  max_attempts: number
  cancel_requested_at: string | null
  created_at: string
  updated_at: string
  started_at: string | null
  finished_at: string | null
}

export interface JobAccepted {
  job_id: string
  status: JobStatus
}

export interface AppSpecThreadItem {
  id: string
  name: string
  feasibility_score: number
  status: string
  created_at: string
  user_prompt: string
  parent_spec_id: string | null
  is_current: boolean
}

export interface ListResponse<T> {
  items: T[]
  total: number
}

export interface ChatConfig {
  chat_base_url: string
  chat_api_key: string
  chat_model: string
}

export interface EmbedConfig {
  embed_base_url: string
  embed_api_key: string
  embed_model: string
}

const STORAGE_KEY = 'tridea_settings'
let pendingScheduleCache: string | null = null
let persistedSettings: ScheduleConfig | null = null
let persistedSettingsRequest: Promise<ScheduleConfig> | null = null

export function readScheduleBrowserCache(): string {
  return pendingScheduleCache ?? readStorage(STORAGE_KEY)
}

/** Only call after the server accepted the settings. Keep the cache usable for this tab if disk storage fails. */
export function saveScheduleBrowserCache(settings: object): boolean {
  pendingScheduleCache = JSON.stringify(settings)
  return retryScheduleBrowserCache()
}

export function hasPendingScheduleBrowserCache(): boolean {
  return pendingScheduleCache !== null
}

export function retryScheduleBrowserCache(): boolean {
  if (pendingScheduleCache === null) return true
  if (!writeStorage(STORAGE_KEY, pendingScheduleCache)) return false
  pendingScheduleCache = null
  return true
}

function getSettings(): any {
  try {
    return JSON.parse(readScheduleBrowserCache() || '{}')
  } catch {
    return {}
  }
}

async function ensurePersistedSettings(): Promise<void> {
  if (persistedSettings) return
  if (!persistedSettingsRequest) {
    persistedSettingsRequest = api.get('/settings/schedule').then(({ data }) => data)
  }
  persistedSettings = await persistedSettingsRequest
}

export function getChatConfig(): ChatConfig {
  const s = getSettings()
  // v3.0: fallback 与 SettingsPage.defaultSettings 对齐(原来是 openai,首次打开未点保存时不一致)
  return {
    chat_base_url: persistedSettings?.chat_base_url || s.chatBaseUrl || s.baseUrl || 'https://api.siliconflow.cn/v1',
    chat_api_key: persistedSettings?.chat_api_key || s.chatApiKey || s.apiKey || '',
    chat_model: persistedSettings?.chat_model || s.chatModel || s.model || 'deepseek-ai/DeepSeek-V3',
  }
}

export function getEmbedConfig(): EmbedConfig {
  const s = getSettings()
  const baseUrl = persistedSettings?.embed_base_url || s.embedBaseUrl || s.chatBaseUrl || s.baseUrl || 'https://api.siliconflow.cn/v1'
  const isOpenAI = baseUrl.includes('openai.com')
  return {
    embed_base_url: baseUrl,
    embed_api_key: persistedSettings?.embed_api_key || s.embedApiKey || s.chatApiKey || s.apiKey || '',
    // v3.0: 非 OpenAI 时 fallback 'BAAI/bge-m3'(原 '' 会导致后台 embed 静默失败)
    embed_model: persistedSettings?.embed_model || s.embedModel || (isOpenAI ? 'text-embedding-3-small' : 'BAAI/bge-m3'),
  }
}

/**
 * T-52：纸条列表新增可选筛选（第三参对象，向后兼容——既有 getNotes() / getNotes(1, 100) 调用不变）：
 *   unjudged=true → 只取未归属（project_id 为空）的纸条；project=<项目 id> → 只取该项目下的纸条。
 *   kind=issue/note / status=open|working|fixed|wontfix → WS-T1 冻结契约。
 *   status_in=open,working → 多值筛：墙的未修/已修两视图一次取全。
 *   不传任一项时请求参数与老版本完全一致。
 */
export async function getNotes(
  page = 1,
  size = 50,
  opts: { unjudged?: boolean; project?: string; kind?: string; status?: string; status_in?: string } = {},
): Promise<ListResponse<Note>> {
  const params: Record<string, unknown> = { page, size }
  if (opts.unjudged) params.unjudged = true
  if (opts.project) params.project = opts.project
  if (opts.kind) params.kind = opts.kind
  if (opts.status) params.status = opts.status
  if (opts.status_in) params.status_in = opts.status_in
  const { data } = await api.get('/notes', { params })
  return data
}

/**
 * 2026-10-21：按项目累计（issues）—— **后端 SQL 聚合的全库真值**。
 * 为什么不复用 `getNotes` 的前端分组：那只统计本页已加载的 50 条，翻页会漂移，
 * 按项目累计必须使用全库口径，不能将本页已加载的行数冒充累计总数。
 */
export async function getNotesSummary(
  opts: { kind?: string; project?: string } = {},
): Promise<{
  kind: string
  total: number
  items: { project_id: string | null; open: number; fixed: number; other: number; total: number }[]
}> {
  const params: Record<string, unknown> = {}
  if (opts.kind) params.kind = opts.kind
  if (opts.project) params.project = opts.project
  const { data } = await api.get('/notes/summary', { params })
  return data
}

// ---- WS-G：issue 存量索引（Hindsight 机械索引 · 只读）------------------------
// 与后端共享查询契约：GET /api/issues，可选 ?status= / ?project=（AND）。
// ⚠️ **文件缺失/解析失败是 503**（不是 200 空列表）⇒ 这里必须让异常抛给调用方，
//    由 UI 显示「存量不可用」；**绝不在客户端把 503 兜成空数组**（那等于把
//    "取不到"说成"没有"，正是本仓反复消灭的假空态家族）。

export interface IssueIndexRow {
  id: string
  status: string
  count: number
  first: string
  last: string
  projects: string[]
  summary: string
}

export interface IssueIndexProject {
  project: string
  total: number
  open: number
}

export interface IssueIndex {
  generated_at: string
  memories: number
  iss_total: number
  by_status: Record<string, number>
  by_project: IssueIndexProject[]
  rows: IssueIndexRow[]
  refs: Record<string, string[]>
  /** now − generated_at（秒）—— 前端据此提示"索引多久没更新"；
   *  解析失败时后端返回 **null**（不是 0）。null 必须显示「新鲜度未知」，
   *  绝不能 Math.floor(null/3600)=0 说成"刚刷新"（2026-10-26 B2）。 */
  stale_seconds: number | null
}

export async function getIssueIndex(
  opts: { status?: string; project?: string } = {},
): Promise<IssueIndex> {
  const params: Record<string, unknown> = {}
  if (opts.status) params.status = opts.status
  if (opts.project) params.project = opts.project
  const { data } = await api.get('/issues', { params })
  return data
}

export async function createNote(content: string, author = 'anonymous', tags: string[] = []): Promise<Note> {
  await ensurePersistedSettings()
  const chat = getChatConfig()
  const embed = getEmbedConfig()
  const s = getSettings()
  const { data } = await api.post('/notes', {
    content,
    author,
    tags,
    ...chat,
    ...embed,
    auto_combo_similarity_threshold: persistedSettings?.combo_threshold ?? s.comboThreshold ?? undefined,
    auto_combo_dedup_threshold: persistedSettings?.merge_threshold ?? s.mergeThreshold ?? undefined,
    auto_combo_top_k: persistedSettings?.auto_combo_top_k ?? s.autoComboTopK ?? undefined,
    auto_combo_value_threshold: persistedSettings?.auto_combo_value_threshold ?? s.autoComboValueThreshold ?? undefined,
    auto_combo_max_per_note: persistedSettings?.auto_combo_max_per_note ?? s.autoComboMaxPerNote ?? undefined,
  })
  return data
}

export async function updateNote(id: string, data: { content?: string; author?: string; tags?: string[] }): Promise<Note> {
  await ensurePersistedSettings()
  const s = getSettings()
  const { data: updated } = await api.patch(`/notes/${id}`, {
    ...data,
    ...getChatConfig(),
    ...getEmbedConfig(),
    auto_combo_similarity_threshold: persistedSettings?.combo_threshold ?? s.comboThreshold ?? undefined,
    auto_combo_dedup_threshold: persistedSettings?.merge_threshold ?? s.mergeThreshold ?? undefined,
    auto_combo_top_k: persistedSettings?.auto_combo_top_k ?? s.autoComboTopK ?? undefined,
    auto_combo_value_threshold: persistedSettings?.auto_combo_value_threshold ?? s.autoComboValueThreshold ?? undefined,
    auto_combo_max_per_note: persistedSettings?.auto_combo_max_per_note ?? s.autoComboMaxPerNote ?? undefined,
  })
  return updated
}

export async function deleteNote(id: string): Promise<void> {
  await api.delete(`/notes/${id}`)
}

/** T-52 批量归属写入的单条（confidence 0-1 → 后端 judge_confidence；project_id/priority 省略即不改该项） */
export interface NoteJudgeItem {
  note_id: string
  project_id?: string | null
  priority?: number | null
  confidence?: number | null
}

/** T-52 批量归属写入结果；skipped[].reason ∈ not_found | inactive | project_not_found | low_confidence | already_assigned */
export interface NoteJudgeResult {
  updated: string[]
  skipped: { note_id: string; reason: string }[]
  total: number
}

/**
 * UI 当前不提供批量归属入口，保留类型化客户端契约供相应调用方使用。
 *
 * 能力**可达**：CLI 侧有对应命令 `note judge --by <actor> --id <note_id> | --file <json>`（端点也一直在）。
 * 这里保留它是因为：① 类型化的请求/响应契约有独立价值（将来做 UI 时直接用，不必重推形状）；
 * ② 删掉它并不会让"能力消失"，只会让**下一次**要用的人重新推一遍参数形状。
 *
 * 为什么 UI 不做：批量归属判定是**运营动作**，按 §2.3 的取舍本轮不占 UI 位；单条改归属另有 UI 入口。
 *
 * 判据（可复跑）：`grep -rn "<本函数名>" frontend/src` 命中**只有本文件**；
 * 而 `tridea note judge --by <actor> --id <note_id> | --file <json> --help` 有输出 ⇒ 能力在 CLI 上可达。
 */
/**
 * T-52 批量写归属（外部 agent 走 CLI/cron，人工判断也复用）：POST /api/notes/judge。
 * onlyUnassigned=true（默认）时后端跳过已有归属的纸条，跳过项在 skipped 里带 reason=already_assigned。
 */
export async function judgeNotes(items: NoteJudgeItem[], by: string, onlyUnassigned = true): Promise<NoteJudgeResult> {
  const { data } = await api.post('/notes/judge', { items, by, only_unassigned: onlyUnassigned })
  return data
}

/**
 * T-52 单条改归属：PATCH /api/notes/{id} 透传 project_id / priority / judged_by + force。
 * 后端闸门（此处只透传，不做前置拦截，交给调用方处理 409/422）：
 *   纸条已有归属时再改 → 必须 force=true 且 judged_by="human"，否则 409（detail 中文说明）；
 *   force=true 但 judged_by 非 "human" → 422。
 * 本卡不加人工改写入口（§2.3 排除），仅供后续卡/脚本复用。
 */
export async function updateNoteAttribution(
  id: string,
  patch: { project_id?: string | null; priority?: number | null; judged_by?: string },
  force = false,
): Promise<Note> {
  const { data } = await api.patch('/notes/' + id, { ...patch, force })
  return data
}

// ---- v4 P1: projects / tasks (taskboard) ----

export async function getProjects(params: {
  page?: number
  size?: number
  status?: string
  q?: string
} = {}): Promise<ListResponse<Project>> {
  const { data } = await api.get('/projects', { params })
  return data
}

export async function createProject(body: {
  name: string
  slug?: string
  repo_path?: string
  status?: ProjectStatus
  completion?: number
  tech_stack?: string[]
  direction?: string
  pain_points?: string
  tags?: string[]
}): Promise<Project> {
  const { data } = await api.post('/projects', body)
  return data
}

export async function updateProject(
  id: string,
  body: {
    name?: string
    slug?: string
    repo_path?: string | null
    status?: ProjectStatus
    completion?: number
    tech_stack?: string[]
    direction?: string | null
    pain_points?: string | null
    tags?: string[]
    // T-33
    is_locked?: boolean
    upstream_url?: string | null
    upstream_known_version?: string | null
  },
): Promise<Project> {
  const { data } = await api.patch(`/projects/${id}`, body)
  return data
}

/** 后端权威计数（`GET /api/tasks/stats`）。
 *  为什么必须用它而不是"拉到的行数"：`PAGE_SIZE_MAX=200` 会夹 `size`，前端拿到的永远可能是**本页**。
 *  `by_status` = **全库**按状态计数；`unchecked_done` = 未复核完成卡的全库分层。
 *  ⚠️ **口径**：`unchecked_done.recent` 是**滚动 `now − recent_days`**（不是"近 N 个自然日"）⇒
 *     边界日与自然日口径可能差 1。本页只认这一个源（单一真相），差异在 tooltip 里显式写明。 */
export interface TaskStats {
  by_status: Record<string, number>
  open_total: number
  unchecked_done: {
    total: number; recent: number; old: number; recent_days: number
    /* 按**政策分界**再拆两桶。完成凭据三列由 T-54 迁移 338 引入，
       `policy_since` = 该迁移的 applied_at（数据驱动，不是写死日期）。
       `pre_policy` = 政策上线前的历史完成卡（没有凭据是**必然**，不是有人漏了复核）；
       **`post_policy` 才是真缺口** —— 界面该盯的是它。pre + post == total。 */
    pre_policy: number
    post_policy: number
    policy_since: string | null
  }
}

export async function getTaskStats(recentDays?: number): Promise<TaskStats> {
  const { data } = await api.get('/tasks/stats', {
    params: recentDays === undefined ? undefined : { recent_days: recentDays },
  })
  return data
}

export async function getTasks(params: {
  page?: number
  size?: number
  project_id?: string
  status?: string
  /** CSV 多状态筛选（`status_in=inbox,planned,doing`）—— 看板 1 个请求的关键；非法值后端 422（前端不兜）。 */
  status_in?: string
  /** 待复核列口径 —— `true` 只回「已完成但未复核」的卡（`checked_by`/`check_method` 缺其一）。
   *  判据与 `/stats.unchecked_done` 同源，前端不自己再算一遍。 */
  unchecked?: boolean
} = {}): Promise<ListResponse<Task>> {
  const { data } = await api.get('/tasks', { params })
  return data
}

/**
 * T-54：完成凭据的复核方法白名单 —— **与后端 `constants.CHECK_METHODS` 同源**。
 *
 * 这是「同一份清单两处维护」里的一处：后端加方法时这一行必须同步，否则下拉里选不到、
 * 用户只会撞 422。判据是「**用什么手段**复检」（复检者是谁记在 `checked_by`）。
 * 服务端校验位置：`api/tasks_ext.py:_validate_check_method`（非白名单 → 422）。
 */
export const CHECK_METHODS = ['test', 'probe', 'dom', 'pixel', 'readback', 'manual'] as const
export type CheckMethod = (typeof CHECK_METHODS)[number]

/** 方法的中文人读说明（下拉直接展示；退到弱证据时用户自己看得见代价）。与后端注释同义。 */
export const CHECK_METHOD_LABEL: Record<CheckMethod, string> = {
  test: 'test · 自动化测试（可复现命令）',
  probe: 'probe · 独立脚本 / 探针',
  dom: 'dom · DOM / 几何断言',
  pixel: 'pixel · 截图 / 像素比对',
  readback: 'readback · 从真实对象读回（回读/哈希/计数）',
  manual: 'manual · 人工目视（最弱证据，要写清看了什么）',
}

/**
 * done 的请求体（T-54 完成凭据）。
 *
 * ⚠️ 复核三键（checked_by / check_method / checked_at）**只允许经 done 落库** ——
 * `TaskUpdate`（PATCH）显式拒绝它们（422）。所以完成入口是唯一写入点。
 * 服务端 `TaskDoneBody` 是 `extra: forbid`：字段名写错 → 422（不是静默丢弃）。
 */
export interface TaskDoneBody {
  note: string
  by?: string
  expect_status?: TaskStatus
  /** 复核者：`human` | `agent:<name>`（非法形态 → 422）；留空 = 未复核（软路径，只在账本记 unchecked） */
  checked_by?: string | null
  /** 复核方法：∈ `CHECK_METHODS`；留空 = 未填 */
  check_method?: CheckMethod | null
  /**
   * 复核证据：并入 `task.evidence`（去重），**沿用既有前缀约定** note:/doc:/commit:/file:
   * —— 不新增第四套语法；无前缀/未知前缀按 other 原样展示（服务端不逐项校验）。
   */
  check_evidence?: string[]
}

/** P2-3: 标记完成专用端点（§7.3 账本纪律：note 必填，空则后端 422）。
 *  T-54：可选复核凭据（`TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK` 打开时前两项必填，否则 422）。 */
export async function doneTask(id: string, body: TaskDoneBody): Promise<Task> {
  const { data } = await api.post(`/tasks/${id}/done`, body)
  return data
}

/** activity_log 查询（前端筛「越权领取」用；detail 为脱敏后的 JSON 对象） */
export interface ActivityEntry {
  id: string
  task_id: string | null
  actor: string
  action: string
  from_status: string | null
  to_status: string | null
  note: string | null
  detail: Record<string, unknown> | null
  created_at: string
}

export async function getActivity(params: {
  task_id?: string
  actor?: string
  action?: string
  page?: number
  size?: number
} = {}): Promise<{ total: number; items: ActivityEntry[] }> {
  const { data } = await api.get('/activity', { params })
  return data
}

/** 按卡批量取**最新一条**动态（一次请求；后端契约 `GET /api/activity/latest`）。
 *  语义要点（照后端契约接线，别在此处"猜"）：
 *   · **每个请求到的 id 都有键**；`items[id] === null` ⇒ 这张卡**确实没有动态**（可下全局否定）；
 *   · 键不存在 = "没查/未覆盖"（与 null 是两件事）；超限 200 ⇒ 后端 422 且**不截断**（客户端显式分批）；
 *   · item 形状与列表端点同源（同一 `activity_item()`）⇒ 直接复用 `ActivityEntry`；
 *   · 上限值以响应的 `max_task_ids` 为准（不在前端写死 200）。 */
export interface ActivityLatestResponse {
  items: Record<string, ActivityEntry | null>
  task_ids_requested: string[]
  no_activity: string[]
  requested: number
  found: number
  max_task_ids: number
}

export const ACTIVITY_LATEST_DEFAULT_MAX = 200

export async function getActivityLatest(taskIds: string[]): Promise<ActivityLatestResponse> {
  const { data } = await api.get('/activity/latest', { params: { task_ids: taskIds.join(',') } })
  return data
}

export async function createTask(body: {
  title: string
  detail?: string
  project_id?: string | null
  status?: TaskStatus
  priority?: number
  estimate_hours?: number | null
  due_at?: string | null
  planned_at?: string | null
  depends_on?: string[]
  source?: string
  evidence?: unknown[]
  risk?: string
  risk_level?: string
  owner_hint?: string | null
}): Promise<Task> {
  const { data } = await api.post('/tasks', body)
  return data
}

export async function updateTask(
  id: string,
  body: {
    title?: string
    detail?: string | null
    project_id?: string | null
    status?: TaskStatus
    priority?: number
    estimate_hours?: number | null
    due_at?: string | null
    planned_at?: string | null
    depends_on?: string[]
    risk?: string | null
    risk_level?: string
    completed_at?: string | null
    completed_note?: string | null
    done_by?: string | null
    owner_hint?: string | null
    /** agent 领取非归属卡时必带（后端 422 软限制） */
    override_reason?: string
    /** **离开终态（done/dropped → 非终态）= 重开**时必须带（后端 422 硬要求）。
     *  理由会落 @maintainer@example.test@BT@ 给后人读 —— 写**人话**，不要写机器码。 */
    reopen_reason?: string
  },
): Promise<Task> {
  const { data } = await api.patch(`/tasks/${id}`, body)
  return data
}

// ---- T-51：任务步骤（task_steps）----

export async function getTaskSteps(taskId: string): Promise<{ items: TaskStep[]; summary: StepSummary }> {
  const { data } = await api.get(`/tasks/${taskId}/steps`)
  return data
}

/**
 * UI 当前不提供批量拆步入口，保留类型化客户端契约供相应调用方使用。
 *
 * 能力**可达**：CLI 侧有对应命令 `task steps add <task_id> --title <t>...`（端点也一直在）。
 * 这里保留它是因为：① 类型化的请求/响应契约有独立价值（将来做 UI 时直接用，不必重推形状）；
 * ② 删掉它并不会让"能力消失"，只会让**下一次**要用的人重新推一遍参数形状。
 *
 * 为什么 UI 不做：步骤 UI 是**结构性关闭**的（`TasksPage.tsx` 的 `STEPS_UI_ENABLED=false`，数据源未接）；取数/渲染/写入口都在，只是不上界面。
 *
 * 判据（可复跑）：`grep -rn "<本函数名>" frontend/src` 命中**只有本文件**；
 * 而 `tridea task steps add <task_id> --title <t>... --help` 有输出 ⇒ 能力在 CLI 上可达。
 */
/** 批量拆步；同 title 幂等复用（后端返回 reused:true） */
export async function createTaskSteps(
  taskId: string,
  titles: string[],
): Promise<{ items: TaskStep[]; total: number; created: number; reused: number }> {
  const { data } = await api.post(`/tasks/${taskId}/steps`, { steps: titles.map((title) => ({ title })) })
  return data
}

/** 步骤状态流转（后端状态机：pending→in_progress/done/failed、in_progress→done/failed、failed→pending；非法流转 409/422） */
export async function updateTaskStepStatus(stepId: string, status: TaskStepStatus, by?: string): Promise<TaskStep> {
  const body: Record<string, unknown> = { status }
  if (by !== undefined) body.by = by
  const { data } = await api.patch(`/tasks/steps/${stepId}`, body)
  return data
}

export async function getCombos(page = 1, size = 50, minScore = 0, category?: string, scoreVersion?: number): Promise<ListResponse<Combo> & { category_counts: Record<string, number>; combo_type_counts: Record<string, number> }> {
  const params: Record<string, string | number> = { page, size, min_score: minScore }
  if (category) params.category = category
  if (scoreVersion !== undefined) params.score_version = scoreVersion
  const { data } = await api.get('/combos', { params })
  return data
}

// 单个组合详情（GET /api/combos/:id）—— RecommendPage 从 /combos 带 from_combo 跳转后取来源组合用
export async function getCombo(id: string): Promise<Combo> {
  const { data } = await api.get(`/combos/${id}`)
  return data
}

export async function updateCombo(id: string, data: { category?: string; practicality_score?: number; tags?: string[]; score_breakdown?: Record<string, number> }): Promise<Combo> {
  const { data: updated } = await api.patch(`/combos/${id}`, data)
  return updated
}

export async function generateCombo(parentIds: string[], manualPrompt?: string): Promise<Combo> {
  await ensurePersistedSettings()
  const chat = getChatConfig()
  const { data } = await api.post('/combos/generate', {
    parent_ids: parentIds,
    manual_prompt: manualPrompt,
    ...chat,
  })
  return data
}

export async function recommendApp(prompt?: string, maxCombos?: number, minScore = 0.3, minPracticality = 0.4, categoryFilter?: string[], role = 'auto', projectId?: string): Promise<JobAccepted> {
  await ensurePersistedSettings()
  const chat = getChatConfig()
  const s = getSettings()
  const body: any = {
    prompt,
    max_combos: maxCombos ?? persistedSettings?.max_combos ?? s.maxCombos ?? 10,
    min_score: minScore,
    min_practicality: minPracticality,
    role,
    ...chat,
  }
  if (categoryFilter?.length) body.category_filter = categoryFilter
  // T-48（P4-1）：归属项目（可选）。后端对加锁项目返回 409。
  if (projectId) body.project_id = projectId
  const { data } = await api.post('/ai/recommend', body)
  return data
}

export async function testLlmConnection(
  baseUrl: string,
  apiKey: string,
  model: string,
  target: 'chat' | 'embed' = 'chat',
): Promise<{
  success: boolean
  message: string
  model: string | null
}> {
  const { data } = await api.post('/ai/test-llm', { base_url: baseUrl, api_key: apiKey, model, target })
  return data
}

export async function getSpecs(page = 1, size = 20): Promise<ListResponse<AppSpecListItem>> {
  const { data } = await api.get('/ai/specs', { params: { page, size } })
  return data
}

export async function getSpec(id: string): Promise<AppSpec> {
  const { data } = await api.get(`/ai/specs/${id}`)
  return data
}

export async function updateSpec(id: string, body: { user_prompt?: string }): Promise<AppSpec> {
  const { data: updated } = await api.patch(`/ai/specs/${id}`, body)
  return updated
}

export async function deleteSpec(id: string): Promise<{ success: boolean; deleted_file: boolean }> {
  const { data } = await api.delete(`/ai/specs/${id}`)
  return data
}

export async function exportSpecMarkdown(spec: AppSpec): Promise<string> {
  const content = spec.spec_markdown || ''
  const safeName = (spec.name || 'app_spec').replace(/[\\/:*?"<>|]/g, '_').slice(0, 60)
  const desktopApi = (window as any).pywebview?.api
  if (desktopApi?.save_markdown) {
    const result = await desktopApi.save_markdown(`${safeName}.md`, content)
    if (!result?.success) throw new Error(result?.error || '导出已取消')
    return result.path || `${safeName}.md`
  }
  const blob = new Blob([content], { type: 'text/markdown;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `${safeName}.md`
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  return `${safeName}.md`
}

export async function getSpecThread(id: string): Promise<AppSpecThreadItem[]> {
  const { data } = await api.get(`/ai/specs/${id}/thread`)
  return data
}

export async function getJob(id: string): Promise<Job> {
  const { data } = await api.get(`/jobs/${id}`)
  return data
}

export async function getJobs(page = 1, size = 20, status?: JobStatus, jobType?: string): Promise<ListResponse<Job>> {
  const { data } = await api.get('/jobs', { params: { page, size, status, job_type: jobType } })
  return data
}

export async function cancelJob(id: string): Promise<Job> {
  const { data } = await api.post(`/jobs/${id}/cancel`)
  return data
}

export async function retryJob(id: string): Promise<Job> {
  const { data } = await api.post(`/jobs/${id}/retry`)
  return data
}

export async function regenerateSpec(
  id: string,
  prompt?: string,
  options?: { maxCombos?: number; minScore?: number; minPracticality?: number; categoryFilter?: string[] },
): Promise<JobAccepted> {
  await ensurePersistedSettings()
  const chat = getChatConfig()
  const s = getSettings()
  const body: any = {
    prompt,
    max_combos: options?.maxCombos ?? persistedSettings?.max_combos ?? s.maxCombos ?? 10,
    min_score: options?.minScore ?? 0.3,
    min_practicality: options?.minPracticality ?? 0.4,
    ...chat,
  }
  if (options?.categoryFilter?.length) body.category_filter = options.categoryFilter
  const { data } = await api.post(`/ai/specs/${id}/regenerate`, body)
  return data
}

export interface ScheduleConfig {
  id: string | null
  created_at: string | null
  updated_at: string | null
  enabled: boolean
  /** v4 §0 决策 5：存纸条后是否自动派生 backfill / auto-combo（默认关） */
  auto_fanout_enabled: boolean
  interval_value: number
  interval_unit: string
  chat_base_url: string
  chat_api_key: string
  chat_api_key_hint: string // v4 P1: key 不再回传原文，只给尾4掩码
  has_chat_api_key: boolean
  chat_model: string
  embed_base_url: string
  embed_api_key: string
  embed_api_key_hint: string
  has_embed_api_key: boolean
  embed_model: string
  combo_threshold: number
  merge_threshold: number
  max_combos: number
  auto_combo_top_k: number
  auto_combo_value_threshold: number
  auto_combo_max_per_note: number
  last_run_at: string | null
  /** 批次 2：文件巡检定时（scheduler → file_scan job） */
  file_scan_enabled: boolean
  file_scan_interval_hours: number
  file_scan_last_run_at: string | null
  search_engines: string[]
}

export async function getScheduleConfig(): Promise<ScheduleConfig> {
  const { data } = await api.get('/settings/schedule')
  persistedSettings = data
  return data
}

export async function saveScheduleConfig(cfg: {
  enabled: boolean
  auto_fanout_enabled: boolean
  interval_value: number
  interval_unit: string
  chat_base_url: string
  chat_api_key: string
  chat_model: string
  embed_base_url: string
  embed_api_key: string
  embed_model: string
  combo_threshold: number
  merge_threshold: number
  max_combos: number
  auto_combo_top_k: number
  auto_combo_value_threshold: number
  auto_combo_max_per_note: number
  file_scan_enabled: boolean
  file_scan_interval_hours: number
  search_engines?: string[]
}): Promise<ScheduleConfig> {
  const { data } = await api.put('/settings/schedule', cfg)
  persistedSettings = data
  return data
}

// ===========================================================================
// 批次 4（2026-11-14）：文件巡检多扫描根 —— 根管理（列表 / 新增 / 启停 / 删除）。
// 后端契约：POST /roots 不自动触发扫描；删除有 location/git 引用 ⇒ 409 root_in_use；
// 同根（斜杠/大小写归一后）重复 ⇒ 409 duplicate_root。
// ===========================================================================

export interface ScanRootItem {
  id: string
  host_root: string
  include_glob: string
  exclude_glob: string
  enabled: boolean
  first_scan_at: string | null
  last_scan_at: string | null
  created_at: string | null
}

export interface ScanRootList {
  items: ScanRootItem[]
  total: number
  enabled_count: number
}

export async function getFileScanRoots(): Promise<ScanRootList> {
  const { data } = await api.get('/files/roots')
  return data
}

export async function createFileScanRoot(body: {
  host_root: string
  include_glob?: string
  exclude_glob?: string
  enabled?: boolean
}): Promise<ScanRootItem> {
  const { data } = await api.post('/files/roots', body)
  return data
}

export async function updateFileScanRoot(
  id: string,
  body: { enabled?: boolean; include_glob?: string; exclude_glob?: string },
): Promise<ScanRootItem> {
  const { data } = await api.patch(`/files/roots/${id}`, body)
  return data
}

export async function deleteFileScanRoot(id: string): Promise<{ ok: boolean; id: string }> {
  const { data } = await api.delete(`/files/roots/${id}`)
  return data
}

/**
 * 用量与归因（v4 §5.6.3）。
 * 注意 `tokens` 恒为 null —— 后端 ActivityLog 尚无 token 字段，
 * UI 须显式标注"待接入"，不要用 0 冒充真实数据。
 */
export interface UsageRow {
  actor: string
  calls: number
  tokens: number | null
  last_active: string | null
}

export interface UsageSummary {
  window_days: number
  since: string
  token_attribution: boolean
  items: UsageRow[]
}

export async function getUsageSummary(days = 7): Promise<UsageSummary> {
  const { data } = await api.get('/settings/usage', { params: { days } })
  return data
}

// ===========================================================================
// v4 P3: insights 建议卡 + work 领取制队列 + agent 写者租约
// 受控副本：枚举单一来源在 backend/app/constants.py
// ===========================================================================

export type InsightKind = 'optimize' | 'overlap' | 'merge' | 'redirect' | 'risk' | 'suggestion'
export type InsightState = 'new' | 'adopted' | 'snoozed' | 'dismissed'
export type RiskLevel = 'low' | 'medium' | 'high'
export type WorkStatus = 'pending' | 'running' | 'done' | 'failed' | 'dead_letter' | 'conflict'

/**
 * 上游检查卡的 evidence 契约，由后端提供、前端按此解析。
 *
 * 历史包袱：服务端 `evidence` 的 schema 是 `unknown[]`（普通建议卡是字符串引用 id，
 * 上游检查卡是对象），所以这里用**联合类型 + 类型守卫**而不是改服务端 schema：
 * 老数据缺新键 → 全部 optional；缺键的语义是「未采集」，**不是**空串、更不许拿上游版本顶上。
 */
export interface UpstreamEvidence {
  type: 'upstream'
  source?: string | null
  url?: string | null
  latest_version?: string | null
  known_version?: string | null
  checked_at?: string | null
  project_id?: string | null
  project_slug?: string | null
  // ↓ E11 新增 7 键（本机当前版本 + 更新说明预览）
  /** 本机检测到的当前版本；null/缺键 = 未采集到（UI 显示「未采集」，不回落上游版本） */
  local_version?: string | null
  /** 本机版本的来源（如 `package.json:version`），只用于 tooltip */
  local_version_source?: string | null
  /**
   * 本机 `git describe` 的最近 tag（如 `v1.2.0`）；
   * 取不到 = null/缺键（非 git / 裸 sha / 仓库无 tag）。
   * ⚠️ 与 `local_version` **不是同一把尺子**：后者可能是 `package.json` 的 `0.1.5-rc.1`
   * 或 describe 串 `v1.0.0-208-g9d1a21b`。只有它才能与 `known_version`（tag 形态）比。
   */
  local_tag?: string | null
  latest_published_at?: string | null
  /**
   * 上游**最后一次提交**的时间（ISO 串；取不到 = null/缺键）。
   *
   * 与 `latest_published_at` 分别表示提交活动和发布活动，不可互换。
   * `latest_published_at` 表示上游已发布新版本；本字段提示仓库有新的提交活动。
   * 无 release 的仓库（fork、镜像或仅以 commit 推进）前者可能为 null，
   * 后者仍可用于提醒检查上游变化。
   * 数据源复用抓取器已有的 `commits?per_page=1`（**零新增网络请求**）。
   */
  upstream_last_commit_at?: string | null
  /** 更新说明原文（可能被后端截断，见 latest_body_truncated） */
  latest_body?: string | null
  latest_body_truncated?: boolean
  /** release 页面 HTML 地址（截断时给「查看完整更新说明」外链） */
  latest_html_url?: string | null
  /** 本机版本与上游最新版本之间的 compare 链接 */
  latest_compare_url?: string | null
}

/**
 * 处置约束 evidence（E11 新增元素）：`text` 是**后端拼进 rationale 的那段常量原文**，
 * 用来在呈现层做「精确相等」的剥除 + 页面级只显示一次。
 * ⚠️ 前端**不得**硬编码这段文案的第二份副本（改一个字就应当匹配不上 — 见 E11 负向用例）。
 */
export interface ConstraintEvidence {
  type: 'constraint'
  key?: string | null
  text: string
}

/** evidence 元素：字符串（纸条/任务引用）| 上游检查对象 | 处置约束对象 | 未知对象（原样兼容） */
export type InsightEvidence = string | UpstreamEvidence | ConstraintEvidence | Record<string, unknown>

/** 上游检查 evidence 的类型守卫（`type==='upstream'` 或带 url/latest_version 的老形态）。 */
export function asUpstreamEvidence(ev: unknown): UpstreamEvidence | null {
  if (ev == null || typeof ev !== 'object' || Array.isArray(ev)) return null
  const o = ev as Record<string, unknown>
  if (o.type === 'upstream' || o.url != null || o.latest_version != null) return o as unknown as UpstreamEvidence
  return null
}

/** 处置约束 evidence 的类型守卫：必须 `type==='constraint'` 且 `text` 是非空字符串。 */
export function asConstraintEvidence(ev: unknown): ConstraintEvidence | null {
  if (ev == null || typeof ev !== 'object' || Array.isArray(ev)) return null
  const o = ev as Record<string, unknown>
  if (o.type !== 'constraint' || typeof o.text !== 'string' || !o.text.trim()) return null
  return { type: 'constraint', key: (o.key as string | null) ?? null, text: o.text }
}

/**
 * `local_version_source` 的显示约定（后端契约；卡面与详情弹窗共用一份实现）：
 * 形如 `git describe（package.json 为占位值 0.0.0，已跳过）` / `未采集（非 git 仓库，已跳过）`。
 * **全角括号 `（`（U+FF08）之前**是主干（界面显示），**括号内**是"为什么是这个值 / 为什么没有"（tooltip）。
 * 干净值（`package.json:version` / `VERSION`）本身不带括号 ⇒ 整串即主干（**不许写死"一定有括号"**）。
 * ⚠️ 必须按**全角**切：半角 `split('(')` 一个都切不开（后端实测定论）。
 */
export function splitVersionSource(src?: string | null): { trunk: string; reason: string | null } {
  const s = (src || '').trim()
  const i = s.indexOf('（')
  if (i < 0) return { trunk: s, reason: null }
  return { trunk: s.slice(0, i).trim(), reason: s.slice(i + 1).replace(/）\s*$/, '').trim() || null }
}

/* 页面级通知以 evidence 的 constraint.text 为精确全文来源。
 * rationale 保留 API 原文，页面剥离集合与说明条使用同一登记册。
 * 唯一 legacy 副本仅兼容缺少结构化 marker 的旧只读信号；不用于猜测旧授权说明。
 * 新旧不同文字分别保留；没有 marker 的授权正文不能被扩大的匹配误删。 */
export const LEGACY_READ_ONLY_SIGNAL_TEXT = '上游仓库出现新版本，本条是**只读信号**，不构成执行指令。'

/**
 * 页面级说明条的**登记册**：出现在说明条里的每一条文案都必须由本函数给出（**单一事实源**）。
 *
 * 内容 = 后端写在 `evidence[].constraint.text` 的原文（处置约束 + 只读信号）
 *        ∪ 老卡兜底那份（仅当结构化集合里还没有它时）。
 *
 * 收成函数的理由：
 *   · 说明条正文 = `pageLevelNoticeTexts(...)` 的逐条渲染（一个循环，无处可漏）；
 *   · 「剥掉的每一段，页面上恰好出现一次」变成可机械断言的性质：
 *     传给 `stripPageLevelBlocks` 的集合与本函数**必须是同一份**
 *     （tests-e54 [1][2] 组：把它换成别的集合 ⇒ 断言必红）。
 */
export function pageLevelNoticeTexts(constraintTexts: readonly string[]): string[] {
  const out = (constraintTexts || []).filter((t) => typeof t === 'string' && !!t.trim())
  if (!out.includes(LEGACY_READ_ONLY_SIGNAL_TEXT)) out.push(LEGACY_READ_ONLY_SIGNAL_TEXT)
  return out
}

/** 只读信号元素的机读键（后端 `upstream_jobs.py` 写入；新卡才有）。 */
const READONLY_SIGNAL_KEY = /readonly_signal/i

/**
 * 这条页面级文案是不是「只读信号」那一类（决定它在说明条里怎么分块渲染）。
 *
 * 判据**两路**，缺一不可：
 *   ① **新卡**：后端给的机读键 —— `evidence` 里存在 `text` 相等且 `key` 命中
 *      `readonly_signal` 的元素（后端换措辞时分类自动跟着走，前端不用同步）；
 *   ② Legacy cards without a structured evidence element use the exact fallback text.
 * 两路都不会把**用户数据**判进来：①认的是后端的机读键；②认的是我们写死的兜底常量。
 */
export function isReadOnlySignalNotice(text: string, evidence: readonly ConstraintEvidence[]): boolean {
  if ((evidence || []).some((c) => c.text === text && READONLY_SIGNAL_KEY.test(c.key || ''))) return true
  return text === LEGACY_READ_ONLY_SIGNAL_TEXT
}

/** 人工基线的呈现判定。 */
export type BaselineState =
  /** 基线与本机 tag **逐字相同** ⇒ 正常，不告警 */
  | 'match'
  /** 基线与本机 tag 不同 ⇒ **真不一致**，告警（这是真信号，别静音） */
  | 'mismatch'
  /** 有基线、但**本机没有 tag 可比**（非 git / 裸 sha / 仓库无 tag）⇒ 不能判定，中性呈现 */
  | 'no-local-tag'
  /** 项目档案里没有人工基线 */
  | 'none'

/** 判定结果的机读钩子（`data-ver-base-state` 用同一套取值，便于 DOM 断言/巡测）。 */
export interface BaselineVerdict {
  state: BaselineState
  /** 是否使用**告警**样式（只有真不一致才是 true —— 假告警比不显示更坏） */
  alarm: boolean
  /** 展示文案（不含"基线"二字前缀，由呈现层拼） */
  text: string
}

/**
 * 「人工基线 vs 本机」的判定 —— **只比可比量：tag 对 tag**（纯函数，单独可测）。
 *
 * 版本串可能来自 package.json 或 git describe，与上游 tag 的写法不同。
 * 例如合成项目 demo-app 的版本串为 `1.2.0`，tag 为 `v1.2.0`；
 * 应比较 `local_tag` 与 `known_version`，避免把表示方式差异当成版本不一致。
 *
 * 判据（**四条**，勿放宽）：
 * 1. 有基线 + 有 `local_tag` ⇒ 只有**逐字不同**才 `mismatch`（真信号，必须亮）；
 * 2. 有基线 + **无** `local_tag` ⇒ `no-local-tag`：**不能判定**，中性文案、**非告警色**；
 * 3. 无基线 ⇒ `none`（「未记录」）；
 * 4. **禁止**回退去比 `local_version`（版本串）—— 见 `test_*_never_compares_version_string`。
 *    `local_version` 只作为**说明性**信息出现在文案里（本机是 `0.1.5-rc.1` 但无 tag），绝不参与判定。
 */
export function baselineVerdict(
  up: Pick<UpstreamEvidence, 'known_version' | 'local_tag' | 'local_version'> | null | undefined,
): BaselineVerdict {
  const known = (up?.known_version || '').trim()
  const localTag = (up?.local_tag || '').trim()
  const localVersion = (up?.local_version || '').trim()
  if (!known) return { state: 'none', alarm: false, text: '未记录' }
  if (!localTag) {
    // 不能判定：本机拿不到 tag（非 git / 裸 sha / 无 tag）—— 中性，不吓人；把本机版本串如实附上
    const hint = localVersion ? `本机无 tag 可比（版本串 ${localVersion}）` : '本机无 tag 可比'
    return { state: 'no-local-tag', alarm: false, text: `${known}（人工）· ${hint}` }
  }
  if (localTag === known) return { state: 'match', alarm: false, text: `${known}（人工）· 与本机 tag 一致` }
  // tag 不同时直接说明基线与本机 tag 的先后关系及差距，避免读者自行比较版本。
  const lag = tagLagLabel(known, localTag)
  return {
    state: 'mismatch',
    alarm: true,
    text: lag
      ? `${known}（人工）· ⚠️ 落后本机 ${lag}，建议复核基线`
      : `${known}（人工）· 与本机 tag ${localTag} 不一致，建议复核基线`
  }
}

/**
 * 从两个 tag 里粗算「落后多少」（用于基线过期的提示）。
 *
 * Compare only compatible tag namespaces and extracted major/minor numbers.
 * If either side cannot be compared, return null rather than inventing a distance.
 */
export function tagLagLabel(known: string, localTag: string): string | null {
  /** Distinct tag prefixes/namespaces are not comparable, even if their numeric parts look similar. */
  const ns = (s: string): string => {
    const m = s.match(/^(.*?)(?=v?\d)/)
    return m ? m[1] : s
  }
  const pick = (s: string): [number, number] | null => {
    // Extract the first major.minor pair from a synthetic tag form such as demo-v4.2.0.
    const m = s.match(/(\d+)\.(\d+)/)
    return m ? [Number(m[1]), Number(m[2])] : null
  }
  // ★ 命名空间不同 ⇒ **不可比**，宁可不说（调用方退化成「不一致」文案）。
  if (ns(known) !== ns(localTag)) return null
  const a = pick(known)
  const b = pick(localTag)
  if (!a || !b) return null
  const minor = (b[0] - a[0]) * 100 + (b[1] - a[1])
  if (minor <= 0) return null   // 本机不新于基线 ⇒ 不说「落后」
  return minor >= 100 ? `${Math.floor(minor / 100)} 个大版本` : `${minor} 个小版本`
}

/** 活卡状态（=「还没被处置」）。与 InsightsPage 的 `isPending` 同口径，别再各写一份。 */
export const LIVE_INSIGHT_STATES: readonly InsightState[] = ['new', 'snoozed']

/** 上游 compare 链接的可见性判定（纯函数）。 */
export interface CompareLinkVerdict {
  /** true = 这张卡上不该渲染 compare 链接 */
  hidden: boolean
  /** 隐藏原因（直接进 `data-ver-compare-hidden`）：当前就是**触发隐藏的那个状态**（`dismissed` / `adopted`）；未隐藏 ⇒ null */
  reason: string | null
}

/**
 * 「这张卡要不要渲染 compare 链接」——**已决策的历史卡不渲染**（纯函数）。
 *
 * compare 链接表示项目当前本机版本与上游当前版本的差异，不属于历史卡所述版本。
 * 已决策历史卡隐藏此链接，同时保留版本、检查时间与决策理由。
 *
 * 判据（**三条**，勿放宽）：
 * 1. **活卡**（`new` / `snoozed`）⇒ 照常渲染（`hidden=false`）；
 * 2. **已决策的历史卡**（`dismissed` 被接管/忽略、`adopted` 已采纳）⇒ `hidden=true`，
 *    `reason` = 该状态本身（让复核能机械区分"隐藏了"与"本来就没有链接"）；
 * 3. **本来就没有链接**（`latest_compare_url` 缺失）⇒ `hidden=false` ——
 *    那种情况由既有的「未采集」分支如实说明，**不许**报成"隐藏"（会把两件事混成一件）。
 *
 * 只影响这一个链接：版本对、检测时间、决策理由（`decision_note`）、上游仓库地址一律照旧。
 */
export function compareLinkVerdict(
  state: string | null | undefined,
  hasCompareUrl: boolean,
): CompareLinkVerdict {
  if (!hasCompareUrl) return { hidden: false, reason: null }   // 本来没有链接：走「未采集」分支
  const s = (state || '').trim()
  if (s === 'dismissed' || s === 'adopted') return { hidden: true, reason: s }
  return { hidden: false, reason: null }                      // 活卡（new / snoozed）：照旧渲染
}

export interface Insight {
  id: string
  kind: InsightKind
  target_project_id: string | null
  related_project_ids: string[]
  title: string
  rationale: string
  /** E11：联合类型（既有字符串路径不变；对象路径见 UpstreamEvidence / ConstraintEvidence） */
  evidence: InsightEvidence[]
  risk: string
  risk_level: RiskLevel
  effort: string
  state: InsightState
  writer: string
  model: string
  confidence: number | null
  computed_at: string | null
  created_at: string
  // T-49：决策理由同事务只读快照（谱系才是单一事实源）
  decision_note: string | null
  decided_by: string | null
  decided_at: string | null
  // T-53：当前版本号 + 最近修订者/时间（老数据为 null；历史版本走 getInsightRevisions）
  revision: number | null
  revised_by: string | null
  revised_at: string | null
}

export interface InsightListResponse {
  items: Insight[]
  total: number
}

/** adopt 成功返回生成的任务（谱系节点同步写入） */
export type AdoptedTask = Task

export interface WorkItem {
  id: string
  work_type: string
  target_type: string
  target_id: string
  status: WorkStatus
  attempts: number
  result: string
  tokens_used: number | null
  payload: Record<string, unknown>
  created_at: string | null
  updated_at: string | null
}

export interface WorkListResponse {
  items: WorkItem[]
  total: number
}

export interface AgentStatus {
  holder: string | null
  /** ★ 方案 B' 第 2 件：status 不再回显 epoch => 该字段恒为 null（保留类型以兼容旧响应）。 */
  epoch: string | null
  acquired_at: string | null
  expires_at: string | null
  remaining_seconds: number
}

/**
 * T-54：机读操作契约（`GET /api/agent/policy`，只读）。
 *
 * 这是「任何 agent 接入自带操作规程」的唯一机读来源（合法 actor / 状态与合法转移 /
 * 需授权动作 / 结算纪律 / 计数口径 / 错误码与处置 / 入口指针）。
 * `docs/agent/SKILL.md` 是**叙述手册**，两处冲突以本端点为准 —— 所以这里不复制内容、
 * 也不在前端做本地兜底副本（硬编码一份 = 后端改了前端不知道）。
 *
 * `actors` / `states` 的形状契约未冻结（只约定语义），故用 `unknown` 声明：
 * 前端若有消费方，先看真实响应再收窄类型，别按猜测的形状取值。
 */
export interface AgentPolicy {
  version: string
  actors: unknown
  states: unknown
  authorized_actions: { id: string; label: string; why: string }[]
  settlement: { who: string; method: string | string[]; on_fail: string; exceptions: unknown }
  counters: Record<string, string>
  error_codes: Record<string, { meaning: string; action: string }>
  entrypoints: Record<string, string>
}

export async function getAgentPolicy(): Promise<AgentPolicy> {
  const { data } = await api.get('/agent/policy')
  return data
}

/**
 * 「待看建议」的**唯一口径** = 未处置（state in new|snoozed）。
 *
 * 必须与「建议」页的渲染口径一致（InsightsPage 的 isPending = new || snoozed）。
 * 侧栏与建议页都使用 new/snoozed 的待处置集合，避免不同计数口径。
 * 用接口 total 相加，不用 items.length（后者被分页截断，超过一页就少数）。
 */
export async function getPendingInsightCount(): Promise<number> {
  const [nw, sn] = await Promise.all([
    getInsights({ state: 'new', size: 1 }),
    getInsights({ state: 'snoozed', size: 1 }),
  ])
  return (nw.total ?? nw.items.length) + (sn.total ?? sn.items.length)
}

export async function getInsights(params: {
  writer?: string
  state?: InsightState
  project?: string
  page?: number
  size?: number
}): Promise<InsightListResponse> {
  const { data } = await api.get('/insights', { params })
  return data
}

/**
 * adopt 只记录值得做的决策并返回 Insight；不创建任务，也不授予执行权限。
 * 开始计划需要独立调用 insightToTask。
 */
export async function adoptInsight(id: string, note?: string): Promise<Insight> {
  const body: Record<string, unknown> = note != null && note !== '' ? { note } : {}
  const { data } = await api.post(`/insights/${id}/adopt`, body)
  return data
}

/**
 * 把**已采纳**的建议显式转为任务卡（计划阶段的起点）。
 *
 * 未采纳 ⇒ 后端 **409**（不能跳过"判断"直接"计划"）；已转过 ⇒ **幂等**返回原卡。
 * 这是显式建任务入口，采纳本身不会调用它。
 */
export async function insightToTask(id: string, note?: string): Promise<AdoptedTask> {
  const body: Record<string, unknown> = note != null && note !== '' ? { note } : {}
  const { data } = await api.post(`/insights/${id}/to_task`, body)
  return data
}
/** 忽略/稍后；note（可选，可空白）写入谱系 reject 节点；by 由后端默认 human。state 位置参数保持兼容。 */
export async function dismissInsight(
  id: string,
  state: 'snoozed' | 'dismissed' = 'dismissed',
  note?: string,
): Promise<Insight> {
  const body: Record<string, unknown> = { state }
  if (note != null && note !== '') body.note = note
  const { data } = await api.post(`/insights/${id}/dismiss`, body)
  return data
}

// ── T-53：建议原地迭代（版本递增 + 历史可查 + 每次修订带理由 + 落谱系 revise 节点） ──

/** 某一版的全文存档（`GET /insights/{id}/revisions` 的条目，最新在前）。 */
export interface InsightRevision {
  id: string
  insight_id: string
  revision: number
  title: string
  rationale: string
  risk: string
  evidence: unknown[]
  confidence: number | null
  model: string
  writer: string
  /** 本次修订的理由（必填，人写进度/agent 写自省都靠它） */
  note: string
  created_at: string
}

export interface InsightRevisionList {
  items: InsightRevision[]
  total: number
}

/** 原地修订的入参：未传的字段 = 保留原值；note（理由）与 by（actor）必填。 */
export interface InsightReviseBody {
  note: string
  by: string
  title?: string
  rationale?: string
  risk?: string
  evidence?: string[]
  confidence?: number
  model?: string
  /** 重置回待决策队列（仅 human；agent 传会被后端 422 拒） */
  resurface?: boolean
}

/** revise 响应：`changed=false` = 与当前版完全相同（不增版本、不写谱系）。 */
export interface InsightReviseResult {
  changed: boolean
  insight: Insight
}

/**
 * UI 当前不提供建议修订入口，保留类型化客户端契约供相应调用方使用。
 *
 * 能力**可达**：CLI 侧有对应命令 `insight revise <id> --note <文本> --by <actor>`（端点也一直在）。
 * 这里保留它是因为：① 类型化的请求/响应契约有独立价值（将来做 UI 时直接用，不必重推形状）；
 * ② 删掉它并不会让"能力消失"，只会让**下一次**要用的人重新推一遍参数形状。
 *
 * 建议原地迭代（T-53）由 CLI 提供入口，UI 未暴露对应编辑控件。
 *
 * 判据（可复跑）：`grep -rn "<本函数名>" frontend/src` 命中**只有本文件**；
 * 而 `tridea insight revise <id> --note <文本> --by <actor> --help` 有输出 ⇒ 能力在 CLI 上可达。
 */
/**
 * 原地修订一条建议。
 *
 * 响应形状以 `{changed, insight}` 为准（后端 InsightReviseResult）；契约只写了「响应含 changed」，
 * 故这里对「未包 insight 的裸 InsightResponse」也兼容 —— 两种形状都能拿到 insight，
 * 不让前端因为一层包装差异白屏。
 */
export async function reviseInsight(id: string, body: InsightReviseBody): Promise<InsightReviseResult> {
  const { data } = await api.post(`/insights/${id}/revise`, body)
  const raw = data as InsightReviseResult & Partial<Insight>
  return { changed: !!raw.changed, insight: raw.insight ?? (raw as unknown as Insight) }
}

/** 进化历史（倒序，最新在前）；未知 id → 404。 */
export async function getInsightRevisions(id: string): Promise<InsightRevisionList> {
  const { data } = await api.get(`/insights/${id}/revisions`)
  return data
}

export async function getWork(params: { status?: WorkStatus; type?: string; limit?: number }): Promise<WorkListResponse> {
  const { data } = await api.get('/work', { params })
  return data
}

export async function getAgentStatus(): Promise<AgentStatus> {
  const { data } = await api.get('/agent/status')
  return data
}

// ── 决策谱系（T-40a）：/lineage/tree 平铺返回，前端自行布局 ──
// 受控副本：单一来源在 backend/app/constants.py（LINEAGE_NODE_TYPES）。
// T-53 新增 'revise'（建议原地修订落谱系）—— 这是与后端双份维护清单里的一处，
// 后端加类型时必须同步这一行，否则前端 metaOf 只能落到「未知类型」兜底。
export type LineageNodeType = 'promote' | 'complete' | 'adopt' | 'reject' | 'fork' | 'revise'
export type LineageStatus = 'active' | 'adopted' | 'rejected' | 'parked' | 'suggested' | 'merged'

/**
 * 谱系节点（只读响应）。
 *
 * 可空性按后端模型与新建临时库 DDL 对齐；非空列的空内容用空串表示。
 *
 * 为什么要较真：`|` null` 写多了不是"更安全"，而是**把兜底变成死代码**——
 * `n.title ?? 'x'` 的 null 分支永不触发，读代码的人会以为那里处理过 null，实际没有；
 * 同时掩盖「空串」与「无值」的区别（后端这几列的空值形态是 `''`，不是 `null`）。
 *
 * ⚠️ 仍保留 `| null` 的只有**真可空**的那几列（模型 nullable=True + DDL 可空）：
 * `source_ref` / `project_id` / `root_id` / `parent_id`（"无关联"是真实状态）。
 */
export interface LineageNode {
  id: string
  node_type: LineageNodeType
  /** 可空：未关联任何对象（后端 nullable=True，DDL notnull=0） */
  source_ref: string | null
  /** 可空：不属于任何项目 */
  project_id: string | null
  /** 非空（模型 Text, nullable=False）；空理由是空串。 */
  note: string
  /** 非空（模型 `String(100), nullable=False`）：空值是 `''` */
  actor: string
  /** 可空：尚未并入任何树（老数据由迁移回填为自身 id） */
  root_id: string | null
  /** 可空：根节点没有父 */
  parent_id: string | null
  /** 非空（模型 `String(200), default="", nullable=False`）：无标题是 `''` */
  title: string
  // E2：后端列是 `String(20), default="", nullable=False`（`models/lineage.py:41`），
  // 空标签是空串，不是 null。
  // 原先声明成 `string | null` 会让 `n.branch_label ?? ''` 的 null 分支永不触发 ——
  // 看起来在兜底，实际是死代码，且掩盖了「空标签」与「无标签」的区别。
  branch_label: string
  depth: number
  is_mainline: boolean
  status: LineageStatus
  merged_from: string[]
  /** 非空（模型 DateTime, default=utcnow），与可空引用字段区别处理。 */
  created_at: string
}

export interface LineageTree {
  roots: string[]
  nodes: LineageNode[]
}

export async function getLineageTree(params: { root_id?: string; project_id?: string } = {}): Promise<LineageTree> {
  const { data } = await api.get('/lineage/tree', { params })
  return data
}

/**
 * 分支聚合（E2 画布泳道数据源）：`GET /api/lineage/branches`（只读，D2 契约 §4.2）。
 *
 * 画布泳道**必须**按这里的 `display_label` 分组，不能按 `LineageNode.branch_label`：
 * 原始 branch_label 可能为空；后端派生互不相同的 display_label，避免空标签合并泳道。
 *
 * `node_ids` 是权威归属：节点 → 分支的映射由它建（含折叠段成员）。
 */
export interface LineageBranch {
  /** 分支根节点 id（同一根 → 同一条分支）。 */
  key: string
  root_id: string
  project_id: string | null
  /** 人工显式名；空串 = 未命名（此时看 `display_label`）。 */
  label: string
  /** 泳道显示名，**互不相同**，可直接当 lane key。 */
  display_label: string
  label_source: 'explicit' | 'derived'
  kind: string
  node_count: number
  depth_min: number
  depth_max: number
  status_counts: Record<string, number>
  open_count: number
  settled_count: number
  terminal_count: number
  converged: boolean
  unconverged_reason: string[]
  has_mainline_return: boolean
  merged_into: string | null
  last_activity_at: string | null
  /** 该分支成员节点 id（**节点 → 分支归属的唯一权威来源**）。 */
  node_ids: string[]
}

export interface LineageBranches {
  totals: {
    nodes: number
    mainline_count: number
    unassigned_mainline_count: number
    branches: number
    converged: number
    unsettled: number
    parked_only: number
  }
  branches: LineageBranch[]
  generated_at?: string
}

export async function getLineageBranches(
  params: { root_id?: string; project_id?: string } = {},
): Promise<LineageBranches> {
  const { data } = await api.get('/lineage/branches', { params })
  return data
}

/**
 * 卡面轨迹使用的谱系节点列表响应形状。
 *
 * ⚠️ 与 `LineageNode`（`/lineage/tree` 的形状）**不是一回事**：`GET /api/lineage` 只回下面这 8 个
 * 字段，没有 root_id / parent_id / title / depth / is_mainline / merged_from —— 按树形状取值会全 undefined。
 * 要树（画布、跳转定位）走 `getLineageTree`，要「这张卡自己有哪些节点」走这里 / `getLineageBySource`。
 */
export interface LineageListItem {
  id: string
  node_type: LineageNodeType
  source_ref: string | null
  project_id: string | null
  note: string | null
  actor: string | null
  status: LineageStatus
  created_at: string | null
}

export interface LineageList {
  total: number
  items: LineageListItem[]
}

/**
 * 全量谱系节点（只读）。
 *
 * 卡面「节点 n」徽标使用一次批量请求，避免每卡请求造成 N+1。
 * 默认 `limit=200` 对应后端 `PAGE_SIZE_MAX`；批次数量不能冒充无界全量。
 * 调用方在前端按 `source_ref` 分组计数。
 */
export async function getLineage(limit = 200): Promise<LineageList> {
  const { data } = await api.get('/lineage', { params: { limit } })
  return data
}

/**
 * 单张卡的谱系节点（展开行「轨迹」区的权威来源）：`GET /api/lineage?source_ref=<task.id>`。
 * 只在卡片**展开**时调用（同一时刻至多一张展开卡）→ 不构成 N+1。
 * ⚠️ 调用方别在卡片 mount effect 里把结果写回父级 state（TasksPage 的 TaskCard 定义在页面组件内部，
 * 父级一 re-render 卡片子树就整体重建 → effect 重跑 → 再写父级 = 无限循环）。
 * 覆盖徽标的做法是：本卡片内持有结果并按需优先使用。
 */
export async function getLineageBySource(sourceRef: string, limit = 200): Promise<LineageList> {
  const { data } = await api.get('/lineage', { params: { source_ref: sourceRef, limit } })
  return data
}

// 谱系写操作（T-40b）：后端这些端点参数收在 Query，不是 body（注意 api.patch/post 第二参为 null）
export const LINEAGE_STATUSES = ['active', 'adopted', 'rejected', 'parked', 'suggested', 'merged'] as const

export async function updateLineageNode(
  id: string,
  patch: { status?: LineageStatus; branch_label?: string; title?: string },
): Promise<LineageNode> {
  const { data } = await api.patch(`/lineage/${id}`, null, { params: patch })
  return data
}

export async function reviveLineageNode(
  id: string,
  note: string,
  actor: string,
): Promise<LineageNode> {
  const { data } = await api.post(`/lineage/${id}/revive`, null, { params: { note, actor } })
  return data
}

export async function forkLineageNode(
  id: string,
  note: string,
  actor: string,
  title?: string,
): Promise<LineageNode> {
  const params: { note: string; actor: string; title?: string } = { note, actor }
  if (title !== undefined) params.title = title
  const { data } = await api.post(`/lineage/${id}/fork`, null, { params })
  return data
}

export async function mergeLineageNode(
  id: string,
  note: string,
  actor: string,
): Promise<LineageNode> {
  const { data } = await api.post(`/lineage/${id}/merge`, null, { params: { note, actor } })
  return data
}
