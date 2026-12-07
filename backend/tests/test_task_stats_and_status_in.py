"""E78/task-78：聚合计数端点 `/api/tasks/stats` + `status_in` 多值筛选 + id 兜底排序。

口径对照（**不许造第二套判据**）：
  · 未复核完成卡 = 前端 `isUncheckedDone`（`TasksPage.tsx:127`）：`status==='done' && !(checked_by && check_method)`
  · 近 7 天分界 = 完成时间 `completed_at`，空则回落 `updated_at`（前端 `doneAtMs` 同）
  · 计数一律全库 total（不拉行数、不受 size 上限截断）

harness 两个坑（都实测踩过，别改回去）：
  1. 生成脚本**不能用 `%` 格式化**（装置里有 `'seed-%d' % i`）⇒ 用占位符 `replace`。
  2. 源文件里 `SEED` 与各调用块**都缩进 4 空格**，`run_http` 统一 `dedent` 恰好去掉这层。
     缩进不一致会让生成的脚本 `IndentationError`，子进程 `returncode=0` + stdout 空 ⇒ **全部假绿**
     （实测：M2/M3/M4 变异都不红，就是这个原因）。`compile()` 自检就是为了让这种假绿当场炸出来。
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
PYTHON = str(BACKEND_ROOT / ".venv-p1" / "Scripts" / "python.exe")
if not Path(PYTHON).exists():
    PYTHON = sys.executable


def run_http(script_body: str) -> subprocess.CompletedProcess[str]:
    body = textwrap.dedent(script_body).strip()
    script = (
        "import asyncio, json, os, sys\n"
        "from datetime import datetime, timedelta, timezone\n"
        "sys.path.insert(0, r'__BACKEND_ROOT__')\n"
        "import app.models\n"  # noqa: F401
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://t') as c:\n"
        + textwrap.indent(bodyscript(body), "        ")
        + "\n"
        "asyncio.run(main())\n"
    ).replace("__BACKEND_ROOT__", str(BACKEND_ROOT))
    compile(script, "<generated-e78>", "exec")   # 假绿防线：语法错当场炸
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "e78.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        script = finalize(script)
        return subprocess.run([PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
                              text=True, capture_output=True, check=False)


def ok(proc: subprocess.CompletedProcess[str]) -> None:
    assert_ok(proc)


# 装置：直接写库造卡（避开端点语义，专测读取侧）。**源文件里整体缩进 4 空格**（见文件头坑 2）。
SEED = """
    import app.models  # noqa: F401
    from app.database import async_session
    from app.models.task import Task

    def _t(days_ago):
        return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days_ago)

    async def seed(rows):
        async with async_session() as db:
            for i, kw in enumerate(rows):
                kw = dict(kw)
                kw.setdefault('title', 'seed-%d' % i)
                db.add(Task(**kw))
            await db.commit()
