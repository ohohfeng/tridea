import { useEffect, useState } from 'react'
import { V4Shell } from '../components/V4Shell'
import { getAgentStatus, getScheduleConfig, type AgentStatus, type ScheduleConfig } from '../services/api'

/**
 * CLI / Agent 接入 —— 对照 docs/prototype/v4-ui-preview.html VIEWS.cli（683-701 行）。
 *
 * v4 修正（任务板 8afcc3bd / 六区扫描 S10）：页面不再冒充真实终端 ——
 * - 顶部状态区接真实数据（GET-only）：GET /api/agent/status（写者租约 holder/TTL 倒计时）
 *   + GET /api/settings/schedule（服务端凭据 has_* 布尔 + 尾4掩码 hint，明文永不回传）；
 * - TRIDEA_TOKEN 文案对齐后端真实语义（backend/app/api/tasks_ext.py：服务端未配置 → 开放模式写放行；
 *   配置后 → 写操作必须带 X-Tridea-Token，否则 401。CLI 同规则：agent.json 有 token 就带）；
 * - 下方终端是**示例演示**（数据虚构、点按钮只追加本地文本，不调 API），示例输出按真实 CLI 契约书写：
 *   task 枚举 inbox/planned/doing/done/dropped（backend/app/constants.py）、task ls --json 返回
 *   {items,total} 分页信封、done 缺 --note 的真实报错文案（cli.py）。真实契约以 `tridea skill` 为准。
 * 终端永远是深色，颜色按任务要求写死 hex（不用 CSS 变量）；上方真实状态卡用主题变量。
 */

type Tone = 'p' | 'c' | 'd' | 'o' | 'e' // prompt / command / 注释 / 数字高亮 / 错误
type Tok = { t: string; c: Tone }
type Line = Tok[]

const CLS: Record<Tone, string> = { p: 'p', c: 'c', d: 'd', o: 'o', e: 'e' }

// 初始示例会话：tridea task ls --json（数据虚构；字段与结构对齐真实输出：分页信封 + TaskResponse）
const INITIAL: Line[] = [
  [{ t: '$ ', c: 'p' }, { t: 'tridea task ls --json', c: 'c' }],
  [{ t: '{', c: 'c' }],
  [{ t: '  "items": [', c: 'c' }],
  [{ t: '    {', c: 'c' }],
  [{ t: '      "id": ', c: 'c' }, { t: '"de000001…"', c: 'o' }, { t: ',', c: 'c' }],
  [{ t: '      "title": ', c: 'c' }, { t: '"纸舟图书馆 Demo：完善借阅页"', c: 'o' }, { t: ',', c: 'c' }],
  [{ t: '      "project_id": ', c: 'c' }, { t: '"de000100…"', c: 'o' }, { t: ',', c: 'c' }, { t: '   # 示例 id（真实为完整 uuid）', c: 'd' }],
  [{ t: '      "priority": ', c: 'c' }, { t: '1', c: 'o' }, { t: ',', c: 'c' }, { t: '        # int：P1=1，0 最高、3 最低', c: 'd' }],
  [{ t: '      "status": ', c: 'c' }, { t: '"doing"', c: 'o' }, { t: ',', c: 'c' }, { t: '     # 枚举：inbox/planned/doing/done/dropped', c: 'd' }],
  [{ t: '      "updated_at": ', c: 'c' }, { t: '"2030-01-15T09:00:00Z"', c: 'o' }],
  [{ t: '    },', c: 'c' }],
  [{ t: '    {', c: 'c' }],
  [{ t: '      "id": ', c: 'c' }, { t: '"de000002…"', c: 'o' }, { t: ',', c: 'c' }],
  [{ t: '      "title": ', c: 'c' }, { t: '"纸舟图书馆 Demo：补齐搜索空态"', c: 'o' }, { t: ',', c: 'c' }],
  [{ t: '      "priority": ', c: 'c' }, { t: '2', c: 'o' }, { t: ',', c: 'c' }, { t: '        "status": ', c: 'c' }, { t: '"planned"', c: 'o' }],
  [{ t: '    }', c: 'c' }],
  [{ t: '  ],', c: 'c' }],
  [{ t: '  "total": ', c: 'c' }, { t: '2', c: 'o' }],
  [{ t: '}', c: 'c' }],
  [{ t: '# 示例输出（数据虚构）· 读操作免 token · 真实契约以 tridea skill 为准', c: 'd' }],
]

