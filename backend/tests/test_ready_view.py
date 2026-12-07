"""MAW task-1：ready 消费面（GET /api/tasks?ready=1）+ waiting_on + 迁移 343 + similar_open。

规格（已批方案，卡 task-1）：
· ready=True：status ∈ {inbox,planned} ∧ waiting_on IS NULL ∧ depends_on 全满足
  （每个依赖 id 的 status ∈ {done,dropped}；依赖不存在 = 未满足，fail-closed）；
  排序 priority ASC → created_at ASC → id ASC（**独立排序子句**，不动全局 _task_order_by）；
  total = 过滤后条数，按 page/size 切片。
· ready 与 status（非空串）/ status_in（非 None）同给 ⇒ 422（互斥，与 status_in 的 AND 旧语义不混用）；
  ready=False / 不传 ⇒ 行为逐字不变（零回归面）。
· waiting_on 值域 {human, condition}（可空；NULL = 无等待）；空串/空白显式 422
  （「空白=无等待」是歧义通道：清空请传 null）；PATCH null 清空。
· similar_open：建卡响应带同项目（含 NULL 组）open 卡（inbox/planned）标题相似 top3
  （difflib ratio ≥ 0.6，降序）—— 提示不拦截（仍 201）。
· ledger_hints（MAW task-8，卡 7522796d）：建卡响应带同项目（含 NULL 组）open 卡
  （inbox/planned）里 title 以「挂账清单：」开头的 ≤3 张（{id,title}，created_at 老在前）
  —— 与 similar_open 相互独立（可同时非空），仅 create 填充，其余端点恒 []。
· 迁移 343：tasks.waiting_on（可空 VARCHAR(20)）+ schema_migrations 落 343；
  downgrade_343 幂等（删列 + 删行，再升级完整恢复）。

harness：子进程 + TRIDEA_DB_PATH 临时库 + ASGITransport（照 test_activity_latest.py），
不碰生产库 / 生产端口。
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
        "import app.models\n"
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "ready_view.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
            text=True, capture_output=True, check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str]):
    assert_ok(proc)


# 固定装置：五种状态各一张（waiting_on 全 NULL —— ready 基础过滤只看 status）。
_SEED_OPEN = """
    from app.database import async_session
    from app.models.task import Task

    async with async_session() as db:
        db.add(Task(id='R-inb', title='裸 inbox 卡', status='inbox'))
        db.add(Task(id='R-pln', title='已排期卡', status='planned'))
        db.add(Task(id='R-doing', title='进行中卡', status='doing'))
        db.add(Task(id='R-done', title='已完成卡', status='done', completed_note='ok'))
        db.add(Task(id='R-drop', title='已废弃卡', status='dropped'))
        await db.commit()
"""


def test_ready_basic_filter():
    """① ready 基本过滤：inbox/planned 收，doing/done/dropped 不收；total=过滤后条数。"""
    body = _SEED_OPEN + """
    r = await c.get('/api/tasks', params={'ready': 'true'})
    assert r.status_code == 200, r.text
    d = r.json()
    ids = [t['id'] for t in d['items']]
    assert 'R-inb' in ids and 'R-pln' in ids, ids
    assert 'R-doing' not in ids and 'R-done' not in ids and 'R-drop' not in ids, ids
    assert d['total'] == 2, d
    for t in d['items']:
        assert t['status'] in ('inbox', 'planned'), t
        assert t['waiting_on'] is None, t
    # 零回归面：不带 ready 的普通列表行为不变（五种状态都在）
    r2 = await c.get('/api/tasks')
    assert r2.status_code == 200, r2.text
    ids2 = {t['id'] for t in r2.json()['items']}
    assert {'R-inb', 'R-pln', 'R-doing', 'R-done', 'R-drop'} <= ids2, ids2
"""
    expect_ok(run_http_script(body))


# 固定装置：依赖门。D-inb 自带 waiting_on（顺带覆盖 waiting_on 排除腿）。
_SEED_DEPS = """
    from app.database import async_session
    from app.models.task import Task

    async with async_session() as db:
        db.add(Task(id='D-done', title='依赖-已完成', status='done', completed_note='ok'))
        db.add(Task(id='D-drop', title='依赖-已废弃', status='dropped'))
        db.add(Task(id='D-inb', title='依赖-未完成', status='inbox', waiting_on='condition'))
        db.add(Task(id='G1', title='依赖done后ready', status='inbox', depends_on=['D-done']))
        db.add(Task(id='G2', title='依赖dropped解除', status='inbox', depends_on=['D-drop']))
        db.add(Task(id='G3', title='依赖未完成被挡', status='inbox', depends_on=['D-inb']))
        db.add(Task(id='G4', title='依赖不存在fail-closed', status='inbox', depends_on=['ghost-id']))
        db.add(Task(id='G5', title='无依赖直接ready', status='inbox'))
        await db.commit()
