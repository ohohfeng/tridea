import { useState } from 'react'
import { createNote, createTask } from '../services/api'

/**
 * 快速捕获弹层（Ctrl+K / 顶栏「＋ 快速捕获」共用）。
 *
 * 与 Inbox 的「✍ 写纸条」卡片同源：都调 createNote()，可选同时落一条 Task。
 * 之所以抽成独立组件而不是复用 Inbox 卡片，是因为这里是覆盖式弹层（含遮罩、
 * Esc 关闭、焦点管理），与卡片是两套交互形态；共用的是同一份 api 与字段语义。
 *
 * 背景：此前顶栏按钮是 `alert('待接线')` 的死按钮 —— 原型里它是全局入口，
 * 点开无反应属于可见断点，本组件把它接上。
 */

const PRIORITY_LABELS = ['P0 紧急', 'P1 高', 'P2 中', 'P3 低'] as const

interface Project {
  id: string
  name: string
}

interface Props {
  open: boolean
  projects: Project[]
  /** 保存成功后的回调（父级可用来刷新计数徽标） */
  onSaved?: () => void
  onClose: () => void
}

export function QuickCapture({ open, projects, onSaved, onClose }: Props) {
  const [text, setText] = useState('')
  const [alsoTask, setAlsoTask] = useState(false)
  const [projectId, setProjectId] = useState('')
  const [priority, setPriority] = useState<(typeof PRIORITY_LABELS)[number]>('P2 中')
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState('')

  if (!open) return null

  const reset = () => {
    setText('')
    setAlsoTask(false)
    setProjectId('')
    setPriority('P2 中')
    setErr('')
  }

  const close = () => {
    reset()
    onClose()
  }

  const save = async () => {
    const content = text.trim()
    if (!content) {
      setErr('先写点什么再保存')
      return
    }
    setSaving(true)
    setErr('')
    try {
      const note = await createNote(content)
      if (alsoTask) {
        await createTask({
          title: content.slice(0, 120),
          project_id: projectId || null,
          priority: PRIORITY_LABELS.indexOf(priority),
          source: `note:${note.id}`,
        })
      }
      onSaved?.()
      close()
    } catch (e: any) {
      setErr(e?.response?.data?.detail || e?.message || '保存失败')
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <style>{`
        .qc-mask{position:fixed;inset:0;z-index:60;background:rgba(20,16,24,.34);
          display:flex;align-items:flex-start;justify-content:center;padding-top:13vh;backdrop-filter:blur(2px)}
        .qc-panel{width:min(560px,92vw);background:var(--surface-overlay);border:1px solid var(--border);
          border-radius:var(--radius);box-shadow:var(--shadow-lg);overflow:hidden;animation:v4rise .22s ease both}
        .qc-hd{display:flex;align-items:center;gap:8px;padding:13px 16px;border-bottom:1px solid var(--border);
          font-size:13px;font-weight:650;color:var(--text)}
        .qc-hd .k{margin-left:auto;font-size:10.5px;color:var(--muted);font-weight:500}
        .qc-bd{padding:14px 16px}
        .qc-ta{width:100%;min-height:104px;resize:vertical;border:1px solid var(--border2);border-radius:var(--radius-sm);
          background:var(--surface2);color:var(--text);padding:10px 12px;font-size:13px;line-height:1.65;
          font-family:inherit;outline:none}
        .qc-ta:focus{border-color:var(--accent)}
        .qc-ta::placeholder{color:var(--muted)}
        .qc-row{display:flex;align-items:center;gap:9px;flex-wrap:wrap;margin-top:11px;
          font-size:12px;color:var(--muted)}
        .qc-row label{display:inline-flex;align-items:center;gap:6px;cursor:pointer;user-select:none}
        .qc-ft{display:flex;align-items:center;gap:9px;padding:12px 16px;border-top:1px solid var(--border)}
        .qc-err{margin-top:9px;font-size:11.5px;color:var(--danger)}
      `}</style>

      <div
        className="qc-mask"
        onClick={(e) => {
          if (e.target === e.currentTarget) close()
        }}
        onKeyDown={(e) => {
          if (e.key === 'Escape') close()
        }}
      >
        <div className="qc-panel" role="dialog" aria-modal="true" aria-label="快速捕获">
          <div className="qc-hd">
            <span>＋ 快速捕获</span>
            <span className="k">Esc 关闭</span>
          </div>

          <div className="qc-bd">
            <textarea
              className="qc-ta"
              autoFocus
              value={text}
              maxLength={2000}
              placeholder="随手记一个想法……（保存后进入漂流瓶，可被组合/建议复用）"
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
                  e.preventDefault()
                  void save()
                }
              }}
            />

            <div className="qc-row">
              <label>
                <input type="checkbox" checked={alsoTask} onChange={(e) => setAlsoTask(e.target.checked)} />
                同时存为任务（默认关）
              </label>
              {alsoTask && (
                <>
                  <select
                    className="inp"
                    style={{ fontSize: 11.5, padding: '4px 7px' }}
                    value={projectId}
                    onChange={(e) => setProjectId(e.target.value)}
                  >
                    <option value="">未归类</option>
                    {projects.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name}
                      </option>
                    ))}
                  </select>
                  <select
                    className="inp"
                    style={{ fontSize: 11.5, padding: '4px 7px' }}
                    value={priority}
                    onChange={(e) => setPriority(e.target.value as (typeof PRIORITY_LABELS)[number])}
                  >
                    {PRIORITY_LABELS.map((p) => (
                      <option key={p} value={p}>
                        {p}
                      </option>
                    ))}
                  </select>
                </>
              )}
            </div>

            {err && <div className="qc-err">{err}</div>}
          </div>

          <div className="qc-ft">
            <span style={{ fontSize: 11, color: 'var(--muted)' }}>Ctrl/Cmd + Enter 保存</span>
            <span style={{ flex: 1 }} />
            <button className="btn ghost" onClick={close}>
              取消
            </button>
            <button className="btn primary" disabled={saving} onClick={() => void save()}>
              {saving ? '保存中…' : '保存'}
            </button>
          </div>
        </div>
      </div>
    </>
  )
}
