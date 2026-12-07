"""卡 13733fc7 ②：`scripts/backfill_insight_chain_settlement.py` 扫描范围从 done 扩到 dropped。

背景：drop 结算点修前不回溯 insight 来源链 ⇒ 存量里可能有「dropped × insight 源 × 单路径链」
的纸条永久卡未消耗；补结算脚本只扫 `status=done` 兜不住这批。修后脚本扫 done + dropped，
dropped 候选的 consumed_reason 写 `task:<id> dropped（13733fc7 补结算：insight:<id> 链）`。

本文件**只跑 dry-run**（任务边界：脚本验证只在隔离合成库上做 dry-run，绝不 --apply）：
- 合成库由 ASGI 子进程走真实 API 建链，再把两张纸条的 consumed 列清回 NULL，
  模拟「修前遗留」的存量残留（done 链一张、dropped 链一张）；
- 判据：dry-run 报数 scanned / would_settle 与逐卡行正确（dropped 候选被报出、
  仍有 open 路径的 dropped 卡报跳过、open 卡不扫描、无纸条引用的卡报跳过）；
- 零写入：dry-run 前后库文件 sha256 逐字节相同、notes 已消费计数与 activity_log 行数不变。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
SCRIPT = BACKEND_ROOT / "scripts" / "backfill_insight_chain_settlement.py"

_BUILD_TEMPLATE = (
    "import asyncio, json, os, sys\n"
    "sys.path.insert(0, r'@@BACKEND@@')\n"
    "import app.models\n"
    "from app.database import init_db, engine\n"
    "import httpx\n"
    "async def main():\n"
    "    await init_db()\n"
    "    from app.main import app\n"
    "    transport = httpx.ASGITransport(app=app)\n"
    "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
    "@@BODY@@"
    "\n    await engine.dispose()\n"
    "\nasyncio.run(main())\n"
)

BUILD_BODY = r"""
import sqlite3 as _sq

BY = 'agent:13733fc7-backfill-test'

async def make_note(title):
    r = await c.post('/api/notes', json={'content': title, 'author': 't'})
    assert r.status_code == 201, r.text[:200]
    return r.json()['id']

async def make_insight(evidence, title):
    r = await c.post('/api/insights', json={
        'title': title, 'writer': BY, 'model': 'test-model', 'confidence': 0.9,
        'evidence': evidence, 'rationale': '合成库链路', 'kind': 'optimize'})
    assert r.status_code == 201, (r.status_code, r.text[:300])
    return r.json()['id']

async def adopt_to_task(insight_id):
    r = await c.post(f'/api/insights/{insight_id}/adopt', json={'by': BY})
    assert r.status_code in (200, 201), ('adopt', r.status_code, r.text[:300])
    r = await c.post(f'/api/insights/{insight_id}/to_task', json={'by': BY})
    assert r.status_code in (200, 201), ('to_task', r.status_code, r.text[:300])
    return r.json()['id']

async def dismiss(insight_id):
    r = await c.post(f'/api/insights/{insight_id}/dismiss', json={'by': BY})
    assert r.status_code == 200, r.text[:300]

async def drop(task_id):
    r = await c.patch(f'/api/tasks/{task_id}', json={'status': 'dropped', 'by': BY})
    assert r.status_code == 200, ('drop', r.status_code, r.text[:300])

async def done(task_id):
    r = await c.post(f'/api/tasks/{task_id}/done', json={'note': '收尾', 'by': BY})
    assert r.status_code == 200, ('done', r.status_code, r.text[:300])

# A：dropped × insight 源 × 单路径链（本卡要兜住的存量形态）
nA = await make_note('A dropped 链纸条')
tA = await adopt_to_task(await make_insight([nA], 'A-I1 采纳'))
await dismiss(await make_insight([nA], 'A-I2 dismiss'))
await drop(tA)
# B：done × insight 源（既有 done 腿，回归对照）
nB = await make_note('B done 链纸条')
tB = await adopt_to_task(await make_insight([nB], 'B-I1 采纳'))
await dismiss(await make_insight([nB], 'B-I2 dismiss'))
await done(tB)
# C：dropped，但纸条还有 open 建议 ⇒ 不可置位（报跳过）
nC = await make_note('C 仍有 open 路径的纸条')
tC = await adopt_to_task(await make_insight([nC], 'C-I1 采纳'))
await make_insight([nC], 'C-I2 保持 new')
await drop(tC)
# D：insight 源但任务仍 open ⇒ 不在扫描范围
nD = await make_note('D open 任务纸条')
tD = await adopt_to_task(await make_insight([nD], 'D-I1 采纳'))
# E：dropped insight 源，建议 evidence 里没有纸条 ⇒ 报「无纸条引用，跳过」
tE = await adopt_to_task(await make_insight(['task:not-a-note'], 'E-I1 采纳（无纸条）'))
await drop(tE)