"""


def test_ready_dependency_gate():
    """② 依赖门：dep=done / dep=dropped 收；dep=inbox 不收；依赖不存在 id 不收（fail-closed）。"""
    body = _SEED_DEPS + """
    r = await c.get('/api/tasks', params={'ready': '1'})
    assert r.status_code == 200, r.text
    d = r.json()
    ids = {t['id'] for t in d['items']}
    assert {'G1', 'G2', 'G5'} <= ids, ids          # dep done / dropped / 无依赖
    assert 'G3' not in ids, ids                    # dep inbox = 未满足
    assert 'G4' not in ids, ids                    # dep 不存在 = 未满足（fail-closed）
    assert 'D-inb' not in ids, ids                 # waiting_on 非空同样排除
    assert d['total'] == 3, d
"""
    expect_ok(run_http_script(body))


_SEED_WAIT = """
    from app.database import async_session
    from app.models.task import Task

    async with async_session() as db:
        db.add(Task(id='W1', title='等老板拍板', status='inbox', waiting_on='human'))
        db.add(Task(id='W2', title='无等待', status='inbox'))
        await db.commit()
"""


def test_waiting_on_exclusion_and_patch_restore():
    """③ waiting_on 排除 + PATCH null 清空后恢复进 ready 面。"""
    body = _SEED_WAIT + """
    r = await c.get('/api/tasks', params={'ready': 'true'})
    assert r.status_code == 200, r.text
    ids = {t['id'] for t in r.json()['items']}
    assert 'W2' in ids and 'W1' not in ids, ids
    r = await c.patch('/api/tasks/W1', json={'waiting_on': None})
    assert r.status_code == 200, r.text
    assert r.json()['waiting_on'] is None, r.text
    r = await c.get('/api/tasks', params={'ready': 'true'})
    assert r.status_code == 200, r.text
    ids = {t['id'] for t in r.json()['items']}
    assert 'W1' in ids and 'W2' in ids, ids
"""
    expect_ok(run_http_script(body))


_SEED_ORDER = """
    from app.database import async_session
    from app.models.task import Task

    async with async_session() as db:
        db.add(Task(id='O-p0-new', title='P0新卡', status='inbox', priority=0,
                    created_at=datetime.datetime(2026, 6, 1)))
        db.add(Task(id='O-p2-old', title='P2老卡', status='inbox', priority=2,
                    created_at=datetime.datetime(2026, 1, 1)))
        db.add(Task(id='O-p0-old', title='P0老卡', status='inbox', priority=0,
                    created_at=datetime.datetime(2026, 2, 1)))
        db.add(Task(id='O-p1', title='P1卡', status='inbox', priority=1,
                    created_at=datetime.datetime(2026, 3, 1)))
        db.add(Task(id='O-t-b', title='同刻并列B', status='inbox', priority=0,
                    created_at=datetime.datetime(2026, 7, 1)))
        db.add(Task(id='O-t-a', title='同刻并列A', status='inbox', priority=0,
                    created_at=datetime.datetime(2026, 7, 1)))
        await db.commit()
"""


def test_ready_ordering_and_pagination():
    """④ 排序：priority ASC → created_at ASC（老在前）→ id ASC（同刻并列）；分页切片 + total 不变。"""
    body = _SEED_ORDER + """
    r = await c.get('/api/tasks', params={'ready': 'true'})
    assert r.status_code == 200, r.text
    d = r.json()
    ids = [t['id'] for t in d['items']]
    # P0(0) 在前；同优先级老在前；O-t-a/O-t-b 同刻同优先级 → id ASC
    assert ids == ['O-p0-old', 'O-p0-new', 'O-t-a', 'O-t-b', 'O-p1', 'O-p2-old'], ids
    assert d['total'] == 6, d
    r2 = await c.get('/api/tasks', params={'ready': 'true', 'page': '2', 'size': '2'})
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert [t['id'] for t in d2['items']] == ['O-t-a', 'O-t-b'], d2
    assert d2['total'] == 6, d2
