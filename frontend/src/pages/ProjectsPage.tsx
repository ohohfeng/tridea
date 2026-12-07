import { useEffect, useRef, useState } from 'react'
import { Plus, RefreshCw, Loader2, AlertTriangle, Link2, Pencil, X } from 'lucide-react'
import { V4Shell } from '../components/V4Shell'
import { ReqLedgerWindow } from '../components/ReqLedgerWindow'
import { projColorOf } from '../services/projectColor'
import { listRequirements } from '../services/requirementApi'
import { createProject, getInsights, getProjects, updateProject, type Insight, type Project, type ProjectStatus } from '../services/api'

// 受控副本：单一来源在 backend/app/constants.py
const PROJECT_STATUSES: ProjectStatus[] = ['active', 'developing', 'stable', 'idle', 'blocked', 'archived']

/** 原型 .st 状态胶囊：developing 黄 / stable 薄荷 / active 蓝 / blocked 红 / idle 灰 */
const ST_PILL: Record<ProjectStatus, { bg: string; color: string; label: string }> = {
  active: { bg: 'var(--sky)', color: '#16364B', label: '活跃' },
  developing: { bg: 'var(--lemon)', color: '#5C480B', label: '开发中' },
  stable: { bg: 'var(--mint)', color: '#2F6B52', label: '稳定运行' },
  blocked: { bg: 'rgba(232,144,124,.16)', color: 'var(--danger)', label: '阻塞' },
  idle: { bg: 'var(--surface2)', color: 'var(--muted)', label: '闲置' },
  archived: { bg: 'var(--surface2)', color: 'var(--muted)', label: '归档' },
}

/** 上游版本串的**短形态**：避免长版本串撑破控件行并触发换行。
 *
 *  最长见的是兜底形态 `commit:<12位sha>`（无 release/tag 时）—— 19 字符，
 *  比正常 tag（`v0.2.8` 6 字符）长 3 倍。截到前 7 位既保留"能不能一眼辨版本"的能力，
 *  又不再撑破布局；**完整值仍在按钮 title 里**（title 用的是 upstream_url + 版本，见调用处）。
 *
 *  ⚠️ 只截 `commit:` 这一种形态：其它形态（tag/语义化版本）已经足够短，
 *     保留 tag/语义化版本原值，便于将显示结果与上游版本直接核对。 */
function shortVersion(v: string): string {
  const m = /^commit:([0-9a-fA-F]{7,})$/.exec(v)
  return m ? `commit:${m[1].slice(0, 7)}` : v
}

function errMsg(e: any): string {
  const d = e?.response?.data?.detail
  if (typeof d === 'string') return d
  if (Array.isArray(d) && d.length) return d[0]?.msg || '请求失败'
  return e?.message || '网络异常，请稍后重试'
}

/** 状态筛选。
 *  「全部」若包含 archived，归档后的项目仍会占据日常视图，
 *  因而默认视图排除 archived，让归档状态与展示行为保持一致。
 *  筛选行保留「归档 N」入口，归档项目仍可查看和恢复，
 *  只改变默认展示范围，不隐藏或删除项目数据。 */
type Filter = 'all' | 'developing' | 'stable' | 'blocked' | 'idle' | 'archived'

