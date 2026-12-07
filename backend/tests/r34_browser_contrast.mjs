// 在 frontend 中先运行 npm run build -- --outDir=<outside repo>。
// 显式设置绝对路径 R34_DIST、R34_OUT（全新仓外目录）、PLAYWRIGHT_MODULE、CHROME_PATH，
// 然后运行 node backend/tests/r34_browser_contrast.mjs [--expect-red] [--no-visual]。
// 可选凭证 R34_BUILD_RECEIPT + R34_SOURCE_MANIFEST 必须成对；未指定时只证明实际构建字节。
// 额外视觉门默认关闭；R34_VISUAL_CHECK 需配显式 R34_VISUAL_PLAYWRIGHT_MODULE。
import assert from 'node:assert/strict'
import http from 'node:http'
import { createHash, randomUUID } from 'node:crypto'
import net from 'node:net'
import path from 'node:path'
import { spawn } from 'node:child_process'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { extname, resolve, sep } from 'node:path'
import { existsSync, lstatSync, mkdirSync, readFileSync, realpathSync, statSync, writeFileSync } from 'node:fs'

// This is the only repository layout assumption; build and tool locations are caller inputs.
const REPO_ROOT = resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..')
const STARTED_AT = new Date().toISOString()
const RUN_ID = randomUUID()
const EXPECT_RED = process.argv.includes('--expect-red')
const NO_VISUAL = process.argv.includes('--no-visual')
const DETAIL_FIXTURE = true
const unknownArgs = process.argv.slice(2).filter((arg) => !['--expect-red', '--no-visual'].includes(arg))
const requiredEnv = ['R34_DIST', 'R34_OUT', 'PLAYWRIGHT_MODULE', 'CHROME_PATH']
const missingEnv = requiredEnv.filter((name) => !process.env[name]?.trim())
if (missingEnv.length) throw new Error(`Missing required absolute-path environment variables: ${missingEnv.join(', ')}`)
if (unknownArgs.length) throw new Error(`Unknown arguments: ${unknownArgs.join(', ')}`)

function envPath(name) {
  const value = process.env[name]
  if (value === undefined) return null
  // Windows rooted paths such as \\tmp and drive-relative C:tmp are not explicit absolute paths.
  const explicit = process.platform === 'win32' ? /^(?:[a-z]:[\\/]|[\\/]{2}[^\\/]+[\\/][^\\/]+)/i.test(value) : path.isAbsolute(value)
  assert.ok(value.trim() && explicit, `${name} must be an explicit absolute filesystem path`)
  return resolve(value)
}
function requireFile(file, label) { assert.ok(statSync(file).isFile(), `${label} must be a regular file: ${file}`) }
function containsPath(parent, child) {
  const relative = path.relative(parent, child)
  return !relative || (!path.isAbsolute(relative) && relative !== '..' && !relative.startsWith('..' + sep))
}
function canonicalFuturePath(target) {
  const remainder = []
  let current = target
  for (;;) {
    try { lstatSync(current); break } catch (error) {
      if (error.code !== 'ENOENT') throw error
      const parent = path.dirname(current)
      assert.notEqual(parent, current, `Cannot resolve output ancestor: ${target}`)
      remainder.unshift(path.basename(current)); current = parent
    }
  }
  return resolve(realpathSync(current), ...remainder)
}
function assertUnusedOutput(output) {
  let exists = true
  try { lstatSync(output) } catch (error) { if (error.code !== 'ENOENT') throw error; exists = false }
  assert.equal(exists, false, `Refusing to overwrite an existing test output: ${output}`)
}

const DIST = envPath('R34_DIST')
const OUT = envPath('R34_OUT')
const PLAYWRIGHT_MODULE = envPath('PLAYWRIGHT_MODULE')
const CHROME = envPath('CHROME_PATH')
const BUILD_RECEIPT_PATH = envPath('R34_BUILD_RECEIPT')
const SOURCE_MANIFEST_PATH = envPath('R34_SOURCE_MANIFEST')
const VISUAL_CHECK = envPath('R34_VISUAL_CHECK')
const VISUAL_PLAYWRIGHT_MODULE = envPath('R34_VISUAL_PLAYWRIGHT_MODULE')
assert.equal(Boolean(BUILD_RECEIPT_PATH), Boolean(SOURCE_MANIFEST_PATH), 'R34_BUILD_RECEIPT and R34_SOURCE_MANIFEST must be specified together')
assert.ok(!VISUAL_CHECK || VISUAL_PLAYWRIGHT_MODULE, 'R34_VISUAL_CHECK requires an explicit R34_VISUAL_PLAYWRIGHT_MODULE')
assert.ok(!VISUAL_PLAYWRIGHT_MODULE || VISUAL_CHECK, 'R34_VISUAL_PLAYWRIGHT_MODULE requires R34_VISUAL_CHECK')
assert.ok(statSync(DIST).isDirectory(), `R34_DIST must be a build directory: ${DIST}`)
for (const [label, file] of Object.entries({ PLAYWRIGHT_MODULE, CHROME_PATH: CHROME, R34_BUILD_RECEIPT: BUILD_RECEIPT_PATH, R34_SOURCE_MANIFEST: SOURCE_MANIFEST_PATH, R34_VISUAL_CHECK: VISUAL_CHECK, R34_VISUAL_PLAYWRIGHT_MODULE: VISUAL_PLAYWRIGHT_MODULE })) {
  if (file) requireFile(file, label)
}
assertUnusedOutput(OUT)
const canonicalOutput = canonicalFuturePath(OUT)
for (const input of [REPO_ROOT, DIST, PLAYWRIGHT_MODULE, CHROME, BUILD_RECEIPT_PATH, SOURCE_MANIFEST_PATH, VISUAL_CHECK, VISUAL_PLAYWRIGHT_MODULE].filter(Boolean)) {
  const canonicalInput = realpathSync(input)
  assert.ok(!containsPath(canonicalInput, canonicalOutput), `R34_OUT must be outside the repository and every build/tool input: ${input}`)
  assert.ok(!containsPath(canonicalOutput, canonicalInput), `R34_OUT must not contain a build/tool input: ${input}`)
}
const PNG_DIR = path.join(OUT, 'frames')
const REPORT = path.join(OUT, 'contrast-report.json')
const VISUAL_OUT = path.join(OUT, 'visual-check')
const VISUAL_CONFIG = path.join(OUT, 'visual-check.config.json')
const RUN_VISUAL = Boolean(VISUAL_CHECK) && !NO_VISUAL
let outputCreated = false
const themes = [
  { id: 'macaron', label: '马卡龙' },
  { id: 'dark', label: '深色玻璃' },
  { id: 'plain', label: '极简白' },
]
const viewports = [
  { name: 'desktop', width: 1440, height: 900 },
  { name: 'mobile', width: 375, height: 812 },
]
const now = '2026-11-29T00:00:00Z'