# 模拟修前遗留：A/B 两张纸条的消费置位清回 NULL（修前 drop 不回溯 ⇒ A 本来就会是 NULL）
con = _sq.connect(os.environ['TRIDEA_DB_PATH'])
con.execute('UPDATE notes SET consumed_at=NULL, consumed_reason=NULL WHERE id IN (?, ?)', (nA, nB))
con.commit()
con.close()
print('IDS=' + json.dumps({'nA': nA, 'nB': nB, 'nC': nC, 'nD': nD,
                           'tA': tA, 'tB': tB, 'tC': tC, 'tD': tD, 'tE': tE}))
"""


def _env(db_path: Path) -> dict:
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(db_path)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    return env


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _counts(db_path: Path) -> dict:
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        return {
            "notes_consumed": con.execute(
                "SELECT COUNT(*) FROM notes WHERE consumed_at IS NOT NULL").fetchone()[0],
            "activity_log": con.execute("SELECT COUNT(*) FROM activity_log").fetchone()[0],
            "backfill_activity": con.execute(
                "SELECT COUNT(*) FROM activity_log WHERE action='note_consumption_backfill'").fetchone()[0],
        }
    finally:
        con.close()


def test_backfill_dry_run_reports_dropped_candidates_and_writes_nothing():
    db_path = Path(tempfile.mkdtemp(prefix="tridea-13733fc7-backfill-")) / "synthetic.db"
    script = (_BUILD_TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT))
              .replace("@@BODY@@", textwrap.indent(bodyscript(BUILD_BODY), "        ")))
    build = subprocess.run([PYTHON, "-c", finalize(script)], capture_output=True, text=True,
                           env=_env(db_path), cwd=str(BACKEND_ROOT), timeout=180)
    assert_ok(build, ctx="13733fc7 合成库建链")
    ids = json.loads(next(line[4:] for line in build.stdout.splitlines() if line.startswith("IDS=")))

    before_sha = _sha256(db_path)
    before = _counts(db_path)
    assert before["notes_consumed"] == 0, ("A/B 已清回 NULL、C/D 本就未置位", before)

    proc = subprocess.run([PYTHON, str(SCRIPT)], capture_output=True, text=True,
                          env=_env(db_path), cwd=str(BACKEND_ROOT), timeout=180)
    out = proc.stdout
    assert proc.returncode == 0, (proc.returncode, out, proc.stderr[-2000:])

    # 报数：A/B/C/E 四张终态 insight 源卡被扫描（D 仍 open 不扫）；可置位 = A、B 两张纸条
    m = re.search(r"^\[DRY-RUN\] scanned=(\d+) would_settle/settled=(\d+)", out, re.M)
    assert m, out
    assert (int(m.group(1)), int(m.group(2))) == (4, 2), ("dropped 候选必须进扫描与报数", out)
    assert "by_status=done:1,dropped:3" in out, out

    def line_of(task_id: str) -> str:
        hits = [ln for ln in out.splitlines() if ln.startswith(f"task {task_id[:8]}")]
        assert len(hits) == 1, (task_id, out)
        return hits[0]

    assert "[dropped]" in line_of(ids["tA"]) and "本次置位 1" in line_of(ids["tA"]), out
    assert "[done]" in line_of(ids["tB"]) and "本次置位 1" in line_of(ids["tB"]), out
    assert "本次置位 0" in line_of(ids["tC"]) and "仍有 open 路径" in line_of(ids["tC"]), out
    assert "无纸条引用，跳过" in line_of(ids["tE"]), out
    assert not any(ln.startswith(f"task {ids['tD'][:8]}") for ln in out.splitlines()), \
        ("open 任务不在扫描范围", out)
    assert "dry-run 未写库" in out, out

    # 零写入：库文件逐字节不变 + 计数不变 + 候选纸条仍未置位
    assert _sha256(db_path) == before_sha, "dry-run 改了库文件字节"
    assert _counts(db_path) == before, (before, _counts(db_path))
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT id, consumed_at FROM notes WHERE id IN (?, ?)",
                           (ids["nA"], ids["nB"])).fetchall()
    finally:
        con.close()
    assert len(rows) == 2 and all(r[1] is None for r in rows), ("dry-run 不得置位候选纸条", rows)
