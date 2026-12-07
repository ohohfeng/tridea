"""卡 d50be7be / 批A（0d198130）：**挂了守卫的端点**未声明的 query 参数一律 422 + 分页真的可全量枚举。

⚠️ 措辞收紧（批A 复核 F-3，2026-10-01）：本批**不是**"全局已封"—— `/api/health`、
`/api/agent/policy`、`/api/agent/status` 等 50 个不声明 query 参数的端点**仍静默 200**
（实测 `/api/health?x=1` ⇒ 200）。覆盖面由 `test_guard_coverage_is_explicit` 机械登记，
不靠这句话保证。

## 修前实测（生产容器 tridea，2026-10-01）

    GET /api/tasks?size=5&offset=100      → 与 ?size=5 首条 id 完全相同（offset 被静默丢弃）
    GET /api/tasks?size=5&limit=5         → 同上（limit 不存在）
    GET /api/tasks?size=5&repo_path=/x    → 同上（返回全部，不报错）
    GET /api/activity?size=5&offset=100   → 同上

FastAPI 对未声明的 query 参数不报错 ⇒ 调用方拿到一份看起来完全正常的错数据。
这是本仓「静默退化 → 假绿」家族的又一现场，也是全量审计经 HTTP 做不到的根因。

## 本文件四条腿

  ① 守卫判别力：矩阵里每个端点，塞一个未声明键 ⇒ 422，且报错文本里指得出那个键；
     负向对照（test_guard_is_not_a_no_op）：把守卫换成 no-op ⇒ 同一请求变 200，
     证明这条断言不是恒真。
  ② 合法调用不被误伤：同一端点用合法参数 ⇒ **不是守卫 422**（回归腿）。
     判据是"报错文本里不含 unknown query parameter"，而不是"状态码 != 422" ——
     有些端点对**合法但不足**的入参本来就回业务 422（如 reqpack 缺 material），
     那与守卫无关，不该被这条腿误判成"守卫误伤"。
  ③ 分页真的可用：造 7 张卡，用 page/size 翻完，取回 id 集合 == 库内全量且两页不重叠。
  ④ 零写入：全部探测结束后，库内 tasks 计数不变（探测不带副作用）。

子进程 + 临时库 + ASGITransport（不碰生产库/端口）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(BACKEND_ROOT))


#: 脚本模板。用 @@BACKEND@@ 占位而不是 %s —— body 里可能有 % 号，
#  用 % 格式化会在那里炸（本文件第一版就踩了：TypeError: not enough arguments）。
_SCRIPT_TEMPLATE = (
    "import asyncio, os, sys\n"
    "sys.path.insert(0, r'@@BACKEND@@')\n"
    "import app.models\n"  # noqa: F401  (register all models)
    "from app.database import init_db\n"
    "import httpx\n"
    "async def main():\n"
    "    await init_db()\n"
    "    from app.main import app\n"
    "    transport = httpx.ASGITransport(app=app)\n"
    "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
    "@@BODY@@"
    "\nasyncio.run(main())\n"
)


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
    script = _SCRIPT_TEMPLATE.replace(
        "@@BACKEND@@", str(BACKEND_ROOT)
    ).replace("@@BODY@@", textwrap.indent(bodyscript(script_body), "        "))
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-qpc-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "qpc.db")
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run(
        [PYTHON, "-c", script], capture_output=True, text=True, env=env,
        cwd=str(BACKEND_ROOT), timeout=180,
    )


# ---------------------------------------------------------------------------
# 端点矩阵：**每一个挂了守卫的端点**都要在这张表里出现（一行 = 一个 method/path）
#
# 这张表就是"防新端点漏挂守卫"的机械判据：
#   · 端点漏挂守卫 ⇒ test_unknown_query_is_422_on_every_endpoint 在它那行变红；
#   · 挂了守卫却忘了登记 ⇒ test_matrix_covers_every_guard_call 按实际路由与共享依赖归一后比对。
#
# 列：(标签, HTTP 方法, 路径, 合法 query 串, 未声明键)
# ---------------------------------------------------------------------------
ENDPOINTS = [
    ("tasks",            "GET",   "/api/tasks",                "size=5",        "offset=100"),
    ("tasks-stats",      "GET",   "/api/tasks/stats",          "",              "recent=7"),
    ("activity",         "GET",   "/api/activity",             "size=5",        "offset=100"),
    ("activity-latest",  "GET",   "/api/activity/latest",      "task_ids=nope", "size=5"),
    ("handoff",          "GET",   "/api/tasks/nope/handoff",   "",              "size=50"),
    ("projects",         "GET",   "/api/projects",             "size=5",        "repo_path=/x"),
    ("notes",            "GET",   "/api/notes",                "size=5",        "unjudgedd=true"),
    ("notes-summary",    "GET",   "/api/notes/summary",        "kind=issue",    "kindd=issue"),
    ("insights",         "GET",   "/api/insights",             "size=5",        "writerr=x"),
    ("combos",           "GET",   "/api/combos",               "size=5",        "min_levell=1"),
    ("jobs",             "GET",   "/api/jobs",                 "size=5",        "jobtype=x"),
    ("work",             "GET",   "/api/work",                 "limit=5",       "limitt=5"),
    ("work-stats",       "GET",   "/api/work/stats",           "",              "status=done"),
    ("search",           "GET",   "/api/search",               "q=zzz&limit=5", "limitt=5"),
    ("lineage",          "GET",   "/api/lineage",              "limit=5",       "offset=100"),
    ("lineage-tree",     "GET",   "/api/lineage/tree",         "",              "limit=200"),
    ("lineage-branches", "GET",   "/api/lineage/branches",     "",              "limit=200"),
    ("lineage-patch",    "PATCH", "/api/lineage/nope",         "",              "branch_lable=X"),
    ("lineage-revive",   "POST",  "/api/lineage/nope/revive",  "",              "notee=x"),
    ("lineage-merge",    "POST",  "/api/lineage/nope/merge",   "",              "notee=x"),
    ("lineage-fork",     "POST",  "/api/lineage/nope/fork",    "",              "notee=x"),
    ("specs",            "GET",   "/api/ai/specs",             "size=5",        "offset=5"),
    ("spec-thread",      "GET",   "/api/ai/specs/nope/thread", "",              "limit=5"),
    ("schedule",         "GET",   "/api/settings/schedule",    "",              "dayz=1"),
    ("usage",            "GET",   "/api/settings/usage",       "days=7",        "dayz=7"),
    ("reqpack",          "GET",   "/api/ai/specs/reqpack",     "combo_id=nope", "comboid=x"),
    # 卡 9e5905e5：`agent status` 新增 `raw` 参数时**被本矩阵当场抓到漏挂**（本行是补登记）
    ("agent-status",     "GET",   "/api/agent/status",         "",              "rawr=true"),
    # 卡 40175b4c：req-ledger 两个 GET 端点（查询 / 有效需求视图）——出生即挂守卫。
    # POST append / PATCH status **不挂守卫、显式登记于 _NO_QUERY_ENDPOINTS**：
    # 守卫在函数体内，FastAPI 的 body 校验先于它 —— body 缺失的探针请求轮不到守卫报
    # "unknown query"（实测抓到），与 POST /api/notes 等既有 body 写端点同形态。
    ("requirements",      "GET",   "/api/projects/nope/requirements",         "limit=5",        "afterid=5"),
    ("requirements-view", "GET",   "/api/projects/nope/requirements/view",    "budget_chars=99","cursorx=1"),
    # 文件巡检（卡 d8a8d7c7）：三个 GET 都挂了守卫。注意 /api/files/{location_id}
    # 不加筛选参数（详情页只按 id 取），故不进本矩阵，登记于 _NO_QUERY_ENDPOINTS。
    ("files",            "GET",   "/api/files",                "limit=5&host_path=E:/fixture.exe", "categoryx=/x"),
    ("files-runs",       "GET",   "/api/files/runs",           "limit=5",       "runidx=1"),
    ("files-search",     "GET",   "/api/files/search",         "q=abc&limit=5", "offsetx=1"),
    ("files-queue",      "GET",   "/api/files/queue",          "limit=5",       "bucketx=1"),
    ("files-dispose-q",  "GET",   "/api/files/dispose-queue",  "limit=5",       "statusx=1"),
    ("files-preview",    "GET",   "/api/files/{location_id}/preview", "",  "previewx=1"),
    # WS-F（卡 task-17）：issue 索引只读端点 —— 出生即挂守卫（filter 参数拼错必须 422，
    # 不能静默回全量；那正是「筛了却没筛」的假绿形态）
    ("issues",            "GET",   "/api/issues",                             "status=open",    "statuss=open"),
    # 卡 c0eec5ac：跨项目需复核聚合（只读；flag 拼错必须 422，不能静默回全量）
    ("req-needs-review", "GET",   "/api/requirements/derived/needs-review",   "size=5",        "flagg=conflict"),
]


BODY = r"""
from sqlalchemy import func, select
from app.database import async_session
from app.models.task import Task

