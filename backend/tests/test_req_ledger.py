"""卡 40175b4c：req-ledger 一批的机械验收（规格 §6 A1–A7 的自动化部分）。

- A1 迁移可升可降：upgrade（init_db）→ downgrade_340 → 再 upgrade，对象级断言；
- A2 verbatim 字节级往返一致（全角引号/换行/标点/emoji/tab/尾空格）；
- A3 直连隔离库 UPDATE（四保护列，含 NULL→值 与 值→NULL）与 DELETE 均被触发器拒绝；
- A4 PATCH status 恰好 +1 行 req_status_log；缺 by ⇒ 422；同值/superseded 规则；
- A5 FTS 命中 + after_id 游标全量遍历（无重复无遗漏）+ FTS 语法错 422；
- A6 view：仅 active、budget 整条装箱（条目边界截断）、游标续读、format=md；
- A7 CLI req add/ls/search/status 真实往返（uvicorn 子进程 + 真实 CLI 子进程）；
- policy v22：states.requirements 段存在、version="22"。

隔离纪律：全部用 TRIDEA_DB_PATH 临时文件 + 子进程（database.py 在 import 期绑定
engine，进程内复用会撞库锁，test_p3_insights.py 同款约束）。A9（git status 写集）
与 A10（交付报告）由交付流程覆盖，不在本文件。
"""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, assert_cli_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(BACKEND_ROOT))


# ---------------------------------------------------------------------------
# 子进程装置
# ---------------------------------------------------------------------------

def _run_py(code: str, db_path: Path) -> subprocess.CompletedProcess[str]:
    """裸 python 子进程（无 ASGI）：init_db / downgrade_340 等数据库级操作。"""
    script = finalize(
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'@@BACKEND@@')\n"
        "import app.models\n"
        "from app.database import init_db\n"
        "async def main():\n"
        "@@BODY@@\n"
        "asyncio.run(main())\n".replace("@@BACKEND@@", str(BACKEND_ROOT))
        .replace("@@BODY@@", textwrap.indent(textwrap.dedent(code).strip(), "    "))
    )
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(db_path)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


_HTTP_TEMPLATE = (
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


def run_http_script(script_body: str, db_path: Path | None = None):
    """ASGI 子进程（test_query_param_contract.py 同款模板，@@ 占位防 % 转义）。

    返回 (proc, db_path)：db_path 回传给需要直连隔离库断言的用例（A3/A4）。
    """
    if db_path is None:
        db_path = Path(tempfile.mkdtemp(prefix="tridea-req-")) / "req.db"
    script = (_HTTP_TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT))
              .replace("@@BODY@@", textwrap.indent(bodyscript(script_body), "        ")))
    script = finalize(script)
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(db_path)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    proc = subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)
    return proc, db_path


_ACTOR = "agent:req-builder-test"


def _make_project_body(c, name: str) -> str:
    """（body 内联片段）建项目并回显 id —— 各用例开头复用。"""
    return (
        f"r = await c.post('/api/projects', json={{'name': {name!r}}})\n"
        "assert r.status_code == 201, ('project create', r.status_code, r.text[:300])\n"
        "pid = r.json()['id']\n"
    )


# ---------------------------------------------------------------------------
# A1 迁移可升可降（规格 §5.4：隔离实例 upgrade/downgrade 双向通过）
# ---------------------------------------------------------------------------

_REQ_OBJECTS = {
    ("table", "requirement_entries"),
    ("table", "req_status_log"),
    ("table", "requirement_entries_fts"),
    ("trigger", "req_entries_no_update_verbatim"),
    ("trigger", "req_entries_no_delete"),
    ("trigger", "req_entries_fts_insert"),
    ("trigger", "req_entries_fts_update"),
}


def _db_objects(db_path: Path) -> set:
    with sqlite3.connect(db_path) as con:
        return {(r[0], r[1]) for r in con.execute("SELECT type, name FROM sqlite_master")}


def _db_versions(db_path: Path) -> list[int]:
    with sqlite3.connect(db_path) as con:
        return [r[0] for r in con.execute("SELECT version FROM schema_migrations ORDER BY version")]


