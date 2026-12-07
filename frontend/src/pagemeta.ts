/**
 * v4 页面注册表 —— 单一事实源。
 *
 * 为什么：路由（App.tsx）/ 侧栏导航（V4Shell）/ 面包屑（V4Shell）
 * 曾经各自硬编码 path，加一页要改四处且容易漏（Future Planner 策划栏 2026-09-10 审计发现
 * 旧硬编码路由串未覆盖 /compose /specs，将来删旧功能会断链）。
 *
 * 现在：所有页面登记在此，各处只做筛选/映射，新增页面只改本文件一处。
 */

import { FILES_SUBTITLE } from './constants/readOnly'

export interface PageMeta {
  /** 路由路径（含动态段写法） */
  path: string
  /** 面包屑主标题 */
  title: string
  /** 面包屑副标题 */
  subtitle?: string
  /** 分组：main=主流程 / tools=工具 / more=组合 Combos + 设置 + 详情页 */
  group: 'main' | 'tools' | 'more'
  /** 是否出现在侧栏导航 */
  inNav?: boolean
  /** 运行时从哪个接口取计数徽标（不填则无徽标） */
  countKey?: 'today' | 'tasks' | 'projects' | 'insights' | 'inbox'
}

export const PAGES: PageMeta[] = [
  // —— 主流程（原型侧栏第一组）——
  /* E36/task-73：展示名为「开工台」，徽标数字对应 `status=doing` 的 total。
     数字表达此刻进行中的任务数，名称需与状态口径一致。
     「开工台」描述开工与领卡入口，不承诺只包含某个自然日的任务：
       · 与徽标「进行中 N」的语义相容；
       · 与全量看板/时间轴所在的「任务板」区分；
       · 避免与任务板的「在办」筛选重名，防止同词指向不同范围；
       · 避免把页面名称理解成整个软件的工作区。
     `path: '/'` 与默认落地页保持原有契约。 */
  { path: '/', title: '开工台', subtitle: '按状态看任务流：待分拣 → 已受理 → 进行中 → 今天完成（时间戳保留，用于找回记录）', group: 'main', inNav: true, countKey: 'today' },
  { path: '/tasks', title: '任务板', subtitle: '所有任务 · 看板/时间轴切换', group: 'main', inNav: true, countKey: 'tasks' },
  { path: '/projects', title: '项目', subtitle: '状态 · 完成度 · 稳定运行时间 · 开放任务 · 重叠预警', group: 'main', inNav: true, countKey: 'projects' },
  { path: '/insights', title: '自优化建议', subtitle: '每条都带依据引用与风险 · 只建议，不自动执行', group: 'main', inNav: true, countKey: 'insights' },
  // —— 工具组（原型侧栏第二组）——
  { path: '/inbox', title: '漂流瓶 Inbox', subtitle: '写纸条 → embedding → Combo → App Spec', group: 'tools', inNav: true, countKey: 'inbox' },
  { path: '/lineage', title: '谱系 / 决策树', subtitle: '横向无限画布：时间从左往右，分支上下展开', group: 'tools', inNav: true },
  { path: '/cli', title: 'CLI / Agent 接入', subtitle: '定案走 CLI，不采用 MCP（省掉常驻进程与协议维护）', group: 'tools', inNav: true },
  { path: '/orch', title: '编排 / 后台整理', subtitle: '软件只做软件的事 —— 规则层内置，语义层交给外部 agent', group: 'tools', inNav: true },
  { path: '/files', title: '文件巡检', subtitle: FILES_SUBTITLE, group: 'tools', inNav: true },
  // 批次 1（2026-11-14）：派生视图 —— LLM 归并结果的只读读取口；claim 是索引，详情逐字回源
  { path: '/requirements-derived', title: '需求台账 · 派生', subtitle: '有效需求归并 · 冲突/含糊/噪声需复核 · 详情只读回源', group: 'tools', inNav: true },
  { path: '/flow', title: '端到端流程', subtitle: '灰色=原有功能保留　玫红=新增　黄色=原功能扩展', group: 'tools', inNav: true },
  // —— 组合 Combos + 设置（原型侧栏第三组）——
  { path: '/combos', title: '组合 Combos', subtitle: 'Note 融合生成 · 评分', group: 'more', inNav: true },
  // App Spec 独立侧栏页：列表提供方案入口，详情展示完整原文。
  { path: '/specs', title: 'App Spec', subtitle: '推荐方案库 · 点卡片看完整原文', group: 'more', inNav: true },
  { path: '/settings', title: '设置', group: 'more', inNav: true },
  // —— 原有功能详情页（不进侧栏，由 Inbox / Combos 等页内入口进入）——
  {
    path: '/wall', title: '漂流瓶墙', subtitle: '纸条列表 / 编辑 / 删除 · 按项目回看问题', group: 'more',
  },
  {
    path: '/recommend', title: 'App Spec 生成', subtitle: '组合融合方案 · 两阶段生成 / Regenerate', group: 'more',
  },
  // /specs 已升独立侧栏页（上方 inNav: true），详情页 /specs/:id 由动态路由匹配命中
  {
    path: '/specs/:id', title: 'App Spec', subtitle: '方案详情', group: 'more',
  },
]

/** 侧栏导航分组（按原型 383-394 行顺序） */
export const NAV_GROUPS = [
  { key: 'main' as const, items: PAGES.filter((p) => p.inNav && p.group === 'main') },
  { key: 'tools' as const, items: PAGES.filter((p) => p.inNav && p.group === 'tools') },
  { key: 'more' as const, items: PAGES.filter((p) => p.inNav && p.group === 'more') },
]

/** 面包屑查找表（精确键 + 前缀回退兼容动态路由） */
export const CRUMB_MAP: Record<string, { t: string; s?: string }> = Object.fromEntries(
  PAGES.map((p) => [p.path, { t: p.title, s: p.subtitle }]),
)
