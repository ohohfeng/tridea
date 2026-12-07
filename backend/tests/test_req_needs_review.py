"""卡 c0eec5ac ④-B：跨项目需复核聚合视图（GET /api/requirements/derived/needs-review）契约测试。

纪律（同 test_req_derivation.py）：
- 全部 `TRIDEA_DB_PATH` 临时文件 + 子进程（database.py 在 import 期绑定 engine，进程内复用会撞库锁）；
- 聚合口径判据：**counts 四档 == 逐项目 GET /derived 客户端计数之和**（多项目隔离库造数据，
  与前端项目页过滤同口径统计 flags）；
- 零写复核：API 探测前后回查库，全表行数逐表不变（端点必须零写路径，SELECT-only）。
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

PID1 = "11111111-1111-1111-1111-111111111111"  # alpha：conflict + vague + noise + 干净
PID2 = "22222222-2222-2222-2222-222222222222"  # beta：双旗标（conflict+vague）+ 干净
PID3 = "33333333-3333-3333-3333-333333333333"  # gamma：只有 vague
PID4 = "44444444-4444-4444-4444-444444444444"  # delta：有项目、**无派生状态** ⇒ 贡献 0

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


def _run_http(db_path: Path, body: str):
    script = _SCRIPT_TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@", textwrap.indent(bodyscript(body), "        "))
    script = finalize(script)
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(db_path)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


def _init_db(db_path: Path) -> None:
    proc = subprocess.run(
        [PYTHON, "-c",
         "import asyncio, sys\n"
         f"sys.path.insert(0, r'{BACKEND_ROOT}')\n"
         "import app.models\n"
         "from app.database import init_db\n"
         "asyncio.run(init_db())\n"],
        capture_output=True, text=True,
        env={**os.environ, "TRIDEA_DB_PATH": str(db_path),
             "PYTHONPATH": str(BACKEND_ROOT)},
        cwd=str(BACKEND_ROOT), timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]


def _build_db(path: Path) -> Path:
    """多项目隔离库：3 个有派生状态的项目 + 1 个无状态项目；含旧 run 陷阱行。"""
    _init_db(path)
    con = sqlite3.connect(path)
    for pid, name in ((PID1, "alpha"), (PID2, "beta"), (PID3, "gamma"), (PID4, "delta")):
        con.execute(
            "INSERT INTO projects (id, name, slug, status, completion, tech_stack, tags,"
            " is_locked, created_at, updated_at) VALUES (?,?,?,'active',0,'[]','[]',0,"
            "'2026-01-01','2026-01-01')", (pid, name, name))
    # 成员条目：1-5 → alpha，6-8 → beta，9 → gamma（delta 无条目）
    entries = [(1, PID1, "E1"), (2, PID1, "E2"), (3, PID1, "E3"), (4, PID1, "E4"),
               (5, PID1, "E5"), (6, PID2, "E6"), (7, PID2, "E7"), (8, PID2, "E8"),
               (9, PID3, "E9")]
    for i, pid, text in entries:
        con.execute(
            "INSERT INTO requirement_entries (id, project_id, verbatim, context, source,"
            " status, created_at) VALUES (?,?,?,'','user-original','active','2026-01-02')",
            (i, pid, text))
    # 两个 run：R0 是旧 run（陷阱：它的旗标组不得被聚合到），R1 是当前 run（3 项目共享，生产常态）
    for run_id, digest in (("R0", "digest-old"), ("R1", "digest-new")):
        con.execute(
            "INSERT INTO requirement_derivation_runs (run_id, started_at, finished_at, mode,"
            " model, source_rows, source_digest, sends, usage_json, status, imported_at)"
            " VALUES (?, '2026-01-03T00:00:00', '2026-01-03T00:01:00', 'live',"
            " 'agnes-3.0-flash', 9, ?, 1, '{}', 'COMPLETE', '2026-01-03T00:02:00')",
            (run_id, digest))
    # 派生组（id 按插入顺序自增 1..8）
    derivations = [
        # (run_id, project_id, group_key, claim, state, relation, flags, flag_reason,
        #  quote, quote_literal, confidence, n_members)
        ("R1", PID1, "g-a1", "冲突组A", "unresolved", "standalone",
         '["conflict"]', "两条要求互斥", "E1", 1, "needs-review", 2),          # id 1
        ("R1", PID1, "g-a2", "含糊组B", "unresolved", "standalone",
         '["vague"]', "指代不明", None, None, "needs-review", 1),              # id 2
        ("R1", PID1, "g-a3", "噪声组C", "current", "standalone",
         '["noise"]', "聊天残留", None, None, "needs-review", 1),              # id 3
        ("R1", PID1, "g-a4", "干净组D", "current", "standalone",
         '[]', None, None, None, "certain", 1),                                # id 4
        ("R1", PID2, "g-b1", "双旗标组E", "unresolved", "duplicate",
         '["conflict","vague"]', "既矛盾又含糊", None, None, "needs-review", 2),  # id 5
        ("R1", PID2, "g-b2", "干净组F", "current", "standalone",
         '[]', None, None, None, "certain", 1),                                # id 6
        ("R1", PID3, "g-c1", "含糊组G", "unresolved", "standalone",
         '["vague"]', "范围未定", None, None, "needs-review", 1),              # id 7
        ("R0", PID1, "g-old", "旧run旗标组（不得出现）", "unresolved", "standalone",
         '["conflict"]', "已过时", None, None, "needs-review", 1),             # id 8
    ]
    for d in derivations:
        con.execute(
            "INSERT INTO requirement_derivations (run_id, project_id, group_key, claim,"
            " state, relation, flags, flag_reason, quote, quote_literal, confidence,"
            " n_members) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", d)
    members = [(1, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 6), (5, 7), (6, 8), (7, 9), (8, 1)]
    con.executemany("INSERT INTO requirement_derivation_members VALUES (?,?)", members)
    # delta 故意无 project_state 行
    con.executemany(
        "INSERT INTO requirement_derivation_project_state VALUES (?,?,?,?,?)",
        [(PID1, "alpha", 5, "R1", "2026-01-03"),
         (PID2, "beta", 8, "R1", "2026-01-03"),
         (PID3, "gamma", 9, "R1", "2026-01-03")])
    con.commit()
    con.close()
    return path


def _db_counts(db_path: Path) -> dict[str, int]:
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    names = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '%_fts%'")]
    out = {}
    for t in sorted(names):
        out[t] = con.execute(f"SELECT COUNT(*) FROM \"{t}\"").fetchone()[0]
    con.close()
    return out


# 期望口径（与 _build_db 造的数据一一对应）：
#   flagged = d1,d2,d3,d5,d7 = 5；conflict = d1,d5 = 2；vague = d2,d5,d7 = 3；noise = d3 = 1
#   旧 run 的 id=8（conflict）必须被口径排除 —— 否则 conflict 会错成 3
EXPECTED_COUNTS = {"flagged": 5, "conflict": 2, "vague": 3, "noise": 1}
EXPECTED_FLAGGED_IDS = [1, 2, 3, 5, 7]  # 排序（project_name, id）：alpha 1,2,3 → beta 5 → gamma 7


@pytest.fixture()
def agg_db(tmp_path):
    return _build_db(tmp_path / "agg.db")


def test_aggregate_counts_equal_sum_of_per_project(agg_db):
    """★ 主判据：聚合 counts 四档 == 逐项目页（现有 /derived 端点）客户端过滤计数之和。"""
    body = """