def test_a1_migration_upgrade_downgrade_upgrade():
    # ignore_cleanup_errors：Windows 上 TemporaryDirectory 清理会撞 SQLite 句柄
    # （WinError 32，conftest.py 同款已知噪音 —— 断言已跑完，不能让清理报错冒充用例红）。
    with tempfile.TemporaryDirectory(prefix="tridea-req-a1-", ignore_cleanup_errors=True) as tmp:
        db_path = Path(tmp) / "a1.db"
        # upgrade：init_db（create_all + 迁移 340）
        p = _run_py("await init_db()\nprint('UP-OK')", db_path)
        assert_cli_ok(p, contains=("UP-OK",), ctx="A1 upgrade#1")
        assert "UP-OK" in p.stdout
        assert not (_REQ_OBJECTS - _db_objects(db_path)), "upgrade 后 req-ledger 对象缺失"
        assert 340 in _db_versions(db_path)

        # downgrade：显式降级（触发器 → FTS → 两张表 → schema_migrations 行）
        p = _run_py("from app.database import engine, downgrade_340\n"
                    "await downgrade_340()\n"
                    "await engine.dispose()\n"
                    "print('DOWN-OK')", db_path)
        assert_cli_ok(p, contains=("DOWN-OK",), ctx="A1 downgrade")
        assert "DOWN-OK" in p.stdout
        left = {obj for obj in _REQ_OBJECTS if obj in _db_objects(db_path)}
        assert not left, f"downgrade 后仍残留：{left}"
        assert 340 not in _db_versions(db_path)

        # 再 upgrade：对象完整重建，触发器重新生效
        p = _run_py("await init_db()\nprint('UP2-OK')", db_path)
        assert_cli_ok(p, contains=("UP2-OK",), ctx="A1 upgrade#2")
        assert not (_REQ_OBJECTS - _db_objects(db_path)), "再 upgrade 后对象未重建"
        assert 340 in _db_versions(db_path)
        with sqlite3.connect(db_path) as con:
            con.execute("INSERT INTO requirement_entries(project_id,verbatim,source) "
                        "VALUES('x','再升级后写入','user-original')")
            try:
                con.execute("DELETE FROM requirement_entries")
                raise AssertionError("再 upgrade 后 DELETE 未被触发器拒绝（A1 闸失效）")
            except sqlite3.IntegrityError as exc:
                assert "append-only" in str(exc), exc


# ---------------------------------------------------------------------------
# A2 verbatim 字节级往返一致
# ---------------------------------------------------------------------------

# 全角引号 / 换行 / 标点 / emoji / tab / 反斜杠 / 尾空格 —— 逐字铁律的必考样本
_A2_VERBATIM = "“需求真源”就是「逐字」——\n含全角引号“ ”、标点，。！？、emoji 🎯、tab\tx、反斜杠 \\' 与百分号 %s，尾随空格  "


def test_a2_append_readback_byte_exact():
    body = (
        "VERBATIM = " + repr(_A2_VERBATIM) + "\n"
        + _make_project_body("c", "req-a2") +
        "r = await c.post(f'/api/projects/{pid}/requirements', json={\n"
        "    'verbatim': VERBATIM, 'source': 'user-original',\n"
        "    'r_id': 'R-20261015-01', 'context': 'A2 逐字往返', 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 201, ('append', r.status_code, r.text[:300])\n"
        "appended = r.json()\n"
        "assert appended['verbatim'] == VERBATIM, 'append 响应 verbatim 与请求不一致（A2）'\n"
        "r = await c.get(f'/api/projects/{pid}/requirements', params={'q': '逐字'})\n"
        "assert r.status_code == 200, r.text[:300]\n"
        "items = r.json()['items']\n"
        "assert len(items) == 1, ('FTS 命中数应为 1', len(items))\n"
        "assert items[0]['verbatim'] == VERBATIM, 'GET 读回 verbatim 与请求不一致（A2）'\n"
        "assert items[0]['r_id'] == 'R-20261015-01'\n"
        "assert items[0]['status'] == 'active'\n"
        "assert items[0]['created_at'], 'created_at 应有值'\n"
        "print('A2-LEN', len(VERBATIM))\n"
    )
    proc, db_path = run_http_script(body)
    assert_ok(proc, ctx="A2")
    # 第二条独立路径：直连隔离库比字节（API 与库双重读回）
    with sqlite3.connect(db_path) as con:
        stored = con.execute("SELECT verbatim FROM requirement_entries").fetchone()[0]
    assert stored == _A2_VERBATIM, "库内 verbatim 与请求不一致（A2 存储层）"


# ---------------------------------------------------------------------------
# A3 直连库 UPDATE/DELETE 被触发器拒绝
# ---------------------------------------------------------------------------

