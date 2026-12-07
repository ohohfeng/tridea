"""卡 4c42a0ae：done 结算回溯 insight 来源链 —— 「dismiss 先行 + 任务 done 收尾」回归钉子。

场景（卡面实锤案例的抽象）：纸条 N ← 建议 I1[adopted → to_task 任务 T] + 建议 I2[dismissed]。
- I2 dismiss 时：T 还 open ⇒ 「等最后一个终态」⇒ N 不置位（既有语义，保持）；
- T done 时：修前 extract_note_refs 只认 note: 前缀，对 source=insight:<I1> 返回空
  ⇒ 最后一个终态事件触发不了结算 ⇒ N 永久卡未消耗。
修后：done 结算对 insight 来源任务回溯该建议的 evidence/rationale 纸条引用，
「无其他 open 路径才置位」语义不变。

四条腿：
① dismiss 先行 + 任务 done 收尾 ⇒ consumed 置位（本卡主判据）；
② 另一纸条的建议仍 new（open 路径）⇒ 任务 done 不置位（多路径未终态语义不破）；
③ insight evidence 混入非纸条引用（task:/spec:/不存在的 id）不计入；
④ rationale 里的 note:<id> 字面引用也回溯（经存在性校验）。

卡 13733fc7：同一链形的 **dropped 腿**见 `BODY_DROP`（PATCH 转 dropped 与 done 对称回溯）。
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

_SCRIPT_TEMPLATE = (
    "import asyncio, os, sys\n"
    "sys.path.insert(0, r'@@BACKEND@@')\n"
    "import app.models\n"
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
    script = (_SCRIPT_TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT))
              .replace("@@BODY@@", textwrap.indent(bodyscript(script_body), "        ")))
    script = finalize(script)
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="tridea-4c42a0ae-")) / "c.db")
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


BODY = r"""
import sqlite3 as _sq

BY = 'agent:4c42a0ae-test'

async def make_note(title):
    r = await c.post('/api/notes', json={'content': title, 'author': 't'})
    assert r.status_code == 201, r.text[:200]
    return r.json()['id']

async def make_insight(evidence, title, rationale_extra=''):
    r = await c.post('/api/insights', json={
        'title': title, 'writer': BY, 'model': 'test-model', 'confidence': 0.9,
        'evidence': evidence,
        'rationale': f"引用 note:{evidence[0] if evidence else ''}" + rationale_extra,
        'kind': 'optimize'})
    assert r.status_code == 201, (r.status_code, r.text[:300])
    return r.json()['id']

async def adopt_to_task(insight_id):
    # v15 口径：adopt 只记决策；to_task 才建 Task(source=insight:<id>)，返回 Task
    r = await c.post(f'/api/insights/{insight_id}/adopt', json={'by': BY})
    assert r.status_code in (200, 201), ('adopt', r.status_code, r.text[:300])
    r = await c.post(f'/api/insights/{insight_id}/to_task', json={'by': BY})
    assert r.status_code in (200, 201), ('to_task', r.status_code, r.text[:300])
    return r.json()['id']

def note_row(nid):
    with _sq.connect(os.environ['TRIDEA_DB_PATH']) as con:
        return con.execute('SELECT consumed_at, consumed_reason FROM notes WHERE id=?',
                           (nid,)).fetchone()

# ── 链 1：dismiss 先行 + 任务 done 收尾（本卡主判据 ①）────────────────
nid = await make_note('sub2api 方向纸条（存量案例同形）')
i1 = await make_insight([nid], 'I1 会被采纳')
task_id = await adopt_to_task(i1)
i2 = await make_insight([nid], 'I2 会被 dismiss')
r = await c.post(f'/api/insights/{i2}/dismiss', json={'by': BY})
assert r.status_code == 200, r.text[:300]
assert note_row(nid)[0] is None, 'dismiss 时任务还 open ⇒ 必须不置位（等最后一个终态）'

