import { useState } from 'react'
import { Trash2, Clock, User, Pencil, Check, X } from 'lucide-react'
import type { Note } from '../services/api'
import { parseUtc, fmtLocal } from '../services/date'
import Markdown from './Markdown'

interface NoteCardProps {
  note: Note
  onSelect?: (id: string) => void
  onDelete?: (id: string) => void
  onUpdate?: (id: string, data: { content: string }) => void
  selected?: boolean
  /** WS-T2：正文上方的机读徽标（问题纸条的 问题 + 状态 chip；普通纸条不传 = 不渲染） */
  headerChips?: React.ReactNode
  /** WS-T2：元信息行额外附加的项目名（问题纸条用；未归属传 '未知名项目'） */
  footerMeta?: string | null
}

export function NoteCard({ note, onSelect, onDelete, onUpdate, selected, headerChips, footerMeta }: NoteCardProps) {
  const [editing, setEditing] = useState(false)
  const [editContent, setEditContent] = useState(note.content)

  const handleEdit = () => {
    setEditContent(note.content)
    setEditing(true)
  }

  const handleCancel = () => {
    setEditing(false)
    setEditContent(note.content)
  }

  const handleConfirm = () => {
    if (editContent.trim() && editContent !== note.content) {
      onUpdate?.(note.id, { content: editContent.trim() })
    }
    setEditing(false)
  }

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      handleConfirm()
    }
    if (e.key === 'Escape') {
      handleCancel()
    }
  }

  return (
    <div
      onClick={() => !editing && onSelect?.(note.id)}
      className={`card rise group cursor-pointer`}
      style={selected ? { boxShadow: 'var(--shadow-lg)', borderColor: 'var(--accent)' } : undefined}
    >
      {editing ? (
        <textarea
          value={editContent}
          onChange={(e) => setEditContent(e.target.value)}
          onKeyDown={handleKeyDown}
          className="inp resize-none mb-3"
          rows={4}
          autoFocus
          onClick={(e) => e.stopPropagation()}
        />
      ) : (
        <>
          {/* WS-T2：问题纸条的身份/状态 chip 行（普通纸条不渲染，卡片头部形态与改动前一致）。
             复用 .chip 体系（V4Shell 的公共类），不新造样式。 */}
          {headerChips && (
            <div className="task-meta" data-nosel style={{ marginTop: 0, marginBottom: 7 }}>
              {headerChips}
            </div>
          )}
          {/* 纸条正文按 Markdown 渲染，支持粗体与行内代码；编辑态仍是 textarea 原文 */}
          <Markdown compact className="t-text mb-3">{note.content}</Markdown>
        </>
      )}

      {/* 窄视口（卡 05899e6c）：左组可收缩、右组（标签+悬停按钮）不压缩，元信息行不再撑破卡片 */}
      <div className="flex items-center justify-between t-muted gap-2" style={{ fontSize: 11.5 }}>
        <div className="flex items-center gap-3 min-w-0">
          <span className="flex items-center gap-1">
            <User className="w-3 h-3" />
            {note.author}
          </span>
          <span className="flex items-center gap-1">
            <Clock className="w-3 h-3" />
            {fmtLocal(parseUtc(note.created_at)).slice(0, 10)}
          </span>
          {/* WS-T2：问题纸条的项目名（按项目累计的卡片级落点）。放在时间戳之后，
              不抢占 author/时间两个既有位置。 */}
          {footerMeta && (
            <span className="flex items-center gap-1 min-w-0 truncate" title={footerMeta} style={{ color: 'var(--accent-ink)' }}>
              {footerMeta}
            </span>
          )}
        </div>

        <div className="flex items-center gap-1 shrink-0">
          {note.tags.length > 0 && (
            <div className="flex gap-1 overflow-hidden">
              {note.tags.slice(0, 3).map((tag) => (
                <span key={tag} className="tag">
                  {tag}
                </span>
              ))}
            </div>
          )}

          {editing ? (
            <div className="flex gap-1 ml-2">
              <button
                onClick={(e) => { e.stopPropagation(); handleConfirm() }}
                className="p-1 t-muted transition-colors"
                title="保存"
              >
                <Check className="w-3.5 h-3.5" />
              </button>
              <button
                onClick={(e) => { e.stopPropagation(); handleCancel() }}
                className="p-1 t-muted transition-colors"
                title="取消"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          ) : (
            <>
              {onUpdate && (
                <button
                  onClick={(e) => { e.stopPropagation(); handleEdit() }}
                  className="opacity-0 group-hover:opacity-100 transition-opacity p-1 t-muted"
                  title="编辑"
                >
                  <Pencil className="w-3.5 h-3.5" />
                </button>
              )}
              {onDelete && (
                <button
                  onClick={(e) => { e.stopPropagation(); onDelete(note.id) }}
                  className="opacity-0 group-hover:opacity-100 transition-opacity p-1 t-muted"
                  title="删除"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  )
}
