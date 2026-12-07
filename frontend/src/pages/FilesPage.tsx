import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, Copy, Check, Loader2, RefreshCw, Search, X, FolderTree, FileText, Clock } from 'lucide-react'
import { V4Shell } from '../components/V4Shell'
import { parseUtc } from '../services/date'
import { getFileScanRoots, getSensitiveToken, getWriteToken, notifyWriteAuthRequired,
  SENSITIVE_TOKEN_HEADER, WRITE_TOKEN_HEADER } from '../services/api'
import { READ_ONLY_BOUNDARY } from '../constants/readOnly'
// R2 源码机械测试保留此文案哨兵；真实定义只在 ../constants/readOnly.ts，不在此重复定义：
// '索引只读；已批准动作由本进程执行器按六闸执行'
//
// 2026-11-18：FILES_SUBTITLE 的 import 已移除 —— 页面内不再渲染副标题（去重，
// 面包屑已显示同一句）。文案真源仍在 readOnly.ts / pagemeta.ts，未复制未改写。

/* 文件巡检 · 方案 B ——「统计条 + 单列密集列表 + 右侧抽屉」
 *
 * 为什么这么排：
 *  - 顶部 4 张统计卡（.stats/.stat，同谱系页）先把「有多少、上次扫了什么」交代清楚，
 *    再往下才是清单 —— 巡检页的第一问题是"现在什么状况"，不是"目录长什么样"；
 *  - 分类用一行 chip（同建议页/项目页的过滤语言），不再占掉 222px 的整列，
 *    把横向空间全给路径与正文片段；
 *  - 单列密集行（行高约 34px）+ 右侧抽屉详情：看详情时列表不消失、不重排，
 *    可以逐条往下翻（A 的居中弹窗会盖住列表）。
 *
 * 接口（只读）：/api/files/tree、/api/files、/api/files/search、/api/files/{id}、
 * /api/files/runs、/api/files/scan。决策与执行边界由 READ_ONLY_BOUNDARY 统一说明。
 */

type FileItem = {
  id: string
  host_path: string
  rel_path: string
  size: number
  ext: string
  category: string
  status: string
  decision: string | null
  has_text: boolean
  truncated: boolean
  mtime: string | null
  last_seen: string | null
  first_seen: string | null
  content_age_days: number | null
  path_age_days: number | null
  snippet?: string
  // 预批准批次勾选视图的 LLM 粗筛辅助（卡 08bf3206 §4）：只展示不自动批；
  // /queue 样例行 additive 补键，旧响应没有时保持 undefined 不炸。
  origin_kind?: string
  caption?: string | null
  summary?: string | null
}

// 处置预批准批次（政策 A，卡 08bf3206）：人工建批 → 批内允许 agent delete。
type ApprovalBatch = {
  id: string
  status: string   // open | exhausted | closed
  created_by: string
  created_at: string | null
  note: string
  closed_at: string | null
  closed_by: string | null
  total: number
  approved: number
  processed: number
  remaining: number
}

const BATCH_STATUS_LABEL: Record<string, string> = {
  open: '开放中',
  exhausted: '已耗尽',
  closed: '已关闭',
}

type TreeNode = { category: string; count: number }

type ScanRun = {
  id: string
  status: string
  scanned_count: number | null
  new_count: number | null
  updated_count: number | null
  error_message: string | null
  started_at: string | null
  finished_at: string | null
  normalized?: boolean
  normalized_from?: string | null
  normalized_reason?: string | null
  display_finished_at?: string | null
  stale_seconds?: number
}

type FileDetail = FileItem & {
  content_preview?: string
  summary?: string | null
  snippet?: string | null
  tree_path?: string | null
  summary_stale?: boolean
  // R8 / R7：详情可能带图片预览；旧响应没有这两个键时保持 undefined，不炸。
  has_preview?: boolean
  preview_url?: string | null
  // R15：图注是已落库的前置索引；旧响应没有这四键时保持 undefined，不炸。
  caption?: string | null
  caption_model?: string | null
  caption_at?: string | null
  vision_status?: string | null
}

type SortKey = 'recent' | 'size' | 'name'

const PAGE_SIZE = 80
const SEARCH_LIMIT = 80

/* R8 · A 方案「详情抽屉内嵌预览」（lead 16:55 冻结口径）。
   预览只是检索辅助：不自行重算 sha、不调 /vision、不改图注语义；
   has_preview=false / preview_url=null / 非图片一律不渲染 img。 */
export const PREVIEW_NOTICE = '预览与图注都是检索辅助，不是唯一真源；外接 AI 决策前仍须自己过目原图'

function R4DrawerPreview({ detail }: { detail: FileDetail }) {
  const [previewFailed, setPreviewFailed] = useState(false)
  if (!detail.has_preview || !detail.preview_url) return null
  const preview_url = detail.preview_url
  return (
    <section className="r4a-preview" data-preview-frame data-file-id={detail.id}>
      <div className="drw-sec">图片预览 · 原图字节</div>
      {previewFailed ? (
        <div className="r4-img r4-error" data-preview-error>
          预览加载失败 · 请核对原图字节是否仍可读；这不代表无正文。
        </div>
      ) : (
        <img className="r4-img" src={preview_url} alt={detail.rel_path + ' 的图片预览'} data-preview-img onError={() => setPreviewFailed(true)} />
      )}
      <div className="r4-notice" data-preview-notice>{PREVIEW_NOTICE}</div>
    </section>
  )
}

async function jget(path: string, params?: Record<string, string | number>) {
  const url = new URL(path, window.location.origin)
  if (params) for (const [k, v] of Object.entries(params)) url.searchParams.set(k, String(v))
  /* 敏感 vault 实例可开 TRIDEA_REQUIRE_READ_TOKEN（默认关闭）⇒ 读也要令牌。
     普通实例后端读路径不看这个头，故有令牌时统一带上、无令牌时逐字节不变。 */
  const headers: Record<string, string> = { 'X-Tridea-Client': 'ui' }
  const token = getWriteToken()
  if (token) headers[WRITE_TOKEN_HEADER] = token
  /* 敏感身份令牌（读侧）：文件域读端点也按身份过滤（敏感项目 repo_path 前缀下的行
     对普通身份隐藏）⇒ 本页自己走裸 fetch、绕过了 axios 拦截器，必须在这里同样带上，
     否则特权视角在这一页会静默退回普通视图。未配置 ⇒ 一字不加。 */
  const sensitive = getSensitiveToken()
  if (sensitive) headers[SENSITIVE_TOKEN_HEADER] = sensitive
  const r = await fetch(url.toString(), { headers })
  if (!r.ok) {
    let detail: any = null
    try { detail = (await r.json()).detail } catch { /* 非 JSON 错误体 */ }
    const err: any = new Error('HTTP ' + r.status)
    err.response = { data: { detail } }
    throw err
  }
  return { data: await r.json() }
}

function fileWriteRequest(path: string) {
  const url = new URL(path, window.location.origin)
  if (url.origin !== window.location.origin) throw new Error('文件写入只允许同源请求')
  const headers: Record<string, string> = { 'Content-Type': 'application/json', 'X-Tridea-Client': 'ui' }
  const token = getWriteToken()
  if (token) headers[WRITE_TOKEN_HEADER] = token
  // 同 jget：裸 fetch 不过 axios 拦截器，敏感身份令牌在这里补上（写闸也按身份判定）。
  const sensitive = getSensitiveToken()
  if (sensitive) headers[SENSITIVE_TOKEN_HEADER] = sensitive
  return { url: url.toString(), headers }
}

async function jpost2(path: string, body: any) {
  const request = fileWriteRequest(path)
  const r = await fetch(request.url, {
    method: 'POST', headers: request.headers,
    body: JSON.stringify(body ?? {}),
  })
  if (!r.ok) {
    if (r.status === 401) notifyWriteAuthRequired()
    let detail: any = null
    try { detail = (await r.json()).detail } catch { /* ignore */ }
    const err: any = new Error('HTTP ' + r.status)
    err.response = { data: { detail } }
    throw err
  }
  return { data: await r.json() }
}