# ── 造 7 张卡（>1 页；用于分页真的可全量枚举）────────────────────────────
for i in range(7):
    r = await c.post('/api/tasks', json={'title': 'qpc-%d' % i, 'source': 'agent:qpc'})
    assert r.status_code == 201, (i, r.status_code, r.text[:300])

async with async_session() as s:
    before_total = await s.scalar(select(func.count()).select_from(Task))


async def call(method, url):
    return await c.request(method, url)


# ── ① 未声明 query ⇒ 422（逐端点，逐个指得出那个键）──────────────────────
failures = []
for label, method, path, ok_q, bad_q in ENDPOINTS:
    sep = '&' if ok_q else ''
    url = '%s?%s%s%s' % (path, ok_q, sep, bad_q)
    r = await call(method, url)
    if r.status_code != 422:
        failures.append((label, method, url, r.status_code, r.text[:160]))
        continue
    blob = json.dumps(r.json().get('detail'), ensure_ascii=False)
    key = bad_q.split('=')[0]
    if key not in blob or 'unknown query parameter' not in blob:
        failures.append((label, method, url, 'detail-wrong', blob[:200]))
assert not failures, '未声明 query 未按契约 422（%d/%d）：%s' % (len(failures), len(ENDPOINTS), failures)

# ── ①b 同一端点两个不同未声明键都要 422（防"只白名单一个键"）────────────
r = await c.get('/api/tasks?size=5&repo_path=/x')
assert r.status_code == 422, (r.status_code, r.text[:200])
assert 'repo_path' in json.dumps(r.json(), ensure_ascii=False)
r = await c.get('/api/tasks?size=5&limit=5')
assert r.status_code == 422, (r.status_code, r.text[:200])

