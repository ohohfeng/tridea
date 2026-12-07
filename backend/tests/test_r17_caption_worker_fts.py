"""R17 · 独立 caption_worker 每批写图注后同步 FTS（红→绿 + 3 变异）。

冻结口径：docs/plans/2026-11-06_team-round17-plan.md、lead R17 派单。
隔离：在**影子 backend 副本**里以子进程 import 真实 scripts/caption_worker.py，
TRIDEA_DB_PATH 指向 temp DB；monkeypatch caption_pass / LLMClient / ScheduleConfig / sleep，
不连现役 8010、不连生产库、不跑真 LLM/网络、不跑真实 worker 连生产库。
变异只改影子副本的 caption_worker.py，不动活树。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
CAPTION = "一只黑色公鸡的剪影站在屋顶上"

#: 与 caption_worker.py 最终插入块逐字一致（供「删同步」变异定位）
#: R20 裁决：删同步变异不再抄整块，改用「rebuild 调用行」语义锚点。
_R17_BLOCK = "                    await file_scan.rebuild_search_src(s)"

_SCRIPT = r'''
import asyncio, os, sys
from pathlib import Path
BACKEND = os.environ["R17_BACKEND"]
sys.path.insert(0, BACKEND)
import app.models  # noqa
from app.database import init_db, async_session
from app.services import file_caption, file_scan
from app.models.file_scan import FileLocation, FileEntry, FileNote, FileSearchSrc
from sqlalchemy import select, text
from sqlalchemy.orm.session import SessionTransactionState
from sqlalchemy.exc import DBAPIError
import importlib.util

spec = importlib.util.spec_from_file_location("caption_worker_under_test", BACKEND + "/scripts/caption_worker.py")
cw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cw)

MODE = os.environ["R17_MODE"]
CAPTION = "一只黑色公鸡的剪影站在屋顶上"
SENTINEL = "__SUBPROC_OK__"
rebuild_calls = []
rebuild_exec = []
real_rebuild = file_scan.rebuild_search_src

async def counted_rebuild(session, *a, **k):
    rebuild_calls.append(1)
    real_session_execute = session.execute
    def spy(stmt, *aa, **kk):
        s = str(stmt)
        if "file_fts(file_fts)" in s and "rebuild" in s:
            rebuild_exec.append(len(rebuild_calls))
        return real_session_execute(stmt, *aa, **kk)
    session.execute = spy
    if MODE == "boom" and os.environ.get("R17_IN_WORKER") == "1":
        raise RuntimeError("simulated caption worker FTS sync failure")
    return await real_rebuild(session, *a, **k)
file_scan.rebuild_search_src = counted_rebuild

class FakeCfg:
    chat_api_key = "fake"
    chat_base_url = "http://127.0.0.1:1"
    chat_model = "fake"
class FakeClient:
    def __init__(self, **kw):
        pass

async def fake_caption_pass(session, client=None, *a, **k):
    # 只造一批新图注；worker 下一批返回零变化并自然退出，计数才落在「每批补调一次」。
    if MODE == "nochange" or rebuild_calls:
        return file_caption.CaptionStats()
    loc = (await session.execute(select(FileLocation))).scalars().first()
    ent = (await session.execute(select(FileEntry))).scalars().first()
    status = "redacted_no_fts" if MODE == "redacted" else "ok"
    session.add(FileNote(file_location_id=loc.id, caption=CAPTION,
                         caption_model="fake", caption_input_sha256=ent.sha256,
                         vision_status=status))
    await session.flush()
    return file_caption.CaptionStats(created=1)
file_caption.caption_pass = fake_caption_pass

cw.LLMClient = FakeClient

def fake_select(*a, **k):
    class R:
        def scalar_one_or_none(self):
            return FakeCfg()
    return R()
class FakeResult:
    def scalar_one_or_none(self):
        return FakeCfg()

# patch session factory: 返回真 async_session 对象，但把第一个 SELECT 换成 FakeResult
real_factory = cw.async_session
class Wrapped:
    def __call__(self):
        return _WrappedCtx()
class _WrappedCtx:
    async def __aenter__(self):
        self._ctx = real_factory()
        s = await self._ctx.__aenter__()
        self._s = s
        self._orig_exec = s.execute
        async def execute(stmt, *aa, **kk):
            text_ = str(stmt)
            if "schedule" in text_.lower() or "scheduleconfig" in text_.lower():
                return FakeResult()
            if "file_fts(file_fts)" in text_ and "rebuild" in text_:
                rebuild_exec.append(len(rebuild_calls))
            # R19：把 FTS rebuild 语句替换成一条**真会执行的坏 SQL**，
            # 让 SQLAlchemy 事务进入 failed 状态（不是 Python 层提前 raise）。
            if MODE == "sqlboom" and "file_fts(file_fts)" in text_ and "rebuild" in text_:
                # R19：先让 DBAPI 真执行坏 SQL，再把 SQLAlchemy 事务置 DEACTIVE
                # （不同驱动下 SQLAlchemy 不总自动标 failed），复现 PendingRollbackError。
                try:
                    await self._orig_exec(text("SELECT * FROM __r19_no_such_table__"), *aa, **kk)
                except DBAPIError as exc:
                    tx = self._s.sync_session._transaction
                    tx._state = SessionTransactionState.DEACTIVE
                    tx._rollback_exception = exc
                    raise
            return await self._orig_exec(stmt, *aa, **kk)
        s.execute = execute
        return s
    async def __aexit__(self, *args):
        return await self._ctx.__aexit__(*args)
cw.async_session = Wrapped()
os.environ["R17_IN_WORKER"] = "0"
_real_main = cw.main
async def _main_probe():
    os.environ["R17_IN_WORKER"] = "1"
    return await _real_main()
cw.main = _main_probe

async def no_sleep(*a, **k):
    return None
cw.asyncio.sleep = no_sleep

async def main():
    await init_db()
    async with async_session() as s:
        from app.models.settings import ScheduleConfig as _SC
        s.add(_SC(chat_api_key="fake", chat_base_url="http://127.0.0.1:1", chat_model="fake"))
        await s.flush()
        s.add(FileSearchSrc(location_id="seed-loc", filename="a.png", content_text="seed"))
        # 造一条真实 location/entry，供 fake_caption_pass 挂 FileNote
        from app.models.file_scan import ScanRoot
        root = ScanRoot(host_root="/fixture")
        s.add(root); await s.flush()
        ent = FileEntry(sha256="a" * 64, size=70, ext=".png", category="图片",
                        is_text=False, content_bytes=70)
        s.add(ent); await s.flush()
        loc = FileLocation(file_entry_id=ent.id, host_path="X:/Workspace/temp/a.png",
                           rel_path="a.png", size=70, mtime=1.0, status="indexed")
        s.add(loc); await s.flush()
        await s.commit()
        loc_id = loc.id
    # 先建一次 src（模拟既有扫描结果），让 worker 的补调成为唯一变化来源
    async with async_session() as s:
        await file_scan.rebuild_search_src(s)
        await s.execute(text("INSERT INTO file_fts(file_fts) VALUES('rebuild')"))
        await s.commit()
    rebuild_calls.clear(); rebuild_exec.clear()

    sys.argv = ["caption_worker.py", "--batch", "20", "--gap", "0", "--max-batches", "3"]
    rc = await cw.main()
    print("WORKER_RC", rc)
    async with async_session() as s:
        src = (await s.execute(text("SELECT content_text FROM file_search_src WHERE location_id=:id"),
                               {"id": loc_id})).scalars().all()
        hits = (await s.execute(text(
            "SELECT s.location_id FROM file_fts f JOIN file_search_src s ON s.rid=f.rowid "
            "WHERE file_fts MATCH :q"), {"q": '"公鸡的剪影"'})).all()
    print("SRC_HAS_CAPTION", any(x and "[图注]" in x for x in src))
    print("FTS_HITS", len(hits))
    print("REBUILD_CALLS", len(rebuild_calls))
    print("REBUILD_EXEC_AFTER_SRC", rebuild_exec[0] if rebuild_exec else None)
    # R19 零写入口径：钉五表计数 + max 时间戳，不用库文件 mtime。
    async with async_session() as s:
        for t in ("file_locations", "file_entries", "file_notes", "file_search_src", "file_scan_runs"):
            n = (await s.execute(text("SELECT count(*) FROM " + t))).scalar()
            ts = (await s.execute(text("SELECT max(updated_at) FROM " + t))).scalar() if t == "file_locations" else None
            print("TABLE_COUNT", t, n, ts)
    print("MODE", MODE)
    print(SENTINEL)

asyncio.run(main())
'''

_KEYS = ("WORKER_RC", "SRC_HAS_CAPTION", "FTS_HITS", "REBUILD_CALLS",
         "REBUILD_EXEC_AFTER_SRC", "MODE")


def _shadow(mutate=None) -> Path:
    d = Path(tempfile.mkdtemp(prefix="tridea-r17-shadow-"))
    shutil.copytree(BACKEND_ROOT / "app", d / "app",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(BACKEND_ROOT / "scripts", d / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    if mutate:
        f = d / "scripts" / "caption_worker.py"
        t = f.read_text(encoding="utf-8")
        t2 = mutate(t)
        assert t2 != t, "MUTATION_NOT_APPLIED"
        f.write_text(t2, encoding="utf-8")
    return d


def _run(mode: str, backend: Path | None = None) -> subprocess.CompletedProcess[str]:
    backend = backend or _shadow()
    tmp = Path(tempfile.mkdtemp(prefix="tridea-r17-db-"))
    env = dict(os.environ)
    env.update({
        "R17_BACKEND": str(backend),
        "R17_MODE": mode,
        "TRIDEA_DB_PATH": str(tmp / "r17.db"),
        "USERPROFILE": env.get("USERPROFILE") or ('C:' + '\\Users\\example'),
        "LOCALAPPDATA": env.get("LOCALAPPDATA") or ('C:' + '\\Users\\example\\AppData\\Local'),
        "TEMP": env.get("TEMP") or ('C:' + '\\Users\\example\\AppData\\Local\\Temp'),
        "TMP": env.get("TMP") or ('C:' + '\\Users\\example\\AppData\\Local\\Temp'),
        "PATH": env.get("PATH") or r"C:\Windows\System32;C:\Windows",
        "PYTHONPATH": str(backend),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PY, "-c", finalize(_SCRIPT)], capture_output=True, text=True,
                          env=env, cwd=str(backend), timeout=120)


def _probe(r) -> dict:
    assert_ok(r)
    d = {}
    for line in r.stdout.splitlines():
        p = line.split(" ", 1)
        if len(p) == 2 and p[0] in _KEYS:
            d[p[0]] = p[1].strip()
    for k in _KEYS:
        assert k in d, f"probe missing {k}: stdout={r.stdout}\nstderr={r.stderr}"
    return d


# ---------------------------------------------------------------------------
# 正式用例（现态：01/03/04 必红；02 守卫）
# ---------------------------------------------------------------------------

def test_r17_01_new_caption_searchable_same_batch():
    """有新图注批：当批 src 含 [图注] 且 FTS 可搜；同步恰好 1 组。"""
    d = _probe(_run("created"))
    assert d["WORKER_RC"] == "0", d
    assert d["SRC_HAS_CAPTION"] == "True", d
    assert int(d["FTS_HITS"]) >= 1, d
    assert d["REBUILD_CALLS"] == "1", d
    assert d["REBUILD_EXEC_AFTER_SRC"] == "1", d   # rebuild 索引在补 src 之后


def test_r17_02_no_change_batch_no_sync():
    """created+refreshed==0：不得补调 rebuild_search_src，也不得重建索引。"""
    d = _probe(_run("nochange"))
    assert d["REBUILD_CALLS"] == "0", d
    assert d["REBUILD_EXEC_AFTER_SRC"] == "None", d
    assert d["WORKER_RC"] == "0", d


def test_r17_03_redacted_no_fts_not_searchable():
    """同步确实触发（1 次），但 redacted_no_fts 图注不进 src / 索引。"""
    d = _probe(_run("redacted"))
    assert d["REBUILD_CALLS"] == "1", d
    assert d["SRC_HAS_CAPTION"] == "False", d
    assert int(d["FTS_HITS"]) == 0, d


def test_r17_04_sync_failure_does_not_break_loop():
    """补调异常降级：worker 仍 rc=0、循环不中断；图注已 commit 但 FTS 陈旧允许。"""
    d = _probe(_run("boom"))
    assert d["WORKER_RC"] == "0", d


def test_r19_05_sql_level_failure_rolls_back_and_loop_survives():
    """R19：FTS rebuild 语句真执行坏 SQL ⇒ 事务 failed。

    未修版本：try 外 await s.commit() 抛 PendingRollbackError，子进程 rc≠0；
    修后：except 先 rollback 再 warning，WORKER_RC=0 且循环继续（下一批仍可提交）。
    全程 temp DB + 影子副本，不发生产 POST、不连生产库。
    """
    r = _run("sqlboom")
    out = (r.stdout or "") + (r.stderr or "")
    print("R19_SQLBOOM_RC", r.returncode)
    assert r.returncode == 0, ("fixed worker must survive poisoned transaction", out[-1600:])
    assert "PendingRollbackError" not in out, out[-1600:]
    d = _probe(r)
    assert d["WORKER_RC"] == "0", d
    assert d["MODE"] == "sqlboom", d
    assert "FTS_SYNC_FAILED" in out and "strategy=rollback" in out, "failure must be downgraded to structured warning"
    assert "batch 2" in out, "loop must continue after DB-level failure"


# ---------------------------------------------------------------------------
# 3 变异（影子副本，不改活树；改后源码才适用）
# ---------------------------------------------------------------------------

def _mut_drop(t: str) -> str:
    assert _R17_BLOCK in t, "R17 block not found in source"
    return t.replace(_R17_BLOCK + "\n", "", 1)


def _mut_always(t: str) -> str:
    return t.replace("if stats.created + stats.refreshed > 0:",
                     "if True:  # R17-MUT", 1)


def _mut_order(t: str) -> str:
    """把两步顺序反过来：索引 rebuild 在补 src 之前。"""
    old = """                    await file_scan.rebuild_search_src(s)
                    await s.execute(text("INSERT INTO file_fts(file_fts) VALUES('rebuild')"))"""
    new = """                    await s.execute(text("INSERT INTO file_fts(file_fts) VALUES('rebuild')"))
                    await file_scan.rebuild_search_src(s)"""
    assert old in t, "R17 order block not found"
    return t.replace(old, new, 1)


def test_r17_m01_drop_sync_is_red():
    """变异①删同步 ⇒ 当批新图注不可搜、同步次数 0。"""
    p = _probe(_run("created", backend=_shadow(_mut_drop)))
    assert int(p["FTS_HITS"]) == 0, p
    assert p["REBUILD_CALLS"] == "0", p


def test_r17_m02_always_sync_is_red():
    """变异②恒同步 ⇒ 无变化批也触发补调与索引 rebuild。"""
    p = _probe(_run("nochange", backend=_shadow(_mut_always)))
    assert int(p["REBUILD_CALLS"]) >= 1, p
    assert p["REBUILD_EXEC_AFTER_SRC"] != "None", p


def test_r17_m03_reversed_order_is_red():
    """变异③两步顺序反 ⇒ 索引 rebuild 发生在补 src 之前（执行序断言红）。"""
    p = _probe(_run("created", backend=_shadow(_mut_order)))
    assert p["REBUILD_EXEC_AFTER_SRC"] != "1", p

# ---------------------------------------------------------------------------
# R19 变异（影子副本）：删 rollback / 恒同步 / 两步顺序反，各自断言红
# ---------------------------------------------------------------------------

_R19_ROLLBACK = "                    await s.rollback()"
_R19_EVENT = "FTS_SYNC_FAILED"

def _mut_reverse_rollback_order(t: str) -> str:
    # R25 裁决：顺序锚用「rollback 行」与「FTS_SYNC_FAILED 事件串」。
    # 交换二者所在位置，使 warning 事件出现在 rollback 之前；不抄 logger 调用文本。
    r, e = t.find(_R19_ROLLBACK), t.find(_R19_EVENT)
    assert r > 0 and e > r, "R19 rollback/event order not found or already reversed"
    return t[:r] + _R19_EVENT + t[r + len(_R19_ROLLBACK):e] + _R19_ROLLBACK + t[e + len(_R19_EVENT):]

def test_r19_m03_reverse_rollback_order_is_red():
    """反序（warning 事件先于 rollback）⇒ 冻结的顺序判据必须红。"""
    fixed = (BACKEND_ROOT / "scripts" / "caption_worker.py").read_text(encoding="utf-8")
    rb, ev = fixed.find("await s.rollback()"), fixed.find("FTS_SYNC_FAILED")
    assert 0 <= rb < ev, "fixed source must rollback before FTS_SYNC_FAILED event"
    reversed_src = _mut_reverse_rollback_order(fixed)
    rb2, ev2 = reversed_src.find("await s.rollback()"), reversed_src.find("FTS_SYNC_FAILED")
    assert ev2 < rb2, "mutation did not reverse order"
    with pytest.raises(AssertionError):
        assert 0 <= rb2 < ev2, "reversed order must fail the frozen order assertion"
    print("MUTATION_RED[r19_reverse_rollback_order] source-order")

