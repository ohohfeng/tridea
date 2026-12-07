import { useState, useEffect } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { Save, CheckCircle, Eye, EyeOff, Loader2, ChevronDown, ChevronRight, User } from 'lucide-react'
import { testLlmConnection, getScheduleConfig, saveScheduleConfig, getUsageSummary, type UsageSummary,
  getFileScanRoots, createFileScanRoot, updateFileScanRoot, deleteFileScanRoot,
  type ScanRootItem, type ScanRootList,
  hasWriteToken, setWriteToken, clearWriteToken, subscribeWriteToken, WRITE_TOKEN_REQUIRED_MSG,
  hasSensitiveToken, setSensitiveToken, clearSensitiveToken, subscribeSensitiveToken,
  sensitiveTokenHint, SENSITIVE_TOKEN_HEADER,
  getOperator, setOperator, clearOperator, OPERATOR_STORAGE_KEY,
  readScheduleBrowserCache, saveScheduleBrowserCache, retryScheduleBrowserCache, hasPendingScheduleBrowserCache,
} from '../services/api'
import { V4Shell, useTheme, THEMES } from '../components/V4Shell'
import { parseUtc, fmtLocal } from '../services/date'

const SECTIONS = [
  { id: 'access', label: '接入与令牌' },
  { id: 'models', label: '模型与生成' },
  { id: 'schedule', label: '定时与巡检' },
] as const

type ScheduleSaveState = 'idle' | 'saving' | 'saved' | 'cache-pending' | 'auth-required' | 'error'

interface TrideaSettings {
  chatBaseUrl: string
  chatApiKey: string
  chatModel: string
  embedBaseUrl: string
  embedApiKey: string
  embedModel: string
  comboThreshold: number
  mergeThreshold: number
  maxCombos: number
  autoComboTopK: number
  autoComboValueThreshold: number
  autoComboMaxPerNote: number
  scheduledEnabled: boolean
  fileScanEnabled: boolean
  fileScanIntervalHours: number
  scheduledIntervalValue: number
  scheduledIntervalUnit: string
  searchEngines: string[]
}

const defaultSettings: TrideaSettings = {
  chatBaseUrl: 'https://api.siliconflow.cn/v1',
  chatApiKey: '',
  chatModel: 'deepseek-ai/DeepSeek-V3',
  embedBaseUrl: 'https://api.siliconflow.cn/v1',
  embedApiKey: '',
  embedModel: 'BAAI/bge-m3',
  comboThreshold: 0.60,
  mergeThreshold: 0.85,
  maxCombos: 10,
  autoComboTopK: 5,
  autoComboValueThreshold: 0.35,
  autoComboMaxPerNote: 9999,  // v3.0: 与后端 config.py 对齐(原 15 会覆盖后端 9999)
  scheduledEnabled: false,
  fileScanEnabled: false,
  fileScanIntervalHours: 24,
  scheduledIntervalValue: 24,
  scheduledIntervalUnit: 'hours',
  searchEngines: ['github'],
}

const baseUrlPresets = [
  { label: 'OpenAI', url: 'https://api.openai.com/v1' },
  { label: 'DeepSeek', url: 'https://api.deepseek.com/v1' },
  { label: 'Groq', url: 'https://api.groq.com/openai/v1' },
  { label: 'Together AI', url: 'https://api.together.xyz/v1' },
  { label: 'OpenRouter', url: 'https://openrouter.ai/api/v1' },
  { label: 'Ollama (本地)', url: 'http://localhost:11434/v1' },
  { label: 'Anthropic', url: 'https://api.anthropic.com/v1' },
  { label: '硅基流动 (免费)', url: 'https://api.siliconflow.cn/v1' },
]

const chatModelPresets = [
  'gpt-4o', 'gpt-4o-mini', 'gpt-4-turbo',
  'deepseek-chat', 'deepseek-reasoner',
  'llama-3.3-70b', 'mixtral-8x7b',
  'claude-sonnet-4-20250514', 'claude-3-5-haiku',
  'gemini-2.0-flash',
  'deepseek-ai/DeepSeek-V3', 'Qwen/Qwen2.5-72B-Instruct-128K',
]

const embedModelPresets = [
  'text-embedding-3-small', 'text-embedding-3-large', 'text-embedding-ada-002',
  'BAAI/bge-m3', 'BAAI/bge-large-zh-v1.5',
]

// 原型 §设置「外部 agent 域」：只读展示，凭据由外部自管（tridea 不经手）
const AGENT_LABELS = ['hermes-advisor', 'claude-code', 'codex-x']

function migrateLegacySettings(saved: any): TrideaSettings {
  if (saved.chatBaseUrl) return saved
  return {
    chatBaseUrl: saved.baseUrl || defaultSettings.chatBaseUrl,
    chatApiKey: saved.apiKey || '',
    chatModel: saved.model || defaultSettings.chatModel,
    embedBaseUrl: saved.embedBaseUrl || saved.baseUrl || defaultSettings.embedBaseUrl,
    embedApiKey: saved.embedApiKey || saved.apiKey || '',
    embedModel: saved.embedModel || defaultSettings.embedModel,
    comboThreshold: saved.comboThreshold ?? defaultSettings.comboThreshold,
    mergeThreshold: saved.mergeThreshold ?? defaultSettings.mergeThreshold,
    maxCombos: saved.maxCombos ?? defaultSettings.maxCombos,
    autoComboTopK: saved.autoComboTopK ?? defaultSettings.autoComboTopK,
    autoComboValueThreshold: saved.autoComboValueThreshold ?? defaultSettings.autoComboValueThreshold,
    autoComboMaxPerNote: saved.autoComboMaxPerNote ?? defaultSettings.autoComboMaxPerNote,
    scheduledEnabled: saved.scheduledEnabled ?? defaultSettings.scheduledEnabled,
    scheduledIntervalValue: saved.scheduledIntervalValue ?? defaultSettings.scheduledIntervalValue,
    scheduledIntervalUnit: saved.scheduledIntervalUnit ?? defaultSettings.scheduledIntervalUnit,
    fileScanEnabled: saved.fileScanEnabled ?? defaultSettings.fileScanEnabled,
    fileScanIntervalHours: saved.fileScanIntervalHours ?? defaultSettings.fileScanIntervalHours,
    searchEngines: saved.searchEngines ?? defaultSettings.searchEngines,
  }
}

function readBrowserSettings(): TrideaSettings {
  try {
    const raw = readScheduleBrowserCache()
    if (raw) return { ...defaultSettings, ...migrateLegacySettings(JSON.parse(raw)) }
  } catch {}
  return defaultSettings
}

