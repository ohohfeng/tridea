"""Desktop slice contracts; all fixtures are in memory (no app/DB imports)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "frontend/src"


def source(path):
    return (SRC / path).read_text(encoding="utf-8")


def test_shell_counts_use_shared_sql_stats_without_a_task_list_cap():
    shell = source("components/V4Shell.tsx")
    assert "getTasks(" not in shell
    assert "taskStats.data?.open_total" in shell
    assert "taskStats.data?.by_status.doing" in shell
    assert "subscribeTaskStats" in shell
    assert "计数暂不可用" in shell
    assert 'className="page-heading min-w-0 flex-1' in shell
    assert "theme-switcher shrink-0" in shell


def test_native_card_and_activity_controls_keep_semantic_hooks():
    tasks = source("pages/TasksPage.tsx")
    today = source("pages/TodayPage.tsx")
    assert re.search(r'<button\b[^>]*aria-expanded=\{isOpenCard\}[^>]*data-card-title=', tasks, re.S)
    assert 'aria-controls={`task-details-${t.id}`}' in tasks
    assert 'id={`task-details-${t.id}`} hidden={!isOpenCard}' in tasks
    assert 'aria-controls={`today-task-details-${t.id}`}' in today
    assert 'id={`today-task-details-${t.id}`} hidden={!isOpenCard}' in today
    assert re.search(r'<button\b[^>]*data-feed\b', tasks, re.S)
    assert re.search(r'<button\b[^>]*data-focus=', tasks, re.S)
    assert '<details className="review-details">' in tasks
    assert "侧栏任务数另含已受理" in tasks
    assert "await refreshAll()" in tasks
    assert "loadReviewItems()" in tasks
    assert "load(true)" in today
    insights = source("pages/InsightsPage.tsx")
    assert re.search(r"await insightToTask\(i.id\).*?await invalidateTaskStats\(\)", insights, re.S)
    for attribute in ("data-unchecked-done", "data-unchecked-done-recent", "data-unchecked-done-old",
                      "data-unchecked-done-pre-policy", "data-unchecked-done-post-policy",
                      "data-unchecked-policy-since", "data-unchecked-done-scope"):
        assert attribute + "=" in tasks


def _rgb(value):
    if value.startswith("#"):
        return tuple(int(value[i:i + 2], 16) / 255 for i in (1, 3, 5)) + (1,)
    values = [float(v) for v in re.findall(r"[\d.]+", value)]
    return tuple(v / 255 for v in values[:3]) + (values[3] if len(values) > 3 else 1,)


def _composite(fg, bg):
    return tuple(fg[i] * fg[3] + bg[i] * (1 - fg[3]) for i in range(3)) + (1,)


def _contrast(a, b):
    def luminance(c):
        linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in c[:3]]
        return sum(v * w for v, w in zip(linear, (.2126, .7152, .0722)))
    light, dark = sorted((luminance(a), luminance(b)), reverse=True)
    return (light + .05) / (dark + .05)


def test_contrast_fixture_rejects_the_original_pale_action_and_badge():
    assert _contrast(_rgb("#FFFFFF"), _rgb("#E79BB0")) < 3
    assert _contrast(_rgb("#E79BB0"), _rgb("#FBE7EC")) < 3
    # Confirmed dark-theme label failures from the R34 browser baseline.
    for foreground, background in (("#FFFFFF", "#98A0B0"), ("#6B5B8E", "#A992C4"),
                                   ("#8A7420", "#D9C77A"), ("#E7E9EE", "#E79BB0"),
                                   ("#4A5A3A", "#79C6A6")):
        assert _contrast(_rgb(foreground), _rgb(background)) < 4.5


@pytest.mark.parametrize("theme", ["macaron", "dark", "plain"])
def test_r34_indices_and_badge_pairs_have_normal_text_contrast(theme):
    css = source("index.css")
    selector = ":root" if theme == "macaron" else f":root[data-theme='{theme}']"
    block = re.search(re.escape(selector) + r"\s*\{(.*?)\n\}", css, re.S).group(1)
    variables = dict(re.findall(r"(--[\w-]+):\s*([^;]+);", block))

    def color(value):
        token = re.fullmatch(r"var\((--[\w-]+)\)", value.strip())
        return _rgb(variables[token.group(1)].strip() if token else value.strip())

    background = color("var(--bg)")
    card = _composite(color("var(--surface)"), background)
    targets = {
        "pages/FlowPage.tsx": (".fnode.new .idx", ".fnode.keep .idx", ".fb.new", ".fb.keep", ".fb.ext"),
        "pages/SettingsPage.tsx": (".set-chip.agent", ".set-chip.warn", ".set-btn.danger.armed"),
    }
    for path, selectors in targets.items():
        component = source(path)
        for target in selectors:
            rule = re.search(re.escape(target) + r"\s*\{([^}]+)\}", component).group(1)
            declarations = dict(re.findall(r"([\w-]+)\s*:\s*([^;]+)(?:;|$)", rule))
            surface = _composite(color(declarations["background"]), card)
            foreground = _composite(color(declarations["color"]), surface)
            ratio = _contrast(foreground, surface)
            assert ratio >= 4.5, (theme, target, ratio)


def test_translucent_surface_fixture_rejects_opaque_background_false_positive():
    # Black text on translucent black over white is actually high contrast.
    # Treating the rgba background's RGB as opaque black instead reports ratio 1.
    text = _rgb("#000000")
    translucent_surface = _rgb("rgba(0, 0, 0, .05)")
    naive_opaque_ratio = _contrast(text, translucent_surface)
    composed_surface = _composite(translucent_surface, _rgb("#FFFFFF"))
    actual_ratio = _contrast(text, composed_surface)
    assert naive_opaque_ratio < 3
    assert actual_ratio >= 4.5


@pytest.mark.parametrize("theme", ["macaron", "dark", "plain"])
def test_role_contrast_after_alpha_compositing(theme):
    css = source("index.css")
    selector = ":root" if theme == "macaron" else f":root[data-theme='{theme}']"
    block = re.search(re.escape(selector) + r"\s*\{(.*?)\n\}", css, re.S).group(1)
    variables = dict(re.findall(r"(--[\w-]+):\s*([^;]+);", block))
    color = lambda name: _rgb(variables["--" + name].strip())
    bg = color("bg")
    surfaces = [bg, color("bg2"), _composite(color("surface"), bg),
                _composite(color("surface2"), bg)]
    assert _contrast(color("action-text"), color("action-bg")) >= 4.5
    assert _contrast(color("action-text"), color("ok-ink")) >= 3
    badge = _composite(color("accent-soft"), surfaces[2])
    assert _contrast(color("accent-ink"), badge) >= 4.5
    for surface in surfaces:
        for role in ("muted", "accent-ink", "ok-ink", "warn-ink", "danger-ink"):
            assert _contrast(color(role), surface) >= 4.5, (theme, role, _contrast(color(role), surface))
        for role in ("focus-ring", "control-border"):
            assert _contrast(color(role), surface) >= 3, (theme, role)


def test_shared_stats_store_dedupes_and_discards_stale_generations():
    """Execute the production TS store with only its HTTP dependency replaced."""
    node = shutil.which("node")
    assert node, "Node is required for the frontend store contract"
    script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const ts = require(process.argv[1] + '/frontend/node_modules/typescript');
const calls = [];
const api = {getTaskStats: () => new Promise((resolve, reject) => calls.push({resolve, reject}))};
const moduleFixture = {exports: {}};
const code = ts.transpileModule(fs.readFileSync(process.argv[1] + '/frontend/src/services/taskStatsStore.ts', 'utf8'), {
  compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022}
}).outputText;
new Function('require', 'module', 'exports', code)(() => api, moduleFixture, moduleFixture.exports);
const store = moduleFixture.exports;
const states = [];
const unsubscribe = store.subscribeTaskStats(() => states.push(store.getTaskStatsSnapshot()));
const stats = n => ({open_total:n, by_status:{inbox:n,planned:0,doing:n},unchecked_done:{total:0}});
(async () => {
  const first = store.ensureTaskStats();
  assert.equal(store.ensureTaskStats(), first);
  assert.equal(calls.length, 1);
  assert.equal(store.invalidateTaskStats(), first);
  calls[0].resolve(stats(999));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.length, 2);
  assert.equal(store.getTaskStatsSnapshot().data, null);
  assert.ok(!states.some(s => s.data?.open_total === 999));
  calls[1].resolve(stats(503));
  await first;
  assert.equal(store.getTaskStatsSnapshot().data.open_total, 503);
  await store.ensureTaskStats();
  assert.equal(calls.length, 2);
  const failing = store.invalidateTaskStats();
  calls[2].reject(new Error('fixture unavailable'));
  await failing;
  assert.equal(store.getTaskStatsSnapshot().state, 'unavailable');
  assert.equal(store.getTaskStatsSnapshot().data, null);
  assert.equal(store.getTaskStatsSnapshot().staleData.open_total, 503);
  assert.ok(store.getTaskStatsSnapshot().updatedAt > 0);
  const empty = store.invalidateTaskStats();
  calls[3].resolve(stats(0));
  await empty;
  assert.equal(store.getTaskStatsSnapshot().state, 'ready');
  assert.equal(store.getTaskStatsSnapshot().data.open_total, 0);
  const realNow = Date.now;
  Date.now = () => realNow() + 60_001;
  const expired = store.ensureTaskStats();
  assert.equal(calls.length, 5);
  assert.equal(store.getTaskStatsSnapshot().data, null);
  assert.equal(store.getTaskStatsSnapshot().staleData.open_total, 0);
  calls[4].resolve(stats(42));
  await expired;
  Date.now = realNow;
  assert.equal(store.getTaskStatsSnapshot().data.open_total, 42);
  unsubscribe();
  console.log(JSON.stringify({requests:calls.length, states:states.map(s=>s.state), result:'pass'}));
})().catch(error => {console.error(error); process.exitCode = 1});
'''
    result = subprocess.run([node, "-e", script, str(ROOT)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["result"] == "pass"


def test_files_raw_post_auth_contract_without_real_file_actions():
    node = shutil.which("node")
    assert node
    script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const ts = require(process.argv[1] + '/frontend/node_modules/typescript');
const source = fs.readFileSync(process.argv[1] + '/frontend/src/pages/FilesPage.tsx', 'utf8');
const helpers = source.slice(source.indexOf('function fileWriteRequest('), source.indexOf('function errMsg('));
const code = ts.transpileModule(helpers, {compilerOptions:{target:ts.ScriptTarget.ES2022}}).outputText;
let token = '', notified = 0, status = 200;
const calls = [];
const fetchFixture = async (url, options) => {
  calls.push({url, options});
  return {ok:status===200,status,json:async()=>status===200?{ok:true}:{detail:'fixture missing token'}};
};
const api = new Function('getWriteToken','notifyWriteAuthRequired','WRITE_TOKEN_HEADER','window','fetch',
  'getSensitiveToken','SENSITIVE_TOKEN_HEADER',
  code + '; return {jpost,jpost2}')( ()=>token, ()=>{notified++}, 'X-Tridea-Token',
  {location:{origin:'http://fixture.invalid'}}, fetchFixture, () => '', 'X-Tridea-Sensitive-Token');
(async()=>{
  await api.jpost('/api/files/scan');
  assert.equal(calls[0].options.headers['X-Tridea-Token'],undefined);
  assert.equal(calls[0].options.headers['X-Tridea-Client'],'ui');
  token='fixture-only-token';
  await api.jpost2('/api/files/approval-batches',{ids:['fake-file']});
  assert.equal(calls[1].options.headers['X-Tridea-Token'],token);
  assert.equal(calls[1].options.body,JSON.stringify({ids:['fake-file']}));
  status=401;
  await assert.rejects(api.jpost('/api/files/scan'),e=>e.response.data.detail==='fixture missing token');
  await assert.rejects(api.jpost2('/api/files/fake-file/decide',{action:'keep'}));
  assert.equal(notified,2);
  const before = calls.length;
  await assert.rejects(api.jpost('https://external.invalid/api/files/scan'),/同源/);
  assert.equal(calls.length,before);
  console.log(JSON.stringify({result:'pass',requests:calls.length,notifications:notified}));
})().catch(error=>{console.error(error);process.exitCode=1});
'''
    result = subprocess.run([node, "-e", script, str(ROOT)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["result"] == "pass"
