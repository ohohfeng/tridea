"""R25 · FTS 同步失败结构化日志事件（红→绿 + 变异）。

只做日志口径：隔离 temp DB + ASGITransport（主路径）/ 影子副本 worker（第二路径），
不碰现役 8010、不连生产库、不发真实 POST /scan 到 8010、不真跑 LLM。

必读：docs/plans/2026-11-06_team-round25-plan.md
红态探针：backend/tests/fixtures/2026-11-06_r25-red-probe.json
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

PY = sys.executable
API_SRC = BACKEND_ROOT / "app" / "api" / "files.py"
WORKER_SRC = BACKEND_ROOT / "scripts" / "caption_worker.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
RED_PROBE = FIXTURES / "2026-11-06_r25-red-probe.json"

PREFIX = "FTS_SYNC_FAILED"
MAIN_KEYS = ("event=", "path=scan", "strategy=savepoint", "error_type=", "run_id=", "created=", "refreshed=")
WORKER_KEYS = ("event=", "path=caption_worker", "strategy=rollback", "error_type=", "batch=", "made=")

MAIN_PRELUDE = r'''
import asyncio, os, sys, uuid, logging
sys.path.insert(0, r'@@BACKEND@@')
import app.models  # noqa
from app.database import init_db, async_session
from app.models.file_scan import ScanRoot, FileEntry, FileLocation, FileNote, FileScanRun
from app.services import file_caption, file_scan as fs_service
from sqlalchemy import select
import httpx
from app.api import files as api

SENTINEL = "__SUBPROC_OK__"
EVENTS = []


class Capture(logging.Handler):
    def emit(self, record):
        EVENTS.append(record.getMessage())


async def seed():
    async with async_session() as s:
        root = ScanRoot(host_root="/fixture", include_glob="**/*", enabled=True)
        s.add(root); await s.commit(); await s.refresh(root)
        return root.id


def install_stub():
    async def fake_caption_pass(session, client):
        return file_caption.CaptionStats(created=1, refreshed=0)

    async def fake_scan_root(session, root, host_prefix=None):
        class R:
            incomplete = False
            scanned = 1
            new = 1
            updated = 0
            skipped_links = 0
            skipped_size = 0
        return R()

    async def boom_rebuild(session, *a, **k):
        raise RuntimeError("injected R25 SAVEPOINT failure")

    async def fake_vision():
        return None

    api.file_caption_enabled = lambda: True
    api.file_summary.SUMMARY_ENABLED = False
    api._vision_client = fake_vision
    api.file_caption.caption_pass = fake_caption_pass
    api.fs_service.scan_root = fake_scan_root
    api.fs_service.rebuild_search_src = boom_rebuild


def make_client():
    from app.main import app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
'''.replace("@@BACKEND@@", str(BACKEND_ROOT))


def run_main(body: str, *, shadow: Path | None = None) -> subprocess.CompletedProcess[str]:
    prelude = MAIN_PRELUDE
    if shadow:
        prelude = prelude.replace("sys.path.insert(0, r'", "sys.path.insert(1, r'", 1)
    script = (
        "import asyncio, os, sys\n"
        + ("sys.path.insert(0, r'" + str(shadow) + "')\n" if shadow else "")
        + prelude
        + "\nasync def main():\n"
        + "    await init_db()\n"
        + textwrap.indent(bodyscript(body, strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    tmp = Path(tempfile.mkdtemp(prefix="tridea-r25-"))
    base = tmp / "scanroot"
    base.mkdir()
    env = dict(os.environ)
    env.update({
        "TRIDEA_DB_PATH": str(tmp / "r25.db"),
        "TRIDEA_FILE_SCAN_BASE": str(base),
        "PYTHONPATH": (str(shadow) + os.pathsep if shadow else "") + str(BACKEND_ROOT),
        "USERPROFILE": env.get("USERPROFILE") or ('C:' + '\\Users\\example'),
        "LOCALAPPDATA": env.get("LOCALAPPDATA") or ('C:' + '\\Users\\example\\AppData\\Local'),
        "PATH": env.get("PATH") or r"C:\Windows\System32;C:\Windows",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PY, "-c", finalize(script)], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=120)


MAIN_BODY = r'''
await seed()
install_stub()
h = Capture(); logging.getLogger("tridea.files").addHandler(h)
async with make_client() as c:
    r = await c.post("/api/files/scan")
    assert r.status_code == 200, (r.status_code, r.text[:200])
    run_id = r.json()["run_id"]
    for _ in range(80):
        async with async_session() as s:
            row = (await s.execute(select(FileScanRun).where(FileScanRun.id == run_id))).scalar_one_or_none()
        if row is not None and row.status != "running":
            break
        await asyncio.sleep(0.05)
    assert row is not None and row.status == "complete", row
    runs = (await c.get("/api/files/runs", params={"limit": 1})).json()["items"]
    assert runs and runs[0]["status"] == "complete", runs
matched = [m for m in EVENTS if m.startswith("FTS_SYNC_FAILED")]
print("MAIN_EVENTS", matched)
assert len(matched) == 1, ("main path must emit exactly one structured event", EVENTS)
for k in ("event=", "path=scan", "strategy=savepoint", "error_type=", "run_id=", "created=", "refreshed="):
    assert k in matched[0], (k, matched[0])
assert "run_id=" + run_id in matched[0], (run_id, matched[0])
assert "error_type=RuntimeError" in matched[0], matched[0]
print(SENTINEL)
'''


WORKER_SCRIPT = r'''
import asyncio, os, sys, logging
BACKEND = os.environ["R25_BACKEND"]
sys.path.insert(0, BACKEND)
import app.models  # noqa
from app.database import init_db, async_session
from app.services import file_caption, file_scan
from app.models.settings import ScheduleConfig
from app.models.file_scan import FileLocation, FileEntry, FileNote, FileSearchSrc
from sqlalchemy import select
import importlib.util

spec = importlib.util.spec_from_file_location("cw_under_test", BACKEND + "/scripts/caption_worker.py")
cw = importlib.util.module_from_spec(spec); spec.loader.exec_module(cw)
SENTINEL = "__SUBPROC_OK__"
EVENTS = []
class Capture(logging.Handler):
    def emit(self, record): EVENTS.append(record.getMessage())

class FakeCfg:
    chat_api_key = "fake"; chat_base_url = "http://127.0.0.1:1"; chat_model = "fake"
class FakeClient:
    def __init__(self, **kw): pass
class FakeResult:
    def scalar_one_or_none(self): return FakeCfg()

async def fake_caption_pass(session, client=None, *a, **k):
    return file_caption.CaptionStats(created=1, refreshed=0)

async def boom_rebuild(session, *a, **k):
    raise RuntimeError("injected R25 worker FTS failure")

file_caption.caption_pass = fake_caption_pass
file_scan.rebuild_search_src = boom_rebuild
cw.LLMClient = FakeClient
real_factory = cw.async_session
class Wrapped:
    def __call__(self): return Ctx()
class Ctx:
    async def __aenter__(self):
        self._ctx = real_factory(); s = await self._ctx.__aenter__()
        self._orig = s.execute
        async def execute(stmt, *aa, **kk):
            t = str(stmt)
            if "schedule" in t.lower() or "scheduleconfig" in t.lower():
                return FakeResult()
            return await self._orig(stmt, *aa, **kk)
        s.execute = execute
        return s
    async def __aexit__(self,*args): return await self._ctx.__aexit__(*args)
cw.async_session = Wrapped()
async def no_sleep(*a, **k): return None
cw.asyncio.sleep = no_sleep

async def main():
    await init_db()
    async with async_session() as s:
        s.add(ScheduleConfig(chat_api_key="fake", chat_base_url="http://127.0.0.1:1", chat_model="fake"))
        await s.commit()
    h = Capture(); logging.getLogger("caption_worker").addHandler(h)
    sys.argv = ["caption_worker.py", "--batch", "20", "--gap", "0", "--max-batches", "1"]
    rc = await cw.main()
    matched = [m for m in EVENTS if m.startswith("FTS_SYNC_FAILED")]
    print("WORKER_RC", rc)
    print("WORKER_EVENTS", matched)
    assert rc == 0, rc
    assert len(matched) == 2, ("worker has two warning sites; both must be structured", EVENTS)
    for m in matched:
        for k in ("event=", "path=caption_worker", "strategy=rollback", "error_type=", "batch=", "made="):
            assert k in m, (k, m)
    # 第一条是真实异常（带 traceback），第二条是 made 归零结果事件；
    # 两条都必须是「失败」语义，不能把失败写成成功。
    assert "event=caption_worker_fts_source" in matched[0] and "error_type=RuntimeError" in matched[0], matched[0]
    assert "event=caption_worker_batch_zeroed" in matched[1] and "error_type=FTS_SYNC_FAILED" in matched[1], matched[1]
    assert "made=0" in matched[1], matched[1]
    print(SENTINEL)
asyncio.run(main())
'''


def run_worker(body: str = WORKER_SCRIPT, *, shadow: Path | None = None) -> subprocess.CompletedProcess[str]:
    backend = shadow or BACKEND_ROOT
    tmp = Path(tempfile.mkdtemp(prefix="tridea-r25-worker-"))
    env = dict(os.environ)
    env.update({
        "R25_BACKEND": str(backend),
        "TRIDEA_DB_PATH": str(tmp / "worker.db"),
        "PYTHONPATH": str(backend),
        "USERPROFILE": env.get("USERPROFILE") or ('C:' + '\\Users\\example'),
        "LOCALAPPDATA": env.get("LOCALAPPDATA") or ('C:' + '\\Users\\example\\AppData\\Local'),
        "PATH": env.get("PATH") or r"C:\Windows\System32;C:\Windows",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PY, "-c", finalize(body)], capture_output=True, text=True,
                          env=env, cwd=str(backend), timeout=120)


def test_00_probe_is_in_repo():
    """R29: 红态探针必须仓内可达，不依赖仓外临时目录。"""
    assert RED_PROBE.is_relative_to(BACKEND_ROOT), "RED_PROBE must live inside repo"
    assert "tests/fixtures" in RED_PROBE.as_posix(), "RED_PROBE must come from fixtures"
    assert RED_PROBE.exists(), "in-repo probe missing"


def test_01_main_path_emits_structured_event():
    """现态无 FTS_SYNC_FAILED ⇒ 红；改后主路径恰好 1 条且字段齐。"""
    assert_ok(run_main(MAIN_BODY), ctx="R25 main path structured event")


def test_02_worker_path_emits_structured_events():
    """worker 两处 warning 都必须结构化，rc=0 且事件字段齐。"""
    assert_ok(run_worker(), ctx="R25 worker structured events")


def test_03_red_probe_and_source_shape():
    import json
    probe = json.loads(RED_PROBE.read_text(encoding="utf-8"))
    assert probe["checks"]["mainHasEvent"] is False
    assert probe["checks"]["workerHasEvent"] is False
    api = API_SRC.read_text(encoding="utf-8")
    worker = WORKER_SRC.read_text(encoding="utf-8")
    assert api.count("FTS_SYNC_FAILED") == 1, "main path must have exactly one event"
    assert worker.count('"FTS_SYNC_FAILED event=') == 2, "worker must have exactly two event literals"
    assert "exc_info=True" in api and worker.count("exc_info=True") >= 1
    assert "strategy=savepoint" in api and "strategy=rollback" in worker
    print("R25_SOURCE_OK", len(api), len(worker))


def _shadow(old: str, new: str, label: str, *, main: bool) -> Path:
    d = Path(tempfile.mkdtemp(prefix="tridea-r25-shadow-"))
    shutil.copytree(BACKEND_ROOT / "app", d / "app",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(BACKEND_ROOT / "scripts", d / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    f = d / ("app/api/files.py" if main else "scripts/caption_worker.py")
    t = f.read_text(encoding="utf-8")
    n = t.count(old)
    assert n >= 1, (label, "anchor missing", n)
    t2 = t.replace(old, new, 1)
    assert t2 != t, (label, "mutation not applied")
    compile(t2, f"<mutation:{label}>", "exec")
    f.write_text(t2, encoding="utf-8")
    return d


def test_04_mutation_drop_event_prefix_is_red():
    """变异①：主路径删 FTS_SYNC_FAILED 前缀 ⇒ MAIN_EVENTS 断言红。"""
    d = _shadow('"FTS_SYNC_FAILED event=', '"PLAIN_WARNING event=',
                "drop_main_prefix", main=True)
    try:
        r = run_main(MAIN_BODY, shadow=d)
        out = (r.stdout or "") + (r.stderr or "")
        assert r.returncode != 0, "drop event prefix stayed GREEN"
        assert "main path must emit exactly one structured event" in out, out[-1200:]
        print("MUTATION_RED[drop_event_prefix]", r.returncode)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_05_mutation_drop_error_type_is_red():
    """变异②：worker 两处事件缺 error_type ⇒ 字段断言红。"""
    d = _shadow("error_type=", "etype=", "drop_error_type", main=False)
    try:
        r = run_worker(shadow=d)
        out = (r.stdout or "") + (r.stderr or "")
        assert r.returncode != 0, "missing error_type stayed GREEN"
        assert "AssertionError" in out, out[-1200:]
        print("MUTATION_RED[drop_error_type]", r.returncode)
    finally:
        shutil.rmtree(d, ignore_errors=True)
