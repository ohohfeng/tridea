// App Spec 列表页：从 CombosPage 拆为独立侧栏入口，控制组合页长度。
// 列表展示摘要，详情提供完整方案原文。
// 列表卡片只放名称/可行性/摘要/时间；点卡片进 /specs/:id 看完整 markdown 原文。
// ⚠️ 不展示裸 id（uuid 太长曾撑爆 combos 卡片）——id 只在详情页 CLI 提示里以可复制形式出现。
import { useState, useEffect } from 'react'
import { useNavigate } from 'react-router-dom'
import { FileText, RefreshCw, Sparkles } from 'lucide-react'
import { getSpecs, getProjects, type AppSpecListItem } from '../services/api'
import { parseUtc, fmtLocal } from '../services/date'
import { V4Shell } from '../components/V4Shell'

// 角色中英映射（与 SpecPage 详情页同源口径；未知角色回退原文）
const ROLE_LABEL: Record<string, string> = {
  architect: '架构',
  creative: '创意',
  'tech-writer': '文档',
  'skill-creator': 'Skill',
}

export function SpecsListPage() {
  const navigate = useNavigate()
  const [specs, setSpecs] = useState<AppSpecListItem[]>([])
  const [total, setTotal] = useState(0)
  const [projectNames, setProjectNames] = useState<Record<string, string>>({})
  const [loading, setLoading] = useState(true)
  // S7 残留修复：真分页（page 起始 1），列表项不再携带 spec_markdown 全文
  const [page, setPage] = useState(1)
  const PAGE_SIZE = 24

  const load = async (p: number = page) => {
    setLoading(true)
    try {
      const r = await getSpecs(p, PAGE_SIZE)
      setSpecs(r.items)
      setTotal(r.total)
      setPage(p)
      // T-48：归属项目名前端自取映射（不让后端 join，避免响应结构变更）
      try {
        const pr = await getProjects({ page: 1, size: 200 })
        setProjectNames(Object.fromEntries(pr.items.map((p) => [p.id, p.name])))
      } catch (e) {
        console.error(e)
      }
    } catch (e) {
      console.error(e)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { load(1) }, [])

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE))
  const gotoPage = (p: number) => {
    if (p < 1 || p > totalPages || p === page) return
    load(p)
  }

  // 摘要：后端产出（列表项已含 summary 纯文本，前端只做映射不重复剥标记）

  return (
    <V4Shell>
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, margin: '14px 0 16px' }}>
        <span className="text-[12.5px] whitespace-nowrap" style={{ color: 'var(--muted)' }}>共 {total || specs.length} 个方案</span>
        <span style={{ fontSize: 11.5, color: 'var(--muted)' }}>
          生成入口在
          <button onClick={() => navigate('/recommend')} className="mx-1 underline" style={{ color: 'var(--accent-ink)', cursor: 'pointer', background: 'none', border: 'none', fontSize: 11.5 }}>
            推荐页
          </button>
          ；外部 agent 经 <code style={{ background: 'var(--surface2)', padding: '1px 6px', borderRadius: 6, fontSize: 11 }}>tridea spec ls / show</code> 拉取全文开工。
        </span>
        <button onClick={() => load()} className="btn ml-auto" style={{ padding: '5px 12px' }}>
          <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
          刷新
        </button>
      </div>

      {loading ? (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
          {Array.from({ length: 6 }).map((_, i) => (
            <div key={i} className="animate-pulse" style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '16px' }}>
              <div className="h-5 rounded w-2/3 mb-3" style={{ background: 'var(--surface2)' }} />
              <div className="h-14 rounded" style={{ background: 'var(--surface2)' }} />
            </div>
          ))}
        </div>
      ) : specs.length === 0 ? (
        <div className="card text-center" style={{ padding: '3rem' }}>
          <FileText className="w-12 h-12 mx-auto mb-4" style={{ color: 'var(--muted)' }} />
          <p style={{ color: 'var(--muted)' }}>还没有 App Spec</p>
          <p className="text-sm mt-1" style={{ color: 'var(--muted)' }}>去推荐页从组合生成第一个方案</p>
          <button className="btn primary mt-4" onClick={() => navigate('/recommend')}>
            <Sparkles className="w-4 h-4" />
            前往推荐页
          </button>
        </div>
      ) : (
        <>
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
          {specs.map((s) => (
            <div
              key={s.id}
              onClick={() => navigate(`/specs/${s.id}`)}
              className="card rise cursor-pointer"
              style={{ display: 'flex', flexDirection: 'column' }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <b style={{ fontSize: 13, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{s.name}</b>
                <span
                  className="chip"
                  style={{
                    marginLeft: 'auto',
                    flexShrink: 0,
                    background: (s.feasibility_score ?? 0) >= 0.8 ? 'var(--mint)' : 'var(--lemon)',
                    color: '#16432E',
                  }}
                >
                  可行性 {((s.feasibility_score ?? 0) * 100).toFixed(0)}%
                </span>
              </div>
              <p style={{ marginTop: 8, fontSize: 11.8, color: 'var(--muted)', lineHeight: 1.65, flex: 1 }}>
                {s.summary || (s.user_prompt ? s.user_prompt.slice(0, 120) : '')}
              </p>
              <div className="task-meta" style={{ marginTop: 10 }}>
                <span className="tag">{!s.role ? '架构' : (ROLE_LABEL[s.role] ?? s.role)}</span>
                {s.project_id && (
                  <span className="tag" data-testid="spec-project-tag" style={{ background: 'var(--mint)', color: '#16432E' }}>
                    归属 · {projectNames[s.project_id] || '项目'}
                  </span>
                )}
                {s.attempt_count > 1 && <span className="tag">{s.attempt_count} 轮优化</span>}
                <span style={{ marginLeft: 'auto' }}>{fmtLocal(parseUtc(s.created_at))}</span>
              </div>
            </div>
          ))}
        </div>
        {totalPages > 1 && (
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 10, margin: '18px 0 6px' }}>
            <button
              className="btn"
              style={{ padding: '4px 12px', opacity: page <= 1 ? 0.45 : 1, cursor: page <= 1 ? 'default' : 'pointer' }}
              onClick={() => gotoPage(page - 1)}
              disabled={page <= 1}
            >
              上一页
            </button>
            <span style={{ fontSize: 11.5, color: 'var(--muted)' }}>
              第 {page} / {totalPages} 页 · 共 {total} 个方案
            </span>
            <button
              className="btn"
              style={{ padding: '4px 12px', opacity: page >= totalPages ? 0.45 : 1, cursor: page >= totalPages ? 'default' : 'pointer' }}
              onClick={() => gotoPage(page + 1)}
              disabled={page >= totalPages}
            >
              下一页
            </button>
          </div>
        )}
        </>
      )}
    </V4Shell>
  )
}
