/**
 * 「今日」口径的**单一来源**。
 *
 * 开放状态与日期键集中在此，供各页面复用，避免重复定义。
 * 页面名称与计数来源由 `pagemeta.ts`、状态统计和调用方共同接入。
 * 统计口径应复用同一份状态定义，避免侧栏与页面各算一套。
 * 日期辅助仍保留，用于时间戳展示及按日期定位记录。
 * 页面分段与徽标计数采用状态语义，
 * 不以截止日期替代进行中任务的统计。
 */
import { parseUtc } from './date'
import type { Task } from './api'

/** 与 backend/app/constants.py 对齐的受控副本 */
const OPEN_STATUSES = new Set(['inbox', 'planned', 'doing'])
export const isOpenTask = (t: Task) => OPEN_STATUSES.has(t.status)

const pad = (n: number) => String(n).padStart(2, '0')
export const dayKey = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`

/** 分组规则（原文来自 TodayPage，未改一行判定）：截止早于今天 0 点=逾期；截止=今天 或 doing=今天；其余=稍后 */
/**
 * 侧栏「今日」徽标 = 今天要做（今天 + 已逾期）。
 * 与今日页「今天要做」统计卡同一个数：逾期也是今天要处理的，分开显示在菜单里没有意义。
 */

/* E36/task-73：`todayCount` / `groupTodayTasks` / `TodayGroups` 已退役。
   它们使用的是「今天到期 / 已逾期」计数口径；页面分段已改按任务状态。
   今日页四格与分段对应状态，徽标使用 doing 统计，避免混用时间与状态。
   退役的是计数口径：`parseUtc`（services/date.ts）与页面中的 `formatStamp`
   仍用于记录和找回时间信息，不随计数规则一起移除。
   本文件保留 `isOpenTask` / `dayKey` / `OPEN_STATUSES` 供其它页面使用。 */
