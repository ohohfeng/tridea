import { useState, useEffect, useRef } from 'react'
import { Sparkles, Loader2, FileText, ExternalLink, RefreshCw, Brain, BookOpen, Palette, FileCode, XCircle } from 'lucide-react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { cancelJob, getJob, recommendApp, retryJob, getSpecs, getCombos, getCombo, getProjects, type AppSpecListItem, type Combo, type Job, type Project } from '../services/api'
import { V4Shell } from '../components/V4Shell'
import { parseUtc, fmtLocal } from '../services/date'

const ANALYSIS_JOB_KEY = 'tridea_active_spec_job'

const STAGE_LABELS: Record<string, string> = {
  queued: '等待执行',
  starting: '正在启动',
  selecting_combos: '选择创意组合',
  generating_initial_draft: '生成初稿',
  verifying_round_1: '验证第 1 轮',
  verifying_round_2: '验证第 2 轮',
  verifying_round_3: '验证第 3 轮',
  refining_round_1: '优化第 1 轮',
  refining_round_2: '优化第 2 轮',
  refining_round_3: '优化第 3 轮',
  open_fusion: '开放融合',
  finalizing_spec: '整理方案',
  saving_spec: '保存方案',
  retry_wait: '等待自动重试',
  cancelling: '正在取消',
}

const ROLE_OPTIONS = [
  { id: 'auto', label: '智能检测', desc: '根据你的描述自动选择最合适的角色', icon: Sparkles },
  { id: 'architect', label: 'AI 架构师', desc: '生成完整的软件方案说明书', icon: Brain },
  { id: 'skill-creator', label: 'Skill 创作者', desc: '生成 AtomCode SKILL.md 工作流', icon: FileCode },
  { id: 'creative', label: '创意策划', desc: '生成创意概念、艺术方案、世界观', icon: Palette },
  { id: 'tech-writer', label: '技术文档作者', desc: '生成教程、文档、最佳实践指南', icon: BookOpen },
] as const

const ROLE_EVAL_MESSAGES: Record<string, string> = {
  auto: 'AI 会根据你的描述自动选择最合适的角色和评估标准',
  architect: 'AI 会评估技术可行性，确保方案 ≥50% 可落地；得分 <80% 标记为草稿',
  'skill-creator': 'AI 会评估 Skill 设计质量，确保工作流 ≥40% 可执行',
  creative: 'AI 会评估创意新颖性，低可行性不阻止生成（创意本身有价值）',
  'tech-writer': 'AI 会评估文档准确性，确保技术细节 ≥50% 可验证',
}