"""
    expect_ok(run_http_script(body))


_SEED_ONE = """
    from app.database import async_session
    from app.models.task import Task

    async with async_session() as db:
        db.add(Task(id='C1', title='唯一一张卡', status='inbox'))
        await db.commit()
"""


def test_ready_conflict_with_status_params():
    """⑤ ready 与 status（非空）/ status_in（非 None）同给 ⇒ 422；ready=false/不传 ⇒ 旧行为不变。"""
    body = _SEED_ONE + """
    r = await c.get('/api/tasks', params={'ready': 'true', 'status': 'inbox'})
    assert r.status_code == 422, (r.status_code, r.text)
    assert '互斥' in json.dumps(r.json(), ensure_ascii=False), r.text
    r = await c.get('/api/tasks', params={'ready': 'true', 'status_in': 'inbox,planned'})
    assert r.status_code == 422, (r.status_code, r.text)
    assert '互斥' in json.dumps(r.json(), ensure_ascii=False), r.text
    r = await c.get('/api/tasks', params={'ready': 'false', 'status': 'inbox'})
    assert r.status_code == 200, r.text
    assert [t['id'] for t in r.json()['items']] == ['C1'], r.text
    r = await c.get('/api/tasks', params={'status': 'inbox'})
    assert r.status_code == 200, r.text
    assert [t['id'] for t in r.json()['items']] == ['C1'], r.text
"""
    expect_ok(run_http_script(body))


def test_waiting_on_domain_validation():
    """⑥ waiting_on 值域：human/condition 合法；非法值/空串/空白 422（空白报「清空请传 null」）。"""
    body = """
    for bad in ('robot', '', '   ', 'HUMAN'):
        r = await c.post('/api/tasks', json={'title': 'w-非法值', 'waiting_on': bad,
                                             'source': 'agent:builder-t'})
        assert r.status_code == 422, (bad, r.status_code, r.text)
    r = await c.post('/api/tasks', json={'title': 'w-空串', 'waiting_on': '',
                                         'source': 'agent:builder-t'})
    assert 'null' in json.dumps(r.json(), ensure_ascii=False), r.text
    r = await c.post('/api/tasks', json={'title': 'w-ok', 'waiting_on': 'human',
                                         'source': 'agent:builder-t'})
    assert r.status_code == 201, r.text
    tid = r.json()['id']
    assert r.json()['waiting_on'] == 'human', r.text
    r = await c.patch(f'/api/tasks/{tid}', json={'waiting_on': 'robot'})
    assert r.status_code == 422, (r.status_code, r.text)
    r = await c.patch(f'/api/tasks/{tid}', json={'waiting_on': '  '})
    assert r.status_code == 422, (r.status_code, r.text)
    r = await c.patch(f'/api/tasks/{tid}', json={'waiting_on': 'condition'})
    assert r.status_code == 200 and r.json()['waiting_on'] == 'condition', r.text
    r = await c.patch(f'/api/tasks/{tid}', json={'waiting_on': None})
    assert r.status_code == 200 and r.json()['waiting_on'] is None, r.text
    r = await c.get('/api/tasks', params={'ready': 'true'})
    assert r.status_code == 200, r.text
    assert tid in {t['id'] for t in r.json()['items']}, r.text