def test_a3_triggers_block_update_and_delete():
    body = (
        _make_project_body("c", "req-a3") +
        # 带 r_id 的条目：覆盖 val→NULL / val→val 路径
        "r = await c.post(f'/api/projects/{pid}/requirements', json={\n"
        "    'verbatim': '不可改不可删', 'source': 'user-original',\n"
        "    'r_id': 'R-20261015-09', 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 201, r.text[:300]\n"
        "print('A3-EID', r.json()['id'])\n"
    )
    proc, db_path = run_http_script(body)
    assert_ok(proc, ctx="A3 setup")

    with sqlite3.connect(db_path) as con:
        eid = con.execute("SELECT id FROM requirement_entries").fetchone()[0]
        attempts = [
            (f"UPDATE requirement_entries SET verbatim='改' WHERE id={eid}",
             "UPDATE verbatim"),
            (f"UPDATE requirement_entries SET r_id='R-其他' WHERE id={eid}",
             "UPDATE r_id val→val"),
            (f"UPDATE requirement_entries SET r_id=NULL WHERE id={eid}",
             "UPDATE r_id val→NULL"),
            (f"UPDATE requirement_entries SET source='user-confirmed-brief' WHERE id={eid}",
             "UPDATE source"),
            (f"UPDATE requirement_entries SET project_id='other' WHERE id={eid}",
             "UPDATE project_id"),
            (f"DELETE FROM requirement_entries WHERE id={eid}", "DELETE"),
        ]
        blocked = 0
        for sql, label in attempts:
            try:
                con.execute(sql)
                raise AssertionError(f"A3 失守：{label} 未被触发器拒绝")
            except sqlite3.IntegrityError as exc:
                assert "append-only" in str(exc), (label, str(exc))
                blocked += 1
        assert blocked == len(attempts), blocked
        # status 可变（唯一可变列）且无变化更新放行（不算改写）
        con.execute(f"UPDATE requirement_entries SET status='sunk' WHERE id={eid}")
        con.execute(f"UPDATE requirement_entries SET status='sunk' WHERE id={eid}")  # 同值
    print(f"A3-BLOCKED={blocked}")


# ---------------------------------------------------------------------------
# A4 PATCH status：留痕恰好 +1、by 纪律、superseded 规则
# ---------------------------------------------------------------------------

def test_a4_patch_status_log_and_by_discipline():
    body = (
        _make_project_body("c", "req-a4") +
        "r = await c.post(f'/api/projects/{pid}/requirements', json={\n"
        "    'verbatim': 'A4 条目', 'source': 'user-original', 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 201, r.text[:300]\n"
        "eid = r.json()['id']\n"
        # 缺 by 的 POST 也必须 422（规格 §3 by 必传）
        "r = await c.post(f'/api/projects/{pid}/requirements', json={'verbatim': 'x', 'source': 'user-original'})\n"
        "assert r.status_code == 422, ('POST 缺 by', r.status_code, r.text[:200])\n"
        # PATCH 成功 → 恰好 +1 行
        "r = await c.patch(f'/api/requirements/{eid}/status', json={\n"
        "    'status': 'sunk', 'status_note': 'A4 沉没', 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 200, ('PATCH', r.status_code, r.text[:300])\n"
        "assert r.json()['status'] == 'sunk' and r.json()['status_note'] == 'A4 沉没'\n"
        "import sqlite3 as _sq\n"
        "con = _sq.connect(os.environ['TRIDEA_DB_PATH'])\n"
        "n = con.execute('SELECT COUNT(*) FROM req_status_log WHERE entry_id=?', (eid,)).fetchone()[0]\n"
        "assert n == 1, ('req_status_log 应恰好 +1 行', n)\n"
        "row = con.execute('SELECT old_status, new_status, actor, note FROM req_status_log "
        "WHERE entry_id=?', (eid,)).fetchone()\n"
        "assert row == ('active', 'sunk', 'agent:req-builder-test', 'A4 沉没'), row\n"
        # 同值 → 422；缺 by → 422；非法 by → 422
        "r = await c.patch(f'/api/requirements/{eid}/status', json={'status': 'sunk', 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 422, ('同值', r.status_code)\n"
        "r = await c.patch(f'/api/requirements/{eid}/status', json={'status': 'active'})\n"
        "assert r.status_code == 422, ('缺 by 必须 422', r.status_code)\n"
        "r = await c.patch(f'/api/requirements/{eid}/status', json={'status': 'active', 'by': 'not an actor'})\n"
        "assert r.status_code == 422, ('非法 by', r.status_code)\n"
        "r = await c.patch(f'/api/requirements/{eid}/status', json={'status': 'bogus', 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 422, ('非法 status', r.status_code)\n"
        # superseded：缺 supersedes_id / 指向不存在 / 指向自己 / 跨项目 → 422
        "r = await c.patch(f'/api/requirements/{eid}/status', json={'status': 'superseded', 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 422, ('superseded 缺 supersedes_id', r.status_code)\n"
        "r = await c.patch(f'/api/requirements/{eid}/status', json={'status': 'superseded', 'supersedes_id': 99999, 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 422, ('supersedes_id 不存在', r.status_code)\n"
        "r = await c.patch(f'/api/requirements/{eid}/status', json={'status': 'superseded', 'supersedes_id': eid, 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 422, ('supersedes_id 指向自己', r.status_code)\n"
        # 合法 superseded（e2 取代 eid）
        "r = await c.post(f'/api/projects/{pid}/requirements', json={\n"
        "    'verbatim': 'A4 新条目', 'source': 'ai-suggestion+user-approved', 'by': 'agent:req-builder-test'})\n"
        "eid2 = r.json()['id']\n"
        "r = await c.patch(f'/api/requirements/{eid}/status', json={\n"
        "    'status': 'superseded', 'supersedes_id': eid2, 'status_note': '被 e2 取代',\n"
        "    'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 200, ('合法 superseded', r.status_code, r.text[:300])\n"
        "n2 = con.execute('SELECT COUNT(*) FROM req_status_log WHERE entry_id=?', (eid,)).fetchone()[0]\n"
        "assert n2 == 2, ('第二次变更应再 +1', n2)\n"
        # 404
        "r = await c.patch('/api/requirements/999999/status', json={'status': 'sunk', 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 404, r.status_code\n"
        "print('A4-LOG-ROWS', n2)\n"
    )
    proc, _ = run_http_script(body)
    assert_ok(proc, ctx="A4")


