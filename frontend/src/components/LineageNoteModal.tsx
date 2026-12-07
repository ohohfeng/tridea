import { useEffect, useRef, useState } from 'react'
import { Loader2 } from 'lucide-react'

/** 谱系写操作「必填理由」模态 —— 结构与 DoneNoteModal 同款（项目铁律：note 不可为空）。

 * 谱系 / revive / fork / merge 三个写动作都要求带理由（后端空 note 直接 422），
 * 故统一走本模态收集理由，禁止 window.prompt，也禁止硬编码理由字符串。
 * onSubmit 返回 Promise：成功（落库）后调用方关闭模态并刷新画布。
 */
export function LineageNoteModal({
  title,
  desc,
  placeholder,
  submitLabel = '确认',
  required = true,
  hint,
  onClose,
  onSubmit,
}: {
  /** 标题，如「复活此分支（必填理由）」 */
  title: string
  /** 副标题说明，展示在标题下方 */
  desc?: string
  placeholder?: string
  submitLabel?: string
  /** 是否必填（默认 true，保持谱系三处写入行为不变）；建议忽略/采纳传 false（理由可空白） */
  required?: boolean
  /** 底部提示文案（可选，覆盖默认） */
  hint?: string
  onClose: () => void
  /** 提交理由（已 trim）；需自行落库，失败抛错会被本组件接住并展示 */
  onSubmit: (note: string) => Promise<void>
}) {
  const [note, setNote] = useState('')
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const ref = useRef<HTMLTextAreaElement | null>(null)

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [busy, onClose])

  // 直接读输入框当前值，避免 Ctrl+Enter 时 state 未提交导致的「已填却判空」假拒绝
  const submit = async (value: string) => {
    const v = (value ?? '').trim()
    if (!v && required) {
      setErr('理由不能为空 —— 空备注会被服务端拒绝')
      return
    }
    setBusy(true)
    setErr(null)
    try {
      await onSubmit(v)
      onClose()
    } catch (e: any) {
      const d = e?.response?.data?.detail
      setErr(typeof d === 'string' ? d : e?.message || '网络异常，请稍后重试')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div
      onClick={() => {
        if (!busy) onClose()
      }}
      style={{
        position: 'fixed', inset: 0, background: 'rgba(20,16,26,.42)', zIndex: 60,
        display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 20,
      }}
    >
      <div
        className="card"
        onClick={(e) => e.stopPropagation()}
        style={{
          width: '100%', maxWidth: 460, background: 'var(--surface-overlay)',
          border: '1px solid var(--border)', borderRadius: 'var(--radius)', overflow: 'hidden',
        }}
      >
        <div style={{ padding: '18px 20px 4px', fontSize: 15, fontWeight: 650, color: 'var(--text)' }}>{title}</div>
        {desc && <div style={{ padding: '0 20px', fontSize: 12, color: 'var(--muted)' }}>{desc}</div>}
        <div style={{ padding: '12px 20px 0' }}>
          <textarea
            autoFocus
            ref={ref}
            rows={3}
            value={note}
            onChange={(e) => {
              setNote(e.target.value)
              if (err) setErr(null)
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) submit(ref.current?.value ?? note)
            }}
            placeholder={placeholder ?? '写清决策理由（与人工 / agent 同规则）'}
            style={{
              width: '100%', fontSize: 13.5, lineHeight: 1.6, fontFamily: 'inherit', padding: 10,
              borderRadius: 10, resize: 'vertical',
              border: '1px solid ' + (err ? 'var(--danger)' : 'var(--border2)'),
              background: 'var(--surface2)', color: 'var(--text)',
            }}
          />
        </div>
        <div style={{ padding: '8px 20px 0', fontSize: 11, color: 'var(--muted)' }}>
          {hint ?? (required
            ? '理由会作为决策谱系节点的 note 落库 —— 空备注 = 拒绝提交'
            : '理由可留空（空则不写备注）；留空后按默认语义落库')}
        </div>
        {err && <div style={{ padding: '8px 20px 0', fontSize: 12, color: 'var(--danger)' }}>{err}</div>}
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '14px 20px 18px' }}>
          <button className="btn primary" onClick={() => submit(ref.current?.value ?? note)} disabled={busy}>
            {busy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : null} {submitLabel}
          </button>
          <button className="btn" disabled={busy} onClick={onClose}>取消</button>
          <div style={{ flex: 1 }} />
          <span style={{ fontSize: 11, color: 'var(--muted)' }}>Ctrl+Enter 确认 · Esc 取消</span>
        </div>
      </div>
    </div>
  )
}