"""
    expect_ok(run_http_script(body))


def test_similar_open_on_create():
    """⑦ similar_open：相似标题命中（ratio ≥0.6、round 2）、不拦（201）、doing 不进候选、show 键集含新字段。"""
    body = """
    import difflib
    r = await c.post('/api/tasks', json={'title': '修复登录超时问题', 'source': 'agent:builder-t'})
    assert r.status_code == 201, r.text
    first = r.json()
    assert first['similar_open'] == [], first['similar_open']
    r2 = await c.post('/api/tasks', json={'title': '修复登录超时故障', 'source': 'agent:builder-t'})
    assert r2.status_code == 201, r2.text
    sim = r2.json()['similar_open']
    expect = round(difflib.SequenceMatcher(None, '修复登录超时故障'.lower(),
                                           '修复登录超时问题'.lower()).ratio(), 2)
    assert len(sim) == 1, sim
    assert sim[0]['id'] == first['id'] and sim[0]['title'] == '修复登录超时问题', sim
    assert sim[0]['ratio'] == expect >= 0.6, sim
    r3 = await c.post('/api/tasks', json={'title': '完全无关的一张卡', 'source': 'agent:builder-t'})
    assert r3.status_code == 201, r3.text
    assert r3.json()['similar_open'] == [], r3.json()['similar_open']
    r4 = await c.post('/api/tasks', json={'title': '修复登录超时缺陷', 'status': 'doing',
                                          'source': 'agent:builder-t'})
    assert r4.status_code == 201, r4.text
    r5 = await c.post('/api/tasks', json={'title': '修复登录超时错误', 'source': 'agent:builder-t'})
    assert r5.status_code == 201, r5.text
    sim5 = r5.json()['similar_open']
    # 候选只收 open（inbox/planned）：first 与 r2 相似且都 open ⇒ 都提示；
    # r4（doing，标题同样相似）与 r3（不相似）必须不在 —— 提示只来自 open 卡。
    sim5_ids = {s['id'] for s in sim5}
    assert sim5_ids == {first['id'], r2.json()['id']}, sim5
    assert r4.json()['id'] not in sim5_ids and r3.json()['id'] not in sim5_ids, sim5
    r = await c.get(f'/api/tasks/{r2.json()["id"]}')
    assert r.status_code == 200, r.text
    keys = set(r.json())
    assert 'waiting_on' in keys and 'similar_open' in keys, sorted(keys)
"""
    expect_ok(run_http_script(body))


_SEED_SIMPROJ = """
    from app.database import async_session
    from app.models.project import Project
    from app.models.task import Task

    async with async_session() as db:
        db.add(Project(id='P-sim', name='相似项目', slug='sim-proj'))
        db.add(Task(id='SIM-1', title='整理任务板的折叠逻辑', project_id='P-sim', status='inbox'))
        db.add(Task(id='SIM-2', title='整理任务板的折叠深度', project_id='P-sim', status='planned'))
        await db.commit()
"""


def test_similar_open_project_scope_and_top3():
    """⑦ similar_open 项目组隔离（含 NULL 组不串门）+ top3 上限 + 元素形状 + ratio 降序。"""
    body = _SEED_SIMPROJ + """
    r = await c.post('/api/tasks', json={'title': '整理任务板的折叠顺序', 'source': 'agent:builder-t'})
    assert r.status_code == 201, r.text
    assert r.json()['similar_open'] == [], r.json()['similar_open']
    r2 = await c.post('/api/tasks', json={'title': '整理任务板的折叠规则', 'project_id': 'P-sim',
                                          'source': 'agent:builder-t'})
    assert r2.status_code == 201, r2.text
    sim = r2.json()['similar_open']
    assert {s['id'] for s in sim} == {'SIM-1', 'SIM-2'}, sim
    ratios = [s['ratio'] for s in sim]
    assert ratios == sorted(ratios, reverse=True), sim
    for t in ('整理任务板的折叠动画', '整理任务板的折叠边界'):
        rr = await c.post('/api/tasks', json={'title': t, 'project_id': 'P-sim',
                                              'source': 'agent:builder-t'})
        assert rr.status_code == 201, rr.text
    r3 = await c.post('/api/tasks', json={'title': '整理任务板的折叠口径', 'project_id': 'P-sim',
                                          'source': 'agent:builder-t'})
    assert r3.status_code == 201, r3.text
    sim3 = r3.json()['similar_open']
    assert len(sim3) == 3, sim3
    assert all(s['ratio'] >= 0.6 for s in sim3), sim3
    for s in sim3:
        assert set(s) == {'id', 'title', 'ratio'}, s