"""


def test_stats_matches_frontend_judge():
    """统计值与**独立复算**（按前端判据逐卡判定）逐格一致；且不受 size 截断影响。"""
    body = SEED + """
    await seed([
        # 未复核完成卡（近 7 天）——3 张
        {'status': 'done', 'completed_at': _t(1), 'checked_by': None, 'check_method': None},
        {'status': 'done', 'completed_at': _t(2), 'checked_by': '', 'check_method': ''},
        {'status': 'done', 'completed_at': _t(3), 'checked_by': None, 'check_method': 'test'},
        # 未复核完成卡（历史）——2 张
        {'status': 'done', 'completed_at': _t(30), 'checked_by': None, 'check_method': None},
        {'status': 'done', 'completed_at': None, 'updated_at': _t(40),
         'checked_by': 'agent:x', 'check_method': None},
        # 已复核完成卡——2 张
        {'status': 'done', 'completed_at': _t(1), 'checked_by': 'agent:x', 'check_method': 'test'},
        {'status': 'done', 'completed_at': _t(20), 'checked_by': 'human', 'check_method': 'manual'},
        # 非 done
        {'status': 'inbox'}, {'status': 'planned'}, {'status': 'doing'}, {'status': 'dropped'},
    ])

    # 独立复算：拉全量后按前端判据在客户端数 —— 与端点返回对账
    items = (await c.get('/api/tasks', params={'size': 200})).json()['items']
    unchecked = [t for t in items
                 if t['status'] == 'done' and not (t.get('checked_by') and t.get('check_method'))]
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=7)

    def done_at(t):
        raw = t.get('completed_at') or t['updated_at']
        return datetime.fromisoformat(raw.replace('Z', '+00:00')).replace(tzinfo=None)

    recent = [t for t in unchecked if done_at(t) >= cutoff]
    by_status_local = {}
    for t in items:
        by_status_local[t['status']] = by_status_local.get(t['status'], 0) + 1

    s = (await c.get('/api/tasks/stats')).json()
    assert s['unchecked_done']['total'] == len(unchecked), (s['unchecked_done'], len(unchecked))
    assert s['unchecked_done']['recent'] == len(recent), (s['unchecked_done'], len(recent))
    assert s['unchecked_done']['old'] == len(unchecked) - len(recent)
    assert s['unchecked_done']['recent_days'] == 7
    assert s['by_status'] == by_status_local, (s['by_status'], by_status_local)
    assert s['open_total'] == (s['by_status']['inbox'] + s['by_status']['planned']
                               + s['by_status']['doing'])
    assert s['criterion']['unchecked_done']          # 口径自带说明

    # 计数不是"本页行数"：size=1 时列表只回 1 行（total 仍是全库），stats 不受影响
    one = (await c.get('/api/tasks', params={'status': 'done', 'size': 1})).json()
    assert len(one['items']) == 1 and one['total'] == 7, (len(one['items']), one['total'])
    s2 = (await c.get('/api/tasks/stats')).json()
    assert s2['unchecked_done']['total'] == len(unchecked) == 5, s2['unchecked_done']
"""
    ok(run_http(body))


def test_stats_counts_full_db_beyond_page_size():
    """超过 `PAGE_SIZE_MAX` 的规模下仍是全库计数（拉行数会截断成 200）。"""
    body = SEED + """
    await seed([{'status': 'done', 'completed_at': _t(1), 'checked_by': None, 'check_method': None}
                for _ in range(260)])
    s = (await c.get('/api/tasks/stats')).json()
    assert s['unchecked_done']['total'] == 260, s['unchecked_done']
    assert s['by_status']['done'] == 260, s['by_status']
    lst = (await c.get('/api/tasks', params={'status': 'done', 'size': 200})).json()
    assert len(lst['items']) == 200 and lst['total'] == 260      # 行数截断，total 不截断
"""
    ok(run_http(body))


def test_status_in_equivalent_to_status_and_union():
    """`status_in=X` ≡ `status=X`；多值 = 并集；与 `status` 同给为 AND。"""
    body = SEED + """
    await seed([{'status': s} for s in ['inbox', 'inbox', 'planned', 'doing', 'done', 'dropped']])

    for st in ['inbox', 'planned', 'doing', 'done', 'dropped']:
        a = (await c.get('/api/tasks', params={'status': st})).json()
        b = (await c.get('/api/tasks', params={'status_in': st})).json()
        assert a['total'] == b['total'], (st, a['total'], b['total'])
        assert sorted(x['id'] for x in a['items']) == sorted(x['id'] for x in b['items']), st

    u = (await c.get('/api/tasks', params={'status_in': 'inbox,planned,doing'})).json()
    assert u['total'] == 4, u['total']              # 2 inbox + 1 planned + 1 doing
    assert {x['status'] for x in u['items']} == {'inbox', 'planned', 'doing'}

    p = (await c.get('/api/tasks', params={'status_in': ' inbox , doing ,inbox '})).json()
    assert p['total'] == 3, p['total']              # 空白容忍 + 去重

    both = (await c.get('/api/tasks', params={'status': 'inbox', 'status_in': 'inbox,doing'})).json()
    assert both['total'] == 2, both['total']        # AND（交集）
    empty = (await c.get('/api/tasks', params={'status': 'planned', 'status_in': 'inbox,doing'})).json()
    assert empty['total'] == 0 and empty['items'] == []
