import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { Key, Check } from 'lucide-react'
import {
  clearWriteToken,
  consumeWriteAuthRequired,
  hasWriteToken,
  setWriteToken,
  subscribeWriteAuthRequired,
  subscribeWriteToken,
} from '../services/api'

/**
 * T-58 写操作令牌的**全局提示条** —— 「门锁了，钥匙孔在哪」的现场指引。
 *
 * 三态（`data-state`，供 DOM 断言机械可分）：
 *   - `none`     ：未存令牌、也没发生过写鉴权失败 ⇒ **不渲染任何节点**（今天就是这一态，
 *                  页面上多一个像素都没有 ⇒ 与改动前逐像素一致）；
 *   - `stored`   ：本机已存令牌 ⇒ 一条细状态条（**只显示"已配置"，不回显值**）+ 清除入口；
 *   - `required` ：刚有写操作被 401 拒绝 ⇒ 醒目条：说清「服务端要求令牌」+ 当场粘贴入口
 *                  + 去「设置 → 写操作令牌」的链接。**绝不只说"失败"**。
 *
 * 为什么要有全局条而不是只在设置页做入口：401 打在**任何一个写操作**上（完成任务、处置建议、
 * 改项目…），而用户当时不在设置页。错误文案本身已经由 `api.ts` 换成可自救的中文（既有页面
 * 读 `detail` 就能显示），这条则是把「入口」也一并递到眼前。
 */
export function WriteTokenGate() {
  const [stored, setStored] = useState(() => hasWriteToken())
  const [required, setRequired] = useState(() => consumeWriteAuthRequired())
  const [draft, setDraft] = useState('')
  const [show, setShow] = useState(false)
  const [feedback, setFeedback] = useState<'saved' | 'save-error' | 'clear-error' | null>(null)

  useEffect(() => subscribeWriteToken(() => {
    setStored(hasWriteToken())
    setFeedback(null)
  }), [])
  useEffect(
    () =>
      subscribeWriteAuthRequired(() => {
        consumeWriteAuthRequired()
        setRequired(true)
        setFeedback(null)
      }),
    [],
  )

  if (!stored && !required) return null

  const state = required ? 'required' : 'stored'

  return (
    <div
      className="wgate"
      data-testid="write-token-gate"
      data-state={state}
      data-token-stored={stored ? 'yes' : 'no'}
    >
      <style>{`
        .wgate{margin-bottom:14px;border-radius:12px;font-size:12.5px;line-height:1.6;
          border:1px solid var(--border2);background:var(--surface2);padding:9px 13px;
          display:flex;align-items:center;gap:9px;flex-wrap:wrap;color:var(--text)}
        .wgate.warn{border-color:var(--danger);background:rgba(232,144,124,.12)}
        .wgate b{font-weight:700}
        .wgate code{background:var(--surface);padding:1px 5px;border-radius:6px;
          font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11.5px}
        .wgate .wbody{flex:1 1 260px;min-width:0}
        .wgate .wsub{color:var(--muted);font-size:11.5px;margin-top:2px}
        .wgate .wrow{display:flex;align-items:center;gap:6px;flex-wrap:wrap;min-width:0}
        .wgate input{background:var(--surface);border:1px solid var(--control-border,var(--border2));color:var(--text);
          border-radius:9px;padding:6px 10px;font-size:12.5px;width:220px;max-width:100%;
          font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
        .wgate input:focus{outline:none;border-color:var(--accent)}
        .wgate button{padding:6px 12px;border-radius:9px;font-size:12px;cursor:pointer;
          border:1px solid var(--border2);background:var(--surface);color:var(--text);white-space:nowrap}
        .wgate button:disabled{opacity:.45;cursor:not-allowed}
        .wgate button.pri{background:var(--action-bg,var(--accent));border-color:var(--action-bg,var(--accent));
          color:var(--action-text,#fff);font-weight:600}
        .wgate a{color:var(--accent-ink,var(--text));font-weight:600;text-decoration:underline}
        .wgate .wlocal{color:var(--text);font-weight:600;display:inline-flex;align-items:center;gap:5px}
        .wgate .werror{color:var(--danger-ink,var(--danger))}
      `}</style>

      {/* 已存令牌：细状态条（只显示状态，不显示值） */}
      {!required && stored && (
        <>
          <span className="wlocal" data-testid="write-token-status">
            <Key size={13} /> 写令牌已存本机
          </span>
          <span className="wsub">本机保存不代表服务端已验证。</span>
          <span style={{ marginLeft: 'auto', display: 'flex', gap: 6, alignItems: 'center' }}>
            <Link to="/settings#write-token">查看 / 更换</Link>
            <button
              data-testid="write-token-gate-clear"
              onClick={() => {
                if (!clearWriteToken()) setFeedback('clear-error')
              }}
            >
              清除
            </button>
          </span>
        </>
      )}

      {/* 写操作被 401 拒绝：可自救提示（原始诉求：别只说"失败"） */}
      {required && (
        <>
          <div className="wbody">
            <b>服务端要求写操作令牌</b>：本次写入被拒绝（<code>401</code>）。
            <div className="wsub">请保存或更换本机令牌，再重试。读取不受影响。</div>
          </div>
          <div className="wrow">
            <input
              data-testid="write-token-gate-input"
              type={show ? 'text' : 'password'}
              value={draft}
              autoComplete="off"
              spellCheck={false}
              placeholder="粘贴写令牌"
              onChange={(e) => setDraft(e.target.value)}
            />
            <button onClick={() => setShow((v) => !v)} title="临时显示 / 隐藏">
              {show ? '隐藏' : '显示'}
            </button>
            <button
              className="pri"
              data-testid="write-token-gate-save"
              disabled={!draft.trim()}
              onClick={() => {
                if (!setWriteToken(draft)) {
                  setFeedback('save-error')
                  return
                }
                setDraft('')
                setShow(false)
                setRequired(false)
                setFeedback('saved')
              }}
            >
              保存
            </button>
            <Link to="/settings#write-token">去设置页</Link>
            <button data-testid="write-token-gate-dismiss" onClick={() => setRequired(false)}>
              关闭
            </button>
          </div>
        </>
      )}
      {feedback === 'saved' && (
        <div className="wsub wlocal" role="status" data-testid="write-token-gate-saved">
          <Check size={13} /> 仅保存到本机浏览器，未向服务端验证。请重试原写操作。
        </div>
      )}
      {feedback === 'save-error' && <div className="werror" role="alert">本机浏览器未能保存令牌，输入仍在，请重试。</div>}
      {feedback === 'clear-error' && <div className="werror" role="alert">未能清除本机令牌，请重试。</div>}
    </div>
  )
}