// 各按钮点击后追加的命令 + 示例输出（命令真实存在；结构与文案对齐真实 CLI，数据虚构）
function demoFor(cmd: string): Line[] {
  switch (cmd) {
    case 'add':
      return [
        [{ t: '$ ', c: 'p' }, { t: 'tridea task add --by agent:demo-builder --priority P1 "纸舟图书馆 Demo：补齐书目标签"', c: 'c' }],
        [{ t: '# 服务端配置 TRIDEA_TOKEN 后写操作需带 token；--by agent:<name> 落来源标记', c: 'd' }],
        [{ t: '[', c: 'c' }, { t: 'de000003', c: 'o' }, { t: '] ', c: 'c' }, { t: 'inbox', c: 'o' }, { t: ' 纸舟图书馆 Demo：补齐书目标签', c: 'c' }],
        [{ t: '# 已写入 activity_log（id 截前 8 位展示）', c: 'd' }],
      ]
    case 'done':
      return [
        [{ t: '$ ', c: 'p' }, { t: 'tridea task done de000001', c: 'c' }],
        [{ t: '✗ --note is required for task done (evidence discipline)', c: 'e' }],
        [{ t: '# 正确用法（note 必填 —— 账本纪律，服务端同样 422 拒绝）：', c: 'd' }],
        [{ t: '$ ', c: 'p' }, { t: 'tridea task done de000001 --by agent:demo-builder --note "纸舟图书馆 Demo：借阅页已完成演示验收"', c: 'c' }],
        [{ t: 'done ', c: 'c' }, { t: '[de000001] ', c: 'o' }, { t: 'done ', c: 'o' }, { t: '纸舟图书馆 Demo：完善借阅页', c: 'c' }],
      ]
    case 'agent':
      return [
        [{ t: '$ ', c: 'p' }, { t: 'tridea agent status', c: 'c' }],
        [{ t: 'holder=', c: 'c' }, { t: 'agent:demo-builder', c: 'o' }, { t: ' epoch=', c: 'c' }, { t: 'e-demo-01', c: 'o' }, { t: ' remaining=', c: 'c' }, { t: '280', c: 'o' }, { t: 's', c: 'c' }],
        [{ t: '# 与上方「写者租约」卡同一真实接口（GET /api/agent/status）', c: 'd' }],
        [{ t: '# 空闲时输出 no active writer lease；acquire/release 为写操作', c: 'd' }],
      ]
    case 'ins':
      return [
        [{ t: '$ ', c: 'p' }, { t: 'tridea insight ls --new', c: 'c' }],
        [{ t: 'total=', c: 'c' }, { t: '1', c: 'o' }],
        [{ t: '[', c: 'c' }, { t: 'i_de000004', c: 'o' }, { t: ']    ', c: 'c' }, { t: 'new', c: 'o' }, { t: ' ', c: 'c' }, { t: 'optimize', c: 'o' }, { t: '  纸舟图书馆 Demo：增加书目筛选  by=', c: 'c' }, { t: 'agent:demo-builder', c: 'o' }],
        [{ t: '# 仅建议，永不自动执行 —— 采纳（insight adopt）后转任务', c: 'd' }],
      ]
    case 'ls':
    default:
      return INITIAL
  }
}

const COMMANDS: { cmd: string; label: string; hot?: boolean }[] = [
  { cmd: 'ls', label: '$ tridea task ls --json' },
  { cmd: 'add', label: '$ tridea task add …' },
  { cmd: 'done', label: '$ tridea task done …', hot: true },
  { cmd: 'agent', label: '$ tridea agent status' },
  { cmd: 'ins', label: '$ tridea insight ls --new' },
]

