"""E22/task-42：`/api/projects` 两个写端点的审计留痕（activity_log）。

**为什么立这份测试**：`PATCH /api/projects/{id}` 是改项目档案的**正式写通道**，而
`repo_path` / `upstream_url` / `upstream_known_version` 正是上游检查、compare 链接、
本机版本采集的**输入** —— 此前这两个端点**零 activity 留痕**，改过之后无法从
`activity_log` 回答"谁在什么时候把哪一列改成了什么"。

覆盖（正/负/兼容三类）：
① 真改动 ⇒ 恰一条 activity，`changed_keys` 逐列正确、old/new 正确、actor 正确；
② 同值写入 ⇒ **零 activity**（不制造噪音），且响应仍 200；
③ 显式置空（`upstream_known_version: null`）⇒ 记一条且 old=旧值 / new=None；
④ 凭据类键名 ⇒ detail 里被打码（负向：直接构造敏感键）+ 项目真实列名**不在**敏感词表里；
⑤ 响应体键集 === `ProjectResponse` 字段集（未因留痕多出/少掉任何键）；
⑥ POST 创建也留痕（同文件仅此两个写端点）；
⑦ `X-Actor` 头被记录，缺省回落 `human`（**可选头，不加鉴权**）；
⑧ datetime 列（`last_incident_at`）能被留痕而不是**静默丢失**（`_jsonable` 守卫）。

harness：子进程 + `TRIDEA_DB_PATH` 临时库 + `ASGITransport`（同 test_project_owner_hints.py
的 run_http_script 模式），**绝不碰生产库、不打生产端口**。
"""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
    """子进程内：init_db → ASGITransport 起 app → 执行脚本（变量 c = AsyncClient）。"""
    script = (
        "import asyncio, json, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"  # noqa: F401  (register all models)
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(script_body), "        ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "project_audit.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)  # 开放模式：写放行
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str]):
    assert_ok(proc)


# ---------------------------------------------------------------------------
# 共用脚本片段：建项目 + 读 activity
# ---------------------------------------------------------------------------

_SEED_PROJECT = """
    r = await c.post('/api/projects', json={'name': 'audit-proj', 'repo_path': 'X:/Workspace/old'})
    assert r.status_code == 201, r.text
    pid = r.json()['id']
"""

_READ_ACTIVITY = """
    async def acts(action, pid):
        r = await c.get('/api/activity', params={'action': action, 'size': 50})
        assert r.status_code == 200, r.text
        return [i for i in r.json()['items']
                if (i.get('detail') or {}).get('project_id') == pid]
"""


# ---------------------------------------------------------------------------
# ① 真改动 ⇒ 恰一条 activity，逐列 changed_keys + old/new
# ---------------------------------------------------------------------------

def test_patch_records_activity_with_changed_keys_and_old_new():
    body = _SEED_PROJECT + _READ_ACTIVITY + """
    r = await c.patch('/api/projects/' + pid, json={
        'upstream_url': 'https://github.com/owner/repo',
        'upstream_known_version': 'v1.0.0',
        'repo_path': 'X:/Workspace/new',
    })
    assert r.status_code == 200, r.text

    rows = await acts('update_project', pid)
    assert len(rows) == 1, rows
    row = rows[0]
    d = row['detail']
    assert d['endpoint'] == 'PATCH /api/projects/{project_id}'
    assert d['project_slug'] == 'audit-proj'
    assert d['changed_keys'] == ['repo_path', 'upstream_known_version', 'upstream_url'], d['changed_keys']
    assert d['old'] == {'repo_path': 'X:/Workspace/old', 'upstream_known_version': None, 'upstream_url': None}, d['old']
    assert d['new'] == {'repo_path': 'X:/Workspace/new', 'upstream_known_version': 'v1.0.0',
                        'upstream_url': 'https://github.com/owner/repo'}, d['new']
    # P2（卡 f7fd8008）：缺身份**不再冒充 human** ⇒ 记 unattributed（本断言随契约更新，非放松）
    assert row['actor'] == 'unattributed', row
    assert row['task_id'] is None, '项目级事件不挂 task_id'
    # 人能读懂的 note（审计可用性）
    assert 'upstream_known_version' in row['note'] and 'audit-proj' in row['note'], row['note']
    # 不重复：再读一次仍是 1 条（没有写两遍）
    assert len(await acts('update_project', pid)) == 1
"""
    expect_ok(run_http_script(body))


