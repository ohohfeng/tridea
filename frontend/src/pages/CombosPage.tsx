import { useState, useEffect } from 'react'
import { useNavigate } from 'react-router-dom'
import { Zap, PenLine, ChevronLeft, ChevronRight } from 'lucide-react'
import { ComboCard } from '../components/ComboCard'
import { getCombos, type Combo } from '../services/api'
import { V4Shell } from '../components/V4Shell'

const PAGE_SIZE = 50

const CB_CAT: Record<string, string> = {
  practical: '实用',
  technical: '技术',
  creative: '创意',
  literary: '文学',
}

export function CombosPage() {
  const navigate = useNavigate()
  const [combos, setCombos] = useState<Combo[]>([])

  const [loading, setLoading] = useState(true)
  const [categoryFilter, setCategoryFilter] = useState<string>('')
  const [page, setPage] = useState(1)
  const [total, setTotal] = useState(0)
  const [categoryCounts, setCategoryCounts] = useState<Record<string, number>>({})
  const [comboTypeCounts, setComboTypeCounts] = useState<Record<string, number>>({})
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE))

  // 选中态（修死交互：点卡片高亮）
  const [selectedId, setSelectedId] = useState<string | null>(null)

  const loadData = async (p: number, category?: string) => {
    setLoading(true)
    try {
      const comboRes = await getCombos(p, PAGE_SIZE, 0, category)
      setCombos(comboRes.items)
      setTotal(comboRes.total)
      setCategoryCounts(comboRes.category_counts)
      setComboTypeCounts(comboRes.combo_type_counts)
    } catch (e) {
      console.error(e)
    } finally {
      setLoading(false)
    }
  }

  const goToPage = (p: number) => {
    if (p < 1 || p > totalPages) return
    setPage(p)
    loadData(p, categoryFilter || undefined)
  }

  // 进入页面立即加载
  useEffect(() => {
    setPage(1)
    loadData(1, categoryFilter || undefined)
  }, [categoryFilter])

  // 轮询捕捉后台异步新生成的组合——只在第 1 页时刷新，避免打断用户翻页浏览
  useEffect(() => {
    let lastTotal = -1
    let stableTicks = 0
    const POLL_INTERVAL = 5000
    const MAX_STABLE_TICKS = 12
    let cancelled = false
    let timer = 0

    const poll = async () => {
      if (cancelled) return
      // 用户翻到其他页时，轮询不打断浏览；回到第 1 页会自动恢复刷新
      if (page !== 1) {
        timer = window.setTimeout(poll, POLL_INTERVAL)
        return
      }
      try {
        const comboRes = await getCombos(1, PAGE_SIZE, 0, categoryFilter || undefined)
        if (cancelled) return
        setCombos(comboRes.items)
        setTotal(comboRes.total)
        setCategoryCounts(comboRes.category_counts)
        setComboTypeCounts(comboRes.combo_type_counts)
        if (comboRes.total === lastTotal) {
          stableTicks += 1
        } else {
          lastTotal = comboRes.total
          stableTicks = 0
        }
      } catch (e) {
        console.error(e)
      }
      if (cancelled) return
      if (stableTicks >= MAX_STABLE_TICKS) return
      timer = window.setTimeout(poll, POLL_INTERVAL)
    }

    timer = window.setTimeout(poll, POLL_INTERVAL)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [page, categoryFilter])

  // 窗口重新获得焦点时立即刷新——只在第 1 页时触发，避免打断翻页
  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === 'visible' && page === 1) {
        loadData(1, categoryFilter || undefined)
      }
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
  }, [page, categoryFilter])

  const autoCombos = combos.filter((c) => c.combo_type === 'auto')
  const manualCombos = combos.filter((c) => c.combo_type === 'manual')

  // 「全部分类」计数用全量统计求和，不用 total（total 随筛选变化，会重演 chips 归零）
  const totalCategoryCount = Object.values(categoryCounts).reduce((a, b) => a + b, 0)

  const codeStyle: React.CSSProperties = {
    background: 'var(--surface2)',
    padding: '2px 6px',
    borderRadius: 6,
    fontSize: 11.5,
  }

  return (
    <V4Shell>
      {/* 分类筛选 chips（原型：.chip.soft + data-cfilter） */}
      <div style={{ display: 'flex', gap: 8, margin: '14px 0 4px', flexWrap: 'wrap', alignItems: 'center' }}>
        <span className="text-[12.5px] whitespace-nowrap" style={{ color: 'var(--muted)' }}>{total} 个组合</span>
        <span
          className="chip soft"
          onClick={() => setCategoryFilter('')}
          style={{ cursor: 'pointer', ...(categoryFilter === '' ? { background: 'var(--accent-soft)', color: 'var(--accent-ink)' } : {}) }}
        >
          全部分类 {totalCategoryCount}
        </span>
        {Object.entries(CB_CAT).map(([k, lb]) => (
          <span
            key={k}
            className="chip soft"
            onClick={() => setCategoryFilter(k)}
            style={{ cursor: 'pointer', ...(categoryFilter === k ? { background: 'var(--accent-soft)', color: 'var(--accent-ink)' } : {}) }}
          >
            {lb} {categoryCounts[k] || 0}
          </span>
        ))}
        <span style={{ marginLeft: 'auto', fontSize: 11, color: 'var(--muted)' }}>
          v4 变更：自动扇出已关闭 —— 生成入口见下方「如何生成组合」
        </span>
      </div>

      {/* 如何生成组合（S2 修复：原指引的 `tridea combo create` 在 CLI 中不存在
          —— CLI 只有 task/spec/lineage/insight/work/agent/skill/search 八组；
          组合生成的真实入口是漂流瓶页「融合成 Combo」按钮（POST /api/combos/generate），
          agent 侧同接口直达，无 CLI 包装。改为指引真实路径并提供跳转按钮。） */}
      <div className="note-tip" style={{ margin: '10px 0 16px', display: 'flex', alignItems: 'center', gap: 8 }}>
        <span style={{ flex: 1 }}>
          <b>如何生成组合：</b>去<b>漂流瓶</b>选一张纸条点「融合成 Combo」（会与另一张纸条融合，需先在设置页配置 Chat API Key）；
          外部 agent 直接调 <code style={codeStyle}>POST /api/combos/generate</code>（<code style={codeStyle}>parent_ids</code> 传 ≥2 个 note/combo id）—— CLI 暂无 combo 命令组，组合生成不提供 CLI 包装。
        </span>
        <button className="btn primary" style={{ padding: '5px 12px' }} onClick={() => navigate('/inbox')}>去漂流瓶融合</button>
      </div>

      {/* 融合链路说明块（原型 .note-tip，文案照抄） */}
      <div className="note-tip" style={{ margin: '10px 0 16px' }}>
        <b>融合链路（不变）：</b>写入新笔记 → embedding 找最相似的想法 → 融合成 Combo（评分 + 来源碎片）→ 可再生成 App Spec。评分明细：新颖 / 融合 / 具体 / 扩展 各 25 分。<b>谁在用这份方案：</b>Spec 保存进 tridea 库后，外部 agent（WorkBuddy / Claude Code 等）经 CLI 拉取，在其自己的工作端开工 —— tridea 是<b>方案库 + 进度账本</b>，不自己写代码。
      </div>

      {/* 自动组合 */}
      <div className="mb-6">
        <div className="flex items-center gap-1.5 mb-3" style={{ color: 'var(--muted)', fontSize: 12.5 }}>
          <Zap className="w-3.5 h-3.5" />
          <span>自动组合（{comboTypeCounts.auto ?? 0}）</span>
          <span style={{ fontWeight: 400 }}>—— 由写入触发，v4 默认不自动跑</span>
        </div>
        {loading ? (
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            {Array.from({ length: 4 }).map((_, i) => (
              <div key={i} className="animate-pulse" style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '16px' }}>
                <div className="h-20 rounded" style={{ background: 'var(--surface2)' }} />
              </div>
            ))}
          </div>
        ) : autoCombos.length === 0 ? (
          <span style={{ color: 'var(--muted)', fontSize: 12 }}>（该分类暂无）</span>
        ) : (
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            {autoCombos.map((combo) => (
              <ComboCard
                key={combo.id}
                combo={combo}
                selected={selectedId === combo.id}
                onSelect={(id) => setSelectedId((cur) => (cur === id ? null : id))}
                onSpec={(id) => navigate(`/recommend?from_combo=${id}`)}
              />
            ))}
          </div>
        )}
      </div>

      {/* 手动组合（无数据整段不渲染） */}
      {manualCombos.length > 0 && (
        <div className="mb-6">
          <div className="flex items-center gap-1.5 mb-3" style={{ color: 'var(--muted)', fontSize: 12.5 }}>
            <PenLine className="w-3.5 h-3.5" />
            <span>手动组合（{comboTypeCounts.manual ?? 0}）</span>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            {manualCombos.map((combo) => (
              <ComboCard
                key={combo.id}
                combo={combo}
                selected={selectedId === combo.id}
                onSelect={(id) => setSelectedId((cur) => (cur === id ? null : id))}
                onSpec={(id) => navigate(`/recommend?from_combo=${id}`)}
              />
            ))}
          </div>
        </div>
      )}

      {/* App Spec 独立放在 /specs，组合页保留简短入口，避免方案全文拉长列表。
          详情页提供完整原文，此处仅作导航。 */}
      <div className="note-tip" style={{ margin: '10px 0 16px', display: 'flex', alignItems: 'center', gap: 8 }}>
        <span style={{ flex: 1 }}>
          <b>想看推荐方案（App Spec）？</b>已移到独立页面——列表带可行性评分与摘要，点卡片看完整原文。
        </span>
        <button className="btn primary" style={{ padding: '5px 12px' }} onClick={() => navigate('/specs')}>前往 App Spec</button>
      </div>

      {totalPages > 1 && (
        <div className="flex items-center justify-center gap-3 mt-8">
          <button
            onClick={() => goToPage(page - 1)}
            disabled={page <= 1}
            className="btn disabled:opacity-30 disabled:cursor-not-allowed"
          >
            <ChevronLeft className="w-4 h-4" />
            上一页
          </button>
          <span className="text-sm" style={{ color: 'var(--muted)' }}>
            {page} / {totalPages}
          </span>
          <button
            onClick={() => goToPage(page + 1)}
            disabled={page >= totalPages}
            className="btn disabled:opacity-30 disabled:cursor-not-allowed"
          >
            下一页
            <ChevronRight className="w-4 h-4" />
          </button>
        </div>
      )}
    </V4Shell>
  )
}
