"""E26/task-49：按卡批量取最新动态端点 `GET /api/activity/latest` 的测试。

**本卡的核心不变量**：`items` 里**每个请求到的 task_id 都有键**，值 = 该卡最新一条或 `null`。
前端据此区分「这张卡确实没有动态」（键在、值 null）与「我没查到/没返回」（键不在）——
否则就回到"把取不到说成没有"那一族（E25 复核抓过折叠行的自相矛盾）。

覆盖：
① 多卡混合（有动态/无动态/不存在的 id）且**按 `created_at` 而非 id 取最新**（专门把 id 序与时间序**反过来**构造）
② item 形状/脱敏与既有列表端点**同源**（同键集；敏感键名返回 `[REDACTED]`）
③ 空参/空段/超上限 ⇒ **422**（不静默忽略、不截断）
④ 重复 id ⇒ 去重保序
⑤ **纯读**：activity/tasks/insights 计数 + 内容指纹前后逐字不变
⑥ **一次查询**：`before_cursor_execute` 计数，碰 `activity_log` 的语句恰好 1 条

harness：子进程 + `TRIDEA_DB_PATH` 临时库 + `ASGITransport`（house 模式），不碰生产库/生产端口。
"""

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, datetime, hashlib, json, os, sys\n"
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "activity_latest.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
            text=True, capture_output=True, check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str]):
    assert_ok(proc)


# 固定装置：T-A 有两条动态，**id 序与时间序刻意相反**（若实现按 id 排序会取错）
_SEED = """
    from app.database import async_session
    from app.models.activity import ActivityLog
    from app.models.task import Task
    async with async_session() as db:
        for tid, title in (('T-A', '卡A'), ('T-B', '卡B')):
            db.add(Task(id=tid, title=title, status='inbox'))
        # 时间更早但 id 更大 / 时间更晚但 id 更小 ⇒ 只有按 created_at 才能取对
        db.add(ActivityLog(id='zzz-older', task_id='T-A', actor='human', action='update',
                           note='A-旧', detail={'n': 1},
                           created_at=datetime.datetime(2026, 1, 1)))
        db.add(ActivityLog(id='aaa-newer', task_id='T-A', actor='human', action='done',
                           note='A-新', detail={'n': 2},
                           created_at=datetime.datetime(2026, 6, 1)))
        db.add(ActivityLog(id='only-b', task_id='T-B', actor='agent:x', action='create',
                           note='B-唯一', detail=None,
                           created_at=datetime.datetime(2026, 3, 3)))
        await db.commit()
"""


def test_mixed_cards_keys_present_and_latest_by_created_at():
    body = _SEED + """
    r = await c.get('/api/activity/latest', params={'task_ids': 'T-A,T-B,T-C'})
    assert r.status_code == 200, r.text
    d = r.json()

    # ★ 核心：三个请求到的 id 都有键（T-C 不存在也必须有键，值为 null）
    assert set(d['items']) == {'T-A', 'T-B', 'T-C'}, sorted(d['items'])
    assert d['task_ids_requested'] == ['T-A', 'T-B', 'T-C']
    # ★ 按 created_at 取最新（不是 id）：A 的两条里 id 序与时间序相反
    assert d['items']['T-A']['note'] == 'A-新', d['items']['T-A']
    assert d['items']['T-A']['action'] == 'done'
    assert d['items']['T-B']['note'] == 'B-唯一'
    assert d['items']['T-C'] is None
    # 对账字段
    assert d['no_activity'] == ['T-C'], d['no_activity']
    assert d['requested'] == 3 and d['found'] == 2, d
    assert d['max_task_ids'] == 200
"""
    expect_ok(run_http_script(body))


def test_item_shape_and_redaction_match_list_endpoint():
    """item 键集与列表端点**逐键相同**；敏感键名的 detail 已按既有口径打码。"""
    body = """
    from app.services.activity import record_activity
    from app.database import async_session
    async with async_session() as db:
        await record_activity(db, task_id='T-R', actor='human', action='update',
                              note='带凭据的备注',
                              detail={'github_token': 'ghp_sentinel_value_e26',
                                      'changed_keys': ['github_token']})
        await db.commit()

    one = (await c.get('/api/activity/latest', params={'task_ids': 'T-R'})).json()['items']['T-R']
    listed = (await c.get('/api/activity', params={'task_id': 'T-R'})).json()['items'][0]
    assert set(one) == set(listed), (sorted(one), sorted(listed))     # 形状同源
    assert one['detail']['github_token'] == '[REDACTED]', one['detail']
    assert one['detail']['changed_keys'] == ['github_token'], one['detail']  # 键名清单不连坐
    assert 'ghp_sentinel_value_e26' not in json.dumps(one, ensure_ascii=False)
"""
    expect_ok(run_http_script(body))


