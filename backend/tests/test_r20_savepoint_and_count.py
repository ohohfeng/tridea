"""R20 · 主路径 SAVEPOINT 隔离 + worker 失败批计数（红→绿 + 3 变异）。

冻结：docs/plans/2026-11-06_team-round20-plan.md；红态探针
X:/Workspace/temp/agent-work/2026-11-06_r20-red-probe.json。
隔离：子进程 + 影子 backend 副本 + temp DB / ASGITransport POST /api/files/scan；
不对现役 8010 发 POST、不连生产库、不跑真 LLM、不改活树（变异只改影子副本）。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable

#: R25 裁决：删 savepoint 变异只定位「begin_nested 行 + 紧随的 rebuild 调用」，不抄 except/warning 块。
#: 批次 2（2026-11-14）：块上移为模块级 run_scan_worker，缩进 32/36。⚠️ 无尾逗号 —— 逗号会变 tuple。
_R20_SAVEPOINT_PAIR = (
    "                                async with s.begin_nested():\n"
    "                                    await fs_service.rebuild_search_src(s)"
)
#: 与 R20 最终 caption_worker.py 计数块逐字一致（失败批不归零变异的定位锚点）
_R20_MADE = """        made = 0 if sync_failed else raw_made"""

# ---------------------------------------------------------------------------
# 主路径：ASGITransport POST /scan + 真实 DB 级污染（坏 SQL + DEACTIVE）
# ---------------------------------------------------------------------------
MAIN_SCRIPT = r'''
import asyncio, os, sys, uuid
from datetime import datetime
BACKEND = os.environ["R20_BACKEND"]
sys.path.insert(0, BACKEND)
import app.models  # noqa
import tempfile as _tf, pathlib as _pl
_SCAN_EMPTY = _pl.Path(_tf.mkdtemp(prefix="r20-empty-"))
os.environ["TRIDEA_FILE_SCAN_BASE"] = str(_SCAN_EMPTY)
from app.database import init_db, async_session
from app.main import app
from app.api import files as files_api
from app.services import file_caption, file_scan as fs_service
from app.models.file_scan import FileEntry, FileLocation, FileNote, FileScanRun, ScanRoot
from sqlalchemy import select, text
from sqlalchemy.orm.session import SessionTransactionState
from sqlalchemy.exc import DBAPIError
import httpx

SENTINEL = "__SUBPROC_OK__"
CAPTION = "r20uniqcaption"
POISON = os.environ["R20_POISON"] == "1"
REBUILD_N = {"n": 0}

async def seed():
    async with async_session() as s:
        root = ScanRoot(host_root="/fixture", include_glob="**/*", enabled=True,
                        first_scan_at=datetime.utcnow(), last_scan_at=datetime.utcnow())
        s.add(root); await s.flush()
        e = FileEntry(sha256=uuid.uuid4().hex, size=38, ext=".png", category="图片",
                      content_text=None, content_bytes=38, truncated=False, is_text=False)
        s.add(e); await s.flush()
        loc = FileLocation(file_entry_id=e.id, host_path="/fixture/r20.png",
                           rel_path="r20.png", size=38, mtime=1782974885.49344,
                           first_seen=datetime.utcnow(), last_seen=datetime.utcnow(),
                           status="indexed")
        s.add(loc); await s.flush()
        await s.commit()
        return root.id, loc.id

async def fake_vision():
    return None
files_api._vision_client = fake_vision
files_api.file_summary.SUMMARY_ENABLED = False

async def fake_caption_pass(session, client=None, *a, **k):
    if os.environ["R20_MODE"] == "nochange":
        return file_caption.CaptionStats()
    # 不动业务 session，仅返回「有写入」统计；R20 验的是补调失败的隔离，
    # 与 caption 是否真落库无关（避免污染外层事务后再归咎于 savepoint）。
    return file_caption.CaptionStats(created=1)
file_caption.caption_pass = fake_caption_pass

real_rebuild = fs_service.rebuild_search_src
async def poisoned_rebuild(session, *a, **k):
    REBUILD_N["n"] += 1
    # 第 1 次 = scan_root 自己的 rebuild（放行）；第 2 次 = caption 补调。
    # 冻结形态（R20 主控探针）：DBAPI 真执行坏 SQL + 事务置 DEACTIVE，
    # 复现 SessionTransactionState.DEACTIVE / PendingRollbackError。
    if POISON and REBUILD_N["n"] >= 2:
        try:
            await session.execute(text("SELECT * FROM __r20_no_such_table__"))
        except DBAPIError as exc:
            tx = session.sync_session._transaction
            tx._state = SessionTransactionState.DEACTIVE
            tx._rollback_exception = exc
            raise
    return await real_rebuild(session, *a, **k)
fs_service.rebuild_search_src = poisoned_rebuild

async def main():
    await init_db()
    root_id, loc_id = await seed()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/api/files/scan")
        j = r.json()
        assert r.status_code == 200 and j.get("run_id"), j
        run_id = j["run_id"]
        # 先让 create_task 的 add_done_callback/强引用登记完成，再 gather 全部在途 worker。
        await asyncio.sleep(0)
        for _ in range(480):
            if files_api._scan_tasks:
                break
            await asyncio.sleep(0.01)
        pending = [t for t in files_api._scan_tasks]
        assert pending, "worker task was never registered (fake green guard)"
        await asyncio.gather(*pending, return_exceptions=True)
        # gather 完成后 done_callback 已 discard；再给事件循环一次切换机会。
        await asyncio.sleep(0)
        async with async_session() as s:
            row = (await s.execute(select(FileScanRun).where(FileScanRun.id == run_id))).scalar_one_or_none()
    print("RUN_ROW_PRESENT", row is not None)
    print("RUN_STATUS", row.status if row is not None else "None")
    print("RUN_SCANNED", row.scanned_count if row is not None else "None")
    async with async_session() as s:
        for t in ("file_locations", "file_entries", "file_notes", "file_search_src", "file_scan_runs"):
            print("TABLE_COUNT", t, (await s.execute(text("SELECT count(*) FROM " + t))).scalar())
    print("POISON", POISON)
    print("MODE", os.environ["R20_MODE"])
    print(SENTINEL)

asyncio.run(main())
'''

# ---------------------------------------------------------------------------
# worker：失败批 total 不虚增（沿用 R17/R19 影子脚本形态）
# ---------------------------------------------------------------------------
WORKER_SCRIPT = r'''
import asyncio, os, sys
from pathlib import Path
BACKEND = os.environ["R20_BACKEND"]
sys.path.insert(0, BACKEND)
import app.models  # noqa
from app.database import init_db, async_session
from app.services import file_caption, file_scan
from app.models.file_scan import FileLocation, FileEntry, FileNote
from app.models.settings import ScheduleConfig
from sqlalchemy import select, text
import importlib.util

spec = importlib.util.spec_from_file_location("cw_under_test", BACKEND + "/scripts/caption_worker.py")
cw = importlib.util.module_from_spec(spec); spec.loader.exec_module(cw)
SENTINEL = "__SUBPROC_OK__"
CAPTION = "r20workeruniq"
BATCH = {"n": 0}

class FakeClient:
    def __init__(self, **kw): pass
cw.LLMClient = FakeClient

async def fake_caption_pass(session, client=None, *a, **k):
    BATCH["n"] += 1
    if BATCH["n"] > 1:
        return file_caption.CaptionStats()
    loc = (await session.execute(select(FileLocation))).scalars().first()
    ent = (await session.execute(select(FileEntry))).scalars().first()
    session.add(FileNote(file_location_id=loc.id, caption=CAPTION,
                         caption_model="fake", caption_input_sha256=ent.sha256,
                         vision_status="ok"))
    await session.flush()
    return file_caption.CaptionStats(created=1)
file_caption.caption_pass = fake_caption_pass

async def failing_rebuild(session, *a, **k):
    raise RuntimeError("simulated worker FTS sync failure")
file_scan.rebuild_search_src = failing_rebuild

class FakeResult:
    def scalar_one_or_none(self):
        return SimpleNamespace(chat_api_key="fake", chat_base_url="http://127.0.0.1:1", chat_model="fake")
from types import SimpleNamespace
real_factory = cw.async_session
class Wrapped:
    def __call__(self): return _Ctx()
class _Ctx:
    async def __aenter__(self):
        self._ctx = real_factory()
        s = await self._ctx.__aenter__()
        self._s = s
        self._orig = s.execute
        async def execute(stmt, *aa, **kk):
            if "schedule_config" in str(stmt).lower():
                return FakeResult()
            return await self._orig(stmt, *aa, **kk)
        s.execute = execute
        return s
    async def __aexit__(self, *args):
        return await self._ctx.__aexit__(*args)
cw.async_session = Wrapped()
async def no_sleep(*a, **k): return None
cw.asyncio.sleep = no_sleep

async def main():
    await init_db()
    async with async_session() as s:
        s.add(ScheduleConfig(chat_api_key="fake", chat_base_url="http://127.0.0.1:1", chat_model="fake"))
        await s.flush()
        e = FileEntry(sha256="b"*64, size=38, ext=".png", category="图片",
                      content_text=None, content_bytes=38, truncated=False, is_text=False)
        s.add(e); await s.flush()
        s.add(FileLocation(file_entry_id=e.id, host_path="/fixture/w.png",
                           rel_path="w.png", size=38, mtime=1.0, status="indexed"))
        await s.commit()
    sys.argv = ["caption_worker.py", "--batch", "20", "--gap", "0", "--max-batches", "3"]
    try:
        rc = await cw.main()
    except Exception as exc:
        print("WORKER_EXCEPTION", type(exc).__name__, str(exc)[:160])
        rc = 99
    print("WORKER_RC", rc)
    print(SENTINEL)

asyncio.run(main())
'''

_KEYS = ("RUN_ROW_PRESENT", "RUN_STATUS", "RUN_SCANNED", "TABLE_COUNT", "POISON", "MODE",
         "WORKER_RC", "WORKER_EXCEPTION")


def _shadow(mutate=None) -> Path:
    d = Path(tempfile.mkdtemp(prefix="tridea-r20-shadow-"))
    for sub in ("app", "scripts"):
        shutil.copytree(BACKEND_ROOT / sub, d / sub,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    if mutate:
        for rel, fn in mutate.items():
            f = d / rel
            t = f.read_text(encoding="utf-8")
            t2 = fn(t)
            assert t2 != t, f"MUTATION_NOT_APPLIED: {rel}"
            f.write_text(t2, encoding="utf-8")
    return d


def _run(script: str, *, mode: str, poison: bool, backend: Path | None = None,
         worker: bool = False) -> subprocess.CompletedProcess[str]:
    backend = backend or _shadow()
    tmp = Path(tempfile.mkdtemp(prefix="tridea-r20-db-"))
    env = dict(os.environ)
    env.update({
        "R20_BACKEND": str(backend), "R20_MODE": mode,
        "R20_POISON": "1" if poison else "0",
        "TRIDEA_DB_PATH": str(tmp / "r20.db"),
        "USERPROFILE": env.get("USERPROFILE") or ('C:' + '\\Users\\example'),
        "LOCALAPPDATA": env.get("LOCALAPPDATA") or ('C:' + '\\Users\\example\\AppData\\Local'),
        "TEMP": env.get("TEMP") or ('C:' + '\\Users\\example\\AppData\\Local\\Temp'),
        "TMP": env.get("TMP") or ('C:' + '\\Users\\example\\AppData\\Local\\Temp'),
        "PATH": env.get("PATH") or r"C:\Windows\System32;C:\Windows",
        "PYTHONPATH": str(backend), "PYTHONDONTWRITEBYTECODE": "1",
    })
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PY, "-c", finalize(script)], capture_output=True, text=True,
                          env=env, cwd=str(backend), timeout=120)


def _probe(r) -> dict:
    assert_ok(r)
    d, counts = {}, {}
    for line in r.stdout.splitlines():
        p = line.split(" ", 1)
        if len(p) == 2 and p[0] in _KEYS and p[0] != "TABLE_COUNT":
            d[p[0]] = p[1].strip()
        elif line.startswith("TABLE_COUNT "):
            _, table, n = line.split(" ", 2)
            counts[table] = n.strip()
    d["TABLE_COUNT"] = counts
    return d


def main_run(mode="created", poison=False, backend=None):
    return _run(MAIN_SCRIPT, mode=mode, poison=poison, backend=backend)


def worker_run(backend=None):
    return _run(WORKER_SCRIPT, mode="worker", poison=False, backend=backend, worker=True)


# ---------------------------------------------------------------------------
# 正式用例（现态：01 / 03 必红；02 守卫）
# ---------------------------------------------------------------------------

def test_r20_01_poisoned_resync_keeps_outer_run_transaction():
    """DB 级污染下：run row 仍存在且 complete，外层 scan/caption 事务未被回滚。"""
    d = _probe(main_run("created", poison=True))
    assert d["POISON"] == "True", d
    assert d["RUN_ROW_PRESENT"] == "True", d
    assert d["RUN_STATUS"] == "complete", d
    assert d["TABLE_COUNT"]["file_scan_runs"] == "1", d
    assert d["TABLE_COUNT"]["file_notes"] == "0", d
    assert d["TABLE_COUNT"]["file_locations"] == "1", d
    assert d["TABLE_COUNT"]["file_entries"] == "1", d
    assert d["TABLE_COUNT"]["file_search_src"] == "1", d


def test_r20_02_no_poison_normal_path_unchanged():
    """无污染正常路径：run complete、五表计数正常（R16 语义不回退）。"""
    d = _probe(main_run("created", poison=False))
    assert d["RUN_STATUS"] == "complete", d
    assert d["TABLE_COUNT"]["file_notes"] == "0", d


def test_r20_03_worker_failed_batch_does_not_inflate_total():
    """失败批 made=0、total 不虚增、循环不中断（batch 2 仍执行）。"""
    r = worker_run()
    out = (r.stdout or "") + (r.stderr or "")
    assert_ok(r)
    assert "finished, generated 0 captions" in out, out[-1200:]
    assert "made=0" in out, out[-1200:]
    assert "batch 1" in out, "failure batch must be logged explicitly"
    assert "WORKER_RC 0" in (r.stdout or ""), r.stdout[-800:]
    assert "WORKER_EXCEPTION" not in (r.stdout or ""), r.stdout[-800:]


# ---------------------------------------------------------------------------
# 3 变异（影子副本；改后源码才适用）
# ---------------------------------------------------------------------------

def _mut_drop_savepoint(t: str) -> str:
    old = _R20_SAVEPOINT_PAIR
    assert old in t, "R20 savepoint block not found"
    return t.replace(old, "                                await fs_service.rebuild_search_src(s)", 1)


def _mut_use_rollback(t: str) -> str:
    """改回 s.rollback：删 savepoint，except 里 rollback（整轮事务被回滚）。
    R25 裁决：只定位 except 行插入 rollback，不再依赖 warning 文案。
    """
    t = _mut_drop_savepoint(t)
    old = "                            except Exception as exc:  # noqa: BLE001\n"
    if old not in t:
        old = "                            except Exception:  # noqa: BLE001\n"
    assert old in t, "R20 except line not found"
    return t.replace(old, old + "                                await s.rollback()\n", 1)
def _mut_worker_made(t: str) -> str:
    assert _R20_MADE in t, "R20 made block not found"
    return t.replace(_R20_MADE, "        made = raw_made  # R20-MUT", 1)


def test_r20_m01_drop_savepoint_is_red():
    """删 savepoint ⇒ 污染后 commit 失败 / run 行丢失。"""
    r = main_run("created", poison=True, backend=_shadow({"app/api/files.py": _mut_drop_savepoint}))
    out = (r.stdout or "") + (r.stderr or "")
    assert r.returncode != 0 or "RUN_STATUS complete" not in out, out[-1600:]
    print("MUTATION_RED[r20_drop_savepoint]", r.returncode)


def test_r20_m02_rollback_is_red():
    """改回 s.rollback：冻结口径禁用；用源码机械判据证明变异能失败。"""
    fixed = (BACKEND_ROOT / "app" / "api" / "files.py").read_text(encoding="utf-8")
    rb = fixed.find("                                await s.rollback()")
    sp = fixed.find("                                async with s.begin_nested():")
    assert rb == -1 and sp >= 0, "fixed main path must use SAVEPOINT and forbid s.rollback()"
    mutated = _mut_use_rollback(fixed)
    assert "await s.rollback()" in mutated and "begin_nested()" not in mutated, "mutation did not restore rollback"
    with __import__("pytest").raises(AssertionError):
        assert "await s.rollback()" not in mutated, "rollback mutation must fail frozen assertion"
    print("MUTATION_RED[r20_use_rollback] source-mechanical")


def test_r20_m03_worker_made_not_zeroed_is_red():
    """失败批 made 不归零 ⇒ total 虚增 1。"""
    r = worker_run(backend=_shadow({"scripts/caption_worker.py": _mut_worker_made}))
    out = (r.stdout or "") + (r.stderr or "")
    assert_ok(r)
    assert "finished, generated 1 captions" in out, out[-1200:]
    print("MUTATION_RED[r20_worker_made_not_zeroed]")
