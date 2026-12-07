import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Link } from 'react-router-dom'
import { Loader2, RefreshCw } from 'lucide-react'
import { V4Shell } from '../components/V4Shell'
import { invalidateTaskStats } from '../services/taskStatsStore'
import { LineageNoteModal } from '../components/LineageNoteModal'
import { InsightDetailModal } from '../components/InsightDetailModal'
import { asConstraintEvidence, asUpstreamEvidence, baselineVerdict, pageLevelNoticeTexts, isReadOnlySignalNotice, splitVersionSource, getInsightRevisions, adoptInsight, insightToTask, dismissInsight, getInsights, getProjects, type Insight, type InsightKind, type InsightRevision, type Project, type UpstreamEvidence } from '../services/api'
import Markdown from '../components/Markdown'
import { parseUtc } from '../services/date'

// 受控副本：单一来源在 backend/app/constants.py（INSIGHT_KINDS / INSIGHT_STATES / RISK_LEVELS）
const KINDS: InsightKind[] = ['optimize', 'overlap', 'merge', 'redirect', 'risk', 'suggestion']

const KIND_LABEL: Record<InsightKind, string> = {
  optimize: '优化',
  overlap: '重叠',
  merge: '合并',
  redirect: '改向',
  risk: '风险',
  // combo A（2026-09-26）：融合产物落成的「对现有项目的优化建议」。
  suggestion: '优化建议',
}

/** kind → chip 配色（对齐原型 VIEWS.insights 的 chip 三态映射） */
const KIND_CHIP: Record<InsightKind, string> = {
  optimize: 'chip done',
  overlap: 'chip p1',
  merge: 'chip soft',
  redirect: 'chip soft',
  risk: 'chip p0',
  // 与 optimize 同色系但用 soft：建议卡是「待裁决」而非「已完成的历史」，
  // 避免和 optimize 的 done 绿混淆（optimize 里混着上游检查卡的既有口径）。
  suggestion: 'chip soft',
}

/** 卡片左边条颜色由公共样式表的 .ins.k-* 提供（V4Shell 注入，对齐原型 base.css:113-117）：
 *  merge 无专属规则 → 落回 .ins 默认 --sky，与原型一致。此页不得再内联 border-left。 */

const RISK_CHIP: Record<string, string> = { low: 'chip done', medium: 'chip p1', high: 'chip p0' }
const RISK_LABEL: Record<string, string> = { low: '风险 低', medium: '风险 中', high: '风险 高' }

function errMsg(e: any): string {
  const d = e?.response?.data?.detail
  if (typeof d === 'string') return d
  if (Array.isArray(d) && d.length) return d[0]?.msg || '请求失败'
  return e?.message || '网络异常，请稍后重试'
}

function fmtTime(iso: string): string {
  const d = parseUtc(iso)
  if (isNaN(d.getTime())) return iso
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

/** evidence 的元素类型不统一（服务端 schema 为 unknown[]）：
 *  普通建议卡是字符串（任务/纸条 id），上游检查卡是对象 {type,source,url,latest_version,...}。
 *  对象 evidence 先转换成人读标签；constraint 只显示 key，全文归页面级说明条。 */
/** 已知引用前缀添加标签并保留 id；chip 截断显示，详情保留完整值。
 * 裸字符串或未知前缀原样返回，不猜测其语义。 */
const EVIDENCE_PREFIX_LABEL: Record<string, string> = {
  combo: '来源组合',
  note: '来源纸条',
  spec: '来源方案',
  task: '来源任务',
}

/** 前缀引用 → 「标签 id前8位」；非已知前缀 / 裸串 → **原样返回**（逐字不变）。 */
function shortRefLabel(s: string): string {
  const idx = s.indexOf(':')
  if (idx <= 0) return s
  const label = EVIDENCE_PREFIX_LABEL[s.slice(0, idx)]
  if (!label) return s
  const id = s.slice(idx + 1)
  if (!id) return s
  return label + ' ' + (id.length > 8 ? id.slice(0, 8) : id)
}

function evidenceLabel(ev: unknown): string {
  if (ev == null) return ''
  if (typeof ev === 'number') return String(ev)
  if (typeof ev === 'string') return shortRefLabel(ev)
  if (typeof ev !== 'object') return String(ev)
  const o = ev as Record<string, unknown>
  if (o.type === 'constraint') {
    return ['处置约束', o.key ? String(o.key) : ''].filter(Boolean).join(' · ')
  }
  if (o.type === 'upstream' || o.url || o.latest_version) {
    return ['上游更新', o.latest_version ? `→ ${o.latest_version}` : '', o.source ? String(o.source) : '']
      .filter(Boolean)
      .join(' · ')
  }
  const kv = Object.entries(o).filter(([k, v]) => v != null && typeof v !== 'object' && k !== 'text')
  return kv.slice(0, 3).map(([k, v]) => `${k}: ${String(v)}`).join(' · ') || '（依据对象）'
}

/* 版本对、摘录与页面级通知均由可测的纯函数计算；缺数据如实显示，全文不丢失。 */

/** 卡片上理由的摘录上限（段数 + 字符数）：改这两个数会直接改变卡片高度。 */
const EXCERPT_MAX_BLOCKS = 2
const EXCERPT_MAX_CHARS = 200

/** `local_version_source` 的显示约定：实现已上移到 `services/api.ts:splitVersionSource`
 *  （卡面与详情弹窗共用同一份，避免两处口径漂移）。见那里的注释（全角括号 U+FF08）。 */

/** 版本对：`本机 <local>（来源 tooltip）→ 上游 <latest>` + 人工基线。缺数据显示「未采集」/「未记录」。
 *
 * 只有 tag 对 tag 才可比较；判定由 baselineVerdict 统一提供，各状态保留机读钩子。 */
/** ISO 时间串 -> 短日期（`2026-09-26`）。取不到/非法 -> `''`（调用方自行决定不渲染）。
 *
 * 为什么不复用别处的 `fmtTime`：那个是本文件的详情弹窗用的（带时分），
 * 卡片行显示日期，原始时刻保留在机读钩子与 tooltip 中。
 * 且**保留原始串在 `data-ver-last-commit-at` 与 title 里**，要看精确值随时可看。
 * 非法输入返回空串而**不返回 `Invalid Date`** —— 后者会被渲染成一串乱码文字。 */
function shortDate(iso: string | null | undefined): string {
  const s = (iso || '').trim()
  if (!s) return ''
  const d = new Date(s)
  if (Number.isNaN(d.getTime())) return ''
  const p = (n: number) => String(n).padStart(2, '0')
  return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate())
}

