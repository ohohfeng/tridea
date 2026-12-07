"""R2 · 文件巡检队列可信度 + 前端错误态/文案/浮层（红→绿 + 变异对照）。

冻结口径：docs/plans/2026-11-05_r2-test-criteria.md / lead 11:18 消息。
只写临时 DB 与临时目录；不碰 8010、生产库、frontend/dist。真实 POST 写端点
仅出现在隔离 ASGI 客户端的夹具中，用于验证 /decide 终态关系，不对现役服务发请求。

seams：
1. GET /api/files/queue 的外部 JSON 契约（counts / buckets / excluded / sample_size）。
2. backend/app/api/files.py 的状态常量（/decide 终态与决策队列可见集合的关系）。
3. frontend/src/pages/FilesPage.tsx 的源码接线：queue 四态、错误/重试、三处共用文案常量、
   ::after right:0;left:auto、422 注入需要的 DOM 属性。浏览器 DOM/像素复跑由独立 Reviewer 完成。

注：R2-B1/E1 的 Playwright route/8 帧像素断言不在这个 pytest 文件里跑（无浏览器/不允许覆盖 dist），
这里只做可失败的源码接线断言；独立复核必须以现役 URL 补跑并标三态。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
API_FILE = BACKEND_ROOT / "app" / "api" / "files.py"
FRONTEND_FILE = REPO_ROOT / "frontend" / "src" / "pages" / "FilesPage.tsx"
PYTHON = sys.executable

QUEUE_TEXT = "索引只读；已批准动作由本进程执行器按六闸执行"
OLD_TEXTS = ("宿主侧", "容器对 X:/Workspace", "P1 只读，不动磁盘", "P2 只写决策", "不动磁盘")

PRELUDE = r'''
import asyncio, os, pathlib, sys, time, uuid, json
from datetime import datetime, timedelta
sys.path.insert(0, r'@@BACKEND@@')
import app.models  # noqa: F401
from app.database import init_db, async_session
from app.models.file_scan import FileEntry, FileLocation
from app.api import files as files_api
from sqlalchemy import select, func
import httpx

BASE = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])
SENTINEL = "__SUBPROC_OK__"
NOW = time.time()
OLD = NOW - 30 * 86400
FRESH = NOW - 1 * 86400


def make_client():
    from app.main import app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def seed(session, *, rel, status="indexed", mtime=OLD, content="r2-alpha", ext=".txt"):
    entry = FileEntry(
        sha256=uuid.uuid4().hex, size=len(content or ""), ext=ext, category="文档",
        content_text=content, content_bytes=len(content or ""), truncated=False,
        is_text=content is not None,
    )
    session.add(entry)
    await session.flush()
    loc = FileLocation(
        file_entry_id=entry.id, host_path=str(BASE / rel), rel_path=rel,
        size=entry.size, mtime=mtime, first_seen=datetime.utcnow() - timedelta(days=1),
        last_seen=datetime.utcnow(), status=status, origin_kind="user_file",
        matched_rule_id="rule-fixture",
    )
    session.add(loc)
    await session.flush()
    return loc, entry


async def seed_matrix(session):
    """每桶 2 条可见行 + 4 个终态各 1 条；awaiting 是 FRESH，老 SQL 必漏。"""
    for i in range(2):
        await seed(session, rel=f"old-{i}.txt", mtime=OLD, content=f"old-alpha-{i}")
    for i in range(2):
        await seed(session, rel=f"fresh-{i}.txt", mtime=FRESH, content=f"fresh-alpha-{i}")
    for i in range(2):
        await seed(session, rel=f"binary-{i}.txt", mtime=OLD, content=None, ext=".bin")
    for state in ("approved", "executed", "missing", "disposed"):
        await seed(session, rel=f"terminal-{state}.txt", status=state, mtime=OLD,
                   content=f"terminal-{state}")
    await session.commit()


async def queue_json(limit=1):
    async with make_client() as c:
        r = await c.get("/api/files/queue", params={"limit": limit})
        assert r.status_code == 200, r.text[:300]
        return r.json()
'''.replace("@@BACKEND@@", str(BACKEND_ROOT))


def run_script(body: str, *, shadow: Path | None = None) -> subprocess.CompletedProcess[str]:
    prelude = PRELUDE
    root_prefix = ""
    if shadow is not None:
        prelude = prelude.replace("sys.path.insert(0, r'", "sys.path.insert(1, r'", 1)
        root_prefix = "sys.path.insert(0, r'" + str(shadow) + "')\n"
    script = (
        "import asyncio, os, sys\n" + root_prefix + prelude
        + "\nasync def main():\n"
        + "    await init_db()\n"
        + textwrap.indent(bodyscript(body, strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    script = finalize(script)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-r2-queue-"))
    base = tmp / "scanroot"
    base.mkdir()
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "r2.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(base)
    env["PYTHONPATH"] = str(shadow or BACKEND_ROOT) + os.pathsep + str(BACKEND_ROOT)
    env["PATH"] = env.get("PATH") or r"C:\Windows\System32;C:\Windows"
    env["USERPROFILE"] = env.get("USERPROFILE") or ('C:' + '\\Users\\example')
    env["LOCALAPPDATA"] = env.get("LOCALAPPDATA") or ('C:' + '\\Users\\example\\AppData\\Local')
    env.pop("TRIDEA_TOKEN", None)
    try:
        return subprocess.run(
            [PYTHON, "-c", script], capture_output=True, text=True, env=env,
            cwd=str(BACKEND_ROOT), timeout=300,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_01_bucket_samples_and_full_counts():
    """R2-A1/A2：limit=1 时三桶各有 1 条；counts 仍为 2/2/2（全量）。"""
    body = r'''
async with async_session() as s:
    await seed_matrix(s)
q = await queue_json(limit=1)
print("R2_A", q["counts"], {k: len(v) for k, v in q["buckets"].items()}, q.get("sample_size"))
assert q["counts"] == {"agent_actionable": 2, "awaiting_human": 2, "needs_human": 2}, q
for key in ("agent_actionable", "awaiting_human", "needs_human"):
    assert len(q["buckets"][key]) == 1, (key, q["buckets"][key])
assert q["buckets"]["awaiting_human"][0]["rel_path"].startswith("fresh-"), q["buckets"]["awaiting_human"]
assert q["sample_size"] == 3, q
assert q.get("sample_size_by_bucket") == {
    "agent_actionable": 1, "awaiting_human": 1, "needs_human": 1}, q
assert q["sample_policy"] == "oldest_per_bucket", q
assert q["sample_limit_per_bucket"] == 1, q
assert all(q["sample_meta"][k] == {
    "returned": 1, "total": 2, "truncated": True, "covered": True} for k in q["counts"]), q
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="R2-A per-bucket samples")


def test_02_terminal_states_excluded_and_accounting_closed():
    """R2-C1/C2：approved/executed/missing/disposed 不进三桶；口径闭合。"""
    body = r'''
async with async_session() as s:
    await seed_matrix(s)
q = await queue_json(limit=10)
rows = [x for bucket in q["buckets"].values() for x in bucket]
print("R2_C", q["counts"], q.get("excluded_terminal_count"), q.get("total_locations"), len(rows))
assert all(not x["rel_path"].startswith("terminal-") for x in rows), rows
assert q["excluded_terminal_count"] == 4, q  # 全表四态：approved/executed/missing/disposed
assert q["excluded_terminal_count_all"] == 4, q  # 审计别名，与上式同值
assert q["non_disposed_terminal_count"] == 3, q
assert q["counts"] == {"agent_actionable": 2, "awaiting_human": 2, "needs_human": 2}, q
assert q["total_locations"] == 6, q
assert q["scanned_locations"] == 10, q
assert q["non_disposed_locations"] == 9, q
assert sum(q["counts"].values()) + q["non_disposed_terminal_count"] == q["non_disposed_locations"], q
for x in rows:
    assert x["status"] not in files_api.QUEUE_EXCLUDED_STATUSES, (x["status"], files_api.QUEUE_EXCLUDED_STATUSES)
assert q["sample_policy"] == "oldest_per_bucket" and q["sample_limit_per_bucket"] == 10, q
for k in q["counts"]:
    assert q["sample_meta"][k]["total"] == q["counts"][k], (k, q)
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="R2-C terminal exclusion + accounting")


def test_03_terminal_constant_relation_to_decide():
    """考古提醒：approved 不在 /decide 409 集合，但队列必须排除它。"""
    body = r'''
excluded = set(files_api.QUEUE_EXCLUDED_STATUSES)
decide_terminal = set(files_api.DECISION_TERMINAL_STATUSES)
print("R2_STATES", sorted(excluded), sorted(decide_terminal))
assert excluded == {"approved", "executed", "missing", "disposed"}
assert decide_terminal == {"executed", "disposed", "missing"}
assert "approved" not in decide_terminal, "/decide 409 集合保持兼容；approved 是队列专属终态"
async with make_client() as c:
    async with async_session() as s:
        loc, _ = await seed(s, rel="gate.txt", mtime=OLD)
        await s.commit()
    r = await c.post(f"/api/files/{loc.id}/decide",
                     json={"action": "archive", "by": "agent:test", "reason": "r2 gate"})
    assert r.status_code == 200, r.text[:300]
    assert r.json()["status"] == "approved", r.json()
q = await queue_json(limit=10)
assert all(x["id"] != loc.id for x in [x for b in q["buckets"].values() for x in b]), q
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="R2-C constant relation + approved exclusion")


def test_04_source_contracts_frontend_and_backend():
    """R2-B2/D1/E1 源码接线：四态/重试/共用常量/fixed 边界浮层；独立 DOM 复核另做。"""
    src = FRONTEND_FILE.read_text(encoding="utf-8")
    api = API_FILE.read_text(encoding="utf-8")
    for needle in (
        "type QueueFetchState = 'loading' | 'ready' | 'error'",
        "type QueueViewState = 'has_data' | 'known_empty' | 'unavailable' | 'not_covered'",
        "type QueueCoverage", "deriveQueueView", "retryQueue", "retryTree", "retryRuns",
        "data-queue-state", "queueState.error", "重试队列",
        "data-tree-error", "data-runs-error", "READ_ONLY_BOUNDARY",
        "position:fixed", "placeAgeTip", "--age-tip-x",
    ):
        assert needle in src, f"FilesPage.tsx missing {needle!r}"
    assert "left:0;top:20px" not in src and "left:0; top:20px" not in src, \
        "old right-clipped ::after positioning survived"
    for forbidden in OLD_TEXTS:
        assert forbidden not in src, f"obsolete execution phrase survived: {forbidden}"
    assert src.count(QUEUE_TEXT) == 1, "constant must be defined once, not duplicated at three call sites"
    assert src.count("READ_ONLY_BOUNDARY") >= 5, "definition + subtitle + button + footer + empty state"
    assert "data-queue-error" in src, "422 injection needs a fail-loud DOM hook"
    assert "loadRuns" in src and "loadTree" in src and "data-runs-error" in src
    assert ".slice(0, 40)" not in src and ".slice(0,40)" not in src, "implicit second sample truncation survived"
    for needle in ("QUEUE_EXCLUDED_STATUSES", "DECISION_TERMINAL_STATUSES", "_queue_scope",
                   "_bucket_where", "excluded_terminal_count", "sample_meta",
                   "sample_policy", "scanned_locations"):
        assert needle in api, f"files.py missing {needle!r}"
    print("R2_SOURCE_OK", len(src), len(api))
    print("__SUBPROC_OK__")


def test_05_422_route_contract_is_browser_local():
    """R2-B1 接线：注入点只拦 GET /queue?limit=200，断言不向现役服务发写请求。"""
    src = FRONTEND_FILE.read_text(encoding="utf-8")
    assert "await jget('/api/files/queue', { limit: 200 })" in src
    assert "errMsg(e)" in src and "queueState.error" in src, "queue failure must expose errMsg(e)"
    assert "retryQueue" in src and "retryTree" in src and "retryRuns" in src
    assert "data-queue-state={viewState}" in src
    assert "data-queue-error" in src and "重试队列" in src
    assert "NO_REAL_POST" not in src, "test-only marker must not leak into product"
    print("R2_422_WIRING_OK")
    print("__SUBPROC_OK__")


def _mutation(old: str, new: str, *, label: str, body: str, expect: str) -> None:
    """把 files.py 的影子树改坏；对应断言必须红。活树零写入。"""
    shadow_root = Path(tempfile.mkdtemp(prefix="tridea-r2-mut-"))
    shadow = shadow_root / "shadow"
    shadow.mkdir()
    shutil.copytree(BACKEND_ROOT / "app", shadow / "app",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    api_shadow = shadow / "app" / "api" / "files.py"
    src = api_shadow.read_text(encoding="utf-8")
    count = src.count(old)
    if count != 1:
        shutil.rmtree(shadow_root, ignore_errors=True)
        raise AssertionError(f"{label}: expected exactly 1 occurrence, got {count}")
    mutated = src.replace(old, new)
    compile(mutated, f"<mutation:{label}>", "exec")
    api_shadow.write_text(mutated, encoding="utf-8")
    try:
        proc = run_script(body, shadow=shadow)
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode == 0:
            raise AssertionError(f"{label}: mutation stayed GREEN (fake assertion)\n{out[-1800:]}")
        if expect not in out:
            raise AssertionError(f"{label}: expected marker {expect!r} not found\n{out[-1800:]}")
        print(f"MUTATION_RED[{label}] rc={proc.returncode} marker={expect!r}")
    finally:
        shutil.rmtree(shadow_root, ignore_errors=True)


_MUT_BODY_A = r'''
async with async_session() as s:
    await seed_matrix(s)
q = await queue_json(limit=1)
print("MUT_A", q["counts"], {k: len(v) for k, v in q["buckets"].items()})
assert q["counts"] == {"agent_actionable": 2, "awaiting_human": 2, "needs_human": 2}, q
assert len(q["buckets"]["awaiting_human"]) == 1, q["buckets"]["awaiting_human"]
print(SENTINEL)
'''

_MUT_BODY_C = r'''
async with async_session() as s:
    await seed_matrix(s)
q = await queue_json(limit=10)
rows = [x for b in q["buckets"].values() for x in b]
print("MUT_C", q.get("excluded_terminal_count"), len(rows))
assert q["counts"] == {"agent_actionable": 2, "awaiting_human": 2, "needs_human": 2}, q
assert all(not x["rel_path"].startswith("terminal-") for x in rows), rows
assert q["excluded_terminal_count"] == 4, q
print(SENTINEL)
'''


def test_06_mutation_global_oldest_sample_must_fail():
    """变异 1：每桶查询改成全表最老 1 行后 Python 分桶 ⇒ awaiting 桶必红。"""
    _mutation(
        '    for bucket in QUEUE_BUCKETS:\n'
        '        rows = (await db.execute(\n'
        '            select(FileLocation, FileEntry)\n'
        '            .join(FileEntry, FileEntry.id == FileLocation.file_entry_id)\n'
        '            .where(_queue_scope())\n'
        '            .where(predicates[bucket])\n'
        '            .order_by(FileLocation.mtime.asc()).limit(limit)\n'
        '        )).all()\n'
        '        buckets[bucket] = [_as_item(loc, entry, now=now_dt) for loc, entry in rows]',
        '    # mutation: restore the old global oldest-N query, then split in Python\n'
        '    global_rows = (await db.execute(\n'
        '        select(FileLocation, FileEntry)\n'
        '        .join(FileEntry, FileEntry.id == FileLocation.file_entry_id)\n'
        '        .where(FileLocation.status.notin_(QUEUE_EXCLUDED_STATUSES))\n'
        '        .order_by(FileLocation.mtime.asc()).limit(limit)\n'
        '    )).all()\n'
        '    for bucket in QUEUE_BUCKETS:\n'
        '        rows = [row for row in global_rows if (\n'
        '            (bucket == "needs_human" and row[1].content_text is None) or\n'
        '            (bucket == "agent_actionable" and row[1].content_text is not None and row[0].mtime < cutoff) or\n'
        '            (bucket == "awaiting_human" and row[1].content_text is not None and row[0].mtime >= cutoff))]\n'
        '        buckets[bucket] = [_as_item(loc, entry, now=now_dt) for loc, entry in rows]',
        label="global_oldest_sample", body=_MUT_BODY_A,
        expect='assert len(q["buckets"]["awaiting_human"]) == 1',
    )

def test_07_mutation_terminal_filter_off_must_fail():
    """变异 2：队列恢复只排 disposed ⇒ approved/executed/missing 泄漏，断言必红。"""
    _mutation(
        'QUEUE_EXCLUDED_STATUSES = ("approved", "executed", "missing", "disposed")',
        'QUEUE_EXCLUDED_STATUSES = ("disposed",)  # mutation: terminal filter off',
        label="terminal_filter_off", body=_MUT_BODY_C,
        expect='assert q["counts"] == {"agent_actionable": 2, "awaiting_human": 2, "needs_human": 2}',
    )


def test_08_mutation_excluded_zero_must_fail():
    """变异 3：excluded 恒 0 ⇒ 口径闭合 / 数值断言必红。"""
    _mutation(
        '    excluded_terminal_count = excluded_terminal_count_all',
        '    excluded_terminal_count = 0  # mutation',
        label="excluded_zero", body=_MUT_BODY_C,
        expect='assert q["excluded_terminal_count"] == 4',
    )