# ---------------------------------------------------------------------------
# ② 同值写入 ⇒ 零 activity（不制造噪音），响应照常
# ---------------------------------------------------------------------------

def test_same_value_patch_records_zero_activity():
    body = _SEED_PROJECT + _READ_ACTIVITY + """
    r1 = await c.patch('/api/projects/' + pid, json={'repo_path': 'X:/Workspace/x', 'status': 'active'})
    assert r1.status_code == 200, r1.text
    assert len(await acts('update_project', pid)) == 1

    # 同值再写一遍：值没变 ⇒ 不产生第二条
    r2 = await c.patch('/api/projects/' + pid, json={'repo_path': 'X:/Workspace/x', 'status': 'active'})
    assert r2.status_code == 200, r2.text
    assert r2.json()['repo_path'] == 'X:/Workspace/x'
    rows = await acts('update_project', pid)
    assert len(rows) == 1, f'同值写入不该产生 activity：{rows}'

    # 混合：一个同值 + 一个真变化 ⇒ 只记真变化那一列
    r3 = await c.patch('/api/projects/' + pid, json={'repo_path': 'X:/Workspace/x', 'direction': '方向A'})
    assert r3.status_code == 200, r3.text
    rows2 = await acts('update_project', pid)
    assert len(rows2) == 2, rows2
    newest = rows2[0]
    assert newest['detail']['changed_keys'] == ['direction'], newest['detail']
    assert newest['detail']['new'] == {'direction': '方向A'}
"""
    expect_ok(run_http_script(body))


# ---------------------------------------------------------------------------
# ③ 显式置空 ⇒ 记一条，old 有值 / new 为 None（"清空"必须看得见）
# ---------------------------------------------------------------------------

def test_explicit_null_is_recorded_as_a_change():
    body = _SEED_PROJECT + _READ_ACTIVITY + """
    r = await c.patch('/api/projects/' + pid, json={'upstream_known_version': 'v2.0.0'})
    assert r.status_code == 200, r.text
    r = await c.patch('/api/projects/' + pid, json={'upstream_known_version': None,
                                                    'upstream_url': None})
    assert r.status_code == 200, r.text
    assert r.json()['upstream_known_version'] is None, r.json()

    rows = await acts('update_project', pid)
    assert len(rows) == 2, rows
    newest = rows[0]
    # 两个键都变了：known_version 有→None；upstream_url 本来就 None ⇒ 同值不计
    assert newest['detail']['changed_keys'] == ['upstream_known_version'], newest['detail']
    assert newest['detail']['old'] == {'upstream_known_version': 'v2.0.0'}
    assert newest['detail']['new'] == {'upstream_known_version': None}
"""
    expect_ok(run_http_script(body))


# ---------------------------------------------------------------------------
# ④ 凭据类键名 ⇒ detail 打码（负向）；项目真实列名不受影响（正向）
# ---------------------------------------------------------------------------

def test_sensitive_key_names_are_redacted_and_real_columns_are_not():
    body = """
    from app.services.activity import redact_detail, _is_sensitive_key
    from app.schemas.project import ProjectUpdate

    # 负向：构造敏感键名 ⇒ 落库前被打码（含嵌在 old/new 里的形态）
    masked = redact_detail({'old': {'github_token': 'ghp_sentinel_value'},
                            'new': {'api_token': 'ghp_sentinel_value2'},
                            'changed_keys': ['github_token', 'api_token']})
    assert masked['old']['github_token'] == '[REDACTED]', masked
    assert masked['new']['api_token'] == '[REDACTED]', masked
    # changed_keys 只是**键名清单**，不该被连坐打码（T-59 的词边界口径）
    assert masked['changed_keys'] == ['github_token', 'api_token'], masked
    assert 'ghp_sentinel_value' not in json.dumps(masked, ensure_ascii=False)

    # 正向：项目档案的真实列名一个都不能命中敏感词（否则正常审计会被打码成噪音）
    hit = [k for k in ProjectUpdate.model_fields if _is_sensitive_key(k)]
    assert hit == [], f'项目列名被误判为凭据字段：{hit}'
"""
    expect_ok(run_http_script(body))


# ---------------------------------------------------------------------------
# ⑤ 响应体键集 === ProjectResponse 字段集（留痕没有改动响应契约）
# ---------------------------------------------------------------------------