import json
r = await c.get('/api/requirements/derived/needs-review')
assert r.status_code == 200, r.text
agg = r.json()

# 逐项目页计数：与前端 RequirementsDerivedPage 的 matchFilter 同口径（客户端统计 flags）
per = {}
for pid in ('%PID1%', '%PID2%', '%PID3%', '%PID4%'):
    rp = await c.get('/api/projects/%s/requirements/derived' % pid)
    assert rp.status_code == 200, rp.text
    d = rp.json()
    per[pid] = {
        'groups': len(d['groups']),
        'flagged': sum(1 for g in d['groups'] if g['flags']),
        'conflict': sum(1 for g in d['groups'] if 'conflict' in g['flags']),
        'vague': sum(1 for g in d['groups'] if 'vague' in g['flags']),
        'noise': sum(1 for g in d['groups'] if 'noise' in g['flags']),
    }
sums = {k: sum(per[p][k] for p in per) for k in ('flagged', 'conflict', 'vague', 'noise')}

# 聚合 = 各项目之和（四档逐一相等）
assert agg['counts'] == sums, (agg['counts'], sums, per)
assert agg['counts'] == {'flagged': 5, 'conflict': 2, 'vague': 3, 'noise': 1}, agg['counts']
assert agg['total'] == 5 and agg['count'] == 5, (agg['total'], agg['count'])
assert agg['projects'] == 3, agg['projects']          # delta 无派生状态 ⇒ 不计
assert agg['has_more'] is False, agg['has_more']
assert agg['flag'] == 'flagged', agg['flag']          # 缺省 = flagged

