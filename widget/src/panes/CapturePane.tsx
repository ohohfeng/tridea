/**
 * 速记 Tab —— 对齐原型 pane1（cap-input / cap-hint / cap-foot / cap-recent）。
 *
 * 有意偏离原型（老板 2026-09-20）：cap-hint 里那排行内语法图例
 * （`#项目名` / `-P0~P3` / `@明天` / `#想法`）**已移除** —— 主界面漂流瓶早就不要求这些参数，
 * 两端口径不一致；笔记内容里项目/优先级/期限应由 AI 事后判断，不该让人写纸条时手打记号。
 * 后续（同一天，老板拍板②）：`src/parse.ts` 那套记号解析**整体删除** —— 「存为任务」只存裸标题，
 * 项目/优先级/期限一律事后在任务板调或由 AI 判断。故这里既没有图例、也没有解析。
 */
import { useEffect, useRef } from 'react'
import { IconNote, IconTask } from '../icons'

export interface RecentItem {
  kind: 'note' | 'task'
  text: string
  time: string
}

interface Props {
  active: boolean
  recent: RecentItem[]
  busy: boolean
  onSave: (asTask: boolean) => void
}

export default function CapturePane({ active, recent, busy, onSave }: Props) {
  /* 输入框自适应高度，最多 8 行、超出后内部滚动（老板 2026-09-19 反馈：写多了还只显示一行）。
     高度用 border-box 计算：全局 *{box-sizing:border-box}，直接设 scrollHeight 会被边框吃掉 3px。 */
  const taRef = useRef<HTMLTextAreaElement | null>(null)
  const autoGrow = () => {
    const el = taRef.current
    if (!el) return
    const cs = getComputedStyle(el)
    const line = parseFloat(cs.lineHeight) || 19.5
    const padY = parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom)
    const borY = parseFloat(cs.borderTopWidth) + parseFloat(cs.borderBottomWidth)
    const max = line * 8 + padY + borY
    el.style.height = 'auto'
    const need = el.scrollHeight + borY
    el.style.height = Math.min(need, max) + 'px'
    el.style.overflowY = need > max + 1 ? 'auto' : 'hidden'
  }
  useEffect(() => { autoGrow() }, [])
  useEffect(() => {
    /* 存盘后 App 会清空 value 并派发一次 input 事件（见 App.tsx save()）→ 高度跟着复位到 1 行 */
    const el = taRef.current
    if (el) el.addEventListener('input', autoGrow)
    return () => { if (el) el.removeEventListener('input', autoGrow) }
  }, [])

  return (
    <div className={'tabpane' + (active ? ' on' : '')} data-pane="cap">
      <textarea
        ref={taRef}
        className="cap-input"
        id="capInput"
        rows={1}
        placeholder="突然想到要做什么？先记下来…"
        autoComplete="off"
        spellCheck={false}
        onKeyDown={(e) => {
          /* Enter 存为纸条（老板 2026-09-20 修正：默认存纸条，贴合漂流瓶主页；存任务点「存为任务」按钮），Shift+Enter 换行 */
          if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); onSave(false) }
        }}
      />
      <div className="cap-hint">
        Enter 存为纸条　Shift+Enter 换行（最多 8 行）
      </div>
      <div className="cap-foot">
        <button className="cap-btn" disabled={busy} onClick={() => onSave(false)}>存为纸条（Inbox）</button>
        <button className="cap-btn primary" disabled={busy} onClick={() => onSave(true)}>存为任务</button>
      </div>
      <div className="cap-recent">
        <div className="rtitle">最近捕获</div>
        <div id="capRecent">
          {recent.length === 0 ? (
            <div style={{ fontSize: 11, color: 'var(--muted)', padding: '2px 0' }}>暂无 —— 上面输入框回车即存</div>
          ) : (
            recent.map((r, i) => (
              <div className="ritem" key={`${r.text}-${i}`}>
                <span
                  className="k"
                  style={{
                    background: r.kind === 'note' ? 'var(--lemon)' : 'var(--accent)',
                    color: r.kind === 'note' ? '#8A7420' : '#fff',
                  }}
                >
                  {r.kind === 'note' ? <IconNote size={9} /> : <IconTask size={9} />}
                </span>
                <span className="tx">{r.text}</span>
                <span className="tm">{r.time}</span>
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  )
}