def test_response_keyset_matches_schema_exactly():
    body = _SEED_PROJECT + """
    from app.schemas.project import ProjectResponse
    expected = set(ProjectResponse.model_fields)

    r = await c.get('/api/projects/' + pid)
    keys = set(r.json())
    # GET 与 PATCH 的键集必须一致，且都在 schema 里（无多、无少）
    assert keys <= expected, f'响应多出未声明键：{keys - expected}'
    assert expected - keys == set(), f'响应缺少 schema 键：{expected - keys}'

    p = await c.patch('/api/projects/' + pid, json={'direction': 'x'})
    assert p.status_code == 200, p.text
    assert set(p.json()) == keys, (set(p.json()) ^ keys)
    # 留痕不得混进响应体
    assert 'activity' not in p.json() and 'detail' not in p.json(), sorted(p.json())
"""
    expect_ok(run_http_script(body))


# ---------------------------------------------------------------------------
# ⑥ POST 创建也留痕
# ---------------------------------------------------------------------------

def test_create_project_records_activity():
    body = _READ_ACTIVITY + """
    r = await c.post('/api/projects', json={'name': 'audit-proj', 'repo_path': 'X:/Workspace/old'})
    assert r.status_code == 201, r.text
    pid = r.json()['id']

    rows = await acts('create_project', pid)
    assert len(rows) == 1, rows
    d = rows[0]['detail']
    assert d['endpoint'] == 'POST /api/projects'
    assert d['old'] is None
    assert d['new']['slug'] == 'audit-proj' and d['new']['repo_path'] == 'X:/Workspace/old', d['new']
    assert 'name' in d['changed_keys'] and 'repo_path' in d['changed_keys'], d['changed_keys']
    assert rows[0]['actor'] == 'unattributed'      # P2：缺身份 ⇒ unattributed（修前为 human）
"""
    expect_ok(run_http_script(body))


# ---------------------------------------------------------------------------
# ⑦ X-Actor 头（可选）：被记录；**缺省记 unattributed**（P2 卡 f7fd8008 前的行为是回落 human）
# ---------------------------------------------------------------------------

def test_actor_header_recorded_and_defaults_to_unattributed():
    body = _SEED_PROJECT + _READ_ACTIVITY + """
    r = await c.patch('/api/projects/' + pid, json={'direction': 'A'},
                      headers={'X-Actor': 'agent:branch-impl'})
    assert r.status_code == 200, r.text
    r = await c.patch('/api/projects/' + pid, json={'direction': 'B'})
    assert r.status_code == 200, r.text

    rows = await acts('update_project', pid)
    actors = sorted(r['actor'] for r in rows)
    assert actors == ['agent:branch-impl', 'unattributed'], actors
    by_actor = {r['actor']: r for r in rows}
    assert by_actor['agent:branch-impl']['detail']['new'] == {'direction': 'A'}
    assert by_actor['unattributed']['detail']['new'] == {'direction': 'B'}
    # 可选头不改鉴权：没有 token 也照常 200（配了 TRIDEA_TOKEN 才有拦截，本卡不动）
    assert (await c.get('/api/health')).status_code == 200
"""
    expect_ok(run_http_script(body))


# ---------------------------------------------------------------------------
# task-45（老板拍板三项）：写端点鉴权 / 未知字段禁写 / upstream_url 校验
# ---------------------------------------------------------------------------

def test_unknown_field_rejected_422_without_activity():
    """未知字段 ⇒ 422（**带字段名**）且**不产生 activity**（没写成就不算变化）。

    此前：`{'upstream_known_verion': 'v9.9.9'}`（拼错一字母）→ **200 + 静默 no-op**。
    """
    body = _SEED_PROJECT + _READ_ACTIVITY + """
    r = await c.patch('/api/projects/' + pid, json={'upstream_known_verion': 'v9.9.9'})
    assert r.status_code == 422, (r.status_code, r.text)
    msgs = json.dumps(r.json(), ensure_ascii=False)
    assert 'upstream_known_verion' in msgs, msgs          # 错误信息里能看出是哪个键
    # 值没被改：读回来仍是 None
    assert (await c.get('/api/projects/' + pid)).json()['upstream_known_version'] is None
    assert await acts('update_project', pid) == [], '422 不该留痕'
    # 同一请求里若混有非法未知键 ⇒ 整请求拒绝，合法键也不写（原子性）
    r = await c.patch('/api/projects/' + pid, json={'direction': 'D', 'nope': 1})
    assert r.status_code == 422, r.text
    assert (await c.get('/api/projects/' + pid)).json()['direction'] is None
    assert await acts('update_project', pid) == []
"""
    expect_ok(run_http_script(body))


