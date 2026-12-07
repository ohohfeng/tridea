import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Activity, Loader2, Lock, Plus, RefreshCw } from 'lucide-react'
import { ensureTaskStats, getTaskStatsSnapshot, invalidateTaskStats, subscribeTaskStats } from '../services/taskStatsStore'
import { V4Shell } from '../components/V4Shell'
import { DoneNoteModal } from '../components/DoneNoteModal'
import { projColorOf } from '../services/projectColor'
import { isUncheckedDone, reviewChipCls, reviewLabel, reviewState as reviewStateOf, reviewTitle } from '../services/review'
import { ACTIVITY_LATEST_DEFAULT_MAX, createTask, getActivity, getActivityLatest, getIssueIndex, getLineage, getLineageBySource, getNotes, getNotesSummary, getProjects, getTasks, getTaskSteps, updateTask, updateTaskStepStatus, type ActivityEntry, type IssueIndex, type IssueIndexRow, type LineageListItem, type Note, type Project, type Task, type TaskStatus, type TaskStep } from '../services/api'
import { parseUtc } from '../services/date'

// 受控副本：单一来源在 backend/app/constants.py
const TASK_STATUSES: TaskStatus[] = ['inbox', 'planned', 'doing', 'done', 'dropped']
//: 终态（单一来源 = backend/app/constants.py 的 TASK_STATUS_TERMINAL）。
//: 用途：① **建卡只能是入口态**（F-01：终态一律 422）② **离开终态必须带理由**（F-02）。
const TERMINAL_STATUSES: TaskStatus[] = ['done', 'dropped']
//: 入口态 = 可建卡的状态（F-01 后端判据的同源副本）。
const ENTRY_STATUSES: TaskStatus[] = TASK_STATUSES.filter((s) => !TERMINAL_STATUSES.includes(s))
//: 界面重开的理由文案：**人话**（它会被写进 activity.detail.reopen 给后人读），不是机器码。
const REOPEN_REASON_RESTORE = '误结算纠正（界面：恢复为未完成）'
const REOPEN_REASON_SWITCH = '误结算纠正（界面：把终态卡改回进行中状态）'
const PRIORITY_LABELS = ['P0', 'P1', 'P2', 'P3']


const PRIORITY_CHIP = (p: number) => (p <= 0 ? 'chip p0' : p === 1 ? 'chip p1' : 'chip soft')

// T-51：步骤状态徽标
const STEP_LABEL: Record<string, string> = {
  pending: '待处理', in_progress: '进行中', done: '已完成', failed: '已失败',
}
const stepChip = (s: string) => {
  if (s === 'done') return { background: 'rgba(76,175,80,.15)', color: '#4caf50' }
  if (s === 'in_progress') return { background: 'rgba(33,150,243,.15)', color: '#2196f3' }
  if (s === 'failed') return { background: 'rgba(244,67,54,.15)', color: '#f44336' }
  return { background: 'var(--surface2)', color: 'var(--muted)' }
}

/** L6 交接：evidence 前缀约定（与后端 EVIDENCE_PREFIXES 同源）——
 *  note:<纸条id> / issue:<ISS-id> / doc:<仓内路径> / commit:<hash> / file:<仓内路径>，其余归 other。
 *  纯约定，不做逐项校验；这里只读展示，不解释、不跳转。 */
const EVIDENCE_PREFIXES = ['note', 'issue', 'doc', 'commit', 'file'] as const
/** 分组键 = 前缀表 + other 兜底组，**由常量派生**（不是第二份字面量）。
 *  F-10 实测的失败形态：写死第二份时，加了一个前缀却漏改分组键 ⇒
 *  groups[prefix] === undefined ⇒ 渲染时 .push 抛 TypeError ⇒ 整张卡面崩。
 *  派生之后这个失败形态在结构上不可能出现（渲染处同样走这个常量）。 */
const EVIDENCE_GROUP_KEYS = [...EVIDENCE_PREFIXES, 'other']
const EVIDENCE_LABEL: Record<string, string> = {
  note: '纸条', issue: '问题', doc: '长文', commit: '提交', file: '文件', other: '其它',
}

function groupEvidence(evidence: unknown[] | null | undefined) {
  const groups: Record<string, string[]> = Object.fromEntries(
    EVIDENCE_GROUP_KEYS.map((p) => [p, [] as string[]] as const),
  )
  for (const ev of evidence || []) {
    const s = typeof ev === 'string' ? ev : String(ev ?? '')
    const idx = s.indexOf(':')
    const prefix = idx > 0 ? s.slice(0, idx).trim().toLowerCase() : ''
    if (EVIDENCE_PREFIXES.includes(prefix as (typeof EVIDENCE_PREFIXES)[number])) groups[prefix].push(s)
    else groups.other.push(s)
  }
  return groups
}

/** 看板列 = 状态列（原型 tasks.js TCOLS：按状态分列，dot 用状态色而非项目色）。
 *  看板承载 open 工作流，完成卡归入顶部「已完成」复查页。
 *  已完成卡不单独占据持续增长的主页列，避免归档记录拖长看板。
 *  hint = 空列占位文案（把"空"变成一句流程提示）。
 *
 *  E29/task-61：展示与交互口径：
 *   · 状态修改使用下拉控件，拖动入口已移除，hint 不再提示拖入。
 *   · inbox/planned 的展示名对应同一工作流的两个受理档位，
 *     状态值 `inbox`/`planned` 保持不变，它们是 policy 状态机、CLI、挂件和 agent 规程
 *     共用的契约，显示名称变化不能改变状态值。
 *   · inbox 表示已创建但尚未分拣的工作；planned 表示已受理、记入待办的工作。
 *     这两个状态不以创建者身份或是否设置期限区分，
 *     也不能由某次列表中的记录数量推导状态的业务含义。
 *     展示名「待分拣 → 已受理」体现未受理与已受理的档位差异，
 *     两者使用同一中性色；进行中使用强调色突出当前执行状态。
 *     与顶部焦点针既有的「待分拣」口径一致（依据 `docs/taskboard/T-55-decision-drag-inbox-due-layout.md` §2.2）。 */
/** 看板列为「待分拣 / 进行中 / 待复核」。
 *  · `planned`（已受理）移出状态列，仍保留原状态值与兼容读取路径。
 *    它仍是 policy、CLI 与挂件共用的契约，不应随列配置更名或删除。
 *    已受理记录可通过对应筛选或兼容入口读取，不与新状态混用。
 *  · `review`（待复核）= `status=done` 且**未复核**（`isUncheckedDone`：checked_by/check_method 缺其一）
 *    该列是已完成任务的复核视图，属于派生态，不是新增状态值。 */
type BoardColKey = 'inbox' | 'doing' | 'review'
/** 待复核列只渲染前 N 张，避免大量完成卡把整页高度拉长。
 *  上限只影响渲染（列头 total 仍是全库真值），超出部分给一行「还有 N 张 → 去已完成页看」。 */
const REVIEW_COL_CAP = 8
/** task-3（2026-11-15，ready 消费面）：待分拣列**只渲染前 N 张新鲜卡**（沉底卡不占这个数）。
 *  与 REVIEW_COL_CAP 同族问题：inbox 列此前 `cap=null` 无上限直渲，老卡会把列拉长。
 *  超出部分给「显示全部 N 张」toggle（列内本地状态，不发新请求）。 */
const INBOX_COL_CAP = 15
/** task-3：沉底判定阈值 —— status=inbox 且 updated_at 早于 now−30 天（零触碰）。
 *  纯视图计算：updated_at 已在数据里，**不发新请求、不改任何状态**。 */
const SUNK_DAYS = 30
const SUNK_MS = SUNK_DAYS * 86400000
const TCOLS: { key: BoardColKey; label: string; color: string; hint: string }[] = [
  { key: 'inbox', label: '待分拣', color: 'var(--muted)', hint: '刚挂进来、还没人看过的（点卡片可改状态／归属）' },
  { key: 'doing', label: '进行中', color: 'var(--accent-ink)', hint: '正在办的（占住注意力的就这一列）' },
  { key: 'review', label: '待复核', color: 'var(--warn-ink)', hint: '已完成但缺复核凭据（checked_by / check_method）—— 需要人过一眼' },
]
/** 扁平瀑布流的空态文案（按 tab 取值）。
 *  `doing` / `unclaimed` 使用状态过滤，过滤后不适合继续按全部状态分列；
 *  `issue` 是**来源前缀过滤**（2026-10-21 候选 G M2：同样结构性恒空 ⇒ 同样走扁平流）。
 *  提成常量而不是嵌套三元：三分支的 `a ? x : b ? y : z` 是人读最差的形态，
 *  且每加一个 tab 就要改一次判断（本仓「形态服务于内容」的同一判据）。 */
const FLAT_EMPTY_TEXT: Record<string, string> = {
  doing: '此刻没有正在办的卡',
  unclaimed: '没有无人认领的在办卡',
  /* WS-G：`issue` 已改走 IssueFace 双段视图（存量 + 在账，各有自己的三态空态），
     不再复用扁平流的单一空态文案 —— 那条文案只覆盖「没有 issue 卡」，会把
     「索引取不到」也说成"没有」。这里留键只为兼容 Record 索引（永不到达）。 */
  issue: '',
}
/** 展示名（**键是状态值本身，不随改名变化**）：下拉、chip、toast 都读这里。 */
const STATUS_LABEL: Record<string, string> = {
  inbox: '待分拣', planned: '已受理', doing: '进行中', done: '已完成', dropped: '已废弃',
}

function errMsg(e: any): string {
  const d = e?.response?.data?.detail
  if (typeof d === 'string') return d
  if (Array.isArray(d) && d.length) return d[0]?.msg || '请求失败'
  return e?.message || '网络异常，请稍后重试'
}

const pad = (n: number) => String(n).padStart(2, '0')

