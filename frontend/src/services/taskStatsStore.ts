import { getTaskStats, type TaskStats } from './api'

/** Shared SQL counts. An invalidation during a request discards that generation and
 * queues one fresh read; consumers never see an old response as current truth. */
export interface TaskStatsSnapshot {
  data: TaskStats | null
  /** Historical evidence only; never display this as a live count. */
  staleData: TaskStats | null
  updatedAt: number | null
  state: 'loading' | 'ready' | 'unavailable'
  generation: number
}
const CACHE_MS = 60_000
let generation = 0
let snapshot: TaskStatsSnapshot = { data: null, staleData: null, updatedAt: null, state: 'loading', generation }
let inflight: Promise<TaskStats | null> | null = null
const listeners = new Set<() => void>()
const publish = (data: TaskStats | null, state: TaskStatsSnapshot['state']) => {
  snapshot = {
    data, state, generation,
    staleData: data ?? snapshot.data ?? snapshot.staleData,
    updatedAt: data ? Date.now() : snapshot.updatedAt,
  }
  listeners.forEach((listener) => listener())
}

export const getTaskStatsSnapshot = () => snapshot
export function subscribeTaskStats(listener: () => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export function ensureTaskStats(): Promise<TaskStats | null> {
  if (inflight) return inflight
  if (snapshot.state === 'ready' && snapshot.updatedAt !== null && Date.now() - snapshot.updatedAt < CACHE_MS) {
    return Promise.resolve(snapshot.data)
  }
  publish(null, 'loading')
  inflight = (async () => {
    let result: TaskStats | null = null
    let requested: number
    do {
      requested = generation
      try {
        result = await getTaskStats()
        if (requested === generation) publish(result, 'ready')
      } catch {
        result = null
        if (requested === generation) publish(null, 'unavailable')
      }
    } while (requested !== generation)
    return result
  })().finally(() => { inflight = null })
  return inflight
}

/** Call only after a successful task write or an explicit user refresh. */
export function invalidateTaskStats(): Promise<TaskStats | null> {
  generation += 1
  publish(null, 'loading')
  return ensureTaskStats()
}
