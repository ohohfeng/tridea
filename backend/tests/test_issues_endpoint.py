"""WS-F（卡 task-17）：`GET /api/issues` 六条判据 —— 含一条**否决测试**。

## 这六条各自在防什么

1. **正常读取** —— tmp 文件 + `TRIDEA_ISSUE_INDEX` 指向它 ⇒ 200 且字段齐。
   （不经 env 就打到生产的 `/host-ai/...`，测试会随生产文件漂移 ⇒ 不可复现。）
2. **文件缺失 ⇒ 503** 且 detail 里**指得出自救命令**（`issue_index.py`）。
3. **坏 JSON ⇒ 503**（不是 200 空列表）。
4. **过滤语义**：`?status=` 等值、`?project=` 含即中、两者 AND；统计字段**不过滤**（透传全量）。
5. **拼错参数 ⇒ 422** 且列出合法参数名（本仓铁律，与 query_guard 同源）。
6. **否决测试**：把「文件不存在」改成「回空列表 200」⇒ 用例 2 必须**变红**。
   这条防的是"永不失败的自检"：若有人（或未来的我）为了"让页面不报错"把 503 换成 200 空列表，
   第 2 条会当场抓住。变异只发生在子进程内存里，不写回源文件。

## 形态：子进程 + ASGITransport

与 `test_query_param_contract.py` 同构（不碰生产库/端口）；哨兵机制见 `_subproc_harness`。
`TRIDEA_DB_PATH` 指向临时文件 —— 本端点不碰 DB，但 app 生命周期会 init_db。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(BACKEND_ROOT))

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


def run_http_script(body: str, extra_env: dict | None = None) -> subprocess.CompletedProcess[str]:
    script = _SCRIPT_TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@", textwrap.indent(bodyscript(body), "        ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-issues-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "issues.db")
    env.pop("TRIDEA_TOKEN", None)
    # 默认把索引指到一个**肯定不存在**的路径，避免子进程意外读到生产文件
    env["TRIDEA_ISSUE_INDEX"] = str(Path(tmp) / "definitely-missing.json")
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [PYTHON, "-c", script], capture_output=True, text=True, env=env,
        cwd=str(BACKEND_ROOT), timeout=180,
    )


#: 夹具：一份最小但**结构完整**的索引（字段与 issue_index.py --write-json 的输出一致）
FIXTURE = {
    "generated_at": "2026-10-24T03:21:14Z",
    "memories": 2507,
    "iss_total": 4,
    "by_status": {"open": 2, "fixed": 1, "待判定": 1},
    "by_project": [
        {"project": "tridea", "total": 2, "open": 1},
        {"project": "hindsight", "total": 1, "open": 1},
    ],
    "rows": [
        {"id": "ISS-20261021-aaa-open-tridea", "status": "open", "count": 2,
         "first": "2026-10-21", "last": "2026-10-22", "projects": ["tridea"],
         "summary": "s1", "hint": "open×2"},
        {"id": "ISS-20261020-bbb-open-hind", "status": "open", "count": 1,
         "first": "2026-10-20", "last": "2026-10-20", "projects": ["hindsight"],
         "summary": "s2", "hint": "—"},
        {"id": "ISS-20261019-ccc-fixed", "status": "fixed", "count": 3,
         "first": "2026-10-18", "last": "2026-10-19", "projects": ["tridea"],
         "summary": "s3", "hint": "fixed×3"},
        {"id": "ISS-20261018-ddd-undecided", "status": "待判定", "count": 1,
         "first": "2026-10-18", "last": "2026-10-18", "projects": [],
         "summary": "s4", "hint": "—"},
    ],
    "refs": {"ISS-20261021-aaa-open-tridea": ["m1", "m2"]},
}


def _fixture_body(extra: str) -> str:
    """把 FIXTURE 写进 tmp 并把 env 指过去，然后接调用方的 body。"""
    return (
        "import json, os, tempfile, pathlib\n"
        "FIXTURE = " + repr(FIXTURE) + "\n"
        "_d = tempfile.mkdtemp(prefix='tridea-issues-fx-')\n"
        "_p = os.path.join(_d, 'issue-index.json')\n"
        "open(_p, 'w', encoding='utf-8').write(json.dumps(FIXTURE, ensure_ascii=False))\n"
        "os.environ['TRIDEA_ISSUE_INDEX'] = _p\n"
        # 重新 import 端点模块，让 DEFAULT_INDEX_PATH 之外的 env 读取发生在请求时
        "import importlib\n"
        "import app.api.issues as iss_mod\n"
        "importlib.reload(iss_mod)\n"
        # 把 reload 后的模块对象装回 app 的路由（reload 会生成新函数对象）
        "from app.main import app as _app\n"
        + extra
    )


# ── 1. 正常读取 ────────────────────────────────────────────────────────────
def test_reads_fixture_and_returns_all_fields():
    body = _fixture_body(
        "r = await c.get('/api/issues')\n"
        "assert r.status_code == 200, (r.status_code, r.text[:400])\n"
        "d = r.json()\n"
        "for k in ('generated_at','memories','iss_total','by_status','by_project','rows','refs'):\n"
        "    assert k in d, ('缺字段', k, sorted(d))\n"
        "assert d['iss_total'] == 4 and len(d['rows']) == 4, (d['iss_total'], len(d['rows']))\n"
        "assert d['count'] == 4\n"
        "assert isinstance(d['stale_seconds'], int) and d['stale_seconds'] >= 0, d['stale_seconds']\n"
        "assert d['filters'] == {'status': None, 'project': None}\n"
        "assert d['index_path'] == _p\n"
        "assert d['by_status'] == {'open': 2, 'fixed': 1, '待判定': 1}\n"
        f"print({SENTINEL!r})\n"
    )
    r = run_http_script(body)
    assert_ok(r)
    assert SENTINEL in r.stdout, r.stdout[-2000:]


# ── 2. 文件缺失 ⇒ 503 + detail 指得出自救命令 ──────────────────────────────
def test_missing_file_is_503_with_regen_hint():
    # env 默认指向 definitely-missing.json（run_http_script 里设的）
    body = (
        "import json, os\n"
        "assert not os.path.exists(os.environ['TRIDEA_ISSUE_INDEX'])\n"
        "r = await c.get('/api/issues')\n"
        "assert r.status_code == 503, ('文件缺失必须 503，不能 200 空列表', r.status_code, r.text[:300])\n"
        "blob = json.dumps(r.json(), ensure_ascii=False)\n"
        "assert 'issue_index.py' in blob, ('detail 必须指得出自救命令', blob[:300])\n"
        "assert '--write-json' in blob, blob[:300]\n"
        "assert 'rows' not in r.json(), ('503 响应不该带 rows（没有可返回的数据）', r.json())\n"
        f"print({SENTINEL!r})\n"
    )
    r = run_http_script(body)
    assert_ok(r)
    assert SENTINEL in r.stdout, r.stdout[-2000:]


# ── 3. 坏 JSON ⇒ 503（带原始异常）──────────────────────────────────────────
def test_broken_json_is_503_not_empty_200():
    body = (
        "import json, os, tempfile\n"
        "_d = tempfile.mkdtemp(prefix='tridea-issues-bad-')\n"
        "_p = os.path.join(_d, 'bad.json')\n"
        "open(_p, 'w', encoding='utf-8').write('{not json at all,,,')\n"
        "os.environ['TRIDEA_ISSUE_INDEX'] = _p\n"
        "r = await c.get('/api/issues')\n"
        "assert r.status_code == 503, ('坏 JSON 必须 503', r.status_code, r.text[:300])\n"
        "blob = json.dumps(r.json(), ensure_ascii=False)\n"
        "assert 'JSONDecodeError' in blob, ('detail 要带原始异常类型', blob[:300])\n"
        f"print({SENTINEL!r})\n"
    )
    r = run_http_script(body)
    assert_ok(r)
    assert SENTINEL in r.stdout, r.stdout[-2000:]


# ── 4. 过滤语义：status 等值 / project 含即中 / AND / 统计不过滤 ────────────
def test_filters_are_exact_and_and_semantics():
    body = _fixture_body(
        "r = await c.get('/api/issues?status=open')\n"
        "assert r.status_code == 200, (r.status_code, r.text[:300])\n"
        "d = r.json()\n"
        "assert [x['id'] for x in d['rows']] == ['ISS-20261021-aaa-open-tridea','ISS-20261020-bbb-open-hind'], d['rows']\n"
        "assert d['count'] == 2\n"
        "# 统计字段透传全量（不过滤）—— 否则前端再也看不到「总共有多少」\n"
        "assert d['iss_total'] == 4 and d['by_status'] == {'open': 2, 'fixed': 1, '待判定': 1}\n"
        "assert len(d['by_project']) == 2\n"
        "r = await c.get('/api/issues?project=tridea')\n"
        "d = r.json()\n"
        "assert [x['id'] for x in d['rows']] == ['ISS-20261021-aaa-open-tridea','ISS-20261019-ccc-fixed'], d['rows']\n"
        "assert d['iss_total'] == 4, 'project 过滤不该改 iss_total'\n"
        "r = await c.get('/api/issues?status=open&project=tridea')\n"
        "d = r.json()\n"
        "assert [x['id'] for x in d['rows']] == ['ISS-20261021-aaa-open-tridea'], d['rows']\n"
        "r = await c.get('/api/issues?status=wontfix')\n"
        "d = r.json()\n"
        "assert d['rows'] == [] and d['count'] == 0 and d['iss_total'] == 4, d\n"
        f"print({SENTINEL!r})\n"
    )
    r = run_http_script(body)
    assert_ok(r)
    assert SENTINEL in r.stdout, r.stdout[-2000:]


# ── 5. 拼错参数 ⇒ 422 且列出合法参数 ───────────────────────────────────────
def test_typo_query_param_is_422():
    body = _fixture_body(
        "r = await c.get('/api/issues?statuss=open')\n"
        "assert r.status_code == 422, ('拼错参数必须 422', r.status_code, r.text[:300])\n"
        "blob = json.dumps(r.json(), ensure_ascii=False)\n"
        "assert 'statuss' in blob and 'unknown query parameter' in blob, blob[:300]\n"
        "assert 'status' in blob and 'project' in blob, ('要列出合法参数', blob[:300])\n"
        f"print({SENTINEL!r})\n"
    )
    r = run_http_script(body)
    assert_ok(r)
    assert SENTINEL in r.stdout, r.stdout[-2000:]


# ── 6. ★ 否决测试：把「文件缺失 ⇒ 503」换成「回空列表 200」⇒ 第 2 条必须红 ───
def test_missing_file_must_not_degrade_to_empty_200():
    """变异：`_load_index` 在 FileNotFoundError 时**改成返回空 dict**（= 200 空列表）。

    这是未来最可能发生的"好心"改法 —— 页面报 503 比显示 0 难看，于是有人把异常吞了。
    那条改动会让「没有问题」和「没生成索引」变成同一件事 ⇒ 本用例必须红。
    变异只在子进程内存里做（monkeypatch 模块属性），**不写回源文件**。
    """
    body = (
        "import json, os\n"
        "assert not os.path.exists(os.environ['TRIDEA_ISSUE_INDEX'])\n"
        "# ── 变异：吞掉 FileNotFoundError，返回空 dict（= 200 空列表）──\n"
        "import app.api.issues as m\n"
        "_orig = m._load_index\n"
        "def _degraded():\n"
        "    try:\n"
        "        return _orig()\n"
        "    except Exception:\n"
        "        return {'rows': [], 'iss_total': 0, 'generated_at': ''}\n"
        "m._load_index = _degraded\n"
        "r = await c.get('/api/issues')\n"
        "# 变异后应该是 200 + 空 rows —— 这正是要被判红的行为\n"
        "assert r.status_code == 200 and r.json().get('rows') == [], (\n"
        "    '变异没生效：端点没有退化成 200 空列表，本条否决测试失去判别力', r.status_code, r.text[:200])\n"
        f"print({SENTINEL!r})\n"
    )
    r = run_http_script(body)
    assert_ok(r)
    assert SENTINEL in r.stdout, r.stdout[-2000:]

    # 反向：同一请求在**未变异**时必须是 503 ⇒ 证明上面红的不是恒真
    body_prod = (
        "import json, os\n"
        "assert not os.path.exists(os.environ['TRIDEA_ISSUE_INDEX'])\n"
        "r = await c.get('/api/issues')\n"
        "assert r.status_code == 503, ('未变异时必须 503', r.status_code, r.text[:200])\n"
        f"print({SENTINEL!r})\n"
    )
    r2 = run_http_script(body_prod)
    assert_ok(r2)
    assert SENTINEL in r2.stdout, r2.stdout[-2000:]


# ── 7. B5：status 拼错必须 422，不能 200/count=0 ────────────────────────────
def test_unknown_status_is_422_not_empty_200():
    body = _fixture_body(
        "r = await c.get('/api/issues?status=bogus')\n"
        "assert r.status_code == 422, ('拼错 status 必须 422，不能 200/count=0', r.status_code, r.text[:300])\n"
        "blob = json.dumps(r.json(), ensure_ascii=False)\n"
        "assert 'bogus' in blob, blob[:300]\n"
        "assert 'wontfix' in blob and 'open' in blob, ('要列出合法值', blob[:300])\n"
        "assert 'unknown' in blob, ('unknown 是台账合法历史状态，应列入合法值', blob[:300])\n"
        "r = await c.get('/api/issues?status=unknown')\n"
        "assert r.status_code == 200, ('unknown 不能随当前快照有无而 422', r.status_code, r.text[:200])\n"
        "r = await c.get('/api/issues?status=wontfix')\n"
        "assert r.status_code == 200 and r.json()['count'] == 0, ('词表内合法值仍可空筛', r.status_code, r.text[:200])\n"
        f"print({SENTINEL!r})\n"
    )
    r = run_http_script(body)
    assert_ok(r)
    assert SENTINEL in r.stdout, r.stdout[-2000:]


# ── 8. B2：坏 generated_at ⇒ stale_seconds=null（不是 0）────────────────────
def test_bad_generated_at_yields_null_stale_seconds():
    body = _fixture_body(
        "import json\n"
        "d = json.load(open(_p, encoding='utf-8'))\n"
        "d['generated_at'] = 'not-a-date'\n"
        "open(_p, 'w', encoding='utf-8').write(json.dumps(d, ensure_ascii=False))\n"
        "r = await c.get('/api/issues')\n"
        "assert r.status_code == 200, (r.status_code, r.text[:300])\n"
        "d2 = r.json()\n"
        "assert d2['stale_seconds'] is None, ('坏 generated_at 必须 null，不能谎报 0', d2.get('stale_seconds'))\n"
        f"print({SENTINEL!r})\n"
    )
    r = run_http_script(body)
    assert_ok(r)
    assert SENTINEL in r.stdout, r.stdout[-2000:]