/** 原型 taskCard 的时间戳（⏱ MM-DD HH:mm） */
const fmtStamp = (iso: string | null | undefined) => {
  if (!iso) return ''
  const d = parseUtc(iso)
  if (isNaN(d.getTime())) return ''
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

/** task-3（ready 消费面）：open 卡年龄的相对天数标签 —— <1d「今天」，否则 `Nd`。
 *  纯函数、零请求；title 里放绝对创建时间（卡上已有 fmtStamp 时间戳，chip 是给人扫一眼的）。 */
function ageLabel(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = parseUtc(iso)
  if (isNaN(d.getTime())) return ''
  const days = Math.floor((Date.now() - d.getTime()) / 86400000)
  return days < 1 ? '今天' : `${days}d`
}

/** 来源徽章（与 TodayPage 同规则） */
function SourceChip({ source }: { source: string }) {
  if (!source || source === 'manual') return null
  if (source.startsWith('agent:')) return <span className="chip agent">{source.slice(6)}</span>
  if (source.startsWith('note:')) return <span className="chip" style={{ background: 'var(--lemon)', color: '#5C480B' }}>来自想法</span>
  if (source.startsWith('spec:')) return <span className="chip soft">来自 Spec</span>
  if (source.startsWith('insight:')) return <span className="chip" style={{ background: 'var(--accent-soft)', color: 'var(--accent-ink)' }}>来自建议</span>
  return <span className="chip soft">{source}</span>
}

/** 来源的可读标签（展开详情用；原始串可能是 note:uuid 这类内部 id，不适合直接示人） */
function sourceLabel(source: string): string {
  if (!source || source === 'manual') return '人工创建'
  if (source.startsWith('agent:')) return `${source.slice(6)}（agent）`
  if (source.startsWith('note:')) return '来自想法'
  if (source.startsWith('spec:')) return '来自 Spec'
  if (source.startsWith('insight:')) return '来自建议'
  return source
}

/** 3090cc04：归属徽标的短形（agent:xxx → x） */
const ownerShort = (o: string | null | undefined) =>
  !o ? '' : o.startsWith('agent:') ? o.slice(6) : o

/* T-54 的复核徽标文案/配色/判据**已抽到 `services/review.ts`**（E85/卡 8b2a262f）。
   原因：今日页也要显示同一枚徽标，而复制一份 = 造出第二套口径（本仓刚为
   `CHECK_METHODS` 付过这种代价）。这里保留 import，用法逐字不变。 */

/** activity_log action → 中文短标签（右栏动态流用；未登记的 action 原样显示） */
const ACT_LABEL: Record<string, string> = {
  create: '新建', update: '改状态', done: '完成', note: '留言',
  duplicate_complete: '重复完成', claim_override: '越权领取',
  lineage_complete: '闭环', lineage_adopt: '采纳', lineage_reject: '否决',
  lineage_fork: '分叉', lineage_merge: '合并', lineage_revive: '复活',
}

/** 动态流的动作人短形（agent:hermes-cron → hermes-cron） */
const actorShort = (a: string | null | undefined) =>
  !a ? '?' : a.startsWith('agent:') ? a.slice(6) : a

/** 2026-10-28「做完没结」治理：latest note 的完成证据判据（只用于**显示提醒**，不改状态）。
 *  ⚠️ 本常量与 backend/scripts/patrol_zombie_audit.py::EVIDENCE_WORDS **逐字同源**
 *  （tests/test_patrol_zombie_audit.py 的源码对照用例会机械校验；改一边必须改另一边）。
 *  刻意**不含裸「完成」**：裸词会把「未完成/尚不能完成/不打算完成」误报成完成证据；
 *  两套否定正则必然漂移 ⇒ 用同一份强短语常量，才是可机械对齐的口径。 */
const ACCEPTANCE_EVIDENCE_WORDS = [
  '实现完成', '交付完成', '已实现并上线', '已改并验证', '已修复并上线',
  '已上线', '已部署', '待验收', '已修', '结案', 'commit',
]
const hasCompletionEvidence = (note: string | null | undefined): boolean =>
  !!note && ACCEPTANCE_EVIDENCE_WORDS.some((w) => note.includes(w))

/** 卡面「轨迹」区的谱系节点类型 → 中文语义 / 颜色。
 *  局部副本（同 TASK_STATUS_LABEL 的处理）：单一来源是 LineagePage 的 NODE_META
 *  （`LineagePage.tsx:11-24`）/ 后端 `constants.LINEAGE_NODE_TYPES`；跨页 import 一个 page 模块
 *  会把整张画布拖进任务页 bundle，故此处只抄展示用的两个字符串。
 *  ⚠️ 一律走 `nodeMetaOf()` 兜底：直接索引未登记类型会抛 TypeError → React 整树卸载
 *  （T-40b 血泪教训：谱系页曾因此 0 节点整页白屏）。 */
const NODE_TYPE_META: Record<string, { label: string; color: string }> = {
  promote: { label: '提升想法', color: 'var(--sky)' },
  complete: { label: '完成任务', color: 'var(--mint)' },
  adopt: { label: '采纳建议', color: 'var(--accent-ink)' },
  reject: { label: '否决方案', color: 'var(--warn-ink)' },
  fork: { label: '候选方案', color: 'var(--mint)' },
  revise: { label: '修订建议', color: 'var(--taro)' },
}
const nodeMetaOf = (t: string) => NODE_TYPE_META[t] ?? { label: t || '未知类型', color: 'var(--muted)' }

/** 轨迹三类事件的配色（步骤 / 动态 / 谱系，用图标+色区分；色取既有 CSS 变量）。 */
const TRACE_KIND: Record<'step' | 'activity' | 'lineage', { label: string; color: string; chip: { background: string; color: string } }> = {
  step: { label: '步骤', color: 'var(--sky)', chip: { background: 'rgba(33,150,243,.15)', color: '#2196f3' } },
  activity: { label: '动态', color: 'var(--accent-ink)', chip: { background: 'var(--accent-soft)', color: 'var(--accent-ink)' } },
  lineage: { label: '谱系', color: 'var(--taro)', chip: { background: 'var(--surface2)', color: 'var(--muted)' } },
}

/** 轨迹一条事件（三类合并后的统一形状）。 */
interface TraceEvent {
  key: string
  kind: 'step' | 'activity' | 'lineage'
  /** ISO 时间；缺时间的事件排到最后（而不是被当成 1970 排到最前） */
  at: string | null
  actor: string
  /** 中文动作短语（已完成 / 改状态 / 采纳建议 …） */
  label: string
  /** 一行摘要（note / 步骤标题 / 节点 id） */
  text: string
}

/** 轨迹排序：按时间**倒序**（最近的在最前）；无时间的排末尾，同时间按 key 稳定排序。 */
function sortTraceDesc(events: TraceEvent[]): TraceEvent[] {
  const ts = (e: TraceEvent) => {
    const d = e.at ? parseUtc(e.at) : null
    return d && !isNaN(d.getTime()) ? d.getTime() : -Infinity
  }
  return [...events].sort((a, b) => ts(b) - ts(a) || a.key.localeCompare(b.key))
}

/* ─────────────────────────── E23：徽标诚实化 + 卡面「最新进展」 ───────────────────────────
 * 看板仅显示有意义的非零徽标，折叠卡提供一行最新进展。
 * 原因：谱系节点与任务生命周期相关，尚未进入谱系的 open 卡可以没有节点。
 * 将这类卡反复显示为「节点 0」，只会重复表达尚未产生记录，
 * 不能据此判断取数是否失败，也不能代替最新进展的来源说明。
 * 子步骤是独立能力，数据经 task steps API 写入，
 * 不能将某次全零统计当成永久无数据或无写入路径的结论。
 * `STEPS_UI_ENABLED` 当前为 false，UI 不显示步骤信息。
 * 呈现规则：
 *     ① 徽标只显示**真值**：`节点 n` 仅当 n>0；**步骤徽标一律不显示**。
 *     ② `nodeCount===0` 时**不显示**一个 0 去冒充计数 —— "还没有/还没开始"由下面那行
 *        「最新进展」如实说明（**信息不丢，只是不再伪装成计数**）；这与上游卡那条规矩同族。
 *     ③ 折叠态多一行「最新进展」，不用展开就能看到线索。
 *     ④ 轨迹明细归时间轴（`#/lineage?node=<最新节点>`，复用既有定位深链），展开区只留文字。
 * ─────────────────────────────────────────────────────────────────────────────────────── */

/** 子步骤（task_steps / step_summary）可经 task steps API 写入。
 *  数据是否为空必须按当前响应判断，不能由历史批次推断全库恒零。
 *  数据能力与 UI 开关分开，写入记录不自动启用页面展示。
 *  步骤徽标、进度条和步骤列表当前统一关闭，
 *  由 `STEPS_UI_ENABLED=false` 控制。
 *  → 置 false 时：不拉 `/api/tasks/{id}/steps`、不渲染步骤徽标/进度条/步骤列表。
 *  → 将来接上数据源要恢复 UI：**把这里改回 true 即可**；渲染与读取代码都留在原处：
 *     徽标（TaskCard 内 `STEPS_UI_ENABLED && stepTotal>0`）、进度条（同上的 `step_summary.done/total`）、
 *     步骤列表（`stepsVer>0 && stepsRef.current.length>0`）、
 *     取数与写入函数 `getTaskSteps` / `updateTaskStepStatus` / `markStep` / `STEP_LABEL`。 */
const STEPS_UI_ENABLED = false

/** E28/task-56：「已完成」复查页**每页条数**（服务端分页，一次只渲染一页 ⇒ DOM 有上界）。
 *  为什么是 50：实测单卡 ≈ 21 个 DOM 节点、≈ 0.9ms 渲染（本机 500/2000/5000 张的曲线，
 *  见 `_audit/.../measure-e28-paging.mjs`）⇒ 50 张 ≈ 1000 节点 / 45ms，翻页无感；
 *  而"全量渲染"在 5000 张时是 **105k 节点 / 7.8s**（同一批数字，改前实测）。 */
const DONE_PAGE_SIZE = 50

/** 看板只承载 open 工作流 ⇒ 按状态分别取（服务端过滤），**不再"取一批全部再前端筛"**。
 *  原因（E28 实测，5000 张 done 卡的夹具）：那种取法下 `size=200` 的一整批会被**已完成卡吃光**
 *  ⇒ 6 张 open 卡一张都渲染不出来（看板空转），而客户端的计数还会跟着偏小。 */
const OPEN_STATUSES = ['inbox', 'planned', 'doing'] as const
const BOARD_BATCH = 200

/** 展开轨迹最多显示的动态条数，避免长历史挤满窄卡；其余显示「另有 N 条」。 */
const TRACE_ACT_MAX = 3

/* ─────────────── E25 修正：窗口边界（"我没查到" ≠ "没有"）───────────────
 * 批量窗口未覆盖完整历史时，不能由窗口内没有事件推断该卡没有动态。
 * 否则折叠行可能显示没有记录，
 * 按卡展开查询却取回历史事件，形成同一张卡的两种相反结论。
 * 根因是批量 `/api/activity?size=200` 只覆盖最近的一个窗口，
 * 较早事件可能位于窗口外；按卡查询具有不同覆盖范围。
 * 因此空态必须记录查询是否覆盖当前卡，不能只看已载入数组是否为空。
 * 规矩（与建议页"没有 / 还没开始 / 取不到 必须区分"同族）：
 *   **只有当窗口确实把该卡的全部历史都覆盖到（批量返回行数 < size）时，才允许下"没有"这种全局否定。**
 * 窗口文案需要如实限定范围，
 * 并保留一次批量请求的设计，避免按卡请求形成 N+1；
 * 每张可见卡各发一次请求会放大首屏延迟，谱系加载同样受此约束。
 * ───────────────────────────────────────────────────────────────────── */

/** 右栏动态流 / 卡面「最新进展」那**一次**批量活动的窗口大小。 */
const FEED_ACTIVITY_SIZE = 200
/** 卡面绩标 / 谱系来源那**一次**批量谱系请求的窗口大小（与 `getLineage(200)` 必须一致）。 */
const LINEAGE_BATCH_LIMIT = 200

/** **窗口是否已满** —— 满了就**不能**由"窗口内没查到"下"没有"的全局结论。
 *  纯函数（只依赖两个数字，无副作用、不读组件状态）⇒ 可离线单测：
 *  验证需覆盖 returned<size、returned===size、returned>size 以及 size 非正值。
 *  **E26/task-51 去留说明**：折叠行的**动态**那半已改走按卡批量端点
 *  （`GET /api/activity/latest`，每卡都有键 ⇒ 不再有窗口），所以活动窗口这个概念从这里退场。
 *  谱系部分仍保留窗口：一次批量 `/api/lineage?limit=200` 有固定上限。
 *  一旦节点数突破 200，"无谱系节点"就必须退成"近 N 条窗口内无谱系节点"（徽标计数少算是另一条挂账）。 */
export function batchWindowFull(returned: number, size: number): boolean {
  return size > 0 && returned >= size
}

/** kind='none' 时的折叠行文案（**E26/task-51 改口径**）。
 *  三种空态必须可区分，不能把取不到或未查询渲染为没有：
 *   · `exact-none`：端点明确回 `null` ⇒ **确知没有** ⇒ 可以写"暂无动态"这种真全局否定；
 *   · `error`：请求失败/超时 ⇒ 「动态未能取到（请求失败）」，**绝不**写成"没有"；
 *   · `not-queried`：未覆盖（超批量上限分批也没拿到 / 该 id 没进请求）⇒ 如实写"未查询"。
 *  谱系那半仍受 `nodeWindowFull` 约束（窗口满就只限定，不下全局否定）。纯函数，可单测。 */
export function noneLatestText(opts: {
  activity: 'exact-none' | 'error' | 'not-queried'
  nodeWindowFull: boolean
  nodeSize: number
  timeText: string
}): string {
  const { activity, nodeWindowFull, nodeSize, timeText } = opts
  const nodePart = nodeWindowFull ? `近 ${nodeSize} 条窗口内无谱系节点` : '无谱系节点'
  if (activity === 'error') return `最新 动态未能取到（请求失败）· ${nodePart} · 最近变更 ${timeText}`
  if (activity === 'not-queried') return `最新 动态未查询（未覆盖）· ${nodePart} · 最近变更 ${timeText}`
  return `最新 暂无动态（确知本卡无动态记录）· ${nodePart} · 最近变更 ${timeText}`
}

/** 卡面「最新进展」一行（三类来源统一形状）。 */
interface CardLatest {
  kind: 'lineage' | 'activity' | 'none'
  at: string | null
  /** 中文动作短语：谱系 = node_type 语义；动态 = ACT_LABEL */
  label: string
  actor: string
  /** 一行摘要：节点 note / 动态 note 或状态迁移；空 = 该来源没给摘要 */
  text: string
  /** 结论范围：`exact`=两个来源都给了确定答案（可下全局否定）；`window`=仅谱系那半受窗口限制。
   *  E26/task-51：动态那半走按卡批量端点（每卡都有键）⇒ 不再是窗口，scope 只由谱系窗口决定。 */
  scope: 'exact' | 'window'
  /** E27/task-54：kind='activity' 时这是该条动态的 **id** —— 展开区据此**跳过同一行**（去重按 id，不按文案）。 */
  refId?: string
}

/** 取某个 task 的**最新**谱系节点（批量分组里按 created_at 最大；无时间者视为最旧）。 */
function latestNodeOf(list: LineageListItem[]): LineageListItem | null {
  let best: LineageListItem | null = null
  let bestTs = -Infinity
  for (const n of list) {
    const d = n.created_at ? parseUtc(n.created_at) : null
    const ts = d && !isNaN(d.getTime()) ? d.getTime() : -Infinity
    if (ts > bestTs || (best && ts === bestTs && n.id > best.id)) {
      best = n
      bestTs = ts
    }
  }
  return best
}

/** 拼「最新进展」：谱系节点与动态都可能是空的，取时间较新的那个；都没有 → kind='none'（不写 0）。
 *  E25：`scope` 由调用方按两个**窗口是否已满**算好后传进来 —— 别在函数里猜（猜不出窗口大小）。 */
function cardLatestOf(node: LineageListItem | null, act: ActivityEntry | null, scope: 'exact' | 'window' = 'exact'): CardLatest {
  const at = (iso: string | null | undefined) => {
    const d = iso ? parseUtc(iso) : null
    return d && !isNaN(d.getTime()) ? d.getTime() : -Infinity
  }
  const nTs = node ? at(node.created_at) : -Infinity
  const aTs = act ? at(act.created_at) : -Infinity
  if (node && nTs >= aTs) {
    const meta = nodeMetaOf(node.node_type)
    return { kind: 'lineage', at: node.created_at ?? null, label: meta.label, actor: node.actor || '', text: node.note || '', scope: 'exact' }
  }
  if (act) {
    // 摘要文本取"最具体的一层"：留言 → 状态迁移 → PATCH 的 changed_keys。
    // ⚠️ `update` 这个 action 在库里既包含改状态、也包含只改优先级/截止/标题，
    //    而 ACT_LABEL 一律叫「改状态」（右栏动态流沿用同一口径）。
    //    这里用后端 PATCH 记的 `detail.changed_keys` / `status_changed` 把摘要说准，
    //    避免只改了优先级却在摘要中声称改了状态。
    const keys = Array.isArray((act.detail as any)?.changed_keys) ? ((act.detail as any).changed_keys as unknown[]).map(String) : []
    const statusChanged = (act.detail as any)?.status_changed === true
    const text =
      act.note ||
      (statusChanged && act.to_status ? `${act.from_status || '—'} → ${act.to_status}` : '') ||
      (keys.length > 0 ? `改 ${keys.join(' / ')}` : act.to_status ? `${act.from_status || '—'} → ${act.to_status}` : '')
    return { kind: 'activity', at: act.created_at ?? null, label: ACT_LABEL[act.action] || act.action, actor: act.actor || '', text, scope: 'exact', refId: act.id }
  }
  return { kind: 'none', at: null, label: '', actor: '', text: '', scope }
}

/** 相对时间：刚刚 / Nm / Nh / Nd / MM-DD（动态流要的是"多久之前"，不是绝对时刻） */const relTime = (iso: string) => {
  const d = parseUtc(iso)
  if (isNaN(d.getTime())) return ''
  const mins = Math.floor((Date.now() - d.getTime()) / 60000)
  if (mins < 1) return '刚刚'
  if (mins < 60) return `${mins}m`
  const h = Math.floor(mins / 60)
  if (h < 24) return `${h}h`
  const days = Math.floor(h / 24)
  if (days < 7) return `${days}d`
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}

const clockNow = () => {
  const d = new Date()
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

const CHECK_SVG = (
  <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="var(--action-text)" strokeWidth="4" strokeLinecap="round" strokeLinejoin="round">
    <polyline points="20 6 9 17 4 12" />
  </svg>
)

/** 线性小图标：扁平描边，stroke 1.6，保持与相邻图标一致。 */
const CLOCK_SVG = (
  <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" style={{ display: 'inline-block', verticalAlign: '-1px' }}>
    <circle cx="12" cy="12" r="9" />
    <polyline points="12 7 12 12 15.5 14" />
  </svg>
)

/* E29/task-64：筛选按内容范围命名，避免把状态视图误写为日期视图。
 *  · `all` 保留键名，展示为「在办」，覆盖 open 工作流而非全部历史。
 *  · `week` 旧判据 `dueT<=weekLim` 无下界，会把逾期也混入本周；该筛选已移除。
 *  · `today` 旧判据混用已过期与进行中，无法准确表达自然日范围。
 *  · 期限信息改为条件文案：未设期限时不以裸 0 冒充确知没有逾期。
 *  · 新增 `doing`（进行中）、`unclaimed`（无人认领）；`ovr` 改名「越权领取」并**移出 chip 区**
 *  依据：`docs/taskboard/T-62-filter-taxonomy.md` §2/§3/§6 + `T-63-filter-ia-and-today-role.md` §6 反方②③。 */
type TimeFilter = 'all' | 'doing' | 'unclaimed' | 'done' | 'planned' | 'issue'

/* ── WS-G（2026-10-24）：「问题」页签 = 存量索引（A）+ 在账纸条（B）双段 ──────────
   为什么拆两段而不合并：两个来源的**计数口径不同、更新频率不同、可改性不同**。
     A 存量 = Hindsight 机械索引（`issue-index.json`），只读、按天生成；
     B 在账 = tridea issue 纸条（kind=issue），可随时改状态。
   合并成一个数字 = 双源合并，会给出一个谁都不认识的数（本任务三条铁律之一）。
   ─────────────────────────────────────────────────────────────────────────── */

/** A 段状态徽标：索引里的状态词（含「待判定」）→ chip 配色。未验证状态一律灰底。 */
const ISSUE_STATUS_CHIP: Record<string, string> = {
  open: 'chip p1',
  'upstream-pending': 'chip p1',
  'worked-around': 'chip soft',
  fixed: 'chip done',
  wontfix: 'chip done',
  '待判定': 'chip soft',
  '冲突': 'chip p0',
}

function IssueFace({ index, indexErr, notes, notesTotal, notesErr, projects, openProject, setOpenProject }: {
  index: IssueIndex | null
  indexErr: string | null
  notes: Note[] | null
  notesTotal: number | null
  notesErr: string | null
  projects: Project[]
  openProject: string | null
  setOpenProject: (p: string | null) => void
}) {
  /* 索引 tag 与项目 slug/name 可能只有大小写差异（如 Demo-App / demo-app）。
     比较时忽略大小写；匹配不到仍显示原 tag，不猜测或改写数据。 */
  const nameOf = (p: string) => {
    if (!p) return '未归属'
    const q = p.toLowerCase()
    // 索引可能给出 slug/name 或 project_id（UUID）；三者都可用于解析显示名。
    return projects.find((x) =>
      String(x.slug).toLowerCase() === q
      || String(x.name).toLowerCase() === q
      || String(x.id).toLowerCase() === q
    )?.name || p
  }
  // 过期提示阈值：**6 小时**（复核建议 3：24h 足够积压一批问题，而 A 段看起来完全正常）。
  // 用 Math.floor 取整小时，别显示「25.7 小时」这种假精度。
  // 2026-10-26（B2）：stale_seconds 可能是 null（generated_at 解析失败）—— null 必须
  // 显示「新鲜度未知」，不能 Math.floor(null/3600)=0 冒充"刚刷新"。
  const staleSeconds = index?.stale_seconds
  const staleHours = typeof staleSeconds === 'number' ? Math.floor(staleSeconds / 3600) : null
  const staleUnknown = Boolean(index) && staleHours === null
  const staleLabel = staleHours !== null && staleHours >= 6
    ? ` · 数据截至 ${staleHours} 小时前`
    : staleUnknown ? ' · 新鲜度未知' : ''
  return (
    <div data-issue-face="1" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
      {/* ── A 段：存量（Hindsight 索引 · 只读）────────────────────────────
         WS-G 复核建议 3：过期要**提到标题层**，不能只靠一条 11.5px 小字 ——
         24 小时足够积压一批问题，而 A 段看起来完全正常。做法：阈值降到 6h，
         过期时 ① 标题追加「（数据截至 N 小时前）」② 容器 opacity .72。 */}
      <section data-issue-seg="stock"
        style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', boxShadow: 'var(--shadow)', padding: 14,
          ...(staleHours !== null && staleHours >= 6 ? { opacity: 0.72 } : {}) }}>
        <div className="flex items-center gap-2 mb-1" style={{ flexWrap: 'wrap' }}>
          <b style={{ fontSize: 13.5, color: 'var(--text)' }}>
            存量 · Hindsight 索引（只读{staleLabel}）
          </b>
          {index && (
            <span className="chip soft" data-issue-stock-total={index.iss_total}>
              {index.iss_total} 个 ISS / {index.memories} 条记忆
            </span>
          )}
        </div>
        {/* 索引过期提示（≥6h）—— 只在**拿得到索引**时才有意义；取不到时下面另有文案 */}
        {staleHours !== null && staleHours >= 6 && (
          <div data-issue-stale="1" data-issue-stale-hours={staleHours}
            className="text-[11.5px] mb-2 px-2.5 py-1.5 rounded"
            style={{ background: 'var(--lemon)', color: '#5C480B' }}>
            索引已 {staleHours} 小时未更新，跑 <code>python -m scripts.issue_index --write-json</code>
          </div>
        )}
        {/* B2：stale_seconds=null（generated_at 解析失败）—— 不许显示成"刚刷新" */}
        {staleUnknown && (
          <div data-issue-stale-unknown="1"
            className="text-[11.5px] mb-2 px-2.5 py-1.5 rounded"
            style={{ background: 'var(--lemon)', color: '#5C480B' }}>
            索引 generated_at 无法解析，<b>无法判断是否过期</b>（不显示为 0）；跑
            <code>python -m scripts.issue_index --write-json</code> 重建。
          </div>
        )}
        {/* A 段空态三态：取不到 / 0 条 / N 条 —— 文案不得混用 */}
        {!index ? (
          <div data-issue-stock-state="unavailable" className="text-[12px] py-3" style={{ color: 'var(--warn-ink)' }}>
            存量不可用（{indexErr || '取不到索引'}）—— 这不代表「没有问题记录」；
            在账数见下方 B 段。索引文件由 <code>python -m scripts.issue_index --write-json</code> 生成。
          </div>
        ) : index.iss_total === 0 ? (
          <div data-issue-stock-state="zero" className="text-[12px] py-3" style={{ color: 'var(--muted)' }}>
            索引里 0 个 ISS（来源 {index.memories} 条记忆）—— 这是「真的没有存量」，
            与「取不到索引」是两回事。
          </div>
        ) : (
          <>
            <div className="text-[11.5px] mb-2" style={{ color: 'var(--muted)' }}>
              按项目累计（点一行展开该项目的 ISS）：状态只认 metadata，未判定就是「待判定」。
            </div>
            <div className="flex flex-wrap gap-2" data-issue-project-list="1">
              {(() => {
                /* 按显示名合并分组：大小写不同的合成 tag（如 Demo-App / demo-app）
                   可能解析到同一项目。total/open 相加，展开取各 tag 的 rows 并集；
                   只合并展示，不改写原始数据。 */
                const merged = new Map<string, { key: string; name: string; total: number; open: number; tags: string[] }>()
                for (const p of index.by_project) {
                  const name = nameOf(p.project)
                  const cur = merged.get(name)
                  if (cur) { cur.total += p.total; cur.open += p.open; cur.tags.push(p.project) }
                  else merged.set(name, { key: p.project, name, total: p.total, open: p.open, tags: [p.project] })
                }
                return [...merged.values()].sort((a, b) => b.total - a.total || a.name.localeCompare(b.name))
              })().map((p) => {
                const on = openProject === p.key
                const rows: IssueIndexRow[] = index.rows.filter((r) => r.projects.some((t) => p.tags.includes(t)))
                return (
                  <div key={p.key} style={{ flex: '1 1 260px', minWidth: 0 }}>
                    <button
                      data-issue-project={p.key}
                      data-issue-project-open={on ? '1' : '0'}
                      data-issue-project-tags={p.tags.join(',')}
                      className="chip soft"
                      style={{ cursor: 'pointer', width: '100%', justifyContent: 'space-between', padding: '6px 10px',
                        ...(on ? { background: 'var(--accent-soft)', color: 'var(--accent-ink)', borderColor: 'var(--accent-ink)' } : {}) }}
                      onClick={() => setOpenProject(on ? null : p.key)}
                    >
                      <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{p.name}</span>
                      <span style={{ whiteSpace: 'nowrap' }}>
                        {p.total} 条{p.open > 0 ? <> · <b style={{ color: 'var(--danger-ink)' }}>{p.open} 未修</b></> : null}
                      </span>
                    </button>
                    {on && (
                      <div data-issue-project-rows={p.key} className="mt-2" style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                        {rows.length === 0 ? (
                          <div className="text-[11.5px]" style={{ color: 'var(--muted)' }}>
                            这个项目在 rows 里没有条目（by_project 与 rows 口径不一致，属索引自身问题）
                          </div>
                        ) : rows.map((r) => (
                          <div key={r.id} data-issue-row={r.id} data-issue-row-status={r.status}
                            className="text-[11.5px] px-2.5 py-1.5 rounded"
                            style={{ background: 'var(--surface2)', border: '1px solid var(--border)' }}>
                            <div className="flex items-center gap-2" style={{ flexWrap: 'wrap' }}>
                              <code style={{ color: 'var(--text)' }}>{r.id}</code>
                              <span className={ISSUE_STATUS_CHIP[r.status] || 'chip soft'}>{r.status}</span>
                              <span style={{ color: 'var(--muted)' }}>×{r.count}</span>
                              <span style={{ color: 'var(--muted)', marginLeft: 'auto' }}>最近 {r.last || '—'}</span>
                            </div>
                            {r.summary && (
                              <div className="mt-1" style={{ color: 'var(--muted)', wordBreak: 'break-word' }}>{r.summary}</div>
                            )}
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          </>
        )}
      </section>

      {/* ── B 段：在账（tridea 纸条 · 只读；改状态走 CLI）────────────────
         2026-10-26（卡 44468b86）：原写「改状态去漂流瓶墙」仍然是错的 —— 墙上只有内容编辑，
         **没有任何状态控件**；真实入口是 CLI「tridea note status <id> <status>」（或 PATCH API）。
         标题只承诺做得到的事：本段只读，指路只指真实入口。 */}
      <section data-issue-seg="ledger"
        style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', boxShadow: 'var(--shadow)', padding: 14 }}>
        <div className="flex items-center gap-2 mb-1" style={{ flexWrap: 'wrap' }}>
          <b style={{ fontSize: 13.5, color: 'var(--text)' }}>在账 · tridea 纸条（只读 · 改状态用 tridea note status）</b>
          {notes && <span className="chip soft" data-issue-ledger-total={notesTotal ?? notes.length}>{notesTotal ?? notes.length} 条</span>}
        </div>
        <div className="text-[11.5px] mb-2" style={{ color: 'var(--muted)' }}>
          这两个数<b>不相加</b>：存量是历史知识、在账是当前待办。改状态：<code>tridea note status &lt;id&gt; &lt;status&gt;</code>（漂流瓶墙只读）。
        </div>
        {/* B 段空态三态：取不到 / 0 条 / N 条 */}
        {!notes ? (
          <div data-issue-ledger-state="unavailable" className="text-[12px] py-3" style={{ color: 'var(--warn-ink)' }}>
            在账取不到（{notesErr || '请求失败'}）—— 不是「没有在账」。
          </div>
        ) : (notesTotal ?? notes.length) === 0 ? (
          <div data-issue-ledger-state="zero" className="text-[12px] py-3" style={{ color: 'var(--muted)' }}>
            在账 0 条：现在没有挂着的 issue 纸条。挂账：<code>note add --kind issue --status open -p &lt;项目&gt;</code>
          </div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            {notes.map((n) => (
              <div key={n.id} data-issue-note={n.id} data-issue-note-status={n.status || ''}
                className="text-[11.5px] px-2.5 py-1.5 rounded"
                style={{ background: 'var(--surface2)', border: '1px solid var(--border)' }}>
                <div className="flex items-center gap-2" style={{ flexWrap: 'wrap' }}>
                  <span className={n.status === 'fixed' || n.status === 'wontfix' ? 'chip done' : 'chip p1'}>
                    {n.status === 'fixed' ? '已修' : n.status === 'wontfix' ? '不修' : n.status === 'working' ? '处理中' : '待修'}
                  </span>
                  <span style={{ color: 'var(--muted)' }}>{nameOf(n.project_id || '')}</span>
                  <span style={{ color: 'var(--muted)', marginLeft: 'auto' }}>{n.created_at?.slice(0, 10)}</span>
                </div>
                <div className="mt-1" style={{ color: 'var(--text)', wordBreak: 'break-word' }}>{n.content.slice(0, 80)}</div>
              </div>
            ))}
            {notesTotal != null && notesTotal > notes.length && (
              <div className="text-[11px]" style={{ color: 'var(--muted)' }}>
                共 {notesTotal} 条，这里只显示最近 {notes.length} 条（去漂流瓶墙的「问题」视图继续加载）。
              </div>
            )}
          </div>
        )}
      </section>
    </div>
  )
}


export function TasksPage() {
  const taskStatsSnapshot = useSyncExternalStore(subscribeTaskStats, getTaskStatsSnapshot)
  const seenGeneration = useRef(taskStatsSnapshot.generation)
  const [projects, setProjects] = useState<Project[]>([])
  const [tasks, setTasks] = useState<Task[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [timeFilter, setTimeFilter] = useState<TimeFilter>('all')
  const [view, setView] = useState<'board' | 'tl'>('board')
  // 2026-10-28：状态列内按项目分组（默认开；开关只影响显示，不改任何数据/筛选/深链）
  const [groupByProject, setGroupByProject] = useState(true)
  const [creating, setCreating] = useState(false)
  const [title, setTitle] = useState('')
  const [newProject, setNewProject] = useState('')
  const [newStatus, setNewStatus] = useState<TaskStatus>('inbox')
  const [newPriority, setNewPriority] = useState(3)
  // 3090cc04：新建时归属（可空；空 = 按项目 slug 推断 PROJECT_OWNER_HINTS）
  const [newOwner, setNewOwner] = useState('')
  const [creatingBusy, setCreatingBusy] = useState(false)
  const [expanded, setExpanded] = useState<string | null>(null)
  const titleFocus = useRef<string | null>(null)
  const toggleCard = (id: string) => {
    titleFocus.current = id
    setExpanded((current) => current === id ? null : id)
  }
  useEffect(() => {
    if (titleFocus.current) document.querySelector<HTMLButtonElement>(`[data-card-title="${titleFocus.current}"]`)?.focus()
    titleFocus.current = null
  }, [expanded])
  // task-3（ready 消费面）：待分拣列「显示全部 N 张」toggle 与沉底区折叠态 —— 列内本地状态，
  // 只影响渲染（不发新请求、不改任何状态）；切筛选/刷新后回到默认（收起）。
  const [inboxShowAll, setInboxShowAll] = useState(false)
  const [sunkOpen, setSunkOpen] = useState(false)
  const [busyId, setBusyId] = useState<string | null>(null)
  // 完成备注必填模态（原型 doneMask：note 为空 = 拒绝完成）
  // 弹层本体是共用组件 components/DoneNoteModal（今日页复用同一入口）
  const [doneTarget, setDoneTarget] = useState<Task | null>(null)
  // 深链：项目卡「查看待办 →」= #/tasks?project=<id>&flash=1 ——
  // 原型 interactions.js:58-63 是「跳到看板并把该项目卡片闪一下」（不是过滤）
  // 3090cc04 验收③：越权领取过的卡（activity action=claim_override 的 task_id 集合）
  const [overrideIds, setOverrideIds] = useState<Set<string>>(new Set())
  // 右栏最近动态来自 activity_log，主页聚焦当前工作及最新变化。
  const [feed, setFeed] = useState<ActivityEntry[]>([])
  // E23：同一次批量再留一份**全量**（size 200），供卡面「最新进展」按 task_id 取最新一条。
  // 只多花一次请求的带宽、不多发请求（原来就是 size=10 拉一次）；右栏仍只显示最近 10 条。
  const [feedAll, setFeedAll] = useState<ActivityEntry[]>([])
  const [feedAt, setFeedAt] = useState('')
  const [feedLoading, setFeedLoading] = useState(false)
  /** E25 ③：动态**取不到**与动态**没有**必须区分 —— 原来失败静默吞掉，右栏照样写「暂无动态」
   *  （那正是"把取不到说成没有"）。这里记下失败原因，空态按它换文案。 */
  const [feedErr, setFeedErr] = useState<string | null>(null)
  /** E28/task-56：「已完成」复查页的**服务端分页**状态。
   *  计数一律用后端 `total`（不是"拉到的行数"）—— 这是 E25 那条口径的延续：
   *  "没拉到"绝不能说成"没有"。`doneErr` 让失败与"本页没有/总共没有"三态可分。 */
  const [doneItems, setDoneItems] = useState<Task[]>([])
  /* 2026-10-21：「待复核」列的**独立数据源**。
     不能复用 `doneItems`：它只是已完成视图的一页，按创建时间倒序。
     未复核卡可能不在该页，局部分页不能代表待复核集合或全库总数。
     改为后端直筛 `?unchecked=true`（判据与 /stats 同源），一次请求拿准。 */
  const [reviewItems, setReviewItems] = useState<Task[]>([])
  const [doneTotal, setDoneTotal] = useState<number | null>(null)
  const [doneErr, setDoneErr] = useState<string | null>(null)
  /** E29/task-64：未复核完成卡的**全库**分层（近 7 天 / 历史）。`null` = 取不到（**不写 0**）。 */
  const [uncheckedAll, setUncheckedAll] = useState<{ total: number; recent: number; old: number; covered: number
    /* fb429386：政策分桶（pre = 政策前必然无凭据；post = **真缺口**） */
    prePolicy: number; postPolicy: number; policySince: string | null } | null>(null)
  /** E29/task-64：各 open 状态的**后端 total**（chip 计数一律用它，不用"拉到的行数"）。 */
  const [statusTotals, setStatusTotals] = useState<Record<string, number>>({})
  // Revalidation on focus can update SQL truth without a page remount.
  useEffect(() => {
    const stats = taskStatsSnapshot.data
    setStatusTotals(stats?.by_status ?? {})
    setBoardTotal(stats?.open_total ?? null)
    setDoneTotal(stats ? stats.by_status.done ?? 0 : null)
    const u = stats?.unchecked_done
    setUncheckedAll(u ? {
      total: u.total, recent: u.recent, old: u.old, covered: u.total,
      prePolicy: u.pre_policy ?? 0, postPolicy: u.post_policy ?? 0, policySince: u.policy_since ?? null,
    } : null)
  }, [taskStatsSnapshot])
  /** 越权领取在「已完成」视图中提供次级筛选开关，
   *  不占用顶栏主要状态筛选位置。 */
  const [onlyOvr, setOnlyOvr] = useState(false)
  const [doneLoading, setDoneLoading] = useState(false)
  const [donePage, setDonePage] = useState(1)
  /** 看板（open 卡）那一批的**后端总数**（不是拉到的行数）。 */
  const [boardTotal, setBoardTotal] = useState<number | null>(null)

  /* ── WS-G（2026-10-24）：问题面 = 存量索引（A）+ 在账纸条（B）双段 ────────────
     `issue` 来源前缀只覆盖 tasks 中的任务卡，不能代表完整问题存量。
     Hindsight 索引与在账纸条使用各自的数据源和统计范围。
     三条铁律（写在 state 旁边，免得后来人"顺手合并"）：
       ① **两个来源的计数绝不相加** —— 相加会得出一个谁都不认识的数字；
       ② **503 绝不显示 0** —— 取不到要说"存量不可用"，并仍显示在账数；
       ③ 空态三态可分：存量取不到 / 存量 0 条 / 在账 0 条。 */
  /** A 段：Hindsight 机械索引（只读）。`null` = 取不到（**不是 0**）。 */
  const [issueIndex, setIssueIndex] = useState<IssueIndex | null>(null)
  const [issueIndexErr, setIssueIndexErr] = useState<string | null>(null)
  /** B 段：tridea 在账 issue 纸条（kind=issue，可改状态）。 */
  const [issueNotes, setIssueNotes] = useState<Note[] | null>(null)
  const [issueNotesTotal, setIssueNotesTotal] = useState<number | null>(null)
  const [issueNotesErr, setIssueNotesErr] = useState<string | null>(null)
  /** A 段当前展开的项目（点项目行展开该项目 rows；只开一个） */
  const [issueOpenProject, setIssueOpenProject] = useState<string | null>(null)
  /** 在账条数：优先用后端 total（请求 size=200 是本页上限，超过 200 不能按行数封顶）。 */
  const issueLedgerCount = issueNotesTotal ?? issueNotes?.length ?? 0

  /** E25 ③：任务批量若被 size 窗口截断（total > 拉到的行数），计数类结论（「已完成 N」等）会偏小
   *  ⇒ 记下 total 与实到行数，触发一次补拉（见 loadTasks）。 */
  const [tasksTruncated, setTasksTruncated] = useState(false)
  /** 谱系批量实到行数：用于判断返回窗口是否已满，不能固定假设全量已覆盖。 */
  const [lineageTotal, setLineageTotal] = useState(0)
  // 卡面「节点 n」徽标：**一次批量**拉全量谱系节点，前端按 source_ref 分组（source_ref → 节点列表）。
  // 禁止每卡单独查询形成 N+1；展开轨迹时才按 source_ref 精确拉取一次。
  // （同一时刻至多一张展开卡），结果只落在卡片自己的 ref 里（不回写这里 —— 回写会触发父级
  // re-render → 卡片重建 → effect 重跑 → 死循环）；展开后徽标优先显示那份较新的计数。
  const [lineageBySrc, setLineageBySrc] = useState<Record<string, LineageListItem[]>>({})
  const [searchParams] = useSearchParams()
  const flashProject = searchParams.get('project')
  const wantFlash = searchParams.get('flash') === '1'
  const [flashOn, setFlashOn] = useState(false)
  const [toastMsg, setToastMsg] = useState<{ text: string; warn?: boolean } | null>(null)
  const toastTimer = useRef<number | undefined>(undefined)
  const showToast = (text: string, warn = false) => {
    setToastMsg({ text, warn })
    window.clearTimeout(toastTimer.current)
    toastTimer.current = window.setTimeout(() => setToastMsg(null), 2600)
  }
  useEffect(() => () => window.clearTimeout(toastTimer.current), [])

  // 闪卡定位：待任务渲染完成后滚到该项目第一张卡并闪一下（1.8s 后复原）
  useEffect(() => {
    if (!wantFlash || !flashProject || tasks.length === 0) return
    setFlashOn(true)
    const scrollTimer = window.setTimeout(() => {
      document.querySelector(`[data-pid="${flashProject}"]`)?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    }, 120)
    const offTimer = window.setTimeout(() => setFlashOn(false), 1800)
    return () => {
      window.clearTimeout(scrollTimer)
      window.clearTimeout(offTimer)
    }
  }, [wantFlash, flashProject, tasks.length])

  const projectName = (id: string | null) => projects.find((p) => p.id === id)?.name ?? '未归类'

  /** E25：两个批量窗口**是否已满** —— 满了就不能由"窗口内没查到"下"没有"的全局结论。
   *  `nodeWindowFull` 依据谱系批量返回行数与 limit 比较，不能由历史规模推断未满。
   *  E26/task-51：**动态那半不再有窗口**（改走按卡批量端点，每卡都有键）——
   *  `feedWindowFull` 因此从折叠行退场（活动批量只服务右栏「最近动态」与越权集合）。 */
  const nodeWindowFull = batchWindowFull(lineageTotal, LINEAGE_BATCH_LIMIT)
  const latestScope: 'exact' | 'window' = nodeWindowFull ? 'window' : 'exact'

  /** E26/task-51：task_id → 最新一条动态（**按卡批量端点** `GET /api/activity/latest` 的 `items`）。
   *  保存确知没有、请求失败和未查询三种不同状态：
   *   · map 里 `null` ⇒ 后端**确知**这张卡没有动态（键必在 ⇒ 可下全局否定）；
   *   · `actLatestErr` ⇒ 请求失败（取不到，绝不是"没有"）；
   *   · `actLatestCovered` 里没有该 id ⇒ **未查询/未覆盖**（例如超上限且分批也没成功），同样不当"没有"。 */
  const [latestActs, setLatestActs] = useState<Record<string, ActivityEntry | null>>({})
  const [actLatestErr, setActLatestErr] = useState<string | null>(null)
  const [actLatestCovered, setActLatestCovered] = useState<Set<string>>(new Set())
  /** 已发出请求的 id 集合（避免同一批 id 反复请求；变更时才重取）。 */
  const actLatestKeyRef = useRef('')

  /** 一次（正常情况）/ 分批（>上限时）取每卡最新动态。
   *  可见卡在单个批量上限内时共用一个请求，超过上限则显式分批。
   *  超上限：后端 422 且**不截断** ⇒ 客户端显式分批（不静默丢卡：分批失败的 id 记成"未覆盖"）。 */
  const loadLatestActs = async (ids: string[]) => {
    if (ids.length === 0) {
      setLatestActs({})
      setActLatestCovered(new Set())
      setActLatestErr(null)
      return
    }
    const key = ids.join(',')
    if (actLatestKeyRef.current === key) return
    actLatestKeyRef.current = key
    try {
      const map: Record<string, ActivityEntry | null> = {}
      const covered = new Set<string>()
      let firstErr: string | null = null
      for (let i = 0; i < ids.length; i += ACTIVITY_LATEST_DEFAULT_MAX) {
        const chunk = ids.slice(i, i + ACTIVITY_LATEST_DEFAULT_MAX)
        try {
          const res = await getActivityLatest(chunk)
          for (const id of res.task_ids_requested ?? chunk) {
            if (Object.prototype.hasOwnProperty.call(res.items ?? {}, id)) {
              map[id] = res.items[id]
              covered.add(id)
            }
          }
        } catch (e: any) {
          // 这一批"取不到"：不能当"没有"（未覆盖的 id 由 covered 缺席体现）
          firstErr = firstErr ?? errMsg(e)
        }
      }
      setLatestActs(map)
      setActLatestCovered(covered)
      setActLatestErr(covered.size === 0 ? firstErr : null)
    } catch (e: any) {
      setActLatestErr(errMsg(e))
    }
  }

  const loadTasks = async () => {
    setLoading(true)
    setError(null)
    try {
      // E28/task-56：**不再"按 total 补拉全量"**。实测后端 `PAGE_SIZE_MAX = 200`（constants.py:27）
      // 会把 `size=5000` 夹回 200 ⇒ 那个补拉只会**白白多一个请求**（实测：5000 张 done 卡时发出
      // `?size=200, ?size=200, ?size=5006` 三个请求，后两个内容完全相同）；而**一旦上限放开**，
      // 它就是一次真正的全量下载。现在只记 total（计数用），被截断就**如实标注"仅本页"**。
      // E28/task-56：按 open 状态分别取（服务端过滤）。总数用各状态 total 之和（不是行数）。
      /* E41/task-82（兑现"看板 1 个请求"）：原来 `Promise.all` 打 **3 个**（每状态一个），
         现在 **1 个** `?status_in=inbox,planned,doing`。计数另走 `/stats`（见下），**不从这批行数推**。
         ⚠️ **`boardTotal` 绝不取 status_in 的 `total`** —— 那是**多状态合计**，拿它当单状态数字会串台；
         这里一律用 `by_status` 里各 open 状态之和（与 chips 同源、同一次请求）。 */
      const [board, stats] = await Promise.all([
        getTasks({ status_in: OPEN_STATUSES.join(','), size: BOARD_BATCH }),
        ensureTaskStats(),   // 失败 ⇒ null（UI 写"取不到"，绝不写 0）
      ])
      setTasks(board.items)
      if (stats) {
        setStatusTotals(Object.fromEntries(OPEN_STATUSES.map((st) => [st, stats.by_status[st] ?? 0])))
        setBoardTotal(OPEN_STATUSES.reduce((n, st) => n + (stats.by_status[st] ?? 0), 0))
      } else {
        setStatusTotals({})
        setBoardTotal(null)
      }
      setTasksTruncated(board.items.length < (board.total ?? board.items.length))
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setLoading(false)
    }
  }

/** E28/task-56：「已完成」复查页按页取（服务端分页；**计数用后端 total**）。
 *  三态如实保存：`doneErr` = 取不到（绝不当"没有"）；`doneTotal === 0` = 总共没有；
 *  `doneItems.length === 0 && doneTotal > 0` = 本页没有（翻过头了）。 */
  const loadDonePage = async (page: number) => {
    setDoneLoading(true)
    setDoneErr(null)
    try {
      const res = await getTasks({ status: 'done', page, size: DONE_PAGE_SIZE })
      setDoneItems(res.items)
      setDoneTotal(res.total ?? res.items.length)
      setDonePage(page)
    } catch (e: any) {
      setDoneErr(errMsg(e))
      setDoneItems([])
      setDoneTotal(null)      // 取不到时**不写 0**（0 会被读成"总共没有"）
    } finally {
      setDoneLoading(false)
    }
  }

  /** E28/task-56：**归档总数**（一行便宜请求）——顶部「已完成 N」不依赖"有没有打开过已完成页"。
   *  取不到就把 doneTotal 置 null ⇒ UI 写「—」，**不写 0**（0 会被读成"总共没有"）。 */
  const loadDoneCount = async () => {
    try {
      const stats = await ensureTaskStats()
      setDoneTotal(stats ? stats.by_status.done ?? 0 : null)
    } catch {
      setDoneTotal(null)
    }
  }

  /** E29/task-64：未复核完成卡使用全库统计，并区分近期与历史范围。
   *  滚动最近 7 天与历史完成记录采用不同提示强度，避免仅为清除数字而补填凭据。
   *  政策前后分桶与近期分层分别保留，呈现时说明各自含义。 */
  const loadUncheckedAll = async () => {
    /* E41/task-82：**不再拉 `size=200` 的 done 批次**（`task-56` 留下的尾巴 + 200 上限截断带来的
       "≥N（仅前 200 张）"降级说明）。改读 `/stats.unchecked_done`（全库真值，**不受 size 上限影响**）。
       `covered` 保留字段名以兼容 UI 分支，但它的语义变成"统计覆盖的全库张数" = total（不再有截断）。
       ⚠️ 口径：`recent` 来自后端**滚动** `now − 7 天`（不是"近 7 个自然日"）—— 单一数据源，见 getTaskStats 注释。 */
    try {
      const st = await ensureTaskStats()
      if (!st) { setUncheckedAll(null); return }
      const u = st.unchecked_done
      setUncheckedAll({
        total: u.total, recent: u.recent, old: u.old, covered: u.total,   // covered = 统计覆盖的全库张数（= total，**不再有 200 截断**）
        /* fb429386：后端已按政策分界拆桶（policy_since 来自迁移 338 的 applied_at）；
           取不到字段时回落 0（老后端兼容），此时呈现退回旧口径（见下方渲染分支）。 */
        prePolicy: u.pre_policy ?? 0, postPolicy: u.post_policy ?? 0, policySince: u.policy_since ?? null,
      })
    } catch {
      setUncheckedAll(null)   // 取不到 ⇒ UI 写「取不到」，**不写 0**
    }
  }

  /** 右栏动态流 + 越权集合（3090cc04 验收③筛选用）。
   *  失败不再"静默成空"（E25 ③）：记下原因，右栏空态文案据此区分「取不到」与「没有」。
   *  失败仍然不拖垮任务板（只影响这一栏与卡面摘要的来源标注）。 */
  const loadFeed = async () => {
    setFeedLoading(true)
    try {
      const [recent, over] = await Promise.all([
        // E23：10 → 200。右栏只显示最近 10 条（下面 slice），多回来的是卡面「最新进展」的数据源。
        // E25：这个 200 是**窗口**不是全量 —— 窗口满（200/200）时卡面不得下"无动态"的全局否定，
        // 文案由 noneLatestText 按实际查询覆盖范围描述，不依赖历史批次数量。
        getActivity({ size: FEED_ACTIVITY_SIZE }),
        getActivity({ action: 'claim_override', size: 200 }),
      ])
      setFeedAll(recent.items)
      setFeed(recent.items.slice(0, 10))
      setOverrideIds(new Set(over.items.map((i) => i.task_id).filter((v): v is string => !!v)))
      setFeedAt(clockNow())
      setFeedErr(null)
    } catch (e: any) {
      // 取不到：**不**把 feedAll 清空成"没有"的证据（清空会让卡面把每张卡都说成无动态）
      setFeedErr(errMsg(e))
    } finally {
      setFeedLoading(false)
    }
  }

  /** 卡面节点徽标使用一次限额批量谱系请求，默认 limit=200。
   *  前端按 `source_ref` 分组；结果的覆盖范围由实际返回行数判断。
   *  TaskCard 不在挂载时逐卡查询，避免 N+1 请求。
   *  失败整体静默：徽标是增强信息，取不到不该拖垮任务板（与 loadFeed 同一策略）。 */
  const loadLineage = async () => {
    try {
      const res = await getLineage(LINEAGE_BATCH_LIMIT)
      // E25：记实到行数 —— 判"谱系窗口是否已满"（满了就不能说"无谱系节点"）
      setLineageTotal(res.items.length)
      const grouped: Record<string, LineageListItem[]> = {}
      for (const n of res.items) {
        if (!n.source_ref) continue
        if (!grouped[n.source_ref]) grouped[n.source_ref] = []
        grouped[n.source_ref].push(n)
      }
      setLineageBySrc(grouped)
    } catch {
      /* 静默降级 */
    }
  }

  /** 右栏刷新：任务列表与动态一起重取（看板是"现在"，两个数据源必须同帧） */
  const loadReviewItems = async () => {
    try {
      const res = await getTasks({ status: 'done', unchecked: true, size: DONE_PAGE_SIZE })
      setReviewItems(res.items)
    } catch { setReviewItems([]) }
  }

  const refreshAll = () => invalidateTaskStats()

  // Shared invalidation also covers a task created from the shell quick-capture.
  useEffect(() => {
    if (taskStatsSnapshot.generation === seenGeneration.current) return
    seenGeneration.current = taskStatsSnapshot.generation
    actLatestKeyRef.current = ''
    loadTasks(); loadFeed(); loadLineage(); loadLatestActs(visibleIdsRef.current); loadDoneCount(); loadUncheckedAll(); loadReviewItems()
    if (timeFilter === 'issue') { loadIssueIndex(); loadIssueNotes() }
    if (timeFilter === 'done') loadDonePage(donePage)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskStatsSnapshot.generation])

  // E28/task-56：切到「已完成」时拉当前页（首次进即第 1 页）
  useEffect(() => {
    if (timeFilter === 'done') loadDonePage(donePage)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [timeFilter])

  /* WS-G：A 段数据源 = Hindsight 机械索引（后端只读透传 `issue-index.json`）。
     **503 不兜成空数组**：`api.get` 对非 2xx 直接 reject ⇒ 走 catch 记 err，
     UI 显示「存量不可用」+ 仍显示 B 段在账数。若在这里兜 `[]`，页面会把
     "索引文件缺失"显示成"0 条存量"，正是本仓反复消灭的形态。 */
  const loadIssueIndex = async () => {
    setIssueIndexErr(null)
    try {
      const idx = await getIssueIndex()
      setIssueIndex(idx)
    } catch (e: any) {
      setIssueIndex(null)          // 取不到 ⇒ null（**绝不是 0**）
      setIssueIndexErr(errMsg(e))
    }
  }

  /* WS-G：B 段数据源 = tridea 在账 issue 纸条。同样三态：取不到 / 0 条 / N 条。
     这里不复用 WallPage 的分页请求（那页有自己的筛选态）—— 取一页 200 条 + 后端 total；
     total > 200 时计数用 total、列表注明只显示前 200（不再用行数冒充全量）。 */
  const loadIssueNotes = async () => {
    setIssueNotesErr(null)
    try {
      const res = await getNotes(1, 200, { kind: 'issue' })
      setIssueNotes(res.items)
      setIssueNotesTotal(res.total)
    } catch (e: any) {
      setIssueNotes(null)          // 取不到 ⇒ null（**绝不是 0**）
      setIssueNotesTotal(null)
      setIssueNotesErr(errMsg(e))
    }
  }

  // WS-G：进入「问题」页签才拉这两个数据源（不进页签 = 不发请求）。
  useEffect(() => {
    if (timeFilter !== 'issue') return
    loadIssueIndex()
    loadIssueNotes()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [timeFilter])

  // 2026-10-21：看板新增「待复核」列 ⇒ 该列数据**单独按 `unchecked=true` 取**（不是已完成页的前 50 张）。
  useEffect(() => {
    let alive = true
    getTasks({ status: 'done', unchecked: true, size: DONE_PAGE_SIZE })
      .then((res) => {
        if (!alive) return
        setReviewItems(res.items)
      })
      .catch(() => {
        if (alive) setReviewItems([]) // 取不到就空列，由列头的 total 与空态文案区分（不谎报"没有"）
      })
    return () => {
      alive = false
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    loadTasks()
    loadDoneCount()
    loadUncheckedAll()
    loadFeed()
    loadLineage()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    getProjects({ size: 100 })
      .then((res) => setProjects(res.items))
      .catch(() => {})
  }, [])

  const handleCreate = async () => {
    if (!title.trim() || creatingBusy) return
    setCreatingBusy(true)
    setError(null)
    try {
      await createTask({
        title: title.trim(),
        project_id: newProject || null,
        status: newStatus,
        priority: newPriority,
        owner_hint: newOwner.trim() || null,
      })
      setTitle('')
      setNewProject('')
      setNewStatus('inbox')
      setNewPriority(3)
      setNewOwner('')
      await refreshAll()
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setCreatingBusy(false)
    }
  }

  const patch = async (t: Task, body: Parameters<typeof updateTask>[1]) => {
    setBusyId(t.id)
    try {
      const updated = await updateTask(t.id, body)
      setTasks((prev) => prev.map((x) => (x.id === t.id ? updated : x)))
      await refreshAll()
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setBusyId(null)
    }
  }

  const isAgentRunning = (t: Task) => t.status === 'doing' && (t.source || '').startsWith('agent:')

  /** 恢复为未完成（原型：点击已完成的勾 → 回待分拣、清空完成备注）
   *
   *  ⚠️ P0 卡 4eed2265 / F-02：done/dropped → inbox 属**离开终态（重开）**，
   *  后端**硬要求**带理由（否则 422）——理由会落 @maintainer@example.test@BT@，故写**人话**。
   *  这条路径本身是**正当用法**（误结算纠正），规则是"可开、但要理由且留痕"，不是禁止重开。
   */
  const restoreTask = async (t: Task) => {
    setBusyId(t.id)
    try {
      const updated = await updateTask(t.id, {
        status: 'inbox',
        completed_note: '',
        completed_at: null,
        done_by: null,
        reopen_reason: REOPEN_REASON_RESTORE,
      })
      setTasks((prev) => prev.map((x) => (x.id === t.id ? updated : x)))
      await refreshAll()
      showToast('已恢复为未完成（回到待分拣）', true)
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setBusyId(null)
    }
  }

  // ---- 过滤（原型 tFiltered 语义）----
  const now = new Date()
  const sod = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  /* E28/task-56：**已完成视图的数据源 = 当前页**（服务端分页），其余视图 = 看板那一批。
     这样"一次渲染几百张卡"从结构上不可能发生（DOM 上界 = 一页）。 */
  const srcList = timeFilter === 'done' ? doneItems : tasks
  const filtered = srcList.filter((t) => {
    // 已完成筛选仅包含 done 卡，不混入 open 工作流。
    if (timeFilter === 'done') return t.status === 'done'
    /* Claim overrides are shown from activity events; a different completion actor can be normal collaboration.
       Unclaimed cards are open cards without an owner hint. */
    if (timeFilter === 'unclaimed') return t.status !== 'done' && t.status !== 'dropped' && !t.owner_hint
    if (timeFilter === 'doing') return t.status === 'doing'
    /* `planned` 不占看板列，状态筛选与旧深链读取路径仍保留。
       WS-G（2026-10-24）：`issue` 也不再由 `tasks.source` 前缀驱动 —— 它改走 IssueFace
       （A 存量索引 + B 在账纸条），tasks 里那几张 issue  卡仍可在「在办 / 已完成」里按来源筛。
       这里保留 `filtered` 分支只为兼容旧深链（`?filter=issue` 一类），实际渲染已被
       IssueFace 分支接管（见下方 view 三元）。 */
    if (timeFilter === 'planned') return t.status === 'planned'
    if (timeFilter === 'issue') {
      return t.status !== 'done' && t.status !== 'dropped' && (t.source || '').startsWith('issue:')
    }
    if (t.status === 'done' || t.status === 'dropped') return false
    // 默认看板（待分拣/进行中）不再混入 planned —— 否则它虽无列、却仍出现在「全部」列表里
    if (t.status === 'planned') return false
    return true
  })

  /** E26/task-51：可见卡的 id 列表（去重保序）——折叠行「最新」的数据源。
   *  只取当前真正渲染出来的卡（看板 open 三列 / 已完成筛选视图），不请求离屏卡。 */
  const visibleCardIds = useMemo(() => {
    const seen = new Set<string>()
    const out: string[] = []
    /* 可见集合包含待复核列中的卡，
       以免这些已完成卡被批量动态查询遗漏而一直显示未覆盖。
       批量请求仍遵守后端每批上限 200，reviewItems 每页最多 DONE_PAGE_SIZE=50。 */
    for (const t of [...filtered, ...reviewItems]) {
      if (seen.has(t.id)) continue
      seen.add(t.id)
      out.push(t.id)
    }
    return out
  }, [filtered, reviewItems])

  /** refreshAll（手动刷新按钮）用：调用时才求值，避免在 useMemo 之前引用。 */
  const visibleIdsRef = useRef<string[]>([])
  visibleIdsRef.current = visibleCardIds

  // E26/task-51：可见卡集合变化（筛选/加载完成）时，按卡批量取「最新动态」——
  // 正常情况下这是**一个**请求（≤200 张）；loadLatestActs 内部按 id 串去重，集合没变就不重复请求。
  useEffect(() => {
    loadLatestActs(visibleCardIds)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [visibleCardIds.join(',')])

  const sortFn = (a: Task, b: Task) => {
    if (a.priority !== b.priority) return a.priority - b.priority
    const ad = a.due_at ? parseUtc(a.due_at).getTime() : Infinity
    const bd = b.due_at ? parseUtc(b.due_at).getTime() : Infinity
    return ad - bd
  }

  /* task-3（ready 消费面）：open 看板列的排序 = priority 升序 → created_at 升序（同优先级内老在前）。
     治"新卡把老卡埋住"：看板上同优先级时最老的卡最先被看到（创建越久越该被处理或分拣）。
     ⚠️ **只给看板 open 两列**（inbox/doing）：sortFn 原样保留给待复核列 / 已完成视图 / 时间轴
     —— done 侧排序不动（复核仍按 due_at 语义走）。created_at 缺失/解析失败排最后（Infinity），
     不冒充"最老"。 */
  const openSortFn = (a: Task, b: Task) => {
    if (a.priority !== b.priority) return a.priority - b.priority
    const ac = a.created_at ? parseUtc(a.created_at).getTime() : Infinity
    const bc = b.created_at ? parseUtc(b.created_at).getTime() : Infinity
    return ac - bc
  }

  /* task-3：沉底判定（纯函数）—— status=inbox 且 updated_at 早于 now−30 天（零触碰）。
     updated_at 缺失/解析失败 ⇒ 不沉底（宁可少沉，绝不丢卡）。只做视图分组，
     **不发新请求、不改任何状态**（updated_at 本来就在单请求 status_in 的数据里）。 */
  const isSunk = (t: Task) => {
    if (t.status !== 'inbox') return false
    const ms = t.updated_at ? parseUtc(t.updated_at).getTime() : NaN
    return !isNaN(ms) && ms < Date.now() - SUNK_MS
  }

  // ---- 权重分层：主页只回答两个问题「现在在办什么」「刚刚发生了什么」 ----
  const openTasks = tasks.filter((t) => t.status !== 'done' && t.status !== 'dropped')
  const openCount = openTasks.length
  /* E28/task-56：已完成**计数 = 后端 total**。
     改前：`tasks` 最多 200 行 ⇒ 5000 张 done 卡时页面写「已完成 200」（实测，静默少 4800 张）。
     取不到时**不写 0**（那是把取不到说成没有），交给 UI 显示「—」。 */
  const donePageCount = doneTotal !== null ? Math.max(1, Math.ceil(doneTotal / DONE_PAGE_SIZE)) : 1
  /** 本页未复核数（复用同一口径的纯函数；分页后它的**口径是本页**，UI 会标明）。 */
  const uncheckedOnPage = doneItems.filter(isUncheckedDone).length
  // T-54：未复核的完成卡（纯前端由列表字段算 —— 不加接口）。
  // 口径见 isUncheckedDone：checked_by 与 check_method 没齐即计入（含「信息不全」）。
  /* E29/task-64：未复核数必须采用全库口径，在 open-only 批次上求值会恒为 0。
     该 0 不能代表完成卡的复核情况，因此数据源使用 `uncheckedAll`。 */
  const uncheckedDoneCount = uncheckedAll ? uncheckedAll.total : null
  const uncheckedRecent = uncheckedAll ? uncheckedAll.recent : null
  const uncheckedOld = uncheckedAll ? uncheckedAll.old : null
  /* fb429386：政策分桶派生值（呈现用） */
  const uncheckedPrePolicy = uncheckedAll ? uncheckedAll.prePolicy : null
  const uncheckedPostPolicy = uncheckedAll ? uncheckedAll.postPolicy : null
  const uncheckedCovered = uncheckedAll ? uncheckedAll.covered : null
  const dueMs = (t: Task) => (t.due_at ? parseUtc(t.due_at).getTime() : NaN)
  /** 完成时间（未复核的新旧切分用；缺 completed_at 退回 updated_at） */
  const doneAtMs = (t: Task) => { const raw = (t as any).completed_at || t.updated_at; const ms = raw ? parseUtc(raw).getTime() : 0; return isNaN(ms) ? 0 : ms }
  /* E29/task-64：区分没有、取不到、未设置和只覆盖一部分，词表见 T-62 §6：
     确知为 0 ⇒ 写「0」｜只是没设 ⇒ 「未设期限 · 无法判定」｜取不到 ⇒ 「取不到」｜只覆盖一部分 ⇒ 「≥N（仅前 200 张）」。
     **任何裸 0 都要能归到某一态。** */
  const dueSetCount = tasks.filter((t) => !!t.due_at).length          // 当前批次已设期限的卡数
  const odCount = dueSetCount === 0 ? null : openTasks.filter((t) => { const d = dueMs(t); return !isNaN(d) && d < sod }).length
  const ovrCount = overrideIds.size                                   // 越权领取事件台账计数
  /* 无人认领（T-63 反方②：必须带来源与年龄） */
  const unclaimed = openTasks.filter((t) => !t.owner_hint)
  const unclaimedAgent = unclaimed.filter((t) => (t.source || '').startsWith('agent:')).length
  const unclaimedHuman = unclaimed.length - unclaimedAgent
  const oldestMs = unclaimed.reduce((m, t) => Math.min(m, t.created_at ? parseUtc(t.created_at).getTime() : Infinity), Infinity)
  const unclaimedOldestDays = isFinite(oldestMs) ? Math.floor((Date.now() - oldestMs) / 86400000) : 0
  /* open 三状态的后端 total 之和（=「在办」真值；只看拉到的行数会被 size 窗口骗） */
  const openTotal = Object.values(statusTotals).reduce((a, b) => a + b, 0)
  const doingTotal = statusTotals['doing'] ?? null
  /* 焦点针不固定显示期限类计数；缺少 due_at 时，
     不能把未设置期限解释成今天没有到期任务。
     期限使用条件文案；状态计数读取后端 total，并与对应筛选保持一致。 */
  const focusRows: { key: string; label: string; n: number | null; color: string; onClick?: () => void }[] = [
    { key: 'doing', label: '进行中', n: doingTotal, color: 'var(--accent-ink)', onClick: () => setTimeFilter('doing') },
    { key: 'unclaimed', label: '无人认领', n: unclaimed.length, color: 'var(--warn-ink)', onClick: () => setTimeFilter('unclaimed') },
    { key: 'inbox', label: '待分拣', n: statusTotals.inbox ?? null, color: 'var(--muted)', onClick: () => setTimeFilter('all') },
    // `planned` 不在当前 UI 入口中，仍可通过 `task ls --status planned` 查询。
    // 保留 `filtered` 里的 planned 分支只为兼容旧深链 / 状态残留，不在 chip 行暴露。
    // issue 卡与普通卡分开：这就是"不用单独菜单页"的替代——同一块板子上的一个筛选面
    // WS-G：**问题面有两个来源，计数必须分开报、绝不相加**：
    //   存量读取 Hindsight 机械索引的 iss_total（只读）；在账读取 tridea issue 纸条数。
    { key: 'issue', label: '问题', n: issueIndex ? issueIndex.iss_total : issueNotesTotal, color: 'var(--warn-ink)', onClick: () => setTimeFilter('issue') },
  ]

  // 看板列 = 待分拣 / 进行中 / 待复核（2026-10-21）
  // ⚠️ 待复核列的数据源是 `doneItems`（已完成视图的那一页，50 张）而不是 `filtered`（open 批次）——
  //    后者里根本没有 done 卡。`total` 取 `/stats.unchecked_done.total`（全库真值），
  //    避免把"本页 50"说成"总共 50"（本仓反复踩过的假数家族）。
  const boardCols = TCOLS.map((c) => {
    if (c.key === 'review') {
      // 数据源 = 后端 `?unchecked=true` 的结果（见 reviewItems 的注释），不是 doneItems 的前 50 张
      return { ...c, list: [...reviewItems].sort(sortFn), sunk: [] as Task[], total: uncheckedDoneCount, cap: REVIEW_COL_CAP }
    }
    if (c.key === 'inbox') {
      // task-3（ready 消费面）：>30 天未动的卡**从主列表抽出**进 sunk（纯视图计算），
      // fresh 列表套 INBOX_COL_CAP；两段各自按 openSortFn 排。不加接口、不改状态。
      const all = filtered.filter((t) => t.status === 'inbox')
      const sunk = all.filter(isSunk).sort(openSortFn)
      const fresh = all.filter((t) => !isSunk(t)).sort(openSortFn)
      return { ...c, list: fresh, sunk, total: null as number | null, cap: INBOX_COL_CAP }
    }
    return { ...c, list: filtered.filter((t) => t.status === c.key).sort(openSortFn), sunk: [] as Task[], total: null as number | null, cap: null as number | null }
  })

  // 时间轴：按截止日分组
  const timeline = (() => {
    const sorted = [...filtered].sort((a, b) => {
      const ad = a.due_at ? parseUtc(a.due_at).getTime() : Infinity
      const bd = b.due_at ? parseUtc(b.due_at).getTime() : Infinity
      return ad - bd || sortFn(a, b)
    })
    const rows: { due: string; od: boolean; task?: Task }[] = []
    let last = ''
    for (const t of sorted) {
      const due = t.due_at ? parseUtc(t.due_at) : null
      const label = due && !isNaN(due.getTime()) ? `${due.getFullYear()}-${pad(due.getMonth() + 1)}-${pad(due.getDate())}` : '无截止日'
      const od = !!due && due.getTime() < sod && t.status !== 'done'
      if (label !== last) {
        last = label
        rows.push({ due: label, od })
      }
      rows.push({ due: label, od, task: t })
    }
    return rows
  })()

  const chipCls = (k: TimeFilter) =>
    timeFilter === k
      ? 'chip soft'
      : 'chip soft'
  const chipStyle = (k: TimeFilter) =>
    timeFilter === k ? { background: 'var(--accent-soft)', color: 'var(--accent-ink)', borderColor: 'var(--accent-ink)' } : undefined

/** taskCard：改状态统一使用卡片下拉。拖动入口已移除，
 *  避免仅覆盖部分状态的指针交互与支持键盘的完整状态入口分叉；
 *  勾选表示完成且备注必填，点击已完成可恢复未完成。 */
  const TaskCard = ({ t }: { t: Task }) => {
    const done = t.status === 'done'
    const locked = isAgentRunning(t)
    const isOpenCard = expanded === t.id
    const color = projColorOf(t.project_id)
    const deps = (t.depends_on || [])
      .map((d) => tasks.find((x) => x.id === d))
      .filter((x): x is Task => !!x)
    const flash = flashOn && !!flashProject && t.project_id === flashProject
    // T-51：步骤数据（存 ref，不用 state 闭包——铁律）
    // STEPS_UI_ENABLED=false 时不请求子步骤，数据能力与页面展示开关分别保留；
    // 省掉每次展开一次的无用请求；恢复子步骤功能时把开关打开，这段取数代码原样生效。
    const stepsRef = useRef<TaskStep[]>([])
    const [stepsVer, setStepsVer] = useState(0)
    useEffect(() => {
      if (isOpenCard && STEPS_UI_ENABLED) {
        getTaskSteps(t.id).then((res) => { stepsRef.current = res.items; setStepsVer((v) => v + 1) }).catch(() => {})
      } else {
        stepsRef.current = []
        setStepsVer(0)
      }
    }, [isOpenCard, t.id])
    const markStep = (stepId: string, newStatus: string) => {
      updateTaskStepStatus(stepId, newStatus as TaskStep['status'])
        .then(() => getTaskSteps(t.id).then((res) => {
          stepsRef.current = res.items
          setStepsVer((v) => v + 1)
          // 同步更新任务卡的 step_summary（进度条）
          setTasks((prev) => prev.map((x) => x.id === t.id ? { ...x, step_summary: res.summary } : x))
        }))
        .catch((e: any) => showToast(errMsg(e), true))
    }
    // 卡面徽标：节点数 = 批量谱系里 source_ref === t.id 的条数（无请求，纯本地分组）；
    // 步骤数沿用后端注入的 t.step_summary（不重算、不多拉一次接口）。
    // 展开后若已按卡精确拉过，就用那份（同一接口、更新鲜）—— 免得同一张卡上
    // 徽标「节点 0」和轨迹区「谱系 2」两个数字打架。
    const batchNodes = lineageBySrc[t.id] ?? []
    // 轨迹区（展开才取）：activity + 该卡谱系节点。步骤复用上面的 stepsRef，不重复请求。
    const traceRef = useRef<{ act: ActivityEntry[]; lin: LineageListItem[] }>({ act: [], lin: [] })
    const [traceVer, setTraceVer] = useState(0)
    /** E25 ③：按卡取数失败时**不许**显示"这张卡还没有动态"（取不到 ≠ 没有）—— 单独记失败态。 */
    const [traceErr, setTraceErr] = useState<string | null>(null)
    useEffect(() => {
      if (!isOpenCard) {
        traceRef.current = { act: [], lin: [] }
        setTraceVer(0)
        setTraceErr(null)
        return
      }
      let alive = true
      Promise.all([
        getActivity({ task_id: t.id, size: 50 }),
        getLineageBySource(t.id),
      ])
        .then(([act, lin]) => {
          if (!alive) return
          traceRef.current = { act: act.items || [], lin: lin.items || [] }
          setTraceErr(null)
          // ⚠️ 只写本卡的 state（traceVer），**绝不在这个 effect 里写父级 state**：
          // TaskCard 定义在 TasksPage 内部，父级一 re-render 它的函数身份就变 → React 把整棵
          // 卡片子树卸载重建 → effect 重跑 → 再写父级 → 无限循环（实测打出了上百次
          // /api/lineage?source_ref=… 并让 DOM 反复 detach）。批量分组由 loadLineage 统一负责。
          setTraceVer((v) => v + 1)
        })
        .catch((e: any) => { if (alive) setTraceErr(errMsg(e)) })
      return () => { alive = false }
    }, [isOpenCard, t.id])
    const nodeCount = traceVer > 0 ? traceRef.current.lin.length : batchNodes.length
    /* E23：**只保留「动态」一类的轨迹行**（谱系明细归时间轴，见下方 data-trace-card 注释）。
       仍然走 sortTraceDesc 保证"时间倒序"这条既有不变量在代码里活着（可断言），
       而不是依赖接口返回顺序。*/
    const traceActEvents: TraceEvent[] = isOpenCard
      ? sortTraceDesc(
          traceRef.current.act.map((a) => ({
            key: 'act:' + a.id,
            kind: 'activity' as const,
            at: a.created_at,
            actor: a.actor,
            label: ACT_LABEL[a.action] || a.action,
            text: a.note || (a.to_status ? `${a.from_status || '—'} → ${a.to_status}` : '—'),
          })),
        )
      : []

    const evGroups = groupEvidence(t.evidence)
    const evTotal = Object.values(evGroups).reduce((n, arr) => n + arr.length, 0)
    const stepDone = t.step_summary?.done ?? 0
    const stepTotal = t.step_summary?.total ?? 0
    // 2026-10-28：批次卡（steps 全 done 且 total>0）在 doing = 等用户验收，不是僵尸；
    // 卡面用「批次待验收」替代「有完成证据」chip（两者并存时去重，只显示前者）。
    const batchAwaiting = t.status === 'doing' && stepTotal > 0 && stepDone === stepTotal
    // E23：卡面「最新进展」——零新增每卡请求。
    // E26/task-51：动态那半改用**按卡批量端点**（`GET /api/activity/latest`，一次请求、每卡都有键）
    //   ⇒ 不再有"窗口内/窗口外"这回事，也不再需要"近 200 条窗口内…"这种限定空话。
    //   三态来源（`latestActState`）：`found`（有真值）/ `none`（端点明确回 null = 确知没有）/
    //   `error`（请求失败）/ `not-queried`（未覆盖）——后两者**绝不当"没有"**。
    const latestNode = latestNodeOf(batchNodes)
    const latestAct = Object.prototype.hasOwnProperty.call(latestActs, t.id) ? latestActs[t.id] : null
    const latestActState: 'found' | 'none' | 'error' | 'not-queried' =
      latestAct ? 'found'
        : actLatestCovered.has(t.id) ? 'none'
          : actLatestErr ? 'error'
            : 'not-queried'
    const latest = cardLatestOf(latestNode, latestAct, latestScope)
    const latestTimeText = latest.kind === 'none' ? (fmtStamp(t.updated_at) || '—') : (fmtStamp(latest.at) || '—')
    // 「最新进展」整行文本（title 放全文；卡面用一条文本运行 + 省略号 —— 见下方渲染处的注释）
    // 前缀「最新」是给眼睛的锚点：整行只有一段文字，没有可越界的子元素。
    // kind='none' 的文案交给纯函数 noneLatestText（三态 + 谱系窗口，可单测）。
    const latestPlain =
      latest.kind === 'none'
        ? noneLatestText({
            activity: latestActState === 'none' ? 'exact-none' : latestActState === 'error' ? 'error' : 'not-queried',
            nodeWindowFull,
            nodeSize: LINEAGE_BATCH_LIMIT,
            timeText: latestTimeText,
          })

        : `最新 ${latest.kind === 'lineage' ? '谱系' : '动态'} · ${latest.actor ? actorShort(latest.actor) + ' ' : ''}${latest.label}${latest.text ? ' · ' + latest.text : ''} · ${latestTimeText}`
    /* E27/task-54：**展开区不再重复折叠行那一条**。
       若展开区最新事件与折叠行同一条，重复显示会占据有限的卡片空间。
       去重依据事件身份，不能由文本相似推断两条记录相同。
       去重只在"折叠行展示的确实是**动态**、且展开区最新一条与它**同 id**"时发生：
       按 id 对齐（不按文案），折叠行显示的是谱系节点时不误删（时间轴夹具里有这种卡，探针会断言）。 */
    const dupHidden =
      latest.kind === 'activity' && latest.refId && traceActEvents[0]?.key === 'act:' + latest.refId ? 1 : 0
    const traceVisible = traceActEvents.slice(dupHidden, dupHidden + TRACE_ACT_MAX)
    /** 账目恒等式：折叠行 1 条（若有）+ 展开可见 + 「另有」= 该卡动态总数 —— 探针按这条断言"一条不丢"。 */
    const traceMore = traceActEvents.length - dupHidden - traceVisible.length
    /** 「到时间轴看完整谱系」的目标节点：展开后按卡精确拉过就用那份（更新鲜），否则用批量分组。 */
    const jumpNodeId = (traceVer > 0 ? latestNodeOf(traceRef.current.lin) : latestNode)?.id ?? null
    return (
      <div
        className={'card task-card' + (flash ? ' flash' : '')}
        data-pid={t.project_id ?? ''}
        data-task={t.id}
        style={{
          position: 'relative', overflow: 'hidden', marginBottom: 9, padding: '12px 13px',
          opacity: 1,
          cursor: 'default',
        }}
      >
        <span style={{ position: 'absolute', left: 0, top: 0, bottom: 0, width: 3, background: color }} />
        <div className="flex items-start gap-[11px]">
          <div className="pt-0.5">
            {locked ? (
              /* 保留执行中徽标：human 可直接修改，徽标用于提示 agent 正在执行。
                 口径变化：以前它挡人，现在只标「这卡有 agent 在执行，你现在改会留痕」——
                 故 toast/tooltip 不再说「UI 只读」（那是旧行为，说了就是骗人）。 */
              <button
                onClick={() => showToast(`${t.source} 正在执行此任务 —— 控件已解锁（human 可直接改），改动会记入 activity log`, true)}
                title="agent 执行中 —— 不锁控件；改动会留痕（activity log）"
                className="chip agent"
              >
                <Lock className="w-3 h-3" />
              </button>
            ) : (
              <button
                onClick={() => {
                  if (done) {
                    restoreTask(t)
                    return
                  }
                  setDoneTarget(t)
                }}
                disabled={busyId === t.id}
                aria-label={done ? '恢复为未完成' : '标记完成'}
                title={done ? '点击恢复为未完成' : '标记完成（需填完成备注）'}
                className="task-check w-[19px] h-[19px] rounded-full grid place-items-center transition-all"
                style={{
                  border: '1.8px solid ' + (done ? 'var(--ok-ink)' : 'var(--control-border)'),
                  background: done ? 'var(--ok-ink)' : 'transparent',
                  cursor: 'pointer',
                }}
              >
                {busyId === t.id ? <Loader2 className="w-3 h-3 animate-spin" style={{ color: 'var(--ok)' }} /> : done ? CHECK_SVG : null}
              </button>
            )}
          </div>
          <div className="flex-1 min-w-0">
            <button
              type="button"
              aria-expanded={isOpenCard}
              aria-controls={`task-details-${t.id}`}
              /* task-3（ready 消费面）：折叠态标题 2 行截断（line-clamp-2，tailwind 内置、
                  RecommendPage.tsx:384 同款先例）—— 长标题不再把折叠卡撑高；
                  展开卡（isOpenCard）不带截断，显示全文。纯 CSS，不改任何数据。 */
              className={'card-title-button font-medium leading-[1.45] cursor-pointer break-words [overflow-wrap:anywhere]' + (isOpenCard ? '' : ' line-clamp-2')}
              data-card-title={t.id}
              style={{ color: done ? 'var(--muted)' : 'var(--text)', textDecoration: done ? 'line-through' : 'none' }}
              onClick={() => toggleCard(t.id)}
            >
              {t.title}
            </button>
            {/* E23：折叠态提供一行最新进展，便于直接查看线索。
                数据源见 cardLatestOf 注释；整行单行截断，全文进 title（不撑长卡片）。
                kind='none' 时明说「暂无轨迹」，**不写 0**。
                ⚠️ 布局为什么写成"一个块 + 单条文本"（E23 两轮实测）：
                  ① 把长留言塞进 nowrap 的内联 span → 该 span 长到 3097px，越过视口
                     （overflow HARD：改前 0 → 改后每帧 2 条）；
                  ② 改成多个 flex 子元素（chip/actor/时间各占一格）→ 192px 的窄卡放不下 6 格，
                     时间戳被挤到第二行、那行只剩 1 个元素 → blankRow SOFT（右侧空 129px）5 条/帧。
                  → 现在：单块 + 单条文本运行（自带省略号），无子元素可越界、无 flex 行可留空洞。
                     完整文字（含动作人/动作/时间）在 title 里，点开或悬停可见。 */}
            <div
              className="text-[11px] mt-[5px]"
              data-card-latest={t.id}
              data-card-latest-kind={latest.kind}
              data-card-latest-scope={latest.kind === 'none' ? latest.scope : 'exact'}
              data-card-latest-activity={latestActState}
              data-card-latest-node-window={nodeWindowFull ? 'full' : 'partial'}
              title={latestPlain}
              style={{
                color: latest.kind === 'none' ? 'var(--muted)' : 'var(--text)',
                opacity: 1,
                overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
              }}
            >
              {latestPlain}
            </div>
            <div className="flex flex-wrap items-center gap-[7px] mt-[7px] text-[11.5px]" style={{ color: 'var(--muted)' }}>
              <span className={PRIORITY_CHIP(t.priority)}>P{t.priority}</span>
              {/* task-3（ready 消费面）：open 卡年龄 chip（<1d「今天」，否则 `Nd`）。
                  只给 open 卡 —— done/dropped 的年龄没有行动意义，不给已完成区添噪音。
                  title 放绝对创建时间；同优先级内老在前的新排序让最老的卡自然排最上面，chip 是补充锚点。 */}
              {!done && t.created_at && (
                <span className="chip soft" data-card-age={ageLabel(t.created_at)} title={`创建于 ${fmtStamp(t.created_at) || t.created_at}（相对今天 ${ageLabel(t.created_at)}）`}>
                  {ageLabel(t.created_at)}
                </span>
              )}
              <span className="chip soft">{projectName(t.project_id)}</span>
              {t.due_at && <span>截止 {pad(parseUtc(t.due_at).getMonth() + 1)}-{pad(parseUtc(t.due_at).getDate())}</span>}
              {t.created_at && <span className="time-stamp" title="创建时间">{CLOCK_SVG} {fmtStamp(t.created_at)}</span>}
              {locked
                ? (
                  <span className="chip agent" title="agent 认领执行中 —— 🔒 只标状态，不再锁死控件；human 改动会留痕（activity log）">
                    <Lock className="w-[10px] h-[10px]" /> {t.source} 执行中
                  </span>
                )
                : <SourceChip source={t.source} />}
              {/* 卡面节点徽标：展示当前卡关联的谱系节点计数。
                  n 来自**一次批量**谱系拉取按 source_ref 本地分组（loadLineage，非每卡一查）。
                  **只显示真值**：n>0 才渲染「节点 n」；n=0 **不渲染** ——
                  尚未进入谱系的 open 卡可能没有节点，
                  显示「节点 0」会重复表达尚未产生记录，而不能说明查询是否完整。
                  没有记录、查询失败与未覆盖的原因由最新进展行分别说明。
                  步骤徽标**一律不显示**（数据源未接，见 STEPS_UI_ENABLED）。 */}
              {nodeCount > 0 && (
                <span
                  className="chip soft"
                  data-card-badge={t.id}
                  data-nodes={nodeCount}
                  title={`谱系节点 ${nodeCount} 个（按 source_ref=${t.id} 匹配）`}
                >
                  节点 {nodeCount}
                </span>
              )}
              {deps.length > 0 && <span className="chip soft">依赖 {deps.length}</span>}
              {done && t.completed_note ? (
                <span
                  className="chip done"
                  title={t.completed_note}
                  style={{ display: 'inline-block', maxWidth: '100%', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', verticalAlign: 'bottom' }}
                >
                  ✓ {t.completed_note}
                </span>
              ) : null}
              {done && t.done_by ? <span className="chip agent">{t.done_by}</span> : null}
              {/* T-54：完成态复核徽标（只加一个 chip，不动既有视觉与布局；
                  status !== 'done' 的卡不显示） */}
              {done && (
                <span
                  className={reviewChipCls(t)}
                  data-review={reviewStateOf(t)}
                  title={reviewTitle(t)}
                >
                  {reviewLabel(t)}
                </span>
              )}
              {t.owner_hint && (
                <span
                  className="chip soft"
                  title={`归属：${t.owner_hint}（非归属领取需 override_reason，软限制不阻断）`}
                >
                  归 {ownerShort(t.owner_hint)}
                </span>
              )}
              {/* 2026-10-28「做完没结」治理：doing 卡 latest note 已写完成/上线/部署/待验收证据
                  ⇒ 显式提醒可结算。只显示、不改状态；验收与否仍由人/复核者判断。
                  ⚠️ 批次卡（steps 全 done）优先显示「批次待验收」，此时**不重复**显示本 chip
                  （去重规则：batchAwaiting 为真 ⇒ 只看批次 chip）。 */}
              {batchAwaiting && (
                <span
                  className="chip done"
                  data-batch-acceptance={stepDone + '/' + stepTotal}
                  title="steps 已全部完成，但批次卡仍在 doing（等用户验收）—— 用户验收后再 done；审计不会把它算作 doing 僵尸"
                >
                  批次待验收（steps {stepDone}/{stepTotal}）
                </span>
              )}
              {!batchAwaiting && t.status === 'doing' && latestAct && latestAct.action === 'note'
                && hasCompletionEvidence(latestAct.note) && (
                <span
                  className="chip done"
                  data-doing-acceptance={latestAct.action}
                  title="latest note 写了完成/上线/部署/待验收等证据，但卡仍是 doing —— 核实后 done（硬闸开启时需带非实现者复核凭据），或写明未完成原因"
                >
                  有完成证据·待验收
                </span>
              )}
              {/* 2026-10-27 待分拣治理（低摩擦提醒）：latest 已是 note/update 但卡仍停在
                  inbox ⇒ 显式标「有动态未分拣」。create-only 不显示（新建卡本来就没动态）；
                  归属 chip 已有，这里只补「状态没动」这一件事。note/update 不改状态，
                  故提醒 claim/done —— 看板只显示，不自动改任何状态。 */}
              {t.status === 'inbox' && latestAct && latestAct.action !== 'create' && (
                <span
                  className="chip"
                  data-inbox-attention={latestAct.action}
                  title="有动态但状态仍是「待分拣」：note/update 不会改状态；请 claim 或 done（看板只提醒，不自动改）"
                  style={{ background: 'var(--lemon)', color: '#5C480B' }}
                >
                  有动态未分拣
                </span>
              )}
              {t.scope_conflicts && t.scope_conflicts.length > 0 && (
                <span
                  className="chip"
                  style={{ background: 'var(--lemon)', color: '#5C480B' }}
                  title={t.scope_conflicts.map((c) => `「${c.title}」共用 ${c.scopes.join(', ')}`).join('；')}
                >
                  ⚠ scope 冲突 {t.scope_conflicts.length}
                </span>
              )}
              {/* task-3（ready 消费面）：waiting_on chip —— 等拍板（human，柠檬）/ 等条件（condition，蓝系）。
                  语义：waiting_on 非 null 的卡**不在 ready 集合**（不该被 agent 自动消费）。
                  只显示、不改状态；解除通道写进 title。两色区分让"等谁"一眼可分（配色与既有 chip 同源：
                  柠檬 = 「有动态未分拣」那颗，蓝系 = accent-soft「来自建议」那颗）。 */}
              {t.waiting_on === 'human' && (
                <span
                  className="chip"
                  data-waiting={t.waiting_on}
                  style={{ background: 'var(--lemon)', color: '#5C480B' }}
                  title="waiting_on=human：不在 ready 集合；解除请 PATCH waiting_on=null 或 CLI --wait none"
                >
                  等拍板
                </span>
              )}
              {t.waiting_on === 'condition' && (
                <span
                  className="chip"
                  data-waiting={t.waiting_on}
                  style={{ background: 'var(--accent-soft)', color: 'var(--accent-ink)' }}
                  title="waiting_on=condition：不在 ready 集合；解除请 PATCH waiting_on=null 或 CLI --wait none"
                >
                  等条件
                </span>
              )}
            </div>
            {/* T-51：步骤进度条（total===0 隐藏）。
                步骤数据可经 task steps API 写入，但展示由单独的 UI 开关控制。
                `STEPS_UI_ENABLED` 为 false 时整块不显示。
                恢复时把 STEPS_UI_ENABLED 改回 true 即可（这段渲染代码原样保留）。 */}
            {STEPS_UI_ENABLED && t.step_summary && t.step_summary.total > 0 && (
              <div className="mt-[7px]" style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                <div className="flex-1 h-[5px] rounded-full" style={{ background: 'var(--border2)', overflow: 'hidden' }}>
                  <div className="h-full rounded-full" style={{
                    width: `${Math.round(t.step_summary.done / t.step_summary.total * 100)}%`,
                    background: t.step_summary.done === t.step_summary.total ? 'var(--ok)' : 'var(--accent)',
                    transition: 'width .2s',
                  }} />
                </div>
                <span className="text-[11px]" style={{ color: 'var(--muted)', whiteSpace: 'nowrap' }}>
                  {t.step_summary.done}/{t.step_summary.total}
                </span>
              </div>
            )}
            <div id={`task-details-${t.id}`} hidden={!isOpenCard}>
            {isOpenCard && (
              <div className="mt-2.5 space-y-2" onClick={(e) => e.stopPropagation()}>
                <div className="text-[11px]" style={{ color: 'var(--muted)' }}>
                  <b style={{ color: 'var(--text)' }}>创建</b> {fmtStamp(t.created_at) || '—'}
                  <span style={{ opacity: 0.5 }}> · </span><b style={{ color: 'var(--text)' }}>来源</b>{' '}
                  <span title={t.source}>{sourceLabel(t.source)}</span>
                  {done && t.done_by ? (
                    <>
                      <span style={{ opacity: 0.5 }}> · </span><b style={{ color: 'var(--text)' }}>完成者</b> {t.done_by}
                    </>
                  ) : null}
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  {/* human 免锁：agent 执行中不禁用归属、状态或项目控件。
                      修改仍由执行中徽标提示，并进入 activity log 留痕。
                      拖动交互已移除，状态修改统一使用下拉；
                      标记完成仍需经过备注确认入口。 */}
                  <input
                    defaultValue={t.owner_hint ?? ''}
                    placeholder="归属：human / agent:名（可空）"
                    title={
                      locked
                        ? '卡级归属（3090cc04）：agent 执行中 —— 已解锁可改，改动会留痕（activity log）；非归属 agent 领取需 override_reason'
                        : '卡级归属（3090cc04）：非归属 agent 领取需 override_reason；human 天然越权'
                    }
                    onBlur={(e) => {
                      const v = e.target.value.trim()
                      if (v === (t.owner_hint ?? '')) return
                      patch(t, { owner_hint: v || null })
                    }}
                    className="text-[11.5px] px-2 py-1 rounded-lg border"
                    style={{ borderColor: 'var(--control-border)', background: 'var(--surface)', color: 'var(--text)', width: 190 }}
                  />
                  <select
                    value={t.status}
                    title={locked ? 'agent 执行中 —— 已解锁可改，改动会留痕（activity log）' : undefined}
                    onChange={(e) => {
                      const v = e.target.value as TaskStatus
                      if (v === 'done') {
                        setDoneTarget(t)
                        return
                      }
                      // F-02：**离开终态（done/dropped → 非终态）= 重开**，后端硬要求带理由（否则 422）
                      const leavingTerminal =
                        TERMINAL_STATUSES.includes(t.status) && !TERMINAL_STATUSES.includes(v)
                      patch(t, leavingTerminal
                        ? { status: v, reopen_reason: REOPEN_REASON_SWITCH }
                        : { status: v })
                    }}
                    className="text-[11.5px] px-2 py-1 rounded-lg border"
                    style={{ borderColor: 'var(--control-border)', background: 'var(--surface)', color: 'var(--text)' }}
                  >
                    {TASK_STATUSES.map((s) => <option key={s} value={s}>{STATUS_LABEL[s] || s}</option>)}
                  </select>
                  <select
                    value={t.priority}
                    onChange={(e) => patch(t, { priority: parseInt(e.target.value, 10) })}
                    className="text-[11.5px] px-2 py-1 rounded-lg border"
                    style={{ borderColor: 'var(--control-border)', background: 'var(--surface)', color: 'var(--text)' }}
                  >
                    {PRIORITY_LABELS.map((label, i) => <option key={label} value={i}>{label}</option>)}
                  </select>
                  <select
                    value={t.project_id ?? ''}
                    title={locked ? 'agent 执行中 —— 已解锁可改，改动会留痕（activity log）' : undefined}
                    onChange={(e) => patch(t, { project_id: e.target.value || null })}
                    className="text-[11.5px] px-2 py-1 rounded-lg border"
                    style={{ borderColor: 'var(--control-border)', background: 'var(--surface)', color: 'var(--text)' }}
                  >
                    <option value="">未归类</option>
                    {projects.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
                  </select>
                </div>
                <div className="text-[11px] flex flex-wrap gap-1.5 items-center" style={{ color: 'var(--muted)' }}>
                  <b style={{ color: 'var(--text)' }}>依赖</b>
                  {deps.length === 0 ? '无' : deps.map((d) => (
                    <span
                      key={d.id}
                      className="chip soft"
                      title={d.title}
                      style={{
                        cursor: 'pointer', display: 'inline-block', maxWidth: '100%',
                        overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
                        verticalAlign: 'bottom',
                      }}
                      onClick={() => showToast(`依赖任务：${d.title} · ${d.status === 'done' ? '已完成 ✓' : '未完成（排期时应先于本任务）'}`)}
                    >
                      依赖: {d.title.slice(0, 14)}{d.title.length > 14 ? '…' : ''}{d.status === 'done' ? ' ✓' : ''}
                    </span>
                  ))}
                </div>
                {/* T-51：步骤列表（E23：同 STEPS_UI_ENABLED 一并隐藏，代码保留待恢复） */}
                {STEPS_UI_ENABLED && stepsVer > 0 && stepsRef.current.length > 0 && (
                  <div className="mt-2 pt-2" style={{ borderTop: '1px solid var(--border)' }}>
                    <div className="text-[11px] font-medium mb-1.5" style={{ color: 'var(--text)' }}>步骤</div>
                    {stepsRef.current.map((s) => (
                      <div key={s.id} className="flex items-center gap-2 py-1 text-[11.5px]">
                        {/* 状态机：pending/in_progress→done 前进；done/failed 终态禁点（回退会 409） */}
                        <button
                          onClick={() => markStep(s.id, 'done')}
                          disabled={s.status === 'done' || s.status === 'failed'}
                          title={s.status === 'failed' ? '失败步骤请用 CLI: task steps set 重试' : undefined}
                          className="w-3.5 h-3.5 rounded-full shrink-0 grid place-items-center border-0"
                          style={{
                            border: s.status === 'done' ? 'none' : '1.5px solid var(--border2)',
                            background: s.status === 'done' ? 'var(--ok)' : 'transparent',
                            cursor: s.status === 'done' || s.status === 'failed' ? 'default' : 'pointer',
                            opacity: s.status === 'failed' ? 0.45 : 1,
                          }}
                        >
                          {s.status === 'done' ? (
                            <svg width="7" height="7" viewBox="0 0 24 24" fill="none" stroke="var(--action-text)" strokeWidth="4" strokeLinecap="round" strokeLinejoin="round">
                              <polyline points="20 6 9 17 4 12" />
                            </svg>
                          ) : null}
                        </button>
                        <span className="shrink-0 px-1.5 py-[1px] rounded text-[10px] font-medium" style={stepChip(s.status)}>
                          {STEP_LABEL[s.status] || s.status}
                        </span>
                        <span style={{ color: 'var(--muted)' }}>#{s.seq}</span>
                        <span style={{ color: 'var(--text)' }}>{s.title}</span>
                      </div>
                    ))}
                  </div>
                )}
                {done && t.completed_note ? (
                  <div className="text-[11px]" style={{ color: 'var(--muted)' }}>
                    <b style={{ color: 'var(--text)' }}>完成备注</b> {t.completed_note}
                  </div>
                ) : null}
                {/* 轨迹采用窄卡摘要与时间轴详情配合的呈现方式。
                    展开卡保留简化信息，完整谱系通过既有深链进入时间轴：
                    步骤、动态和谱系不混排成长列表，避免撑满窄卡；
                      · 谱系明细**归时间轴**：给「到时间轴看完整谱系 →」跳转（复用既有定位深链
                        `#/lineage?node=<最新节点>`，命中折叠段会自动展开、并居中选中）；
                        本卡没有节点时退到 `?project=<该项目>`（**如实标明**看的是项目谱系，不是本卡轨迹）。
                      · 展开区只留**文字信息**：最近 3 条动态（这是本卡唯一"只属于自己"的历史 ——
                        时间轴里没有 activity，全删掉会让 open 卡在 UI 上彻底看不到自己的历史）。
                      · 计数只报非零项（0 不显示，同徽标口径）。
                    ⚠️ 本区新引入的**唯一**可交互元素是那个跳转链接（`data-trace-jump`）；
                       其余仍是纯文本，别在这里加 button/input/select。 */}
                <div className="mt-2 pt-2" data-trace-card={t.id} style={{ borderTop: '1px solid var(--border)' }}>
                  {/* 表头一行放两样：非零计数 + 跳转入口（**同一行**，别为跳转单开一行 ——
                      以控制展开高度，避免重复增加行数。
                      ⚠️ E23 实测：窄卡里"计数 + 长链接"挤在一行会把计数压成竖排
                      （ui-visual-check 的 verticalText HARD：avail=19 need=32 lines=3）⇒
                      `flex-wrap` 让放不下的一方换行，计数 `shrink-0 + nowrap` 永不压缩。 */}
                  <div className="text-[11px] font-medium mb-1.5 flex flex-wrap items-center gap-x-2 gap-y-1" style={{ color: 'var(--text)' }}>
                    <span className="shrink-0">轨迹</span>
                    <span className="font-normal shrink-0" style={{ color: 'var(--muted)', whiteSpace: 'nowrap' }} data-trace-counts={t.id}>
                      {[
                        nodeCount > 0 ? `谱系 ${nodeCount}` : '',
                        traceActEvents.length > 0 ? `动态 ${traceActEvents.length}` : '',
                        STEPS_UI_ENABLED && stepsRef.current.length > 0 ? `步骤 ${stepsRef.current.length}` : '',
                      ].filter(Boolean).join(' · ') || '暂无'}
                    </span>
                    <span className="ml-auto font-normal shrink-0" style={{ whiteSpace: 'nowrap' }}>
                      {jumpNodeId ? (
                        <Link
                          to={`/lineage?node=${jumpNodeId}`}
                          data-trace-jump={t.id}
                          data-trace-jump-kind="node"
                          title={`到时间轴看这张卡的谱系节点（${nodeCount} 个）—— 画布会定位并选中最新那个`}
                          style={{ color: 'var(--accent-ink)', textDecoration: 'none' }}
                        >
                          到时间轴看完整谱系 →
                        </Link>
                      ) : t.project_id ? (
                        <Link
                          to={`/lineage?project=${t.project_id}`}
                          data-trace-jump={t.id}
                          data-trace-jump-kind="project"
                          title="本卡暂无谱系节点（开卡阶段不进谱系）—— 这个入口打开的是该项目在时间轴上的谱系"
                          style={{ color: 'var(--accent-ink)', textDecoration: 'none' }}
                        >
                          到时间轴看该项目谱系 →
                        </Link>
                      ) : (
                        <span data-trace-jump={t.id} data-trace-jump-kind="none" style={{ color: 'var(--muted)' }}>
                          无谱系节点、无归属项目 —— 无可跳视图
                        </span>
                      )}
                    </span>
                  </div>
                  {traceErr ? (
                    /* E25 ③：按卡取数**失败** ⇒ 不许说"这张卡还没有动态"（取不到 ≠ 没有）。
                       原来失败静默、空态文案照说"还没有"，正是同一族的假话。 */
                    <div className="text-[11px] py-0.5" data-trace-error={t.id} style={{ color: 'var(--warn-ink)' }}>
                      轨迹未能取到（请求失败：{traceErr}）—— 是"取不到"，不是"没有"
                    </div>
                  ) : traceVer > 0 && traceActEvents.length === 0 ? (
                    <div className="text-[11px] py-0.5" data-trace-empty={t.id} style={{ color: 'var(--muted)' }}>
                      {nodeCount > 0
                        ? '本卡暂无动态 —— 谱系轨迹已归位到时间轴（见下方跳转）'
                        : '暂无轨迹记录 —— 这张卡还没有动态，也没有谱系节点'}
                    </div>
                  ) : traceVisible.length === 0 ? (
                    /* 只剩"折叠行那条" ⇒ 不重复渲染，但**必须说清它去哪了**（别让人以为丢了/没有）。 */
                    <div className="text-[11px] py-0.5" data-trace-dup-only={t.id} style={{ color: 'var(--muted)' }}>
                      本卡只有这 1 条动态，已在卡面「最新」行（这里不再重复）
                    </div>
                  ) : (
                    traceVisible.map((ev) => (
                      <div
                        key={ev.key}
                        className="flex flex-wrap items-start gap-x-2 gap-y-0.5 py-1 text-[11.5px]"
                        data-trace-item={ev.kind}
                        data-trace-at={ev.at ?? ''}
                        data-trace-actor={ev.actor}
                      >
                        <span className="shrink-0 px-1.5 py-[1px] rounded text-[10px] font-medium" style={TRACE_KIND.activity.chip}>
                          {TRACE_KIND.activity.label}
                        </span>
                        <span className="shrink-0" style={{ color: 'var(--muted)', fontVariantNumeric: 'tabular-nums' }}>
                          {ev.at ? fmtStamp(ev.at) || '—' : '—'}
                        </span>
                        <span className="shrink-0" style={{ color: 'var(--text)', fontWeight: 600 }} title={ev.actor || undefined}>
                          {ev.actor ? actorShort(ev.actor) : '—'}
                        </span>
                        <span className="shrink-0" style={{ color: TRACE_KIND.activity.color }}>{ev.label}</span>
                        <span
                          className="min-w-0 flex-1"
                          title={ev.text}
                          style={{ color: 'var(--muted)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                        >
                          {ev.text}
                        </span>
                      </div>
                    ))
                  )}
                  {dupHidden === 1 && traceVisible.length > 0 && (
                    /* 去重需显式说明：最新事件仍在卡面展示，历史记录没有被静默丢弃。 */
                    <div className="text-[11px]" data-trace-dup-hidden={t.id} style={{ color: 'var(--muted)' }}>
                      最新 1 条见卡面「最新」行（此处不重复）
                    </div>
                  )}
                  {traceMore > 0 && (
                    <div className="text-[11px]" data-trace-more={t.id} style={{ color: 'var(--muted)' }}>
                      另有 {traceMore} 条动态 —— 用 CLI `task activity` 或右栏「最近动态」查看
                    </div>
                  )}
                </div>
                {/* L6 交接 / G1：产物与引用（只读逐条渲染 t.evidence）。
                    空清单给一行灰字（原来整块不渲染 → 展开行看起来"没有引用区"，
                    分不清「没有引用」和「这功能没做」）。 */}
                {evTotal === 0 ? (
                  <div className="text-[11px]" data-evidence-empty={t.id} style={{ color: 'var(--muted)' }}>
                    暂无 evidence 引用（约定前缀 note:纸条 / doc:长文 / commit:提交 / file:文件）
                  </div>
                ) : (
                  <div className="pt-2" data-evidence-card={t.id} style={{ borderTop: '1px solid var(--border)' }}>
                    <div className="text-[11px] font-medium mb-1" style={{ color: 'var(--text)' }}>产物与引用</div>
                    {EVIDENCE_GROUP_KEYS.map((p) => evGroups[p].length === 0 ? null : (
                      <div key={p} className="text-[11px] flex flex-wrap gap-1.5 items-center mb-0.5" style={{ color: 'var(--muted)' }}>
                        <span className="chip soft shrink-0">{EVIDENCE_LABEL[p]}</span>
                        {evGroups[p].map((ref, i) => (
                          <span
                            key={i}
                            title={ref}
                            style={{ maxWidth: '100%', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                          >
                            {ref}
                          </span>
                        ))}
                      </div>
                    ))}
                    <div className="text-[10px] mt-0.5" style={{ color: 'var(--muted)', opacity: 1 }}>
                      锚点存在性由后端按四类判据软校验，计数见最近动态
                    </div>
                  </div>
                )}
              </div>
            )}
            </div>
          </div>
        </div>
      </div>
    )
  }

  /** 动态流点击 → 定位到卡（已在当前视图就滚过去并展开；已归档就提示去复查页） */
  const jumpToTask = (taskId: string | null) => {
    if (!taskId) return
    const el = document.querySelector('[data-task="' + taskId + '"]')
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'center' })
      setExpanded(taskId)
      return
    }
    const t = tasks.find((x) => x.id === taskId)
    if (t && (t.status === 'done' || t.status === 'dropped')) {
      showToast('该卡已归档 —— 点顶部「已完成」看复查视图', true)
      return
    }
    showToast('该任务不在当前筛选下', true)
  }

  /** 右栏 = 当前焦点 + 最近动态。
   *  主区展示在办工作流，右栏展示当前焦点与最新变化。
   *  完成卡整体退到「已完成」复查页 —— 主页权重全部给现在还活着的东西。 */
  const boardRail = (
    <aside className="card-rail" style={{ flex: '0 1 264px', minWidth: 236, display: 'flex', flexDirection: 'column', gap: 14 }}>
      <div className="card" style={{ padding: '13px 14px' }}>
        <div className="flex items-center gap-1.5 text-[12.5px] font-bold" style={{ color: 'var(--text)' }}>
          <Activity className="w-3.5 h-3.5" style={{ color: 'var(--accent-ink)' }} /> 当前焦点
          <span className="ml-auto text-[10.5px] font-medium" style={{ color: 'var(--muted)' }}>本页在办 {openCount}</span>
        </div>
        <div className="mt-2">
          {focusRows.map((row) => (
            <button
              type="button"
              className="rail-button"
              key={row.key}
              data-focus={row.key}
              data-n={row.n ?? ''}
              onClick={row.onClick}
              title={row.onClick ? '点击筛选' : undefined}
              style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '5px 0', cursor: row.onClick ? 'pointer' : 'default' }}
            >
              <span className="w-2 h-2 rounded-[3px] shrink-0" style={{ background: row.color }} />
              <span className="text-[11.8px]" style={{ color: 'var(--text)' }}>{row.label}</span>
              <span className="ml-auto text-[13.5px] font-bold" style={{ color: (row.n ?? 0) > 0 ? row.color : 'var(--muted)', fontVariantNumeric: 'tabular-nums' }}>{row.n ?? '—'}</span>
            </button>
          ))}
        </div>
      </div>

      <div className="card" style={{ padding: '13px 14px' }}>
        <div className="flex items-center gap-1.5 text-[12.5px] font-bold" style={{ color: 'var(--text)' }}>
          <Activity className="w-3.5 h-3.5" style={{ color: 'var(--sky)' }} /> 最近动态
          <button
            onClick={refreshAll}
            title={feedAt ? '刷新（上次 ' + feedAt + '）' : '刷新'}
            aria-label="刷新任务与动态"
            className="ml-auto min-w-8 min-h-8 grid place-items-center border-0 bg-transparent cursor-pointer p-0.5 rounded"
            style={{ color: 'var(--muted)' }}
          >
            <RefreshCw className={'w-3.5 h-3.5' + (feedLoading ? ' animate-spin' : '')} />
          </button>
        </div>
        <div className="text-[10.5px] mb-1" style={{ color: 'var(--muted)' }}>{feedAt ? '更新于 ' + feedAt : '读取中…'}</div>
        {feed.length === 0 ? (
          /* E25 ③：空态必须区分「取不到」与「没有」——
             批量返回 0 行时窗口必然未满（0 < size）⇒ "没有动态"是真全局否定，可用；
             但请求失败时 feed 也是空，那时说"暂无动态"是把取不到说成没有。 */
          feedErr ? (
            <div className="text-[11.5px] py-3 text-center" data-feed-error style={{ color: 'var(--warn-ink)' }}>
              动态未能取到（请求失败）—— 是"取不到"，不是"没有"
            </div>
          ) : (
            <div className="text-[11.5px] py-3 text-center" style={{ color: 'var(--muted)' }}>暂无动态</div>
          )
        ) : feed.map((a) => {
          const t = a.task_id ? tasks.find((x) => x.id === a.task_id) : undefined
          const line2 = (t && t.title) || a.note || (a.to_status ? (a.from_status || '—') + ' → ' + a.to_status : '—')
          return (
            <button
              type="button"
              className="rail-button"
              disabled={!a.task_id}
              key={a.id}
              data-feed
              data-actor={a.actor}
              data-task-id={a.task_id ?? ''}
              onClick={() => jumpToTask(a.task_id)}
              title={a.note || undefined}
              style={{ padding: '6px 0', borderTop: '1px solid var(--border)', cursor: a.task_id ? 'pointer' : 'default' }}
            >
              <div className="flex items-center gap-1.5 text-[11.5px]">
                <span style={{ color: 'var(--muted)', fontVariantNumeric: 'tabular-nums', flexShrink: 0 }}>{relTime(a.created_at)}</span>
                <span style={{ color: 'var(--text)', fontWeight: 600, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={a.actor}>{actorShort(a.actor)}</span>
                <span style={{ color: 'var(--accent-ink)', flexShrink: 0 }}>{ACT_LABEL[a.action] || a.action}</span>
              </div>
              <div className="text-[11.2px] mt-[2px]" style={{ color: 'var(--muted)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{line2}</div>
              {/* R57：把 R55 已落进 activity detail 的 warning_counts 按 evidence 类别显示成可数状态；
                  无 counts 的条目零新增 DOM。后端软校验四类锚点，UI 只读不重算。 */}
              {(() => {
                const wc = (a.detail as any)?.warning_counts as Record<string, number> | undefined
                if (!wc || typeof wc !== 'object') return null
                const keys = Object.keys(wc).filter((k) => k.startsWith('evidence_ref_'))
                if (keys.length === 0) return null
                return (
                  <div
                    className="text-[10.5px] mt-[2px]"
                    data-warning-counts={a.id}
                    title={keys.map((k) => k + ': ' + wc[k]).join('\n')}
                    style={{ color: 'var(--warn-ink)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                  >
                    锚点校验 {keys.reduce((n, k) => n + (Number(wc[k]) || 0), 0)} 条：{keys.map((k) => k.replace('evidence_ref_', '') + ' ' + wc[k]).join(' · ')}
                  </div>
                )
              })()}

            </button>
          )
        })}
      </div>
    </aside>
  )

  return (
    <V4Shell>
      {/* 过滤 chip 行 + 看板/时间轴切换 */}
      <div className="tasks-toolbar">
        <div className="tasks-actions">
        {/* 2026-10-28：状态列内按项目分组（默认开）—— 同项目卡聚在一起、加一行项目头。
            这是**显示层**开关：不改数据、不改筛选、不改深链。 */}
        <button
          className="chip"
          data-group-projects={groupByProject ? 'on' : 'off'}
          style={{ cursor: 'pointer', color: groupByProject ? 'var(--accent-ink)' : 'var(--muted)' }}
          onClick={() => setGroupByProject((v) => !v)}
          title="状态列内把同一项目的卡聚合在一起（默认开；只是显示方式，不改任何数据）"
        >
          {groupByProject ? '✓ 按项目分组' : '按项目分组'}
        </button>
        <div className="view-switch flex rounded-[10px] p-0.5" style={{ background: 'var(--surface2)', border: '1px solid var(--border)' }}>
          {(['board', 'tl'] as const).map((v) => (
            <button
              key={v}
              type="button"
              aria-pressed={view === v}
              onClick={() => setView(v)}
              className="border-0 px-2.5 py-1 rounded-[7px] cursor-pointer text-[11.5px] transition-all"
              style={{
                background: view === v ? 'var(--surface)' : 'transparent',
                color: view === v ? 'var(--text)' : 'var(--muted)',
                fontWeight: view === v ? 600 : 400,
                boxShadow: view === v ? 'var(--shadow)' : 'none',
              }}
            >
              {v === 'board' ? '看板' : '时间轴'}
            </button>
          ))}
        </div>
        <button className="btn primary" onClick={() => setCreating((v) => !v)}>
          <Plus className="w-3.5 h-3.5" /> 新建任务
        </button>
        </div>
        <div className="tasks-filters" aria-label="任务筛选">
        {(['all', 'doing', 'unclaimed', 'issue', 'done'] as TimeFilter[]).map((k) => (
          <button
            key={k}
            className={chipCls(k)}
            type="button"
            aria-pressed={timeFilter === k}
            title={k === 'all' ? '在办筛选：待分拣 + 进行中；侧栏任务数另含已受理' : undefined}
            style={{ cursor: 'pointer', ...chipStyle(k) }}
            onClick={() => setTimeFilter(k)}
          >
            {/* 计数只给"要盯的"三格：逾期/越权带 0 消退，已完成常显数字——它是归档入口，
                保留归档计数，使完成卡的去向与入口清晰可见。 */}
            {/* E29/task-64：计数一律用**后端 total / 真值**（`statusTotals` / `doneTotal` / 事件台账），
                不再用"拉到的行数"（那是 B1 假 0 的同族错误）。 */}
            {{ all: `在办 ${statusTotals.inbox !== undefined && statusTotals.doing !== undefined ? statusTotals.inbox + statusTotals.doing : '—'}`,
               doing: `进行中 ${statusTotals.doing ?? '—'}`,
               unclaimed: unclaimed.length ? `无人认领 ${unclaimed.length}` : '无人认领',
               /* `planned` 不在当前 UI 页签中，仍保持原状态契约。
                  已受理记录通过 CLI 或兼容读取路径查看，
                  不因看板列和页签配置变化而丢失。
                  需要看它们时走 CLI：`task ls --status planned`。 */
               /* planned 不在页签数组里，但 `TimeFilter` 仍包含它（兼容旧深链）⇒ 这里必须留键，
                  否则 `[k]` 索引会 TS2339。它永远不会被渲染。 */
               planned: `已受理 ${statusTotals['planned'] ?? 0}`,
                /* WS-G：两个来源**分开报**（存量 / 在账），绝不合并成一个数字。
                   存量取不到（503）时不显示 0 冒充"没有"，改写「存量不可用」。 */
                issue: issueIndex
                  ? `问题 ${issueIndex.iss_total}（存量）`
                    + (issueLedgerCount > 0 ? ` · 在账 ${issueLedgerCount}` : '')
                  : '问题（存量不可用）' + (issueLedgerCount > 0 ? ` · 在账 ${issueLedgerCount}` : ''),
               done: '已完成 ' + (doneTotal ?? '—') }[k]}
          </button>
        ))}
        {/* T-54：未复核的完成卡计数（纯文字，复用 --muted；数字由上面的列表字段算，不加接口）。
            常显而非 0 隐：完成卡归档进「已完成」页后不显数字，这个口径就等于隐身。 */}
        {/* E29/task-64：期限类计数采用条件呈现，缺少 due_at 时不能
            显示裸 0 并暗示今天确知没有到期任务；
            一旦有人开始填 due_at，逾期针自动出现（判据保留）。 */}
        {/* E38/task-75：不渲染「未设期限」说明分支。
           为什么不留（这条知识留在这里，**不进 UI、不进 tooltip**）：
             ① 泄漏内部术语：`due_at` 是**数据库列名**，不该出现在用户界面；
             ② 当前页面按状态分组，不为未启用的期限视图增加常驻说明；
                相关条件与计算能力仍保留在代码中；
             ③ 自相矛盾：前半句已说"未设期限"，后半句又把技术原因倒给用户。
           ⚠️ 但**只删文案、不删能力**（这是本卡的验收重点）：
             · 判据与条件渲染**原样保留**（仍是 `odCount === null` 判断）⇒ 一旦有人真开始填期限，
               逾期针会照旧自动出现（`data-due-state="known"`）；
             · "确知为 0" 仍要显示：「逾期 0（今天没有逾期）」—— 那与"没人用这个功能"是两回事；
             · `odCount` / `dueSetCount` 的取数一字未动。 */}
        {odCount !== null && (
          <button data-due-state="known" data-due-set-count={dueSetCount} className={chipCls('all')} style={{ cursor: 'pointer' }}
            onClick={() => setTimeFilter('all')}
            title={odCount === 0 ? '已设期限的卡里今天没有逾期' : `有 ${odCount} 张已过截止日还没动`}>
            逾期 {odCount}{odCount === 0 ? '（今天没有逾期）' : ''}
          </button>
        )}
        </div>
        <details className="review-details">
          <summary>复核详情{uncheckedDoneCount === null ? ' · 暂不可用' : ` · ${uncheckedDoneCount}`}</summary>
        <span
          data-unchecked-done={uncheckedDoneCount ?? ''}
          data-unchecked-done-recent={uncheckedRecent ?? ''}
          data-unchecked-done-old={uncheckedOld ?? ''}
          data-unchecked-done-pre-policy={uncheckedPrePolicy ?? ''}
          data-unchecked-done-post-policy={uncheckedPostPolicy ?? ''}
          data-unchecked-policy-since={uncheckedAll?.policySince ?? ''}
          data-unchecked-done-scope="full-library"
          className="text-[11.5px]"
          style={{ color: 'var(--muted)' }}
          title={uncheckedAll
            ? `口径（全库）：status=done 且 checked_by / check_method 缺其一 —— 在 ${uncheckedCovered} 张已完成卡上算，不是当前批次。`
              + ` **只有政策后的 ${uncheckedPostPolicy} 张是真缺口**（要求补）；`
              + ` 政策前 ${uncheckedPrePolicy} 张完成于完成凭据政策生效之前${uncheckedAll.policySince ? `（分界 ${uncheckedAll.policySince}，取自迁移 338 的 applied_at）` : ''}，`
              + ` 当时无凭据要求 ⇒ 无需补（把它们混进告警会制造一个永远清不掉的假数）。`
              + ` 「近 7 天 ${uncheckedRecent}」是另一个问题：近期完成的里有多少缺凭据（T-63 §6 反方③ 的分层口径保留）。`
            : '口径（全库）：status=done 且 checked_by / check_method 缺其一；本次取不到后端数据 —— 是"取不到"，不是"0"。'}
        >
          {uncheckedAll ? (
            <>
              {/* E42/task-82：旧 `covered > 200` 截断分支来自按 size=200 拉取完成卡的实现。
                  （「未复核 ≥N（仅前 200 张，全库 N 张）」）—— 那是 `status=done&size=200` 时代的产物：
                  数据源换成 `/stats.unchecked_done` 后，`total` 是**全库真值**、不再受 `PAGE_SIZE_MAX` 截断
                   ⇒ 该限制**在新数据源下不存在**，判据 `covered > 200` 会**误报**（夹具 total=5000 时就假红过）。
                  因此移除该分支与 `data-unchecked-degraded`；近期/历史分层继续保留。
                   若将来真要"取不到 → 退回旧拉取路径"，那条兜底（每状态 size=1）**也不经过本分支**（它只填计数）。 */}
                {/* fb429386：**要求补的只有 post_policy**（政策生效后完成却缺凭据 = 真缺口）。
                    政策前那批（pre_policy）没有凭据是**必然** —— 凭据三列是 T-54 迁移 338 才引入的，
                    它们完成得更早。原先把它们与真缺口混在一个「历史未复核」里 ⇒ 用户看到一个
                    永远清不掉的假告警（误报比漏报更严重）。 */}
                <span data-unchecked-post-policy="1"
                  style={{ color: uncheckedPostPolicy ? 'var(--danger-ink)' : 'var(--muted)' }}>
                  {uncheckedPostPolicy ? `未复核 ${uncheckedPostPolicy}（政策后·要求补）` : '未复核 0（政策后·要求补）'}
                </span>
                {uncheckedPrePolicy ? (
                  <span data-unchecked-pre-policy="1" style={{ color: 'var(--muted)', opacity: 1 }}>
                    {' · '}政策前 {uncheckedPrePolicy}（当时无凭据要求·无需补）
                  </span>
                ) : null}
                <span style={{ color: 'var(--muted)', opacity: 1 }}>
                  {' '}· 近 7 天 {uncheckedRecent} · 全库 {uncheckedAll.total}
                </span>
              </>
          ) : (
            <span data-unchecked-unavailable="1" style={{ color: 'var(--warn-ink)' }}>未复核：取不到（不是 0）</span>
          )}
        </span>
        </details>

      </div>

      {/* 新建表单（保留功能，换原型语言） */}
      {creating && (
        <div className="card mb-5 space-y-3">
          <div className="flex flex-wrap items-end gap-3">
            <div className="flex-1 min-w-[220px]">
              <label className="block text-[11px] mb-1" style={{ color: 'var(--muted)' }}>任务标题 *</label>
              <input
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && handleCreate()}
                placeholder="要做什么？"
                className="w-full px-3 py-2 text-sm rounded-[10px] border focus:outline-none"
                style={{ borderColor: 'var(--control-border)', background: 'var(--surface)', color: 'var(--text)' }}
              />
            </div>
            <div>
              <label className="block text-[11px] mb-1" style={{ color: 'var(--muted)' }}>项目</label>
              <select
                value={newProject}
                onChange={(e) => setNewProject(e.target.value)}
                className="px-2.5 py-2 text-sm rounded-[10px] border focus:outline-none"
                style={{ borderColor: 'var(--control-border)', background: 'var(--surface)', color: 'var(--text)' }}
              >
                <option value="">未归类</option>
                {projects.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
              </select>
            </div>
            <div>
              <label className="block text-[11px] mb-1" style={{ color: 'var(--muted)' }}>状态</label>
              <select
                value={newStatus}
                onChange={(e) => setNewStatus(e.target.value as TaskStatus)}
                className="px-2.5 py-2 text-sm rounded-[10px] border focus:outline-none"
                style={{ borderColor: 'var(--control-border)', background: 'var(--surface)', color: 'var(--text)' }}
              >
                {/* F-01（卡 52f87783）：**建卡只能是入口态** —— 终态（done/dropped）后端一律 422
                    （完成必须走 POST /tasks/{id}/done、废弃走建卡后改状态）⇒ 这里不再提供，
                    免得用户选了才吃到 422。列表同源：ENTRY_STATUSES = TASK_STATUSES − 终态。 */}
                {ENTRY_STATUSES.map((s) => <option key={s} value={s}>{STATUS_LABEL[s] || s}</option>)}
              </select>
            </div>
            <div>
              <label className="block text-[11px] mb-1" style={{ color: 'var(--muted)' }}>归属</label>
              <input
                value={newOwner}
                onChange={(e) => setNewOwner(e.target.value)}
                placeholder="可空，按项目自动推断"
                className="px-2.5 py-2 text-sm rounded-[10px] border focus:outline-none"
                style={{ borderColor: 'var(--control-border)', background: 'var(--surface)', color: 'var(--text)', width: 150 }}
              />
            </div>
            <div>
              <label className="block text-[11px] mb-1" style={{ color: 'var(--muted)' }}>优先级</label>
              <select
                value={newPriority}
                onChange={(e) => setNewPriority(parseInt(e.target.value, 10))}
                className="px-2.5 py-2 text-sm rounded-[10px] border focus:outline-none"
                style={{ borderColor: 'var(--control-border)', background: 'var(--surface)', color: 'var(--text)' }}
              >
                {PRIORITY_LABELS.map((label, i) => <option key={label} value={i}>{label}</option>)}
              </select>
            </div>
            <button className="btn primary" onClick={handleCreate} disabled={!title.trim() || creatingBusy} style={!title.trim() ? { opacity: 0.5 } : undefined}>
              {creatingBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Plus className="w-3.5 h-3.5" />}
              添加
            </button>
          </div>
        </div>
      )}

      {error && (
        <div className="mb-4 px-4 py-2.5 rounded-[10px] text-[12.5px]" style={{ background: 'var(--danger-soft)', color: 'var(--danger-ink)' }}>
          {error}
        </div>
      )}

      {loading ? (
        <div className="flex items-center justify-center py-16" style={{ color: 'var(--muted)' }}>
          <Loader2 className="w-5 h-5 animate-spin mr-2" /> 加载中…
        </div>
      ) : (
        /* 主区展示在办工作流，右栏承接焦点与动态，形成两个内容区域。
           旧版 repeat(auto-fill,minmax(250px,1fr)) 在只剩三列时右侧空出一格 ——
           空位改成有内容的功能栏，而不是靠拉伸卡片去填。 */
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 14, alignItems: 'flex-start' }}>
          <div style={{ flex: '1 1 620px', minWidth: 0 }}>
            {view === 'board' ? (
              // 已完成筛选只渲染完成卡瀑布流，不使用看板列或混入其它状态。
              timeFilter === 'done' ? (
                (() => {
                  const doneList = filtered.filter((t) => t.status === 'done').sort(sortFn)
                  /* E28/task-56：空态区分请求失败、全库为空和仅本页没有行：
                     · 取不到（请求失败）⇒ 明说取不到，**绝不写"还没有"**；
                     · 总共没有（后端 total === 0）⇒ 才是真全局否定；
                     · 本页没有（total > 0 但没有行，例如页码翻过头）⇒ 如实说"本页没有"。 */
                  const paging = (
                    <div data-done-paging="1" data-done-total={doneTotal ?? ''} data-done-page={donePage} data-done-pages={donePageCount}
                      /* E31/task-66 修 375 挤压：原来是 `flex`（默认 nowrap）⇒ 375px 下 5 个节点互相压缩，
                         越权 chip 折 2 行、翻页按钮竖排 3 行（新引入的 10 条 HARD）。现在改成
                         **可整项折行** + 每个交互项 `whitespace-nowrap shrink-0`（单项永不竖排/不挤压）：
                         · 窄屏：越权开关 `basis-full` 独占一行，计数与翻页按钮走下一行（**主动设计的折行**）；
                         · ≥640px（含 1440）：`sm:basis-auto` ⇒ 与改动前**逐像素相同**的单行布局。
                         计数 span 改成 `flex-1`（替代原来的空 `flex-1` 撑开 div），少一个节点、1440 观感不变。 */
                      className="flex flex-wrap items-center gap-x-2 gap-y-1.5 mb-2.5 text-[11.5px]" style={{ color: 'var(--muted)' }}>
                      <button data-ovr-switch={onlyOvr ? 'on' : 'off'} data-ovr-total={ovrCount} data-ovr-page={filtered.filter((t) => overrideIds.has(t.id)).length}
                        className="chip basis-full sm:basis-auto text-left whitespace-nowrap shrink-0"
                        style={{ cursor: 'pointer', color: onlyOvr ? 'var(--accent-ink)' : 'var(--muted)' }}
                        onClick={() => setOnlyOvr(!onlyOvr)}
                        title={`越权领取 = 事件台账（/api/activity?action=claim_override）真值 ${ovrCount} 次；本页 ${filtered.filter((t) => overrideIds.has(t.id)).length} 张。判据已改：不再用完成者≠归属。`}>
                        越权领取 {ovrCount}（台账）{onlyOvr ? ` · 本页 ${filtered.filter((t) => overrideIds.has(t.id)).length}` : ''}
                      </button>
                      <span data-done-count-label="1" className="flex-1 min-w-0">
                        共 {doneTotal === null ? '—（取不到）' : doneTotal} 条 · 第 {donePage} / {donePageCount} 页
                        {doneTotal !== null && doneTotal > DONE_PAGE_SIZE ? ` · 每页 ${DONE_PAGE_SIZE} 条` : ''}
                      </span>
                      <button className="chip whitespace-nowrap shrink-0" disabled={donePage <= 1 || doneLoading} style={{ cursor: donePage <= 1 ? 'default' : 'pointer', opacity: donePage <= 1 ? 0.45 : 1 }}
                        onClick={() => loadDonePage(donePage - 1)} data-done-prev="1">上一页</button>
                      <button className="chip whitespace-nowrap shrink-0" disabled={donePage >= donePageCount || doneLoading} style={{ cursor: donePage >= donePageCount ? 'default' : 'pointer', opacity: donePage >= donePageCount ? 0.45 : 1 }}
                        onClick={() => loadDonePage(donePage + 1)} data-done-next="1">下一页</button>
                    </div>
                  )
                  if (doneErr) return (
                    <div data-done-empty="error" style={{ color: 'var(--warn-ink)' }} className="text-[12.5px] py-3">
                      {paging}
                      完成卡**未能取到**（请求失败：{doneErr}）—— 是"取不到"，不是"没有"。
                      <button className="chip ml-2" onClick={() => loadDonePage(donePage)}>重试</button>
                    </div>
                  )
                  if (doneList.length === 0) return (
                    <div className="text-[12.5px] py-3" data-done-empty={doneTotal === 0 ? 'total' : 'page'} style={{ color: 'var(--muted)' }}>
                      {paging}
                      {doneTotal === 0 ? '还没有已完成的任务（后端 total=0，确知总共没有）'
                        : `本页没有完成卡（共 ${doneTotal} 条）—— 翻回上一页看看`}
                    </div>
                  )
                  return (
                    <div>
                      {paging}
                    {/* 行列间距一致：卡片自带 marginBottom 9 + wrapper 5 = 14 = columnGap。
                        复查视图右栏不渲染，主区独占整幅，三栏宽度与改造前一致。
                        （2026-11-15 task-3 验收修复：这两行原是 `//` 注释，但 JSX 里 `//`
                        不被当注释 ⇒ 从 091c23a 起它们一直被渲染成可见文本——
                        ui-visual-check done 视图帧实测抓到。改为 JSX 注释形态。） */}
                    <div style={{ columns: '272px 3', columnGap: 14 }}>
                      {doneList.map((t: Task) => (
                        /* display:flow-root = 阻断与卡片 marginBottom 的外边距塌陷，行/列间距才能都等于 14 */
                        <div key={t.id} style={{ breakInside: 'avoid', display: 'flow-root', marginBottom: 5 }}>
                          <TaskCard t={t} />
                        </div>
                      ))}
                    </div>
                    </div>
                  )
                })()
              ) : (
                <>
                  {/* auto-fit（不是 auto-fill）：宽屏正好三列、窄屏自动降到 2/1 列，
                      且空轨道会被折叠 —— 宽屏不会留出第 4 格空槽，窄屏也不会把卡压成竖排 */}
                  {timeFilter === 'unclaimed' && (
                    /* T-63 反方②：26 张里 24 张是 agent 自家挂账卡 ⇒ 必须带来源与年龄，
                       否则无人认领只是把归属没填翻译成一次情绪压力、制造积压错觉。 */
                    <div data-unclaimed-note="1" className="text-[11.5px] mb-2" style={{ color: 'var(--muted)' }}>
                      无人认领 {unclaimed.length} 张 ＝ <b style={{ color: 'var(--text)' }}>agent 挂的 {unclaimedAgent}</b>
                      {unclaimedAgent ? `（最老 ${unclaimedOldestDays} 天）` : ''} · <b style={{ color: 'var(--text)' }}>人写的 {unclaimedHuman}</b>
                      —— agent 挂账卡本来就不需要人认领，先看人写的那 {unclaimedHuman} 张；无归属提示不等于积压。
                    </div>
                  )}
                  {tasksTruncated && (
                    /* E28/task-56：看板这批被 size 窗口截断（后端 total 更大）⇒ **明写"仅显示前 N 张"**，
                       同时显示总数；只写入 data 属性不能让使用者知道列表被截断。 */
                    <div data-board-truncated-note="1" className="text-[11.5px] mb-2" style={{ color: 'var(--warn-ink)' }}>
                      看板仅显示最近 {tasks.length} 张（后端共 {boardTotal ?? '—'} 张，含已完成）—— 计数口径见下方「仅本页」标注
                    </div>
                  )}
                  {/* `doing` / `unclaimed` 过滤后不再按全部状态分列，
                      那两列（待分拣/已受理）在各自过滤下**结构性恒空**（不是数据问题，是形态选错），
                      改走**扁平卡片流**（与「已完成」复查页同款）。`all` 仍走看板（三列都有意义）。
                      2026-10-24（WS-G）：`issue` tab **不再走扁平流** —— 它改走 IssueFace 双段
                      （A 存量索引 + B 在账纸条）。原因：扁平流的数据源是 `filtered`（tasks 批次），
                      任务来源前缀不能代表索引中的完整问题存量，
                      因此问题面采用专用数据源，不仅修改 tasks 批次的显示文案。 */}
                  {timeFilter === 'issue' ? (
                    <IssueFace
                      index={issueIndex}
                      indexErr={issueIndexErr}
                      notes={issueNotes}
                      notesTotal={issueNotesTotal}
                      notesErr={issueNotesErr}
                      projects={projects}
                      openProject={issueOpenProject}
                      setOpenProject={setIssueOpenProject}
                    />
                  ) : timeFilter === 'doing' || timeFilter === 'unclaimed' ? (
                    <div className="grid gap-3.5 items-start" data-flat-view={timeFilter}
                         style={{ gridTemplateColumns: 'repeat(auto-fill,minmax(220px,1fr))' }}>
                      {filtered.length === 0 ? (
                        <div data-flat-empty="1" className="text-[12px]" style={{ color: 'var(--muted)', padding: 18 }}>
                          {FLAT_EMPTY_TEXT[timeFilter]}
                        </div>
                      ) : (
                        filtered.map((t) => (
                          <div key={t.id} style={{ breakInside: 'avoid', display: 'flow-root' }}>
                            <TaskCard t={t} />
                          </div>
                        ))
                      )}
                    </div>
                  ) : (
                  <div className="grid gap-3.5 items-start" data-tasks-truncated={tasksTruncated ? '1' : '0'} style={{ gridTemplateColumns: 'repeat(auto-fit,minmax(220px,1fr))' }}>
                    {boardCols.map((col) => (
                      <div
                        key={col.key}
                        data-col={col.key}
                        style={{
                          background: 'var(--surface2)',
                          border: '1px solid var(--border)',
                          borderRadius: 'var(--radius)',
                          padding: 11,
                          minHeight: 120,
                          transition: 'border-color .15s',
                        }}
                      >
                        <div className="flex items-center gap-1.5 text-[12.5px] font-bold mb-2.5 px-[3px]" style={{ color: 'var(--text)' }}>
                          <span className="w-2 h-2 rounded-[3px]" style={{ background: col.color }} />
                          {col.label}
                          {/* 有货的列数字上色 —— 空列退成灰，一眼分得出哪里是活的。
                              待复核列的 total 是全库真值（/stats），本页只渲染前 50 张 ⇒ 两者不同就显式标注，
                              不把"本页 50"说成"总共 50"。 */}
                          <span className="ml-auto font-bold" style={{ color: col.list.length ? col.color : 'var(--muted)', fontVariantNumeric: 'tabular-nums' }}>
                            {col.list.length}
                            {col.total != null && col.total !== col.list.length ? (
                              <span style={{ opacity: 1, fontWeight: 400 }}> / {col.total}</span>
                            ) : null}
                          </span>
                        </div>
                        {(() => {
                          // 2026-10-28：列内按项目分组（开关在工具栏）。只改渲染顺序/分组头，
                          // 不改数据、不改筛选、不改深链；关掉时与旧渲染逐卡一致。
                          // task-3：inbox 列点「显示全部 N 张」后突破 cap（列内本地状态，只影响渲染）。
                          const cap = col.key === 'inbox' && inboxShowAll ? undefined : col.cap
                          const visible = col.list.slice(0, cap ?? col.list.length)
                          if (!groupByProject) {
                            return visible.map((t) => <TaskCard key={t.id} t={t} />)
                          }
                          const order: string[] = []
                          const groups = new Map<string, Task[]>()
                          for (const t of visible) {
                            const pid = t.project_id ?? '__none__'
                            if (!groups.has(pid)) { groups.set(pid, []); order.push(pid) }
                            groups.get(pid)!.push(t)
                          }
                          return order.map((pid) => {
                            const items = groups.get(pid)!
                            return (
                              <div key={pid} data-project-group={pid === '__none__' ? '' : pid}>
                                <div
                                  data-project-group-header={pid === '__none__' ? '' : pid}
                                  className="flex items-center gap-1.5 text-[11px] mb-1.5 px-[3px]"
                                  style={{ color: 'var(--muted)' }}
                                >
                                  <span className="chip soft">{projectName(pid === '__none__' ? null : pid)}</span>
                                  <span>{items.length}</span>
                                </div>
                                {items.map((t) => <TaskCard key={t.id} t={t} />)}
                              </div>
                            )
                          })
                        })()}
                        {col.key === 'inbox' && col.cap != null && col.list.length > col.cap ? (
                          /* task-3：inbox 列的 cap 兜底从"去已完成页看"换成列内 toggle ——
                             待分拣的卡不是已完成卡，本列就能看全（纯本地状态，不发新请求）。 */
                          <button
                            data-inbox-showall={inboxShowAll ? 'all' : 'capped'}
                            className="text-[11px]"
                            style={{ display: 'block', width: '100%', textAlign: 'center', padding: '6px 8px',
                              cursor: 'pointer', color: 'var(--muted)', background: 'transparent',
                              border: '1px dashed var(--border2)', borderRadius: 'var(--radius-sm)' }}
                            onClick={() => setInboxShowAll(!inboxShowAll)}
                            title={inboxShowAll ? `收起，恢复只显示前 ${INBOX_COL_CAP} 张` : `本列共 ${col.list.length} 张，只显示了前 ${INBOX_COL_CAP} 张`}
                          >
                            {inboxShowAll ? `收起，只显示前 ${INBOX_COL_CAP} 张` : `显示全部 ${col.list.length} 张`}
                          </button>
                        ) : col.cap != null && col.list.length > col.cap ? (
                          /* 上限只压渲染，不压真值：列头 total 仍是全库数，这里如实报"还有多少张没显示" */
                          <div className="text-[11px] text-center py-1" style={{ color: 'var(--muted)' }}>
                            还有 {col.list.length - col.cap} 张未显示 —— 去「已完成」页看全部
                          </div>
                        ) : null}
                        {col.key === 'inbox' && col.sunk.length > 0 && (
                          /* task-3：沉底区 —— >30 天未动的待分拣卡收进列底折叠段，默认收起、点击展开。
                             **纯视图计算**：updated_at 本来就在单请求 status_in 的数据里，
                             不发新请求、不改任何状态；分拣与否仍由人自己操作（chip 提醒通道不变）。 */
                          <div data-inbox-sunk="1" data-sunk-count={col.sunk.length} style={{ marginTop: 9 }}>
                            <button
                              data-inbox-sunk-toggle={sunkOpen ? 'open' : 'closed'}
                              className="flex items-center gap-1.5 text-[11px]"
                              style={{ width: '100%', textAlign: 'left', padding: '7px 9px', cursor: 'pointer',
                                color: 'var(--muted)', background: 'transparent',
                                border: '1px dashed var(--border2)', borderRadius: 'var(--radius-sm)' }}
                              onClick={() => setSunkOpen(!sunkOpen)}
                              title={`>30 天没有动态的待分拣卡 ${col.sunk.length} 张 —— 收进这里免得占列；展开只是显示，不改状态、不发请求`}
                            >
                              <span style={{ display: 'inline-block', transform: sunkOpen ? 'rotate(90deg)' : 'none', transition: 'transform .15s' }}>▸</span>
                              <span>沉底（{col.sunk.length} · {'>'}{SUNK_DAYS} 天未动）</span>
                            </button>
                            {sunkOpen && col.sunk.map((t) => <TaskCard key={t.id} t={t} />)}
                          </div>
                        )}
                        {col.list.length === 0 && col.sunk.length === 0 && (
                          /* 空列不再写一个孤零零的「空」字：虚线槽是占位 + 一句流程提示
                             （task-3：fresh 空但 sunk>0 时不渲染 —— 列不是空的，是沉底的） */
                          <div style={{
                            border: '1px dashed var(--border2)', borderRadius: 'var(--radius-sm)',
                            padding: '14px 8px', textAlign: 'center', fontSize: 11.5, color: 'var(--muted)',
                          }}>
                            {col.hint}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                  )}
                  <div className="note-tip" style={{ marginTop: 13, fontSize: 11.8, color: 'var(--muted)', background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius-sm)', padding: '11px 13px', lineHeight: 1.7 }}>
                    <b style={{ color: 'var(--text)' }}>改状态</b>用卡片上的「状态下拉」（5 个状态全覆盖）——<b style={{ color: 'var(--text)' }}>拖动已移除</b>。<b style={{ color: 'var(--text)' }}>完成</b>请点卡片左侧圆圈（备注必填），完成卡当场归档，顶部 <b style={{ color: 'var(--text)' }}>「已完成 N」</b> 是唯一复查入口。<b style={{ color: 'var(--text)' }}>按优先级 + 截止日</b> 排序；改<b style={{ color: 'var(--text)' }}>归属</b>请展开卡片。
                    {/* 2026-10-21：这句只在**真三列**（all）时成立。
                        扁平流（doing/unclaimed/issue）下没有"列"、也没有"已受理"了 ——
                        实测截图里它照样渲染，等于对着瀑布流说"列内/前两列"。 */}
                    {timeFilter === 'all' ? (
                      <>前两列是同一堆待办的两个档位：<b style={{ color: 'var(--text)' }}>待分拣</b> → <b style={{ color: 'var(--text)' }}>已受理</b>。</>
                    ) : null}
                  </div>
                </>
              )
            ) : filtered.length === 0 ? (
              <div className="empty">当前筛选下没有任务 —— 点「新建任务」或调整筛选</div>
            ) : (
              <div>
                {timeline.map((row, i) =>
                  row.task ? (
                    <div key={row.task.id} className="flex gap-3 items-start">
                      <div className="w-[92px] shrink-0 text-[11.5px] pt-3" style={{ color: row.od ? 'var(--danger-ink)' : 'var(--muted)', fontWeight: row.od ? 700 : 500 }}>
                        {row.due}{row.od ? ' ⚠' : ''}
                      </div>
                      <div className="flex-1 min-w-0">
                        <TaskCard t={row.task} />
                      </div>
                    </div>
                  ) : (
                    <div key={'d' + i} className="flex gap-3 mt-4 mb-1">
                      <div className="w-[92px] shrink-0 text-[11.5px]" style={{ color: row.od ? 'var(--danger-ink)' : 'var(--text)', fontWeight: 700 }}>
                        {row.due}{row.od ? ' ⚠' : ''}
                      </div>
                    </div>
                  )
                )}
              </div>
            )}
          </div>
          {/* 右栏：当前焦点 + 最近动态（已完成复查视图不渲染 —— 那是在翻档案，不是在看现场） */}
          {timeFilter !== 'done' && boardRail}
        </div>
      )}

      {/* 完成备注（必填）模态 —— 原型 doneMask，本体见 components/DoneNoteModal */}
      {doneTarget && (
        <DoneNoteModal
          task={doneTarget}
          onClose={() => setDoneTarget(null)}
          onCompleted={(updated, note) => {
            setTasks((prev) => prev.map((x) => (x.id === updated.id ? updated : x)))
            setDoneTarget(null)
            refreshAll()
            // T-54：完成回执要带上复核口径 —— 用户刚填了凭据，得能当场看出它落没落 / 是否同源，
            // 而不是事后自己去卡面徽标里找（reviewLabel 与卡面同一判据）。
            showToast(`已标记完成（备注必填 ✓）：${note.slice(0, 18)} · ${reviewLabel(updated)}`)
          }}
        />
      )}

      {toastMsg && (
        <div
          className="fixed top-5 left-1/2 -translate-x-1/2 z-50 px-5 py-2.5 rounded-2xl text-white text-sm font-medium shadow-lg"
          style={{ background: toastMsg.warn ? 'var(--warn-ink)' : 'var(--ok-ink)', color: 'var(--action-text)' }}
        >
          {toastMsg.text}
        </div>
      )}
    </V4Shell>
  )
}
