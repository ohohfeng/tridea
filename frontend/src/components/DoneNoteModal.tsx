import { useEffect, useRef, useState, type CSSProperties } from 'react'
import { Loader2 } from 'lucide-react'
import { CHECK_METHODS, CHECK_METHOD_LABEL, doneTask, type CheckMethod, type Task, type TaskDoneBody } from '../services/api'
import { getOperator } from '../services/api'

/** 完成备注（必填）模态 —— 原型 v4-ui 的 doneMask。
 *
 * 项目铁律（原型 interactions.js confirmDone）：完成必须带 note，空标记被拒绝；
 * note 同时是**决策谱系的决策理由**，所以这是全站唯一的完成入口。
 * 任务板（T-36）与今日页共用本组件，避免两处规则漂移导致谱系里混入噪声。
 *
 * T-54（2026-09-22）：补完成凭据（复核人 / 复核方法 / 复核证据）。
 * 服务端 `POST /api/tasks/{id}/done` 早就支持这三个字段，CLI 也接了，只有 UI 没接 ——
 * 一旦 `TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK` 打开，UI 点「完成」会被 422 挡住，
 * 而用户无从填写被缺的东西（本组件是唯一完成入口，所以补在这里才补得全）。
 *
 * 三条口径（与后端 `api/tasks_ext.py` 对齐）：
 * 1. **软路径**：三项都不填也能提交（默认开关关）—— 服务端只在账本记 `unchecked: true`，
 *    卡面记「未复核」。所以这里不做任何前端硬拦。
 * 2. **同源**（复核人 == 实现者）**不硬拦**：服务端判据是 `owner_hint or by`
 *    （`tasks_ext.py:526`），这里镜像同一判据只用于**提示** + 提交时把原因写清；
 *    留痕由服务端负责（activity.detail.same_source_check），前端**不另造标记**
 *    （多一套语法 = 迟早与账本分叉）。刻意**不做**「同源必须勾选确认」——
 *    那本身就是一种硬拦，与服务端的软规则口径冲突。
 * 3. **422 必须看得见**：服务端 detail 原样呈现（见 errText），含 pydantic 的数组形态
 *    （那种以前会退化成"Request failed with status code 422"，等于没说）。
 */

/**
 * 本入口的 actor —— **卡 ca1e750a ①（2026-10-05）**：
 *
 * 若把 `by` 硬编码为 `'human'`，它可能与 `checked_by` 相等：
 * 按 P-02 的「实现者集合任一相等即拒」判据，这会导致完成请求被拒。
 * UI 必须提交本机操作者，避免完成入口因固定身份触发 422。
 *
 * 修后：读**本机操作者**（设置页里配的那个，与项目端点的 `X-Actor` 同源），
 * 未配置时回落到 `human`（保持老行为，不把"没配"变成"不能写"）。
 *
 * ⚠️ 为什么不是"读 `X-Actor` 头"：任务端点的身份通道是 body 的 `by`（规程 P1d，
 * 那个头对任务端点无效）。这里做的是**让 body 的 `by` 拿到真实操作者**。
 */
function modalActor(): string {
  return getOperator() || 'human'
}

/** 实现者判据镜像（服务端 `implementer = owner_hint or by`）——**只用于提示**，不改提交内容。 */
const implementerOf = (t: Task) => t.owner_hint || modalActor()

/**
 * 错误文案：把服务端 detail 变成人能读的一句话。
 * FastAPI 的 422 有两种形态：`detail: str`（业务校验，本项目多为中文）与
 * `detail: [{loc, msg, type}]`（pydantic 校验，如未知字段 / 类型不符）——
 * 后者以前会掉进 `e.message` 的分支，用户只看到 "Request failed with status code 422"。
 */
function errText(e: any): string {
  const d = e?.response?.data?.detail
  if (typeof d === 'string' && d.trim()) return d
  if (Array.isArray(d) && d.length) {
    const first: any = d[0]
    const loc = Array.isArray(first?.loc)
      ? first.loc.filter((x: any) => x !== 'body' && x !== 'query').join('.')
      : ''
    const msg = first?.msg || '请求被拒绝'
    return loc ? `${loc}：${msg}` : msg
  }
  if (e?.response?.status) return `HTTP ${e.response.status} — ${e?.message || '请求失败'}`
  return e?.message || '网络异常，请稍后重试'
}

