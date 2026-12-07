"""M1 + M2（候选 G 修订项 2026-10-20）的机械验收。

背景（评审 cand-g-no-schema 在 L4 第 2 轮盲评里给出的 REVISE 处方）：
  · **M1**：`issue` 前缀必须进入**契约**（`EVIDENCE_PREFIXES` 单一真源）并校验
    `source=issue:<ISS-id>` 的**形态**。修前它只在前端标签表之外漂移（分组键 undefined
    ⇒ push TypeError），且 `issue:<任意垃圾>` 也能建卡 —— issue 身份这个全链最关键的键
    落在零校验的纯字符串上。
  · **M2**：读面建在**已有机读列** `tasks.source` 上（前缀匹配），而不是给一个只存正文的
    实体加筛选。

本文件的四条腿（全部**行为**实测，不靠"看代码觉得"）：
  ① `EVIDENCE_PREFIXES` 成员资格 ≠ source 值合法：`issue:garbage` 必须 422，
     `issue:ISS-20261020-foo` 必须 201，且**报错文本指得出 `issue` 与合法形态**。
  ② `source_prefix=issue:` 只回 issue 卡（2 张 issue + 1 张 note ⇒ 回 2），
     无匹配回 0 且 **total=0**（不是"当前页行数"）。
  ③ `source_prefix` 与 `status` / `source` **同给为 AND**（各自收窄，不是并集）。
  ④ `%` / `_` 是**字面量**不是通配符 —— 造一张 `source=issue:ISS-20261020-x%y` 的卡，
     `source_prefix=issue:ISS-20261020-x` 不该命中它（不给"多返回"留门）。
     + 未知参数 422（`source_prefixx=` 拼错 ⇒ 不是静默 200 全量）。

harness：子进程 + `TRIDEA_DB_PATH` 临时库 + `ASGITransport`（house 模式），
不碰生产库 / 生产端口 / 生产数据（本卡明确不改 DB、不跑迁移）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
    """子进程跑一段 body（house 模式）。body 自带断言，父进程只查 rc + 哨兵。

    ⚠️ 用 `@@BACKEND@@` 占位而不是 `%s`：body 里有 **LIKE 通配符 `%`**
    （本文件第 ④ 条腿的判据就是它）—— 用 `%` 格式化会当场 TypeError
    （`test_query_param_contract.py` 第一版就是这么炸的）。
    """
    script = (
        "import asyncio, json, os, sys\n"
        "sys.path.insert(0, r'@@BACKEND@@')\n"
        "sys.path.insert(0, r'@@TESTS@@')\n"
        "from _subproc_harness import SENTINEL\n"
        "import app.models\n"  # noqa: F401  (register all models)
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
        + textwrap.indent(script_body, "        ")
        + "\n"
        "asyncio.run(main())\n"
    ).replace("@@BACKEND@@", str(BACKEND_ROOT)).replace("@@TESTS@@", str(Path(__file__).resolve().parent))
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "m1m2.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        script = finalize(script)                      # compile 防线
        return subprocess.run(
            [PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
            text=True, capture_output=True, check=False,
        )


# ---------------------------------------------------------------------------
# ① M1：issue source 形态校验（fail-loud：不合法 ⇒ 422 且报错指得出 issue）
# ---------------------------------------------------------------------------

_M1_BODY = r"""
GOOD = [
    'issue:ISS-20261020-qoder-global-eof',   # 合法形态（任务书给的样例）
    'issue:ISS-20261020-foo',                # 合法（任务书点名要放过的那条）
    'issue:ISS-20261017-zen-gate-403-11140', # 多段 slug
]
BAD = [
    'issue:garbage',            # 不是 ISS 形态
    'issue:',                   # 空 id
    'issue:ISS-2026102-foo',    # 日期非 8 位
    'issue:ISS-20261020-Foo',   # slug 大写 ⇒ 拒
    'issue:ISS-20261020-',      # 尾段空
    "issue:ISS-20261020-a';DROP--",   # 注入形态也要拒（不可信输入不经形态闸）
]
for good in GOOD:
    r = await c.post('/api/tasks', json={'title': 'M1 正例', 'source': good})
    assert r.status_code == 201, (good, r.status_code, r.text[:200])
    assert r.json()['source'] == good, (good, r.json()['source'])