"""
    ok(run_http(body))


def test_status_in_rejects_bad_input():
    """非法入参一律 422（不静默忽略、不静默清空）。"""
    body = SEED + """
    await seed([{'status': 'inbox'}])
    cases = {
        '': '空串',
        'inbox,': '多余逗号（空项）',
        ',inbox': '前导逗号',
        'bogus': '未登记状态',
        'inbox,bogus': '部分未登记',
        'INBOX': '大小写不符（不猜）',
    }
    for raw, why in cases.items():
        r = await c.get('/api/tasks', params={'status_in': raw})
        assert r.status_code == 422, (why, raw, r.status_code, r.text[:120])
        assert 'status_in' in r.text, (why, r.text[:200])
    r = await c.get('/api/tasks')          # 未传 ⇒ 不筛（旧行为）
    assert r.status_code == 200 and r.json()['total'] == 1
"""
    ok(run_http(body))


def test_stats_route_not_shadowed():
    """`/api/tasks/stats` 不被 `/{task_id}` 吃掉（声明顺序 + 响应形状 + 入参校验）。"""
    body = SEED + """
    await seed([{'status': 'inbox'}])
    r = await c.get('/api/tasks/stats')
    assert r.status_code == 200, (r.status_code, r.text[:200])
    j = r.json()
    # M3（卡 00993176）：契约加了 never_doing_done（完成卡里从未挂过「进行中」的计数）
    # P1f（老板 2026-10-05）：新增 stale_open（旧未结卡计数）—— 键集断言随之更新。
    assert set(j) == {'by_status', 'open_total', 'unchecked_done', 'never_doing_done',
                      'stale_open', 'baseline_stale', 'criterion'}, set(j)
    # ★ 新字段也要有结构断言（不然它就是个没人守的空壳）
    assert set(j['stale_open']) == {'stale_days', 'total', 'pct', 'oldest', 'criterion'}, set(j['stale_open'])
    assert j['stale_open']['stale_days'] == 7, j['stale_open']
    # 参数可调 + 越界 422（与 recent_days 同族）
    assert (await c.get('/api/tasks/stats', params={'stale_days': 0})).status_code == 422
    assert (await c.get('/api/tasks/stats', params={'stale_days': 99999})).status_code == 422
    # fb429386：契约加了政策分桶三键（保持精确相等，字段集漂移仍要被拦住）
    assert set(j['unchecked_done']) == {'total', 'recent', 'old', 'recent_days',
                                        'pre_policy', 'post_policy', 'policy_since'}
    # M3：新计数自带口径自述（**判据只有一份**：与 done 的 never_doing 警告同源）
    assert set(j['never_doing_done']) == {'done_total', 'never_doing', 'pct', 'criterion'}, set(j['never_doing_done'])
    assert 'doing' in j['never_doing_done']['criterion'], j['never_doing_done']
    assert j['unchecked_done']['pre_policy'] + j['unchecked_done']['post_policy'] == j['unchecked_done']['total']
    assert (await c.get('/api/tasks/stats', params={'recent_days': -1})).status_code == 422
    assert (await c.get('/api/tasks/stats', params={'recent_days': 9999})).status_code == 422
"""
    ok(run_http(body))


def test_pagination_no_dup_or_missing_with_tied_timestamps():
    """并列时间戳下 12 页 × 50 走完 600 张：0 重复 / 0 漏行（**回归护栏**）。"""
    body = SEED + """
    stamp = _t(5)
    await seed([{'status': 'inbox', 'created_at': stamp, 'title': 'a%d' % i} for i in range(600)])
    seen = []
    for page in range(1, 13):
        r = (await c.get('/api/tasks', params={'page': page, 'size': 50})).json()
        seen.extend(t['id'] for t in r['items'])
    assert len(seen) == 600, len(seen)
    assert len(set(seen)) == 600, '重复 %d 行' % (600 - len(set(seen)))
    assert (await c.get('/api/tasks')).json()['total'] == 600
    st = (await c.get('/api/tasks/stats')).json()
    assert st['by_status']['inbox'] == 600
"""
    ok(run_http(body))


def test_list_order_by_has_id_tiebreak():
    """排序子句**必须**含 id 兜底（删掉即红）。

    这是"并列时间戳下确定性"的唯一保证点，也是对**单一来源** `_task_order_by()` 的断言：
    直接对子句求值，不依赖 SQLite 实际返回什么（实测"断言 id 降序"不能稳定证伪 ⇒ 会假绿）。
    """
    from app.api.tasks import _task_order_by

    clauses = [str(c) for c in _task_order_by()]
    assert clauses == ["tasks.created_at DESC", "tasks.id DESC"], clauses