"""
    expect_ok(run_http_script(body))


# ---------------------------------------------------------------------------
# MAW task-8（卡 7522796d）：ledger_hints —— 同项目「挂账清单：」前缀 open 卡并入提示
# ---------------------------------------------------------------------------

def test_ledger_hints_on_create_and_open_only():
    """①②③ 无清单卡 ⇒ []；同项目「挂账清单：」前缀 open 卡命中（含 id/title）；
    清单卡自身 done / dropped 后不再提示（只查 open，排除自己）。"""
    body = """
    # ② 无清单卡 ⇒ 空数组
    r0 = await c.post('/api/tasks', json={'title': '无清单时的普通卡', 'source': 'agent:builder-t'})
    assert r0.status_code == 201, r0.text
    assert r0.json()['ledger_hints'] == [], r0.json()
    # ① 同项目（NULL 组）有「挂账清单：」前缀 inbox 卡 ⇒ 命中，元素恰为 {id,title}
    led = await c.post('/api/tasks', json={'title': '挂账清单：tridea 散卡治理', 'source': 'agent:builder-t'})
    assert led.status_code == 201, led.text
    led_id = led.json()['id']
    # 清单卡自己的建卡响应不提示自己（「已有」= 先立的账，与 similar_open 排除自己同口径）
    assert led.json()['ledger_hints'] == [], led.json()
    r1 = await c.post('/api/tasks', json={'title': '清单卡存在后的普通卡', 'source': 'agent:builder-t'})
    assert r1.status_code == 201, r1.text
    hints = r1.json()['ledger_hints']
    assert hints == [{'id': led_id, 'title': '挂账清单：tridea 散卡治理'}], hints
    # ③ done：清单卡结算后建卡不再提示它（只查 open）
    r = await c.post(f'/api/tasks/{led_id}/done', json={'note': '清账结算'})
    assert r.status_code == 200, r.text
    r2 = await c.post('/api/tasks', json={'title': '清单卡 done 后再建', 'source': 'agent:builder-t'})
    assert r2.status_code == 201, r2.text
    assert r2.json()['ledger_hints'] == [], r2.json()
    # ③ dropped：另一张清单卡废弃后同样不提示
    led2 = await c.post('/api/tasks', json={'title': '挂账清单：另一份待清账', 'source': 'agent:builder-t'})
    assert led2.status_code == 201, led2.text
    r = await c.patch(f'/api/tasks/{led2.json()["id"]}', json={'status': 'dropped'})
    assert r.status_code == 200, r.text
    r3 = await c.post('/api/tasks', json={'title': '清单卡 dropped 后再建', 'source': 'agent:builder-t'})
    assert r3.status_code == 201, r3.text
    assert r3.json()['ledger_hints'] == [], r3.json()
    """
    expect_ok(run_http_script(body))


def test_ledger_hints_planned_prefix_and_similar_coexist():
    """④ planned 的清单卡也命中；前缀不符（少冒号/不以前缀开头）不命中；
    ⑤ ledger_hints 与 similar_open 可同时非空且互不挤占。"""
    body = """
    # ④ planned 的清单卡也算 open ⇒ 命中
    led = await c.post('/api/tasks', json={'title': '挂账清单：planned 也算 open', 'status': 'planned',
                                           'source': 'agent:builder-t'})
    assert led.status_code == 201, led.text
    r = await c.post('/api/tasks', json={'title': '随便一张普通卡', 'source': 'agent:builder-t'})
    assert r.status_code == 201, r.text
    assert [h['id'] for h in r.json()['ledger_hints']] == [led.json()['id']], r.json()
    # 前缀不符：「挂账清单」无冒号、非前缀开头都不算清单卡
    other = await c.post('/api/tasks', json={'title': '挂账清单没冒号不算', 'source': 'agent:builder-t'})
    assert other.status_code == 201, other.text
    r2 = await c.post('/api/tasks', json={'title': '再随便一张', 'source': 'agent:builder-t'})
    assert r2.status_code == 201, r2.text
    assert [h['id'] for h in r2.json()['ledger_hints']] == [led.json()['id']], r2.json()
    # ⑤ 同时非空：相似标题卡 + 清单卡并存 ⇒ 新卡两字段都非空
    sim = await c.post('/api/tasks', json={'title': '随便一张很相似的卡', 'source': 'agent:builder-t'})
    assert sim.status_code == 201, sim.text
    r3 = await c.post('/api/tasks', json={'title': '随便一张很相似的卡片', 'source': 'agent:builder-t'})
    assert r3.status_code == 201, r3.text
    assert r3.json()['similar_open'], r3.json()
    assert r3.json()['ledger_hints'], r3.json()
    assert led.json()['id'] in {h['id'] for h in r3.json()['ledger_hints']}, r3.json()
    """
    expect_ok(run_http_script(body))


_SEED_LEDGERPROJ = """
    from app.database import async_session
    from app.models.project import Project
    from app.models.task import Task

    async with async_session() as db:
        db.add(Project(id='P-led', name='挂账项目', slug='ledger-proj'))
        db.add(Task(id='LED-1', title='挂账清单：老卡一', project_id='P-led', status='inbox'))
        db.add(Task(id='LED-2', title='挂账清单：老卡二', project_id='P-led', status='planned'))
        db.add(Task(id='LED-3', title='挂账清单：老卡三', project_id='P-led', status='inbox'))
        db.add(Task(id='LED-4', title='挂账清单：老卡四', project_id='P-led', status='inbox'))
        await db.commit()
