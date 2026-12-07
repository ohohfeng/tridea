/**
 * 今日 Tab —— W2′（2026-09-29）改为**与主界面同口径**的「流水线四格 + 三段」。
 *
 * 为什么改（老板 2026-09-29：「插件没有对齐 tridea 软件的改版，上面还显示 今天要做、已逾期 这些参数呢」）：
 *   本文件原先是 2026-09-10 那份原型的 1:1 复刻（三格 = 今天要做/已逾期/今日完成，
 *   分段 = 已逾期/今天/稍后），而**整套「按期限」口径已被老板授权废弃**：
 *     · `due_at` **全库非空 0**（实测 199 张卡；老板原话「目前不设限期」）——
 *       字段本身也已从挂件 api.ts 移除（f89f78eb，老板 2026-09-30 拍板「删干净」）；
 *     · 主界面 `services/today.ts` 的 `todayCount`/`groupTodayTasks`/`TodayGroups` **已退役**，
 *       四格与分段**已改按状态**（E33/task-68、E34/task-69）。
 *   ⇒ 旧实现的两个格子恒为 0/空、两个分段永不出现，等于在复刻一个已不存在的界面。
 *
 * 现在的口径（**与主界面 TodayPage 同源同判据**）：
 *   四格：待分拣 inbox ｜ 已受理 planned ｜ 进行中 doing（>0 时强调色）｜ 今天完成 doneToday
 *        数字取后端 `total` 真值（不受 size 上限截断）；取不到显示 `—`（**不写 0** ——
 *        「取不到」与「没有」必须可分，E32/task-67）。
 *   三段：**进行中（置顶）** → 待分拣 → 已受理
 *        挂件窗口小、列表位稀缺 ⇒ 优先给「正在动」与「等你分拣」；「今天完成」只占四格、不占列表位。
 *        段序是**流水线顺序**不是优先级列表（老板 E34 明确纠正过），故不重排。
 */
import { useEffect, useMemo, useRef, useState } from 'react'

import type { ReactNode } from 'react'
import { IconLock } from '../icons'
import { reviewChipCls, reviewLabel, reviewTitle, type Task } from '../api'

interface Props {
  active: boolean
  /** 只含 open 状态（inbox/planned/doing）—— 与主界面分段同源。 */
  open: Task[]
  /** 四格真值：三个 open 状态的 `total` + 「今天完成」张数；`null` = 取不到 ⇒ 显示 `—`。 */
  totals: { inbox: number; planned: number; doing: number; doneToday: number } | null
  /** 「今天完成」的卡（折叠段用）—— 它同时是**复核徽标唯一可见处**（T-54 凭据）。 */
  doneToday: Task[]
  projName: (id: string | null) => string
  byLabel: (src: string) => { cls: string; text: string }
  checkIcon: ReactNode
  onToggle: (t: Task) => void
  /** 「最新动过」时间格式化（与主界面同口径：时间用于记录/找回，一律保留）。 */
  stamp: (iso: string | null | undefined) => string
}