export function ProjectsPage() {
  const [projects, setProjects] = useState<Project[]>([])
  const [allProjects, setAllProjects] = useState<Project[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [filter, setFilter] = useState<Filter>('all')

  const [showForm, setShowForm] = useState(false)
  const [name, setName] = useState('')
  const [repoPath, setRepoPath] = useState('')
  const [newStatus, setNewStatus] = useState<ProjectStatus>('active')
  const [creating, setCreating] = useState(false)

  // 上游链接弹窗：长 URL 会挤占卡片空间，因此用「已配置」标签替代内联 input；
  // 点击标签后在弹窗中编辑，留空仍由 AI 搜索自动回填。
  const [urlTarget, setUrlTarget] = useState<Project | null>(null)
  const [urlValue, setUrlValue] = useState('')
  const [urlSaving, setUrlSaving] = useState(false)
  const [busyId, setBusyId] = useState<string | null>(null)
  // 「与 X 方向重叠」徽标的数据来源：kind=overlap 的建议。
  // 原型的 p.overlap 是假数据、我们库里也没有重叠字段 —— 重叠本就是「建议」的语义，
  // 从建议派生最诚实，且徽标点击要跳的正是那条建议。
  const [overlapInsights, setOverlapInsights] = useState<Insight[]>([])

  // 卡 6dfd4602：真源台账入口。reqCounts[p.id] = 台账条目总数（GET requirements 的 total，
  // 全状态口径）；**undefined = 还没取到**（徽标先不渲染，避免闪）；**null = 取不到**
  // （接口失败 ⇒ 徽标不渲染，绝不把失败渲染成错误或假 0 ——「取不到 ≠ 没有」）。
  const [reqCounts, setReqCounts] = useState<Record<string, number | null>>({})
  const [reqLedgerTarget, setReqLedgerTarget] = useState<Project | null>(null)
  const reqCountSeq = useRef(0)

  const loadProjects = async () => {
    setLoading(true)
    setError(null)
    try {
      const res = await getProjects({ size: 100 })
      setAllProjects(res.items)
      // 「全部」= 除归档外的一切（归档 = 已废弃，不该占日常视图）。
      // 要看归档请点「归档」筛选 —— 数据仍在，只是不主动展示。
      setProjects(
        res.items.filter((p) =>
          filter === 'all' ? p.status !== 'archived' : p.status === filter
        )
      )
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    loadProjects()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filter])

  useEffect(() => {
    getInsights({ size: 200 })
      .then((r) => setOverlapInsights(r.items.filter((i) => i.kind === 'overlap' && i.state !== 'dismissed')))
      .catch(() => {})
  }, [])

  // 卡 6dfd4602：真源徽标计数。每项目一发 GET（limit=1 只为读 total，条目本体由窗口按需拉）。
  // 失败的项目记 null（徽标隐藏），成功记 total（0 也记 —— 0 是「确知没有」，由「真源 —」占位）。
  // seq 守卫：allProjects 重载后，旧一轮的晚到响应不得覆盖新一轮。
  useEffect(() => {
    const seq = ++reqCountSeq.current
    allProjects.forEach(async (p) => {
      try {
        const r = await listRequirements(p.id, { limit: 1 })
        if (seq === reqCountSeq.current) setReqCounts((prev) => ({ ...prev, [p.id]: r.total }))
      } catch {
        if (seq === reqCountSeq.current) setReqCounts((prev) => ({ ...prev, [p.id]: null }))
      }
    })
  }, [allProjects])

  const handleCreate = async () => {
    if (!name.trim() || creating) return
    setCreating(true)
    setError(null)
    try {
      await createProject({
        name: name.trim(),
        repo_path: repoPath.trim() || undefined,
        status: newStatus,
      })
      setName('')
      setRepoPath('')
      setNewStatus('active')
      setShowForm(false)
      await loadProjects()
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setCreating(false)
    }
  }

  const patch = async (p: Project, body: Parameters<typeof updateProject>[1]) => {
    setBusyId(p.id)
    try {
      const updated = await updateProject(p.id, body)
      setAllProjects((prev) => prev.map((x) => (x.id === p.id ? updated : x)))
      setProjects((prev) => prev.map((x) => (x.id === p.id ? updated : x)))
    } catch (e: any) {
      setError(errMsg(e))
    } finally {
      setBusyId(null)
    }
  }

  // 计数与上面的筛选**同口径**（all 排除 archived），否则会出现"显示 19、卡片 18"的错觉。
  const cnt = (k: Filter) =>
    k === 'all'
      ? allProjects.filter((p) => p.status !== 'archived').length
      : allProjects.filter((p) => p.status === k).length
  const chipStyleFor = (k: Filter) =>
    filter === k ? { background: 'var(--accent-soft)', color: 'var(--accent-ink)', borderColor: 'var(--accent)' } : undefined

  /** 完成度圆环（原型 .ring：44px SVG，rotate -90，中心百分比） */
  // T-33b：完成度环改自动推导（task_done/task_total），无任务显示「—」。
  // 手动滑块缺少客观度量，改用任务统计计算完成度；无任务时保留「—」占位。
  const Ring = ({ completion, color }: { completion: number | null; color: string }) => {
    const C = 2 * Math.PI * 18
    const v = completion == null ? 0 : Math.min(1, Math.max(0, completion))
    const off = C * (1 - v)
    return (
      <div className="relative w-11 h-11 shrink-0">
        <svg width="44" height="44" className="-rotate-90">
          <circle cx="22" cy="22" r="18" fill="none" stroke="var(--border)" strokeWidth="4" />
          <circle
            cx="22" cy="22" r="18" fill="none"
            stroke={color} strokeWidth="4" strokeLinecap="round"
            strokeDasharray={C} strokeDashoffset={off}
            style={{ transition: 'stroke-dashoffset 1s ease' }}
          />
        </svg>
        <span className="absolute inset-0 grid place-items-center text-[11.5px] font-bold" style={{ color: 'var(--text)' }}>
          {completion == null ? '—' : `${Math.round(v * 100)}%`}
        </span>
      </div>
    )
  }

  return (
    <V4Shell>
      {/* 状态过滤 chip 行（原型 projects 视图） */}
      <div className="flex flex-wrap items-center gap-2 mt-[14px] mb-[18px]">
        {(['all', 'developing', 'stable', 'blocked', 'idle', 'archived'] as Filter[]).map((k) => (
          <button
            key={k}
            className="chip soft"
            style={{ cursor: 'pointer', ...chipStyleFor(k) }}
            onClick={() => setFilter(k)}
          >
            {{ all: '全部', developing: '开发中', stable: '稳定', blocked: '阻塞', idle: '闲置', archived: '归档' }[k]} {cnt(k)}
          </button>
        ))}
        <div className="flex-1" />
        <button className="btn" onClick={loadProjects}>
          <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} /> 刷新
        </button>
        <button className="btn primary" onClick={() => setShowForm((v) => !v)}>
          <Plus className="w-3.5 h-3.5" /> 新建项目
        </button>
      </div>

      {error && (
        <div className="mb-4 px-4 py-2.5 rounded-[10px] text-[12.5px]" style={{ background: 'var(--danger-soft)', color: 'var(--danger)' }}>
          {error}
        </div>
      )}

      {/* 新建表单（保留功能，原型语言） */}
      {showForm && (
        <div className="card mb-5">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className="block text-[11px] mb-1" style={{ color: 'var(--muted)' }}>项目名 *</label>
              <input
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="例如 纸舟图书馆 Demo（虚构项目）"
                className="w-full px-3 py-2 text-sm rounded-[10px] border focus:outline-none"
                style={{ borderColor: 'var(--border2)', background: 'var(--surface)', color: 'var(--text)' }}
              />
            </div>
            <div>
              <label className="block text-[11px] mb-1" style={{ color: 'var(--muted)' }}>repo 路径（可选）</label>
              <input
                value={repoPath}
                onChange={(e) => setRepoPath(e.target.value)}
                placeholder="X:/Workspace/my-project"
                className="w-full px-3 py-2 text-sm rounded-[10px] border focus:outline-none font-mono"
                style={{ borderColor: 'var(--border2)', background: 'var(--surface)', color: 'var(--text)' }}
              />
            </div>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 items-center mt-4">
            <div>
              <label className="block text-[11px] mb-1" style={{ color: 'var(--muted)' }}>状态</label>
              <select
                value={newStatus}
                onChange={(e) => setNewStatus(e.target.value as ProjectStatus)}
                className="w-full px-2.5 py-2 text-sm rounded-[10px] border focus:outline-none"
                style={{ borderColor: 'var(--border2)', background: 'var(--surface)', color: 'var(--text)' }}
              >
                {PROJECT_STATUSES.map((s) => <option key={s} value={s}>{ST_PILL[s].label}</option>)}
              </select>
            </div>
            {/* 「初始完成度」滑杆已移除（T-33b）：完成度改由任务统计自动推导，
                新项目无任务时环显示「—」，不再让用户拍脑袋填初始值 */}
          </div>
          <div className="flex justify-end gap-2 mt-4">
            <button className="btn ghost" onClick={() => setShowForm(false)}>取消</button>
            <button className="btn primary" onClick={handleCreate} disabled={!name.trim() || creating} style={!name.trim() ? { opacity: 0.5 } : undefined}>
              {creating ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Plus className="w-3.5 h-3.5" />}
              创建
            </button>
          </div>
        </div>
      )}

      {loading ? (
        <div className="flex items-center justify-center py-16" style={{ color: 'var(--muted)' }}>
          <Loader2 className="w-5 h-5 animate-spin mr-2" /> 加载中…
        </div>
      ) : projects.length === 0 ? (
        <div className="empty">还没有项目 —— 点右上角「新建项目」开始登记</div>
      ) : (
        // 卡 262d1f26 瀑布流：CSS multi-columns（零依赖）。
        // grid auto-fill 行内等高拉伸会让内容少的卡片被同行撑出大片空白。
        // columns: '272px 3' = 期望列宽 272px、最多 3 列，浏览器按容器宽自动 1-3 列，
        // 断点与原 minmax(272px,1fr) 一致（2 列需 ≥558px、3 列需 ≥844px）。
        // 卡片按内容自然高度纵向堆叠，横向不再对齐；多列布局 row-gap 不生效，
        // 纵向间距由卡片 margin-bottom 补（与原 gap-3.5=14px 一致）。
        // 取舍：多列按「列」纵向填充，视觉顺序为纵向扫序，阅读时需沿列向下。
        <div style={{ columns: '272px 3', columnGap: 14 }}>
          {projects.map((p) => {
            const st = ST_PILL[p.status] ?? ST_PILL.idle
            const color = projColorOf(p.id)
            // 开放任务数（原型 proj-foot 的 p.open）：总数 - 已完成
            const openCount = Math.max(0, (p.task_total || 0) - (p.task_done || 0))
            // 重叠建议 → 徽标（数据派生，见上方 overlapInsights）
            const overlap = overlapInsights.find((i) => i.target_project_id === p.id)
            // 卡 6dfd4602：真源台账条目数（undefined=未取到/null=取不到 ⇒ 徽标不渲染）
            const rc = reqCounts[p.id]
            const overlapPeer = (overlap?.related_project_ids || [])
              .map((rid) => allProjects.find((x) => x.id === rid)?.name)
              .filter(Boolean)[0]
            return (
              // break-inside:avoid 禁止卡片被分栏截断（WebView2/Chromium 均支持标准属性）
              <div
                key={p.id}
                className="card"
                data-project={p.id}
                style={{ position: 'relative', breakInside: 'avoid', marginBottom: 14 }}
              >
                {/* 四段式卡片布局对齐原型 proj，统一信息与控件的落点 ——
                    head 环+名+状态徽标同行｜meta 路径+描述+chips 同行｜警示通栏｜foot 一行收拢全部控件。
                    按钮不再散落 4 处：状态/加锁/上游全部进 foot，左侧统计与跳转链接、右侧控件。 */}
                {/* f2671c42 v3：头部右端锚定——名短时右侧有落点（任务统计优先，无任务用稳定天数），
                    名/徽标/锚定三元素两端平衡，不再左重右空 */}
                <div className="flex items-center gap-[11px]">
                  <Ring completion={p.completion_derived ?? null} color={color} />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2 min-w-0">
                      <div className="text-[14.5px] font-semibold truncate" style={{ color: 'var(--text)' }}>{p.name}</div>
                      <span
                        className="text-[11px] font-semibold px-[9px] py-0.5 rounded-full inline-flex items-center shrink-0"
                        style={{ background: st.bg, color: st.color }}
                      >
                        {st.label}
                      </span>
                    </div>
                  </div>
                  {p.task_total > 0 ? (
                    <div className="shrink-0 text-right leading-tight" title={`${p.task_done}/${p.task_total} 任务完成`}>
                      <div className="text-[13px] font-semibold" style={{ color: 'var(--text)' }}>
                        {p.task_done}<span style={{ color: 'var(--muted)' }}>/{p.task_total}</span>
                      </div>
                      <div className="text-[9.5px]" style={{ color: 'var(--muted)' }}>任务完成</div>
                    </div>
                  ) : (
                    /* 稳定天数空值占位：不能用空白隐去缺失数据。
                       若写成 `p.stability_days_derived != null ? … : null`，空值会渲染 null，
                       用户无法区分「取不到」与「该项目没有这一项」。
                       显式显示「—」可让缺失状态与已知数值保持可辨识。

                       空值占位与任务统计采用同一口径：
                       参照 TodayPage 与 TasksPage 的统计展示约定：
                       「`value === null` = **取不到** ⇒ 显示「—」，**不写 0**（0 会被读成"确知没有"）」。
                       这里同样保留占位符，以保持各页面的缺失值表达一致；
                       有值时仍显示服务端返回的稳定天数。

                       同时补 `data-*` 钩子（与 TodayPage 的 `stat()` 同款）——
                       让「空值显示了什么」变成**可机械断言**的，而不只是靠人看。 */
                    <div
                      className="shrink-0 text-right leading-tight"
                      data-stability-days
                      data-stability-state={p.stability_days_derived == null ? 'unavailable' : 'ok'}
                      title={p.stability_days_derived == null ? '距上次事故的天数：取不到（不是 0，是没这一项数据）' : '距上次事故的天数'}
                    >
                      <div className="text-[13px] font-semibold" style={{ color: p.stability_days_derived == null ? 'var(--muted)' : 'var(--text)' }}>
                        {p.stability_days_derived == null ? '—' : p.stability_days_derived}
                      </div>
                      <div className="text-[9.5px]" style={{ color: 'var(--muted)' }}>稳定天数</div>
                    </div>
                  )}
                </div>

                {/* v3 meta：repo_path 保持通栏首行；direction 加项目色竖条引导（左侧层次锚） */}
                {p.repo_path && (
                  <div className="text-[11.8px] mt-[8px] truncate" style={{ color: 'var(--muted)' }} title={p.repo_path}>
                    {p.repo_path}
                  </div>
                )}
                {p.direction && (
                  <div
                    className="mt-[7px] pl-[9px] text-[11.8px] leading-[1.5]"
                    style={{ color: 'var(--muted)', borderLeft: `2.5px solid ${color}`, paddingLeft: 9 }}
                  >
                    {p.direction}
                  </div>
                )}
                {/* v3 chips 两端分布：来源标签左、技术栈右——横向空间用起来，重心不再偏左 */}
                {(p.tags?.length > 0 || p.tech_stack?.length > 0) && (
                  <div className="flex flex-wrap items-center gap-1.5 mt-[9px] justify-between">
                    <div className="flex flex-wrap gap-1.5">
                      {p.tags?.length > 0 ? p.tags.map((t) => (
                        <span
                          key={t}
                          className="text-[10.5px] px-[7px] py-0.5 rounded-md font-medium"
                          style={t === '自有' ? { background: 'var(--mint)', color: '#2F6B52' } : { background: 'var(--taro)', color: '#6B4A7A' }}
                        >
                          {t}
                        </span>
                      )) : <span />}
                    </div>
                    {p.tech_stack?.length > 0 && (
                      <div className="flex flex-wrap gap-1.5 justify-end">
                        {p.tech_stack.map((s) => (
                          <span key={s} className="text-[10.5px] px-[7px] py-0.5 rounded-md" style={{ background: 'var(--surface2)', border: '1px solid var(--border)', color: 'var(--muted)' }}>
                            {s}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                )}

                {/* 警示区（通栏，只放需要被看见的事） */}
                {overlap && (
                  <button
                    onClick={() => { window.location.hash = `#/insights?flash=${overlap.id}` }}
                    className="mt-[9px] w-full text-left text-[11.5px] px-2.5 py-1.5 rounded-[10px] inline-flex items-center gap-1.5"
                    style={{ background: 'var(--lemon)', border: '1px solid var(--warn)', color: '#7A6520', cursor: 'pointer' }}
                    title="方向可能重叠 —— 点击查看建议（该建议会闪一下）"
                  >
                    <AlertTriangle className="w-3 h-3 shrink-0" />
                    <span>与 <b>{overlapPeer || '另一个项目'}</b> 方向重叠 · 点击查看建议</span>
                  </button>
                )}
                {p.pain_points && (
                  <div
                    className="mt-[9px] px-2.5 py-2 rounded-[10px] text-[11.5px] leading-[1.6]"
                    style={{ background: 'var(--lemon)', color: '#7A6520' }}
                  >
                    痛点：{p.pain_points}
                  </div>
                )}

                {/* foot：一行收拢全部控件（原型 proj-foot 语言）——
                    左：稳定天数 · 开放任务 · 查看待办 · 谱系；右：状态 / 加锁 / 上游。
                    按钮不再东一个西一个。 */}
                <div
                  className="flex items-center gap-2 flex-wrap mt-[11px] pt-[11px] text-[11.5px]"
                  style={{ borderTop: '1px solid var(--border)', color: 'var(--muted)' }}
                  onClick={(e) => e.stopPropagation()}
                >
                  {/* 稳定天数已在头部右端锚定的卡（无任务统计）不重复显示 */}
                  {/* foot 稳定天数也需要显式表达缺失状态。
                      若只写 `task_total > 0 && stability != null && (…)` 而没有 else，
                      「有任务但无事故数据」的项目会在这里失去字段占位。
                      task_total > 0 只决定此字段的展示位置，
                      不代表 stability_days_derived 一定有值。

                      修法：**补上 null 分支**，与头部同一个口径（null ⇒ 「—」）。
                      文案用「稳定天数 —」而不是「稳定 — 天」—— 后者读起来像"稳定了若干天"的残句；
                      前者是"这个字段取不到"的直白说法，与本仓「取不到 ≠ 没有」的口径一致。
                      同样带 data-* 钩子 ⇒ 可机械断言。 */}
                  {p.task_total > 0 && (
                    <span
                      className="shrink-0"
                      data-stability-days-foot
                      data-stability-state={p.stability_days_derived == null ? 'unavailable' : 'ok'}
                      title={p.stability_days_derived == null
                        ? '距上次事故的天数：取不到（不是 0，是没这一项数据）'
                        : '距上次事故的天数'}
                    >
                      {p.stability_days_derived == null
                        ? '稳定天数 —'
                        : `稳定 ${p.stability_days_derived} 天`}
                    </span>
                  )}
                  <span className="shrink-0" title="尚未完成的任务数">{openCount} 个开放任务</span>
                  <a
                    href={`#/tasks?project=${p.id}&flash=1`}
                    className="hover:underline shrink-0"
                    style={{ color: 'var(--accent-ink)' }}
                    title="到任务板定位该项目的任务（卡片会闪一下）"
                  >
                    查看待办 →
                  </a>
                  <a
                    href={`#/lineage?project=${p.id}`}
                    className="hover:underline shrink-0"
                    style={{ color: 'var(--accent-ink)' }}
                    title="查看该项目的决策谱系"
                  >
                    谱系
                  </a>
                  {/* 卡 6dfd4602：真源台账入口徽标 —— 计数 = GET requirements 的 total（全状态）。
                      三态：有条目「真源 N」（可点开窗口）/ 0 条「真源 —」（仍可点开，窗口空态会说明
                      如何追加）/ 取不到（undefined|null）**不渲染徽标** —— 绝不把接口失败画成错误或假 0。
                      此入口使台账可直接从项目卡打开。 */}
                  {rc != null && (
                    <button
                      data-req-badge={p.id}
                      data-req-badge-state={rc === 0 ? 'empty' : 'ok'}
                      onClick={() => setReqLedgerTarget(p)}
                      className="shrink-0 text-[10.5px] px-[8px] py-[2px] rounded-md font-medium cursor-pointer hover:opacity-80"
                      style={
                        rc === 0
                          ? { background: 'var(--surface2)', border: '1px solid var(--border)', color: 'var(--muted)' }
                          : { background: 'var(--accent-soft)', color: 'var(--accent-ink)' }
                      }
                      title={rc === 0
                        ? '需求真源台账：还没有条目 —— 点击查看（空态里说明如何追加）'
                        : `需求真源台账：${rc} 条原话记录 —— 点击查看`}
                    >
                      真源 {rc === 0 ? '—' : rc}
                    </button>
                  )}
                  <div className="ml-auto flex items-center gap-1.5 flex-wrap">
                    <select
                      value={p.status}
                      onChange={(e) => patch(p, { status: e.target.value as ProjectStatus })}
                      disabled={busyId === p.id}
                      className="text-[11px] px-2 py-1 rounded-lg border focus:outline-none"
                      style={{ borderColor: 'var(--border2)', background: 'var(--surface)', color: 'var(--text)' }}
                    >
                      {PROJECT_STATUSES.map((s) => <option key={s} value={s}>{ST_PILL[s].label}</option>)}
                    </select>
                    <button
                      onClick={() => patch(p, { is_locked: !p.is_locked })}
                      disabled={busyId === p.id}
                      className="text-[10.5px] px-[9px] py-[3px] rounded-md font-medium transition-opacity hover:opacity-80 disabled:opacity-50"
                      style={
                        p.is_locked
                          ? { background: 'var(--warn)', color: '#7A4A20' }
                          : { background: 'var(--surface2)', border: '1px solid var(--border)', color: 'var(--muted)' }
                      }
                      title={p.is_locked ? '已加锁：不接受任何建议，也不检查上游更新。点击解锁' : '点击加锁：停止一切建议与上游检查'}
                    >
                      {p.is_locked ? '已加锁' : '加锁'}
                    </button>
                    {!p.is_locked && (
                      p.upstream_url ? (
                        <button
                          onClick={() => { setUrlTarget(p); setUrlValue(p.upstream_url ?? '') }}
                          className="tag"
                          style={{ cursor: 'pointer', gap: 4 }}
                          title={`${p.upstream_url}\n点击修改或清除`}
                        >
                          <Link2 className="w-3 h-3" />
                          上游已配置
                          {/* 「上游已配置」标签需要限制长版本串，避免控件行换行。
                              `commit:<12位sha>` 是无 release/tag 时的兜底形态，
                              长 19 字符（对照 `v0.2.8` 仅 6 字符），容易超出行内可用宽度。
                              换行会增加卡片高度，因此这里与链接标签共用紧凑展示方式。
                              URL 在弹窗中编辑，版本串在标签中使用短形态。
                              sha 只显示前 7 位，完整值仍在 title 里可看；
                              并给标签加 max-width + truncate 兜底 —— 将来上游给出更长的形态
                              （如 `commit:<40位>` 或超长 tag）也不会再撑破布局。 */}
                          {p.upstream_latest_version && (
                            <span className="truncate" style={{ maxWidth: 108 }}>
                              {` · ${shortVersion(p.upstream_latest_version)}`}
                            </span>
                          )}
                        </button>
                      ) : (
                        <button
                          onClick={() => { setUrlTarget(p); setUrlValue('') }}
                          className="tag"
                          style={{ cursor: 'pointer', gap: 4, borderStyle: 'dashed', color: 'var(--accent-ink)' }}
                          title="填写上游仓库地址后每 6 小时自动检查新版本；留空则由 AI 搜索自动回填"
                        >
                          <Plus className="w-3 h-3" />
                          上游链接
                        </button>
                      )
                    )}
                  </div>
                </div>
              </div>
            )
          })}
        </div>
      )}

      {/* 真源台账窗口（卡 6dfd4602）：点项目卡「真源 N」徽标打开；Esc/遮罩/关闭钮均可关。
          组件本体见 components/ReqLedgerWindow.tsx（二批 c7324d5e，DOM 断言 30/30）。 */}
      {reqLedgerTarget && (
        <ReqLedgerWindow
          projectId={reqLedgerTarget.id}
          projectName={reqLedgerTarget.name}
          onClose={() => setReqLedgerTarget(null)}
        />
      )}

      {/* 上游链接编辑弹窗 */}
      {urlTarget && (
        <div className="fixed inset-0 z-50 flex items-center justify-center" style={{ background: 'rgba(58,53,64,.45)' }} onClick={() => setUrlTarget(null)}>
          <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', boxShadow: 'var(--shadow-lg)' }} className="p-6 max-w-md w-full mx-4" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between mb-1">
              <h3 className="text-base font-medium" style={{ color: 'var(--text)' }}>上游仓库链接 · {urlTarget.name}</h3>
              <button onClick={() => setUrlTarget(null)} className="p-1 t-muted" title="关闭"><X className="w-4 h-4" /></button>
            </div>
            <p className="text-xs mb-4" style={{ color: 'var(--muted)' }}>
              填写后每 6 小时自动检查上游新版本；留空保存 = 清除（AI 搜索可自动回填）。
            </p>
            <input
              type="url"
              value={urlValue}
              onChange={(e) => setUrlValue(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') (e.target as HTMLInputElement).blur()
              }}
              placeholder="https://github.com/owner/repo"
              autoFocus
              className="w-full px-3 py-2 text-sm rounded-[10px] border focus:outline-none mb-4"
              style={{ borderColor: 'var(--border2)', background: 'var(--surface)', color: 'var(--text)' }}
            />
            <div className="flex justify-end gap-3">
              <button onClick={() => setUrlTarget(null)} className="btn">取消</button>
              <button
                onClick={async () => {
                  const v = urlValue.trim()
                  setUrlSaving(true)
                  try {
                    await patch(urlTarget, { upstream_url: v || null })
                    setUrlTarget(null)
                  } finally {
                    setUrlSaving(false)
                  }
                }}
                disabled={urlSaving}
                className="btn primary"
                style={urlSaving ? { opacity: 0.5 } : undefined}
              >
                {urlSaving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Pencil className="w-3.5 h-3.5" />}
                保存
              </button>
            </div>
          </div>
        </div>
      )}
    </V4Shell>
  )
}
