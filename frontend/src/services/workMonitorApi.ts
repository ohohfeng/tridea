import axios from 'axios'
import { withSensitiveToken, type WorkItem, type WorkStatus } from './api'

// 只读监控独立于写入客户端：相对路径、同源，**不读取也不附带写令牌**。
// ⚠️ 但敏感身份令牌是**读侧**凭据（工作队列读端点同样按身份过滤，见
// backend/app/sensitivity.py 的 visible_work_clause）⇒ 有值时附带；未配置则一字不加。
const monitor = axios.create({
  baseURL: '/api',
  timeout: 15_000,
  headers: { 'X-Tridea-Client': 'ui' },
})

monitor.interceptors.request.use(withSensitiveToken)

// 受控副本：权威为 backend/app/constants.py（WORK_STATUSES）。
export const WORK_MONITOR_STATUSES: WorkStatus[] = ['pending', 'running', 'done', 'failed', 'dead_letter', 'conflict']
export const WORK_MONITOR_LIMIT = 200

export interface WorkStats {
  by_status: Record<WorkStatus, number> & Record<string, number>
  total: number
}

// 未知存量状态仍可显示；状态筛选只允许后端已声明的六种。
export type MonitorWorkItem = Omit<WorkItem, 'status'> & { status: string }
export interface MonitorWorkList {
  items: MonitorWorkItem[]
  /** 历史契约：仅本批行数；全库计数来自 /work/stats。 */
  total: number
}

export interface WriterLeaseStatus {
  holder: string | null
  expires_at: string | null
  remaining_seconds: number
  is_expired?: boolean | null
  stale_seconds?: number | null
}

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}
function count(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}
function invalid(): never {
  throw new Error('监控响应格式异常，当前状态未知，请重试')
}

export async function getWorkStats(signal: AbortSignal): Promise<WorkStats> {
  const { data } = await monitor.get<unknown>('/work/stats', { signal })
  if (!record(data) || !record(data.by_status) || !count(data.total)) return invalid()
  const counts = data.by_status
  if (!WORK_MONITOR_STATUSES.every((status) => count(counts[status]))
      || !Object.values(counts).every(count)
      || Object.values(counts).reduce<number>((sum, value) => sum + (value as number), 0) !== data.total) return invalid()
  return data as unknown as WorkStats
}

export async function getWorkItems(status: WorkStatus | '', signal: AbortSignal): Promise<MonitorWorkList> {
  const { data } = await monitor.get<unknown>('/work', {
    signal,
    params: { limit: WORK_MONITOR_LIMIT, ...(status ? { status } : {}) },
  })
  if (!record(data) || !Array.isArray(data.items) || !count(data.total)
      || data.items.length > WORK_MONITOR_LIMIT || data.total !== data.items.length) return invalid()
  for (const item of data.items) {
    if (!record(item) || !['id', 'work_type', 'target_type', 'target_id', 'status', 'result'].every((key) => typeof item[key] === 'string')
        || !count(item.attempts) || (item.tokens_used !== null && !count(item.tokens_used))
        || (item.updated_at !== null && typeof item.updated_at !== 'string')
        || (status && item.status !== status)) return invalid()
  }
  return data as unknown as MonitorWorkList
}

export async function getWriterLease(signal: AbortSignal): Promise<WriterLeaseStatus> {
  const { data } = await monitor.get<unknown>('/agent/status', { signal, params: { raw: true } })
  if (!record(data) || !(data.holder === null || (typeof data.holder === 'string' && data.holder.trim()))
      || !(data.expires_at === null || typeof data.expires_at === 'string') || !count(data.remaining_seconds)
      || !(data.is_expired == null || typeof data.is_expired === 'boolean')
      || !(data.stale_seconds == null || count(data.stale_seconds))) return invalid()
  return data as unknown as WriterLeaseStatus
}