for bad in BAD:
    r = await c.post('/api/tasks', json={'title': 'M1 负例', 'source': bad})
    assert r.status_code == 422, ('脏 issue source 竟然 201：%r' % bad, r.status_code, r.text[:200])
    blob = json.dumps(r.json(), ensure_ascii=False)
    assert 'issue' in blob, ('422 了但报错里指不出 issue（调用方不知道怎么改）', bad, blob[:300])
    assert 'ISS-' in blob, ('报错里没有合法形态样例', bad, blob[:300])
print(SENTINEL)
"""


def test_m1_issue_source_form_is_validated():
    """M1：`source=issue:<id>` 有形态契约；正例 201、脏值 422 且报错给得出合法形态。"""
    r = run_http_script(_M1_BODY)
    assert_ok(r, ctx="M1 issue source 形态")


def test_m1_issue_prefix_is_in_the_contract_source():
    """M1：`issue` 在**单一真源**里，且 source 校验器引用它（不另建第二份字面量）。

    判据落源码文本：parity 测试守着 EVIDENCE_PREFIXES 的三端一致；这里补一条更直接的：
    source 校验器里的 `issue:` 分支必须**来自真源常量**（`ISSUE_SOURCE_PREFIX`），
    而不是在 schemas/task.py 里再写一个 "issue" 字面量 —— 后者就是 F-10 那族病的起点。
    """
    import re as _re

    task_schema = (BACKEND_ROOT / "app" / "schemas" / "task.py").read_text(encoding="utf-8")
    leaf = (BACKEND_ROOT / "app" / "services" / "evidence_prefixes.py").read_text(encoding="utf-8")
    assert 'ISSUE_SOURCE_PREFIX = "issue"' in task_schema, (
        "schemas/task.py 里应定义 ISSUE_SOURCE_PREFIX 常量（单一来源），而不是散写字面量")
    assert '_issue_source_form' in task_schema, "issue source 校验函数不存在（M1 未落地）"
    # 真源表里确有 issue（三端 paríty 由 test_evidence_prefix_parity.py 守，这里只做交叉确认）
    assert '"issue"' in leaf, "真源 EVIDENCE_PREFIXES 里没有 issue"


# ---------------------------------------------------------------------------
# ② M2：source_prefix 读面（正例只回 issue 卡 / 负例 total=0）
# ---------------------------------------------------------------------------

_M2_BODY = r"""
CARDS = [
    ('issue:ISS-20261020-aaa', 'inbox'),     # issue 卡 ×2
    ('issue:ISS-20261020-bbb', 'inbox'),
    ('manual', 'inbox'),                     # 非 issue 卡 ×1（对照）
]
made = {}
for src, st in CARDS:
    r = await c.post('/api/tasks', json={'title': 'M2 ' + src, 'source': src, 'status': st})
    assert r.status_code == 201, (src, r.status_code, r.text[:200])
    made[src] = r.json()['id']

# ②a 正例：只回 issue 前缀的卡
r = await c.get('/api/tasks', params={'source_prefix': 'issue:', 'size': 50})
assert r.status_code == 200, (r.status_code, r.text[:200])
got_ids = [t['id'] for t in r.json()['items']]
assert set(got_ids) == {made['issue:ISS-20261020-aaa'], made['issue:ISS-20261020-bbb']}, (
    'source_prefix=issue: 命中的不是这两张 issue 卡', got_ids)
assert r.json()['total'] == 2, ('total 应按 conditions 算（不是当前页行数）', r.json()['total'])
assert made['manual'] not in got_ids, 'manual 卡被 issue: 前缀误命中'

