/**
 * req-ledger 台账窗口 · DOM 探针挂载入口（卡 c7324d5e）。
 *
 * **为什么存在**：本卡只做新文件（ProjectsPage.tsx 挂线因 5f4f6452 在途被禁碰），
 * 窗口组件在正式应用里还没有任何路由可达 —— 独立 probe 页让
 * `vite dev` 直接服务 `/req-ledger-probe.html`，用**真实组件 + 真实 API client**
 * 跑 DOM 断言（计数/过滤/搜索/翻页/逐字/三态）。
 *
 * **构建面影响 = 零**：vite build 只以 index.html 为入口（rollupOptions.input 未配置
 * 多页），本文件不进产物；vite dev 下按路径直接可达。挂线落地（等 5f4f6452 裁决）后，
 * 本页保留作回归探针入口，也可随裁决一并撤除。
 *
 * 用法：`/req-ledger-probe.html?project=<uuid>&name=<显示名>&open=1`
 *   - project 缺省 → 渲染"未指定项目"的提示（探针用 404 场景时传不存在的 id）。
 *   - open=1 → 自动打开窗口；缺省等按钮点击（探针测"窗口打开"这个动作本身）。
 */

import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { useState } from 'react'
import '../index.css'
import { ReqLedgerWindow } from '../components/ReqLedgerWindow'

function ProbePage() {
  const qp = new URLSearchParams(window.location.search)
  const projectId = qp.get('project') ?? ''
  const projectName = qp.get('name') ?? undefined
  const [open, setOpen] = useState(qp.get('open') === '1')
  return (
    <div style={{ padding: 24 }}>
      <div data-probe-meta style={{ fontSize: 12, color: 'var(--muted)', marginBottom: 12 }}>
        probe: project=<code>{projectId || '（未指定）'}</code> name=<code>{projectName ?? '（无）'}</code>
      </div>
      <button data-probe-open className="btn" onClick={() => setOpen(true)}>
        打开真源台账窗口
      </button>
      {open && projectId ? (
        <ReqLedgerWindow projectId={projectId} projectName={projectName} onClose={() => setOpen(false)} />
      ) : null}
      {open && !projectId ? (
        <div data-probe-no-project style={{ marginTop: 10, color: 'var(--danger)', fontSize: 12 }}>
          probe 页未指定 project 参数，不挂载窗口。
        </div>
      ) : null}
    </div>
  )
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ProbePage />
  </StrictMode>,
)