@pytest.mark.parametrize("bad_url", [
    "not a url at all",
    "javascript:alert(1)",
    "ftp://example.com/x",
    "github.com/owner/repo",          # 缺 scheme
    "http://",                        # 缺主机
    "   ",                            # 纯空白
    "http://host/pa th",              # 含空白
    "https://" + "a" * 600 + ".com/x",  # 超长
])
def test_invalid_upstream_url_rejected_422_without_activity(bad_url):
    body = _SEED_PROJECT + _READ_ACTIVITY + """
    bad = %r
    r = await c.patch('/api/projects/' + pid, json={'upstream_url': bad})
    assert r.status_code == 422, (bad, r.status_code, r.text)
    assert (await c.get('/api/projects/' + pid)).json()['upstream_url'] is None
    assert await acts('update_project', pid) == [], '校验失败不该留痕'
""" % (bad_url,)
    expect_ok(run_http_script(body))


@pytest.mark.parametrize("good_url", [
    "https://github.com/owner/repo",
    "https://gitlab.com/owner/repo",                 # 非 github 主机要放行
    "http://forge.example.test:3000/owner/repo",            # 自建 forge + 端口
    "https://github.com/owner/repo/tree/master",     # 带尾巴（既有脏数据形态）
])
def test_valid_upstream_url_accepted_and_recorded(good_url):
    body = _SEED_PROJECT + _READ_ACTIVITY + """
    good = %r
    r = await c.patch('/api/projects/' + pid, json={'upstream_url': good})
    assert r.status_code == 200, (good, r.status_code, r.text)
    assert r.json()['upstream_url'] == good, r.json()['upstream_url']
    rows = await acts('update_project', pid)
    assert len(rows) == 1, rows
    assert rows[0]['detail']['changed_keys'] == ['upstream_url'], rows[0]['detail']
    assert rows[0]['detail']['new'] == {'upstream_url': good}
""" % (good_url,)
    expect_ok(run_http_script(body))


def test_upstream_url_clear_with_null_still_works():
    """清空必须仍走 null（前端实测就是发 null）—— 校验不能把"能清空"弄丢。"""
    body = _SEED_PROJECT + _READ_ACTIVITY + """
    r = await c.patch('/api/projects/' + pid, json={'upstream_url': 'https://github.com/o/r'})
    assert r.status_code == 200, r.text
    r = await c.patch('/api/projects/' + pid, json={'upstream_url': None})
    assert r.status_code == 200 and r.json()['upstream_url'] is None, r.text
    rows = await acts('update_project', pid)
    assert len(rows) == 2 and rows[0]['detail']['new'] == {'upstream_url': None}, rows
    # 首尾空白会被 strip 后存（不报错）
    r = await c.patch('/api/projects/' + pid, json={'upstream_url': '  https://github.com/o/r  '})
    assert r.status_code == 200 and r.json()['upstream_url'] == 'https://github.com/o/r', r.text
"""
    expect_ok(run_http_script(body))


def run_http_script_with_token(script_body: str, token: str | None) -> subprocess.CompletedProcess[str]:
    """同 run_http_script，但可注入 `TRIDEA_TOKEN`（测"门关上了"那一半）。"""
    script = (
        "import asyncio, json, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"  # noqa: F401
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(script_body), "        ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "project_audit_token.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        if token is not None:
            env["TRIDEA_TOKEN"] = token
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
            text=True, capture_output=True, check=False,
        )