const project = (id, name, status = 'active') => ({
  id, name, slug: id, repo_path: null, status, completion: 0, tech_stack: [], direction: null,
  pain_points: null, last_activity_at: null, last_review_at: null, tags: [], is_locked: false,
  upstream_url: null, upstream_latest_version: null, upstream_known_version: null, upstream_checked_at: null,
  upstream_has_update: false, task_total: 0, task_done: 0, completion_derived: null,
  stability_days_derived: null, last_activity_at_derived: null, stability_days: null,
  created_at: now, updated_at: now,
})
const projects = [project('p-r34', 'R34 合成项目'), project('p-r34-dev', '开发中合成项目', 'developing')]
const note = {
  id: 'note-r34', content: '合成数据仅用于视觉对比度验收。', author: 'fixture', tags: [],
  embedding_status: 'ready', embedding_content_hash: null, embedding_error: null, is_active: true,
  kind: 'issue', status: 'open', consumed_at: null, consumed_reason: null,
  project_id: 'p-r34', priority: 1, judge_confidence: .9, judged_by: 'agent:fixture',
  judged_at: now, created_at: now, updated_at: now,
}
const insight = {
  id: 'insight-r34', kind: 'suggestion', target_project_id: 'p-r34', related_project_ids: [],
  title: 'R34 合成建议', rationale: '由隔离测试夹具返回，不含生产数据。', evidence: DETAIL_FIXTURE ? [{
    type: 'upstream', source: 'synthetic', url: 'https://example.invalid/R34-SYNTHETIC',
    latest_version: 'v0.2', known_version: 'v0.1', checked_at: now,
    project_id: 'p-r34', project_slug: 'r34-synthetic', local_version: 'v0.1',
    local_tag: 'v0.1', local_version_source: 'fixture', latest_published_at: now,
    upstream_last_commit_at: now, latest_body: 'Synthetic release notes',
    latest_body_truncated: true,
    latest_html_url: 'https://example.invalid/R34-SYNTHETIC/releases',
    latest_compare_url: 'https://example.invalid/R34-SYNTHETIC/compare',
  }] : [],
  risk: '低', risk_level: 'low', effort: 's', state: 'new', writer: 'agent:fixture', model: 'fixture',
  confidence: .9, computed_at: now, created_at: now, decision_note: null, decided_by: null,
  decided_at: null, revision: 1, revised_by: null, revised_at: null,
}
const combo = {
  id: 'combo-r34', content: 'R34 合成组合', content_en: 'synthetic combo', parent_ids: ['note-r34'],
  combo_level: 1, value_score: .8, combo_type: 'manual', source: 'fixture', is_active: true,
  stale_reason: null, source_job_id: null, created_at: now, category: 'practical',
  practicality_score: .8, tags: [], score_breakdown: {}, score_version: 2,
  rescore_status: 'success', rescored_at: now,
}
const lineageNodes = [
  { id: 'n-r34-0', node_type: 'adopt', source_ref: 'insight-r34', project_id: 'p-r34', note: 'R34 测试决策', actor: 'agent:fixture', root_id: 'n-r34-0', parent_id: null, title: '合成主线起点', branch_label: '', depth: 0, is_mainline: true, status: 'adopted', merged_from: [], created_at: now },
  ...Array.from({ length: 4 }, (_, i) => ({
    id: `n-r34-${i + 1}`, node_type: 'complete', source_ref: null, project_id: 'p-r34',
    note: '同一连续段，用于验证折叠徽标文字。', actor: 'agent:fixture', root_id: 'n-r34-0',
    parent_id: `n-r34-${i}`, title: `合成完成节点 ${i + 1}`, branch_label: '', depth: i + 1,
    is_mainline: true, status: 'adopted', merged_from: [], created_at: now,
  })),
]
const workItem = {
  id: 'work-r34', work_type: 'advisor', target_type: 'project', target_id: 'p-r34', status: 'pending',
  attempts: 0, result: '仅用于合成视觉检查', tokens_used: null, payload: {}, created_at: now, updated_at: now,
}
const schedule = {
  id: null, created_at: null, updated_at: null, enabled: false, auto_fanout_enabled: false,
  interval_value: 24, interval_unit: 'hours', chat_base_url: 'https://api.siliconflow.cn/v1',
  chat_api_key: '', chat_api_key_hint: '', has_chat_api_key: false, chat_model: 'fixture',
  embed_base_url: 'https://api.siliconflow.cn/v1', embed_api_key: '', embed_api_key_hint: '',
  has_embed_api_key: false, embed_model: 'fixture', combo_threshold: .6, merge_threshold: .85,
  max_combos: 10, auto_combo_top_k: 5, auto_combo_value_threshold: .35, auto_combo_max_per_note: 9999,
  last_run_at: null, file_scan_enabled: false, file_scan_interval_hours: 24,
  file_scan_last_run_at: null, search_engines: ['github'],
}
const roots = {
  items: [{ id: 'root-r34', host_root: 'X:/Workspace/temp/R34-synthetic', include_glob: '*', exclude_glob: '', enabled: true, first_scan_at: null, last_scan_at: null, created_at: now }],
  total: 1, enabled_count: 1,
}
const taskStats = {
  by_status: { inbox: 1, planned: 0, doing: 1, done: 0, dropped: 0 }, open_total: 2,
  unchecked_done: { total: 0, recent: 0, old: 0, recent_days: 7, pre_policy: 0, post_policy: 0, policy_since: null },
}
const specBase = {
  id: 'spec-r34', combo_id: null, name: 'R34 合成方案', summary: 'R34-SPEC-SUMMARY',
  spec_markdown: '# R34-SPEC-BODY\n\n这是隔离合成方案正文。[R34-MARKDOWN-LINK](https://example.invalid/R34-MARKDOWN) 与 `R34_INLINE_CODE`。\n\n```js\nconst R34_CODE_BLOCK = true\n```\n',
  doc_path: null, feasibility_score: .8, verified_sources: [], status: 'draft', created_at: now,
  attempt_count: 1, attempt_history: [], search_engine_used: 'fixture', improvement_notes: '',
  user_prompt: 'R34-SPEC-PROMPT', thread_id: 'thread-r34', parent_spec_id: 'spec-r34-prev',
  source_job_id: null, project_id: 'p-r34', truncated: false, role: 'architect',
  open_fusion_used: false, external_concepts: [], total_input_tokens: 0,
  total_output_tokens: 0, estimated_cost_usd: null,
}
const specThread = [
  { id: 'spec-r34-prev', name: 'R34 合成方案旧版', feasibility_score: .65, status: 'superseded', created_at: now, user_prompt: 'R34-V1', parent_spec_id: null, is_current: false },
  { id: 'spec-r34', name: 'R34 合成方案', feasibility_score: .8, status: 'draft', created_at: now, user_prompt: 'R34-V2', parent_spec_id: 'spec-r34-prev', is_current: true },
]
const apiRequests = []
const unhandledApi = []
const blockedExternal = []
const frameEvidence = []
const controls = []
let boundPort = null, visualResult = null

function responseFor(url) {
  const p = url.pathname
  if (p === '/api/projects') return { items: projects, total: projects.length }
  if (p === '/api/insights') {
    const state = url.searchParams.get('state')
    const items = !state || state === 'new' ? [insight] : []
    return { items, total: items.length }
  }
  if (p === '/api/notes') {
    const kind = url.searchParams.get('kind')
    const items = kind === 'issue' || !kind ? [note] : []
    return { items, total: items.length }
  }
  if (p === '/api/notes/summary') return { kind: 'issue', total: 1, items: [{ project_id: 'p-r34', open: 1, fixed: 0, other: 0, total: 1 }] }
  if (p === '/api/tasks/stats') return taskStats
  if (p === '/api/tasks') return { items: [], total: 0 }
  if (p === '/api/activity') return { items: [], total: 0 }
  if (p === '/api/activity/latest') return { items: {}, task_ids_requested: [], no_activity: [], requested: 0, found: 0, max_task_ids: 200 }
  if (p === '/api/combos') return { items: [combo], total: 1, category_counts: { practical: 1, technical: 0, creative: 0, literary: 0 }, combo_type_counts: { manual: 1, auto: 0 } }
  if (p === '/api/ai/specs') return { items: [specBase], total: 1 }
  if (/^\/api\/ai\/specs\/[^/]+\/thread$/.test(p)) return specThread
  if (/^\/api\/ai\/specs\/[^/]+$/.test(p)) return specBase
  if (p === '/api/lineage/tree') return { roots: ['n-r34-0'], nodes: lineageNodes }
  if (p === '/api/lineage/branches') return { totals: { nodes: lineageNodes.length, mainline_count: lineageNodes.length, unassigned_mainline_count: 0, branches: 0, converged: 0, unsettled: 0, parked_only: 0 }, branches: [], generated_at: now }
  if (p === '/api/lineage') return { items: [], total: 0 }
  if (p === '/api/settings/schedule') return schedule
  if (p === '/api/settings/usage') return { window_days: 7, since: now, token_attribution: false, items: [] }
  if (p === '/api/files/roots') return roots
  if (/^\/api\/projects\/[^/]+\/requirements\/view$/.test(p)) return { format: 'json', budget_chars: 5000, used_chars: 0, next_cursor: null, total_active: 0, count: 0, items: [] }
  if (/^\/api\/projects\/[^/]+\/requirements\/derived$/.test(p)) return { project: { id: 'p-r34', name: 'R34 合成项目' }, run: null, state: null, groups: [], totals: { groups: 0, entries: 0, flagged_groups: 0 } }
  if (/^\/api\/projects\/[^/]+\/requirements$/.test(p)) return { items: [], total: 0, count: 0, next_after_id: null, limit: 1, fts_mode: null }
  if (p === '/api/requirements/derived/needs-review') return { items: [], total: 0, count: 0, page: 1, size: 50, has_more: false, counts: { flagged: 0, conflict: 0, vague: 0, noise: 0 }, projects: 0, flag: 'flagged' }
  if (p === '/api/work/stats') return { by_status: { pending: 1, running: 0, done: 0, failed: 0, dead_letter: 0, conflict: 0 }, total: 1 }
  if (p === '/api/work') return { items: [workItem], total: 1 }
  if (p === '/api/agent/status') return { holder: null, expires_at: null, remaining_seconds: 0, is_expired: true, stale_seconds: 0 }
  if (p === '/api/agent/policy') return { policy_version: 23, sections: {} }
  unhandledApi.push(`${url.pathname}${url.search}`)
  return { __status: 404, detail: `No synthetic fixture for ${url.pathname}` }
}