# 旧 run 的旗标组（id=8）不得混入；无状态项目（delta）不得出现
ids = [g['id'] for g in agg['items']]
assert ids == [1, 2, 3, 5, 7], ids
assert all(g['project_id'] != '%PID4%' for g in agg['items'])
assert 'g-old' not in {g['group_key'] for g in agg['items']}

# 组卡形状：项目 id/name、group_key、claim、flags、成员数、成员 id 列表 + 原文回源
a1 = next(g for g in agg['items'] if g['id'] == 1)
assert a1['project_id'] == '%PID1%' and a1['project_name'] == 'alpha', a1
assert a1['group_key'] == 'g-a1' and a1['claim'] == '冲突组A', a1
assert a1['flags'] == ['conflict'] and a1['member_count'] == 2, a1
assert a1['member_ids'] == [1, 2] and len(a1['members']) == 2, a1
assert a1['members'][0]['verbatim'] == 'E1', a1        # 详情逐字回源
assert a1['flag_reason'] == '两条要求互斥', a1
b1 = next(g for g in agg['items'] if g['id'] == 5)
assert b1['flags'] == ['conflict', 'vague'], b1        # 双旗标组原样透传
assert b1['member_count'] == len(b1['member_ids']) == len(b1['members']) == 2, b1
for g in agg['items']:
    assert g['project_name'], g                        # 项目名非空（projects 表同源）
    assert g['member_count'] == len(g['member_ids']) == len(g['members']), g
print('COUNTS', json.dumps(agg['counts'], ensure_ascii=False))
print(%SENTINEL%)
"""
    body = (body.replace("%PID1%", PID1).replace("%PID2%", PID2)
                .replace("%PID3%", PID3).replace("%PID4%", PID4)
                .replace("%SENTINEL%", repr(SENTINEL)))
    proc = _run_http(agg_db, body)
    assert_ok(proc, ctx="aggregate-count-equality")
    assert "COUNTS" in proc.stdout, proc.stdout[-2000:]


def test_flag_filter_conflict_vague_noise(agg_db):
    """conflict/vague/noise 逐档过滤 + 非法 flag 422；双旗标组同时出现在两档（并集语义）。"""
    body = """
r1 = await c.get('/api/requirements/derived/needs-review', params={'flag': 'conflict'})
assert r1.status_code == 200, r1.text
d1 = r1.json()
assert d1['total'] == 2 and [g['id'] for g in d1['items']] == [1, 5], d1
assert all('conflict' in g['flags'] for g in d1['items']), d1

r2 = await c.get('/api/requirements/derived/needs-review', params={'flag': 'vague'})
assert r2.status_code == 200, r2.text
d2 = r2.json()
assert d2['total'] == 3 and [g['id'] for g in d2['items']] == [2, 5, 7], d2
assert all('vague' in g['flags'] for g in d2['items']), d2

r3 = await c.get('/api/requirements/derived/needs-review', params={'flag': 'noise'})
assert r3.status_code == 200, r3.text
d3 = r3.json()
assert d3['total'] == 1 and [g['id'] for g in d3['items']] == [3], d3

# 双旗标组（id=5）在 conflict 与 vague 两档都出现（并集语义，非互斥）
assert 5 in [g['id'] for g in d1['items']] and 5 in [g['id'] for g in d2['items']]

# 显式 flagged 与缺省同义
r4 = await c.get('/api/requirements/derived/needs-review', params={'flag': 'flagged'})
assert r4.status_code == 200 and r4.json()['total'] == 5, r4.text

# 非法 flag ⇒ 422，报错指得出合法值
r5 = await c.get('/api/requirements/derived/needs-review', params={'flag': 'bogus'})
assert r5.status_code == 422, r5.text
assert 'flag' in r5.text and 'bogus' in r5.text, r5.text
print(%SENTINEL%)
""".replace("%SENTINEL%", repr(SENTINEL))
    assert_ok(_run_http(agg_db, body), ctx="flag-filter")


def test_pagination_boundaries(agg_db):
    """分页边界：size=0 / 超限 / 非法值 / page=0 一律 422；合法翻页不重不漏且 has_more 真实。"""
    body = """