export function DoneNoteModal({
  task,
  onClose,
  onCompleted,
}: {
  task: Task
  onClose: () => void
  /** 完成成功回调（已落库，任务为服务端返回的最新态） */
  onCompleted: (updated: Task, note: string) => void
}) {
  const [note, setNote] = useState('')
  // T-54 完成凭据（都是字符串输入；空串 = 不提交该键 —— 保证「不填凭据」的请求体与老版本逐字一致）
  const [checkedBy, setCheckedBy] = useState(task.checked_by ?? '')
  const [checkMethod, setCheckMethod] = useState<string>(task.check_method ?? '')
  const [checkEvidence, setCheckEvidence] = useState('')
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const ref = useRef<HTMLTextAreaElement | null>(null)

  // Esc 取消（原型：Ctrl+Enter 确认 · Esc 取消）
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [busy, onClose])

  const cb = checkedBy.trim()
  const cm = checkMethod.trim()
  const implementer = implementerOf(task)
  const sameSource = !!cb && cb === implementer
  const halfCredential = (!!cb && !cm) || (!cb && !!cm)

  /** 复核证据：一行一条；空行丢弃；顺序保持（服务端按顺序并入 evidence 且去重）。 */
  const evidenceRefs = () =>
    checkEvidence
      .split('\n')
      .map((s) => s.trim())
      .filter(Boolean)

  // 提交时直接读输入框当前值，不依赖 state 闭包 ——
  // 填完立刻 Ctrl+Enter 时 state 可能还没提交，会出现"备注已填却被判空"的假拒绝
  const submit = async (value: string) => {
    const v = (value ?? '').trim()
    if (!v) {
      setErr('完成备注不能为空 —— 空标记会被拒绝')
      return
    }
    setBusy(true)
    setErr(null)
    try {
      const body: TaskDoneBody = { note: v, by: modalActor() }
      // 只带非空项：不填凭据 = 与老版本同形的请求体（老路径零变化，回归可逐字比对）
      if (cb) body.checked_by = cb
      if (cm) body.check_method = cm as CheckMethod
      const refs = evidenceRefs()
      if (refs.length) body.check_evidence = refs
      const updated = await doneTask(task.id, body)
      onCompleted(updated, v)
    } catch (e: any) {
      setErr(errText(e))
    } finally {
      setBusy(false)
    }
  }

  const fieldStyle: CSSProperties = {
    fontSize: 12.5, padding: '7px 9px', borderRadius: 8, fontFamily: 'inherit',
    border: '1px solid var(--border2)', background: 'var(--surface2)', color: 'var(--text)',
    minWidth: 0,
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
          width: '100%', maxWidth: 460, maxHeight: '100%', background: 'var(--surface-overlay)',
          border: '1px solid var(--border)', borderRadius: 'var(--radius)', overflow: 'hidden',
        }}
      >
        <div style={{ padding: '18px 20px 4px', fontSize: 15, fontWeight: 650, color: 'var(--text)' }}>完成备注（必填）</div>
        <div style={{ padding: '0 20px', fontSize: 12, color: 'var(--muted)' }}>任务：{task.title}</div>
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
            placeholder="做了什么？一句话写清（agent 与人工同规则）"
            style={{
              width: '100%', fontSize: 13.5, lineHeight: 1.6, fontFamily: 'inherit', padding: 10,
              borderRadius: 10, resize: 'vertical',
              border: '1px solid ' + (err ? 'var(--danger)' : 'var(--border2)'),
              background: 'var(--surface2)', color: 'var(--text)',
            }}
          />
        </div>
        <div style={{ padding: '8px 20px 0', fontSize: 11, color: 'var(--muted)' }}>
          <code>--note</code> 是完成语义的一部分：空备注 = 拒绝完成，防止空标记（同时写入决策谱系）
        </div>

        {/* ── T-54 完成凭据（复核人 + 复核方法 + 复核证据） ─────────────────── */}
        <div style={{ padding: '14px 20px 0', borderTop: '1px solid var(--border)', marginTop: 12, paddingTop: 12 }}>
          <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--text)', marginBottom: 6 }}>
            复核凭据
            <span style={{ marginLeft: 6, fontWeight: 400, color: 'var(--muted)' }}>
              （结算二次检测开启时：人与方法必填，缺则 422）
            </span>
          </div>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
            <input
              value={checkedBy}
              onChange={(e) => {
                setCheckedBy(e.target.value)
                if (err) setErr(null)
              }}
              placeholder="复核人：human / agent:名"
              aria-label="复核人"
              data-done-checked-by
              style={{ ...fieldStyle, flex: '1 1 168px', width: 168 }}
            />
            <select
              value={checkMethod}
              onChange={(e) => {
                setCheckMethod(e.target.value)
                if (err) setErr(null)
              }}
              aria-label="复核方法"
              data-done-check-method
              style={{ ...fieldStyle, flex: '1 1 158px', width: 158 }}
            >
              <option value="">复核方法：不填</option>
              {CHECK_METHODS.map((m) => (
                <option key={m} value={m}>{CHECK_METHOD_LABEL[m]}</option>
              ))}
            </select>
          </div>
          {sameSource && (
            <div
              data-done-same-source="1"
              style={{
                marginTop: 6, padding: '6px 9px', borderRadius: 8, fontSize: 11, lineHeight: 1.5,
                background: 'var(--lemon)', color: '#7A6520',
              }}
            >
              <b>同源复核（作者自证）</b>：复核人 <code>{cb}</code> 与实现者 <code>{implementer}</code> 相同。
              仍可提交（软限制，不拦）；服务端会在 activity 记 <code>same_source_check</code> 留痕，
              卡面复核徽标也会如实标注。若结算二次检测已开启，服务端会 422 拒绝并要求非实现者复核。
            </div>
          )}
          {halfCredential && (
            <div data-done-half-credential="1" style={{ marginTop: 6, fontSize: 11, color: 'var(--warn)' }}>
              凭据要成对填（人 + 方法）：只填一项时账本会记成「复核信息不全」（卡面显示同名徽标）。
            </div>
          )}
          {/* 「留空 = 未复核」的语义必须常驻可见：占位符（placeholder）一填字就消失，
              把语义放这里，用户填到一半也读得到；1440 下输入框仅 194px，放占位符里会被截断。 */}
          {!halfCredential && !sameSource && (
            <div style={{ marginTop: 6, fontSize: 11, color: 'var(--muted)' }}>
              两项都留空 = 未复核：仍可完成（软路径），账本记 <code>unchecked</code>、卡面记「未复核」。
            </div>
          )}
          <textarea
            rows={2}
            value={checkEvidence}
            onChange={(e) => setCheckEvidence(e.target.value)}
            placeholder={'复核证据（可选，一行一条）：note:<纸条id> / doc:<仓内路径> / commit:<hash> / file:<路径>'}
            aria-label="复核证据"
            data-done-check-evidence
            style={{ ...fieldStyle, width: '100%', marginTop: 8, lineHeight: 1.5, resize: 'vertical' }}
          />
          <div style={{ marginTop: 4, fontSize: 10.5, color: 'var(--muted)' }}>
            证据并入本卡 evidence（前缀沿用既有约定；无前缀按「其它」原样展示）
          </div>
        </div>

        {err && (
          <div
            data-done-error
            style={{ margin: '10px 20px 0', padding: '7px 9px', borderRadius: 8, fontSize: 12, lineHeight: 1.5, background: 'var(--danger-soft)', color: 'var(--danger)' }}
          >
            {err}
          </div>
        )}
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '14px 20px 18px', flexWrap: 'wrap' }}>
          <button className="btn primary" onClick={() => submit(ref.current?.value ?? note)} disabled={busy}>
            {busy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : null} 确认完成
          </button>
          <button className="btn" disabled={busy} onClick={onClose}>取消</button>
          <div style={{ flex: 1 }} />
          <span style={{ fontSize: 11, color: 'var(--muted)' }}>Ctrl+Enter 确认 · Esc 取消</span>
        </div>
      </div>
    </div>
  )
}
