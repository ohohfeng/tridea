/**
 * 提醒 Tab —— **建议（insights）摘要监督**（老板 2026-09-30 口径）。
 *
 * 老板原话：「提醒就监督『建议』卡片的摘要内容吧。『今日』放到才是和『任务』有关的内容。」
 * ⇒ 职责边界：**提醒只管建议**（不掺任务、不掺纸条）；**今日才管任务**。
 *
 * 三段（从用户角度：打开就知道「有没有建议在等我 / 搁置了哪些 / 最近处理过什么」）：
 *   ① **待我拍板** = `new`（真正在等决策）
 *   ② **已搁置**   = `snoozed`（我搁着的；**不再藏起来** —— 上一版把 8 条全藏了，页面彻底空转）
 *   ③ **最近处理过** = 最近 adopted / dismissed（**兜底：保证永不空转**，也是「监督摘要」的延伸）
 *
 * 上游类（`agent:upstream-check`）在各段内用次要色 + 「只读」标注，不抢主位（已裁决 C 暂不处理）。
 */
import type { ReactNode } from 'react'

export interface Reminder {
  id: string
  /** upstream = 上游版本更新（agent:upstream-check 落卡）；other = 其它建议 */
  kind: 'upstream' | 'other'
  title: string
  meta: string
  version?: string
  state: 'new' | 'snoozed' | 'adopted' | 'dismissed'
  /** 处理时间（`decided_at`，缺失回落 `created_at`）—— 「最近处理过」段**按它倒序**。 */
  decidedAt?: string | null
}

interface Props {
  active: boolean
  /** 全部建议（面板自己按 state 分三段）—— 由 App 传入。 */
  reminders: Reminder[]
  onClearAll: () => void
  onOpen: (r: Reminder) => void
  onOpenInsights: () => void
  upstreamIcon: ReactNode
  otherIcon: ReactNode
}

export default function RemPane({ active, reminders, onClearAll, onOpen, onOpenInsights, upstreamIcon, otherIcon }: Props) {
  const decide = reminders.filter((r) => r.state === 'new')
  const snoozed = reminders.filter((r) => r.state === 'snoozed')
  /* ⚠️ 核实抓到：修前这里是 `filter(...).slice(0, 5)` —— 拿的是**上游传入顺序**的前 5 条，
     而那个顺序是按 state 分组、组内「非上游优先」，**与时间无关** ⇒ 段名叫「最近」却没按时间排（名实不符）。
     改为按 `decidedAt`（后端 `decided_at`，缺失回落 `created_at`）倒序。 */
  const recent = reminders
    .filter((r) => r.state === 'adopted' || r.state === 'dismissed')
    .sort((a, b) => String(b.decidedAt || '').localeCompare(String(a.decidedAt || '')))
    .slice(0, 5)

  const Row = (r: Reminder) => (
    <div className="rem" key={r.id} title="点击打开主界面的建议页" onClick={() => onOpen(r)}>
      <span className="ic" style={{ background: r.kind === 'upstream' ? 'var(--taro)' : 'var(--accent-soft)', color: r.kind === 'upstream' ? '#5E4B76' : 'var(--accent)' }}>
        {r.kind === 'upstream' ? upstreamIcon : otherIcon}
      </span>
      <div className="tx">
        {r.title}
        <div className="tm">{r.meta}</div>
      </div>
    </div>
  )

  const Sec = ({ label, count, color, note, dim }: { label: string; count: number; color: string; note?: string; dim?: boolean }) => (
    <div className="td-sec" style={dim ? { opacity: 0.72 } : undefined}>
      <span className="dot" style={{ background: color }} />
      {label} · {count}
      {note ? <span style={{ fontWeight: 500, color: 'var(--muted)' }}>{note}</span> : null}
      <span className="line" />
    </div>
  )

  const empty = decide.length === 0 && snoozed.length === 0 && recent.length === 0

  return (
    <div className={'tabpane rem-pane' + (active ? ' on' : '')} data-pane="rem">
      <div className="rem-new">
        <button className="cap-btn" onClick={onClearAll}>全部已读（只清红点，不改建议状态）</button>
      </div>
      <div className="rem-list">
        {empty ? (
          <div className="td-empty" data-empty="confirmed">
            <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="var(--muted)" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round">
              <circle cx="12" cy="12" r="9" />
              <path d="M8.5 12.5l2.5 2.5 4.5-5" />
            </svg>
            <div style={{ marginTop: 4 }}>建议页里还没有任何条目（确知为空）</div>
          </div>
        ) : (
          <>
            {decide.length > 0 && (
              <div data-rem-section="decide">
                <Sec label="待我拍板" count={decide.length} color="var(--accent)" />
                {decide.map(Row)}
              </div>
            )}
            {snoozed.length > 0 && (
              <div data-rem-section="snoozed">
                <Sec label="已搁置" count={snoozed.length} color="var(--warn)" note="（我搁着的，可再翻出来）" />
                {snoozed.map(Row)}
              </div>
            )}
            {recent.length > 0 && (
              <div data-rem-section="recent">
                <Sec label="最近处理过" count={recent.length} color="var(--muted)" note="（按处理时间，回看无需动作）" dim />
                {recent.map(Row)}
              </div>
            )}
          </>
        )}
        <div style={{ padding: '10px 8px 2px', fontSize: 11, color: 'var(--muted)' }}>
          提醒只监督**建议**；任务相关的看「今日」Tab 或
          <span role="button" style={{ textDecoration: 'underline', cursor: 'pointer' }} onClick={onOpenInsights}> 打开主界面建议页</span>
        </div>
      </div>
    </div>
  )
}