# ── ② 合法调用不被**守卫**误伤（回归腿）────────────────────────────────
#    判据是"不是守卫 422"（业务 422 合法存在，如 reqpack 缺 material），
#    所以看报错文本，不看状态码 —— 状态码会把业务 422 误判成守卫误伤。
for label, method, path, ok_q, _bad in ENDPOINTS:
    url = ('%s?%s' % (path, ok_q)) if ok_q else path
    r = await call(method, url)
    blob = json.dumps(r.json() if r.headers.get('content-type','').startswith('application/json') else r.text, ensure_ascii=False)
    assert 'unknown query parameter' not in blob, (label, method, url, r.status_code, blob[:200])

# ── ③ 分页真的可全量枚举（page 语义）───────────────────────────────────
async with async_session() as s:
    all_ids = set((await s.execute(select(Task.id))).scalars().all())
assert len(all_ids) == 7, all_ids

page1 = (await c.get('/api/tasks?page=1&size=4')).json()
page2 = (await c.get('/api/tasks?page=2&size=4')).json()
p1 = [t['id'] for t in page1['items']]
p2 = [t['id'] for t in page2['items']]
assert len(p1) == 4 and len(p2) == 3, (len(p1), len(p2))
assert not (set(p1) & set(p2)), '两页重叠 —— 分页不可用'
assert set(p1) | set(p2) == all_ids, (set(p1) | set(p2), all_ids)
assert page1['total'] == 7, page1['total']

