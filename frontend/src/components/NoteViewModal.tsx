import { useEffect } from 'react'
import { X } from 'lucide-react'
import Markdown from './Markdown'
import { parseUtc } from '../services/date'
import type { Note } from '../services/api'

/**
 * 纸条全文只读弹窗。
 *
 * 为什么不内联展开：漂流瓶列表是 CSS 多栏，一张卡片变长会把它那一列后面的卡片整体顶开——
 * 「展开原文」等于顺手改了别人的布局。弹窗独立成层（z 60，与 DoneNoteModal 同壳），
 * 不动列表一个像素。
 *
 * 只读组件：内容一律走块级 <Markdown>（列表/表格/代码块完整渲染），列表页那份是行内预览版。
 */
export function NoteViewModal({ note, onClose }: { note: Note; onClose: () => void }) {
  // Esc 关闭（与 DoneNoteModal / LineageNoteModal 一致）
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  const pad = (n: number) => String(n).padStart(2, '0')
  const d = parseUtc(note.created_at)
  const stamp = isNaN(d.getTime())
    ? ''
    : `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`

  return (
    <div
      onClick={onClose}
      style={{
        position: 'fixed', inset: 0, background: 'rgba(20,16,26,.42)', zIndex: 60,
        display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 20,
      }}
    >
      <div
        className="card"
        onClick={(e) => e.stopPropagation()}
        style={{
          width: '100%', maxWidth: 640, background: 'var(--surface-overlay)',
          border: '1px solid var(--border)', borderRadius: 'var(--radius)', overflow: 'hidden',
          display: 'flex', flexDirection: 'column', maxHeight: '82vh',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10, padding: '16px 20px 8px' }}>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ fontSize: 15, fontWeight: 650, color: 'var(--text)' }}>纸条全文</div>
            <div style={{ marginTop: 3, fontSize: 11.5, color: 'var(--muted)' }}>
              {stamp}
              {(note.tags || []).length > 0 && <span>　{(note.tags || []).map((t) => `#${t}`).join(' ')}</span>}
            </div>
          </div>
          <button aria-label="关闭" className="btn" onClick={onClose} style={{ padding: '4px 8px' }}>
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
        {/* 正文可滚：长纸条（实测有 35 行的）不撑破视口 */}
        <div style={{ padding: '4px 20px 8px', overflowY: 'auto', fontSize: 13.2, color: 'var(--text)' }}>
          <Markdown compact>{note.content}</Markdown>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', padding: '8px 20px 16px' }}>
          <div style={{ flex: 1 }} />
          <span style={{ fontSize: 11, color: 'var(--muted)' }}>Esc 关闭</span>
        </div>
      </div>
    </div>
  )
}