def test_write_token_gate_closes_the_door():
    """配了 `TRIDEA_TOKEN`：无/错 token ⇒ 401（POST 与 PATCH 都是），对 token ⇒ 200；GET 仍开放。"""
    body = """
    H = {'X-Tridea-Token': 'right-token'}
    # POST：无 token / 错 token ⇒ 401
    r = await c.post('/api/projects', json={'name': 'gate-1'})
    assert r.status_code == 401, (r.status_code, r.text)
    r = await c.post('/api/projects', json={'name': 'gate-1'}, headers={'X-Tridea-Token': 'wrong'})
    assert r.status_code == 401, (r.status_code, r.text)
    # 对 token ⇒ 201；但**写鉴权 actor 不是身份**（开放模式恒为 human 占位）⇒ 留痕仍记 unattributed
    r = await c.post('/api/projects', json={'name': 'gate-1'}, headers=H)
    assert r.status_code == 201, (r.status_code, r.text)
    pid = r.json()['id']
    # PATCH 同样：无 token 401、错 token 401、对 token 200
    assert (await c.patch('/api/projects/' + pid, json={'direction': 'D'})).status_code == 401
    assert (await c.patch('/api/projects/' + pid, json={'direction': 'D'},
                          headers={'X-Tridea-Token': 'wrong'})).status_code == 401
    r = await c.patch('/api/projects/' + pid, json={'direction': 'D'}, headers=H)
    assert r.status_code == 200 and r.json()['direction'] == 'D', (r.status_code, r.text)
    # 401 不该留下任何 activity（被拦在业务逻辑之外）
    a = await c.get('/api/activity', params={'action': 'update_project'})
    assert a.json()['total'] == 1, a.json()
    # 读端点仍开放（本卡只关写门）
    assert (await c.get('/api/projects')).status_code == 200
    assert (await c.get('/api/projects/' + pid)).status_code == 200
    # X-Actor 仍可自报身份（与 token 并存，不参与鉴权）
    r = await c.patch('/api/projects/' + pid, json={'direction': 'E'},
                      headers={**H, 'X-Actor': 'agent:branch-impl'})
    assert r.status_code == 200, r.text
    a = (await c.get('/api/activity', params={'action': 'update_project'})).json()
    assert a['items'][0]['actor'] == 'agent:branch-impl', a['items'][0]
"""
    expect_ok(run_http_script_with_token(body, token="right-token"))


def test_no_token_configured_keeps_writes_open():
    """未配 token ⇒ 与改动前一致：无 header 也能写（**零行为变化**的那一半）。"""
    body = """
    r = await c.post('/api/projects', json={'name': 'open-mode'})
    assert r.status_code == 201, (r.status_code, r.text)
    pid = r.json()['id']
    assert (await c.patch('/api/projects/' + pid, json={'direction': 'D'})).status_code == 200
"""
    expect_ok(run_http_script_with_token(body, token=None))


def test_no_token_configured_keeps_writes_open_when_token_blank():
    """`TRIDEA_TOKEN=""`（compose 的 `:-` 兜底形态）⇒ 同样按"未配置"放行。"""
    body = """
    r = await c.post('/api/projects', json={'name': 'blank-token'})
    assert r.status_code == 201, (r.status_code, r.text)
"""
    expect_ok(run_http_script_with_token(body, token=""))


def test_upstream_url_validator_rejects_without_touching_search_fill_path():
    """校验只在 API 边界；`_try_search_fill` 是服务内直写 ⇒ 不受影响（口径确认）。"""
    body = """
    from app.schemas.project import _validate_upstream_url
    # 合法面：合成 HTTPS 仓库 URL 必须逐个原样通过校验
    for u in ['https://github.com/demo-org/demo-notes',
              'https://github.com/demo-org/demo-api',
              'https://github.com/demo-org/demo-toolkit']:
        assert _validate_upstream_url(u) == u
    assert _validate_upstream_url(None) is None
    # 非法面
    for bad in ['not a url at all', 'javascript:alert(1)', '', '  ', 'http://', 'ftp://h/x']:
        try:
            _validate_upstream_url(bad)
        except Exception:
            pass
        else:
            raise AssertionError('应当拒绝：' + repr(bad))
"""
    expect_ok(run_http_script(body))


# ---------------------------------------------------------------------------
# ⑨ 既有 8 条之外的回归位（E42 行为不许被 task-45 打断）
# ---------------------------------------------------------------------------

