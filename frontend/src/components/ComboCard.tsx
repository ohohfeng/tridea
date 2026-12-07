import type { Combo } from '../services/api'
import { parseUtc, fmtLocal } from '../services/date'

interface ComboCardProps {
  combo: Combo
  onSelect?: (id: string) => void
  selected?: boolean
  onSpec?: (id: string) => void
}

const categoryLabels: Record<string, string> = {
  practical: '实用',
  technical: '技术',
  creative: '创意',
  literary: '文学',
}

const breakdownLabels: Record<string, string> = {
  novelty: '新颖',
  fusion_depth: '融合',
  specificity: '具体',
  extensibility: '扩展',
}

export function ComboCard({ combo, onSelect, selected, onSpec }: ComboCardProps) {
  const breakdown = combo.score_breakdown || {}

  return (
    <div
      onClick={() => onSelect?.(combo.id)}
      className="card rise cursor-pointer"
      style={selected ? { boxShadow: 'var(--shadow-lg)', borderColor: 'var(--accent)' } : undefined}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <span className="chip soft" style={{ background: 'var(--taro)', color: '#40264F' }}>
          Lv.{combo.combo_level}
        </span>
        <span style={{ marginLeft: 'auto', fontSize: 11.5, fontWeight: 700, color: 'var(--warn-ink)' }}>
          ★ {(combo.value_score * 100).toFixed(0)}%
        </span>
        {combo.score_version >= 2 && (
          <span className="chip soft" title="按 v2 统一标尺校准">v2</span>
        )}
        <span
          style={{ display: 'inline-block', width: 44, height: 4, borderRadius: 4, background: 'var(--border)' }}
          title="实用度"
        >
          <span
            style={{
              display: 'block',
              height: 4,
              borderRadius: 4,
              background: 'var(--mint)',
              width: `${(combo.practicality_score ?? 0.5) * 100}%`,
            }}
          />
        </span>
      </div>

      <div style={{ fontSize: 12.8, lineHeight: 1.68, marginTop: 9 }}>{combo.content}</div>

      {/* 评分明细（原型 .evidence / .ev 类，深字浅底，随主题走） */}
      {Object.keys(breakdown).length > 0 && (
        <div className="evidence">
          {Object.entries(breakdown).map(([key, val]) => (
            <span key={key} className="ev">
              {breakdownLabels[key] || key}: {((val as number) / 0.25 * 100).toFixed(0)}%
            </span>
          ))}
        </div>
      )}

      {/* 底部元信息（原型 .task-meta / .tag 类） */}
      <div className="task-meta">
        <span className="tag">{combo.source}</span>
        <span className="tag">{categoryLabels[combo.category] || combo.category}</span>
        {(combo.tags || []).slice(0, 3).map((t) => (
          <span key={t} className="tag">#{t}</span>
        ))}
        {/* 原型这里是 c.created_at（假数据本身就是 'YYYY-MM-DD HH:mm'）；
            真实 API 返回的是完整 ISO（如 2026-09-10T08:28:22.455678），
            直接渲染会把元信息行撑得很长并折行 —— 故按本地时区格式化为同款短格式。 */}
        <span style={{ marginLeft: 'auto' }}>源自 {combo.parent_ids.length} 个碎片 · {fmtLocal(parseUtc(combo.created_at))}</span>
      </div>

      <div style={{ marginTop: 10, display: 'flex', gap: 8 }}>
        <button
          className="btn"
          onClick={(e) => {
            e.stopPropagation()
            onSpec?.(combo.id)
          }}
        >
          生成为 App Spec
        </button>
      </div>
    </div>
  )
}