export function VersionPair({ up }: { up: UpstreamEvidence }) {
  const local = (up.local_version || '').trim()
  const known = (up.known_version || '').trim()
  const latest = (up.latest_version || '').trim()
  const srcRaw = (up.local_version_source || '').trim()
  const src = splitVersionSource(srcRaw)
  // 判定：**tag 对 tag**（见 baselineVerdict 的四条判据）；告警只在"真不一致"时出现
  const verdict = baselineVerdict(up)
  const mismatch = verdict.alarm
  const mono = { fontFamily: 'ui-monospace,Consolas,monospace', fontSize: 11.5 } as const
  // 本机侧来源文本：有值 → 只显示主干（长说明进 tooltip）；无值 → 显示**括号里的原因**
  // 缺版本时保留失败原因，不只显示未采集。
  const srcShown = !local && src.reason ? src.reason : src.trunk
  // tooltip 直接给**整串原文**（它本身已含括号说明）——不再二次拼接，避免"说明"重复出现
  const srcTip = srcRaw ? `来源：${srcRaw}` : '来源：未采集（后端未记录 local_version_source）'
  return (
    <div
      data-ver-pair
      style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', marginTop: 6, fontSize: 12, color: 'var(--muted)' }}
    >
      <span data-ver-local>
        本机{' '}
        <span
          data-ver-local-value
          data-ver-local-collected={local ? '1' : '0'}
          title={srcTip}
          style={{ ...mono, color: local ? 'var(--text)' : 'var(--muted)', borderBottom: '1px dotted var(--border2)', cursor: 'help' }}
        >
          {local || '未采集'}
        </span>
        {srcShown ? (
          <span
            data-ver-local-src
            data-ver-local-src-reason={src.reason ? '1' : '0'}
            data-ver-local-src-trunk={src.trunk}
            title={srcTip}
            style={{ fontSize: 10.5, marginLeft: 4, color: 'var(--muted)', cursor: 'help' }}
          >
            （{srcShown}）
          </span>
        ) : null}
      </span>
      <span aria-hidden>→</span>
      <span data-ver-upstream>
        上游{' '}
        <span data-ver-upstream-value style={{ ...mono, color: latest ? 'var(--text)' : 'var(--muted)' }}>
          {latest || '未记录'}
        </span>
      </span>
      <span
        className={mismatch ? 'chip p1' : undefined}
        data-ver-base
        data-ver-base-known={known ? '1' : '0'}
        data-ver-base-state={verdict.state}
        data-ver-base-mismatch={mismatch ? '1' : undefined}
        data-ver-local-tag={up.local_tag || ''}
        title={
          verdict.state === 'mismatch'
            ? '人工记录的基线与本机当前 tag 不同 —— 这本身就是信号（我们记录的版本已不是本机所在）'
            : verdict.state === 'no-local-tag'
              ? '本机取不到 tag（非 git 仓库 / 裸 sha / 仓库无 tag）⇒ 无法与基线比对：**不是不一致**，只是不可判定'
              : verdict.state === 'match'
                ? '本机当前 tag 与人工记录的基线逐字相同'
                : '项目档案里没有人工基线（upstream_known_version）'
        }
        style={{ fontSize: 11 }}
      >
        基线 {verdict.text}
      </span>
    </div>
  )
}

/** 分别显示上游发布、无 release 时的提交活动和本次检查时刻。
 * 版本对由 VersionPair 展示；提交活动不等于已有新版。检查时间使用 parseUtc，
 * 缺检查时刻时可回落到卡创建时间，但机读钩子明确说明回落，不冒充检查时间。 */