export function SettingsPage() {
  const { hash } = useLocation()
  const [settings, setSettings] = useState<TrideaSettings>(() => ({ ...readBrowserSettings(), chatApiKey: '', embedApiKey: '' }))
  const [saveState, setSaveState] = useState<ScheduleSaveState>(() => hasPendingScheduleBrowserCache() ? 'cache-pending' : 'idle')
  const [cachePending, setCachePending] = useState(hasPendingScheduleBrowserCache)
  const [scheduleLoad, setScheduleLoad] = useState<'loading' | 'ready' | 'error'>('loading')
  const [loadAttempt, setLoadAttempt] = useState(0)
  useEffect(() => {
    if (hash) document.getElementById(hash.slice(1))?.scrollIntoView()
  }, [hash])
  const [scheduleLastRun, setScheduleLastRun] = useState<string | null>(null)
  const [showChatKey, setShowChatKey] = useState(false)
  const [showEmbedKey, setShowEmbedKey] = useState(false)
  const [testing, setTesting] = useState<'chat' | 'embed' | null>(null)
  const [testResult, setTestResult] = useState<{ target: 'chat' | 'embed'; success: boolean; message: string } | null>(null)
  const [showAdvanced, setShowAdvanced] = useState(false)
  // v4 P1: key 不再回传原文，后端只给尾4掩码 + has 布尔
  const [chatKeyHint, setChatKeyHint] = useState('')
  const [embedKeyHint, setEmbedKeyHint] = useState('')
  // v4 §0 决策 5：自动扇出开关（默认关）
  const [autoFanout, setAutoFanout] = useState(false)
  // 用量与归因（真实数据；token 列待接入）
  const [usage, setUsage] = useState<UsageSummary | null>(null)
  // 提醒规则（原型 §设置：5 条确定性规则，本地偏好，不烧 token）
  const [rules, setRules] = useState<Record<string, boolean>>({
    逾期任务提醒: true,
    '项目久未动（>14 天）': true,
    方向重叠检测: true,
    稳定项目被频繁改动: false,
    '未归类想法沉淀超期': false,
  })
  // 危险操作：二次确认（第一次点进入待确认态，3 秒内再点才执行）
  const [armedClear, setArmedClear] = useState<'chat' | 'embed' | null>(null)
  const [theme, setTheme] = useTheme()
  // 原型：key 已存储时只显示尾4掩码 + 「更换」按钮；点更换才出现输入框
  const [showChatKeyNew, setShowChatKeyNew] = useState(false)
  const [showEmbedKeyNew, setShowEmbedKeyNew] = useState(false)
  // provider 健康态：none=未配置 ok=健康 fail=测试失败（驱动卡头圆点 + chip）
  const [chatHealth, setChatHealth] = useState<'none' | 'ok' | 'fail'>('none')
  const [embedHealth, setEmbedHealth] = useState<'none' | 'ok' | 'fail'>('none')

  // ── 批次 4（2026-11-14）：扫描根管理 ─────────────────────────────────────
  // 新增**不自动触发扫描**；停用的根不被 run_scan_worker 遍历；删除有引用 ⇒ 409 root_in_use。
  const [roots, setRoots] = useState<ScanRootList | null>(null)
  const [rootsError, setRootsError] = useState<string | null>(null)
  const [newRoot, setNewRoot] = useState('')
  const [rootBusy, setRootBusy] = useState<string | null>(null)
  const [rootMsg, setRootMsg] = useState<string | null>(null)
  const [rootMsgOk, setRootMsgOk] = useState(false)

  // ── T-58 写操作令牌（X-Tridea-Token）──────────────────────────────────────
  // 只存本机浏览器的 localStorage；**永不进构建产物 / URL / 日志**（见 services/api.ts 顶部铁律）。
  /* E37/task-74：操作者身份（与写令牌**同一处**设置、同一套存法）——
     未设置 ⇒ 写请求不加 `by`（后端默认 actor 本来就是 human ⇒ 行为逐字不变）。
     ⚠️ **不预设任何 agent 名**：替用户冒充身份是错的，用户自己填。 */
  const [operatorDraft, setOperatorDraft] = useState('')
  const [operatorStored, setOperatorStored] = useState(() => getOperator())
  const [operatorMsg, setOperatorMsg] = useState<string | null>(null)
  useEffect(() => subscribeWriteToken(() => setOperatorStored(getOperator())), [])

  function handleSaveOperator() {
    const v = operatorDraft.trim()
    if (!v) return
    setOperator(v)
    setOperatorDraft('')
    setOperatorMsg('身份已保存到本机浏览器，服务端不会验证此身份。')
  }

  function handleClearOperator() {
    clearOperator()
    setOperatorDraft('')
    setOperatorMsg('已清除本机声明的身份；服务端审计规则未改变。')
  }

  const [writeTokenDraft, setWriteTokenDraft] = useState('')
  const [showWriteToken, setShowWriteToken] = useState(false)
  const [writeTokenStored, setWriteTokenStored] = useState(() => hasWriteToken())
  const [writeTokenMsg, setWriteTokenMsg] = useState<{ text: string; error?: boolean } | null>(null)

  useEffect(() => subscribeWriteToken(() => setWriteTokenStored(hasWriteToken())), [])

  function handleSaveWriteToken() {
    const v = writeTokenDraft.trim()
    if (!v) return
    if (!setWriteToken(v)) {
      setWriteTokenMsg({ text: '本机浏览器未能保存令牌，输入仍在，请重试。', error: true })
      return
    }
    setWriteTokenDraft('')
    setShowWriteToken(false)
    setWriteTokenMsg({ text: '仅保存到本机浏览器，未向服务端验证。请重试原写操作。' })
  }

  function handleClearWriteToken() {
    if (!clearWriteToken()) {
      setWriteTokenMsg({ text: '未能清除本机令牌，请重试。', error: true })
      return
    }
    setWriteTokenDraft('')
    setWriteTokenMsg({ text: '已清除本机令牌，服务端写保护未改变。' })
  }

  // ── 敏感身份令牌（X-Tridea-Sensitive-Token）────────────────────────────────
  // 与写令牌**同一套存法**（localStorage + 订阅广播），但它是**读侧**凭据：
  // 有它才能看见敏感项目及其子行；没有时连"存在"都看不到（服务端过滤，不是加载失败）。
  // 保存/清除后**必须重新取数**：头是每请求现取的，已渲染的页面不会自己变。
  const [sensitiveDraft, setSensitiveDraft] = useState('')
  const [showSensitive, setShowSensitive] = useState(false)
  const [sensitiveStored, setSensitiveStored] = useState(() => hasSensitiveToken())
  const [sensitiveHint, setSensitiveHint] = useState(() => sensitiveTokenHint())
  const [sensitiveMsg, setSensitiveMsg] = useState<{ text: string; error?: boolean } | null>(null)

  useEffect(() => subscribeSensitiveToken(() => {
    setSensitiveStored(hasSensitiveToken())
    setSensitiveHint(sensitiveTokenHint())
  }), [])

  /* 令牌变了 ⇒ 整页重载一次（=「触发页面数据刷新」）。为什么不逐个页面订阅：
     敏感身份影响的是**所有**读路径（项目 / 任务 / 纸条 / 需求 / 建议 / 谱系 / 文件…），
     一份漏订阅就是一个静默的"特权视角缺一角"；整页重载是唯一不会漏的做法。
     ⚠️ **清除**尤其必须重载：本机令牌一没，已渲染在屏幕上的敏感数据就必须立刻消失
     （不重载 = 屏幕上留着特权视图，是最坏的一类 fail-open）。
     延迟 500ms 只为让下面的提示先渲染出来；其它已打开的标签页不会被本页重载影响，
     提示里明写"请一并刷新/关闭"。 */
  function scheduleSensitiveReload() {
    window.setTimeout(() => window.location.reload(), 500)
  }

  function handleSaveSensitiveToken() {
    const v = sensitiveDraft.trim()
    if (!v) return
    if (!setSensitiveToken(v)) {
      setSensitiveMsg({ text: '本机浏览器未能保存令牌，输入仍在，请重试。', error: true })
      return
    }
    setSensitiveDraft('')
    setShowSensitive(false)
    setSensitiveMsg({ text: '仅保存到本机浏览器，未向服务端验证。正在刷新页面以按新身份重新取数…' })
    scheduleSensitiveReload()
  }

  function handleClearSensitiveToken() {
    if (!clearSensitiveToken()) {
      setSensitiveMsg({ text: '未能清除本机令牌，请重试。', error: true })
      return
    }
    setSensitiveDraft('')
    setSensitiveMsg({ text: '已清除本机令牌。正在刷新页面：屏幕上已渲染的敏感数据必须随身份一起消失。' })
    scheduleSensitiveReload()
  }

  useEffect(() => {
    let active = true
    getScheduleConfig().then(cfg => {
      if (!active) return
      setScheduleLastRun(cfg.last_run_at)
      setChatKeyHint(cfg.chat_api_key_hint)
      setEmbedKeyHint(cfg.embed_api_key_hint)
      setAutoFanout(cfg.auto_fanout_enabled)
      setSettings(prev => ({
        ...prev,
        chatBaseUrl: cfg.chat_base_url || prev.chatBaseUrl,
        chatModel: cfg.chat_model || prev.chatModel,
        embedBaseUrl: cfg.embed_base_url || prev.embedBaseUrl,
        embedModel: cfg.embed_model || prev.embedModel,
        comboThreshold: cfg.combo_threshold ?? prev.comboThreshold,
        mergeThreshold: cfg.merge_threshold ?? prev.mergeThreshold,
        maxCombos: cfg.max_combos ?? prev.maxCombos,
        autoComboTopK: cfg.auto_combo_top_k ?? prev.autoComboTopK,
        autoComboValueThreshold: cfg.auto_combo_value_threshold ?? prev.autoComboValueThreshold,
        autoComboMaxPerNote: cfg.auto_combo_max_per_note ?? prev.autoComboMaxPerNote,
        scheduledEnabled: cfg.enabled,
        fileScanEnabled: cfg.file_scan_enabled ?? false,
        fileScanIntervalHours: cfg.file_scan_interval_hours ?? 24,
        scheduledIntervalValue: cfg.interval_value,
        scheduledIntervalUnit: cfg.interval_unit,
        searchEngines: cfg.search_engines || ['github'],
      }))
      setScheduleLoad('ready')
    }).catch(() => { if (active) setScheduleLoad('error') })
    return () => { active = false }
  }, [loadAttempt])

  useEffect(() => {
    getUsageSummary(7).then(setUsage).catch(() => setUsage(null))
  }, [])

  function markDraftDirty() {
    setSaveState(prev => prev === 'saved' || prev === 'cache-pending' ? 'idle' : prev)
  }

  function update<K extends keyof TrideaSettings>(key: K, value: TrideaSettings[K]) {
    setSettings(prev => ({ ...prev, [key]: value }))
    markDraftDirty()
  }

  const browserSettings = readBrowserSettings()
  const chatTestKey = settings.chatApiKey.trim() ? settings.chatApiKey : browserSettings.chatApiKey
  const embedTestKey = settings.embedApiKey.trim() ? settings.embedApiKey : browserSettings.embedApiKey
  const serverControlsDisabled = scheduleLoad !== 'ready' || saveState === 'saving'

  // ── 扫描根管理（批次 4）───────────────────────────────────────────────────
  function fmtStamp(iso?: string | null): string {
    if (!iso) return '—'
    const d = parseUtc(iso)
    if (isNaN(d.getTime())) return iso
    const p = (n: number) => String(n).padStart(2, '0')
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
  }

  function rootErrMsg(e: any): string {
    const d = e?.response?.data?.detail
    if (typeof d === 'string') return d
    if (d && typeof d === 'object') return d.message || d.error || JSON.stringify(d)
    if (Array.isArray(d) && d.length) return d[0]?.msg || '请求失败'
    return e?.message || '请求失败'
  }

  async function loadRoots() {
    try {
      const data = await getFileScanRoots()
      setRoots(data)
      setRootsError(null)
    } catch (e: any) {
      setRootsError(rootErrMsg(e))
    }
  }

  useEffect(() => { loadRoots() }, [])

  async function addRoot() {
    const v = newRoot.trim()
    if (!v || rootBusy) return
    setRootBusy('__add__'); setRootMsg(null)
    try {
      const item = await createFileScanRoot({ host_root: v })
      setNewRoot('')
      setRootMsgOk(true)
      setRootMsg(`已添加扫描根 ${item.host_root} —— 不自动触发扫描；可点文件巡检页「扫描」或等定时巡检`)
      await loadRoots()
    } catch (e: any) {
      setRootMsgOk(false)
      setRootMsg('添加失败：' + rootErrMsg(e))
    } finally {
      setRootBusy(null)
    }
  }

  async function toggleRoot(rt: ScanRootItem) {
    if (rootBusy) return
    setRootBusy(rt.id); setRootMsg(null)
    try {
      await updateFileScanRoot(rt.id, { enabled: !rt.enabled })
      setRootMsgOk(true)
      setRootMsg(rt.enabled ? `已停用 ${rt.host_root}（不再被扫描遍历）` : `已启用 ${rt.host_root}`)
      await loadRoots()
    } catch (e: any) {
      setRootMsgOk(false)
      setRootMsg('切换失败：' + rootErrMsg(e))
    } finally {
      setRootBusy(null)
    }
  }

  async function removeRoot(rt: ScanRootItem) {
    if (rootBusy) return
    setRootBusy(rt.id); setRootMsg(null)
    try {
      await deleteFileScanRoot(rt.id)
      setRootMsgOk(true)
      setRootMsg(`已删除扫描根 ${rt.host_root}`)
      await loadRoots()
    } catch (e: any) {
      setRootMsgOk(false)
      setRootMsg('删除失败：' + rootErrMsg(e))
    } finally {
      setRootBusy(null)
    }
  }

  async function handleSave() {
    if (serverControlsDisabled) return
    setSaveState('saving')
    try {
      const cfg = await saveScheduleConfig({
        enabled: settings.scheduledEnabled,
        auto_fanout_enabled: autoFanout,
        interval_value: settings.scheduledIntervalValue,
        interval_unit: settings.scheduledIntervalUnit,
        chat_base_url: settings.chatBaseUrl,
        chat_api_key: settings.chatApiKey,
        chat_model: settings.chatModel,
        embed_base_url: settings.embedBaseUrl,
        embed_api_key: settings.embedApiKey,
        embed_model: settings.embedModel,
        combo_threshold: settings.comboThreshold,
        merge_threshold: settings.mergeThreshold,
        max_combos: settings.maxCombos,
        auto_combo_top_k: settings.autoComboTopK,
        auto_combo_value_threshold: settings.autoComboValueThreshold,
        auto_combo_max_per_note: settings.autoComboMaxPerNote,
        file_scan_enabled: settings.fileScanEnabled,
        file_scan_interval_hours: settings.fileScanIntervalHours,
        search_engines: settings.searchEngines,
      })
      setScheduleLastRun(cfg.last_run_at)
      setChatKeyHint(cfg.chat_api_key_hint)
      setEmbedKeyHint(cfg.embed_api_key_hint)
      setShowChatKeyNew(false)
      setShowEmbedKeyNew(false)
      setShowChatKey(false)
      setShowEmbedKey(false)
      setSettings(prev => ({ ...prev, chatApiKey: '', embedApiKey: '' }))
      // 留空保留已存的本地 Key；模型自动使用仍走浏览器缓存。
      const synced = saveScheduleBrowserCache({
        ...settings,
        chatApiKey: settings.chatApiKey.trim() ? settings.chatApiKey : browserSettings.chatApiKey,
        embedApiKey: settings.embedApiKey.trim() ? settings.embedApiKey : browserSettings.embedApiKey,
      })
      setCachePending(!synced)
      setSaveState(synced ? 'saved' : 'cache-pending')
    } catch (e) {
      const status = (e as { response?: { status?: number } })?.response?.status
      setSaveState(status === 401 ? 'auth-required' : 'error')
    }
  }

  function retryBrowserCache() {
    if (!retryScheduleBrowserCache()) return
    setCachePending(false)
    setSaveState(prev => prev === 'cache-pending' ? 'saved' : prev)
  }

  async function handleTest(target: 'chat' | 'embed') {
    setTesting(target)
    setTestResult(null)
    try {
      const baseUrl = target === 'chat' ? settings.chatBaseUrl : settings.embedBaseUrl
      const apiKey = target === 'chat' ? chatTestKey : embedTestKey
      const model = target === 'chat' ? settings.chatModel : settings.embedModel
      const result = await testLlmConnection(baseUrl, apiKey, model, target)
      setTestResult({ target, success: result.success, message: result.message })
      // 同步卡头健康态（原型：● ok 绿 / fail 红 / 未配置灰）
      const setHealth = target === 'chat' ? setChatHealth : setEmbedHealth
      setHealth(result.success ? 'ok' : 'fail')
    } catch (e: any) {
      setTestResult({ target, success: false, message: e?.message || 'Connection failed' })
      const setHealth = target === 'chat' ? setChatHealth : setEmbedHealth
      setHealth('fail')
    } finally {
      setTesting(null)
    }
  }

  return (
    <V4Shell>
      <style>{`
        .set-jump,.set-save{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:12px}
        .set-save{font-size:12.5px;margin-bottom:18px}
        .set-save .btn:disabled{opacity:.55;cursor:not-allowed}
        .set-anchor{scroll-margin-top:72px}
        .set-section-title{font-size:14px;font-weight:680;margin:18px 0 8px;color:var(--text)}
        .set-frow{display:flex;flex-direction:column;gap:6px;margin-bottom:12px}
        .set-op-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
        .set-op-row .set-inp,.set-token-input{height:32px;box-sizing:border-box}
        .set-op-row .set-inp{flex:1 1 260px;min-width:0}
        .set-frow>label{font-size:12px;color:var(--muted);font-weight:600}
        .set-inp{width:100%;background:var(--surface2);border:1px solid var(--border2);color:var(--text);
          border-radius:10px;padding:8px 12px;font-size:13px;transition:border-color .15s}
        .set-inp:focus{outline:none;border-color:var(--accent)}
        .set-inp::placeholder{color:var(--muted)}
        .set-mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
        /* 卡 b90cd91b：两列 grid 在 375px 撑破页面（9px 页面级横滚）。
           真因不是卡面怀疑的那个 span，而是 grid 项的 min-content：
           CSS Grid 的 1fr 等价于 minmax(auto, 1fr)，而 auto 的下限 = 该格的 min-content。
           格子里是 input.set-inp.set-mono，它的固有最小宽（等宽字体 + size 默认值）
           实测 227px ⇒ 轨道压不到更窄 ⇒ 整页被撑到 384px（视口 375）。
           修法用本仓既有的 min-w-0 同款口径：给 grid 项 min-width:0，允许轨道收缩到内容以下。
           不动设计：宽视口下两列宽度与改前逐位相同（仅在内容本来就会撑破时才生效）。
           ⚠️ 本注释在 JS 模板字符串内，**禁止出现反引号**（会提前结束模板串 —— 已踩过一次）。 */
        .set-grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px;align-items:start}
        .set-grid2>*{min-width:0}
        .set-grid2-tight{display:grid;grid-template-columns:1fr 1fr;gap:12px}
        .set-grid2-tight>*{min-width:0}
        .set-btn{display:inline-flex;align-items:center;gap:6px;padding:7px 14px;border-radius:10px;
          font-size:12.5px;border:1px solid var(--border2);background:var(--surface2);color:var(--text);
          cursor:pointer;transition:all .15s;white-space:nowrap}
        .set-btn:hover:not(:disabled){border-color:var(--accent)}
        .set-btn:disabled{opacity:.45;cursor:not-allowed}
        .set-btn.danger{color:var(--danger-ink)}
        .set-btn.danger.armed{background:var(--danger-ink);color:var(--bg);border-color:var(--danger-ink)}
        .set-sub{font-size:11.5px;color:var(--muted);line-height:1.6}
        .set-h2{display:flex;align-items:center;gap:8px;margin-bottom:10px}
        .set-h2 b{font-size:13.5px;font-weight:680}
        .set-sw{position:relative;width:38px;height:22px;border-radius:11px;background:var(--border2);
          cursor:pointer;transition:background .2s;flex:none;border:0;padding:0}
        .set-sw.on{background:var(--ok)}
        .set-sw::after{content:'';position:absolute;left:3px;top:3px;width:16px;height:16px;border-radius:50%;
          background:#fff;transition:left .2s;box-shadow:0 1px 3px rgba(0,0,0,.2)}
        .set-sw.on::after{left:19px}
        .set-chip{padding:1.5px 8px;border-radius:20px;font-size:11px;font-weight:600;border:1px solid transparent}
        .set-chip.ok{background:var(--mint);color:#2F6B52}
        .set-chip.warn{background:var(--lemon);color:#5C480B}
        .set-chip.off{background:var(--surface2);color:var(--muted);border-color:var(--border2)}
        .set-chip.agent{background:var(--taro);color:#40264F}
        .set-dot{width:7px;height:7px;border-radius:50%;display:inline-block;flex:none}
        .set-seg{display:flex;background:var(--surface2);border:1px solid var(--border2);
          border-radius:10px;padding:2px}
        .set-seg button{border:0;background:transparent;padding:4px 10px;border-radius:7px;cursor:pointer;
          font-size:11.5px;color:var(--muted);transition:all .15s;white-space:nowrap}
        .set-seg button.on{background:var(--surface);color:var(--text);font-weight:600}
        .set-usetbl{width:100%;border-collapse:collapse;font-size:12.5px}
        .set-usetbl th{text-align:left;color:var(--muted);font-weight:600;font-size:11.5px;padding:7px 10px;
          border-bottom:1px solid var(--border2)}
        .set-usetbl td{padding:9px 10px;border-bottom:1px solid var(--border2)}
        .set-rule{display:flex;align-items:center;justify-content:space-between;padding:8px 0;
          border-bottom:1px solid var(--border2)}
        .set-rule:last-child{border-bottom:none}
        .set-ok{color:var(--ok-ink,var(--ok))}
        .set-err{color:var(--danger-ink,var(--danger))}
        .set-warn{color:var(--warn-ink,var(--text))}
        .set-status{display:inline-flex;align-items:center;gap:5px}
        .set-save a{color:var(--accent-ink,var(--text));text-decoration:underline}
        @media (max-width:767px){.set-grid2{grid-template-columns:1fr}}
      `}</style>

      <nav className="set-jump" aria-label="设置分区">
        {SECTIONS.map(({ id, label }) => <Link key={id} className="set-btn" to={`#${id}`}>{label}</Link>)}
      </nav>
      <div id="save-settings" className="set-anchor set-save" data-testid="schedule-save" data-state={saveState}>
        <button className="btn primary" disabled={serverControlsDisabled} onClick={handleSave}>
          {saveState === 'saving' ? <Loader2 size={15} className="animate-spin" /> : <Save size={15} />}
          {saveState === 'saving' ? '正在保存…' : '保存服务端设置'}
        </button>
        {scheduleLoad === 'loading' && <span className="set-sub" role="status">正在读取服务端设置…</span>}
        {scheduleLoad === 'error' && (
          <>
            <span className="set-err" role="alert">服务端设置暂不可用，未启用保存。</span>
            <button className="set-btn" onClick={() => { setScheduleLoad('loading'); setLoadAttempt(n => n + 1) }}>重试读取</button>
          </>
        )}
        {saveState === 'saved' && <span className="set-status set-ok" role="status"><CheckCircle size={14} /> 服务端已保存，本机缓存已同步。</span>}
        {cachePending && saveState !== 'saving' && (
          <>
            <span className="set-warn" role="status">上次设置已保存到服务端，本机缓存未写入。当前标签页仍可使用已保存的设置。</span>
            <button className="set-btn" onClick={retryBrowserCache}>重试本机缓存</button>
          </>
        )}
        {saveState === 'auth-required' && (
          <span className="set-err" role="alert">{WRITE_TOKEN_REQUIRED_MSG} 草稿仍在。 <Link to="#write-token">去填写令牌</Link></span>
        )}
        {saveState === 'error' && <span className="set-err" role="alert">未收到服务端的保存确认，本机缓存未更新。草稿仍在，请重试。</span>}
      </div>
      <section aria-labelledby="access">
      <h2 id="access" className="set-anchor set-section-title">接入与令牌</h2>
      {/* 凭据分域总览 */}
      <div className="card rise" style={{ marginBottom: 14, background: 'var(--accent-soft)' }}>
        <div style={{ fontWeight: 680, fontSize: 13, marginBottom: 8 }}>凭据分域</div>
        <div className="set-grid2-tight">
          <div style={{ background: 'var(--surface)', borderRadius: 12, padding: 12 }}>
            <div style={{ fontSize: 12.5, fontWeight: 680, marginBottom: 4, display: 'inline-flex', alignItems: 'center', gap: 6 }}><svg width="13" height="13" viewBox="0 0 14 14" style={{ verticalAlign: '-2px' }}><circle cx="7" cy="7" r="5" fill="var(--taro)" stroke="currentColor" strokeOpacity={0.35} strokeWidth={1} /></svg> tridea 域（下方两面板）</div>
            <div className="set-sub">
              chat + embedding provider，服务 Spec/Combo 生成与向量判重。
              <b> 凭据只存本机 DB，永不出进程</b>——agent 调 CLI 只发指令，key 不进 agent 上下文。
            </div>
          </div>
          <div style={{ background: 'var(--surface)', borderRadius: 12, padding: 12 }}>
            <div style={{ fontSize: 12.5, fontWeight: 680, marginBottom: 4, display: 'inline-flex', alignItems: 'center', gap: 6 }}><svg width="13" height="13" viewBox="0 0 14 14" style={{ verticalAlign: '-2px' }}><circle cx="7" cy="7" r="5" fill="none" stroke="currentColor" strokeWidth={1.6} /></svg> 外部 agent 域（只读）</div>
            <div className="set-sub">
              Hermes 等外部系统的模型凭据<b>由外部自管，tridea 不存储、不经手、不显示</b>，只按 writer 归因。
            </div>
            <div style={{ marginTop: 8, display: 'flex', gap: 6, flexWrap: 'wrap' }}>
              {AGENT_LABELS.map((a) => (
                <span className="set-chip agent" key={a}>agent:{a}</span>
              ))}
            </div>
          </div>
        </div>
      </div>

      {/* ── T-58 写操作令牌（X-Tridea-Token）────────────────────────────────────
          这是「前端侧唯一的一把钥匙孔」。设计口径与 `CliPage.tsx:278-279` 完全对齐
          （读操作免 token；TRIDEA_TOKEN 写保护由服务端环境变量决定，配置后写操作必须带
          X-Tridea-Token，不匹配 401），**不另创第二份说法**。
          🚫 token 绝不进构建产物：这里只有「用户粘贴的运行期值 → localStorage」，
          没有硬编码、没有 import.meta.env 注入路径。 */}
      {/* E37/task-74：操作者身份 —— 与"写操作令牌"**同一个设置页、同一套存储方式**（localStorage + 订阅广播）。
          它是**可选**的：不填时请求里不加 `by`，后端按默认 `human` 记（与改动前逐字相同）。 */}
      <div className="card rise" id="operator" style={{ marginBottom: 14 }}>
        <div className="set-h2">
          <b>操作者身份</b>
          <span className="set-sub"><code>by</code> / <code>{OPERATOR_STORAGE_KEY}</code></span>
          <span className="set-chip off" style={{ marginLeft: 'auto' }}
            data-testid="operator-status-chip" data-operator-stored={operatorStored ? 'yes' : 'no'}>
            {operatorStored ? '本机已保存 · 未验证' : '本机未设置'}
          </span>
        </div>
        <div className="set-sub" style={{ marginBottom: 12 }}>
          这是可选的客户端身份声明，仅保存在本机浏览器；服务端不会据此确认调用者身份。
        </div>
        <div className="set-op-row">
          <label className="sr-only" htmlFor="operator-value">身份声明</label>
          <input
            className="set-inp"
            id="operator-value"
            data-testid="operator-input"
            type="text"
            value={operatorDraft}
            autoComplete="off"
            spellCheck={false}
            placeholder={operatorStored ? '留空不更改' : '例如 agent:demo-maintainer，可选'}
            onChange={(e) => setOperatorDraft(e.target.value)}
          />
          <button className="set-btn" data-testid="operator-save" disabled={!operatorDraft.trim()} onClick={handleSaveOperator}>
            保存声明
          </button>
          <button className="set-btn" data-testid="operator-clear" disabled={!operatorStored} onClick={handleClearOperator}>
            清除
          </button>
        </div>
        {operatorStored && (
          <div className="set-sub" data-testid="operator-current" style={{ marginTop: 8 }}>
            当前本机声明：<code>{operatorStored}</code>
          </div>
        )}
        {operatorMsg && <div className="set-sub" role="status" data-testid="operator-msg" style={{ marginTop: 8 }}>{operatorMsg}</div>}
      </div>

      <div className="card rise set-anchor" id="write-token" style={{ marginBottom: 14 }}>
        <div className="set-h2">
          <b>写操作令牌</b>
          <span className="set-chip off" style={{ marginLeft: 'auto' }}
            data-testid="write-token-status-chip" data-token-stored={writeTokenStored ? 'yes' : 'no'}>
            {writeTokenStored ? '本机已保存' : '本机未保存'}
          </span>
        </div>
        <div className="set-sub" style={{ marginBottom: 12 }}>
          本机保存不会验证令牌。服务端未设置 <code>TRIDEA_TOKEN</code> 时开放写入；设置后，缺少或不匹配的令牌会收到 401。读取无需令牌。
        </div>
        <div className="set-frow">
          <label htmlFor="write-token-value">令牌值{writeTokenStored ? '（已保存的值不回显）' : ''}</label>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
            <input
              id="write-token-value"
              className="set-inp set-token-input set-mono"
              style={{ flex: '1 1 220px', minWidth: 0 }}
              data-testid="write-token-input"
              type={showWriteToken ? 'text' : 'password'}
              value={writeTokenDraft}
              autoComplete="off"
              spellCheck={false}
              placeholder="粘贴服务端 TRIDEA_TOKEN 的值"
              onChange={(e) => { setWriteTokenDraft(e.target.value); setWriteTokenMsg(null) }}
            />
            <button className="set-btn" data-testid="write-token-reveal" title="显示 / 隐藏"
              onClick={() => setShowWriteToken((v) => !v)}>
              {showWriteToken ? <EyeOff size={13} /> : <Eye size={13} />}
              {showWriteToken ? '隐藏' : '显示'}
            </button>
            <button className="set-btn" data-testid="write-token-save"
              disabled={!writeTokenDraft.trim()} onClick={handleSaveWriteToken}>
              <Save size={13} /> 保存到本机
            </button>
            <button className="set-btn danger" data-testid="write-token-clear"
              disabled={!writeTokenStored} onClick={handleClearWriteToken}>
              清除令牌
            </button>
          </div>
          {writeTokenMsg && (
            <div className={writeTokenMsg.error ? 'set-err' : 'set-sub'} role={writeTokenMsg.error ? 'alert' : 'status'}
              data-testid="write-token-msg">{writeTokenMsg.text}</div>
          )}
        </div>
      </div>

      {/* ── 敏感身份令牌（X-Tridea-Sensitive-Token）────────────────────────────
          反方向的另一层门：写令牌回答「能不能写」，这一层回答「能不能**看见**」。
          后端真相 backend/app/sensitivity.py：头值逐字匹配 TRIDEA_SENSITIVE_TOKEN ⇒ 特权；
          缺失/错误 ⇒ 普通视图（连敏感项目是否存在都看不到）；服务端没配 env ⇒ 谁都不特权。
          🚫 同写令牌的铁律：这里只有「用户粘贴的运行期值 → localStorage」，
          没有硬编码、没有构建期注入 ⇒ 令牌绝不进构建产物。
          ⚠️ 值永不完整回显：已保存时只显示掩码（前 4 + 后 4，且过短时不显示片段）。 */}
      <div className="card rise set-anchor" id="sensitive-token" style={{ marginBottom: 14 }}>
        <div className="set-h2">
          <b>敏感身份令牌</b>
          <span className="set-sub"><code>{SENSITIVE_TOKEN_HEADER}</code></span>
          <span className="set-chip off" style={{ marginLeft: 'auto' }}
            data-testid="sensitive-token-status-chip" data-token-stored={sensitiveStored ? 'yes' : 'no'}>
            {sensitiveStored ? '本机已保存 · 未验证' : '本机未保存'}
          </span>
        </div>
        <div className="set-sub" style={{ marginBottom: 12 }}>
          <b>未配置时看不到敏感数据</b>：敏感项目及其子行（任务 / 纸条 / 需求 / 建议 / 谱系 / 文件…）
          在普通视图里完全不可见 —— 服务端按身份过滤，连「是否存在」都不显示，
          这不是加载失败。<b>这是特权凭据</b>：值是服务端环境变量
          <code>TRIDEA_SENSITIVE_TOKEN</code>，<b>不要放进构建产物</b>，也不要提交进仓库。
          服务端没配该变量时任何人都不是特权身份（fail-closed）；
          本机保存不会向服务端验证，错误的令牌只会得到普通视图（与「确实没有敏感数据」不可区分）。
          它和上面「写操作令牌」是<b>叠加的两层</b>，互不影响。
        </div>
        {sensitiveStored && sensitiveHint && (
          <div className="set-sub" data-testid="sensitive-token-hint" style={{ marginBottom: 12 }}>
            当前本机令牌：<code className="set-mono">{sensitiveHint}</code>
            （只显示前 4 / 后 4 位；完整值不回显，输入新值即覆盖）
          </div>
        )}
        <div className="set-frow">
          <label htmlFor="sensitive-token-value">令牌值{sensitiveStored ? '（已保存的值不回显）' : ''}</label>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
            <input
              id="sensitive-token-value"
              className="set-inp set-token-input set-mono"
              style={{ flex: '1 1 220px', minWidth: 0 }}
              data-testid="sensitive-token-input"
              type={showSensitive ? 'text' : 'password'}
              value={sensitiveDraft}
              autoComplete="off"
              spellCheck={false}
              placeholder="粘贴服务端 TRIDEA_SENSITIVE_TOKEN 的值"
              onChange={(e) => { setSensitiveDraft(e.target.value); setSensitiveMsg(null) }}
            />
            <button className="set-btn" data-testid="sensitive-token-reveal" title="显示 / 隐藏"
              onClick={() => setShowSensitive((v) => !v)}>
              {showSensitive ? <EyeOff size={13} /> : <Eye size={13} />}
              {showSensitive ? '隐藏' : '显示'}
            </button>
            <button className="set-btn" data-testid="sensitive-token-save"
              disabled={!sensitiveDraft.trim()} onClick={handleSaveSensitiveToken}>
              <Save size={13} /> 保存到本机
            </button>
            <button className="set-btn danger" data-testid="sensitive-token-clear"
              disabled={!sensitiveStored} onClick={handleClearSensitiveToken}>
              清除令牌
            </button>
          </div>
          {sensitiveMsg && (
            <div className={sensitiveMsg.error ? 'set-err' : 'set-sub'} role={sensitiveMsg.error ? 'alert' : 'status'}
              data-testid="sensitive-token-msg">{sensitiveMsg.text}</div>
          )}
          <div className="set-sub" style={{ marginTop: 8 }}>
            保存 / 清除后本页会自动刷新一次，以按新身份重新取数；<b>其它已打开的标签页不会自动刷新</b>
            —— 清除令牌后请一并刷新或关闭它们，别让旧的特权视图留在屏幕上。
          </div>
        </div>
      </div>

      </section>
      <section aria-labelledby="models">
      <h2 id="models" className="set-anchor set-section-title">模型与生成</h2>
      <fieldset className="min-w-0" disabled={serverControlsDisabled}>
      {/* Chat + Embedding 左右并排（原型 grid 1fr 1fr） */}
      <div className="set-grid2" style={{ marginBottom: 14 }}>
        {/* Chat Provider */}
        <div className="card rise">
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 4 }}>
            <span className="set-dot" style={{ background: chatHealth === 'ok' ? 'var(--ok)' : chatHealth === 'fail' ? 'var(--danger)' : 'var(--border2)' }} />
            <b style={{ fontSize: 13.5 }}>Chat Provider</b>
            <span className={`set-chip ${chatHealth === 'ok' ? 'ok' : chatHealth === 'fail' ? 'warn' : 'off'}`} style={{ marginLeft: 'auto' }}>
              {chatHealth === 'ok' ? '健康' : chatHealth === 'fail' ? '测试失败' : '尚未测试'}
            </span>
          </div>
          <div className="set-sub" style={{ marginBottom: 12 }}>Spec / Combo 生成（被动工具，只被显式调用）</div>

          <div className="set-frow">
            <label>Base URL</label>
            <input className="set-inp set-mono" value={settings.chatBaseUrl}
              onChange={(e) => update('chatBaseUrl', e.target.value)} placeholder="https://api.openai.com/v1" />
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 5, marginTop: 2 }}>
              {baseUrlPresets.map((p) => (
                <button key={p.url} onClick={() => update('chatBaseUrl', p.url)}
                  className="set-seg"
                  style={{
                    fontSize: 10.5, padding: '2px 7px', display: 'inline-block',
                    borderColor: settings.chatBaseUrl === p.url ? 'var(--accent)' : 'var(--border2)',
                    color: settings.chatBaseUrl === p.url ? 'var(--accent-ink)' : 'var(--muted)',
                  }}>
                  {p.label}
                </button>
              ))}
            </div>
          </div>

          <div className="set-frow">
            <label>API Key</label>
            {chatKeyHint && !showChatKeyNew ? (
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <code style={{ background: 'var(--bg2)', padding: '8px 12px', borderRadius: 8, fontSize: 12.5 }} className="set-mono">
                  {chatKeyHint} ······ 已存储（原文不再回显）
                </code>
                <button className="set-btn" onClick={() => setShowChatKeyNew(true)}>更换</button>
              </div>
            ) : (
              <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                <input className="set-inp set-mono" type={showChatKey ? 'text' : 'password'}
                  value={settings.chatApiKey}
                  onChange={(e) => update('chatApiKey', e.target.value)}
                  placeholder="粘贴 API Key（保存后仅显示尾 4 位）" />
                <button className="set-btn" onClick={() => setShowChatKey(!showChatKey)} title="显示 / 隐藏">
                  {showChatKey ? <EyeOff size={14} /> : <Eye size={14} />}
                </button>
              </div>
            )}
          </div>

          <div className="set-frow">
            <label>Model</label>
            <input className="set-inp set-mono" value={settings.chatModel}
              onChange={(e) => update('chatModel', e.target.value)}
              list="chat-model-suggestions" placeholder="gpt-4o" />
            <datalist id="chat-model-suggestions">
              {chatModelPresets.map((m) => <option key={m} value={m} />)}
            </datalist>
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginTop: 4, flexWrap: 'wrap' }}>
            <button className="set-btn" onClick={() => handleTest('chat')}
              disabled={testing !== null || !chatTestKey}>
              {testing === 'chat' ? <Loader2 size={14} className="animate-spin" /> : null}
              测试连接
            </button>
            <span className="set-sub">
              {testResult?.target === 'chat'
                ? (testResult.success ? '上次测试：刚刚 ✓' : testResult.message)
                : '从未测试'}
            </span>
            <button className="set-btn" style={{ marginLeft: 'auto' }} onClick={handleSave}>
              保存
            </button>
          </div>
        </div>

        {/* Embedding Provider */}
        <div className="card rise">
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 4 }}>
            <span className="set-dot" style={{ background: embedHealth === 'ok' ? 'var(--ok)' : embedHealth === 'fail' ? 'var(--danger)' : 'var(--border2)' }} />
            <b style={{ fontSize: 13.5 }}>Embedding Provider</b>
            <span className={`set-chip ${embedHealth === 'ok' ? 'ok' : embedHealth === 'fail' ? 'warn' : 'off'}`} style={{ marginLeft: 'auto' }}>
              {embedHealth === 'ok' ? '健康' : embedHealth === 'fail' ? '测试失败' : '尚未测试'}
            </span>
          </div>
          <div className="set-sub" style={{ marginBottom: 12 }}>note 向量判重 · 项目方向相似度（基础设施，自动跑）</div>

          <div className="set-frow">
            <label>Base URL</label>
            <input className="set-inp set-mono" value={settings.embedBaseUrl}
              onChange={(e) => update('embedBaseUrl', e.target.value)} placeholder="https://api.openai.com/v1" />
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 5, marginTop: 2 }}>
              {baseUrlPresets.map((p) => (
                <button key={p.url} onClick={() => update('embedBaseUrl', p.url)}
                  className="set-seg"
                  style={{
                    fontSize: 10.5, padding: '2px 7px', display: 'inline-block',
                    borderColor: settings.embedBaseUrl === p.url ? 'var(--accent)' : 'var(--border2)',
                    color: settings.embedBaseUrl === p.url ? 'var(--accent-ink)' : 'var(--muted)',
                  }}>
                  {p.label}
                </button>
              ))}
            </div>
          </div>

          <div className="set-frow">
            <label>API Key</label>
            {embedKeyHint && !showEmbedKeyNew ? (
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <code style={{ background: 'var(--bg2)', padding: '8px 12px', borderRadius: 8, fontSize: 12.5 }} className="set-mono">
                  {embedKeyHint} ······ 已存储（原文不再回显）
                </code>
                <button className="set-btn" onClick={() => setShowEmbedKeyNew(true)}>更换</button>
              </div>
            ) : (
              <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                <input className="set-inp set-mono" type={showEmbedKey ? 'text' : 'password'}
                  value={settings.embedApiKey}
                  onChange={(e) => update('embedApiKey', e.target.value)}
                  placeholder="粘贴 API Key（保存后仅显示尾 4 位）" />
                <button className="set-btn" onClick={() => setShowEmbedKey(!showEmbedKey)} title="显示 / 隐藏">
                  {showEmbedKey ? <EyeOff size={14} /> : <Eye size={14} />}
                </button>
              </div>
            )}
          </div>

          <div className="set-frow">
            <label>Model</label>
            <input className="set-inp set-mono" value={settings.embedModel}
              onChange={(e) => update('embedModel', e.target.value)}
              list="embed-model-suggestions" placeholder="text-embedding-3-small" />
            <datalist id="embed-model-suggestions">
              {embedModelPresets.map((m) => <option key={m} value={m} />)}
            </datalist>
          </div>

          <div className="set-frow">
            <label>语义前缀（nemotron 专属）</label>
            <div className="set-sub" style={{ background: 'var(--bg2)', borderRadius: 8, padding: '8px 10px' }}>
              自动拼 <code>query: </code>/<code>passage: </code> 前缀进 input——任何网关都剥不掉，
              <b> new-api 兼容</b>；超长 <code>truncate=END</code>
            </div>
          </div>

          <div className="set-frow">
            <label>维度校验</label>
            <div className="set-sub">测试连接强制校验返回维度 == <b>2048</b>，不符即报错（1024 旧向量绝不静默混算）</div>
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginTop: 4, flexWrap: 'wrap' }}>
            <button className="set-btn" onClick={() => handleTest('embed')}
              disabled={testing !== null || !embedTestKey}>
              {testing === 'embed' ? <Loader2 size={14} className="animate-spin" /> : null}
              测试连接
            </button>
            <span className="set-sub">
              {testResult?.target === 'embed'
                ? (testResult.success ? '上次测试：刚刚 · 维度校验 2048 ✓' : testResult.message)
                : '从未测试'}
            </span>
            <button className="set-btn" style={{ marginLeft: 'auto' }} onClick={handleSave}>
              保存
            </button>
          </div>
        </div>
      </div>

      {/* 用量与归因（表格） */}
      <div className="card rise" style={{ marginBottom: 14 }}>
        <div className="set-h2">
          <b>用量与归因</b>
          <span className="set-sub">tridea 出钱，agent 背账——按 writer 分组</span>
        </div>
        {usage && usage.items.length > 0 ? (
          <table className="set-usetbl">
            <thead>
              <tr>
                <th>writer</th>
                <th>token</th>
                <th>调用次数</th>
                <th>最后活跃</th>
              </tr>
            </thead>
            <tbody>
              {usage.items.map((r) => (
                <tr key={r.actor}>
                  <td>
                    {r.actor === 'human'
                      ? <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}><User className="w-3.5 h-3.5" style={{ color: 'var(--muted)' }} /> human</span>
                      : <span className="set-chip agent">{r.actor}</span>}
                  </td>
                  <td className="set-mono set-sub" style={{ color: 'var(--muted)' }}>
                    {r.tokens == null ? '待接入' : r.tokens}
                  </td>
                  <td className="set-mono">{r.calls}</td>
                  <td className="set-sub">
                    {r.last_active ? fmtLocal(parseUtc(r.last_active)) : '—'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <div className="set-sub">
            暂无调用记录。tridea 域内的调用会计入；外部 agent 自行调用的 token 归属其自身。
          </div>
        )}
        {usage && !usage.token_attribution && (
          <div className="set-sub" style={{ marginTop: 8 }}>
            · token 列暂为占位：activity_log 未携带 token 归因字段，需后端补 writer→token 关联后方可显示真实值。
          </div>
        )}
      </div>

      {/* 整理队列与护栏 */}
      <div className="card rise" style={{ marginBottom: 14 }}>
        <div className="set-h2">
          <b>整理队列与护栏</b>
          <span className="set-sub">tridea 只入队，执行靠外部 agent 领取（领取制）</span>
        </div>

        <div className="set-rule" style={{ paddingTop: 0 }}>
          <div>
            <div style={{ fontSize: 12.5, fontWeight: 620, marginBottom: 2 }}>自动扇出（auto-combo / backfill）</div>
            <div className="set-sub">
              关闭时：新建 / 编辑笔记只入队自身 embedding，<b>不再自动派生</b>；手动「生成组合」始终可用。
            </div>
          </div>
          <button className={`set-sw${autoFanout ? ' on' : ''}`} onClick={() => {
            setAutoFanout(!autoFanout)
            markDraftDirty()
          }} aria-label="自动扇出开关" />
        </div>

        <div className="set-grid2-tight" style={{ marginTop: 12 }}>
          <div className="set-frow" style={{ marginBottom: 0 }}>
            <label>每代理日 token 上限</label>
            <input className="set-inp set-mono" value="待接入（后端未落字段）" readOnly style={{ opacity: .7 }} />
          </div>
          <div className="set-frow" style={{ marginBottom: 0 }}>
            <label>连续失败熔断阈值（次）</label>
            <input className="set-inp set-mono" value="待接入（后端未落字段）" readOnly style={{ opacity: .7 }} />
          </div>
        </div>

        <div style={{ display: 'flex', marginTop: 12 }}>
          <button className="set-btn" onClick={handleSave}>保存</button>
        </div>
      </div>

      {/* 提醒规则 */}
      <div className="card rise" style={{ marginBottom: 14 }}>
        <div className="set-h2">
          <b>提醒规则</b>
          <span className="set-sub">确定性规则，不烧 token</span>
        </div>
        {Object.entries(rules).map(([name, on]) => (
          <div className="set-rule" key={name}>
            <span style={{ fontSize: 12.5 }}>{name}</span>
            <button className={`set-sw${on ? ' on' : ''}`}
              onClick={() => setRules(prev => ({ ...prev, [name]: !prev[name] }))}
              aria-label={`${name}开关`} />
          </div>
        ))}
      </div>

      {/* 外观 */}
      <div className="card rise" style={{ marginBottom: 14 }}>
        <div className="set-h2">
          <b>外观</b>
          <span className="set-sub">与右上角切换器联动</span>
        </div>
        <div className="set-seg" style={{ display: 'inline-flex' }}>
          {THEMES.map((t) => (
            <button key={t.id} className={theme === t.id ? 'on' : ''} onClick={() => setTheme(t.id)}>
              {t.id === 'macaron' ? '马卡龙浅色' : t.label}
            </button>
          ))}
        </div>
      </div>

      {/* 高级参数（组合引擎） */}
      <div className="card rise" style={{ marginBottom: 14 }}>
        <button onClick={() => setShowAdvanced(!showAdvanced)}
          style={{ display: 'flex', alignItems: 'center', gap: 7, fontSize: 12.5, color: 'var(--muted)',
            background: 'none', border: 'none', cursor: 'pointer', padding: 0 }}>
          {showAdvanced ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
          高级 · 组合引擎参数（自动组合微调）
        </button>

        {showAdvanced && (
          <div style={{ marginTop: 14 }}>
            <div className="set-frow">
              <label style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span>组合相似度阈值</span>
                <span className="set-mono" style={{ color: 'var(--accent-ink)' }}>{settings.comboThreshold.toFixed(2)}</span>
              </label>
              <input type="range" min="0.3" max="0.95" step="0.05" value={settings.comboThreshold}
                onChange={(e) => update('comboThreshold', parseFloat(e.target.value))}
                style={{ width: '100%', accentColor: 'var(--accent)' }} />
              <div className="set-sub">影响自动组合的命中难度。</div>
            </div>

            <div className="set-frow">
              <label style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span>合并 / 去重相似度阈值</span>
                <span className="set-mono" style={{ color: 'var(--accent-ink)' }}>{settings.mergeThreshold.toFixed(2)}</span>
              </label>
              <input type="range" min="0.5" max="0.99" step="0.01" value={settings.mergeThreshold}
                onChange={(e) => update('mergeThreshold', parseFloat(e.target.value))}
                style={{ width: '100%', accentColor: 'var(--accent)' }} />
              <div className="set-sub">用于合并相似笔记 + 自动去重内容相近的组合。</div>
            </div>

            <div className="set-frow">
              <label style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span>推荐输入组合数</span>
                <span className="set-mono" style={{ color: 'var(--accent-ink)' }}>{settings.maxCombos}</span>
              </label>
              <input type="range" min="3" max="30" step="1" value={settings.maxCombos}
                onChange={(e) => update('maxCombos', parseInt(e.target.value))}
                style={{ width: '100%', accentColor: 'var(--accent)' }} />
              <div className="set-sub">AI 推荐时取多少条高分组合作为输入材料。</div>
            </div>

            <div className="set-grid2-tight">
              <div className="set-frow">
                <label style={{ display: 'flex', justifyContent: 'space-between' }}>
                  <span>最多候选数 (Top-K)</span>
                  <span className="set-mono">{settings.autoComboTopK}</span>
                </label>
                <input type="range" min="1" max="20" step="1" value={settings.autoComboTopK}
                  onChange={(e) => update('autoComboTopK', parseInt(e.target.value))}
                  style={{ width: '100%', accentColor: 'var(--accent)' }} />
              </div>
              <div className="set-frow">
                <label style={{ display: 'flex', justifyContent: 'space-between' }}>
                  <span>组合价值阈值</span>
                  <span className="set-mono">{settings.autoComboValueThreshold.toFixed(2)}</span>
                </label>
                <input type="range" min="0.1" max="0.9" step="0.05" value={settings.autoComboValueThreshold}
                  onChange={(e) => update('autoComboValueThreshold', parseFloat(e.target.value))}
                  style={{ width: '100%', accentColor: 'var(--accent)' }} />
              </div>
            </div>

            <div className="set-frow">
              <label style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span>单条笔记最多组合数</span>
                <span className="set-mono">
                  {settings.autoComboMaxPerNote >= 9999 ? '∞' : settings.autoComboMaxPerNote}
                </span>
              </label>
              {settings.autoComboMaxPerNote < 9999 && (
                <input type="range" min="1" max="50" step="1" value={settings.autoComboMaxPerNote}
                  onChange={(e) => update('autoComboMaxPerNote', parseInt(e.target.value))}
                  style={{ width: '100%', accentColor: 'var(--accent)' }} />
              )}
              <label style={{ display: 'flex', alignItems: 'center', gap: 7, marginTop: 6, cursor: 'pointer' }}>
                <input type="checkbox" checked={settings.autoComboMaxPerNote >= 9999}
                  onChange={(e) => update('autoComboMaxPerNote', e.target.checked ? 9999 : 15)}
                  style={{ accentColor: 'var(--accent)' }} />
                <span className="set-sub">无限制</span>
              </label>
            </div>
          </div>
        )}
      </div>

      </fieldset>
      </section>
      <section aria-labelledby="schedule">
      <h2 id="schedule" className="set-anchor set-section-title">定时与巡检</h2>
      <fieldset className="min-w-0" disabled={serverControlsDisabled}>
      {/* 定时任务 */}
      <div className="card rise" style={{ marginBottom: 14 }}>
        <div className="set-h2">
          <b>定时任务</b>
          <span className="set-sub">后台按计划触发融合</span>
        </div>
        <div className="set-rule" style={{ paddingTop: 0 }}>
          <div>
            <div style={{ fontSize: 12.5, fontWeight: 620 }}>定时自动组合</div>
            <div className="set-sub">
              {scheduleLastRun ? `上次触发：${fmtLocal(parseUtc(scheduleLastRun))}` : '尚未触发过'}
            </div>
          </div>
          <button className={`set-sw${settings.scheduledEnabled ? ' on' : ''}`}
            onClick={() => update('scheduledEnabled', !settings.scheduledEnabled)} aria-label="定时自动组合开关" />
        </div>
        {settings.scheduledEnabled && (
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginTop: 12, flexWrap: 'wrap' }}>
            <span className="set-sub">每</span>
            <input className="set-inp set-mono" style={{ width: 74, textAlign: 'center' }} type="number" min="1" max="999"
              value={settings.scheduledIntervalValue}
              onChange={(e) => update('scheduledIntervalValue', Math.max(1, parseInt(e.target.value) || 1))} />
            <select className="set-inp" style={{ width: 88 }} value={settings.scheduledIntervalUnit}
              onChange={(e) => update('scheduledIntervalUnit', e.target.value)}>
              <option value="minutes">分钟</option>
              <option value="hours">小时</option>
              <option value="days">天</option>
            </select>
            <span className="set-sub">触发一次</span>
          </div>
        )}
      </div>
      </fieldset>

      {/* 文件巡检定时（批次 2，2026-11-14）：与手动扫描共用单飞锁；批次 4 扩展扫描根管理 */}
      <div className="card rise" style={{ marginBottom: 14 }}>
        <div className="set-h2">
          <b>文件巡检定时</b>
          <span className="set-sub">
            {roots && roots.total > 1
              ? `扫描根 ${roots.total} 个（启用 ${roots.enabled_count}） · sha256 身份 · 只读 · 与手动扫描互斥`
              : '已配置扫描根 · sha256 身份 · 只读 · 与手动扫描互斥'}
          </span>
        </div>
        <fieldset className="min-w-0" disabled={serverControlsDisabled}>
        <div className="set-rule" style={{ paddingTop: 0 }}>
          <div>
            <div style={{ fontSize: 12.5, fontWeight: 620 }}>自动巡检</div>
            <div className="set-sub">
              {settings.fileScanEnabled
                ? `每 ${settings.fileScanIntervalHours} 小时一次（由调度器入队，后台执行）`
                : '关闭 —— 手动「扫描」按钮不受影响'}
            </div>
          </div>
          <button className={`set-sw${settings.fileScanEnabled ? ' on' : ''}`}
            onClick={() => update('fileScanEnabled', !settings.fileScanEnabled)} aria-label="文件巡检定时开关" />
        </div>
        {settings.fileScanEnabled && (
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginTop: 12, flexWrap: 'wrap' }}>
            <span className="set-sub">每</span>
            <input className="set-inp set-mono" style={{ width: 74, textAlign: 'center' }} type="number" min="1" max="999"
              value={settings.fileScanIntervalHours}
              onChange={(e) => update('fileScanIntervalHours', Math.max(1, parseInt(e.target.value) || 1))} />
            <span className="set-sub">小时触发一次</span>
          </div>
        )}
        </fieldset>

        {/* 扫描根管理（批次 4）：每次扫描顺序遍历全部启用根；caption 预算跨根合计 ≤20，不随根数放大 */}
        <div style={{ marginTop: 14, borderTop: '1px solid var(--border)', paddingTop: 10 }} data-scan-roots-frame>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <span style={{ fontSize: 12.5, fontWeight: 620 }}>扫描根</span>
            <span className="set-sub" data-scan-roots-summary>
              {roots
                ? `${roots.total} 个（启用 ${roots.enabled_count}）· 每次扫描顺序遍历全部启用根`
                : '根列表加载中…'}
            </span>
            <div style={{ flex: 1 }} />
            <input className="set-inp set-mono" style={{ width: 260, padding: '5px 10px', fontSize: 12 }}
              placeholder="新增根的绝对路径，如 X:/Workspace/work"
              value={newRoot}
              onChange={(e) => setNewRoot(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') addRoot() }}
              aria-label="新扫描根路径" />
            <button className="btn ghost" style={{ padding: '4px 10px', fontSize: 12 }}
              disabled={rootBusy !== null || !newRoot.trim()} onClick={addRoot}
              aria-label="添加扫描根">
              添加
            </button>
          </div>
          {rootMsg && (
            <div className="set-sub" style={{ marginTop: 6, color: rootMsgOk ? 'var(--ok-ink)' : 'var(--danger-ink)' }}
              data-scan-roots-msg>
              {rootMsg}
            </div>
          )}
          {rootsError && (
            <div className="set-sub" style={{ marginTop: 6, color: 'var(--danger-ink)' }} data-scan-roots-error>
              根列表取不到：{rootsError}
            </div>
          )}
          <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 6 }}>
            {(roots?.items || []).map((rt) => (
              <div key={rt.id} data-scan-root-row={rt.host_root}
                style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', fontSize: 12 }}>
                <button className="chip soft"
                  style={{ cursor: 'pointer',
                    ...(rt.enabled
                      ? { background: 'var(--accent-soft)', color: 'var(--accent-ink)', borderColor: 'var(--accent)' }
                      : { color: 'var(--muted)' }) }}
                  disabled={rootBusy === rt.id}
                  onClick={() => toggleRoot(rt)}
                  aria-label={rt.enabled ? `停用扫描根 ${rt.host_root}` : `启用扫描根 ${rt.host_root}`}
                  title={rt.enabled ? '点击停用（停用后不被扫描遍历）' : '点击启用'}>
                  {rt.enabled ? '启用' : '停用'}
                </button>
                <code style={{ fontSize: 11.5, wordBreak: 'break-all' }}>{rt.host_root}</code>
                <span className="set-sub">
                  首扫 {fmtStamp(rt.first_scan_at)} · 上次 {fmtStamp(rt.last_scan_at)}
                </span>
                <div style={{ flex: 1 }} />
                <button className="btn ghost" style={{ padding: '2px 8px', fontSize: 11.5, color: 'var(--danger-ink)' }}
                  disabled={rootBusy === rt.id} onClick={() => removeRoot(rt)}
                  aria-label={`删除扫描根 ${rt.host_root}`}
                  title="仅当该根没有任何已索引文件 / 仓库记录时可删（有引用会被后端 409 拒绝）">
                  删除
                </button>
              </div>
            ))}
            {roots && roots.items.length === 0 && (
              <div className="set-sub">还没有扫描根 —— 下次触发扫描时会保底建立用户数据目录下的 inbox 根。</div>
            )}
          </div>
        </div>
      </div>

      <fieldset className="min-w-0" disabled={serverControlsDisabled}>
      {/* 搜索引擎 */}
      <div className="card rise" style={{ marginBottom: 14 }}>
        <div className="set-h2">
          <b>搜索引擎</b>
          <span className="set-sub">AI 推荐时用于验证可行性</span>
        </div>
        {[
          { id: 'github', label: 'GitHub', description: '搜索开源项目和代码（推荐）' },
          { id: 'bing', label: 'Bing', description: '微软搜索，国内可能不稳定' },
          { id: 'duckduckgo', label: 'DuckDuckGo', description: '国外搜索引擎' },
          { id: 'baidu', label: '百度', description: '中文搜索质量最高，补中文命中率短板' },
          { id: 'wikipedia', label: 'Wikipedia', description: '验证概念/术语是否真实存在（中英双站，无 key 稳定）' },
        ].map((engine) => (
          <label key={engine.id} className="set-rule" style={{ cursor: 'pointer' }}>
            <div>
              <span style={{ fontSize: 12.5 }}>{engine.label}</span>
              <span className="set-sub" style={{ marginLeft: 8 }}>{engine.description}</span>
            </div>
            <input type="checkbox"
              checked={(settings.searchEngines || ['github']).includes(engine.id)}
              onChange={(e) => {
                const current = settings.searchEngines || ['github']
                const next = e.target.checked ? [...current, engine.id] : current.filter((id) => id !== engine.id)
                update('searchEngines', next.length ? next : ['github'])
              }}
              style={{ accentColor: 'var(--accent)', flexShrink: 0 }} />
          </label>
        ))}
      </div>

      {/* 高级 / 危险操作（虚线卡 + 折叠，原型同款） */}
      <div className="card rise" style={{ borderStyle: 'dashed', marginBottom: 14 }}>
        <details>
          <summary style={{ cursor: 'pointer', fontSize: 12.5, color: 'var(--muted)' }}>
            高级 / 危险操作（均需二次确认）
          </summary>
          <div style={{ display: 'flex', gap: 8, marginTop: 10, flexWrap: 'wrap' }}>
            {(['chat', 'embed'] as const).map((target) => {
              const armed = armedClear === target
              return (
                <button key={target} className={`set-btn danger${armed ? ' armed' : ''}`}
                  onClick={() => {
                    if (!armed) {
                      setArmedClear(target)
                      setTimeout(() => setArmedClear((cur) => (cur === target ? null : cur)), 3000)
                    } else {
                      setArmedClear(null)
                      if (target === 'chat') { update('chatApiKey', ''); setChatKeyHint(''); setShowChatKeyNew(true) }
                      else { update('embedApiKey', ''); setEmbedKeyHint(''); setShowEmbedKeyNew(true) }
                    }
                  }}>
                  {armed ? '再点一次确认清空' : (target === 'chat' ? '清空 Chat Key' : '清空 Embedding Key')}
                </button>
              )
            })}
          </div>
          <div className="set-sub" style={{ marginTop: 8 }}>
            清空后对应 provider 立即降级：判重停用 / 生成停用（被动工具退化为只读提示）。
            <b> 再次点击同一按钮 = 确认执行</b>。
          </div>
        </details>
      </div>

      </fieldset>
      <Link className="set-btn" to="#save-settings">返回保存区</Link>
      </section>
    </V4Shell>
  )
}