# 同一次请求加 offset（服务端**没有**这个语义）⇒ 必须 422，而不是"看起来成功的同一页"
r = await c.get('/api/tasks?page=1&size=4&offset=4')
assert r.status_code == 422, (r.status_code, r.text[:200])

# ── ④ 零写入：探测不产生副作用 ─────────────────────────────────────────
async with async_session() as s:
    after_total = await s.scalar(select(func.count()).select_from(Task))
assert after_total == before_total == 7, (before_total, after_total)

print('PROBE-OK', len(ENDPOINTS), before_total)
"""


def test_unknown_query_is_422_on_every_endpoint():
    """★ 主判据：矩阵里 24 个端点 × 未声明键 ⇒ 守卫 422，且报错指得出那个键。"""
    body = "ENDPOINTS = " + repr(ENDPOINTS) + "\nimport json\n" + BODY
    r = run_http_script(body)
    assert_ok(r)
    assert "PROBE-OK" in r.stdout, r.stdout[-2000:]


def test_guard_is_not_a_no_op():
    """★ 负向对照：把守卫换成 no-op ⇒ 同一请求必须不再是守卫 422。

    这条防的是"永不失败的自检"：若守卫被删/被短路而断言照旧通过，本用例会红。
    变异只发生在子进程内存里（模块属性替换），不写回源文件。
    """
    body = r"""