def test_direct_function_call_keeps_positional_db_compat():
    """**直调端点函数**（`tests/test_p1_taskboard.py` 的用法）必须仍然成立。

    为什么单独立一条：`db` 一旦被新参数挤到后面，`update_project(pid, data, db)` 会把 `db`
    绑到新参数上（E42 就是这么打红 `test_p1_taskboard.py` 的，当时我的回归集没选到那个文件）。
    同时验证**未解析的 `Header`/`Depends` 对象不会写进 DB**（actor 走 unattributed，P2 前的兜底是 human）。
    """
    body = """
    from app.api.projects import create_project, update_project
    from app.schemas.project import ProjectCreate, ProjectUpdate
    from app.database import async_session
    async with async_session() as db:
        p = await create_project(ProjectCreate(name='direct-call'), db)      # db 按位置传
        assert p.name == 'direct-call', p
        p2 = await update_project(p.id, ProjectUpdate(direction='D'), db)    # db 按位置传
        assert p2.direction == 'D', p2
    # 留痕也写下了，且 actor 是字符串（不是 Depends 对象）
    r = await c.get('/api/activity', params={'action': 'create_project'})
    assert r.json()['total'] == 1, r.json()
    assert r.json()['items'][0]['actor'] == 'unattributed', r.json()['items'][0]
"""
    expect_ok(run_http_script(body))


def test_project_schemas_both_forbid_extra():
    """`extra="forbid"` 现在**两个写 schema 都有**（task-45 给 PATCH，task-50 补 POST）。

    本用例的前身断言的是"只 PATCH 有、ProjectCreate 保持不动"（task-45 卡面要求"判断后报告"），
    task-50 按老板 R-10「未知字段禁写」把创建端点补齐 ⇒ 这里同步翻转，避免留下过期断言。
    """
    body = """
    from app.schemas.project import ProjectCreate, ProjectUpdate
    assert ProjectUpdate.model_config.get('extra') == 'forbid'
    assert ProjectCreate.model_config.get('extra') == 'forbid', 'task-50：创建端点也要禁未知字段'
"""
    expect_ok(run_http_script(body))


def test_create_unknown_field_422_atomic_and_no_activity():
    """task-50：POST 未知键 ⇒ 422（带字段名）+ **不建记录** + **零 activity**；混合请求原子拒绝。"""
    body = """
    before = (await c.get('/api/projects')).json()['total']

    # ① 未知键（拼错一个字母）
    r = await c.post('/api/projects', json={'name': 'typo-proj', 'upstream_known_verion': 'v9.9.9'})
    assert r.status_code == 422, (r.status_code, r.text)
    assert 'upstream_known_verion' in json.dumps(r.json(), ensure_ascii=False), r.text
    # ② 混合：合法键 + 非法键 ⇒ 整请求拒绝，**不得**建出残缺记录
    r = await c.post('/api/projects', json={'name': 'half-proj', 'repo_path': 'X:/Workspace/x', 'bogus': 1})
    assert r.status_code == 422, (r.status_code, r.text)
    # ③ 一条都没建出来，且零 activity
    after = (await c.get('/api/projects')).json()
    assert after['total'] == before, (before, after['total'])
    assert [p['name'] for p in after['items']] == [], after['items']
    a = (await c.get('/api/activity', params={'action': 'create_project'})).json()
    assert a['total'] == 0, a

    # ④ 合法键照旧 201 且字段全对
    r = await c.post('/api/projects', json={'name': 'good-proj', 'repo_path': 'X:/Workspace/y',
                                           'status': 'developing', 'tags': ['t1']})
    assert r.status_code == 201, (r.status_code, r.text)
    p = r.json()
    assert (p['name'], p['repo_path'], p['status'], p['tags']) == ('good-proj', 'X:/Workspace/y', 'developing', ['t1']), p
    assert (await c.get('/api/projects')).json()['total'] == before + 1
    assert (await c.get('/api/activity', params={'action': 'create_project'})).json()['total'] == 1
"""
    expect_ok(run_http_script(body))


def test_datetime_field_change_is_recorded_not_silently_dropped():
    body = _SEED_PROJECT + _READ_ACTIVITY + """
    r = await c.patch('/api/projects/' + pid, json={'last_incident_at': '2026-09-23T06:00:00Z'})
    assert r.status_code == 200, r.text
    rows = await acts('update_project', pid)
    assert len(rows) == 1, f'datetime 变更被静默丢弃了？{rows}'
    d = rows[0]['detail']
    assert d['changed_keys'] == ['last_incident_at'], d
    assert d['old'] == {'last_incident_at': None}, d['old']
    # 存的是 ISO 字符串（JSON 可序列化），不是 datetime 对象、也不是 None
    assert isinstance(d['new']['last_incident_at'], str), d['new']
    assert d['new']['last_incident_at'].startswith('2026-09-23'), d['new']
"""
    expect_ok(run_http_script(body))