export function UpstreamDates({ up, createdAt }: { up: UpstreamEvidence; createdAt?: string | null }) {
  const published = (up.latest_published_at || "").trim()
  const lastCommit = (up.upstream_last_commit_at || "").trim()
  const checkedRaw = (up.checked_at || "").trim()
  const checkedIsReal = !!checkedRaw
  const checked = checkedRaw || (createdAt || "").trim()
  const mono = { fontFamily: "ui-monospace,Consolas,monospace", fontSize: 11.5 } as const
  const sep = <span aria-hidden style={{ color: "var(--border2)" }}>·</span>
  return (
    <div
      data-up-dates
      data-up-published={published}
      data-up-last-commit={lastCommit}
      data-up-checked={checked}
      data-up-checked-is-check={checkedIsReal ? "1" : "0"}
      style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", marginTop: 5, fontSize: 11.5, color: "var(--muted)" }}
    >
      {/* 发布日期不重复 VersionPair 已展示的版本号。 */}
      {published ? (
        <span data-up-published-date style={{ color: "var(--text)" }}>
          上游发布于{" "}
          <span data-up-published-at={shortDate(published)} style={mono}>{shortDate(published)}</span>
        </span>
      ) : null}
      {/* ② 替补信号（无 release 仓库）：仓库在动 —— 与"有新版"是两件事，文案逐字区分 */}
      {!published && lastCommit ? (
        <span
          data-ver-last-commit
          data-ver-last-commit-at={lastCommit}
          title={'上游最后一次提交：' + lastCommit + '\n这是「该去检查上游了」的信号，不代表已有新版本可升级（该仓库没有 release 时间，故本项替补出现）。'}
          style={{ cursor: "help" }}
        >
          上游最近提交于 <span style={mono}>{shortDate(lastCommit)}</span>
        </span>
      ) : null}
      {/* 检查时刻与发布日期独立标注。 */}
      {/* 本机版本只在 VersionPair 展示，缺数据时仍保留未采集状态。 */}
      {checked ? (
        <>
          {sep}
          <span
            data-up-checked-row
            title={
              checkedIsReal
                ? '我们检查上游并写下这张卡的时刻（后端 upstream_check 每 6h 一轮，0/6/12/18 整点）' +
                  (nextRoundText(checked) ? '\n下一次巡检（按本地时区）：' + nextRoundText(checked) : '')
                : '本卡未记录检查时刻（后端未写 checked_at）—— 这里显示的是这张卡自己的创建时间，不是检查时间'
            }
            style={{ cursor: "help", borderBottom: "1px dotted var(--border2)" }}
          >
            检测于 <span style={mono}>{fmtTime(checked)}</span>
            {!checkedIsReal && <span style={{ fontSize: 10.5 }}>（落卡时间）</span>}
          </span>
        </>
      ) : null}
    </div>
  )
}

/**
 * 从 rationale 里剥掉与**页面级文案**（`texts`）逐段**精确相等**的段落。
 *
 * 文案集合由调用方提供，函数不识别特定业务句子。按空行切块，trim 后全等才剥；
 * 不使用前缀、包含或模糊匹配。只改一侧文字时必须保留原正文。
 * 归一化仅限两侧空白：markdown 段落切出来天然无内嵌首尾空格，所以这不放宽语义。
 */
function stripPageLevelBlocks(rationale: string, texts: string[]): { text: string; stripped: boolean } {
  if (!rationale || texts.length === 0) return { text: rationale, stripped: false }
  const exact = new Set(texts.map((t) => t.trim()))
  const blocks = rationale.split(/\n{2,}/)
  const kept = blocks.filter((b) => !exact.has(b.trim()))
  if (kept.length === blocks.length) return { text: rationale, stripped: false }
  return { text: kept.join('\n\n'), stripped: true }
}

/**
 * 页面级说明条要覆盖的文案集合 = **说明条会渲染的**（登记册）。
 *
 * ⚠️ 这里刻意**不再并别的常量**：说明条渲染什么、卡片就剥什么 —— 两者**同一份**，
 * 「剥掉的每一段，页面上恰好出现一次」才成立。（曾经考虑过"多剥一点保证说明条必然出现"，
 * 那会让某张卡上的段落被剥而页面上无处可看，属静默信息消失，已弃。）
 *
 * 空集合语义：`texts` 为空 ⇒ `stripPageLevelBlocks` 原样返回（不剥）。
 * 生产路径**不会**为空：`pageLevelNoticeTexts()` 恒定至少含一条只读信号兜底。
 */
function pageLevelStripTexts(noticeTexts: readonly string[]): string[] {
  return Array.from(new Set(noticeTexts))
}

/** 中文星期（只读信号句里写着「每 6 小时」的那句只解释节奏，这里把**下一个整点**点出来）。 */
const ZH_WEEKDAY = ['日', '一', '二', '三', '四', '五', '六']

/**
 * 上游卡状态忠实呈现后端 state：adopted 只记决策、不建卡；dismissed 已忽略；
 * snoozed 观察中；new 等待授权。未知状态保守显示观察中；只有 new 使用动作提示样式。
 */
export interface UpstreamStatus {
  /** 徽标文字 */
  text: string
  /** 机读钩子值（进 `data-status`，供 DOM 断言/巡测） */
  code: string
  /** 是否提示等待人类负责人授权（只有 new 为 true）。 */
  authorizationRequired: boolean
  /** 徽标样式类 */
  className: string
}

export function upstreamStatusBadge(state: string | null | undefined): UpstreamStatus {
  switch ((state || '').trim()) {
    case 'adopted':
      return { text: '已采纳', code: 'adopted', authorizationRequired: false, className: 'chip soft' }
    case 'dismissed':
      return { text: '已忽略', code: 'dismissed', authorizationRequired: false, className: 'chip soft' }
    case 'snoozed':
      return { text: '观察中', code: 'snoozed', authorizationRequired: false, className: 'chip soft' }
    case 'new':
      return { text: '等待你授权', code: 'new', authorizationRequired: true, className: 'chip p1' }
    default:
      return { text: '观察中', code: 'unknown', authorizationRequired: false, className: 'chip soft' }
  }
}

/**
 * 下一次巡检时刻（后端每 6h 一轮 ⇒ 0/6/12/18 整点），**只用于人读的 tooltip**。
 * 它由 checked_at 推算、按**本地时区**呈现；不承担任何判据，也不进 DOM 文本。
 * 拿不到/非法 ISO ⇒ 空串（调用方自行决定不渲染），**绝不返回 "Invalid Date"**。
 */