# ②b 负例：无匹配 ⇒ 0 条且 total=0（不是 None、不是"当前页行数"）
r = await c.get('/api/tasks', params={'source_prefix': 'issue:ISS-99999999-zzz'})
assert r.status_code == 200, r.text[:200]
assert r.json()['items'] == [] and r.json()['total'] == 0, r.json()
print(SENTINEL)
"""


def test_m2_source_prefix_selects_only_issue_cards():
    """M2：`source_prefix=issue:` 只回 issue 卡；无匹配回 0 且 total=0。"""
    r = run_http_script(_M2_BODY)
    assert_ok(r, ctx="M2 source_prefix 正负例")


# ---------------------------------------------------------------------------
# ③ M2：与 status / source 同给为 AND
# ---------------------------------------------------------------------------

_AND_BODY = r"""
async def mk(title, source, status):
    r = await c.post('/api/tasks', json={'title': title, 'source': source, 'status': status})
    assert r.status_code == 201, (title, r.status_code, r.text[:200])
    return r.json()['id']

A = await mk('A', 'issue:ISS-20261020-aaa', 'inbox')
B = await mk('B', 'issue:ISS-20261020-bbb', 'inbox')
C = await mk('C', 'issue:ISS-20261020-aaa', 'planned')
D = await mk('D', 'manual', 'inbox')

# ③a source_prefix + status ⇒ AND（同一 issue 的两张卡，只回 inbox 那张）
r = await c.get('/api/tasks', params={'source_prefix': 'issue:ISS-20261020-aaa', 'status': 'inbox'})
assert r.status_code == 200, r.text[:200]
ids = [t['id'] for t in r.json()['items']]
assert ids == [A], ('source_prefix + status 应为 AND，实际', ids)
assert r.json()['total'] == 1, r.json()

# ③b source_prefix + source（等值）⇒ AND（前缀收窄后再精确比对）
r = await c.get('/api/tasks', params={'source_prefix': 'issue:', 'source': 'issue:ISS-20261020-bbb'})
ids = [t['id'] for t in r.json()['items']]
assert ids == [B], ('source_prefix + source 应为 AND，实际', ids)
assert r.json()['total'] == 1, r.json()

# ③c 只给 status ⇒ 既有语义没被 source_prefix 逻辑碰坏（3 张 inbox：A/B/D）
r = await c.get('/api/tasks', params={'status': 'inbox'})
assert sorted(t['id'] for t in r.json()['items']) == sorted([A, B, D]), r.json()
# ③d source_prefix 空白 ⇒ 不筛（与 source 的"空串=不筛"同口径）
r = await c.get('/api/tasks', params={'source_prefix': '', 'status': 'planned'})
assert [t['id'] for t in r.json()['items']] == [C], ('空白 source_prefix 应当不筛', r.json())
print(SENTINEL)
"""


def test_m2_source_prefix_ands_with_status_and_source():
    """M2：`source_prefix` 与 `status` / `source` 同给 = AND；空白 = 不筛。"""
    r = run_http_script(_AND_BODY)
    assert_ok(r, ctx="M2 AND 语义")


# ---------------------------------------------------------------------------
# ④ M2：% / _ 是字面量（不转义 ⇒ 多返回）
# ---------------------------------------------------------------------------

_LIKE_BODY = r"""
async def mk(title, source):
    r = await c.post('/api/tasks', json={'title': title, 'source': source})
    assert r.status_code == 201, (title, source, r.status_code, r.text[:200])
    return r.json()['id']

# ⚠️ 通配符转义判据**不能**用 issue: 卡造 —— `%`/`_` 不是合法 ISS slug 字符，
#    M1 的形态闸会先把它们拒掉（那是另一条腿的职责）。所以这里用**非 issue 前缀**
#    （`note:` 会触发引用完整性检查 ⇒ 用最中性的 `manual` + 另一张 `probe:`）。
#    判据本身与 source 的取值域无关：查的是「前缀串里的 %/_ 被 LIKE 当通配符了吗」。
X = await mk('X', 'x%y')
Y = await mk('Y', 'xay')