r = await c.post(f'/api/tasks/{task_id}/done', json={'note': '收尾', 'by': BY})
assert r.status_code == 200, r.text[:300]
row = note_row(nid)
assert row[0] is not None, ('任务 done 后纸条必须置位（缺陷①）', row)
assert row[1] == f'task:{task_id} done', row

# ── 链 2：另一纸条的建议仍 new（open 路径）⇒ 任务 done 不置位（语义②）──
nid2 = await make_note('另一张纸条（还有 open 建议）')
i3 = await make_insight([nid2], 'I3 采纳但建议 I4 还挂着')
t3 = await adopt_to_task(i3)
i4 = await make_insight([nid2], 'I4 保持 new（open 路径）')
r = await c.post(f'/api/tasks/{t3}/done', json={'note': '收尾', 'by': BY})
assert r.status_code == 200, r.text[:300]
assert note_row(nid2)[0] is None, ('I4 仍 new ⇒ 多路径未终态，不得置位', note_row(nid2))

# ── 链 3：非纸条引用不计入（task:/spec:/不存在的 id）＋ rationale 回溯 ──
nid3 = await make_note('链 3 纸条')
nid4 = await make_note('链 3 仅出现在 rationale 里的纸条')
i5 = await make_insight(
    [nid3, 'task:not-exist', 'spec:nope', 'ffffffff-ffff-ffff-ffff-ffffffffffff'],
    'I5 采纳（混合 evidence）',
    rationale_extra=' 另见 note:' + nid4)
t5 = await adopt_to_task(i5)
r = await c.post(f'/api/tasks/{t5}/done', json={'note': '收尾', 'by': BY})
assert r.status_code == 200, r.text[:300]
assert note_row(nid3)[0] is not None, ('混合 evidence 中的纸条也应置位', note_row(nid3))
assert note_row(nid4)[0] is not None, ('rationale 字面引用也应回溯置位', note_row(nid4))

# ── 链 4：幂等——重复 done 不重复置位（consumed_at 不动）──────────────
first = note_row(nid)
r = await c.post(f'/api/tasks/{task_id}/done', json={'note': '重复 done', 'by': BY})
assert r.status_code == 200, r.text[:300]
assert note_row(nid) == first, '重复 done 不得改写既有置位'

print('CHAIN-OK')
"""


def test_dismiss_first_then_task_done_settles():
    r = run_http_script(BODY)
    assert_ok(r, ctx="4c42a0ae 主判据")


# ---------------------------------------------------------------------------
# 卡 13733fc7：dropped 腿 —— PATCH 转 dropped 与 done 对称回溯 insight 来源链
# ---------------------------------------------------------------------------
#
# 修前 drop 结算点只用 extract_note_refs（只认 note: 前缀）⇒ source=insight:<id> 的任务被
# drop 时引用集合为空 ⇒「dismiss 先行 + 任务 drop 收尾」的纸条永远等不到结算。
# 链形与上面 done 的 BODY 一一对应（把 done 换成 PATCH status=dropped），外加既有
# note: 直接引用的回归钉子（extract_task_note_refs 是 extract_note_refs 的超集）。

BODY_DROP = r"""
import sqlite3 as _sq

BY = 'agent:13733fc7-test'

async def make_note(title):
    r = await c.post('/api/notes', json={'content': title, 'author': 't'})
    assert r.status_code == 201, r.text[:200]
    return r.json()['id']

async def make_insight(evidence, title, rationale_extra=''):
    r = await c.post('/api/insights', json={
        'title': title, 'writer': BY, 'model': 'test-model', 'confidence': 0.9,
        'evidence': evidence,
        'rationale': f"引用 note:{evidence[0] if evidence else ''}" + rationale_extra,
        'kind': 'optimize'})
    assert r.status_code == 201, (r.status_code, r.text[:300])
    return r.json()['id']

async def adopt_to_task(insight_id):
    r = await c.post(f'/api/insights/{insight_id}/adopt', json={'by': BY})
    assert r.status_code in (200, 201), ('adopt', r.status_code, r.text[:300])
    r = await c.post(f'/api/insights/{insight_id}/to_task', json={'by': BY})
    assert r.status_code in (200, 201), ('to_task', r.status_code, r.text[:300])
    return r.json()['id']

