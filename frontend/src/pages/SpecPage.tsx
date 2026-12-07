import { useState, useEffect, useRef } from 'react'
import { useParams, useNavigate } from 'react-router-dom'
import {
  ArrowLeft, FileText, ExternalLink, CheckCircle, AlertTriangle,
  Combine, Layers, Save, RefreshCw, Loader2, GitBranch, ChevronRight,
  Trash2, Download, ArrowUp, XCircle, FolderKanban,
} from 'lucide-react'
import {
  getSpec, getJob, cancelJob, retryJob, updateSpec, regenerateSpec, getSpecThread,
  deleteSpec, exportSpecMarkdown, getProjects,
  type AppSpec, type AppSpecThreadItem, type Job,
} from '../services/api'
import Markdown from '../components/Markdown'
import { V4Shell } from '../components/V4Shell'
import { parseUtc, fmtLocal } from '../services/date'

export function SpecPage() {
  const { id } = useParams<{ id: string }>()
  const navigate = useNavigate()
  const [spec, setSpec] = useState<AppSpec | null>(null)
  const [loading, setLoading] = useState(true)

  // 用户输入编辑
  const [promptDraft, setPromptDraft] = useState('')
  const [savingPrompt, setSavingPrompt] = useState(false)
  const [promptSavedAt, setPromptSavedAt] = useState<number | null>(null)

  // 重新分析
  const [regenerating, setRegenerating] = useState(false)
  const [regenerateJob, setRegenerateJob] = useState<Job | null>(null)
  const [comparison, setComparison] = useState<{ prev_score: number; new_score: number; verdict: string } | null>(null)
  const [error, setError] = useState<string | null>(null)

  // 会话版本链
  const [thread, setThread] = useState<AppSpecThreadItem[]>([])
  // T-48：归属项目名映射（前端自取，避免后端 join）
  const [projectNames, setProjectNames] = useState<Record<string, string>>({})

  // 删除方案
  const [deleting, setDeleting] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [exportMessage, setExportMessage] = useState<string | null>(null)

  // 浮窗回顶按钮:滚动超过一屏才显示,顶部自动隐藏
  const [showScrollTop, setShowScrollTop] = useState(false)

  const promptRef = useRef<HTMLTextAreaElement>(null)
  const regeneratePollRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const regeneratePollGenerationRef = useRef(0)

  // 草稿持久化:用户大段修改后若重新分析失败(或刷新),本地草稿不丢
  const draftKey = (specId: string) => `tridea_spec_draft_${specId}`
  const regenerateJobKey = (specId: string) => `tridea_spec_regenerate_job_${specId}`
  const readDraft = (specId: string): string => {
    try { return localStorage.getItem(draftKey(specId)) || '' } catch { return '' }
  }
  const writeDraft = (specId: string, text: string) => {
    try { localStorage.setItem(draftKey(specId), text) } catch {}
  }
  const clearDraft = (specId: string) => {
    try { localStorage.removeItem(draftKey(specId)) } catch {}
  }

  const loadAll = async (specId: string) => {
    try {
      const s = await getSpec(specId)
      setSpec(s)
      // 优先恢复未提交的本地草稿(用户上次大段修改但重新分析失败/刷新了)
      const draft = readDraft(specId)
      setPromptDraft(draft || s.user_prompt || '')
      try {
        const t = await getSpecThread(specId)
        setThread(t)
      } catch { setThread([]) }
      // T-48：载入项目名映射（归属行展示用）
      try {
        const pr = await getProjects({ page: 1, size: 200 })
        setProjectNames(Object.fromEntries(pr.items.map((p) => [p.id, p.name])))
      } catch { /* 归属名取不到不影响正文 */ }
    } catch (e) {
      console.error(e)
    } finally {
      setLoading(false)
    }
  }

  const stopRegeneratePoll = () => {
    regeneratePollGenerationRef.current += 1
    if (regeneratePollRef.current) window.clearTimeout(regeneratePollRef.current)
    regeneratePollRef.current = null
  }

  const watchRegenerateJob = (specId: string, jobId: string) => {
    stopRegeneratePoll()
    const pollGeneration = regeneratePollGenerationRef.current
    setRegenerating(true)
    const poll = async () => {
      try {
        const job = await getJob(jobId)
        if (pollGeneration !== regeneratePollGenerationRef.current) return
        setRegenerateJob(job)
        if (job.status === 'succeeded' && job.result_id) {
          localStorage.removeItem(regenerateJobKey(specId))
          clearDraft(specId)
          setRegenerating(false)
          setComparison(job.result.comparison || null)
          stopRegeneratePoll()
          navigate(`/specs/${job.result_id}`)
          return
        }
        if (job.status === 'failed' || job.status === 'cancelled') {
          setRegenerating(false)
          setError(job.status === 'cancelled' ? '重新分析任务已取消' : (job.error_message || '重新分析失败，你的修改仍保存在本地'))
          stopRegeneratePoll()
          return
        }
      } catch (e) {
        console.error(e)
      }
      if (pollGeneration === regeneratePollGenerationRef.current) {
        regeneratePollRef.current = window.setTimeout(poll, 1500)
      }
    }
    void poll()
  }

  useEffect(() => {
    if (id) {
      setLoading(true)
      setComparison(null)
      setError(null)
      setRegenerateJob(null)
      loadAll(id)
      const jobId = localStorage.getItem(regenerateJobKey(id))
      if (jobId) watchRegenerateJob(id, jobId)
      else setRegenerating(false)
    }
    return stopRegeneratePoll
  }, [id])

  // 滚动监听:超过一屏显示回顶按钮,顶部隐藏
  useEffect(() => {
    const onScroll = () => setShowScrollTop(window.scrollY > window.innerHeight * 0.5)
    onScroll()  // 初始化
    window.addEventListener('scroll', onScroll, { passive: true })
    return () => window.removeEventListener('scroll', onScroll)
  }, [])

  const handleSavePrompt = async () => {
    if (!spec) return
    setSavingPrompt(true)
    try {
      const updated = await updateSpec(spec.id, { user_prompt: promptDraft })
      setSpec(updated)
      // 持久化成功,本地草稿可清(以 DB 为准)
      clearDraft(spec.id)
      setPromptSavedAt(Date.now())
      setTimeout(() => setPromptSavedAt(null), 2000)
    } catch (e: any) {
      setError(e?.response?.data?.detail || '保存失败')
    } finally {
      setSavingPrompt(false)
    }
  }

  const handleCancelRegenerate = async () => {
    if (!regenerateJob) return
    try {
      const job = await cancelJob(regenerateJob.id)
      setRegenerateJob(job)
    } catch (e: any) {
      setError(e?.response?.data?.detail || '取消任务失败，请重试')
    }
  }

  const handleRetryRegenerate = async () => {
    if (!spec || !regenerateJob) return
    setError(null)
    setComparison(null)
    try {
      const job = await retryJob(regenerateJob.id)
      localStorage.setItem(regenerateJobKey(spec.id), job.id)
      setRegenerateJob(job)
      watchRegenerateJob(spec.id, job.id)
    } catch (e: any) {
      setError(e?.response?.data?.detail || '重新排队失败，请重试')
    }
  }

  const handleRegenerate = async () => {
    if (!spec) return
    setRegenerating(true)
    setError(null)
    setComparison(null)
    // ⚠️ 不再写原方案的 user_prompt(历史版本不可变)。
    // 先把当前 draft 落到 localStorage,防止重新分析失败/刷新导致大段修改丢失。
    writeDraft(spec.id, promptDraft)
    try {
      const accepted = await regenerateSpec(spec.id, promptDraft || undefined)
      localStorage.setItem(regenerateJobKey(spec.id), accepted.job_id)
      watchRegenerateJob(spec.id, accepted.job_id)
    } catch (e: any) {
      const msg = e?.response?.data?.detail || '重新分析任务创建失败,请重试(你的修改已暂存,刷新不丢)'
      setError(msg)
      setRegenerating(false)
    }
  }

  const handleDelete = async () => {
    if (!spec) return
    setDeleting(true)
    setError(null)
    try {
      await deleteSpec(spec.id)
      // 删除成功后跳回列表页（用户动线主入口是 /specs，与「返回」一致）
      navigate('/specs')
    } catch (e: any) {
      const msg = e?.response?.data?.detail || '删除失败,请重试'
      setError(msg)
      setConfirmDelete(false)
    } finally {
      setDeleting(false)
    }
  }

  const handleExport = async () => {
    if (!spec) return
    setExportMessage(null)
    try {
      const path = await exportSpecMarkdown(spec)
      setExportMessage(`已导出：${path}`)
    } catch (e: any) {
      if (e?.message !== '导出已取消') setError(e?.message || '导出失败，请重试')
    }
  }

  if (loading) {
    return (
      <V4Shell>
        <div className="flex items-center justify-center py-20">
          <div className="w-6 h-6 rounded-full animate-spin" style={{ border: '2px solid var(--accent)', borderTopColor: 'transparent' }} />
        </div>
      </V4Shell>
    )
  }

  if (!spec) {
    return (
      <V4Shell>
        <div className="card text-center" style={{ padding: '3rem' }}>
          <FileText className="w-12 h-12 mx-auto mb-4" style={{ color: 'var(--muted)' }} />
          <p style={{ color: 'var(--muted)' }}>方案未找到</p>
          <button
            onClick={() => navigate('/specs')}
            className="btn mt-4"
            style={{ color: 'var(--accent-ink)' }}
          >
            <ArrowLeft className="w-4 h-4" />
            返回列表
          </button>
        </div>
      </V4Shell>
    )
  }

  const comboIds = spec.combo_id ? spec.combo_id.split(',').filter(Boolean) : []
  const promptDirty = promptDraft !== (spec.user_prompt || '')
  const verdictMeta = comparison ? verdictStyle(comparison.verdict) : null

  return (
    <V4Shell>
      <div>
        <button
          onClick={() => navigate('/specs')}
          className="btn ghost mb-6"
        >
          <ArrowLeft className="w-4 h-4" />
          返回
        </button>

        {/* 标题 + 可行性 */}
        <div className="card mb-6" style={{ padding: '24px' }}>
          <div className="flex items-start justify-between mb-4">
            <div>
              <h2 className="text-2xl font-semibold" style={{ color: 'var(--text)' }}>{spec.name}</h2>
              <p className="text-sm mt-1" style={{ color: 'var(--muted)' }}>
                {fmtLocal(parseUtc(spec.created_at))}
              </p>
            </div>
            <div className="flex items-center gap-2">
              <span className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm" style={
                spec.feasibility_score >= 0.8
                  ? { background: 'rgba(127,197,165,.12)', color: 'var(--ok-ink)' }
                  : { background: 'rgba(240,182,127,.12)', color: 'var(--warn-ink)' }
              }>
                {spec.feasibility_score >= 0.8
                  ? <CheckCircle className="w-4 h-4" />
                  : <AlertTriangle className="w-4 h-4" />
                }
                可行性 {(spec.feasibility_score * 100).toFixed(0)}%
              </span>
            </div>
          </div>

          {spec.truncated && (
            <div className="mb-4 p-3 rounded-lg flex items-start gap-2 border" style={{ borderColor: 'var(--warn)', background: 'rgba(240,182,127,.1)' }}>
              <AlertTriangle className="w-4 h-4 mt-0.5 flex-shrink-0" style={{ color: 'var(--warn)' }} />
              <div>
                <p className="font-medium" style={{ color: 'var(--warn)' }}>内容被截断</p>
                <p className="mt-1" style={{ color: 'var(--muted)' }}>本方案因 LLM 输出长度上限被截断,代码示例或部分章节可能不完整。建议点击「重新分析」生成完整版本,或在设置页换用支持更长输出的模型。</p>
              </div>
            </div>
          )}

          {spec.status === 'needs_revision' && (
            <div className="mb-4 p-3 rounded-lg flex items-start gap-2 border" style={{ borderColor: 'var(--warn)', background: 'rgba(240,182,127,.1)' }}>
              <AlertTriangle className="w-4 h-4 mt-0.5 flex-shrink-0" style={{ color: 'var(--warn)' }} />
              <div>
                <p className="font-medium" style={{ color: 'var(--warn)' }}>当前方案仍需调整</p>
                <p className="mt-1" style={{ color: 'var(--muted)' }}>补充目标用户、使用场景或必须保留的功能，然后点击下方「重新分析」。本次草稿已保存，不会丢失。</p>
              </div>
            </div>
          )}

          {spec.open_fusion_used && (
            <div className="mb-4 p-3 rounded-lg flex items-start gap-2 border" style={{ borderColor: 'var(--sky)', background: 'rgba(160,196,226,.12)' }}>
              <p className="font-medium" style={{ color: 'var(--sky)' }}>已启用开放融合</p>
              <p className="mt-1" style={{ color: 'var(--muted)' }}>Combo 提供创意基础；为更完整地满足你的需求，AI 补充了经过验证的外部概念。正文中会标记来源。</p>
            </div>
          )}

          {(spec.external_concepts || []).length > 0 && (
            <div className="flex flex-wrap gap-2 mb-4">
              {(spec.external_concepts || []).map((concept, index) => (
                <span key={`${concept.name}-${index}`} className="px-2 py-1 rounded-lg text-xs" style={concept.verified ? { background: 'rgba(127,197,165,.12)', color: 'var(--ok)' } : { background: 'rgba(240,182,127,.12)', color: 'var(--warn)' }}>
                  {concept.name} · {concept.verified ? '已验证' : '未验证'}
                </span>
              ))}
            </div>
          )}

          {comboIds.length > 0 && (
            <div className="flex items-center gap-2 mb-4 text-xs" style={{ color: 'var(--muted)' }}>
              <Combine className="w-3.5 h-3.5" />
              <span>基于 {comboIds.length} 个组合生成</span>
              {/* 角色标签 */}
              {spec.role && spec.role !== 'architect' && (
                <>
                  <span style={{ color: 'var(--muted)' }}>|</span>
                  <span className="px-1.5 py-0.5 rounded" style={{ background: 'rgba(213,198,224,.2)', color: 'var(--taro)' }}>
                    {spec.role === 'skill-creator' ? 'Skill' : spec.role === 'creative' ? '创意' : spec.role === 'tech-writer' ? '文档' : spec.role}
                  </span>
                </>
              )}
              <Layers className="w-3.5 h-3.5 ml-2" />
              <span>状态: {statusLabel(spec.status)}</span>
              {spec.attempt_count > 1 && (
                <>
                  <span className="ml-2" style={{ color: 'var(--muted)' }}>|</span>
                  <span>经过 {spec.attempt_count} 轮优化</span>
                  {spec.improvement_notes && <span>— {spec.improvement_notes}</span>}
                </>
              )}
              {spec.search_engine_used && spec.search_engine_used !== 'none' && (
                <>
                  <span style={{ color: 'var(--muted)' }}>|</span>
                  <span>搜索引擎: {spec.search_engine_used}</span>
                </>
              )}
              {(spec.total_input_tokens + spec.total_output_tokens) > 0 && (
                <>
                  <span style={{ color: 'var(--muted)' }}>|</span>
                  <span>Token: {(spec.total_input_tokens + spec.total_output_tokens).toLocaleString()}</span>
                </>
              )}
            </div>
          )}

          {/* T-48：归属项目（有则显示；独立成行，combo 为空也可见） */}
          {spec.project_id && (
            <div className="flex items-center gap-2 mb-4 text-xs" style={{ color: 'var(--muted)' }} data-testid="spec-project-row">
              <FolderKanban className="w-3.5 h-3.5" />
              <span>归属项目: </span>
              <button
                onClick={() => navigate('/projects')}
                className="hover:underline"
                style={{ color: 'var(--accent-ink)', background: 'none', border: 'none', cursor: 'pointer', fontSize: 12, padding: 0 }}
              >
                {projectNames[spec.project_id] || '已归属项目'}
              </button>
            </div>
          )}

          {(spec.verified_sources || []).length > 0 && (
            <div className="flex flex-wrap gap-2 mb-4">
              {(spec.verified_sources || []).slice(0, 5).map((src, i) => (
                <a
                  key={i}
                  href={src}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="flex items-center gap-1 px-2 py-1 rounded-lg text-xs transition-colors hover:text-[var(--accent-ink)]"
                  style={{ background: 'var(--surface2)', color: 'var(--muted)' }}
                >
                  <ExternalLink className="w-3 h-3" />
                  验证源 {i + 1}
                </a>
              ))}
            </div>
          )}
        </div>

        {/* 用户输入(可编辑 + 重新分析) */}
        <div className="card mb-6" style={{ padding: '24px', borderColor: 'var(--sky)' }}>
          <div className="flex items-center justify-between mb-3">
            <h2 className="text-sm font-medium flex items-center gap-2" style={{ color: 'var(--text)' }}>
              <FileText className="w-4 h-4" style={{ color: 'var(--accent)' }} />
              我的需求描述
            </h2>
            <div className="flex items-center gap-2">
              {promptSavedAt && (
                <span className="text-xs" style={{ color: 'var(--ok)' }}>已保存 ✓</span>
              )}
              {promptDirty && (
                <span className="text-xs" style={{ color: 'var(--warn)' }}>未保存</span>
              )}
            </div>
          </div>
          <textarea
            ref={promptRef}
            value={promptDraft}
            onChange={(e) => setPromptDraft(e.target.value)}
            placeholder="描述你想要的软件方案(可随时修改并重新分析)…"
            rows={3}
            className="w-full border rounded-xl p-4 text-sm
                       placeholder:text-[var(--muted)] focus:outline-none focus:ring-2 focus:ring-[var(--accent)]
                       resize-none transition-all mb-4"
            style={{ background: 'var(--surface2)', borderColor: 'var(--border2)', color: 'var(--text)' }}
          />
          {error && (
            <div className="mb-4 text-sm px-4 py-2.5 rounded-xl flex items-center justify-between gap-3" style={{ background: 'rgba(232,144,124,.1)', color: 'var(--danger)' }}>
              <span>{error}</span>
              {regenerateJob && (regenerateJob.status === 'failed' || regenerateJob.status === 'cancelled') && (
                <button onClick={handleRetryRegenerate} className="text-xs px-3 py-1.5 rounded-lg" style={{ background: 'rgba(232,144,124,.15)' }}>
                  重新排队
                </button>
              )}
            </div>
          )}
          {exportMessage && (
            <div className="mb-4 text-sm px-4 py-2.5 rounded-xl" style={{ background: 'rgba(127,197,165,.12)', color: 'var(--ok)' }}>
              {exportMessage}
            </div>
          )}
          {regenerating && regenerateJob && (
            <div className="mb-4 rounded-xl px-4 py-3" style={{ background: 'rgba(231,155,176,.1)', border: '1px solid rgba(231,155,176,.25)' }}>
              <div className="flex items-center justify-between text-xs">
                <span style={{ color: 'var(--accent-ink)' }}>重新分析：{regenerateJob.stage.replace(/_/g, ' ')}</span>
                <span style={{ color: 'var(--muted)' }}>{Math.round(regenerateJob.progress * 100)}%</span>
              </div>
              <div className="h-1.5 rounded-full mt-2 overflow-hidden" style={{ background: 'var(--surface2)' }}>
                <div className="h-full transition-all" style={{ width: `${Math.round(regenerateJob.progress * 100)}%`, background: 'var(--accent)' }} />
              </div>
            </div>
          )}
          {verdictMeta && comparison && (
            <div className={`mb-4 text-sm px-4 py-2.5 rounded-xl ${verdictMeta.bg} ${verdictMeta.text}`}>
              {verdictMeta.icon}
              重新分析完成:可行性 {comparison.prev_score * 100 | 0}% → {comparison.new_score * 100 | 0}%
              ({verdictMeta.label})
            </div>
          )}
          <div className="flex items-center justify-between">
            <p className="text-xs" style={{ color: 'var(--muted)' }}>
              修改后点击「重新分析」，AI 会继承当前角色和需求；低分时自动尝试开放融合，并保留评分更高的版本
            </p>
            <div className="flex items-center gap-2">
              <button
                onClick={handleSavePrompt}
                disabled={!promptDirty || savingPrompt}
                className="btn disabled:opacity-40 disabled:cursor-not-allowed"
              >
                {savingPrompt ? <Loader2 className="w-4 h-4 animate-spin" /> : <Save className="w-4 h-4" />}
                保存
              </button>
              <button
                onClick={handleExport}
                className="btn"
                title="下载为 .md 文件"
              >
                <Download className="w-4 h-4" />
                导出 MD
              </button>
              {regenerating && regenerateJob && (
                <button
                  onClick={handleCancelRegenerate}
                  className="btn"
                  style={{ color: 'var(--danger)' }}
                >
                  <XCircle className="w-4 h-4" />
                  取消
                </button>
              )}
              <button
                onClick={handleRegenerate}
                disabled={regenerating}
                className="btn primary disabled:opacity-50"
              >
                {regenerating ? (
                  <>
                    <Loader2 className="w-4 h-4 animate-spin" />
                    重新分析中…
                  </>
                ) : (
                  <>
                    <RefreshCw className="w-4 h-4" />
                    重新分析
                  </>
                )}
              </button>
              {confirmDelete ? (
                <>
                  <button
                    onClick={handleDelete}
                    disabled={deleting}
                    className="btn disabled:opacity-50"
                    style={{ background: 'var(--danger)', color: '#fff', borderColor: 'var(--danger)' }}
                  >
                    {deleting ? <Loader2 className="w-4 h-4 animate-spin" /> : <Trash2 className="w-4 h-4" />}
                    确认删除
                  </button>
                  <button
                    onClick={() => setConfirmDelete(false)}
                    disabled={deleting}
                    className="btn disabled:opacity-50"
                  >
                    取消
                  </button>
                </>
              ) : (
                <button
                  onClick={() => setConfirmDelete(true)}
                  className="btn"
                  title="删除此方案"
                >
                  <Trash2 className="w-4 h-4" />
                </button>
              )}
            </div>
          </div>
        </div>

        {/* 会话版本链 */}
        {thread.length > 1 && (
          <div className="card mb-6" style={{ padding: '16px' }}>
            <h2 className="text-xs font-medium flex items-center gap-2 mb-3" style={{ color: 'var(--muted)' }}>
              <GitBranch className="w-3.5 h-3.5" />
              版本历史 ({thread.length})
            </h2>
            <div className="flex flex-wrap items-center gap-1">
              {thread.map((v, i) => {
                const isCurrent = v.id === spec.id
                const isLatest = v.is_current
                const btnStyle = isCurrent
                  ? { background: 'rgba(231,155,176,.15)', color: 'var(--accent-ink)', boxShadow: 'inset 0 0 0 1px var(--accent)' }
                  : isLatest
                  ? { background: 'rgba(127,197,165,.12)', color: 'var(--ok)' }
                  : { background: 'var(--surface2)', color: 'var(--muted)' }
                return (
                  <div key={v.id} className="flex items-center">
                    <button
                      onClick={() => navigate(`/specs/${v.id}`)}
                      className="px-2.5 py-1 rounded-lg text-xs transition-all"
                      style={btnStyle}
                      title={v.user_prompt || '(无描述)'}
                    >
                      v{i + 1} · {v.feasibility_score * 100 | 0}%
                      {isLatest && !isCurrent && ' · 最新'}
                    </button>
                    {i < thread.length - 1 && <ChevronRight className="w-3 h-3 mx-0.5" style={{ color: 'var(--muted)' }} />}
                  </div>
                )
              })}
            </div>
          </div>
        )}

        {/* 内部多轮迭代历史 */}
        {(spec.attempt_history || []).length > 1 && (
          <div className="card mb-6" style={{ padding: '16px' }}>
            <h2 className="text-xs font-medium mb-3" style={{ color: 'var(--muted)' }}>AI 内部迭代记录</h2>
            <div className="space-y-2">
              {(spec.attempt_history || []).map((h, i) => (
                <div key={i} className="flex items-center gap-3 text-xs">
                  <span className="w-12" style={{ color: 'var(--muted)' }}>第 {h.round} 轮</span>
                  <span className="px-1.5 py-0.5 rounded" style={
                    h.score >= 0.8 ? { background: 'rgba(127,197,165,.12)', color: 'var(--ok)' }
                    : h.score >= 0.5 ? { background: 'rgba(240,182,127,.12)', color: 'var(--warn)' }
                    : { background: 'rgba(232,144,124,.12)', color: 'var(--danger)' }
                  }>
                    {(h.score * 100).toFixed(0)}%
                  </span>
                  {h.issues.length > 0 ? (
                    <span style={{ color: 'var(--muted)' }}>{h.issues.join(' · ')}</span>
                  ) : (
                    <span style={{ color: 'var(--muted)' }}>无问题,已通过</span>
                  )}
                </div>
              ))}
            </div>
          </div>
        )}

        {/* 方案正文 */}
        <div className="card" style={{ padding: '2rem' }}>
          {/* 类名与其它渲染点共用 PROSE_CLASSES（components/Markdown.tsx，单一来源），
              原先这套 prose 类名只抄在本页，第三处抄写就会再次出现口径分叉 */}
          <Markdown>{spec.spec_markdown}</Markdown>

          {/* 卡片内底部:看完正文直接导出,不必翻回顶部 */}
          <div className="flex items-center justify-end mt-6 pt-4 border-t" style={{ borderColor: 'var(--border)' }}>
            <button
              onClick={handleExport}
              className="btn primary"
              title="下载为 .md 文件"
            >
              <Download className="w-4 h-4" />
              导出 MD
            </button>
          </div>
        </div>

        {/* 浮窗回顶按钮:fixed 右侧,滚动超过一屏才显示,在顶部自动隐藏 */}
        {showScrollTop && (
          <button
            onClick={() => window.scrollTo({ top: 0, behavior: 'smooth' })}
            className="fixed right-6 top-1/2 -translate-y-1/2 z-50 flex items-center justify-center w-11 h-11 rounded-full
                       transition-all shadow-lg"
            style={{ background: 'var(--surface)', border: '1px solid var(--border2)', color: 'var(--text)' }}
            title="回到顶部"
          >
            <ArrowUp className="w-5 h-5" />
          </button>
        )}
      </div>
    </V4Shell>
  )
}