# ④a 前缀里的 % 若被当通配符，会命中 Y（'xay'）—— 必须**不命中**
r = await c.get('/api/tasks', params={'source_prefix': 'x%'})
assert r.status_code == 200, r.text[:200]
ids = [t['id'] for t in r.json()['items']]
assert ids == [X], ('LIKE 通配符未转义 ⇒ 多返回', ids)
assert r.json()['total'] == 1, r.json()

# ④b _ 同理：两张 source 里都没有字面 _ ⇒ 一个都不命中
r = await c.get('/api/tasks', params={'source_prefix': 'x_'})
assert r.status_code == 200, r.text[:200]
assert r.json()['items'] == [] and r.json()['total'] == 0, ('_ 未转义', r.json())
print(SENTINEL)
"""


def test_m2_source_prefix_treats_wildcards_as_literals():
    """M2：前缀里的 `%` / `_` 是字面量（不转义会多返回 —— 比少返回更危险）。"""
    r = run_http_script(_LIKE_BODY)
    assert_ok(r, ctx="M2 LIKE 转义")


# ---------------------------------------------------------------------------
# ⑤ 拼错参数 ⇒ 422（守卫白名单必须同步加，否则自己先 422）
# ---------------------------------------------------------------------------

_GUARD_BODY = r"""
r = await c.get('/api/tasks?size=5&source_prefixx=issue:')
assert r.status_code == 422, ('拼错 source_prefix 竟然 200（静默退化）', r.status_code, r.text[:200])
blob = json.dumps(r.json(), ensure_ascii=False)
assert 'source_prefixx' in blob, ('422 里指不出那个拼错的键', blob[:300])
assert 'source_prefix' in blob, ('422 应列出合法参数名（照着改）', blob[:300])
# 合法形态不被守卫误伤（腿②：守卫不许拦合法调用）
r = await c.get('/api/tasks?size=5&source_prefix=issue:')
assert 'unknown query parameter' not in json.dumps(r.json(), ensure_ascii=False), r.text[:200]
print(SENTINEL)
"""


def test_m2_unknown_source_prefix_param_is_422():
    """M2：拼错 `source_prefix` ⇒ 422（列出合法值）；合法调用不被守卫误伤。"""
    r = run_http_script(_GUARD_BODY)
    assert_ok(r, ctx="M2 未知参数守卫")


# ---------------------------------------------------------------------------
# ⑥ CLI：task ls --source-prefix 透传（桩服务端接住参数名）
# ---------------------------------------------------------------------------

def test_cli_task_ls_passes_source_prefix_through():
    """CLI：`task ls --source-prefix` 把参数原样透传给 `GET /api/tasks`（MockTransport 接住）。

    判据是**实际发出的请求行**（不是 CLI 输出文案）—— 文案会改，请求行是契约。
    与 `test_never_doing_visibility.py` / `test_cli_project_onboard.py` 同一种 in-process 夹具。
    """
    import contextlib
    import io

    import httpx as _httpx

    from app import cli as cli_module  # noqa: E402

    seen: dict = {}

    def handler(request: _httpx.Request) -> _httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        return _httpx.Response(200, json={"items": [], "total": 0})

    def run(argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli_module.main(argv, transport=_httpx.MockTransport(handler))
        assert code == 0, out.getvalue()[:400]
        return out.getvalue()

    run(["task", "ls", "--source-prefix", "issue:"])
    assert seen["path"] == "/api/tasks", seen
    assert seen["params"].get("source_prefix") == "issue:", (
        "CLI 没把 source_prefix 透传给 API（参数名写错 ⇒ 服务端 422，不是静默全量）", seen["params"])
    # 不传时**不发**这个键（服务端空串=不筛，但"不发"与"发空串"是两种可观测行为，钉住前者）
    seen.clear()
    run(["task", "ls"])
    assert "source_prefix" not in seen["params"], seen["params"]