export function nextRoundText(iso: string | null | undefined): string {
  const s = (iso || '').trim()
  if (!s) return ''
  const d = new Date(s)
  if (Number.isNaN(d.getTime())) return ''
  const n = new Date(d.getTime())
  n.setHours(Math.floor(d.getHours() / 6) * 6 + 6, 0, 0, 0)   // 下一个 6 的整数倍整点
  return `${n.getFullYear()}-${String(n.getMonth() + 1).padStart(2, '0')}-${String(n.getDate()).padStart(2, '0')}` +
    ` ${String(n.getHours()).padStart(2, '0')}:00（周${ZH_WEEKDAY[n.getDay()]}）`
}

/** 理由摘录：最多 EXCERPT_MAX_BLOCKS 段 / EXCERPT_MAX_CHARS 字，超出则 truncated=true（卡面必须显式提示）。 */
function excerptOf(text: string): { excerpt: string; truncated: boolean } {
  const blocks = text.split(/\n{2,}/).map((b) => b.trim()).filter(Boolean)
  const kept: string[] = []
  for (const b of blocks) {
    if (kept.length >= EXCERPT_MAX_BLOCKS) break
    if (kept.length > 0 && kept.join('\n\n').length + b.length > EXCERPT_MAX_CHARS) break
    kept.push(b)
  }
  return { excerpt: kept.join('\n\n'), truncated: kept.length < blocks.length }
}

/**
 * T-53 进化历史（只读弹窗）：一条建议的每一次修订 —— 版本号 + 时间 + 修订理由 + 该版正文。
 * 结构/样式与「采纳/忽略理由」弹窗（reasonFor → LineageNoteModal）同款：同一遮罩 + .card +
 * 底部操作行，不新造弹窗体系；差别只在这里是**只读列表**，没有输入框与提交。
 */
function RevisionsModal({ insight, onClose }: { insight: Insight; onClose: () => void }) {
  const [items, setItems] = useState<InsightRevision[] | null>(null)
  const [err, setErr] = useState<string | null>(null)

  useEffect(() => {
    let alive = true
    getInsightRevisions(insight.id)
      .then((r) => {
        if (alive) setItems(r.items ?? [])
      })
      .catch((e: any) => {
        if (alive) setErr(errMsg(e))
      })
    return () => {
      alive = false
    }
  }, [insight.id])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  return (
    <div
      onClick={onClose}
      style={{
        position: 'fixed', inset: 0, background: 'rgba(20,16,26,.42)', zIndex: 60,
        display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 20,
      }}
    >
      <div
        className="card"
        onClick={(e) => e.stopPropagation()}
        style={{
          width: '100%', maxWidth: 560, maxHeight: '82vh', overflowY: 'auto',
          background: 'var(--surface-overlay)', border: '1px solid var(--border)',
          borderRadius: 'var(--radius)',
        }}
      >
        <div style={{ padding: '18px 20px 4px', fontSize: 15, fontWeight: 650, color: 'var(--text)' }}>
          进化历史
        </div>
        <div style={{ padding: '0 20px', fontSize: 12, color: 'var(--muted)' }}>
          {insight.title} · 共 {insight.revision ?? 1} 版（最新在前）
        </div>

        <div style={{ padding: '12px 20px 0' }}>
          {err ? (
            <div className="mb-2 px-3 py-2 rounded-[10px] text-[12px]" style={{ background: 'var(--danger-soft)', color: 'var(--danger-ink)' }}>
              {err}
            </div>
          ) : items === null ? (
            <div className="flex items-center py-6 text-[12.5px]" style={{ color: 'var(--muted)' }}>
              <Loader2 className="w-4 h-4 animate-spin mr-2" /> 加载中…
            </div>
          ) : items.length === 0 ? (
            <div className="text-[12px] py-4" style={{ color: 'var(--muted)' }}>
              暂无历史版本 —— 这条建议还没有被修订过。
            </div>
          ) : (
            items.map((r) => (
              <div
                key={r.id ?? r.revision}
                style={{
                  borderLeft: '2px solid var(--border2)', background: 'var(--surface2)',
                  padding: '10px 12px', marginBottom: 10, borderRadius: 10,
                }}
              >
                <div className="flex items-center gap-2 flex-wrap text-[11.5px]" style={{ color: 'var(--muted)' }}>
                  <span className="chip soft">rev {r.revision}</span>
                  <span>{fmtTime(r.created_at)}</span>
                  <span>{r.writer}</span>
                </div>
                <div style={{ fontSize: 13.5, fontWeight: 600, color: 'var(--text)', marginTop: 6 }}>
                  {r.title}
                </div>
                <div style={{ fontSize: 12.5, color: 'var(--muted)', marginTop: 4, lineHeight: 1.6 }}>
                  修订理由：{r.note}
                </div>
                {r.rationale && (
                  <div style={{ marginTop: 6 }}>
                    <Markdown compact>{r.rationale}</Markdown>
                  </div>
                )}
                {r.risk && (
                  <div style={{ fontSize: 12.5, color: 'var(--muted)', marginTop: 4, lineHeight: 1.6 }}>
                    风险：{r.risk}
                  </div>
                )}
              </div>
            ))
          )}
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '14px 20px 18px' }}>
          <button className="btn" onClick={onClose}>关闭</button>
          <div style={{ flex: 1 }} />
          <span style={{ fontSize: 11, color: 'var(--muted)' }}>只读 · Esc 关闭</span>
        </div>
      </div>
    </div>
  )
}