async def drop_task(task_id):
    r = await c.patch(f'/api/tasks/{task_id}', json={'status': 'dropped', 'by': BY})
    assert r.status_code == 200, ('drop', r.status_code, r.text[:300])
    assert r.json()['status'] == 'dropped', r.json()

def note_row(nid):
    with _sq.connect(os.environ['TRIDEA_DB_PATH']) as con:
        return con.execute('SELECT consumed_at, consumed_reason FROM notes WHERE id=?',
                           (nid,)).fetchone()

# ── 链 1：dismiss 先行 + 任务 drop 收尾（本卡主判据）──────────────────────
nid = await make_note('drop 链主纸条')
i1 = await make_insight([nid], 'D-I1 会被采纳')
task_id = await adopt_to_task(i1)
i2 = await make_insight([nid], 'D-I2 会被 dismiss')
r = await c.post(f'/api/insights/{i2}/dismiss', json={'by': BY})
assert r.status_code == 200, r.text[:300]
assert note_row(nid)[0] is None, 'dismiss 时任务还 open ⇒ 必须不置位（等最后一个终态）'
await drop_task(task_id)
row = note_row(nid)
assert row[0] is not None, ('任务 dropped 后纸条必须置位（卡 13733fc7：drop 与 done 对称）', row)
assert row[1] == f'task:{task_id} dropped', row

# ── 链 2：另一纸条的建议仍 new（open 路径）⇒ 任务 drop 不置位 ──────────────
nid2 = await make_note('drop 链另一张纸条（还有 open 建议）')
i3 = await make_insight([nid2], 'D-I3 采纳但 D-I4 还挂着')
t3 = await adopt_to_task(i3)
i4 = await make_insight([nid2], 'D-I4 保持 new（open 路径）')
await drop_task(t3)
assert note_row(nid2)[0] is None, ('D-I4 仍 new ⇒ 多路径未终态，不得置位', note_row(nid2))

# ── 链 3：非纸条引用不计入（task:/spec:/不存在的 id）＋ rationale 回溯 ─────
nid3 = await make_note('drop 链 3 纸条')
nid4 = await make_note('drop 链 3 仅出现在 rationale 里的纸条')
i5 = await make_insight(
    [nid3, 'task:not-exist', 'spec:nope', 'ffffffff-ffff-ffff-ffff-ffffffffffff'],
    'D-I5 采纳（混合 evidence）',
    rationale_extra=' 另见 note:' + nid4)
t5 = await adopt_to_task(i5)
await drop_task(t5)
assert note_row(nid3)[0] is not None, ('混合 evidence 中的纸条也应置位', note_row(nid3))
assert note_row(nid4)[0] is not None, ('rationale 字面引用也应回溯置位', note_row(nid4))

# ── 链 4：note: 直接引用（source / evidence 两形态）drop 照旧结算（回归钉子）──
nid5 = await make_note('source 直接引用的纸条')
r = await c.post('/api/tasks', json={'title': 'drop 直接引用卡', 'source': f'note:{nid5}'})
assert r.status_code == 201, r.text[:300]
t6 = r.json()['id']
await drop_task(t6)
assert note_row(nid5)[1] == f'task:{t6} dropped', ('source note: 引用 drop 照旧结算', note_row(nid5))
nid6 = await make_note('evidence 引用的纸条')
r = await c.post('/api/tasks', json={'title': 'drop evidence 引用卡', 'evidence': [f'note:{nid6}']})
assert r.status_code == 201, r.text[:300]
t7 = r.json()['id']
await drop_task(t7)
assert note_row(nid6)[1] == f'task:{t7} dropped', ('evidence note: 引用 drop 照旧结算', note_row(nid6))

print('DROP-CHAIN-OK')
"""


def test_dismiss_first_then_task_dropped_settles():
    r = run_http_script(BODY_DROP)
    assert_ok(r, ctx="13733fc7 drop 腿")