# ---------------------------------------------------------------------------
# A5 FTS 命中 + 游标分页全量遍历
# ---------------------------------------------------------------------------

def test_a5_fts_and_cursor_pagination():
    body = (
        _make_project_body("c", "req-a5") +
        "ids = []\n"
        "for i in range(7):\n"
        "    r = await c.post(f'/api/projects/{pid}/requirements', json={\n"
        "        'verbatim': 'A5 第%d条 needle%d 需求检索内容' % (i, i),\n"
        "        'source': 'user-original', 'by': 'agent:req-builder-test'})\n"
        "    assert r.status_code == 201, r.text[:200]\n"
        "    ids.append(r.json()['id'])\n"
        # FTS 命中（unicode61 分词：空格分隔的 token 精确命中）
        "r = await c.get(f'/api/projects/{pid}/requirements', params={'q': 'needle3'})\n"
        "assert r.status_code == 200, r.text[:300]\n"
        "items = r.json()['items']\n"
        "assert len(items) == 1 and items[0]['id'] == ids[3], ('FTS needle3', items)\n"
        "assert r.json()['fts_mode'] == 'raw'\n"
        "r = await c.get(f'/api/projects/{pid}/requirements', params={'q': '需求检索内容'})\n"
        "assert r.json()['total'] == 7, ('CJK token 命中全部', r.json())\n"
        # FTS 语法错（q 含未闭合引号）→ raw 失败自动降级 phrase（可见，不 422 不静默）
        "r = await c.get(f'/api/projects/{pid}/requirements', params={'q': '\"未闭合'})\n"
        "assert r.status_code == 200, ('降级 phrase 应 200', r.status_code, r.text[:200])\n"
        "assert r.json()['fts_mode'] == 'phrase', r.json()\n"
        "assert r.json()['total'] == 0, ('phrase 剥掉引号后字面未命中', r.json())\n"
        # 游标分页全量遍历：limit=3，无重复无遗漏
        "collected, after = [], None\n"
        "for _ in range(10):\n"
        "    params = {'limit': 3}\n"
        "    if after is not None:\n"
        "        params['after_id'] = after\n"
        "    r = await c.get(f'/api/projects/{pid}/requirements', params=params)\n"
        "    data = r.json()\n"
        "    collected.extend(it['id'] for it in data['items'])\n"
        "    after = data['next_after_id']\n"
        "    if after is None:\n"
        "        break\n"
        "assert collected == sorted(ids), ('分页无重复无遗漏', collected, ids)\n"
        # total 口径 = 满足全部过滤条件（含 after_id）的行数：无游标请求才是全量
        "r = await c.get(f'/api/projects/{pid}/requirements')\n"
        "assert r.json()['total'] == 7, ('全量 total', r.json()['total'])\n"
        # status / since 过滤与非法值
        "r = await c.get(f'/api/projects/{pid}/requirements', params={'status': 'active'})\n"
        "assert r.json()['total'] == 7\n"
        "r = await c.get(f'/api/projects/{pid}/requirements', params={'status': 'bogus'})\n"
        "assert r.status_code == 422, r.status_code\n"
        "r = await c.get(f'/api/projects/{pid}/requirements', params={'since': 'not-a-date'})\n"
        "assert r.status_code == 422, r.status_code\n"
        # 未知 query 参数 → 422（守卫）
        "r = await c.get(f'/api/projects/{pid}/requirements', params={'limitt': 5})\n"
        "assert r.status_code == 422, ('query 守卫', r.status_code)\n"
        "print('A5-CURSOR-OK', len(collected))\n"
    )
    proc, _ = run_http_script(body)
    assert_ok(proc, ctx="A5")