export default function TodayPane({ active, open, totals, doneToday, projName, byLabel, checkIcon, onToggle, stamp }: Props) {
  /* 「今天完成」段默认折叠：挂件窗口小，列表位优先给「正在动」与「等你分拣」；
     但**不能删** —— 删了就看不出「谁用什么方法验的」（T-54/E85 的价值点），故折叠保留。 */
  const [showDone, setShowDone] = useState(false)
  /* be9deb8c：实装原型 #scrollHint「已经到底了」（原型 :342 元素 + :619-639 脚本）。
     为什么实装而不是豁免：今日页实测常超一屏（16 行），触底提示有真实用处；
     且原型已有完整行为与 CSS（prototype.css:265-273），挂件此前**只搬了 CSS** ——
     属"半搬迁"（看 CSS 会以为做了），卡面明令不许留成沉默的半成品。
     ⚠️ 逐字对齐原型行为：**方向感知**（只有向下滚动触底才提示 —— 从顶部下滚的瞬间
     scrollTop 仍 <4，不判方向就会误报"到顶"）+ 节流锁（提示未消失前不重复触发）。 */
  const [hintOn, setHintOn] = useState(false)
  const listRef = useRef<HTMLDivElement | null>(null)
  useEffect(() => {
    const el = listRef.current
    if (!el) return
    let lastTop = 0
    let lock = false
    let showTimer = 0
    let unlockTimer = 0
    const onScroll = () => {
      const goingDown = el.scrollTop > lastTop
      lastTop = el.scrollTop
      if (lock) return
      /* ⚠️ **内容不溢出时不提示**（验收抓到的缺陷）：`scrollHeight == clientHeight` 时
         `scrollHeight − scrollTop − clientHeight` 恒为负 ⇒ 判据恒成立，但那时根本没有
         "到底"这回事（列表一屏就装下了）。原型没这问题是因为它的容器永远有滚动条；
         挂件今日页在卡少时会一屏装下 ⇒ 必须显式排除。 */
      if (el.scrollHeight <= el.clientHeight) return
      /* 触底判据（与原型同：4px 容差）—— 只有向下滚动触底才提示 */
      if (el.scrollHeight - el.scrollTop - el.clientHeight < 4) {
        if (!goingDown) return
        lock = true
        setHintOn(true)
        showTimer = window.setTimeout(() => {
          setHintOn(false)
          /* 消失动画结束后才解锁（原型是 300ms） */
          unlockTimer = window.setTimeout(() => { lock = false }, 300)
        }, 3000)
      }
    }
    el.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      el.removeEventListener('scroll', onScroll)
      window.clearTimeout(showTimer)
      window.clearTimeout(unlockTimer)
    }
  }, [])
  const sections = useMemo(() => {
    const byStatus = (st: string) => open.filter((t) => t.status === st)
    return { doing: byStatus('doing'), inbox: byStatus('inbox'), planned: byStatus('planned') }
  }, [open])

  const doingLatest = useMemo(() => {
    const ms = sections.doing.reduce((m, t) => {
      const v = t.updated_at ? new Date(t.updated_at).getTime() : 0
      return isNaN(v) ? m : Math.max(m, v)
    }, 0)
    return ms ? stamp(new Date(ms).toISOString()) : ''
  }, [sections.doing, stamp])

  const Card = ({ t }: { t: Task }) => {
    const done = t.status === 'done'
    return (
    <div className={'task-row' + (done ? ' done' : '')} key={t.id}>
      <span
        className={'check' + (done ? ' on' : '')}
        role="button"
        title={done ? '已完成（需在主界面恢复）'
          : t.status === 'doing' && (t.source || '').startsWith('agent:') ? 'agent 占用中，UI 只读'
          : '标记完成（需备注）'}
        onClick={() => onToggle(t)}
      >
        {done ? checkIcon : null}
      </span>
      <div className="tx">
        <div className="tt">{t.title}</div>
        <div className="meta">
          <span className={byLabel(t.source).cls}>{byLabel(t.source).text}</span>
          <span className={'chip ' + `p${t.priority}`}>{`P${t.priority}`}</span>
          {/* f89f78eb：与**主界面 TodayPage 同文案同图标**（老板 2026-09-30 拍板「跟主界面」）。
              两件事分开表达，别混成一个 chip：
                · `agent:` 在动 ⇒ 「🔒 agent 执行中」（谁在动 —— 主界面同款）
                · 普通 doing    ⇒ 「进行中」（卡在什么状态） */}
          {t.status === 'doing' && (t.source || '').startsWith('agent:')
            ? <span className="chip agent" style={{ display: 'inline-flex', alignItems: 'center', gap: 3 }}>
                <IconLock size={9} /> agent 执行中
              </span>
            : t.status === 'doing' && <span className="chip doing">进行中</span>}
          <span className="chip soft">{projName(t.project_id)}</span>
          {/* 完成态复核徽标（文案与配色逐字对齐主界面 services/review.ts）。 */}
          {done && <span className={reviewChipCls(t)} title={reviewTitle(t)}>{reviewLabel(t)}</span>}
          {t.updated_at && <span className="chip soft" title="最近动过">{stamp(t.updated_at)}</span>}
        </div>
      </div>
    </div>
    )
  }

  const Section = ({ label, color, items, hint }: { label: string; color: string; items: Task[]; hint?: string }) =>
    items.length === 0 ? null : (
      <>
        <div className="td-sec">
          <span className="dot" style={{ background: color }} />
          {label}
          {hint ? <span style={{ fontWeight: 500, color: 'var(--muted)' }}>{hint}</span> : null}
          <span className="line" />
        </div>
        {items.map((t) => <Card key={t.id} t={t} />)}
      </>
    )

  const cell = (key: 'inbox' | 'planned' | 'doing' | 'doneToday', label: string, color?: string) => (
    <div className="td-stat" data-stat={key} data-stat-value={totals ? totals[key] : ''}>
      <div className="n" style={{ color }}>{totals ? totals[key] : '—'}</div>
      <div className="l">{label}</div>
    </div>
  )

  return (
    <div className={'tabpane' + (active ? ' on' : '')} data-pane="today">
      <div className="td-stats">
        {cell('inbox', '待分拣')}
        {cell('planned', '已受理')}
        {cell('doing', '进行中', totals && totals.doing > 0 ? 'var(--accent)' : undefined)}
        {cell('doneToday', '今天完成', 'var(--ok)')}
      </div>
      <div className="td-list" ref={listRef}>
        {/* be9deb8c：原型 :342 的「已经到底了」提示（CSS 已在 prototype.css:265-273，此前只搬了 CSS） */}
        <div className={'scroll-hint' + (hintOn ? ' show' : '')} data-scroll-hint={hintOn ? 'show' : 'idle'}>
          已经到底了
        </div>
        {open.length === 0 ? (
          <div className="td-empty" data-empty="confirmed">没有待分拣的卡（确知为空）</div>
        ) : (
          <>
            <Section label="进行中" color="var(--accent)" items={sections.doing} hint={doingLatest ? `最新动过 ${doingLatest}` : ''} />
            <Section label="待分拣" color="var(--sky)" items={sections.inbox} />
            <Section label="已受理" color="var(--taro)" items={sections.planned} />
          </>
        )}
        {/* 「今天完成」折叠段：默认收起（不占常驻位），展开可见**复核徽标**。
            它同时是挂件里唯一能看到 T-54 完成凭据的地方（谁 + 用什么方法验的）。 */}
        {doneToday.length > 0 && (
          <div data-section="today-done">
            <div
              className="td-sec"
              role="button"
              style={{ cursor: 'pointer' }}
              onClick={() => setShowDone((v) => !v)}
              data-done-toggle={showDone ? 'open' : 'closed'}
            >
              <span className="dot" style={{ background: 'var(--ok)' }} />
              今天完成 · {doneToday.length}
              <span style={{ fontWeight: 500, color: 'var(--muted)' }}>{showDone ? '（收起）' : '（展开看复核）'}</span>
              <span className="line" />
            </div>
            {showDone && doneToday.map((t) => <Card key={t.id} t={t} />)}
          </div>
        )}
      </div>
    </div>
  )
}