"""


def test_ledger_hints_top3_oldest_first_and_project_scope():
    """≤3 上限（created_at 老在前）+ 项目组隔离（NULL 组不串门）+ 元素形状 {id,title} + show 键集。"""
    body = _SEED_LEDGERPROJ + """
    # NULL 组建卡：P-led 的清单卡不串门
    r = await c.post('/api/tasks', json={'title': 'NULL 组的卡不串门', 'source': 'agent:builder-t'})
    assert r.status_code == 201, r.text
    assert r.json()['ledger_hints'] == [], r.json()
    r2 = await c.post('/api/tasks', json={'title': '挂账项目的第五张卡', 'project_id': 'P-led',
                                           'source': 'agent:builder-t'})
    assert r2.status_code == 201, r2.text
    hints = r2.json()['ledger_hints']
    assert len(hints) == 3, hints
    # created_at 老在前：种子同批落库（时间戳非降序，同秒并列走 id 升序）⇒ 稳定为 LED-1..3，LED-4 被截断
    assert [h['id'] for h in hints] == ['LED-1', 'LED-2', 'LED-3'], hints
    for h in hints:
        assert set(h) == {'id', 'title'}, h
        assert h['title'].startswith('挂账清单：'), h
    # show 键集含新字段（parity 依赖「所有端点同走 TaskResponse」）且恒 []
    r3 = await c.get(f'/api/tasks/{r2.json()["id"]}')
    assert r3.status_code == 200, r3.text
    assert 'ledger_hints' in set(r3.json()) and r3.json()['ledger_hints'] == [], r3.json()
    """
    expect_ok(run_http_script(body))


def test_migration_343_adds_waiting_on():
    """⑧ 迁移：init_db 后 tasks 含 waiting_on 列（可空 VARCHAR(20)）且 schema_migrations 落 343。"""
    body = """
    from sqlalchemy import text
    from app.database import engine

    async with engine.begin() as conn:
        info = {row[1]: row for row in
                (await conn.execute(text('PRAGMA table_info(tasks)'))).fetchall()}
        vers = [row[0] for row in (await conn.execute(text(
            'SELECT version FROM schema_migrations ORDER BY version'))).fetchall()]
    assert 'waiting_on' in info, sorted(info)
    w = info['waiting_on']
    assert w[3] == 0, w                      # notnull = 0（可空）
    assert 'VARCHAR(20)' in str(w[2]).upper(), w
    assert 343 in vers, vers
"""
    expect_ok(run_http_script(body))


def test_downgrade_343_idempotent_and_reversible():
    """⑧ 降级：downgrade_343 删列 + 删 343 行，幂等；再升级完整恢复（照 downgrade_340 先例）。"""
    body = """
    from sqlalchemy import text
    from app.database import engine, downgrade_343  # init_db 已由 harness 模板导入，勿遮蔽

    await downgrade_343()
    async with engine.begin() as conn:
        cols = [row[1] for row in
                (await conn.execute(text('PRAGMA table_info(tasks)'))).fetchall()]
        vers = [row[0] for row in (await conn.execute(text(
            'SELECT version FROM schema_migrations ORDER BY version'))).fetchall()]
    assert 'waiting_on' not in cols, cols
    assert 343 not in vers, vers
    await downgrade_343()                    # 幂等：再跑一次不炸
    await init_db()                          # 再升级 → 列与版本行完整恢复
    async with engine.begin() as conn:
        cols = [row[1] for row in
                (await conn.execute(text('PRAGMA table_info(tasks)'))).fetchall()]
        vers = [row[0] for row in (await conn.execute(text(
            'SELECT version FROM schema_migrations ORDER BY version'))).fetchall()]
    assert 'waiting_on' in cols, cols
    assert 343 in vers, vers
"""
    expect_ok(run_http_script(body))