# ---------------------------------------------------------------------------
# A6 view：仅 active / budget 整条装箱 / 游标 / format=md
# ---------------------------------------------------------------------------

def test_a6_view_budget_cursor_and_md():
    body = (
        "import json as _json\n"
        + _make_project_body("c", "req-a6") +
        "made = []\n"
        "for v in ('A6 第一条 需求一', 'A6 第二条 需求二', 'A6 第三条 ' + '长' * 200):\n"
        "    r = await c.post(f'/api/projects/{pid}/requirements', json={\n"
        "        'verbatim': v, 'source': 'user-original', 'by': 'agent:req-builder-test'})\n"
        "    assert r.status_code == 201, r.text[:200]\n"
        "    made.append(r.json())\n"
        "r = await c.post(f'/api/projects/{pid}/requirements', json={\n"
        "    'verbatim': 'A6 第四条 已废弃', 'source': 'user-original', 'by': 'agent:req-builder-test'})\n"
        "e4 = r.json()['id']\n"
        "r = await c.patch(f'/api/requirements/{e4}/status', json={'status': 'sunk', 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 200\n"
        "r = await c.patch(f'/api/requirements/{made[0][\"id\"]}/status', json={\n"
        "    'status': 'superseded', 'supersedes_id': made[1]['id'], 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 200\n"
        "active_ids = {made[1]['id'], made[2]['id']}\n"
        # 全量视图：仅 active，时间倒序
        "r = await c.get(f'/api/projects/{pid}/requirements/view', params={'budget_chars': 5000})\n"
        "assert r.status_code == 200, r.text[:300]\n"
        "full = r.json()\n"
        "assert full['format'] == 'json' and full['total_active'] == 2 and full['next_cursor'] is None\n"
        "got = [it['id'] for it in full['items']]\n"
        "assert set(got) == active_ids, ('视图必须只含 active', got, active_ids)\n"
        "assert got[0] == made[2]['id'], ('时间倒序：最新的在前', got)\n"
        "used_total = full['used_chars']\n"
        # 预算 -1 ⇒ 条目边界截断（每条整条返回，verbatim 不截半截）
        "r = await c.get(f'/api/projects/{pid}/requirements/view', params={'budget_chars': used_total - 1})\n"
        "page1 = r.json()\n"
        "assert len(page1['items']) == 1, ('预算-1 应在条目边界截成两页', len(page1['items']))\n"
        "assert page1['items'][0]['verbatim'] in (made[1]['verbatim'], made[2]['verbatim']), '必须整条返回'\n"
        "assert page1['next_cursor'] == page1['items'][0]['id'], page1\n"
        # 游标续读：第二页补齐，无重复无遗漏
        "r = await c.get(f'/api/projects/{pid}/requirements/view',\n"
        "                params={'budget_chars': 5000, 'cursor': page1['next_cursor']})\n"
        "page2 = r.json()\n"
        "union = [it['id'] for it in page1['items']] + [it['id'] for it in page2['items']]\n"
        "assert sorted(union) == sorted(active_ids), ('两页并集须等于 active 全集', union, active_ids)\n"
        "assert page2['next_cursor'] is None, '到底后游标必须为 null'\n"
        # format=md
        "r = await c.get(f'/api/projects/{pid}/requirements/view', params={'budget_chars': 5000, 'format': 'md'})\n"
        "md = r.json()\n"
        "assert md['format'] == 'md' and made[1]['verbatim'] in md['markdown'] and made[2]['verbatim'] in md['markdown']\n"
        "print('A6-VIEW-OK', used_total)\n"
    )
    proc, _ = run_http_script(body)
    assert_ok(proc, ctx="A6")