export function RecommendPage() {
  const [prompt, setPrompt] = useState('')
  const [generating, setGenerating] = useState(false)
  const [specs, setSpecs] = useState<AppSpecListItem[]>([])
  const [error, setError] = useState<string | null>(null)
  const [comboStats, setComboStats] = useState<Record<string, number>>({})
  const [totalCombos, setTotalCombos] = useState(0)
  const [roundsUsed, setRoundsUsed] = useState(0)
  const [selectedRole, setSelectedRole] = useState('auto')
  const [projects, setProjects] = useState<Project[]>([])
  const [selectedProjectId, setSelectedProjectId] = useState('')
  const [activeJob, setActiveJob] = useState<Job | null>(null)
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const fromComboId = searchParams.get('from_combo') || ''
  const [sourceCombo, setSourceCombo] = useState<Combo | null>(null)
  const pollRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const pollGenerationRef = useRef(0)

  const loadSpecs = async () => {
    try {
      const res = await getSpecs(1, 50)
      setSpecs(res.items)
      return res.items
    } catch (e) {
      console.error(e)
      return []
    }
  }

  const loadComboStats = async () => {
    try {
      const res = await getCombos(1, 1)
      const total = res.total
      const stats: Record<string, number> = res.category_counts || {}
      setComboStats(stats)
      setTotalCombos(total)
    } catch (e) {
      console.error(e)
    }
  }

  const loadProjects = async () => {
    try {
      const res = await getProjects({ page: 1, size: 200 })
      setProjects(res.items)
    } catch (e) {
      console.error(e)
    }
  }

  const clearPoll = () => {
    pollGenerationRef.current += 1
    if (pollRef.current) window.clearTimeout(pollRef.current)
    pollRef.current = null
  }

  const watchJob = (jobId: string) => {
    clearPoll()
    const pollGeneration = pollGenerationRef.current
    setGenerating(true)
    const poll = async () => {
      try {
        const job = await getJob(jobId)
        if (pollGeneration !== pollGenerationRef.current) return
        setActiveJob(job)
        if (job.status === 'succeeded' && job.result_id) {
          localStorage.removeItem(ANALYSIS_JOB_KEY)
          setGenerating(false)
          setRoundsUsed(job.result.rounds_used || 0)
          clearPoll()
          navigate(`/specs/${job.result_id}`)
          return
        }
        if (job.status === 'failed' || job.status === 'cancelled') {
          setGenerating(false)
          setError(job.status === 'cancelled' ? '生成任务已取消' : (job.error_message || '生成失败，请重试'))
          clearPoll()
          return
        }
      } catch (e) {
        console.error(e)
      }
      if (pollGeneration === pollGenerationRef.current) {
        pollRef.current = window.setTimeout(poll, 1500)
      }
    }
    void poll()
  }

  useEffect(() => {
    loadComboStats()
    loadSpecs()
    loadProjects()
    const jobId = localStorage.getItem(ANALYSIS_JOB_KEY)
    if (jobId) watchJob(jobId)
    return clearPoll
  }, [])

  // S3：从 /combos 带 from_combo 跳转进来 —— 拉取来源组合，预填需求框并展示来源提示，
  // 让卡片按钮「生成为 App Spec」承诺的组合真正进入生成上下文（prompt 会注入生成）。
  useEffect(() => {
    if (!fromComboId) {
      setSourceCombo(null)
      return
    }
    let cancelled = false
    getCombo(fromComboId)
      .then((c) => {
        if (cancelled) return
        setSourceCombo(c)
        // 预填：仅当需求框为空时带入组合原文，不覆盖用户已输入内容
        setPrompt((cur) => cur || c.content)
      })
      .catch(() => {
        if (!cancelled) setSourceCombo(null)
      })
    return () => {
      cancelled = true
    }
  }, [fromComboId])

  const clearSourceCombo = () => {
    if (sourceCombo && prompt === sourceCombo.content) setPrompt('')
    setSourceCombo(null)
    if (fromComboId) {
      const params = new URLSearchParams(searchParams)
      params.delete('from_combo')
      setSearchParams(params, { replace: true })
    }
  }

  const handleGenerate = async () => {
    setGenerating(true)
    setActiveJob(null)
    setError(null)
    try {
      const accepted = await recommendApp(prompt || undefined, undefined, 0.3, 0.4, undefined, selectedRole, selectedProjectId || undefined)
      localStorage.setItem(ANALYSIS_JOB_KEY, accepted.job_id)
      watchJob(accepted.job_id)
    } catch (e: any) {
      setError(e?.response?.data?.detail || '生成任务创建失败，请重试')
      setGenerating(false)
    }
  }

  const handleCancelJob = async () => {
    if (!activeJob) return
    const job = await cancelJob(activeJob.id)
    setActiveJob(job)
  }

  const handleRetryJob = async () => {
    if (!activeJob) return
    setError(null)
    const job = await retryJob(activeJob.id)
    localStorage.setItem(ANALYSIS_JOB_KEY, job.id)
    setActiveJob(job)
    watchJob(job.id)
  }

  return (
    <V4Shell>
      {totalCombos > 0 && (
        <div className="flex items-center gap-3 mb-6 text-xs" style={{ color: 'var(--muted)' }}>
          <span>素材池: {totalCombos} 个</span>
          {comboStats.practical && <span style={{ color: 'var(--ok-ink)' }}>实用 {comboStats.practical}</span>}
          {comboStats.technical && <span style={{ color: 'var(--accent-ink)' }}>技术 {comboStats.technical}</span>}
          {comboStats.creative && <span style={{ color: 'var(--warn-ink)' }}>创意 {comboStats.creative}</span>}
          {comboStats.literary && <span style={{ color: 'var(--accent-ink)' }}>文学 {comboStats.literary}</span>}
        </div>
      )}

      <div className="card mb-8" style={{ padding: '24px' }}>
        {sourceCombo && (
          <div
            className="mb-4 flex items-center gap-3 text-xs rounded-xl px-4 py-2.5"
            style={{ background: 'var(--accent-soft)', color: 'var(--text)', border: '1px solid var(--accent)' }}
          >
            <span style={{ flex: 1, lineHeight: 1.6 }}>
              <b>来源组合</b>（已带入下方需求框）：
              {sourceCombo.content.length > 100 ? `${sourceCombo.content.slice(0, 100)}…` : sourceCombo.content}
            </span>
            <button onClick={clearSourceCombo} className="btn" style={{ padding: '2px 10px', fontSize: 11 }}>
              移除
            </button>
          </div>
        )}
        <textarea
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          placeholder="输入你的需求（可选）—— 比如「帮我生成一个有趣的社交App」……"
          rows={3}
          className="w-full border rounded-xl p-4 text-sm
                     placeholder:text-[var(--muted)] focus:outline-none focus:ring-2 focus:ring-[var(--accent)]
                     resize-none transition-all mb-4"
          style={{ background: 'var(--surface2)', borderColor: 'var(--border2)', color: 'var(--text)' }}
        />

        {/* 角色选择 */}
        <div className="mb-4">
          <p className="text-xs mb-2" style={{ color: 'var(--muted)' }}>选择生成角色，决定输出内容和风格：</p>
          <div className="flex flex-wrap gap-2">
            {ROLE_OPTIONS.map((opt) => {
              const Icon = opt.icon
              const isActive = selectedRole === opt.id
              return (
                <button
                  key={opt.id}
                  onClick={() => setSelectedRole(opt.id)}
                  className="flex items-center gap-2 px-3 py-2 rounded-xl text-xs font-medium transition-all"
                  style={
                    isActive
                      ? { background: 'var(--accent-soft)', color: 'var(--accent-ink)', boxShadow: 'inset 0 0 0 1px var(--accent)' }
                      : { background: 'var(--surface2)', color: 'var(--muted)' }
                  }
                >
                  <Icon className="w-3.5 h-3.5" />
                  <span>{opt.label}</span>
                  {isActive && <span className="text-[10px]" style={{ color: 'var(--accent-ink)' }}>✓</span>}
                </button>
              )
            })}
          </div>
        </div>

        {/* T-48（P4-1）：归属项目（可选）—— 生成「针对某项目的改进 Spec」。
            加锁项目不可被归属，故在选项上禁用（锁 = 唯一总闸）。 */}
        <div className="mb-4">
          <p className="text-xs mb-2" style={{ color: 'var(--muted)' }}>
            归属项目（可选），生成针对该项目的改进方案：
          </p>
          <select
            data-testid="project-select"
            value={selectedProjectId}
            onChange={(e) => setSelectedProjectId(e.target.value)}
            className="rounded-xl px-3 py-2 text-xs w-full sm:w-80"
            style={{ background: 'var(--surface2)', border: '1px solid var(--border2)', color: 'var(--text)' }}
          >
            <option value="">不归属任何项目（记录型方案）</option>
            {projects.map((p) => (
              <option key={p.id} value={p.id} disabled={p.is_locked}>
                {p.name}{p.is_locked ? '（已加锁，不可归属）' : ''}
              </option>
            ))}
          </select>
          {selectedProjectId && (
            <p className="text-[11px] mt-1.5" style={{ color: 'var(--accent-ink)' }}>
              将把该项目档案（方向 / 技术栈 / 痛点）注入生成上下文，产出改进方案。
            </p>
          )}
        </div>

        {error && (
          <div className="mb-4 text-sm px-4 py-2.5 rounded-xl flex items-center justify-between gap-3" style={{ background: 'rgba(232,144,124,.1)', color: 'var(--danger)' }}>
            <span>{error}</span>
            {activeJob && (activeJob.status === 'failed' || activeJob.status === 'cancelled') && (
              <button onClick={handleRetryJob} className="text-xs px-3 py-1.5 rounded-lg" style={{ background: 'rgba(232,144,124,.15)' }}>
                重新排队
              </button>
            )}
          </div>
        )}
        {activeJob && generating && (
          <div className="mb-4 rounded-xl px-4 py-3" style={{ background: 'rgba(240,182,127,.1)', border: '1px solid rgba(240,182,127,.25)' }}>
            <div className="flex items-center justify-between text-xs">
              <span style={{ color: 'var(--warn)' }}>{STAGE_LABELS[activeJob.stage] || activeJob.stage}</span>
              <span style={{ color: 'var(--muted)' }}>{Math.round(activeJob.progress * 100)}% · 第 {activeJob.attempt}/{activeJob.max_attempts} 次</span>
            </div>
            <div className="h-1.5 rounded-full mt-2 overflow-hidden" style={{ background: 'var(--surface2)' }}>
              <div className="h-full transition-all" style={{ width: `${Math.round(activeJob.progress * 100)}%`, background: 'var(--warn)' }} />
            </div>
          </div>
        )}
        <div className="flex justify-between items-center">
          <p className="text-xs" style={{ color: 'var(--muted)' }}>
            {ROLE_EVAL_MESSAGES[selectedRole] || ROLE_EVAL_MESSAGES.architect}
          </p>
          {roundsUsed > 0 && !generating && (
            <p className="text-xs" style={{ color: 'var(--muted)' }}>
              经过 {roundsUsed} 轮优化
            </p>
          )}
          <div className="flex items-center gap-2">
            {generating && activeJob && (
              <button
                onClick={handleCancelJob}
                className="btn"
                style={{ color: 'var(--danger)' }}
              >
                <XCircle className="w-4 h-4" />
                取消
              </button>
            )}
            <button
              onClick={handleGenerate}
              disabled={generating}
              className="btn primary disabled:opacity-50"
            >
              {generating ? (
                <>
                  <Loader2 className="w-4 h-4 animate-spin" />
                  分析中…
                </>
              ) : (
                <>
                  <Sparkles className="w-4 h-4" />
                  AI 推荐生成
                </>
              )}
            </button>
          </div>
        </div>
      </div>

      <div className="flex items-center justify-between mb-3">
        <h2 className="text-sm font-medium" style={{ color: 'var(--muted)' }}>历史方案 ({specs.length})</h2>
        <button onClick={loadSpecs} className="flex items-center gap-1 text-xs hover:opacity-70" style={{ color: 'var(--muted)' }}>
          <RefreshCw className="w-3 h-3" /> 刷新
        </button>
      </div>

      {specs.length > 0 ? (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
          {specs.map((spec) => (
            <div
              key={spec.id}
              onClick={() => navigate(`/specs/${spec.id}`)}
              className="card cursor-pointer"
            >
              <h3 className="font-medium text-sm mb-2 line-clamp-1" style={{ color: 'var(--text)' }}>{spec.name}</h3>
              <p className="text-xs mb-3 line-clamp-2" style={{ color: 'var(--muted)' }}>{spec.summary || (spec.user_prompt ? spec.user_prompt.slice(0, 100) : '')}</p>
              <div className="flex items-center gap-2 text-xs">
                <span className="px-1.5 py-0.5 rounded" style={
                  spec.feasibility_score >= 0.8
                    ? { background: 'rgba(127,197,165,.12)', color: 'var(--ok-ink)' }
                    : spec.feasibility_score >= 0.5
                    ? { background: 'rgba(240,182,127,.12)', color: 'var(--warn-ink)' }
                    : { background: 'rgba(232,144,124,.12)', color: 'var(--danger-ink)' }
                }>
                  {(spec.feasibility_score * 100).toFixed(0)}%
                </span>
                <span style={{ color: 'var(--muted)' }}>
                  {fmtLocal(parseUtc(spec.created_at)).slice(0, 10)}
                </span>
                <span className={`ml-auto text-[10px] ${''}`} style={
                  spec.status === 'verified' ? { color: 'var(--ok-ink)' }
                    : spec.status === 'needs_revision' ? { color: 'var(--warn-ink)' }
                      : spec.status === 'superseded' ? { color: 'var(--muted)' }
                        : { color: 'var(--warn-ink)' }
                }>
                  {spec.status === 'verified' ? '已验证'
                    : spec.status === 'needs_revision' ? '待调整'
                      : spec.status === 'superseded' ? '已被新版替代'
                        // 卡 2a942477 / A7：`done` 为旧 spec_ingest 兼容状态。
                        // 只在 SpecPage 增加映射时，本页 default 仍会回落为「草稿」，
                        // 因此这里与 SpecPage 同步，确保同一状态在两页展示一致。
                        : spec.status === 'done' ? '已验证'
                        : '草稿'}
                </span>
              </div>
            </div>
          ))}
        </div>
      ) : (
        <div className="card text-center" style={{ padding: '2rem' }}>
          <FileText className="w-8 h-8 mx-auto mb-2" style={{ color: 'var(--muted)' }} />
          <p className="text-sm" style={{ color: 'var(--muted)' }}>暂无历史方案</p>
          <p className="text-xs mt-1" style={{ color: 'var(--muted)' }}>点击上方按钮生成第一个方案</p>
        </div>
      )}
    </V4Shell>
  )
}