async function jpost(path: string) {
  const request = fileWriteRequest(path)
  const r = await fetch(request.url, {
    method: 'POST',
    headers: request.headers,
    body: '{}',
  })
  if (!r.ok) {
    if (r.status === 401) notifyWriteAuthRequired()
    let detail: any = null
    try { detail = (await r.json()).detail } catch { /* 非 JSON 错误体 */ }
    const err: any = new Error('HTTP ' + r.status)
    err.response = { data: { detail } }
    throw err
  }
  return { data: await r.json() }
}

function errMsg(e: any): string {
  const d = e?.response?.data?.detail
  if (typeof d === 'string') return d
  if (Array.isArray(d) && d.length) return d[0]?.msg || '请求失败'
  if (d && typeof d === 'object') return d.message || d.error || JSON.stringify(d)
  return e?.message || '网络异常，请稍后重试'
}

function fmtSize(n: number): string {
  if (!Number.isFinite(n)) return '—'
  if (n < 1024) return n + ' B'
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB'
  return (n / 1024 / 1024).toFixed(1) + ' MB'
}

function fmtStamp(iso: string | null): string {
  if (!iso) return '—'
  const d = parseUtc(iso)
  if (isNaN(d.getTime())) return '—'
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}（本地时间）`
}


/* T4 方案 A（lead 08:48 拍板）：主显示直接用后端给的天数，不用 Date.now() 重算。
   ISO 仅经 fmtStamp/parseUtc 做 tooltip；缺失/非法值一律显示 —。 */
function fmtAgeDays(days: number | null | undefined): string {
  if (days == null || !Number.isFinite(days) || days < 0) return '—'
  if (days < 1) return '今天'
  if (days < 10) return days.toFixed(2) + ' 天'
  return days.toFixed(1) + ' 天'
}

function ageDayAttr(days: number | null | undefined): string {
  return days == null || !Number.isFinite(days) || days < 0 ? '' : String(days)
}

function ageTip(
  it: Pick<FileItem, 'mtime' | 'first_seen' | 'content_age_days' | 'path_age_days'>,
  kind: 'content' | 'path',
): string {
  const days = kind === 'content' ? it.content_age_days : it.path_age_days
  const iso = kind === 'content' ? it.mtime : it.first_seen
  const clock = fmtStamp(iso) // 既有 parseUtc 负责 UTC naive ISO → 本地展示
  const basis = kind === 'content'
    ? '内容年龄 = now − mtime（决定 7 天处置闸）\n修改时间：'
    : '路径年龄 = now − first_seen（只说明文件在此路径首次发现至今，不决定处置；首扫存量不代表当日创建）\n首次发现：'
  return basis + clock + (days == null ? '\n未采集' : '')
}

function splitPath(rel: string): { dir: string; name: string } {
  const s = (rel || '').replace(/\\/g, '/')
  const i = s.lastIndexOf('/')
  if (i < 0) return { dir: '', name: s }
  return { dir: s.slice(0, i), name: s.slice(i + 1) }
}

const MODE_LABEL: Record<string, string> = {
  fts_trigram: 'fts_trigram · 三元组全文',
  like_short: 'like_short · 短词回落 LIKE',
  like: 'like · LIKE 回落',
}

const QUEUE_KEYS = ['agent_actionable', 'awaiting_human', 'needs_human'] as const
type QueueBucketKey = typeof QUEUE_KEYS[number]
type QueueFetchState = 'loading' | 'ready' | 'error'
type QueueViewState = 'has_data' | 'known_empty' | 'unavailable' | 'not_covered'
type QueueCoverage = { returned: number; total: number; truncated: boolean; covered: boolean }
type LoadState = 'loading' | 'ready' | 'error'
type QueueState = {
  fetch: QueueFetchState
  error: string | null
  counts: Record<QueueBucketKey, number>
  buckets: Record<QueueBucketKey, FileItem[]>
  coverage: Record<QueueBucketKey, QueueCoverage>
  excluded_terminal_count: number
  sample_policy: string
  sample_limit_per_bucket: number
  request_id: number
}

const EMPTY_COVERAGE: QueueCoverage = { returned: 0, total: 0, truncated: false, covered: false }
const initialQueueState: QueueState = {
  fetch: 'loading', error: null,
  counts: { agent_actionable: 0, awaiting_human: 0, needs_human: 0 },
  buckets: { agent_actionable: [], awaiting_human: [], needs_human: [] },
  coverage: {
    agent_actionable: { ...EMPTY_COVERAGE }, awaiting_human: { ...EMPTY_COVERAGE },
    needs_human: { ...EMPTY_COVERAGE },
  },
  excluded_terminal_count: 0, sample_policy: 'oldest_per_bucket',
  sample_limit_per_bucket: 200, request_id: 0,
}

function deriveQueueView(state: QueueState, bucket?: QueueBucketKey): QueueViewState {
  if (state.fetch === 'error') return 'unavailable'
  if (state.fetch === 'loading') return 'not_covered'
  if (bucket) {
    const cov = state.coverage[bucket]
    const rows = state.buckets[bucket] || []
    if (!cov || !cov.covered) return 'not_covered'
    if (cov.total === 0) return 'known_empty'
    if (rows.length > 0 && cov.returned === rows.length) return 'has_data'
    return 'not_covered'
  }
  if (QUEUE_KEYS.some((k) => !state.coverage[k]?.covered)) return 'not_covered'
  if (QUEUE_KEYS.every((k) => state.counts[k] === 0)) return 'known_empty'
  if (QUEUE_KEYS.some((k) => (state.buckets[k] || []).length > 0)) return 'has_data'
  return 'not_covered'
}

function placeAgeTip(el: HTMLElement) {
  // 现役 8 帧量测证明 absolute/left:0 会被右缘裁切；fixed + 夹取坐标保证完整可见。
  const r = el.getBoundingClientRect()
  const cs = getComputedStyle(el, '::after')
  const w = Math.min(parseFloat(cs.width) || 320, innerWidth - 24)
  const h = parseFloat(cs.height) || 80
  const maxX = Math.max(12, innerWidth - w - 12)
  const x = Math.max(12, Math.min(Math.min(r.right - w, innerWidth - w - 12), maxX))
  let y = r.bottom + 8
  if (y + h > innerHeight - 12) y = r.top - h - 8
  y = Math.max(66, Math.min(y, Math.max(66, innerHeight - h - 12)))
  el.style.setProperty('--age-tip-x', x + 'px')
  el.style.setProperty('--age-tip-y', y + 'px')
}

function AgeHelp({ label, tip }: { label: string; tip: string }) {
  const show = (e: React.PointerEvent<HTMLSpanElement> | React.FocusEvent<HTMLSpanElement>) => {
    placeAgeTip(e.currentTarget)
  }
  return <span
    className="agehelp" tabIndex={0} aria-label={label}
    data-tip={tip}
    onPointerEnter={show} onFocus={show}
    onPointerLeave={() => {}} onBlur={() => {}}
  >?</span>
}

export function FilesPage() {
  const [tree, setTree] = useState<TreeNode[]>([])
  const [items, setItems] = useState<FileItem[]>([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(true)
  const [more, setMore] = useState(false)
  const [scanning, setScanning] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  // 批次 2：自动巡检状态（只读展示；开关在设置页）
  const [autoScan, setAutoScan] = useState<{ enabled: boolean; hours: number; last: string | null } | null>(null)
  // 批次 4：扫描根计数（只读展示；根管理在设置页）。取不到保持 null，不挡页面。
  const [rootStats, setRootStats] = useState<{ total: number; enabled: number } | null>(null)

  const [input, setInput] = useState('')
  const [appliedQ, setAppliedQ] = useState('')
  const [searchMode, setSearchMode] = useState('')
  const [category, setCategory] = useState('')
  const [sort, setSort] = useState<SortKey>('recent')

  const [detail, setDetail] = useState<FileDetail | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const [copied, setCopied] = useState(false)

  const [lastRun, setLastRun] = useState<ScanRun | null>(null)
  const [treeState, setTreeState] = useState<LoadState>('loading')
  const [treeError, setTreeError] = useState<string | null>(null)
  const [runsState, setRunsState] = useState<LoadState>('loading')
  const [runsError, setRunsError] = useState<string | null>(null)

  // ── P2 决策队列（卡 ac983f37）──────────────────────────────────────────
  // R2：fetch 态与展示四态分离；失败保留卡片与 errMsg，不把 null 当「没有」。
  const [queueState, setQueueState] = useState<QueueState>(initialQueueState)
  const [queueView, setQueueView] = useState<QueueBucketKey | ''>('')
  const [deciding, setDeciding] = useState<string | null>(null)
  const queueReqIdRef = useRef(0)

  // ── 处置预批准批次（政策 A · 卡 08bf3206）────────────────────────────────
  // 勾选队列行 → 人工建批（唯一授权面）→ 批内允许 agent delete；只展示不自动批。
  const [batches, setBatches] = useState<ApprovalBatch[] | null>(null)
  const [batchSel, setBatchSel] = useState<Set<string>>(new Set())
  const [batchCreating, setBatchCreating] = useState(false)
  const [batchCreateErr, setBatchCreateErr] = useState<string | null>(null)
  const [batchPanelErr, setBatchPanelErr] = useState<string | null>(null)
  const [batchBusy, setBatchBusy] = useState<string | null>(null)

  const treeTotal = useMemo(() => tree.reduce((a, t) => a + t.count, 0), [tree])

  const loadTree = useCallback(async () => {
    setTreeState('loading')
    try {
      const r = await jget('/api/files/tree')
      setTree(Array.isArray(r.data?.tree) ? r.data.tree : [])
      setTreeState('ready'); setTreeError(null)
    } catch (e) { setTreeState('error'); setTreeError(errMsg(e)) }
  }, [])

  const loadQueue = useCallback(async () => {
    const req = ++queueReqIdRef.current
    setQueueState((prev) => ({ ...prev, fetch: 'loading', error: null, request_id: req }))
    try {
      const r = await jget('/api/files/queue', { limit: 200 })
      if (req !== queueReqIdRef.current) return
      const d = r.data || {}
      const counts = { ...initialQueueState.counts, ...(d.counts || {}) }
      const buckets = { ...initialQueueState.buckets, ...(d.buckets || {}) }
      const meta = d.sample_meta || {}
      const coverage = {} as Record<QueueBucketKey, QueueCoverage>
      for (const k of QUEUE_KEYS) {
        const m = meta[k] || {}
        const returned = Array.isArray(buckets[k]) ? buckets[k].length : 0
        const total = Number(m.total ?? counts[k] ?? 0)
        coverage[k] = {
          returned, total,
          truncated: Boolean(m.truncated ?? (returned < total)),
          covered: Boolean(m.covered ?? (total === 0 || returned > 0)),
        }
      }
      setQueueState({
        fetch: 'ready', error: null, counts, buckets, coverage,
        excluded_terminal_count: Number(d.excluded_terminal_count || 0),
        sample_policy: String(d.sample_policy || 'oldest_per_bucket'),
        sample_limit_per_bucket: Number(d.sample_limit_per_bucket || 200),
        request_id: req,
      })
    } catch (e) {
      if (req !== queueReqIdRef.current) return
      setQueueState((prev) => ({ ...prev, fetch: 'error', error: errMsg(e), request_id: req }))
    }
  }, [])

  const loadRuns = useCallback(async () => {
    setRunsState('loading')
    try {
      const r = await jget('/api/files/runs', { limit: 1 })
      setLastRun(Array.isArray(r.data?.items) && r.data.items.length ? r.data.items[0] : null)
      setRunsState('ready'); setRunsError(null)
    } catch (e) { setRunsState('error'); setRunsError(errMsg(e)) }
    // 自动巡检状态（批次 2）：取不到就静默保持 null（设置页才是开关真源）
    try {
      const s = await jget('/api/settings/schedule')
      setAutoScan({ enabled: !!s.data?.file_scan_enabled, hours: s.data?.file_scan_interval_hours ?? 24,
                    last: s.data?.file_scan_last_run_at ?? null })
    } catch { /* 取不到不挡页面 */ }
    // 扫描根计数（批次 4）：取不到就静默保持 null
    try {
      const rs = await jget('/api/files/roots')
      setRootStats({ total: Number(rs.data?.total ?? 0), enabled: Number(rs.data?.enabled_count ?? 0) })
    } catch { /* 取不到不挡页面 */ }
  }, [])

  const retryQueue = useCallback(() => { void loadQueue() }, [loadQueue])
  const retryTree = useCallback(() => { void loadTree() }, [loadTree])
  const retryRuns = useCallback(() => { void loadRuns() }, [loadRuns])

  const loadList = useCallback(async (cat: string, offset = 0) => {
    if (offset === 0) setLoading(true); else setMore(true)
    setErr(null)
    try {
      const params: Record<string, string | number> = { limit: PAGE_SIZE, offset }
      if (cat) params.category = cat
      const r = await jget('/api/files', params)
      const rows: FileItem[] = Array.isArray(r.data?.items) ? r.data.items : []
      setItems((prev) => (offset === 0 ? rows : prev.concat(rows)))
      setTotal(typeof r.data?.total === 'number' ? r.data.total : rows.length)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setLoading(false)
      setMore(false)
    }
  }, [])

  const loadBatches = useCallback(async () => {
    // 批次列表取不到不挡队列，就地报错（批次面板自带失败态）
    try {
      const r = await jget('/api/files/approval-batches')
      setBatches(Array.isArray(r.data?.items) ? r.data.items : [])
      setBatchPanelErr(null)
    } catch (e) {
      setBatches(null)
      setBatchPanelErr(errMsg(e))
    }
  }, [])

  const createBatch = useCallback(async () => {
    if (batchSel.size === 0) return
    setBatchCreating(true); setBatchCreateErr(null)
    try {
      await jpost2('/api/files/approval-batches',
        { location_ids: [...batchSel], by: 'human', note: 'UI 决策队列勾选' })
      setBatchSel(new Set())
      await Promise.all([loadQueue(), loadBatches()])
    } catch (e) {
      const d = (e as any)?.response?.data?.detail
      if (d?.error === 'already_in_open_batch') {
        // 409 明说谁在哪个批次里，别让人猜
        setBatchCreateErr(`重复入批（409）：${d.message || '同一文件同时只能在一个开放批次里'}` +
          (d.batch_id ? `（batch ${String(d.batch_id).slice(0, 8)}）` : ''))
      } else {
        setBatchCreateErr('创建失败：' + errMsg(e))
      }
    } finally {
      setBatchCreating(false)
    }
  }, [batchSel, loadQueue, loadBatches])

  const closeBatch = useCallback(async (id: string) => {
    setBatchBusy(id)
    try {
      await jpost2('/api/files/approval-batches/' + id + '/close', { by: 'human' })
      await loadBatches()
    } catch (e) {
      setBatchPanelErr(errMsg(e))
    } finally {
      setBatchBusy(null)
    }
  }, [loadBatches])

  const exportBatch = useCallback(async (id: string) => {
    // 导出 JSON 上下文包（外置交接面）：浏览器侧落盘，不经任何 LLM
    setBatchBusy(id)
    try {
      const r = await jget('/api/files/approval-batches/' + id + '/export')
      const blob = new Blob([JSON.stringify(r.data, null, 2)], { type: 'application/json' })
      const a = document.createElement('a')
      a.href = URL.createObjectURL(blob)
      a.download = `approval-batch-${id.slice(0, 8)}.json`
      a.click()
      URL.revokeObjectURL(a.href)
    } catch (e) {
      setBatchPanelErr('导出失败：' + errMsg(e))
    } finally {
      setBatchBusy(null)
    }
  }, [])

  const toggleBatchSel = useCallback((id: string) => {
    setBatchSel((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id); else next.add(id)
      return next
    })
  }, [])

  const decideOne = useCallback(async (id: string, action: string) => {
    setDeciding(id)
    try {
      await jpost2('/api/files/' + id + '/decide', { action, by: 'human', reason: 'UI 决策队列' })
      await Promise.all([loadQueue(), loadList(category, 0)])
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setDeciding(null)
    }
  }, [category, loadList, loadQueue])

  const doSearch = useCallback(async (term: string) => {
    const q = term.trim()
    if (!q) {
      setAppliedQ(''); setSearchMode(''); await loadList(category, 0)
      return
    }
    setLoading(true); setErr(null)
    try {
      const r = await jget('/api/files/search', { q, limit: SEARCH_LIMIT })
      const rows: FileItem[] = Array.isArray(r.data?.items) ? r.data.items : []
      setItems(rows)
      setTotal(rows.length)
      setAppliedQ(q)
      setSearchMode(r.data?.search_mode || '')
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setLoading(false)
    }
  }, [category, loadList])

  const triggerScan = useCallback(async () => {
    if (scanning) return
    setScanning(true); setErr(null)
    try {
      const r = await jpost('/api/files/scan')
      const runId = r.data?.run_id
      for (let i = 0; i < 90; i++) {
        await new Promise((res) => setTimeout(res, 2000))
        const runs = await jget('/api/files/runs', { limit: 1 })
        const run: ScanRun | undefined = runs.data?.items?.[0]
        if (run && run.id === runId && run.status !== 'running') {
          if (run.status === 'failed') setErr('扫描失败：' + (run.error_message || '未知原因'))
          break
        }
      }
      await Promise.all([loadTree(), loadRuns(), loadList(category, 0)])
    } catch (e) {
      const d = (e as any)?.response?.data?.detail
      if (d?.error === 'scan_in_progress') setErr('已有扫描在进行中（run ' + d.run_id + '），请稍候')
      else setErr(errMsg(e))
    } finally {
      setScanning(false)
    }
  }, [scanning, category, loadTree, loadRuns, loadList])

  const openDetail = useCallback(async (id: string) => {
    setDetailLoading(true); setCopied(false)
    try {
      const r = await jget('/api/files/' + id)
      setDetail(r.data as FileDetail)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setDetailLoading(false)
    }
  }, [])

  useEffect(() => { loadTree(); loadRuns(); loadQueue(); loadList('', 0); loadBatches() },
    [loadTree, loadRuns, loadQueue, loadList, loadBatches])

  useEffect(() => {
    if (!detail) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setDetail(null) }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [detail])

  const pickCategory = (cat: string) => {
    setCategory(cat)
    setAppliedQ(''); setInput(''); setSearchMode('')
    loadList(cat, 0)
  }

  const copyPath = async () => {
    if (!detail) return
    try {
      await navigator.clipboard.writeText(detail.host_path)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    } catch {
      setErr('浏览器拒绝了剪贴板写入')
    }
  }

  // 排序只作用于已加载的这一批（不重排后台分页），文案里明说"本页"
  const shown = useMemo(() => {
    const rows = items.slice()
    if (sort === 'size') rows.sort((a, b) => b.size - a.size)
    else if (sort === 'name') rows.sort((a, b) => (a.rel_path || '').localeCompare(b.rel_path || ''))
    else rows.sort((a, b) => (b.last_seen || '').localeCompare(a.last_seen || ''))
    return rows
  }, [items, sort])

  return (
    <V4Shell>
      <style>{`
        .v4shell .ftools{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:14px 0 12px}
        .v4shell .fsearch{position:relative;flex:1 1 300px;min-width:240px}
        .v4shell .fsearch .inp{padding-left:33px}
        .v4shell .fsearch .ic{position:absolute;left:11px;top:50%;transform:translateY(-50%);color:var(--muted);pointer-events:none}
        .v4shell .fchips{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-bottom:14px}
        .v4shell .fchips .chip{cursor:pointer}
        /* 单列密集清单：一个 .card 承载全部行，行间用 inset 1px 分隔（不逐行发卡） */
        .v4shell .dl{padding:4px 0}
        .v4shell .dhead{display:grid;grid-template-columns:52px minmax(0,1fr) 82px 74px 88px 92px;gap:10px;
          padding:5px 14px 7px;font-size:10.5px;font-weight:700;letter-spacing:.3px;color:var(--muted);
          border-bottom:1px solid var(--border);margin-bottom:2px}
        .v4shell .drow{display:grid;grid-template-columns:52px minmax(0,1fr) 82px 74px 88px 92px;gap:10px;
          align-items:center;width:100%;padding:6px 14px;border:0;background:transparent;color:inherit;
          text-align:left;cursor:pointer;font-family:inherit;transition:background .14s}
        .v4shell .drow:hover{background:var(--surface2)}
        .v4shell .drow.sel{background:var(--accent-soft)}
        .v4shell .drow:focus-visible{outline:2px solid var(--focus-ring);outline-offset:-2px}
        .v4shell .dext{font-family:ui-monospace,Consolas,monospace;font-size:10px;color:var(--muted);
          width:52px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
        .v4shell .dmain{min-width:0}
        /* 三行都是 <span>：display:block 才能让 ellipsis / line-clamp 生效 */
        .v4shell .dname{display:block;font-size:12.8px;color:var(--text);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
        .v4shell .dpath{display:block;font-size:10.5px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
        .v4shell .dsnip{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;
          font-size:11px;color:var(--muted);line-height:1.5;margin-top:2px}
        .v4shell .dcat{justify-self:start}
        .v4shell .dsize,.v4shell .dage,.v4shell .dage2{font-size:11px;color:var(--muted);font-variant-numeric:tabular-nums;
          text-align:right;white-space:nowrap}
        .v4shell .dage2{font-size:11px;color:var(--muted)}
        .v4shell .qage{display:grid;grid-template-columns:94px 94px;gap:8px;flex:0 0 auto}
        .v4shell .qage-col{text-align:right;white-space:nowrap;font-size:11px;color:var(--muted);font-variant-numeric:tabular-nums}
        .v4shell .qage-hint{font-size:11px;color:var(--muted)}
        .v4shell .agehelp{position:relative;display:inline-flex;align-items:center;justify-content:center;width:14px;height:14px;
          margin-left:3px;border-radius:50%;border:1px solid var(--border2);color:var(--muted);font-size:10px;line-height:1;
          cursor:help;background:var(--surface2);white-space:nowrap;overflow:visible}
        .v4shell .agehelp:hover,.v4shell .agehelp:focus-visible{color:var(--accent-ink);border-color:var(--accent-ink);outline:0}
        .v4shell .agehelp::after{content:attr(data-tip);position:fixed;left:var(--age-tip-x,12px);top:var(--age-tip-y,66px);right:auto;z-index:60;display:none;
          width:max-content;max-width:min(320px,calc(100vw - 24px));box-sizing:border-box;overflow-wrap:anywhere;padding:7px 9px;border-radius:var(--radius-sm);background:var(--surface-overlay);
          color:var(--text);border:1px solid var(--border);box-shadow:var(--shadow-lg);font-size:11px;font-weight:400;
          line-height:1.55;white-space:pre-line;text-align:left}
        .v4shell .agehelp:hover::after,.v4shell .agehelp:focus-visible::after{display:block}
        .v4shell .age-caption{padding:3px 14px 6px;font-size:10.5px;color:var(--muted)}
        .v4shell .dflag{font-size:10px;color:var(--warn-ink);margin-left:5px}
        .v4shell .dmore{display:flex;justify-content:center;padding:10px 0 2px}
        /* 右侧抽屉：不遮列表、不重排，宽度与 LineagePage 右栏（296）同量级但留足正文宽度 */
        .v4shell .drw{position:fixed;top:58px;right:0;height:calc(100vh - 58px);width:min(468px,94vw);z-index:55;
          display:flex;flex-direction:column;background:var(--surface-overlay);border-left:1px solid var(--border);
          box-shadow:var(--shadow-lg);animation:v4drawer .22s cubic-bezier(.2,.9,.3,1)}
        @keyframes v4drawer{from{transform:translateX(18px);opacity:0}to{transform:none;opacity:1}}
        .v4shell .drw-head{padding:16px 18px 10px;border-bottom:1px solid var(--border)}
        .v4shell .drw-path{font-family:ui-monospace,Consolas,monospace;font-size:12px;font-weight:600;
          color:var(--text);word-break:break-all;line-height:1.5}
        .v4shell .drw-meta{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-top:8px}
        .v4shell .drw-body{flex:1;min-height:0;overflow:auto;padding:12px 18px 16px}
        .v4shell .drw-sec{font-size:10.5px;font-weight:700;letter-spacing:.4px;color:var(--muted);margin:14px 0 6px}
        .v4shell .drw-sec:first-child{margin-top:0}
        .v4shell .drw-sum{font-size:12.3px;line-height:1.7;color:var(--text);background:var(--surface2);
          border:1px solid var(--border);border-radius:var(--radius-sm);padding:9px 11px}
        .v4shell .drw-pre{margin:0;font-family:ui-monospace,Consolas,monospace;font-size:11px;line-height:1.65;
          color:var(--text);background:var(--bg2);border:1px solid var(--border);border-radius:var(--radius-sm);
          padding:9px 11px;max-height:300px;overflow:auto;white-space:pre-wrap;word-break:break-word}
        .v4shell .drw-kv{display:grid;grid-template-columns:64px minmax(0,1fr);gap:2px 10px;font-size:11.5px;line-height:1.7}
        .v4shell .drw-kv .k{color:var(--muted)}
        .v4shell .drw-kv .v{word-break:break-all;font-family:ui-monospace,Consolas,monospace;font-size:11px}
        .v4shell .drw-foot{display:flex;align-items:center;gap:8px;padding:11px 18px;border-top:1px solid var(--border);
          background:var(--surface2)}
        .v4shell .drw-mask{position:fixed;left:0;right:0;top:58px;bottom:0;background:rgba(20,16,26,.18);z-index:54}
        /* R8 A 实物：预览沿用现有壳变量，无新配色 / 无新依赖 */
        .v4shell .r4a-preview{margin:0 0 12px;padding:9px;border:1px solid var(--border);border-radius:var(--radius-sm);background:var(--surface2)}
        .v4shell .r4-img{display:block;max-width:100%;width:auto;height:auto;border:1px solid var(--border);border-radius:var(--radius-sm);background:var(--bg2)}
        .v4shell .r4-img.r4-error{display:flex;align-items:center;min-height:54px;padding:9px;font-size:11px;line-height:1.6;color:var(--danger-ink)}
        .v4shell .r4-notice{font-size:11px;line-height:1.6;color:var(--muted);margin-top:7px}
        @media (max-width:980px){
          .v4shell .dhead{display:none}
          .v4shell .drow{grid-template-columns:minmax(0,1fr) 84px;padding:7px 12px}
          .v4shell .dext,.v4shell .dcat,.v4shell .dage,.v4shell .dage2,.v4shell .qage-head{display:none}
          .v4shell .dsize{text-align:right}
          .v4shell .qrow{grid-template-columns:minmax(0,1fr) auto}
          .v4shell .drw{width:100vw;border-left:0}
        }
      `}</style>

      <div className="stats">
        <div className="stat">
          <div className="num">{treeTotal || total}</div>
          <div className="lbl">已索引文件</div>
        </div>
        <div className="stat">
          <div className="num" style={{ color: 'var(--accent-ink)' }}>{tree.length}</div>
          <div className="lbl">分类数</div>
        </div>
        <div className="stat">
          <div className="num" style={{ color: 'var(--ok-ink)' }}>
            {lastRun && typeof lastRun.new_count === 'number' ? lastRun.new_count : '—'}
          </div>
          <div className="lbl">上次扫描 · 新增</div>
        </div>
        <div className="stat">
          <div className="num" style={{ color: 'var(--warn-ink)' }}>
            {lastRun && typeof lastRun.updated_count === 'number' ? lastRun.updated_count : '—'}
          </div>
          <div className="lbl">
            上次扫描 · 更新{lastRun?.status ? `（${lastRun.status}${lastRun.normalized ? ' · 已归一化' : ''}）` : ''}
          </div>
        </div>
      </div>

      {/* ── P2 决策队列（卡 ac983f37）─────────────────────────────────────
          用户第 4 条：>7d 才允许 AI 处置，≤7d 必须人工。三桶分开口径不同，
          不能混在一个列表里（混了就分不清"该谁动手"）。 */}
      {(() => {
        const viewState = deriveQueueView(queueState, queueView || undefined)
        const activeBucket = queueView || undefined
        const activeCoverage = activeBucket ? queueState.coverage[activeBucket] : null
        const activeRows = activeBucket ? (queueState.buckets[activeBucket] || []) : []
        return <div className="card" style={{ padding: "11px 13px", marginBottom: 12 }}
          data-queue-fetch={queueState.fetch}
          data-queue-state={viewState}
          data-queue-error={queueState.error || undefined}
          aria-busy={queueState.fetch === 'loading' ? 'true' : undefined}>
          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <span style={{ fontSize: 12.5, fontWeight: 650, color: "var(--text)" }}>决策队列</span>
            {([
              ["agent_actionable", "有正文且超 7 天 · 待核对", "var(--muted)"],
              ["awaiting_human", "等你决定", "var(--warn-ink)"],
              ["needs_human", "无正文", "var(--muted)"],
            ] as [QueueBucketKey, string, string][]).map(([k, label, color]) => (
              <button
                key={k}
                className="chip soft"
                data-queue-bucket={k}
                data-queue-count={queueState.counts[k] ?? 0}
                onClick={() => setQueueView(queueView === k ? "" : k)}
                style={queueView === k ? { background: "var(--accent-soft)", color: "var(--accent-ink)", borderColor: "var(--accent-ink)" } : { color }}
                title={k === "agent_actionable" ? "有正文且超 7 天只是机械分桶；行内已展示 LLM caption/summary（若有），仅供参考、不能全信；人工预批准批次是唯一授权面，未入批的 AI delete 一律 422" : k === "awaiting_human" ? "≤ 7 天，必须你点头（AI 一律 422）" : "抽不出正文，需要人看一眼"}
              >
                {label} {queueState.counts[k] ?? 0}
              </button>
            ))}
            <div style={{ flex: 1 }} />
            <span style={{ fontSize: 11.5, color: "var(--muted)" }}>AI delete 只能走人工预批准批次（批外一律 422）</span>
            {queueState.fetch !== 'loading' && <button className="btn ghost" onClick={retryQueue}>重试队列</button>}
          </div>

          {queueState.fetch === 'error' && (
            <div className="mt-2 px-3 py-2 rounded-[10px] text-[12px]"
              data-queue-error style={{ background: 'var(--danger-soft)', color: 'var(--danger-ink)' }}>
              <AlertTriangle className="w-3.5 h-3.5 inline mr-1" />{queueState.error || '队列取不到'}
              <button className="btn ghost" data-queue-retry onClick={retryQueue} style={{ marginLeft: 8 }}>重试队列</button>
            </div>
          )}
          {viewState === 'unavailable' && queueState.fetch === 'ready' && (
            <div data-queue-empty="unavailable" className="qage-hint">队列数据不可用</div>
          )}
          {viewState === 'known_empty' && (
            <div data-queue-empty="known" className="qage-hint" style={{ marginTop: 7 }}>
              {activeBucket ? '当前桶确知 0 条待处置' : '当前没有待处置文件 · ' + READ_ONLY_BOUNDARY}
            </div>
          )}
          {viewState === 'not_covered' && activeBucket && (
            <div data-queue-empty="not_covered" className="qage-hint" style={{ marginTop: 7 }}>
              样例未覆盖：仅取到 {activeCoverage?.returned ?? 0} / {activeCoverage?.total ?? 0}
              <button className="btn ghost" onClick={retryQueue} style={{ marginLeft: 8 }}>重试队列</button>
            </div>
          )}
          {queueView && viewState === 'has_data' && (
            <div data-bucket={queueView} data-queue-sample-truncated={String(Boolean(activeCoverage?.truncated))}
              style={{ marginTop: 10, maxHeight: 210, overflow: "auto", borderTop: "1px solid var(--border)", paddingTop: 8 }}>
              <div className="qage-hint" data-queue-honest style={{ marginTop: 4 }}>
                有正文且超 7 天只是机械分桶（不含孤儿判定）；行内 caption/summary 是内置 LLM 的粗筛产物，仅供参考、不能全信。要授权 AI 删除就勾选建批（人工预批准是唯一授权面），批外的 AI delete 会被 API 硬闸拦住（422）。
              </div>

              <div className="qrow"
                style={{ display: "grid", gridTemplateColumns: "20px minmax(0,1fr) 196px auto", gap: 8, alignItems: "center", padding: "0 2px 5px", fontSize: 10.5, fontWeight: 700, letterSpacing: ".3px", color: "var(--muted)", borderBottom: "1px solid var(--border)" }}>
                <span title="勾选后可创建预批准批次（人工授权 AI delete 的唯一途径）">圈</span>
                <span>文件 / 路径</span>
                <span className="qage-head" style={{ display: "grid", gridTemplateColumns: "94px 94px", gap: 8, textAlign: "right" }}>
                  <span>内容年龄<AgeHelp label="内容年龄口径" tip={'内容年龄 = now − mtime\n决定 7 天处置闸'} /></span>
                  <span>路径年龄<AgeHelp label="路径年龄口径" tip={'路径年龄 = now − first_seen\n只说明文件在此路径首次发现至今，不决定处置；首扫存量不代表当日创建'} /></span>
                </span>
                <span style={{ width: 92, textAlign: "right" }}>操作</span>
              </div>
              {activeRows.map((it) => (
                <div key={it.id} className="qrow" data-queue-row
                  data-file-age-content={ageDayAttr(it.content_age_days)}
                  data-file-age-path={ageDayAttr(it.path_age_days)}
                  style={{ display: "grid", gridTemplateColumns: "20px minmax(0,1fr) 196px auto", gap: 8, alignItems: "center", padding: "4px 2px", fontSize: 12, borderBottom: "1px solid var(--border)" }}>
                  <input type="checkbox" data-queue-batch-check={it.id} aria-label="勾选进预批准批次"
                    checked={batchSel.has(it.id)} onChange={() => toggleBatchSel(it.id)} />
                  <span style={{ display: "flex", alignItems: "center", gap: 8, minWidth: 0 }}>
                    <span className="tag">{it.category}</span>
                    <span style={{ flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", color: "var(--text)" }} title={it.host_path}>
                      {it.rel_path || it.host_path}
                    </span>
                  </span>
                  <span className="qage">
                    <span className="qage-col" title={ageTip(it, "content")}>{fmtAgeDays(it.content_age_days)}</span>
                    <span className="qage-col" title={ageTip(it, "path")}>{fmtAgeDays(it.path_age_days)}</span>
                  </span>
                  <span style={{ display: "flex", gap: 2, width: 92, justifyContent: "flex-end" }}>
                    <button className="btn ghost" style={{ padding: "2px 8px", fontSize: 11.5 }}
                      disabled={deciding === it.id} onClick={() => decideOne(it.id, "keep")} title="保留（不移动文件）">
                      {deciding === it.id ? "…" : "保留"}
                    </button>
                    <button className="btn ghost" style={{ padding: "2px 8px", fontSize: 11.5 }}
                      disabled={deciding === it.id} onClick={() => decideOne(it.id, "archive")} title={READ_ONLY_BOUNDARY}>
                      归档
                    </button>
                  </span>
                  {/* LLM 粗筛辅助（卡 08bf3206 §4）：只展示不自动批 —— 帮人决定把谁圈进批次 */}
                  {(it.origin_kind || it.caption || it.summary) && (
                    <span style={{ gridColumn: "2 / -1", display: "flex", gap: 6, alignItems: "baseline", overflow: "hidden" }}
                      data-screening-hint data-screening-origin={it.origin_kind || undefined}>
                      <span className="tag" title="来源判定 origin_kind：unknown 且无规则时，AI 处置会被 422 拦（人工建批可覆盖）">
                        {it.origin_kind || 'unknown'}
                      </span>
                      {it.caption && (
                        <span className="qage-hint" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", flex: "1 1 120px" }}
                          title={'caption（内置 LLM 图注粗筛，仅供参考，不能全信）\n' + it.caption}>
                          图注 {it.caption}
                        </span>
                      )}
                      {it.summary && (
                        <span className="qage-hint" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", flex: "1 1 160px" }}
                          title={'summary（内置 LLM 摘要粗筛，仅供参考，不能全信）\n' + it.summary}>
                          摘要 {it.summary}
                        </span>
                      )}
                    </span>
                  )}
                </div>
              ))}
              <div className="qage-hint" style={{ marginTop: 6 }}>
                仅显示 {activeCoverage?.returned ?? activeRows.length} / {activeCoverage?.total ?? 0} · {queueState.sample_policy}
              </div>
            </div>
          )}
          <div className="qage-hint" style={{ marginTop: 7 }}>
            内容年龄 = now − mtime，决定 7 天处置闸；路径年龄 = now − first_seen，只说明文件在此路径首次发现至今，首扫存量条目不代表文件当日创建。
            {queueState.excluded_terminal_count > 0 && <> 已排除终态 {queueState.excluded_terminal_count} 条。</>}
          </div>

          {/* ── 处置预批准批次（政策 A · 卡 08bf3206）────────────────────────
              人工勾选建批（记录批准人/时间/文件集）→ 批内允许 agent delete →
              外置 AI 逐文件分析 → 批次耗尽/人工关闭。批次是 AI delete 的唯一授权面。 */}
          <div data-approval-batch-frame style={{ marginTop: 10, borderTop: "1px solid var(--border)", paddingTop: 8 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              <span style={{ fontSize: 11.5, fontWeight: 650, color: "var(--text)" }}>处置预批准批次</span>
              <span className="qage-hint">勾选上面的行建批；批内文件允许 agent delete，批外一律 422</span>
              <div style={{ flex: 1 }} />
              {batchSel.size > 0 && (
                <button className="btn primary" data-batch-create disabled={batchCreating}
                  onClick={createBatch}
                  title="把勾选的文件圈进一个预批准批次（记录批准人/时间/文件集）；批内允许 agent delete，批外一律 422">
                  {batchCreating ? '创建中…' : `创建处置批次（${batchSel.size}）`}
                </button>
              )}
            </div>
            {batchCreateErr && (
              <div data-batch-create-error className="qage-hint"
                style={{ color: "var(--danger-ink)", marginTop: 4 }}>{batchCreateErr}</div>
            )}
            {batchPanelErr && (
              <div data-batch-panel-error className="qage-hint"
                style={{ color: "var(--danger-ink)", marginTop: 4 }}>批次取不到：{batchPanelErr}</div>
            )}
            {batches !== null && batches.length === 0 && (
              <div className="qage-hint" style={{ marginTop: 4 }} data-batch-empty>
                还没有批次 —— 勾选队列里的行，点「创建处置批次」
              </div>
            )}
            {batches !== null && batches.map((b) => (
              <div key={b.id} data-approval-batch-row data-batch-id={b.id}
                style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", padding: "4px 0", borderBottom: "1px solid var(--border)" }}>
                <span className="tag" data-batch-status={b.status}
                  title={b.status === 'open' ? '授权中：批内成员允许 agent delete'
                    : b.status === 'exhausted' ? '成员全部处理完，授权已收回'
                    : '已人工关闭，授权已收回'}>
                  {BATCH_STATUS_LABEL[b.status] || b.status}
                </span>
                <span className="qage-hint" data-batch-remaining={b.remaining}
                  style={{ fontVariantNumeric: "tabular-nums" }}>
                  已批 {b.approved} · 已处理 {b.processed} · 剩余 {b.remaining} / {b.total}
                </span>
                <span className="qage-hint" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", maxWidth: 280 }}>
                  {b.note || '（无备注）'}{b.created_at ? ` · ${fmtStamp(b.created_at)}` : ''} · by {b.created_by}
                </span>
                <div style={{ flex: 1 }} />
                <button className="btn ghost" data-batch-export disabled={batchBusy === b.id}
                  onClick={() => exportBatch(b.id)}
                  title="导出 JSON 上下文包给外置 AI（location/路径/来源/年龄/大小/图注/摘要/正文截断；决策建议字段留空）">
                  导出上下文包
                </button>
                {b.status !== 'closed' && (
                  <button className="btn ghost" data-batch-close disabled={batchBusy === b.id}
                    onClick={() => closeBatch(b.id)}
                    title="人工关闭：批内剩余文件立即回到 AI delete 422；已批准在途的照常执行">
                    {batchBusy === b.id ? '…' : '关闭'}
                  </button>
                )}
              </div>
            ))}
          </div>
        </div>
      })()}

      <div className="ftools">
        <div className="fsearch">
          <Search className="ic w-4 h-4" />
          <input
            className="inp"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter') doSearch(input) }}
            placeholder="按内容搜索（≥3 字走 trigram，中文子串可命中）"
            aria-label="按内容搜索文件"
          />
        </div>
        <button className="btn" onClick={() => doSearch(input)}>
          <Search className="w-3.5 h-3.5" /> 搜索
        </button>
        <button className="btn ghost" onClick={() => { setInput(''); setAppliedQ(''); setSearchMode(''); loadList(category, 0) }}>
          <X className="w-3.5 h-3.5" /> 清空
        </button>
        <button className="btn" onClick={() => { loadTree(); loadRuns(); loadQueue(); loadList(category, 0) }}>
          <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} /> 刷新
        </button>
        <button className="btn primary" onClick={triggerScan} disabled={scanning}>
          {scanning ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RefreshCw className="w-3.5 h-3.5" />}
          {scanning ? '扫描中…' : '扫描'}
        </button>
        {autoScan && (
          <span style={{ color: 'var(--muted)', fontSize: 12 }}>
            自动巡检：{autoScan.enabled ? `每 ${autoScan.hours}h` : '关'}
            {autoScan.last ? ` · 上次排队 ${autoScan.last.slice(0, 16).replace('T', ' ')}` : ''}
          </span>
        )}
        {rootStats && (
          <span style={{ color: 'var(--muted)', fontSize: 12 }} data-scan-roots-count>
            扫描根 {rootStats.total} 个{rootStats.enabled < rootStats.total ? `（启用 ${rootStats.enabled}）` : ''}
          </span>
        )}
      </div>

      {err && (
        <div className="mb-3 px-4 py-2.5 rounded-[10px] text-[12.5px] flex items-start gap-2"
          style={{ background: 'var(--danger-soft)', color: 'var(--danger-ink)' }}>
          <AlertTriangle className="w-3.5 h-3.5 mt-[2px] shrink-0" />
          <span>{err}</span>
        </div>
      )}

      <div className="fchips">
        <button
          className="chip soft"
          style={category === '' ? { background: 'var(--accent-soft)', color: 'var(--accent-ink)', borderColor: 'var(--accent-ink)' } : undefined}
          onClick={() => pickCategory('')}
        >
          全部 {treeTotal}
        </button>
        {tree.map((t) => (
          <button
            key={t.category}
            className="chip soft"
            style={category === t.category ? { background: 'var(--accent-soft)', color: 'var(--accent-ink)', borderColor: 'var(--accent-ink)' } : undefined}
            onClick={() => pickCategory(t.category)}
          >
            {t.category} {t.count}
          </button>
        ))}
        {treeState === 'error' && <div data-tree-error style={{ color: 'var(--danger-ink)' }}>
          分类取不到：{treeError}<button className="btn ghost" data-tree-retry onClick={retryTree}>重试</button>
        </div>}
        <div style={{ flex: 1 }} />
        <div className="seg" style={{ padding: 2, borderRadius: 'var(--radius-sm)', background: 'var(--surface2)', border: '1px solid var(--border)' }}>
          {([
            ['recent', '最近发现'],
            ['size', '体积'],
            ['name', '名称'],
          ] as [SortKey, string][]).map(([k, label]) => (
            <button
              key={k}
              onClick={() => setSort(k)}
              style={{
                border: 0, cursor: 'pointer', padding: '4px 10px', borderRadius: 7, fontSize: 11.5,
                background: sort === k ? 'var(--surface)' : 'transparent',
                color: sort === k ? 'var(--text)' : 'var(--muted)',
                fontWeight: sort === k ? 600 : 400,
                boxShadow: sort === k ? 'var(--shadow)' : 'none',
              }}
              title={appliedQ ? '排序只作用于本批检索结果' : '排序只作用于已加载的这一批'}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      {appliedQ && searchMode && searchMode !== 'fts_trigram' && (
        <div className="note-tip" style={{ marginTop: 0, marginBottom: 10 }}>
          搜索模式 <code>{MODE_LABEL[searchMode] || searchMode}</code>：
          查询不足 3 字符时 trigram 零命中，后端自动回落 LIKE —— 这不是错误。
        </div>
      )}

      <div style={{ display: 'flex', alignItems: 'baseline', gap: 8, flexWrap: 'wrap', margin: '0 2px 8px', fontSize: 12, color: 'var(--muted)' }}>
        <b style={{ fontSize: 12.5, fontWeight: 650, color: 'var(--text)' }}>
          {appliedQ ? `检索「${appliedQ}」· ${total} 条` : `${category || '全部文件'} · ${total} 条`}
        </b>
        {!appliedQ && <span>按最近发现排序</span>}
        {loading && <span>加载中…</span>}
      </div>

      {loading && items.length === 0 ? (
        <div className="flex items-center justify-center py-16" style={{ color: 'var(--muted)' }}>
          <Loader2 className="w-5 h-5 animate-spin mr-2" /> 加载中…
        </div>
      ) : items.length === 0 ? (
        <div className="card">
          <div className="empty" style={{ padding: '32px 16px' }}>
            <FolderTree className="w-8 h-8 mx-auto mb-2" style={{ color: 'var(--muted)' }} />
            {appliedQ
              ? `没有命中「${appliedQ}」的文件 —— 换一个更短或更常见的词试试`
              : '还没有索引 —— 点上方「扫描」建立索引 · ' + READ_ONLY_BOUNDARY}
          </div>
        </div>
      ) : (
        <div className="card dl">
          <div className="dhead">
            <span>类型</span>
            <span>文件 / 路径</span>
            <span>分类</span>
            <span style={{ textAlign: 'right' }}>体积</span>
            <span style={{ textAlign: 'right' }}>内容年龄<AgeHelp label="内容年龄口径" tip={'内容年龄 = now − mtime\n决定 7 天处置闸'} /></span>
            <span style={{ textAlign: 'right' }}>路径年龄<AgeHelp label="路径年龄口径" tip={'路径年龄 = now − first_seen\n只说明文件在此路径首次发现至今，不决定处置；首扫存量不代表当日创建'} /></span>
          </div>
          <div className="age-caption">内容年龄 / 路径年龄 · 内容年龄决定 7 天处置闸；路径年龄只说明文件在此路径首次发现至今，首扫存量条目不代表文件当日创建。</div>
          {shown.map((it) => {
            const { dir, name } = splitPath(it.rel_path)
            return (
              <button
                key={it.id}
                className={'drow' + (detail && detail.id === it.id ? ' sel' : '')}
                data-file-age-content={ageDayAttr(it.content_age_days)}
                data-file-age-path={ageDayAttr(it.path_age_days)}
                onClick={() => openDetail(it.id)}
                title={it.host_path}
              >
                <span className="dext">{(it.ext || '').replace(/^\./, '') || '—'}</span>
                <span className="dmain">
                  <span className="dname">
                    {name || it.host_path}
                    {!it.has_text && <span className="dflag">无正文</span>}
                    {it.truncated && <span className="dflag">截断</span>}
                  </span>
                  {dir && <span className="dpath">{dir}</span>}
                  {it.snippet && <span className="dsnip">{it.snippet}</span>}
                </span>
                <span className="chip soft dcat">{it.category}</span>
                <span className="dsize">{fmtSize(it.size)}</span>
                <span className="dage2" title={ageTip(it, 'content')}>{fmtAgeDays(it.content_age_days)}</span>
                <span className="dage2" title={ageTip(it, 'path')}>{fmtAgeDays(it.path_age_days)}</span>
              </button>
            )
          })}
        </div>
      )}

      {!loading && items.length > 0 && items.length < total && (
        <div className="dmore">
          <button className="btn" onClick={() => loadList(category, items.length)} disabled={more}>
            {more ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : null}
            {more ? '加载中…' : `加载更多（${items.length} / ${total}）`}
          </button>
        </div>
      )}

      <div className="note-tip" data-readonly-boundary={READ_ONLY_BOUNDARY}>
        <b>只读边界：</b>
        {rootStats && rootStats.total > 1
          ? <>索引根 {rootStats.total} 个{rootStats.enabled < rootStats.total ? `（启用 ${rootStats.enabled}）` : ''}</>
          : <>索引根 <code>用户数据目录 / inbox</code></>}
        ，tridea 只登记元数据与正文副本；{READ_ONLY_BOUNDARY}
        {runsState === 'error' && <div data-runs-error style={{ color: 'var(--danger-ink)' }}>
          扫描历史取不到：{runsError}<button className="btn ghost" data-runs-retry onClick={retryRuns}>重试</button>
        </div>}
        {lastRun && (
          <>
            {' '}上次扫描 {fmtStamp(lastRun.display_finished_at ?? lastRun.finished_at ?? lastRun.started_at)} · {lastRun.status}
            {typeof lastRun.scanned_count === 'number' && <> · 扫到 {lastRun.scanned_count} 个文件</>}
            {lastRun.normalized === true && (
              <span data-run-normalized="true" data-run-normalized-from={lastRun.normalized_from || undefined}>
                {' · 展示归一化 · 库内未改动'}
                {lastRun.normalized_from === 'running' && <>（原状态 running 超时，按 {lastRun.stale_seconds ?? 1800}s 展示为 failed/stale）</>}
              </span>
            )}
          </>
        )}
      </div>

      {detailLoading && !detail && <div className="drw-mask" />}
      {detail && (
        <>
          <div className="drw-mask" onClick={() => setDetail(null)} />
          <aside className="drw" role="dialog" aria-label="文件详情">
            <div className="drw-head">
              <div style={{ display: 'flex', alignItems: 'flex-start', gap: 8 }}>
                <FileText className="w-4 h-4 mt-[3px] shrink-0" style={{ color: 'var(--muted)' }} />
                <div className="drw-path">{detail.rel_path || detail.host_path}</div>
                <button className="btn ghost" onClick={() => setDetail(null)} aria-label="关闭详情" style={{ flex: '0 0 auto' }}>
                  <X className="w-3.5 h-3.5" />
                </button>
              </div>
              <div className="drw-meta">
                <span className="chip soft">{detail.category}</span>
                <span className="tag">{fmtSize(detail.size)}</span>
                <span className="tag">{detail.has_text ? '有正文' : '无正文'}</span>
                {detail.truncated && <span className="tag">正文截断</span>}
                {detail.summary_stale && <span className="chip p1">摘要已过时</span>}
                {detail.decision && <span className="chip done">决策 {detail.decision}</span>}
              </div>
            </div>
            <div className="drw-body">
              {detail && detail.has_preview && detail.preview_url && (
                <R4DrawerPreview detail={detail} />
              )}
              {detail.caption && (
                <section className="drw-sec" data-caption-frame>
                  <div>图注 · 内置视觉索引</div>
                  <div className="drw-sum" data-caption-text>{detail.caption}</div>
                  <div className="drw-pre" data-caption-meta style={{ color: 'var(--muted)' }}>
                    模型 {detail.caption_model || '—'} · 生成 {fmtStamp(detail.caption_at ?? null)} · 状态 {detail.vision_status || '—'}
                  </div>
                </section>
              )}
              {!detail.caption && !detail.has_text && /\.(png|jpe?g|gif|webp|bmp)$/i.test(detail.ext || '') && (
                <section className="drw-sec" data-caption-empty>
                  <div>图注 · 未生成</div>
                  <div className="drw-sum">
                    该图片没有可用图注，预览也不可读：路径命中只读安全闸，
                    <code>/preview</code> 返回 <b>403 path_denied</b>（凭据类文件不输出字节）。
                    <br />
                    外接 AI 决策前仍须自己过目原图。
                  </div>
                </section>
              )}
              {detail.summary && (
                <>
                  <div className="drw-sec">摘要 · 确定性抽取</div>
                  <div className="drw-sum">{detail.summary}</div>
                </>
              )}
              <div className="drw-sec">正文预览 · 前 2000 字</div>
              {detail.has_text ? (
                <pre className="drw-pre">{detail.content_preview}</pre>
              ) : (
                /* P1（2026-11-05）：不再说「没有可检索的文本正文」—— 那句话会让 AI
                   把「读不到」当成「没有」。改成明确区分「二进制」与「空文件」。 */
                <div className="drw-pre" style={{ color: 'var(--muted)' }}>
                  <div style={{ marginBottom: 6 }}>
                    <b style={{ color: 'var(--text)' }}>二进制文件 · 无文本正文</b>
                  </div>
                  <div style={{ fontSize: 11.5, lineHeight: 1.7 }}>
                    类型 <code>{detail.ext || '（无扩展名）'}</code>
                    {' · '}体积 <code>{fmtSize(detail.size || 0)}</code>
                  </div>
                  {detail.has_preview ? (
                    <div style={{ fontSize: 11.5, marginTop: 6 }}>
                      这不是空文件 —— <code>/raw</code> 对该文件返回 <b>415</b>（readable=false），
                      与「0 字节的空文本」可区分。/raw 是文本端点，读不到图片字节；内置视觉索引的图注/摘要只做前置索引，让文件可搜。上方预览来自 GET /preview 的真实字节，只供查看，不生成 evidence；外接 AI 须另行过目原图，由 <code>/vision</code> 写 <code>file:&#123;id&#125;@sha256</code> 凭据。
                    </div>
                  ) : (
                    <div style={{ fontSize: 11.5, marginTop: 6 }} data-binary-denied>
                      这不是空文件 —— <code>/raw</code> 对该文件返回 <b>415</b>（readable=false），
                      与「0 字节的空文本」可区分。/raw 是文本端点，读不到图片字节；内置视觉索引的图注/摘要只做前置索引，让文件可搜。该文件没有上方预览：<code>/preview</code> 返回 <b>403 path_denied</b>，只读安全闸不输出字节，因此不生成 evidence；外接 AI 须另行过目原图，由 <code>/vision</code> 写 <code>file:&#123;id&#125;@sha256</code> 凭据。
                    </div>
                  )}
                </div>
              )}
              <div className="drw-sec">元数据</div>
              <div className="drw-kv">
                <span className="k">宿主路径</span><span className="v">{detail.host_path}</span>
                {detail.tree_path && <><span className="k">树位置</span><span className="v">{detail.tree_path}</span></>}
                <span className="k">修改时间</span><span className="v" title={detail.mtime || undefined}>{fmtStamp(detail.mtime)}</span>
                <span className="k">首次发现</span><span className="v" title={detail.first_seen || undefined}>{fmtStamp(detail.first_seen)}</span>
                <span className="k">内容年龄</span><span className="v" title={ageTip(detail, 'content')}>{fmtAgeDays(detail.content_age_days)}</span>
                <span className="k">路径年龄</span><span className="v" title={ageTip(detail, 'path')}>{fmtAgeDays(detail.path_age_days)}</span>
                <span className="k">最后发现</span><span className="v"><Clock className="w-3 h-3 inline mr-1" />{fmtStamp(detail.last_seen)}</span>
                <span className="k">状态</span><span className="v">{detail.status}</span>
              </div>
            </div>
            <div className="drw-foot">
              <button className="btn" onClick={copyPath}>
                {copied ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
                {copied ? '已复制' : '复制路径'}
              </button>
              <span style={{ marginLeft: 'auto', fontSize: 11, color: 'var(--muted)' }}>只读预览</span>
              <button className="btn primary" onClick={() => setDetail(null)}>关闭</button>
            </div>
          </aside>
        </>
      )}
    </V4Shell>
  )
}