# ---------------------------------------------------------------------------
# A7 CLI req add / ls / search / status（真实 uvicorn + 真实 CLI 子进程）
# ---------------------------------------------------------------------------

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def req_board(tmp_path_factory):
    """隔离板面：uvicorn 子进程 + 临时库（test_cli_json_output.py 同款装置）。"""
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    db = tmp_path_factory.mktemp("req-cli") / "board.db"
    env = os.environ.copy()
    env["TRIDEA_DB_PATH"] = str(db)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    server = subprocess.Popen(
        [PYTHON, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=BACKEND_ROOT, env=env, text=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 30
        ready = False
        while time.time() < deadline and not ready:
            try:
                with httpx.Client(trust_env=False, timeout=2) as hc:
                    if hc.get(f"{base_url}/api/health").status_code == 200:
                        ready = True
            except httpx.HTTPError:
                time.sleep(0.3)
        assert ready, "isolated uvicorn failed to start"
        with httpx.Client(trust_env=False, base_url=base_url, timeout=10) as hc:
            r = hc.post("/api/projects", json={"name": "req-cli-board"})
            assert r.status_code == 201, r.text
        yield {"base_url": base_url, "db": db, "pid": r.json()["id"]}
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()


def _run_cli(board, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["TRIDEA_BASE_URL"] = board["base_url"]
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    env["no_proxy"] = "127.0.0.1,localhost"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    return subprocess.run([PYTHON, "-m", "app.cli", *args], cwd=BACKEND_ROOT, env=env,
                          input=stdin, text=True, capture_output=True, check=False)


def test_fix_round_supersede_link_and_note_preservation():
    """修复轮钉子（复核缺陷 ①②，防回归）：

    ① PATCH status=superseded 的取代关系必须可查询：取代者持有 supersedes_id → 被取代
       条目（与 POST supersedes_r_id 同语义）、被取代条目的 log note 带 "superseded by entry:N"、
       取代者已指向其他条目 ⇒ 422；supersedes_id 用在非 superseded 状态 ⇒ 422。
    ② status_note 未传 = 保留原值；显式传 null = 清空（缺省盲写成 NULL 已修）。
    """
    body = (
        _make_project_body("c", "req-fix") +
        # 三条基础条目；e1 带 r_id 供 POST 取代通道对齐验证
        "async def _post(rid, v):\n"
        "    r = await c.post(f'/api/projects/{pid}/requirements', json={\n"
        "        'verbatim': v, 'source': 'user-original', 'r_id': rid,\n"
        "        'by': 'agent:req-builder-test'})\n"
        "    assert r.status_code == 201, r.text[:200]\n"
        "    return r.json()['id']\n"
        "e1 = await _post('R-FIX-1', '修复轮 e1')\n"
        "e2 = await _post('R-FIX-2', '修复轮 e2')\n"
        "e3 = await _post('R-FIX-3', '修复轮 e3')\n"
        # ② 显式 note → 保留 → 显式 null 清空 的三段证明
        "r = await c.patch(f'/api/requirements/{e1}/status', json={\n"
        "    'status': 'sunk', 'status_note': '第一版沉没', 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 200 and r.json()['status_note'] == '第一版沉没'\n"
        "r = await c.patch(f'/api/requirements/{e1}/status', json={'status': 'active', 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 200, r.text[:200]\n"
        "assert r.json()['status_note'] == '第一版沉没', ('未传 note 必须保留原值（缺陷②）', r.json())\n"
        # ① PATCH 取代：取代关系双落库
        "r = await c.patch(f'/api/requirements/{e1}/status', json={\n"
        "    'status': 'superseded', 'supersedes_id': e2, 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 200, ('PATCH superseded', r.status_code, r.text[:300])\n"
        "assert r.json()['status_note'] == '第一版沉没', '取代 PATCH 未传 note ⇒ 仍保留原值'\n"
        "import sqlite3 as _sq\n"
        "con = _sq.connect(os.environ['TRIDEA_DB_PATH'])\n"
        "link = con.execute('SELECT supersedes_id, status FROM requirement_entries WHERE id=?', (e2,)).fetchone()\n"
        "assert link == (e1, 'active'), ('取代者必须持有 supersedes_id → 被取代条目（缺陷①）', link)\n"
        "log_note = con.execute('SELECT note FROM req_status_log WHERE entry_id=? "
        "ORDER BY id DESC LIMIT 1', (e1,)).fetchone()[0]\n"
        "assert log_note == 'superseded by entry:%d' % e2, ('log note 必须带取代者（缺陷①）', log_note)\n"
        # ② 显式 null = 清空（区别于未传）
        "r = await c.patch(f'/api/requirements/{e1}/status', json={\n"
        "    'status': 'active', 'status_note': None, 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 200 and r.json()['status_note'] is None, ('显式 null 应清空（缺陷②）', r.json())\n"
        # 再取代（取代者已指向 e1 ⇒ 幂等放行）
        "r = await c.patch(f'/api/requirements/{e1}/status', json={\n"
        "    'status': 'superseded', 'supersedes_id': e2, 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 200, ('同取代者重复取代应幂等放行', r.text[:300])\n"
        # 取代者已被占用 ⇒ 422；supersedes_id 用在非 superseded ⇒ 422
        "r = await c.patch(f'/api/requirements/{e3}/status', json={\n"
        "    'status': 'superseded', 'supersedes_id': e2, 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 422, ('取代者已指向其他条目必须 422', r.status_code, r.text[:200])\n"
        "r = await c.patch(f'/api/requirements/{e3}/status', json={\n"
        "    'status': 'sunk', 'supersedes_id': e2, 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 422, ('supersedes_id 只在 superseded 接受', r.status_code)\n"
        # POST 通道同语义对齐：取代者持有 supersedes_id、被取代条目 log 带取代者
        "r = await c.post(f'/api/projects/{pid}/requirements', json={\n"
        "    'verbatim': '修复轮 e4 取代 e3', 'source': 'user-original',\n"
        "    'supersedes_r_id': 'R-FIX-3', 'by': 'agent:req-builder-test'})\n"
        "assert r.status_code == 201, r.text[:300]\n"
        "e4 = r.json()['id']\n"
        "link4 = con.execute('SELECT supersedes_id FROM requirement_entries WHERE id=?', (e4,)).fetchone()[0]\n"
        "assert link4 == e3, ('POST 取代链', link4)\n"
        "st3 = con.execute('SELECT status FROM requirement_entries WHERE id=?', (e3,)).fetchone()[0]\n"
        "assert st3 == 'superseded', st3\n"
        "log3 = con.execute('SELECT note FROM req_status_log WHERE entry_id=? "
        "ORDER BY id DESC LIMIT 1', (e3,)).fetchone()[0]\n"
        "assert 'superseded by entry:%d' % e4 in log3, ('POST 通道 log 也带取代者', log3)\n"
        "print('FIX-ROUND-OK')\n"
    )
    proc, _ = run_http_script(body)
    assert_ok(proc, ctx="fix-round")


def test_post_supersede_keeps_old_status_note():
    """卡 533dd6bd 钉子：POST 带 supersedes_r_id 取代旧条时，旧条 status_note =
    「原值 +「；」+ superseded by entry:N」（与 PATCH 侧 b7c378d 的 log note 拼法同构）。

    修前整串赋值成 "superseded by entry:N" ⇒ 旧条既有备注丢失（只剩 req_status_log 历史）。
    三种原值形态：① 有备注 ⇒ 原值在前、后缀追加；② 从未写过（NULL）⇒ 只有后缀；
    ③ 空串 ⇒ 只有后缀（不留前导「；」）。旧条 verbatim 逐字不变；log note 口径不变。
    """
    body = (
        _make_project_body("c", "req-post-supersede-note") +
        "import sqlite3 as _sq\n"
        "con = _sq.connect(os.environ['TRIDEA_DB_PATH'])\n"
        "async def _post(rid, v, sup=None):\n"
        "    payload = {'verbatim': v, 'source': 'user-original', 'r_id': rid,\n"
        "               'by': 'agent:req-builder-test'}\n"
        "    if sup:\n"
        "        payload['supersedes_r_id'] = sup\n"
        "    r = await c.post(f'/api/projects/{pid}/requirements', json=payload)\n"
        "    assert r.status_code == 201, (rid, r.status_code, r.text[:300])\n"
        "    return r.json()['id']\n"
        "async def _patch(eid, status, **extra):\n"
        "    r = await c.patch(f'/api/requirements/{eid}/status', json={\n"
        "        'status': status, 'by': 'agent:req-builder-test', **extra})\n"
        "    assert r.status_code == 200, (status, r.status_code, r.text[:300])\n"
        "    return r.json()\n"
        "def _row(eid):\n"
        "    return con.execute('SELECT status, status_note, verbatim FROM requirement_entries "
        "WHERE id=?', (eid,)).fetchone()\n"
        # ① 旧条带既有备注（sunk 写入 → active 未传 note 保留原值）
        "e1 = await _post('R-PS-1', '旧条① 原话')\n"
        "await _patch(e1, 'sunk', status_note='第一版沉没：待复议')\n"
        "j = await _patch(e1, 'active')\n"
        "assert j['status_note'] == '第一版沉没：待复议', j\n"
        "n1 = await _post('R-PS-1B', '新条取代①', sup='R-PS-1')\n"
        "st, note, verb = _row(e1)\n"
        "assert st == 'superseded', st\n"
        "assert note == '第一版沉没：待复议；superseded by entry:%d' % n1, (\n"
        "    '旧条既有备注必须保留并追加后缀（卡 533dd6bd）', note)\n"
        "assert verb == '旧条① 原话', ('旧条 verbatim 不得改', verb)\n"
        "log1 = con.execute('SELECT note FROM req_status_log WHERE entry_id=? "
        "ORDER BY id DESC LIMIT 1', (e1,)).fetchone()[0]\n"
        "assert log1 == 'superseded by entry:%d（POST supersedes_r_id=R-PS-1）' % n1, (\n"
        "    'POST 取代的 log note 口径不变', log1)\n"
        # ② 旧条从未写过 status_note（NULL）⇒ 只有后缀
        "e2 = await _post('R-PS-2', '旧条② 原话')\n"
        "assert _row(e2)[1] is None, _row(e2)\n"
        "n2 = await _post('R-PS-2B', '新条取代②', sup='R-PS-2')\n"
        "assert _row(e2)[1] == 'superseded by entry:%d' % n2, ('NULL 原值不留前导杂质', _row(e2))\n"
        # ③ 旧条备注为空串 ⇒ 只有后缀
        "e3 = await _post('R-PS-3', '旧条③ 原话')\n"
        "await _patch(e3, 'sunk', status_note='')\n"
        "j = await _patch(e3, 'active')\n"
        "assert j['status_note'] == '', j\n"
        "n3 = await _post('R-PS-3B', '新条取代③', sup='R-PS-3')\n"
        "assert _row(e3)[1] == 'superseded by entry:%d' % n3, ('空串原值不留前导「；」', _row(e3))\n"
        "assert [_row(e)[2] for e in (e2, e3)] == ['旧条② 原话', '旧条③ 原话'], 'verbatim 不得改'\n"
        "print('POST-SUPERSEDE-NOTE-OK')\n"
    )
    proc, _ = run_http_script(body)
    assert_ok(proc, ctx="533dd6bd POST supersede note")


def test_a7_cli_roundtrip(req_board):
    board = req_board
    pid = board["pid"]
    # add（--verbatim 通道）
    p = _run_cli(board, "req", "add", "-p", pid, "--verbatim", "CLI 写入的原话 A7-alpha",
                 "--source", "user-original", "--r-id", "R-20261015-71", "--by", "agent:req-cli-test",
                 "--json")
    assert_cli_ok(p, json_stdout=True, keys_subset={"id", "verbatim", "status"}, ctx="req add --json")
    assert json.loads(p.stdout)["verbatim"] == "CLI 写入的原话 A7-alpha"
    eid = json.loads(p.stdout)["id"]
    # add（stdin 通道）
    p = _run_cli(board, "req", "add", "-p", pid, "--source", "user-original",
                 "--by", "agent:req-cli-test", "--json", stdin="CLI stdin 通道的原话 A7-beta\n第二行")
    assert_cli_ok(p, json_stdout=True, ctx="req add stdin")
    assert json.loads(p.stdout)["verbatim"] == "CLI stdin 通道的原话 A7-beta\n第二行"
    eid2 = json.loads(p.stdout)["id"]
    # ls（view）
    p = _run_cli(board, "req", "ls", "-p", pid, "--json")
    assert_cli_ok(p, json_stdout=True, keys_subset={"items", "budget_chars", "next_cursor"}, ctx="req ls --json")
    assert {eid, eid2} <= {it["id"] for it in json.loads(p.stdout)["items"]}
    # ls（非 active 走查询）
    p = _run_cli(board, "req", "ls", "-p", pid, "--status", "all", "--json")
    assert_cli_ok(p, json_stdout=True, keys_subset={"items", "total"}, ctx="req ls --status all --json")
    # search
    p = _run_cli(board, "req", "search", "-p", pid, "A7-alpha", "--json")
    assert_cli_ok(p, json_stdout=True, ctx="req search --json")
    items = json.loads(p.stdout)["items"]
    assert len(items) == 1 and items[0]["id"] == eid, items
    # status（sunk）
    p = _run_cli(board, "req", "status", str(eid), "sunk", "--note", "A7 CLI 沉没",
                 "--by", "agent:req-cli-test", "--json")
    assert_cli_ok(p, json_stdout=True, keys_subset={"id", "status"}, ctx="req status --json")
    assert json.loads(p.stdout)["status"] == "sunk"
    # status=superseded 缺 --supersedes-id ⇒ 本地 exit 2（用法错不发请求）
    p = _run_cli(board, "req", "status", str(eid2), "superseded", "--by", "agent:req-cli-test")
    assert p.returncode == 2, (p.returncode, p.stdout, p.stderr)
    # 留痕核对：CLI status 变更恰落一行 req_status_log
    with sqlite3.connect(board["db"]) as con:
        n = con.execute("SELECT COUNT(*) FROM req_status_log WHERE entry_id=?", (eid,)).fetchone()[0]
    assert n == 1, ("CLI status 应落一行 req_status_log", n)
    print(f"A7-CLI-OK entry={eid}")


# ---------------------------------------------------------------------------
# policy v21：states.requirements 段
# ---------------------------------------------------------------------------

def test_policy_v21_has_requirements_section():
    from app.policy import build_policy

    policy = build_policy()
    assert policy["version"] == "23", policy["version"]
    req = policy["states"]["requirements"]
    assert req["statuses"] == ["active", "superseded", "sunk"]
    assert req["sources"] == ["user-original", "ai-suggestion+user-approved", "user-confirmed-brief"]
    rules_blob = json.dumps(req["rules"], ensure_ascii=False)
    assert "append-only" in rules_blob
    assert "req_status_log" in rules_blob
    assert set(req["cli"]) == {"add", "ls", "search", "status"}