# 422 组：size=0（ge=1）/ 超限 201（le=200）/ 非法值 / page=0
for params in ({'size': 0}, {'size': 201}, {'size': 'abc'}, {'size': -1}, {'page': 0}):
    r = await c.get('/api/requirements/derived/needs-review', params=params)
    assert r.status_code == 422, (params, r.status_code, r.text[:200])

# 合法翻页（size=2，flagged 共 5 组 → 3 页）：并集 == 全量、两页不重叠、has_more 真实
seen = []
for p in (1, 2, 3):
    r = await c.get('/api/requirements/derived/needs-review', params={'page': p, 'size': 2})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d['page'] == p and d['size'] == 2, d
    assert d['total'] == 5, d['total']
    seen.extend(g['id'] for g in d['items'])
    assert d['has_more'] is (p < 3), (p, d['has_more'])
assert sorted(seen) == [1, 2, 3, 5, 7], seen
assert len(seen) == len(set(seen)), '翻页重叠 —— 分页不可用'

# 上边界合法值 size=200：一页装下全部，has_more False
r = await c.get('/api/requirements/derived/needs-review', params={'size': 200})
assert r.status_code == 200 and r.json()['count'] == 5 and r.json()['has_more'] is False, r.text

# 超出末页：空页但计数仍真实（total 不受页码影响）
r = await c.get('/api/requirements/derived/needs-review', params={'page': 99, 'size': 50})
assert r.status_code == 200 and r.json()['count'] == 0 and r.json()['total'] == 5, r.text
print(%SENTINEL%)
""".replace("%SENTINEL%", repr(SENTINEL))
    assert_ok(_run_http(agg_db, body), ctx="pagination-boundaries")


def test_unknown_query_param_is_422(agg_db):
    """query 守卫：未声明参数 ⇒ 422 且指得出键（防「拼错参数静默回 200」假绿家族）。"""
    body = """
r = await c.get('/api/requirements/derived/needs-review?flagg=conflict')
assert r.status_code == 422, r.text
assert 'flagg' in r.text and 'unknown query parameter' in r.text, r.text
print(%SENTINEL%)
""".replace("%SENTINEL%", repr(SENTINEL))
    assert_ok(_run_http(agg_db, body), ctx="query-guard")


def test_zero_write_after_probe(agg_db):
    """★ 零写复核：API 探测（含过滤/翻页/项目页）前后回查库，全表行数逐表不变。"""
    before = _db_counts(agg_db)
    body = """
# 探针组合：缺省 / 逐档过滤 / 翻页 / 单项目页 —— 全部只读 GET
for params in ({}, {'flag': 'conflict'}, {'flag': 'vague'}, {'flag': 'noise'},
               {'page': 2, 'size': 2}, {'size': 200}):
    r = await c.get('/api/requirements/derived/needs-review', params=params)
    assert r.status_code == 200, (params, r.text[:200])
for pid in ('%PID1%', '%PID2%', '%PID3%', '%PID4%'):
    r = await c.get('/api/projects/%s/requirements/derived' % pid)
    assert r.status_code == 200, r.text
print(%SENTINEL%)
""".replace("%PID1%", PID1).replace("%PID2%", PID2).replace("%PID3%", PID3).replace(
        "%PID4%", PID4).replace("%SENTINEL%", repr(SENTINEL))
    proc = _run_http(agg_db, body)
    assert_ok(proc, ctx="zero-write-probe")
    after = _db_counts(agg_db)
    assert before == after, (
        "API 探测后库发生了写入 —— 违反零写硬约束：\n"
        f"before={before}\nafter={after}\n"
        f"diff={ {k: (before.get(k), after.get(k)) for k in set(before) | set(after)
                 if before.get(k) != after.get(k)} }"
    )
    # 双保险：显式钉住最关键的几张表（activity_log 有写入会在这里当场红）
    for t in ("requirement_entries", "requirement_derivations",
              "requirement_derivation_members", "requirement_derivation_runs",
              "requirement_derivation_project_state", "activity_log", "jobs", "req_status_log"):
        assert before.get(t) == after.get(t), (t, before.get(t), after.get(t))