export function InsightsPage() {
  const [insights, setInsights] = useState<Insight[]>([])
  const [projects, setProjects] = useState<Project[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [kindFilter, setKindFilter] = useState<'all' | InsightKind>('all')
  const [showProcessed, setShowProcessed] = useState(false)
  const [busyId, setBusyId] = useState<string | null>(null)
  const [adoptedMap, setAdoptedMap] = useState<Record<string, string>>({})
  // T-49：忽略/采纳理由弹窗（snoozed 不弹）；理由可空白、可跳过
  const [reasonFor, setReasonFor] = useState<{ kind: 'adopt' | 'dismiss'; insight: Insight } | null>(null)
  // T-53：进化历史弹窗（只读，展示每条建议的修订历史）
  const [historyFor, setHistoryFor] = useState<Insight | null>(null)
  // E11：详情预览弹窗（长正文不再摊在卡面上）
  const [detailFor, setDetailFor] = useState<Insight | null>(null)
  // 深链：项目卡「重叠徽标」= #/insights?flash=<id>（原型 interactions.js:102-105）
  const [searchParams] = useSearchParams()
  const flashId = searchParams.get('flash')
  const [flashOn, setFlashOn] = useState(true)

  const projectName = (id: string | null) => projects.find((p) => p.id === id)?.name

  const load = async () => {
    setLoading(true)
    setError(null)
    try {
      const [ir, pr] = await Promise.all([getInsights({ size: 100 }), getProjects({ size: 100 })])
      setInsights(ir.items)
      setProjects(pr.items)
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    load()
  }, [])

  const doAdopt = async (i: Insight, note?: string) => {
    setBusyId(i.id)
    setError(null)
    try {
      // 采纳只记决策并返回 Insight；转任务由独立按钮显式调用。
      const updated = await adoptInsight(i.id, note)
      // 本地回显理由（后端返回的就是决策后的建议，直接用它，不再自己拼）
      setInsights((list) => list.map((x) => (x.id === i.id ? { ...x, ...updated } : x)))
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setBusyId(null)
    }
  }

  /**
   * 把已采纳的建议**显式转为任务卡**（计划阶段的起点）。
   *
   * 与 doAdopt 分开，保留建议决策与任务计划的独立入口。
   * 后端在未采纳时返回 409 —— 那个错误原样显示给用户（它自带解释）。
   */
  const doToTask = async (i: Insight) => {
    setBusyId(i.id)
    setError(null)
    try {
      const task = await insightToTask(i.id)
      setAdoptedMap((m) => ({ ...m, [i.id]: task.title }))
      await invalidateTaskStats()
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setBusyId(null)
    }
  }

  const doDismiss = async (i: Insight, state: 'snoozed' | 'dismissed', note?: string) => {
    setBusyId(i.id)
    setError(null)
    try {
      // dismissed 返回 insight（含 decision_note 快照）；snoozed 不写节点也不写快照
      const updated = await dismissInsight(i.id, state, note)
      setInsights((list) => list.map((x) => (x.id === i.id ? updated : x)))
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setBusyId(null)
    }
  }

  const openReason = (kind: 'adopt' | 'dismiss', i: Insight) => setReasonFor({ kind, insight: i })
  const closeReason = () => setReasonFor(null)
  const submitReason = async (note: string) => {
    if (!reasonFor) return
    const { kind, insight } = reasonFor
    if (kind === 'adopt') await doAdopt(insight, note)
    else await doDismiss(insight, 'dismissed', note)
    setReasonFor(null)
  }

  /* 待处置包括 new 与 snoozed；终态是否显示由 showProcessed 控制。 */
  const isPending = (i: Insight) => i.state === 'new' || i.state === 'snoozed'
  const live = insights.filter((i) => showProcessed || isPending(i))
  const list = live.filter((i) => kindFilter === 'all' || i.kind === kindFilter)
  const countBy = (k: InsightKind) => insights.filter((i) => isPending(i) && i.kind === k).length
  const newCount = insights.filter(isPending).length
  const chipIf = (k: 'all' | InsightKind) =>
    kindFilter === k ? 'chip soft' : 'chip soft'
  const chipStyle = (k: 'all' | InsightKind) =>
    kindFilter === k ? { background: 'var(--accent-soft)', color: 'var(--accent-ink)', borderColor: 'var(--accent-ink)' } : undefined

  /* 仅收集当前渲染列表的 constraint 全文，按全文去重；页面说明条与剥离使用同一集合。 */
  const constraintEvidence = Array.from(
    new Map(
      list
        .flatMap((i) => (i.evidence || []).map(asConstraintEvidence).filter((c) => c != null))
        .map((c) => [c!.text, c!] as const),
    ).values(),
  )
  const constraintTexts = constraintEvidence.map((c) => c.text)
  /** 只读信号那条的分块判据（新卡认后端机读键、存量卡认兜底文本）——实现在 api.ts，本页只调用。 */
  const isReadOnlySignal = (t: string) => isReadOnlySignalNotice(t, constraintEvidence)
  /** 说明条要渲染、卡片也要剥的**同一份**集合（见 api.ts:pageLevelNoticeTexts）。 */
  const noticeTexts = pageLevelNoticeTexts(constraintTexts)
  const stripTexts = pageLevelStripTexts(noticeTexts)
  /** 每张卡剥离后的理由 + 是否真的剥掉了（卡片渲染与弹窗共用同一判据，避免两处口径漂移）。 */
  const reasonByCard = new Map<string, { text: string; stripped: boolean }>()
  for (const i of list) reasonByCard.set(i.id, stripPageLevelBlocks(i.rationale || '', stripTexts))
  const strippedCardCount = list.filter((i) => reasonByCard.get(i.id)?.stripped).length
  const upstreamCount = list.filter((i) => (i.evidence || []).some((e) => asUpstreamEvidence(e) != null)).length
  /* 防漂移告警（**可能失败**，故是有效守卫）：列表里有上游卡、却一段都没剥到 ⇒
     后端文案变了而前端没跟上（新卡会退回"卡片上多印一遍"，老卡也剥不动）。
     正常运行时上游卡必然带 constraint 元素 ⇒ 不会误报。 */
  if (list.length > 0 && upstreamCount > 0 && strippedCardCount === 0) {
    console.warn(
      '[tridea] 列表里有上游卡，却没有任何段落被页面级剥离 —— 后端写进 rationale 的 ' +
      '只读信号/处置约束文案可能已变，而前端剥除集合（api.ts:pageLevelNoticeTexts）没跟上。',
    )
  }

  // 闪卡：列表渲染后滚到目标建议并高亮 1.7s（样式见 index.css .flash）
  useEffect(() => {
    if (!flashId) return
    setFlashOn(true)
    const scrollTimer = window.setTimeout(() => {
      document.getElementById(`insight-${flashId}`)?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    }, 150)
    const offTimer = window.setTimeout(() => setFlashOn(false), 1800)
    return () => {
      window.clearTimeout(scrollTimer)
      window.clearTimeout(offTimer)
    }
  }, [flashId, insights.length])

  return (
    <V4Shell>
      {/* 过滤 chip 行（原型：全部/重叠/改向/风险/优化 + 生成建议按钮） */}
      <div className="flex flex-wrap items-center gap-2 mt-[14px] mb-[18px]">
        <button className={chipIf('all')} style={{ cursor: 'pointer', ...chipStyle('all') }} onClick={() => setKindFilter('all')}>
          全部 {newCount}
        </button>
        {KINDS.map((k) => (
          <button key={k} className={chipIf(k)} style={{ cursor: 'pointer', ...chipStyle(k) }} onClick={() => setKindFilter(k)}>
            {KIND_LABEL[k]} {countBy(k)}
          </button>
        ))}
        <div className="flex-1" />
        <label className="flex items-center gap-1.5 text-[11.5px] cursor-pointer select-none" style={{ color: 'var(--muted)' }}>
          <input type="checkbox" checked={showProcessed} onChange={(e) => setShowProcessed(e.target.checked)} />
          显示已决策
        </label>
        <button className="btn" onClick={load}>
          <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
          刷新
        </button>
      </div>

      {error && (
        <div className="mb-4 px-4 py-2.5 rounded-[10px] text-[12.5px]" style={{ background: 'var(--danger-soft)', color: 'var(--danger-ink)' }}>
          {error}
        </div>
      )}

      {/* 页面级说明条承载精确剥离的登记文案，逐条渲染且默认折叠，原文仍可展开阅读。 */}
      {strippedCardCount > 0 && (
        <details
          data-constraint-bar
          data-constraint-count={constraintTexts.length}
          data-notice-count={noticeTexts.length}
          data-notice-texts={JSON.stringify(noticeTexts)}
          data-constraint-stripped-cards={strippedCardCount}
          data-upstream-cards={upstreamCount}
          style={{
            marginBottom: 16, padding: '10px 14px', borderRadius: 10,
            background: 'var(--lemon)', border: '1px solid var(--border)', color: '#7A6520',
          }}
        >
          <summary data-constraint-bar-summary style={{ cursor: 'pointer', fontSize: 12.5, fontWeight: 600, lineHeight: 1.7 }}>
            处置约束与只读信号 · {noticeTexts.length} 条（各卡不再重复，只在此处保留一份原文；点击展开）
          </summary>
          <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 8 }}>
            {noticeTexts.map((t) =>
              /* 只读信号**单独一块**（`data-readonly-signal`）；处置约束逐条 data-constraint-item。
                 分类用后端给的**机读键**（见 isReadOnlySignal），不用前端记的文本。 */
              isReadOnlySignal(t) ? (
                <div key={t} data-readonly-signal style={{ fontSize: 12, lineHeight: 1.75 }}>
                  <div data-readonly-signal-origin style={{ fontSize: 12, opacity: 1, marginBottom: 2 }}>
                    返回列表的使用说明
                  </div>
                  {t}
                </div>
              ) : (
                <div key={t} data-constraint-item style={{ fontSize: 12, lineHeight: 1.75 }}>
                  {t}
                </div>
              ),
            )}
          </div>
        </details>
      )}

      {loading ? (
        <div className="flex items-center justify-center py-16" style={{ color: 'var(--muted)' }}>
          <Loader2 className="w-5 h-5 animate-spin mr-2" /> 加载中…
        </div>
      ) : list.length === 0 ? (
        <div className="empty">没有待决策的建议 —— 由外部 agent 领取工作项生成后写入（tridea 自身不生成建议）；已决策的请勾选右上「显示已决策」查看</div>
      ) : (
        <div className="flex flex-col gap-[13px]">
          {list.map((i) => {
            const adopted = i.state === 'adopted'
            const busy = busyId === i.id
            // E11：上游进度（版本对）、剥离后的理由、卡面摘录 —— 三个纯函数一次算好
            const up = (i.evidence || []).map(asUpstreamEvidence).find((x) => x != null) ?? null
            const reason = reasonByCard.get(i.id) || { text: i.rationale || '', stripped: false }
            const { excerpt, truncated } = excerptOf(reason.text)
            /* 状态徽标由 upstreamStatusBadge 统一计算。 */
            const badge = up ? upstreamStatusBadge(i.state) : null
            return (
              <div
                key={i.id}
                id={`insight-${i.id}`}
                className={`card ins k-${i.kind}` + (flashOn && flashId === i.id ? ' flash' : '')}
                style={{ opacity: 1 }}
              >
                {/* 标题行：kind chip + agent chip + 标题（+ 上游卡的状态徽标，靠右）。
                    ⚠️ flexWrap **只在上游卡上开**（实测 375 视口下徽标把卡撑出 24px 横向溢出）：
                    非上游卡传 undefined ⇒ 渲染出的 style 属性与改动前**逐字相同**（验收⑦的 A/B 断言钉住）。 */}
                <div className="ins-title" style={up ? { flexWrap: 'wrap' } : undefined}>
                  <span className={KIND_CHIP[i.kind]}>{KIND_LABEL[i.kind]}</span>
                  {i.writer.startsWith('agent:') && <span className="chip agent">{i.writer}</span>}
                  {/* T-53：版本号 chip（纯文字，禁 emoji）；rev 1 = 从未修订，显示只会是噪声 */}
                  {(i.revision ?? 1) > 1 && <span className="chip soft">rev {i.revision}</span>}
                  {/* 此标题样式由各 kind 共用，保持既有布局。 */}
                  <span style={{ color: 'var(--text)' }}>{i.title}</span>
                  {badge && (
                    /* 纯文字状态（不是按钮）⇒ aria-disabled；只有「等待你授权」用暖色 chip（需要动作） */
                    <span
                      className={badge.className}
                      data-up-status-badge
                      data-status={badge.code}
                      data-auth-required={badge.authorizationRequired ? '1' : '0'}
                      aria-disabled
                      title={
                        badge.code === 'new'
                          ? '这条建议等你授权：升级上游 = 改依赖 / 拉代码 / 重建部署。采纳只是记下「值得做」，不建卡、也不等于授权执行'
                          : badge.code === 'snoozed'
                            ? '你选了「稍后」—— 它仍在观察中，随时可以回来采纳或忽略'
                            : badge.code === 'adopted'
                              ? '已采纳（只记决策，未建卡）。要开始做，点「转为任务」'
                              : badge.code === 'dismissed'
                                ? '已忽略 —— 保留在同页「显示已决策」里，不是删除'
                                : '未识别的状态值，按「观察中」保守呈现（不替后端断言需要授权）'
                      }
                      style={{ marginLeft: 'auto', flex: '0 0 auto' }}
                    >
                      {badge.text}
                    </span>
                  )}
                </div>

                {/* 上游卡展示版本对，缺数据如实标注。 */}
                {up && <VersionPair up={up} />}

                {/* 日期组件在此实际渲染，上游日期与检查日期分别呈现。 */}
                {up && <UpstreamDates up={up} createdAt={i.created_at} />}

                {/* 理由只显示摘录，完整正文进入详情；页面级段落已按全文精确剥离。 */}
                {excerpt && (
                  <div data-insight-excerpt data-insight-truncated={truncated ? '1' : '0'}>
                    <Markdown compact className="ins-body">{excerpt}</Markdown>
                    {truncated && (
                      <div data-insight-excerpt-more style={{ marginTop: 4, fontSize: 11.5, color: 'var(--muted)' }}>
                        …正文已截断 —— 完整内容见「查看详情」
                      </div>
                    )}
                  </div>
                )}

                {/* 上游机读依据默认折叠，详情仍保留全部条目；其它 kind 保持原呈现。 */}
                {i.evidence.length > 0 && (up ? (
                  <details data-insight-machineread-toggle style={{ marginTop: 10 }}>
                    <summary
                      data-insight-machineread-summary
                      style={{ cursor: 'pointer', fontSize: 11.5, color: 'var(--muted)', width: 'fit-content' }}
                    >
                      详情 · 依据 {i.evidence.length} 条
                    </summary>
                    <div className="evidence" data-insight-machineread-badges>
                      {i.evidence.map((ev, idx) => (
                        <span key={idx} className="ev" title={JSON.stringify(ev)}>{evidenceLabel(ev)}</span>
                      ))}
                    </div>
                  </details>
                ) : (
                  <div className="evidence">
                    {i.evidence.map((ev, idx) => (
                      <span key={idx} className="ev">{evidenceLabel(ev)}</span>
                    ))}
                  </div>
                ))}

                {/* 风险行（灰底条） */}
                <div className="risk-row">
                  <span className={RISK_CHIP[i.risk_level] || RISK_CHIP.low}>{RISK_LABEL[i.risk_level] || i.risk_level}</span>
                  {i.risk && <span style={{ lineHeight: 1.6 }}>{i.risk}</span>}
                </div>

                {/* T-49：决策理由回显（有快照才显示；忽略态/已采纳态都能看到） */}
                {i.decision_note ? (
                  <div
                    className="ins-body"
                    style={{ borderLeft: '2px solid var(--border2)', background: 'var(--surface2)', color: 'var(--muted)' }}
                  >
                    你当时说：{i.decision_note}
                  </div>
                ) : null}

                {/* 操作行 */}
                <div className="ins-actions">
                  {adopted ? (
                    <>
                      <span className="chip done">✓ 已采纳</span>
                      {/* 显式转任务才开始计划；已有任务显示原卡标题，保持幂等。 */}
                      {adoptedMap[i.id] ? (
                        <span className="chip soft">已转为任务：{adoptedMap[i.id]}</span>
                      ) : (
                        <button
                          className="btn"
                          disabled={busy}
                          data-insight-to-task
                          onClick={() => doToTask(i)}
                          title="把它变成任务卡（开始计划）。未采纳的建议不能转 —— 先判断，再计划。"
                        >
                          转为任务
                        </button>
                      )}
                    </>
                  ) : i.state === 'snoozed' ? (
                    <span className="chip soft">稍后处理</span>
                  ) : i.state === 'dismissed' ? (
                    <span className="chip soft">已忽略</span>
                  ) : (
                    <>
                      <button className="btn primary" disabled={busy} onClick={() => openReason('adopt', i)} style={busy ? { opacity: 0.5, cursor: 'wait' } : undefined}>
                        {busy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : null}
                        采纳
                      </button>
                      <button className="btn" disabled={busy} onClick={() => doDismiss(i, 'snoozed')}>稍后</button>
                      <button className="btn ghost" disabled={busy} onClick={() => openReason('dismiss', i)}>忽略</button>
                    </>
                  )}
                  {/* E11②：详情预览入口 —— 只在"确实有更多内容"时出现（上游卡有更新说明；或理由被截断），
                      避免给短卡加无意义按钮 */}
                  {(up || truncated) && (
                    <button className="btn ghost" data-insight-detail-btn onClick={() => setDetailFor(i)}>
                      查看详情
                    </button>
                  )}
                  {/* T-53：进化历史入口（只读弹窗）—— 任一状态都查得到，已决策的建议同样能追溯被改过什么 */}
                  <button className="btn ghost" onClick={() => setHistoryFor(i)}>进化历史</button>
                  {/* R-20260928-08⑤：上游卡**不显示置信度 / 预估** —— 后端对上游卡写死的就是
                      confidence=1.0、effort='未知（取决于上游变更规模）'（upstream_jobs.py:1576-1580），
                      卡卡相同 ⇒ 零信息量，只占版面。非上游卡逐字不变。
                      ⚠️ 不是"删掉数据"：值仍在 API 与「查看详情」弹窗里（data-insight-detail-meta）。 */}
                  <span className="ml-auto self-center text-[11.5px]" style={{ color: 'var(--muted)' }}>
                    {!up && i.confidence != null && <>置信度 {Math.round(i.confidence * 100)}% · </>}
                    {!up && i.effort && <>预估 {i.effort} · </>}
                    {i.target_project_id && projectName(i.target_project_id) && <>项目 {projectName(i.target_project_id)} · </>}
                    <span style={{ fontFamily: 'ui-monospace,Consolas,monospace', fontSize: 10.5 }}>{i.model}</span>
                    {' · '}
                    {fmtTime(i.created_at)}
                  </span>
                </div>
              </div>
            )
          })}
        </div>
      )}

      <div className="flex items-center justify-between mt-6 pt-4 text-[12px]" style={{ borderTop: '1px solid var(--border)' }}>
        <Link to="/tasks" className="no-underline" style={{ color: 'var(--accent-ink)' }}>
          去任务板查看 →
        </Link>
        <span className="text-[11px]" style={{ color: 'var(--muted)' }}>
          采纳只记决策（写谱系，**不建卡**）；要建卡点「转为任务」—— 建议页停在建议阶段，落卡才开始计划
        </span>
      </div>

      {/* T-49：忽略/采纳理由弹窗（理由可空白、可跳过；稍后不弹窗） */}
      {reasonFor && (
        <LineageNoteModal
          title={reasonFor.kind === 'adopt' ? '采纳此建议' : '忽略此建议'}
          desc={
            reasonFor.kind === 'adopt'
              ? '采纳理由会并入生成任务的 detail（【采纳引导】标记），让后续领取任务的 agent 一并纳入思考。'
              : '忽略理由会写入决策谱系 reject 节点，让未来的 agent 知道为什么被否、不再重复提同类建议。'
          }
          placeholder={reasonFor.kind === 'adopt' ? '如：官方版本更新链接 https://…（可留空）' : '如：当前阶段使用 demo-app 即可，sample-app 暂时不需要（可留空）'}
          submitLabel={reasonFor.kind === 'adopt' ? '采纳并生成任务' : '忽略'}
          required={false}
          onClose={closeReason}
          onSubmit={async (note) => {
            await submitReason(note)
          }}
        />
      )}

      {/* T-53：进化历史（只读弹窗，独立于上面的理由输入弹窗） */}
      {historyFor && <RevisionsModal insight={historyFor} onClose={() => setHistoryFor(null)} />}

      {/* E11②：详情预览弹窗（更新说明 + compare + 完整理由 + 检测时间）。
          理由用与卡面同一份剥离结果 —— 弹窗开着时约束原文仍只出现一次（页面说明条）。 */}
      {detailFor && (
        <InsightDetailModal
          insight={detailFor}
          rationaleWithoutConstraint={reasonByCard.get(detailFor.id)?.text ?? (detailFor.rationale || '')}
          constraintStripped={reasonByCard.get(detailFor.id)?.stripped ?? false}
          /* 机读依据的人读标签由**本页**算（同一份 evidenceLabel），弹窗不复制第二套判据 */
          evidenceLabels={(detailFor.evidence || []).map(evidenceLabel)}
          onClose={() => setDetailFor(null)}
        />
      )}
    </V4Shell>
  )
}