const MIME = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml', '.png': 'image/png', '.woff2': 'font/woff2', '.json': 'application/json; charset=utf-8' }
const sha256 = (bytes) => createHash('sha256').update(bytes).digest('hex').toUpperCase()
function buildFile(relative) {
  assert.ok(typeof relative === 'string' && relative.length > 0 && !path.isAbsolute(relative) && !/^[a-z]:/i.test(relative), `Invalid build-relative file: ${relative}`)
  const normalized = relative.replaceAll('\\', '/')
  assert.ok(normalized.split('/').every((part) => part && part !== '.' && part !== '..'), `Invalid build-relative file: ${relative}`)
  const file = resolve(DIST, ...normalized.split('/'))
  assert.ok(containsPath(realpathSync(DIST), realpathSync(file)), `Build file escapes R34_DIST: ${relative}`)
  requireFile(file, relative)
  return { normalized, file }
}
function fileMeasurement(file, relative) {
  const bytes = readFileSync(file)
  return { path: relative, bytes: bytes.length, sha256: sha256(bytes) }
}
function receiptFiles(files, label) {
  assert.ok(Array.isArray(files) && files.length > 0, `${label}.files must be a nonempty array`)
  const seen = new Set()
  for (const entry of files) {
    assert.ok(entry && typeof entry.path === 'string' && entry.path && !path.isAbsolute(entry.path) && !/^[a-z]:/i.test(entry.path), `${label} has an invalid relative path`)
    const key = entry.path.replaceAll('\\', '/')
    assert.ok(key.split('/').every((part) => part && part !== '.' && part !== '..') && !seen.has(key), `${label} has an unsafe or duplicate path: ${entry.path}`)
    assert.ok(Number.isSafeInteger(entry.bytes) && entry.bytes >= 0 && /^[a-f\d]{64}$/i.test(entry.sha256), `${label} has invalid bytes/SHA256: ${entry.path}`)
    seen.add(key)
  }
  return new Map(files.map((entry) => [entry.path.replaceAll('\\', '/'), entry]))
}
function validateBuildProof() {
  const { file: indexPath } = buildFile('index.html')
  const index = fileMeasurement(indexPath, 'index.html')
  const html = readFileSync(indexPath, 'utf8')
  const references = [...new Set([...html.matchAll(/(?:src|href)\s*=\s*["']([^"']+\.(?:js|css)(?:\?[^"']*)?)["']/gi)].map((match) => match[1]))]
  const assets = references.map((asset) => {
    assert.ok(!/^(?:[a-z]+:|\/\/)/i.test(asset), `Build must reference local JS/CSS assets: ${asset}`)
    const { normalized, file } = buildFile(decodeURIComponent(asset.split('?')[0].replace(/^\//, '').replace(/^\.\//, '')))
    return fileMeasurement(file, normalized)
  })
  assert.ok(assets.length > 0, 'Build index must reference local CSS/JS assets')
  let sourceManifestSha256 = null, buildReceiptSha256 = null, sourceManifestFiles = null, verifiedBuildFiles = null
  if (BUILD_RECEIPT_PATH) {
    const receiptBytes = readFileSync(BUILD_RECEIPT_PATH)
    const manifestBytes = readFileSync(SOURCE_MANIFEST_PATH)
    const receipt = JSON.parse(receiptBytes.toString('utf8'))
    const manifest = JSON.parse(manifestBytes.toString('utf8'))
    assert.equal(receipt.exit_code, 0, 'Build receipt exit_code must be zero')
    assert.ok(Array.isArray(receipt.source_drift) && receipt.source_drift.length === 0, 'Build receipt must explicitly record empty source_drift')
    for (const key of ['output', 'source_manifest']) assert.ok(typeof receipt[key] === 'string' && path.isAbsolute(receipt[key]), `Build receipt ${key} must be absolute`)
    assert.equal(realpathSync(receipt.output), realpathSync(DIST), 'Build receipt output does not match R34_DIST')
    assert.equal(realpathSync(receipt.source_manifest), realpathSync(SOURCE_MANIFEST_PATH), 'Build receipt source_manifest does not match R34_SOURCE_MANIFEST')
    assert.ok(typeof receipt.cwd === 'string' && path.isAbsolute(receipt.cwd), 'Build receipt cwd must be absolute')
    assert.ok(Number.isFinite(Date.parse(receipt.started)) && Number.isFinite(Date.parse(receipt.finished)) && Date.parse(receipt.finished) >= Date.parse(receipt.started), 'Build receipt timestamps are invalid')
    sourceManifestSha256 = sha256(manifestBytes)
    assert.ok(/^[a-f\d]{64}$/i.test(receipt.source_manifest_sha256), 'Build receipt source_manifest_sha256 must be SHA256')
    assert.equal(sourceManifestSha256, receipt.source_manifest_sha256.toUpperCase(), 'Build receipt/source manifest SHA256 mismatch')
    assert.ok(typeof manifest.base === 'string' && /^[a-f\d]{40,64}$/i.test(manifest.base) && Number.isFinite(Date.parse(manifest.captured)), 'Source manifest base/captured fields are invalid')
    sourceManifestFiles = receiptFiles(manifest.files, 'Source manifest').size
    const expectedFiles = receiptFiles(receipt.files, 'Build receipt')
    for (const [relative, expected] of expectedFiles) {
      const actual = fileMeasurement(buildFile(relative).file, relative)
      assert.equal(actual.bytes, expected.bytes, `Build receipt byte mismatch: ${relative}`)
      assert.equal(actual.sha256, expected.sha256.toUpperCase(), `Build receipt SHA256 mismatch: ${relative}`)
    }
    for (const actual of [index, ...assets]) assert.ok(expectedFiles.has(actual.path), `Build receipt omits index/asset: ${actual.path}`)
    verifiedBuildFiles = expectedFiles.size
    buildReceiptSha256 = sha256(receiptBytes)
  }
  return {
    build: DIST, receipt: BUILD_RECEIPT_PATH, buildReceiptSha256, sourceManifest: SOURCE_MANIFEST_PATH,
    sourceManifestSha256, sourceManifestFiles, verifiedBuildFiles, index, assets,
    proofScope: BUILD_RECEIPT_PATH ? 'actual build bytes and supplied source-manifest SHA256/build receipt; source paths are not read' : 'actual index and referenced asset hashes only; sourceManifest is null; no frozen-source claim',
  }
}
function makeAppServer() {
  const distRoot = resolve(DIST)
  return http.createServer((req, res) => {
    const url = new URL(req.url || '/', 'http://127.0.0.1')
    if (url.pathname.startsWith('/api/')) {
      apiRequests.push({ method: req.method, path: url.pathname, query: url.search })
      if (req.method !== 'GET') {
        res.writeHead(405, { 'content-type': 'application/json' }); res.end(JSON.stringify({ detail: 'synthetic fixture is read-only' })); return
      }
      const body = responseFor(url)
      const status = body?.__status || 200
      if (body?.__status) delete body.__status
      res.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' })
      res.end(JSON.stringify(body))
      return
    }
    const pathname = decodeURIComponent(url.pathname)
    const target = resolve(distRoot, '.' + (pathname === '/' ? '/index.html' : pathname))
    if (target !== distRoot && !target.startsWith(distRoot + sep)) {
      res.writeHead(403); res.end('outside isolated fixture'); return
    }
    if (!existsSync(target)) { res.writeHead(404); res.end('synthetic static fixture not found'); return }
    res.writeHead(200, { 'content-type': MIME[extname(target)] || 'application/octet-stream', 'cache-control': 'no-store' })
    // The app's remote Google font is intentionally removed in this offline test fixture;
    // it is not part of the UI under test and otherwise prevents visual-check networkidle.
    let payload = readFileSync(target)
    if (path.basename(target).toLowerCase() === 'index.html') {
      let html = payload.toString('utf8').replace(/<link\b[^>]*href="https:\/\/fonts\.[^"\r\n]*"[^>]*>\s*/gi, '')
      // Every browser, including the installed visual checker, is kept offline by this served-only policy.
      html = html.replace('<head>', `<head><meta http-equiv="Content-Security-Policy" content="default-src 'self' data: blob:; script-src 'self' 'unsafe-inline' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; connect-src 'self'; font-src 'self' data:; img-src 'self' data: blob:; object-src 'none'; base-uri 'none'">`)
      const theme = url.searchParams.get('r34-theme')
      if (theme) {
        if (!themes.some((item) => item.id === theme)) { res.writeHead(400); res.end('invalid synthetic theme'); return }
        const init = `<script>document.documentElement.setAttribute('data-theme','${theme}');try{localStorage.setItem('v4-theme','${theme}')}catch(e){}</script>`
        html = html.replace('</head>', `${init}</head>`)
      }
      payload = Buffer.from(html, 'utf8')
    }
    res.end(payload)
  })
}

function getAvailablePort() {
  return new Promise((resolve, reject) => {
    const probe = net.createServer()
    probe.once('error', reject)
    probe.listen(0, '127.0.0.1', () => {
      const address = probe.address()
      probe.close((err) => err ? reject(err) : resolve(address.port))
    })
  })
}

function cssRgba(text) {
  const m = String(text).match(/rgba?\(([^)]+)\)/i)
  if (!m) return null
  const parts = m[1].split(',').map((v) => Number.parseFloat(v.trim()))
  if (parts.length < 3 || parts.slice(0, 3).some((n) => !Number.isFinite(n))) return null
  return { r: parts[0], g: parts[1], b: parts[2], a: parts.length > 3 && Number.isFinite(parts[3]) ? parts[3] : 1 }
}

const choose = (a, b) => {
  const mix = (x, y, t) => Math.round(x * t + y * (1 - t))
  return { r: mix(a.r, b.r, a.a), g: mix(a.g, b.g, a.a), b: mix(a.b, b.b, a.a), a: 1 }
}
function channel(v) { const x = v / 255; return x <= .04045 ? x / 12.92 : ((x + .055) / 1.055) ** 2.4 }
function luminance(c) { return .2126 * channel(c.r) + .7152 * channel(c.g) + .0722 * channel(c.b) }
function contrast(a, b) { const values = [luminance(a), luminance(b)].sort((x, y) => y - x); return (values[0] + .05) / (values[1] + .05) }

async function inspectVisibleR34Text(page, routeName, theme, viewportName) {
  return page.evaluate(({ routeName, theme, viewportName }) => {
    const parse = (input) => {
      const s = String(input).trim()
      const hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(s)
      if (hex) {
        const full = hex[1].length === 3 ? [...hex[1]].map((x) => x + x).join('') : hex[1]
        return { r: parseInt(full.slice(0, 2), 16), g: parseInt(full.slice(2, 4), 16), b: parseInt(full.slice(4, 6), 16), a: 1 }
      }
      const m = s.match(/rgba?\(([^)]+)\)/i)
      if (!m) return null
      const p = m[1].split(',').map((x) => Number.parseFloat(x.trim()))
      if (p.length < 3 || p.slice(0, 3).some((x) => !Number.isFinite(x))) return null
      return { r: p[0], g: p[1], b: p[2], a: p.length > 3 && Number.isFinite(p[3]) ? p[3] : 1 }
    }
    const blend = (fg, bg) => {
      const a = fg.a + bg.a * (1 - fg.a)
      if (!a) return { r: 0, g: 0, b: 0, a: 0 }
      return {
        r: (fg.r * fg.a + bg.r * bg.a * (1 - fg.a)) / a,
        g: (fg.g * fg.a + bg.g * bg.a * (1 - fg.a)) / a,
        b: (fg.b * fg.a + bg.b * bg.a * (1 - fg.a)) / a,
        a,
      }
    }
    const ch = (v) => { const n = v / 255; return n <= .04045 ? n / 12.92 : ((n + .055) / 1.055) ** 2.4 }
    const lum = (c) => .2126 * ch(c.r) + .7152 * ch(c.g) + .0722 * ch(c.b)
    const ratio = (a, b) => { const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x); return (hi + .05) / (lo + .05) }
    const rootStyle = getComputedStyle(document.documentElement)
    const accent = parse(rootStyle.getPropertyValue('--accent'))
    const accentSoft = parse(rootStyle.getPropertyValue('--accent-soft'))
    const same = (x, y) => !!x && !!y && Math.abs(x.r - y.r) <= 2 && Math.abs(x.g - y.g) <= 2 && Math.abs(x.b - y.b) <= 2 && Math.abs(x.a - y.a) <= .02
    const visible = (el) => {
      const s = getComputedStyle(el), r = el.getBoundingClientRect()
      return el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }) && r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden' && Number(s.opacity) > 0
    }
    const classText = (el) => typeof el.className === 'string' ? el.className : el.getAttribute('class') || ''
    const chainOf = (el) => { const xs = []; for (let p = el; p && p.nodeType === 1; p = p.parentElement) xs.push(p); return xs.reverse() }
    const rows = [], allVisibleText = []
    for (const el of document.querySelectorAll('body *')) {
      if (!visible(el)) continue
      const textNodes = [...el.childNodes].filter((n) => n.nodeType === Node.TEXT_NODE && n.textContent.trim())
      const renderedNodes = textNodes.filter((node) => {
        const range = document.createRange(); range.selectNodeContents(node)
        return [...range.getClientRects()].some((r) => r.width > 0 && r.height > 0)
      })
      const ownText = renderedNodes.map((n) => n.textContent.trim()).join(' ')
      if (!ownText || parseFloat(getComputedStyle(el).fontSize) === 0) continue
      const chain = chainOf(el)
      const styles = chain.map((node) => getComputedStyle(node))
      const fgRaw = styles.at(-1).color
      const fg = parse(fgRaw)
      if (!fg) throw new Error(`Unsupported foreground: ${fgRaw}`)
      let backgroundPixel = { r: 0, g: 0, b: 0, a: 0 }
      let textPixel = fg
      let opacity = 1
      const backgroundLayers = []
      // Flatten each descendant group before its parent's opacity, as CSS compositing requires.
      for (let i = chain.length - 1; i >= 0; i--) {
        const color = parse(styles[i].backgroundColor)
        if (color && color.a > 0) {
          backgroundPixel = blend(backgroundPixel, color)
          textPixel = blend(textPixel, color)
          backgroundLayers.unshift({ selector: chain[i].tagName.toLowerCase() + (classText(chain[i]) ? '.' + classText(chain[i]).trim().split(/\s+/).join('.') : ''), raw: styles[i].backgroundColor })
        }
        const groupOpacity = Number(styles[i].opacity)
        opacity *= groupOpacity
        backgroundPixel.a *= groupOpacity
        textPixel.a *= groupOpacity
      }
      const canvas = { r: 255, g: 255, b: 255, a: 1 }
      const bg = blend(backgroundPixel, canvas)
      const effective = blend(textPixel, canvas)
      const disabled = !!el.closest(':disabled,[aria-disabled="true"]')
      const rawBackgroundLayer = [...backgroundLayers].reverse().find((layer) => {
        const parsed = parse(layer.raw)
        return parsed && parsed.a > 0
      }) || null
      const rawBackground = rawBackgroundLayer ? parse(rawBackgroundLayer.raw) : canvas
      const rawContrastRatio = Number(ratio(fg, rawBackground).toFixed(3))
      const decorativeDot = ownText === '·' && rawContrastRatio < 4.5
      const eligibility = disabled ? 'excluded-disabled' : decorativeDot ? 'excluded-punctuation-separator' : 'included-visible-text'
      const textMeasurement = {
        route: routeName, theme, viewport: viewportName, text: ownText.slice(0, 100),
        selector: el.tagName.toLowerCase() + (classText(el) ? '.' + classText(el).trim().split(/\s+/).join('.') : ''),
        color: fgRaw, background: bg, ratio: Number(ratio(effective, bg).toFixed(3)), opacity: Number(opacity.toFixed(3)),
        rawBackground: rawBackgroundLayer?.raw || 'canvas:white', rawBackgroundLayer: rawBackgroundLayer?.selector || 'canvas',
        rawContrastRatio, disabled, eligibility, exclusionReason: disabled ? 'closest(:disabled,[aria-disabled="true"])' : decorativeDot ? 'exact text "·" and raw fg/bg ratio < 4.5' : null,
        backgroundLayers,
      }
      allVisibleText.push(textMeasurement)
      const matchesAccentText = same(fg, accent)
      const matchesAccentBg = backgroundLayers.some((layer) => same(parse(layer.raw), accent) || same(parse(layer.raw), accentSoft))
      const primary = !!el.closest('button.btn.primary, .wgate button.pri')
      const customTarget = el.matches('.fb, .fnode .idx, .lineage .foldbadge, .lineage .e2collapse, .lineage .lnkc, .lineage .n, .nav-cnt, .nav-lbl, .num, .set-chip, .r34-alpha-control')
      // Every rendered text is asserted, independent of its color role or selection.
      // Only DOM-disabled controls and the exact low-contrast dot separator are excluded and audited.
      if (eligibility !== 'included-visible-text' || opacity === 0) continue
      const rect = el.getBoundingClientRect()
      rows.push({
        route: routeName, theme, viewport: viewportName, text: ownText.slice(0, 100),
        selector: el.tagName.toLowerCase() + (classText(el) ? '.' + classText(el).trim().split(/\s+/).join('.') : ''),
        color: fgRaw, background: bg, ratio: Number(ratio(effective, bg).toFixed(3)),
        directAccentText: matchesAccentText, accentSurface: matchesAccentBg, primary, customTarget,
        disabled, opacity: Number(opacity.toFixed(3)), rect: { x: Math.round(rect.x), y: Math.round(rect.y), width: Math.round(rect.width), height: Math.round(rect.height) },
        backgroundLayers,
      })
    }
    const selectedChipCount = [...document.querySelectorAll('button.chip[aria-pressed="true"],button.chip.soft')].filter((el) => visible(el)).length
    return { themeApplied: document.documentElement.getAttribute('data-theme'), rows, allVisibleText, selectedChipCount }
  }, { routeName, theme, viewportName })
}

// The 500 ms settle covers the app's color/rise transitions after observable readiness.
async function settle(page) { await page.waitForTimeout(500) }
async function requireText(page, text) {
  await page.getByText(text, { exact: false }).first().waitFor({ state: 'visible', timeout: 12000 })
}
async function assertState(page, state) {
  const marker = {
    'projects-default': 'R34 合成项目', 'projects-developing': '开发中合成项目',
    'combos-selected': 'R34 合成组合', 'wall-issue': note.content,
    'recommend-role': 'R34 合成方案', specs: 'R34 合成方案',
    orch: '仅用于合成视觉检查', insights: 'R34 合成建议',
  }[state.label]
  if (marker) await requireText(page, marker)
  if (state.label === 'settings-advanced' || state.label.startsWith('settings-danger')) {
    await requireText(page, 'X:/Workspace/temp/R34-synthetic')
  }
  if (state.label === 'lineage-fold-closed') {
    await page.locator('.foldbadge').first().waitFor({ state: 'visible' })
    assert.match(await page.locator('.foldbadge').first().innerText(), /×[1-9]/)
    assert.equal(await page.locator('.e2collapse').count(), 0)
  }
  if (state.label === 'lineage-fold-open') {
    await page.locator('.e2collapse').first().waitFor({ state: 'visible' })
    await requireText(page, '合成完成节点 2')
  }
  if (state.label === 'settings-danger-open') {
    const danger = page.locator('details').filter({ has: page.getByText('高级 / 危险操作（均需二次确认）', { exact: true }) }).locator('button.set-btn.danger')
    assert.equal(await danger.count(), 2)
    for (const el of await danger.all()) assert.ok(await el.isVisible())
  }
  if (state.label === 'settings-danger-armed') {
    await page.locator('button.set-btn.danger.armed').waitFor({ state: 'visible' })
    await requireText(page, '再点一次确认清空')
  }
  if (state.label === 'spec-detail') {
    await requireText(page, '版本历史 (2)')
    await requireText(page, 'R34-SPEC-BODY')
    await page.locator('[data-testid="spec-project-row"]').getByRole('button', { name: 'R34 合成项目', exact: true }).waitFor()
    await page.locator('.prose a[href="https://example.invalid/R34-MARKDOWN"]').waitFor({ state: 'visible' })
    await requireText(page, 'R34_INLINE_CODE')
    assert.equal((await page.locator('.prose pre code').innerText()).trim(), 'const R34_CODE_BLOCK = true')
  }
  if (state.label === 'insight-detail') {
    await page.locator('[data-insight-detail-truncated]').waitFor({ state: 'visible' })
    await requireText(page, 'Synthetic release notes')
    await page.locator('[data-insight-detail] a[href="https://example.invalid/R34-SYNTHETIC/releases"]').waitFor({ state: 'visible' })
    await page.locator('[data-insight-detail] a[href="https://example.invalid/R34-SYNTHETIC/compare"]').waitFor({ state: 'visible' })
  }
}
async function runBrowserControls(page) {
  const primary = page.locator('button.btn.primary').first()
  await primary.waitFor({ state: 'visible' })
  const saved = await primary.evaluate((button) => {
    const elements = [button, ...button.querySelectorAll('*')]
    const old = elements.map((el) => el.getAttribute('style'))
    button.setAttribute('data-r34-mutation-control', '1')
    for (const el of elements) el.style.setProperty('color', '#fff', 'important')
    button.style.setProperty('background', '#E79BB0', 'important')
    button.style.setProperty('opacity', '1', 'important')
    return old
  })
  await settle(page)
  const mutated = await inspectVisibleR34Text(page, 'negative-primary', 'macaron', 'desktop')
  const bad = mutated.rows.find((row) => row.primary && row.ratio < 3)
  assert.ok(bad, 'original white/pale-pink mutation must produce contrast <3')
  assert.ok(!(bad.ratio >= 4.5), 'normal-text threshold must reject the original defect')
  controls.push({ type: 'original-white-on-pink', rejected: true, ...bad })
  await page.screenshot({ path: path.join(OUT, 'control-original-defect.png'), fullPage: true, animations: 'disabled' })
  await primary.evaluate((button, old) => {
    for (const [i, el] of [button, ...button.querySelectorAll('*')].entries()) {
      if (old[i] === null) el.removeAttribute('style'); else el.setAttribute('style', old[i])
    }
    button.removeAttribute('data-r34-mutation-control')
  }, saved)
  await page.evaluate(() => {
    const fixture = document.createElement('div')
    fixture.id = 'r34-transparent-fixture'
    fixture.style.cssText = 'position:fixed;top:20px;left:500px;background:#fff;padding:16px;z-index:9999;opacity:1'
    fixture.innerHTML = '<span class="r34-alpha-control" style="color:rgb(0,0,0);background:rgba(0,0,0,.05);font-size:16px">R34-TRANSPARENT-CONTROL</span>'
    document.body.appendChild(fixture)
  })
  const alpha = await inspectVisibleR34Text(page, 'transparent-background-control', 'macaron', 'desktop')
  const alphaRow = alpha.rows.find((row) => row.text === 'R34-TRANSPARENT-CONTROL')
  assert.ok(alphaRow && alphaRow.ratio > 17, 'black text on transparent black over white must pass composited measurement')
  const raw = await page.locator('.r34-alpha-control').evaluate((el) => ({ color: getComputedStyle(el).color, background: getComputedStyle(el).backgroundColor }))
  const rawRatio = contrast(cssRgba(raw.color), cssRgba(raw.background))
  assert.equal(rawRatio, 1, 'raw RGB interpretation must demonstrate the false failure')
  controls.push({ type: 'transparent-background-false-positive', rawRatio, accepted: alphaRow.ratio >= 4.5, ...alphaRow })
  await page.locator('#r34-transparent-fixture').evaluate((el) => el.remove())
  await settle(page)
  assert.equal(await page.locator('#r34-transparent-fixture,[data-r34-mutation-control]').count(), 0)
}

const states = [
  { name: 'default', route: 'projects' },
  { name: 'developing-selected', route: 'projects', action: async (page) => {
    const chip = page.getByRole('button', { name: '开发中 1', exact: true })
    await chip.waitFor({ timeout: 10000 }); await chip.click()
  } },
  { name: 'combo-category-selected', route: 'combos', action: async (page) => {
    const chip = page.getByText('实用 1', { exact: true }).first(); await chip.waitFor({ timeout: 10000 }); await chip.click()
  } },
  { name: 'wall-issue-selected', route: 'wall', action: async (page) => {
    const chip = page.locator('[data-view-option="issue-open"]'); await chip.waitFor({ timeout: 10000 }); await chip.click()
  } },
  { name: 'role-selected', route: 'recommend', action: async (page) => {
    const role = page.getByText('创意策划', { exact: true }).first(); await role.waitFor({ timeout: 10000 }); await role.click()
  } },
  { name: 'settings-advanced-and-root', route: 'settings', action: async (page) => {
    const advanced = page.getByText('高级 · 组合引擎参数（自动组合微调）', { exact: true }).first(); await advanced.waitFor({ timeout: 10000 }); await advanced.click()
  } },
  { name: 'lineage-fold-open', route: 'lineage', action: async (page) => {
    const expand = page.getByRole('button', { name: /全部展开/ }).first()
    await expand.waitFor({ timeout: 10000 }); await expand.click()
    await page.locator('.e2collapse').first().waitFor({ timeout: 10000 })
  } },
  { name: 'danger-open', route: 'settings', action: async (page) => {
    await page.getByText('高级 / 危险操作（均需二次确认）', { exact: true }).click()
    await page.getByRole('button', { name: '清空 Chat Key', exact: true }).waitFor({ state: 'visible' })
  } },
  { name: 'danger-armed', route: 'settings', action: async (page) => {
    await page.getByText('高级 / 危险操作（均需二次确认）', { exact: true }).click()
    await page.getByRole('button', { name: '清空 Chat Key', exact: true }).click()
    await page.locator('.set-btn.danger.armed').waitFor({ state: 'visible' })
  } },
  { name: 'detail', route: 'insights', action: async (page) => {
    await page.locator('[data-insight-detail-btn]').click()
    await page.locator('[data-insight-detail-truncated]').waitFor({ state: 'visible' })
  } },
  { name: 'spec-detail', route: 'spec-detail' },
  { name: 'lineage-fold-closed', route: 'lineage' },
]
const routes = [
  { name: 'projects', path: '/#/projects', required: ['.v4shell .btn.primary', '.chip.soft'] },
  { name: 'combos', path: '/#/combos', required: ['.v4shell .btn.primary', '.chip.soft'] },
  { name: 'flow', path: '/#/flow', required: ['.fb.new', '.fnode.new .idx'] },
  { name: 'inbox', path: '/#/inbox', required: ['[data-inbox-signpost] a', '.btn.primary'] },
  { name: 'wall', path: '/#/wall', required: ['[data-view-option="issue-open"]'] },
  { name: 'recommend', path: '/#/recommend', required: ['.btn.primary'] },
  { name: 'lineage', path: '/#/lineage', required: ['.foldbadge', '.lineage .lnkc'] },
  { name: 'settings', path: '/#/settings', required: ['[data-scan-root-row] button.chip.soft', '.set-mono'] },
  { name: 'specs', path: '/#/specs', required: ['button', '.v4shell .btn.primary'] },
  { name: 'requirements-derived', path: '/#/requirements-derived', required: ['.chip.soft'] },
  { name: 'orch', path: '/#/orch', required: ['[data-work-row]'] },
  { name: 'insights', path: '/#/insights', required: ['.btn.primary'] },
  { name: 'spec-detail', path: '/#/specs/spec-r34', required: ['[data-testid="spec-project-row"]', '.prose a', '.prose code'] },
]

let chromium
let appServer, browser
const frames = [], allMeasuredText = []
const pageErrors = []
const visualMatrix = []
const visualStates = [
  { label: 'projects-default', route: 'projects', state: 'default' },
  { label: 'projects-developing', route: 'projects', state: 'developing-selected', click: 'text=开发中 1' },
  { label: 'combos-selected', route: 'combos', state: 'combo-category-selected', click: 'text=实用 1' },
  { label: 'flow', route: 'flow', state: 'default' },
  { label: 'inbox', route: 'inbox', state: 'default' },
  { label: 'wall-issue', route: 'wall', state: 'wall-issue-selected', click: '[data-view-option="issue-open"]' },
  { label: 'recommend-role', route: 'recommend', state: 'role-selected', click: 'text=创意策划' },
  { label: 'lineage-fold-closed', route: 'lineage', state: 'lineage-fold-closed' },
  { label: 'lineage-fold-open', route: 'lineage', state: 'lineage-fold-open', click: 'text=全部展开' },
  { label: 'settings-advanced', route: 'settings', state: 'settings-advanced-and-root', click: 'text=高级 · 组合引擎参数（自动组合微调）' },
  { label: 'settings-danger-open', route: 'settings', state: 'danger-open', click: 'text=高级 / 危险操作（均需二次确认）' },
  { label: 'settings-danger-armed', route: 'settings', state: 'danger-armed', click: 'text=高级 / 危险操作（均需二次确认）; button.set-btn.danger', armedOnly: true },
  { label: 'specs', route: 'specs', state: 'default' },
  { label: 'spec-detail', route: 'spec-detail', state: 'spec-detail' },
  { label: 'insight-detail', route: 'insights', state: 'detail', click: '[data-insight-detail-btn]' },
  { label: 'requirements-derived', route: 'requirements-derived', state: 'default' },
  { label: 'orch', route: 'orch', state: 'default' },
  { label: 'insights', route: 'insights', state: 'default' },
]
try {
  const buildProof = validateBuildProof()
  assertUnusedOutput(OUT)
  mkdirSync(path.dirname(OUT), { recursive: true })
  // Exclusive creation also closes the preflight/create race; only our own output may get receipts.
  mkdirSync(OUT)
  outputCreated = true
  const browserTmp = path.join(OUT, 'tmp')
  mkdirSync(browserTmp)
  process.env.TEMP = browserTmp
  process.env.TMP = browserTmp
  process.env.TMPDIR = browserTmp
  ;({ chromium } = await import(pathToFileURL(PLAYWRIGHT_MODULE).href))
  writeFileSync(path.join(OUT, 'build-proof.json'), JSON.stringify(buildProof, null, 2) + '\n')
  writeFileSync(path.join(OUT, 'run.json'), JSON.stringify({ runId: RUN_ID, startedAt: STARTED_AT, pid: process.pid, script: fileURLToPath(import.meta.url), scriptSha256: sha256(readFileSync(fileURLToPath(import.meta.url))), build: DIST, output: OUT, playwrightModule: PLAYWRIGHT_MODULE, chrome: CHROME, visualRequested: RUN_VISUAL, expectedFrames: 108 }, null, 2) + '\n')
  mkdirSync(PNG_DIR)
  appServer = makeAppServer()
  const port = await getAvailablePort()
  await new Promise((resolve, reject) => { appServer.once('error', reject); appServer.listen(port, '127.0.0.1', resolve) })
  const baseUrl = `http://127.0.0.1:${port}`
  console.log(JSON.stringify({ event: 'isolated-built-app-started', baseUrl, dist: DIST, api: 'deterministic in-process synthetic JSON fixtures' }))
  browser = await chromium.launch({ executablePath: CHROME, headless: true })

  boundPort = port
  for (const viewport of viewports) {
    for (const visualState of visualStates) {
      const route = routes.find((item) => item.name === visualState.route)
      assert.ok(route, `unknown route ${visualState.route}`)
      for (const theme of themes) {
        const label = `${viewport.name}-${visualState.label}-${theme.id}`
        const context = await browser.newContext({ viewport: { width: viewport.width, height: viewport.height }, deviceScaleFactor: 1, serviceWorkers: 'block' })
        await context.route('**/*', (requestRoute) => {
          const url = requestRoute.request().url()
          if (url.startsWith(baseUrl + '/') || url.startsWith('data:') || url.startsWith('blob:')) return requestRoute.continue()
          blockedExternal.push({ label, url }); return requestRoute.abort('blockedbyclient')
        })
        const page = await context.newPage()
        page.on('pageerror', (error) => pageErrors.push({ label, type: 'pageerror', text: String(error.message).slice(0, 300) }))
        page.on('console', (message) => { if (message.type() === 'error') pageErrors.push({ label, type: 'console', text: message.text().slice(0, 300) }) })
        const url = `${baseUrl}/?r34-theme=${theme.id}${route.path.slice(1)}`
        try {
          const apiBefore = apiRequests.length
          await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 })
          await page.locator('.v4shell').waitFor({ timeout: 30000 })
          for (const selector of route.required) await page.locator(selector).first().waitFor({ timeout: 12000 })
          await page.waitForFunction((id) => document.documentElement.getAttribute('data-theme') === id, theme.id)
          const stateAction = states.find((item) => item.name === visualState.state && item.route === route.name)
          if (stateAction?.action) await stateAction.action(page)
          await settle(page)
          await assertState(page, visualState)
          if (viewport.name === 'desktop' && visualState.label === 'projects-default' && theme.id === 'macaron') await runBrowserControls(page)
          const info = await inspectVisibleR34Text(page, visualState.label, theme.id, viewport.name)
          assert.equal(info.themeApplied, theme.id, `${label}: theme failed to apply`)
          if (viewport.name === 'desktop' && route.name === 'orch') {
            const cards = await page.locator('[data-work-stats] > .grid > button[aria-pressed]').evaluateAll((buttons) => buttons.map((el) => ({ text:el.innerText, rect:el.getBoundingClientRect().toJSON(), children:[...el.children].map((child) => ({ tag:child.tagName, class:child.getAttribute('class'), text:child.innerText, rect:child.getBoundingClientRect().toJSON(), display:getComputedStyle(child).display, position:getComputedStyle(child).position })) })))
            assert.equal(cards.length, 6, `${label}: expected six rendered status cards`)
            assert.ok(cards.every((card) => card.children.length === 2 && card.children[0].rect.bottom <= card.children[1].rect.top + 1 && card.children[0].rect.width > 0 && card.children[1].rect.width > 0 && card.children.every((child) => ['block','flex','grid','flow-root'].includes(child.display) && !['absolute','fixed'].includes(child.position))), `${label}: invalid two-slot layout contract`)
            writeFileSync(path.join(OUT, `multilabel-dom-${theme.id}.json`), JSON.stringify({ selector:'[data-work-stats] > .grid > button[aria-pressed]', label, cards }, null, 2) + '\n')
          }
          const targetRows = info.rows
          allMeasuredText.push(...info.allVisibleText)
          assert.ok(targetRows.length >= 10, `${label}: intended text/control consumers absent`)
          frames.push(...targetRows)
          const name = label + '.png'
          await page.screenshot({ path: path.join(PNG_DIR, name), fullPage: true, animations: 'disabled' })
          const evidence = { label, theme: info.themeApplied, targetTextNodes: targetRows.length, syntheticApiRequests: apiRequests.slice(apiBefore), screenshot: path.join(PNG_DIR, name), failingTextNodes: targetRows.filter((row) => row.ratio < 4.5) }
          frameEvidence.push(evidence)
          writeFileSync(path.join(OUT, 'frame-evidence.json'), JSON.stringify(frameEvidence, null, 2) + '\n')
          console.log(JSON.stringify({ event: 'frame-complete', label, targetTextNodes: targetRows.length, failures: evidence.failingTextNodes }))
          const clicks = visualState.armedOnly ? ['text=高级 / 危险操作（均需二次确认）', 'text=清空 Chat Key'] : visualState.click ? [visualState.click] : []
          const verify = `(()=>{const txt=document.querySelector('.v4shell')?.innerText||'';if(document.documentElement.getAttribute('data-theme')!==${JSON.stringify(theme.id)})throw Error('R34 theme mismatch');if(txt.trim().length<100)throw Error('R34 blank page');${visualState.label === 'projects-default' ? "if(!txt.includes('R34 合成项目'))throw Error('project fixture absent');" : ''}${visualState.label === 'projects-developing' ? "if(!txt.includes('开发中合成项目'))throw Error('developing project absent');" : ''}${visualState.label === 'combos-selected' ? "if(!txt.includes('R34 合成组合')||!txt.includes('实用'))throw Error('combo fixture/state absent');" : ''}${visualState.label === 'wall-issue' ? "if(!txt.includes('合成数据仅用于视觉对比度验收。')||document.querySelector('[data-view-option=issue-open]')?.getAttribute('aria-pressed')!=='true')throw Error('wall selected state absent');" : ''}${visualState.label === 'lineage-fold-closed' ? "if(!document.querySelector('.foldbadge')||!txt.includes('合成主线起点'))throw Error('missing foldbadge/fixture');" : ''}${visualState.label === 'lineage-fold-open' ? "if(!document.querySelector('.e2collapse')||!txt.includes('合成完成节点 2'))throw Error('missing e2collapse/fixture');" : ''}${visualState.label === 'settings-advanced' ? "if(!txt.includes('X:/Workspace/temp/R34-synthetic'))throw Error('synthetic settings project absent');" : ''}${visualState.label === 'settings-danger-open' ? "if(document.querySelector('details:last-of-type')?.open!==true||!txt.includes('清空 Chat Key'))throw Error('danger details not open');" : ''}${visualState.label === 'settings-danger-armed' ? "if(!document.querySelector('.set-btn.danger.armed')||!txt.includes('再点一次确认清空'))throw Error('missing armed state');" : ''}${visualState.label === 'spec-detail' ? "if(!document.querySelector('.prose a')||!document.querySelector('.prose code')||!txt.includes('版本历史 (2)')||!document.querySelector('[data-testid=spec-project-row]')?.innerText.includes('R34 合成项目'))throw Error('spec detail fixture absent');" : ''}${visualState.label === 'insight-detail' ? "if(!document.querySelector('[data-insight-detail-truncated]')||!txt.includes('R34 合成建议'))throw Error('missing synthetic insight detail');" : ''}return true})()`
          visualMatrix.push({
            label, url, theme: theme.id === 'dark' ? 'dark' : 'light',
            viewport: { width: viewport.width, height: viewport.height }, settleMs: 500,
            nonTarget: viewport.name === 'mobile',
            multiLabelControlSelectors: route.name === 'orch' ? ['[data-work-stats] > .grid > button[aria-pressed]'] : [],
            preActions: [...clicks.map((click) => ({ click, waitMs: 500 })), { eval: verify }],
          })
        } catch (error) {
          await page.screenshot({ path: path.join(OUT, `harness-error-${label}.png`), fullPage: true }).catch(() => {})
          writeFileSync(path.join(OUT, `harness-error-${label}.txt`), String(error.stack) + '\n\n' + await page.locator('body').innerText().catch(() => 'unavailable'))
          throw error
        } finally { await context.close() }
      }
    }
  }

  assert.equal(visualMatrix.length, 108, 'Every run must cover 18 states × 3 themes × 2 viewports')
  assert.equal(controls.length, 2, 'Both original-defect and alpha controls must execute')
  const failures = frames.filter((row) => row.ratio < 4.5)
  const attemptedWrites = apiRequests.filter((request) => request.method !== 'GET')
  const visualConfig = {
    outDir: VISUAL_OUT,
    baselineDir: path.join(OUT, 'baseline'),
    executablePath: CHROME,
    playwrightModule: VISUAL_PLAYWRIGHT_MODULE,
    contrastMin: 4.5,
    overlapArea: 64,
    checkEmoji: true,
    shellSelectors: ['.v4shell header', '.v4shell aside'],
    panWorldSelectors: ['.lineage .world'],
    // Six queue-stat controls have an explicit number block above a label block.
    // Installed checker verifies exactly two visible, separated slots and still checks each for wrapping.
    multiLabelControlSelectors: ['[data-work-stats] > .grid > button[aria-pressed]'],
    watchSelectors: ['.v4shell .btn.primary', '.v4shell .chip.soft', '.fb.new', '.fnode.new .idx', '.lineage .foldbadge', '.lineage .lnkc', '[data-scan-root-row] button.chip.soft'],
    matrix: visualMatrix,
  }
  if (RUN_VISUAL) {
    mkdirSync(VISUAL_OUT)
    writeFileSync(VISUAL_CONFIG, JSON.stringify(visualConfig, null, 2) + '\n', 'utf8')
  }
  const report = {
    status: failures.length ? 'contrast-failures' : pageErrors.length || unhandledApi.length || attemptedWrites.length ? 'runtime-failures' : 'pass', mode: EXPECT_RED ? 'expected-red' : 'assert',
    run_id: RUN_ID, started_at: STARTED_AT, baseUrl, syntheticApi: true, build: DIST, buildProof,
    apiRequestCount: apiRequests.length, attemptedWrites, unhandledApi: [...new Set(unhandledApi)].sort(), blockedExternal,
    controls, frameEvidence: path.join(OUT, 'frame-evidence.json'),
    frameCombinations: visualMatrix.length, targetTextNodes: frames.length, pageErrors,
    assertionScope: 'all rendered own text, excluding only DOM-disabled controls and exact low-contrast dot separators',
    visualCheck: RUN_VISUAL ? VISUAL_CHECK : null,
    textAudit: {
      allVisible: allMeasuredText.length, evaluated: frames.length,
      disabled: allMeasuredText.filter((row) => row.eligibility === 'excluded-disabled').length,
      decorative: allMeasuredText.filter((row) => row.eligibility === 'excluded-punctuation-separator').length,
      failures: failures.length, minimumEvaluatedContrast: Math.min(...frames.map((row) => row.ratio)),
      eligibilityFile: path.join(OUT, 'all-visible-text-measurements.json'),
    },
    screenshotDir: PNG_DIR, screenshots: visualMatrix.map((frame) => frame.label + '.png'), visualConfig: RUN_VISUAL ? VISUAL_CONFIG : null,
    failures, selectedThemes: themes.map((t) => t.id), viewports,
    limits: { normalText: 4.5, contrast: 'WCAG sRGB relative luminance, ancestor rgba background compositing; nested opacity uses cumulative text opacity and per-layer background opacity' },
  }
  writeFileSync(path.join(OUT, 'target-text-measurements.json'), JSON.stringify(frames, null, 2) + '\n', 'utf8')
  writeFileSync(path.join(OUT, 'all-visible-text-measurements.json'), JSON.stringify(allMeasuredText, null, 2) + '\n', 'utf8')
  writeFileSync(path.join(OUT, 'screenshots.json'), JSON.stringify(visualMatrix.map((frame) => ({ label: frame.label, screenshot: path.join(PNG_DIR, frame.label + '.png') })), null, 2) + '\n', 'utf8')
  writeFileSync(REPORT, JSON.stringify(report, null, 2) + '\n', 'utf8')
  console.log(JSON.stringify({ status: report.status, runId: RUN_ID, mode: report.mode, screenshotFrames: visualMatrix.length, targetTextNodes: frames.length, failures: failures.length, pageErrors: pageErrors.length, unhandledApi: report.unhandledApi, attemptedWrites, report: REPORT, screenshots: PNG_DIR }, null, 2))
  for (const failure of failures.slice(0, 100)) console.log(`CONTRAST FAIL ${failure.route}/${failure.theme}/${failure.viewport} ${failure.selector} ${JSON.stringify(failure.text)} ${failure.ratio}:1 fg=${failure.color} bg=${JSON.stringify(failure.background)}`)
  if (pageErrors.length) console.log('PAGE ERRORS\n' + JSON.stringify(pageErrors, null, 2))
  if (unhandledApi.length) console.log('UNHANDLED FIXTURE ROUTES\n' + report.unhandledApi.join('\n'))
  if (EXPECT_RED) {
    if (!failures.length) { console.error('Expected baseline red, but all rendered target text passed'); process.exitCode = 2 }
  } else if (failures.length || pageErrors.length || unhandledApi.length || attemptedWrites.length) {
    process.exitCode = 1
  }
  await browser.close(); browser = null
  {
    if (RUN_VISUAL) {
      const visualArgs = [VISUAL_CHECK, '--config', VISUAL_CONFIG]
      console.log('RUN_VISUAL_CHECK ' + JSON.stringify(visualArgs))
      const result = await new Promise((resolve, reject) => {
        const child = spawn(process.execPath, visualArgs, { cwd: OUT, env: { ...process.env, PLAYWRIGHT_MODULE: VISUAL_PLAYWRIGHT_MODULE }, stdio: 'inherit' })
        const watchdog = setTimeout(() => child.kill(), 600000)
        child.once('error', (error) => { clearTimeout(watchdog); reject(error) })
        child.once('close', (code, signal) => { clearTimeout(watchdog); resolve({ code, signal }) })
      })
      visualResult = result
      if (result.code !== 0) {
        console.error('visual-check failed', result)
        process.exitCode = result.code || 2
      }
    }
  }
} catch (error) {
  console.error(error?.stack || String(error))
  process.exitCode = 2
} finally {
  let browserDisconnected = browser === null || browser === undefined
  if (browser) { await browser.close().catch(() => {}); browserDisconnected = !browser.isConnected() }
  if (appServer?.listening) await new Promise((resolve) => appServer.close(resolve))
  let portProbe = 'not-started'
  if (boundPort) portProbe = await new Promise((resolve) => {
    const socket = net.connect({ host: '127.0.0.1', port: boundPort })
    socket.once('connect', () => { socket.destroy(); resolve('OPEN-ERROR') })
    socket.once('error', (error) => resolve(error.code === 'ECONNREFUSED' ? 'closed-ECONNREFUSED' : String(error.code)))
    socket.setTimeout(2000, () => { socket.destroy(); resolve('timeout-INCONCLUSIVE') })
  })
  if (outputCreated) {
    const receipt = { runId: RUN_ID, finishedAt: new Date().toISOString(), exitCode: process.exitCode || 0, pid: process.pid,
      build: DIST, output: OUT, appServerListening: !!appServer?.listening, host: '127.0.0.1', port: boundPort,
      portProbe, browserDisconnected, visualResult, screenshotFrames: visualMatrix.length, targetTextNodes: frames.length,
      syntheticApiRequests: apiRequests.length, attemptedWrites: apiRequests.filter((r) => r.method !== 'GET'),
      unhandledApi: [...new Set(unhandledApi)], blockedExternal, controls }
    writeFileSync(path.join(OUT, 'cleanup-receipt.json'), JSON.stringify(receipt, null, 2) + '\n')
    console.log(JSON.stringify({ event: 'cleanup-receipt', ...receipt }))
  }
}