export function CliPage() {
  const [log, setLog] = useState<Line[]>(INITIAL)
  // 真实数据（GET-only）：写者租约 + 服务端凭据
  const [agent, setAgent] = useState<AgentStatus | null>(null)
  const [agentReady, setAgentReady] = useState(false)
  const [agentErr, setAgentErr] = useState(false)
  const [cfg, setCfg] = useState<ScheduleConfig | null>(null)
  const [cfgReady, setCfgReady] = useState(false)
  const [cfgErr, setCfgErr] = useState(false)
  const [fetchedAt, setFetchedAt] = useState(0)
  const [, setTick] = useState(0) // 每秒重渲染，驱动租约 TTL 倒计时

  useEffect(() => {
    const load = () => {
      getAgentStatus()
        .then((a) => {
          setAgent(a)
          setAgentErr(false)
          setAgentReady(true)
          setFetchedAt(Date.now())
        })
        .catch(() => {
          setAgentErr(true)
          setAgentReady(true)
        })
      getScheduleConfig()
        .then((c) => {
          setCfg(c)
          setCfgErr(false)
          setCfgReady(true)
        })
        .catch(() => {
          setCfgErr(true)
          setCfgReady(true)
        })
    }
    load()
    const poll = setInterval(load, 15000)
    const ticker = setInterval(() => setTick((x) => x + 1), 1000)
    return () => {
      clearInterval(poll)
      clearInterval(ticker)
    }
  }, [])

  const run = (cmd: string) => setLog((prev) => [...prev, ...demoFor(cmd)])

  // 租约 TTL 本地倒计时：以最近一次拉取为基准，每秒递减，15s 轮询校正
  const elapsed = fetchedAt ? Math.floor((Date.now() - fetchedAt) / 1000) : 0
  const leaseActive = agent?.holder != null
  const remain = leaseActive ? Math.max(0, agent.remaining_seconds - elapsed) : 0
  const leaseText = !agentReady
    ? '加载中…'
    : agentErr
      ? '状态不可用（后端未响应）'
      : leaseActive
        ? <>被 <b style={{ color: 'var(--text)' }}>{agent!.holder}</b> 持有 · 剩 {remain}s</>
        : '空闲'

  const credRow = (label: string, has: boolean | undefined, hint: string | undefined) => (
    <div className="flex items-center gap-2 text-[12px]" style={{ color: 'var(--muted)' }}>
      <span
        className="w-2 h-2 rounded-full shrink-0"
        style={has ? { background: 'var(--ok)' } : { background: 'var(--muted)' }}
      />
      <span>
        {label}：{has ? <>已配置 <code style={{ background: 'var(--surface2)', padding: '1px 5px', borderRadius: 6, fontFamily: 'ui-monospace,Consolas,monospace' }}>{hint || '****'}</code></> : '未配置'}
      </span>
    </div>
  )

  return (
    <V4Shell>
      {/* 实时状态区（真实数据，GET-only） */}
      <div className="grid md:grid-cols-2 gap-3 mt-[14px]">
        <div className="card p-4">
          <div className="flex items-center justify-between">
            <span className="text-[12.5px] font-semibold" style={{ color: 'var(--text)' }}>Agent 写者租约</span>
            <span className="text-[10.5px]" style={{ color: 'var(--muted)' }}>GET /api/agent/status · 15s 刷新</span>
          </div>
          <div className="flex items-center gap-2 mt-3 text-[12.5px]" style={{ color: 'var(--muted)' }}>
            <span
              className="w-2 h-2 rounded-full shrink-0"
              style={agentErr || !agentReady
                ? { background: 'var(--muted)' }
                : leaseActive
                  ? { background: 'var(--ok)', boxShadow: '0 0 0 3px rgba(181,234,215,.35)' }
                  : { background: 'var(--muted)' }}
            />
            <span>写者租约：{leaseText}</span>
          </div>
          {/* ★ 方案 B' 第 2 件：status 不再回显 epoch => 此处不再展示（它是内部 fencing token）。 */}
          <div className="mt-2.5 text-[11px]" style={{ color: 'var(--muted)' }}>
            领取带 5 分钟租约，agent 掉线自动过期；acquire / release 为写操作，本页只读展示。
          </div>
        </div>

        <div className="card p-4">
          <div className="flex items-center justify-between">
            <span className="text-[12.5px] font-semibold" style={{ color: 'var(--text)' }}>服务端凭据</span>
            <span className="text-[10.5px]" style={{ color: 'var(--muted)' }}>GET /api/settings/schedule</span>
          </div>
          <div className="mt-3 space-y-1.5" role="status" data-testid="cli-provider-status"
            data-state={cfgErr ? 'unavailable' : !cfgReady || !cfg ? 'loading' : 'ready'}>
            {cfgErr || !cfgReady || !cfg ? (
              <div className="text-[12px]" style={{ color: cfgErr ? 'var(--danger-ink)' : 'var(--muted)' }}>
                {cfgErr ? '凭据状态不可用，请稍后重试' : '加载中…'}
              </div>
            ) : (
              <>
                {credRow('Chat API Key', cfg.has_chat_api_key, cfg.chat_api_key_hint)}
                {credRow('Embedding API Key', cfg.has_embed_api_key, cfg.embed_api_key_hint)}
              </>
            )}
          </div>
          <div className="mt-2.5 text-[11px]" style={{ color: 'var(--muted)' }}>
            仅展示尾 4 位掩码，明文永不回传（与后端契约一致）。这是 LLM provider 凭据，与
            <code style={{ background: 'var(--surface2)', padding: '1px 5px', borderRadius: 6 }}> TRIDEA_TOKEN </code>
            写保护相互独立。
          </div>
        </div>
      </div>

      <style>{`
        .term{background:#151922;border-radius:var(--radius);overflow:hidden;box-shadow:var(--shadow-lg);border:1px solid #232936;margin-top:14px;margin-bottom:18px}
        .term-bar{display:flex;align-items:center;gap:7px;padding:10px 14px;background:#1B2029;border-bottom:1px solid #232936}
        .term-bar i{width:11px;height:11px;border-radius:50%;display:block}
        .term-bar span{font-size:11.5px;color:#7C8698;margin-left:6px;font-family:ui-monospace,Consolas,monospace}
        .term-demo{margin-left:auto;font-size:10.5px;color:#E0B36B;border:1px solid #4A4331;border-radius:6px;padding:1px 7px;background:#221F17}
        .term-body{padding:15px 17px;font-family:ui-monospace,Consolas,"Cascadia Code",monospace;font-size:12.3px;
          line-height:1.85;color:#C7D0DE;min-height:320px;white-space:pre-wrap;word-break:break-word;overflow:auto}
        .term-body .p{color:#7FC5A5}
        .term-body .c{color:#E7E9EE}
        .term-body .d{color:#6B7688}
        .term-body .o{color:#E0B36B}
        .term-body .e{color:#DE8577}
        .term-foot{display:flex;gap:8px;padding:12px 17px;background:#12151C;border-top:1px solid #232936;flex-wrap:wrap}
        .cli-btn{background:#232936;border:1px solid #2E3542;color:#C7D0DE;padding:5px 11px;border-radius:8px;font-size:11.5px;
          cursor:pointer;font-family:ui-monospace,Consolas,monospace;transition:all .16s}
        .cli-btn:hover{background:#2C3441;color:#fff;transform:translateY(-1px)}
        .cli-btn.hot{border-color:#7FC5A5;color:#7FC5A5}
      `}</style>

      {/* 示例终端：数据虚构、点按钮只追加本地演示文本（不调 API）；输出结构对齐真实 CLI */}
      <div className="term">
        <div className="term-bar">
          <i style={{ background: '#E8907C' }} />
          <i style={{ background: '#F0B67F' }} />
          <i style={{ background: '#7FC5A5' }} />
          <span>tridea-cli · 示例演示（数据虚构）· 真实契约以 tridea skill 为准</span>
          <span className="term-demo">示例</span>
        </div>
        <div className="term-body">
          {log.map((line, i) => (
            <div key={i}>
              {line.map((tok, j) => (
                <span key={j} className={CLS[tok.c]}>{tok.t}</span>
              ))}
            </div>
          ))}
        </div>
        <div className="term-foot">
          {COMMANDS.map((b) => (
            <button
              key={b.cmd}
              className={`cli-btn${b.hot ? ' hot' : ''}`}
              onClick={() => run(b.cmd)}
            >
              {b.label}
            </button>
          ))}
        </div>
      </div>

      <div className="note-tip">
        <b>约定：</b>读操作免 token；<code>TRIDEA_TOKEN</code> 写保护由服务端环境变量决定 ——
        未配置时为开放模式（本地单机，写放行），配置后所有写操作必须带 <code>X-Tridea-Token</code> 请求头（不匹配 401）；
        CLI 同规则：<code>agent.json</code> 有 token 就带，没有就不带，服务端决定松紧。
        写操作强制 <code>--by agent:&lt;name&gt;</code> 落来源标记；<code>task done</code> 必须带 <code>--note</code>（写清做了什么），否则拒绝 —— 防止 agent 空标记；
        所有写入进 <code>activity_log</code>。完整接入契约：<code>tridea skill</code>。
      </div>
    </V4Shell>
  )
}