function statusLabel(status: string): string {
  switch (status) {
    case 'verified': return '已验证'
    case 'draft': return '草稿'
    case 'needs_revision': return '待调整'
    case 'superseded': return '已被新版替代'
    // 卡 2a942477 / A7：`done` 是 `api/spec_ingest.py` 旧版本可能写入的值。
    // 它不在当前词表中；缺少兼容映射时会落到 default 并直接显示英文 done。
    // 写入侧统一为 `verified`，这里继续映射旧值，兼容老库或备份恢复后的展示。
    case 'done': return '已验证'
    default: return status
  }
}

function verdictStyle(verdict: string): { bg: string; text: string; label: string; icon: string } {
  switch (verdict) {
    case 'improved':
      return { bg: 'bg-[rgba(127,197,165,.12)]', text: 'text-[#2F6B52]', label: '提升', icon: '↑' }
    case 'degraded':
      return { bg: 'bg-[rgba(240,182,127,.12)]', text: 'text-[#8A7420]', label: '下降,已尝试提升', icon: '↓' }
    case 'kept':
      return { bg: 'bg-[rgba(139,132,150,.12)]', text: 'text-[var(--muted)]', label: '持平', icon: '→' }
    default:
      return { bg: 'bg-[rgba(139,132,150,.12)]', text: 'text-[var(--muted)]', label: verdict, icon: '' }
  }
}