def test_empty_and_malformed_task_ids_are_422():
    body = """
    for params in ({}, {'task_ids': ''}, {'task_ids': '   '}, {'task_ids': 'a,,b'},
                   {'task_ids': 'a, ,b'}, {'task_ids': ','}):
        r = await c.get('/api/activity/latest', params=params)
        assert r.status_code == 422, (params, r.status_code, r.text)
        assert 'task_ids' in json.dumps(r.json(), ensure_ascii=False), r.text
"""
    expect_ok(run_http_script(body))


def test_over_limit_is_422_and_boundary_ok():
    """超限 **422（不截断）**；恰好 200 个仍 200。"""
    body = """
    ok_ids = ','.join('t{:03d}'.format(i) for i in range(200))
    r = await c.get('/api/activity/latest', params={'task_ids': ok_ids})
    assert r.status_code == 200, (r.status_code, r.text)
    assert len(r.json()['items']) == 200
    assert r.json()['no_activity'] == ['t{:03d}'.format(i) for i in range(200)]  # 都没动态

    over = ','.join('t{:03d}'.format(i) for i in range(201))
    r = await c.get('/api/activity/latest', params={'task_ids': over})
    assert r.status_code == 422, (r.status_code, r.text)
    msg = json.dumps(r.json(), ensure_ascii=False)
    assert '200' in msg and '不截断' in msg, msg
"""
    expect_ok(run_http_script(body))


def test_duplicate_ids_deduped_preserving_order():
    body = _SEED + """
    r = await c.get('/api/activity/latest', params={'task_ids': 'T-A, T-B ,T-A,T-B'})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d['task_ids_requested'] == ['T-A', 'T-B'], d['task_ids_requested']   # 去重保序
    assert sorted(d['items']) == ['T-A', 'T-B'], sorted(d['items'])
    assert d['requested'] == 2
"""
    expect_ok(run_http_script(body))


def test_pure_read_zero_writes():
    """**纯读**：activity_log / tasks / insights 的计数与内容指纹前后逐字不变。"""
    body = _SEED + """
    from app.database import async_session
    from sqlalchemy import text

    async def fingerprint():
        out = {}
        async with async_session() as db:
            for table in ('activity_log', 'tasks', 'insights'):
                rows = (await db.execute(text('select * from ' + table + ' order by rowid'))).all()
                out[table] = [len(rows), hashlib.sha256(repr(rows).encode()).hexdigest()]
        return out

    before = await fingerprint()
    r = await c.get('/api/activity/latest', params={'task_ids': 'T-A,T-B,ghost'})
    assert r.status_code == 200, r.text
    r = await c.get('/api/activity/latest', params={'task_ids': 'T-A'})
    assert r.status_code == 200, r.text
    after = await fingerprint()
    assert before == after, (before, after)
"""
    expect_ok(run_http_script(body))


def test_single_query_for_whole_batch():
    """**一次查询**：碰 `activity_log` 的语句恰好 1 条（不 per-task 循环、也不全量拉回）。"""
    body = _SEED + """
    from sqlalchemy import event
    from app.database import engine
    seen = []

    @event.listens_for(engine.sync_engine, 'before_cursor_execute')
    def _rec(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    seen.clear()
    r = await c.get('/api/activity/latest', params={'task_ids': 'T-A,T-B,T-C,T-D'})
    assert r.status_code == 200, r.text
    hit = [s for s in seen if 'activity_log' in s]
    assert len(hit) == 1, f'碰 activity_log 的语句应为 1 条，实际 {len(hit)}：\\n' + '\\n---\\n'.join(hit)
    assert 'row_number' in hit[0].lower(), hit[0]        # 窗口函数按卡取一条
    assert len(seen) == 1, f'整请求只该有 1 条 SQL，实际 {len(seen)}：{seen}'
"""
    expect_ok(run_http_script(body))