import app.api.query_guard as qg
qg.reject_unknown_query = lambda *a, **k: None
import app.api.tasks as t
t.reject_unknown_query = qg.reject_unknown_query
r = await c.get('/api/tasks?size=5&offset=100')
assert r.status_code == 200, ('守卫被短路后仍非 200 ⇒ 本对照失去判别力', r.status_code)
print('MUTANT-OK')
"""
    r = run_http_script(body)
    assert_ok(r)
    assert "MUTANT-OK" in r.stdout, r.stdout[-2000:]


#: **无守卫端点**：本批之前就在、且**不声明任何 query 参数**的端点（/api/health、各 {id} 详情、
#: body 通道的写端点…）。它们不在本批范围内，但**必须被显式登记**而不是"没提" ——
#: 下面的 test_guard_coverage_is_explicit 会把这份清单与 OpenAPI 实测的"无 query 参数端点集"
#: **逐个对齐**（多一个/少一个都红），所以它不会悄悄腐化。
#:
#: ⚠️ 复核者 G-1 的原话意思：一份读起来像"全局已封"的自述，实际覆盖面只有一部分。
#:    这张表就是把"另一部分"写成可判事实。
_NO_QUERY_ENDPOINTS = [
    ("/api/health", "GET"),
    # 健康探针不声明 query，沿用旧 health 忽略 query 的兼容口径。
    ("/api/health/live", "GET"),
    ("/api/health/ready", "GET"),
    ("/api/work/stats", "GET"),
    # 文件巡检详情 / 原文 / 决策：按路径参数取，不接受任何 query（守卫仍挂，set() 白名单）
    ("/api/files/{location_id}", "GET"),
    ("/api/files/{location_id}/raw", "GET"),
    # R4 只读图片预览，无声明 query 参数，守卫 set() 白名单
    ("/api/files/{location_id}/preview", "GET"),
    ("/api/files/{location_id}/decide", "POST"),
    # P1 新增（2026-11-05）：均不接受 query
    ("/api/files/{location_id}/vision", "POST"),
    ("/api/files/repos", "GET"),
    ("/api/files/path-rules", "GET"),
    ("/api/files/path-rules", "POST"),
    ("/api/files/scan", "POST"),
    ("/api/files/index-paths", "POST"),
    # 批量决策：body 驱动，不接受 query（守卫不挂，显式登记）
    ("/api/files/decide-batch", "POST"),
    # 预批准批次（政策 A，卡 08bf3206）：四个新端点均不声明 query 参数。
    # （创建/关闭走 body，列表/导出无筛选面 —— 分页留给后续真需要时再挂守卫。）
    ("/api/files/approval-batches", "POST"),
    ("/api/files/approval-batches", "GET"),
    ("/api/files/approval-batches/{batch_id}/close", "POST"),
    ("/api/files/approval-batches/{batch_id}/export", "GET"),
    ("/api/files/tree", "GET"),
    # 批次 4（多扫描根）：扫描根管理四端点，均不接受 query（body 通道；同 path-rules 惯例）
    ("/api/files/roots", "GET"),
    ("/api/files/roots", "POST"),
    ("/api/files/roots/{root_id}", "PATCH"),
    ("/api/files/roots/{root_id}", "DELETE"),
    ("/api/agent/acquire", "POST"),
    ("/api/agent/release", "POST"),
    ("/api/agent/policy", "GET"),
    ("/api/ai/recommend", "POST"),
    ("/api/ai/specs/ingest", "POST"),
    ("/api/ai/specs/{spec_id}", "GET"),
    ("/api/ai/specs/{spec_id}", "PATCH"),
    ("/api/ai/specs/{spec_id}", "DELETE"),
    ("/api/ai/specs/{spec_id}/ingest", "PUT"),
    ("/api/ai/specs/{spec_id}/regenerate", "POST"),
    ("/api/ai/specs/{spec_id}/thread", "GET"),
    ("/api/ai/test-llm", "POST"),
    ("/api/combos/auto-trigger", "POST"),
    ("/api/combos/demand", "POST"),
    ("/api/combos/generate", "POST"),
    ("/api/combos/{combo_id}", "GET"),
    ("/api/combos/{combo_id}", "PATCH"),
    ("/api/insights", "POST"),
    ("/api/insights/{insight_id}/adopt", "POST"),
    # 老板 2026-10-06：新增「显式转任务」端点 —— 它无 query 参数，显式登记。
    ("/api/insights/{insight_id}/to_task", "POST"),
    # 卡 cf0dbd86：纸条恢复端点（与 delete 对称）。它**没有声明的 FastAPI query 参数** ——
    # `by` 是 `lease_gate._actor_from` 从 `request.query_params` **运行时读**的，不经 FastAPI 签名。
    ("/api/notes/{note_id}/restore", "POST"),
    ("/api/insights/{insight_id}/dismiss", "POST"),
    ("/api/insights/{insight_id}/revise", "POST"),
    ("/api/insights/{insight_id}/revisions", "GET"),
    ("/api/jobs/{job_id}", "GET"),
    ("/api/jobs/{job_id}/cancel", "POST"),
    ("/api/jobs/{job_id}/retry", "POST"),
    ("/api/notes", "POST"),
    ("/api/notes/judge", "POST"),
    ("/api/notes/{note_id}", "GET"),
    ("/api/notes/{note_id}", "PATCH"),
    ("/api/notes/{note_id}", "DELETE"),
    ("/api/projects", "POST"),
    ("/api/projects/{project_id}", "GET"),
    ("/api/projects/{project_id}", "PATCH"),
    ("/api/settings/schedule", "GET"),
    ("/api/settings/schedule", "PUT"),
    ("/api/tasks", "POST"),
    ("/api/tasks/schedule/plan", "GET"),
    ("/api/tasks/steps/{step_id}", "PATCH"),
    ("/api/tasks/{task_id}", "GET"),
    ("/api/tasks/{task_id}", "PATCH"),
    ("/api/tasks/{task_id}/done", "POST"),
    ("/api/tasks/{task_id}/note", "POST"),
    ("/api/tasks/{task_id}/steps", "POST"),
    ("/api/tasks/{task_id}/steps", "GET"),
    ("/api/work/stats", "GET"),
    ("/api/work/enqueue", "POST"),
    ("/api/work/{work_id}/claim", "POST"),
    ("/api/work/{work_id}/complete", "POST"),
    ("/api/work/{work_id}/fail", "POST"),
    # 卡 40175b4c：req-ledger 写端点（无 query 参数；守卫在函数体内会被 body 校验抢先，
    # 故不挂守卫、按既有 body 写端点惯例显式登记）
    ("/api/projects/{pid}/requirements", "POST"),
    ("/api/requirements/{entry_id}/status", "PATCH"),
    # B-mini 派生视图（只读，按项目全量返回；不消费 query）
    ("/api/projects/{pid}/requirements/derived", "GET"),
    # WS-G（2026-10-23 补复核）：`POST /api/tasks/{task_id}/review` 只经 body 收凭据，
    # 无 query 参数（同族 body 写端点惯例）
    ("/api/tasks/{task_id}/review", "POST"),
]


def _declared_query_map() -> dict[tuple[str, str], list[str]]:
    """从 **OpenAPI** 取每个 (path, method) 的**声明** query 参数名。

    ⚠️ 为什么不用 `app.routes`：本仓 FastAPI 版本的 `include_router` 把子路由包成
    `fastapi.routing._IncludedRouter` 包装对象，直接遍历 `app.routes` 只看到 19 个条目、
    其中 APIRoute 只有 `/api/health` 一个 —— **那样写出来的"普查"会遍历到 0 个 API 端点，
    是一条永不失败的自检**（本文件第一版就这么写的，实测 `enumerated: 0` 才发现）。
    `app.openapi()` 是**同一份路由表**的规范化视图：72 个操作、其中 22 个声明了 query 参数，
    与端点实现逐字对应，且不受包装层影响。
    """
    from app.main import app as fastapi_app

    out: dict[tuple[str, str], list[str]] = {}
    spec = fastapi_app.openapi()
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            if method.upper() in ("HEAD", "OPTIONS"):
                continue
            names = sorted(
                p["name"] for p in op.get("parameters", []) if p.get("in") == "query"
            )
            out[(path, method.upper())] = names
    return out


def _as_template(concrete: str, method: str, declared: dict) -> tuple[str, str] | None:
    """把矩阵里的**具体路径**（如 `/api/lineage/nope`）映射回 OpenAPI 的**模板**
    （`/api/lineage/{node_id}`）。

    为什么需要：矩阵为了让请求真的能打出去，路径里写的是具体值（`nope`、`deadbeef`），
    而 OpenAPI 里是占位符。直接比字符串会把 5 条**其实有守卫**的端点误报成"漏挂"
    （本文件第一次跑就是这么红的 —— 而它红得对：说明这条判据真的在比对真实路由表，
    不是空转）。
    """
    import re as _re

    for (tpl, m) in declared:
        if m != method:
            continue
        pattern = "^" + _re.sub(r"\\\{[^}]+\\\}", "[^/]+", _re.escape(tpl).replace(r"\\\{", "{").replace(r"\\\}", "}")) + "$"
        if _re.match(pattern, concrete):
            return (tpl, m)
    return None

def test_guard_coverage_is_explicit():
    """★ **遍历真实路由表**：声明了 query 参数的端点必须逐个有守卫，其余必须显式登记。

    为什么要有它（复核者 G-1）：本文件原先只做源码计数比对（守卫调用点数 == 手写矩阵行数），
    于是"有守卫的 24 个"被测到了，而"**没守卫的那些**"不在任何判据里 ——
    一份读起来像"全局已封"的自述，实际覆盖面只有一部分。这条把另一半也变成机械可判。

    三条判据 + 一条非空性断言（防"遍历到 0 个"的假绿）：
      ① 每个**声明了 query 参数**的操作 ⇒ 必须出现在矩阵 ENDPOINTS 里（= 有守卫）；
      ② 每个**没声明 query 参数**的操作 ⇒ 必须出现在 _NO_QUERY_ENDPOINTS 里（= 已登记）；
      ③ 两边数量都必须 > 0（否则说明遍历口径坏了，不是"全部合规"）；
      ④ 矩阵里不许有**幽灵行**（指向不存在的操作）。
    """
    declared = _declared_query_map()
    assert len(declared) >= 50, ("路由表枚举过少，判据不可信", len(declared))

    with_query = {k for k, v in declared.items() if v}
    without_query = {k for k, v in declared.items() if not v}
    assert with_query and without_query, (len(with_query), len(without_query))

    # 矩阵写的是具体路径，路由表里是模板 —— 先归一（见 _as_template 的说明）
    guarded = set()
    for _lbl, m, p, _ok, _bad in ENDPOINTS:
        tpl = _as_template(p, m, declared)
        assert tpl is not None, ("矩阵里的路径在真实路由表里找不到对应模板：%s %s" % (m, p))
        guarded.add(tpl)
    registered = set(_NO_QUERY_ENDPOINTS)

    # ① 声明了参数却不在矩阵里 ⇒ 漏挂（或忘了登记）
    missing = sorted(with_query - guarded)
    assert not missing, ("以下端点声明了 query 参数但不在矩阵里（漏挂守卫 / 忘了登记）：%s" % missing)
    # ② 没声明参数却没登记 ⇒ 覆盖面不可见
    unlisted = sorted(without_query - registered)
    assert not unlisted, (
        "以下端点没有 query 参数，但既不在 _NO_QUERY_ENDPOINTS 里也没挂守卫 —— "
        "新增端点必须显式回答「它要不要守卫」：%s" % unlisted
    )
    # ③ 反向：登记/矩阵里不许有幽灵行（指向真实路由表里不存在的操作）
    assert not (guarded - set(declared)), ("矩阵里有幽灵端点：%s" % sorted(guarded - set(declared)))
    assert not (registered - set(declared)), (
        "_NO_QUERY_ENDPOINTS 里有幽灵端点：%s" % sorted(registered - set(declared))
    )
    # ④ 登记表里的端点**必须真的没有** query 参数（否则是用登记掩盖漏挂）
    liars = sorted(k for k in registered if declared.get(k))
    assert not liars, ("登记为「无 query 参数」的端点其实声明了参数（应改挂守卫）：%s" % liars)


def test_coverage_test_is_not_vacuous():
    """★ 负向对照：把矩阵里**任意一行**删掉 ⇒ test_guard_coverage_is_explicit 必须红。

    这条防的是本文件第一版的病：那时它遍历 `app.routes` 得到 **0 个** API 端点，
    `assert not unclassified` 对空集合恒真 ⇒ **永不失败**。变异只在内存里做（不写回源文件）。
    """
    import pytest as _pytest

    declared = _declared_query_map()
    guarded = {(p, m) for _lbl, m, p, _ok, _bad in ENDPOINTS}
    victim = sorted({k for k, v in declared.items() if v} & guarded)[0]
    assert victim, "矩阵与真实路由表没有交集 ⇒ 判据本身就是空的"

    with _pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            sys.modules[__name__],
            "ENDPOINTS",
            [row for row in ENDPOINTS if (row[2], row[1]) != victim],
        )
        with _pytest.raises(AssertionError):
            test_guard_coverage_is_explicit()

def _effective_api_routes():
    from fastapi.routing import APIRoute
    from app.main import app

    for route in app.routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "effective_route_contexts"):
            for context in route.effective_route_contexts():
                if isinstance(context.original_route, APIRoute):
                    yield context


def _calls_query_guard(call, path):
    """Count the actual guard identity, respecting path-dispatched dependency branches."""
    import ast
    import inspect
    from app.api.query_guard import reject_unknown_query

    if not inspect.isfunction(call):
        return False
    call = inspect.unwrap(call)
    if not call.__module__.startswith("app."):
        return False
    tree = ast.parse(textwrap.dedent(inspect.getsource(call)))
    function = next(n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))

    def visit(node):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return False
        if isinstance(node, ast.If):
            test = node.test
            if (isinstance(test, ast.Compare) and len(test.ops) == len(test.comparators) == 1
                    and isinstance(test.ops[0], ast.Eq)
                    and ast.unparse(test.left) == "request.url.path"
                    and isinstance(test.comparators[0], ast.Constant)
                    and isinstance(test.comparators[0].value, str)):
                branch = node.body if path == test.comparators[0].value else node.orelse
                return any(visit(child) for child in branch)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and call.__globals__.get(node.func.id) is reject_unknown_query):
            return True
        return any(visit(child) for child in ast.iter_child_nodes(node))

    return any(visit(node) for node in function.body)


def _guarded_operations():
    guarded = set()
    enumerated = set()
    for route in _effective_api_routes():
        operations = {(route.path_format, method) for method in route.methods
                      if method not in {"HEAD", "OPTIONS"}}
        enumerated.update(operations)
        calls = [route.endpoint]
        pending = [route.dependant]
        seen = set()
        while pending:
            dependency = pending.pop()
            if dependency is None or id(dependency) in seen:
                continue
            seen.add(id(dependency))
            calls.append(dependency.call)
            pending.extend(dependency.dependencies)
        if any(_calls_query_guard(call, route.path_format) for call in calls):
            guarded.update(operations)
    return enumerated, guarded


def test_matrix_covers_every_guard_call():
    """Compare real guarded operations, deduplicating shared dependencies, to the matrix."""
    declared = _declared_query_map()
    enumerated, guarded = _guarded_operations()
    assert len(enumerated) >= 50 and set(declared) <= enumerated, (
        "actual route enumeration incomplete", sorted(set(declared) - enumerated))
    matrix = {_as_template(path, method, declared)
              for _label, method, path, _ok, _bad in ENDPOINTS}
    assert None not in matrix, "matrix contains an unregistered operation"
    assert len(matrix) == len(ENDPOINTS), "matrix contains duplicate operations"
    assert guarded == matrix, ("guard/matrix operations differ",
                               "missing guard", sorted(matrix - guarded),
                               "missing matrix row", sorted(guarded - matrix))


def test_matrix_detects_missing_guard():
    import pytest
    import app.api.tasks as tasks_api

    test_matrix_covers_every_guard_call()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(tasks_api, "reject_unknown_query", lambda *args, **kwargs: None)
        with pytest.raises(AssertionError, match="guard/matrix operations differ"):
            test_matrix_covers_every_guard_call()


def test_matrix_detects_missing_no_query_row():
    import pytest

    test_matrix_covers_every_guard_call()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sys.modules[__name__], "ENDPOINTS",
                   [row for row in ENDPOINTS if row[0] != "files-preview"])
        with pytest.raises(AssertionError, match="guard/matrix operations differ"):
            test_matrix_covers_every_guard_call()


def test_matrix_detects_unregistered_endpoint():
    import pytest
    import app.api.tasks as tasks_api
    from app.main import app

    test_matrix_covers_every_guard_call()
    routes, schema = list(app.router.routes), app.openapi_schema
    try:
        app.add_api_route("/api/qpc-unregistered-fixture", tasks_api.list_tasks, methods=["GET"])
        app.openapi_schema = None
        with pytest.raises(AssertionError, match="guard/matrix operations differ"):
            test_matrix_covers_every_guard_call()
    finally:
        app.router.routes[:] = routes
        app.openapi_schema = schema
    test_matrix_covers_every_guard_call()
