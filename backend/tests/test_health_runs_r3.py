"""R3 · 跨平台 DB 活性 + 只读 run 归一化（红→绿 + 变异对照）。

冻结口径：docs/plans/2026-11-05_r3-test-criteria.md、
docs/plans/2026-11-05_r3-design.md、lead 13:00 裁决。
所有测试使用临时库 / httpx.ASGITransport / MockTransport / 临时复制源码；
不碰 8010 现役进程、生产库、frontend/dist。隔离 ASGI 的 POST /scan 不是现役写端点。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import importlib
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import httpx
import pytest
from sqlalchemy import event, select

_real_stat = os.stat


BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
sys.path.insert(0, str(BACKEND_ROOT))

import app.models  # noqa: E402,F401
from app.database import init_db  # noqa: E402
from app.main import app as main_app  # noqa: E402
from app.api import files as files_api  # noqa: E402
from app.models.file_scan import FileScanRun  # noqa: E402
from app.database import async_session  # noqa: E402

PY = sys.executable
FRONTEND_FILE = REPO_ROOT / "frontend" / "src" / "pages" / "FilesPage.tsx"
SCRIPT_FILE = BACKEND_ROOT / "scripts" / "verify_native_deploy.py"
RUN_APP_FILE = BACKEND_ROOT / "run_app.py"


def _env(tmp: Path) -> dict:
    env = dict(os.environ)
    env.update({
        "TRIDEA_DB_PATH": str(tmp / "r3.db"),
        "TRIDEA_FILE_SCAN_BASE": str(tmp / "scan"),
        "USERPROFILE": env.get("USERPROFILE") or ('C:' + '\\Users\\example'),
        "LOCALAPPDATA": env.get("LOCALAPPDATA") or ('C:' + '\\Users\\example\\AppData\\Local'),
        "TEMP": env.get("TEMP") or ('C:' + '\\Users\\example\\AppData\\Local\\Temp'),
        "TMP": env.get("TEMP") or ('C:' + '\\Users\\example\\AppData\\Local\\Temp'),
        "PATH": env.get("PATH") or r"C:\Windows\System32;C:\Windows",
        "PYTHONPATH": str(BACKEND_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    env.pop("TRIDEA_TOKEN", None)
    return env


def _seed_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE r3_seed(x INTEGER)")
    con.commit()
    con.close()


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main_app), base_url="http://test")


def _windows_now(seconds: float = 0.0):
    return dt.datetime(2026, 11, 5, 0, 0, 0) + dt.timedelta(seconds=seconds)


def _attach_health_probe(main_mod, monkeypatch, db):
    from app.services.health_probe import HealthProbe
    probe = HealthProbe(lambda: db)
    probe._initialized = True
    probe.refresh()
    monkeypatch.setattr(main_mod, "_health_probe", probe)
    return probe


# ---------------------------------------------------------------------------
# R3-A1/A2/A5: Windows 状态矩阵、顶层派生、零写库、TTL 缓存
# ---------------------------------------------------------------------------

def test_a1_windows_normal_db_state_ok_and_health_derived(monkeypatch):
    """正常临时库：db.state=ok / quick_check=ok / status=ok / 兼容键在。"""
    import app.main as main_mod
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "live.db"
        _seed_db(db)
        before = (hashlib.sha256(db.read_bytes()).hexdigest(), db.stat().st_mtime_ns, db.stat().st_size)
        monkeypatch.setattr(main_mod, "DB_LIVENESS_PLATFORM", "win32")
        monkeypatch.setattr(main_mod, "_db_platform", lambda: "win32")
        monkeypatch.setattr(main_mod, "_db_path", lambda: db)
        _attach_health_probe(main_mod, monkeypatch, db)
        state = main_mod._db_liveness()
        assert state["state"] == "ok", state
        assert state["quick_check"] == "ok", state
        assert state["platform"] == "win32", state
        assert state["size_bytes"] > 0 and state["path"] == db.as_posix(), state
        assert "fd/inode" in state["why"] or state["why"] == "ok", state
        assert main_mod._derive_health_status(state) == "ok"
        payload = asyncio.run(main_mod.health())
        assert payload["status"] == "ok" and payload["app"] == "Tridea", payload
        assert set(payload) == {"status", "app", "github_token_configured", "db"}, payload
        after = (hashlib.sha256(db.read_bytes()).hexdigest(), db.stat().st_mtime_ns, db.stat().st_size)
        assert before == after, "health 探测零写库"


def test_a2_windows_failure_matrix_and_top_level_not_ok(monkeypatch):
    """0 字节 / 损坏 / 不存在：truncated / degraded / unknown，顶层不为 ok。"""
    import app.main as main_mod
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        truncated, corrupt = d / "zero.db", d / "corrupt.db"
        truncated.write_bytes(b"")
        corrupt.write_bytes(b"SQLite format 3\x00" + b"\x99" * 20000)
        cases = [
            (truncated, "truncated"),
            (corrupt, "degraded"),
            (d / "missing.db", "unknown"),
        ]
        for db, expected in cases:
            monkeypatch.setattr(main_mod, "_db_platform", lambda: "win32")
            monkeypatch.setattr(main_mod, "_db_path", lambda p=db: p)
            _attach_health_probe(main_mod, monkeypatch, db)
            state = main_mod._db_liveness()
            assert state["state"] == expected, (str(db), state)
            assert main_mod._derive_health_status(state) != "ok", state
            assert state["why"], state


def test_r36_windows_capability_is_machine_readable(monkeypatch):
    """R36: Windows 分支必须显式标注 no-fd-proof，别让 why 成为唯一线索。"""
    import app.main as main_mod
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "cap.db"
        _seed_db(db)
        monkeypatch.setattr(main_mod, "_db_platform", lambda: "win32")
        monkeypatch.setattr(main_mod, "_db_path", lambda: db)
        _attach_health_probe(main_mod, monkeypatch, db)
        win = main_mod._db_liveness()
        assert win["platform"] == "win32" and win["state"] == "ok", win
        assert win.get("capability") == "no-fd-proof", win
        assert "fd/inode" in win["why"], win  # why 原文一字不动

        monkeypatch.setattr(main_mod, "_db_platform", lambda: "linux")
        lin = main_mod._db_liveness()
        assert lin.get("capability") == "fd-inode-proof", lin

def test_a5b_perf_budget_cache_hit_p95_and_ttl_zero_red_control(monkeypatch):
    """100 次请求只读快照；故意加入阻塞探针作为延迟负对照。"""
    import app.main as main_mod
    from app.services import health_probe as hp
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "perf.db"
        _seed_db(db)
        monkeypatch.setattr(main_mod, "_db_platform", lambda: "win32")
        monkeypatch.setattr(main_mod, "_db_path", lambda: db)
        probe = _attach_health_probe(main_mod, monkeypatch, db)
        calls = []
        def forbidden_probe(*args, **kwargs):
            calls.append(1)
            time.sleep(0.06)
            return "ok", "ok", 60.0
        monkeypatch.setattr(hp, "sql_probe", forbidden_probe)
        timings = []
        for _ in range(100):
            started = time.perf_counter()
            assert main_mod._db_liveness()["state"] == "ok"
            timings.append((time.perf_counter() - started) * 1000)
        assert calls == []
        p95 = sorted(timings)[94]
        assert p95 < 50.0
        started = time.perf_counter()
        probe._integrity.clear()
        probe._integrity_retry_at = 0
        probe.refresh()
        assert len(calls) == 2 and (time.perf_counter() - started) * 1000 >= 120.0


def test_a5_quick_check_ttl_runs_once_and_cache_invalidation(monkeypatch):
    """请求不发起检查；元数据变化先报 unknown，后台刷新后恢复。"""
    import app.main as main_mod
    from app.services import health_probe as hp
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "cache.db"
        _seed_db(db)
        monkeypatch.setattr(main_mod, "_db_platform", lambda: "win32")
        monkeypatch.setattr(main_mod, "_db_path", lambda: db)
        calls = []
        original = hp.sql_probe
        def counted(*args, **kwargs):
            if kwargs.get("integrity"):
                calls.append(1)
            return original(*args, **kwargs)
        monkeypatch.setattr(hp, "sql_probe", counted)
        probe = _attach_health_probe(main_mod, monkeypatch, db)
        states = [main_mod._db_liveness() for _ in range(20)]
        assert len(calls) == 1 and all(state["state"] == "ok" for state in states)
        assert len({state["checked_at"] for state in states}) == 1
        db.write_bytes(db.read_bytes() + b"\x00" * 4096)
        assert main_mod._db_liveness()["state"] == "unknown" and len(calls) == 1
        probe._integrity_retry_at = 0
        probe.refresh()
        assert main_mod._db_liveness()["state"] == "ok" and len(calls) == 2
        probe._integrity["monotonic"] -= 61
        assert main_mod._db_liveness()["state"] == "unknown"
        probe._integrity_retry_at = 0
        probe.refresh()
        assert len(calls) == 3


def test_a3_linux_inode_and_size_judgement_not_regressed(monkeypatch):
    """Linux 正常/替换/截断/held 空四态：inode + size 判据仍可失败。"""
    import app.main as main_mod
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "linux.db"
        _seed_db(db)
        st = db.stat()
        fd_path = str(db) + "-fd"
        Path(fd_path).write_bytes(b"")
        fake_fds = [fd_path]

        def fake_readlink(fd):
            return str(db)
        monkeypatch.setattr(main_mod, "_db_platform", lambda: "linux")
        monkeypatch.setattr(main_mod, "_db_path", lambda: db)
        monkeypatch.setattr(main_mod, "_proc_fd_paths", lambda: fake_fds)
        monkeypatch.setattr(os, "readlink", fake_readlink)
        monkeypatch.setattr(os, "stat", lambda p, *a, **k: st if str(p) == fd_path else os.stat.__wrapped__(p, *a, **k) if hasattr(os.stat, "__wrapped__") else _real_stat(p, *a, **k))
        monkeypatch.setattr(main_mod, "os", os)
        ok = main_mod._linux_liveness(db)
        assert ok["state"] == "ok", ok

        other = Path(d) / "other.db"
        _seed_db(other)
        monkeypatch.setattr(os, "stat", lambda p, *a, **k: other.stat() if str(p) == fd_path else _real_stat(p, *a, **k))
        replaced = main_mod._linux_liveness(db)
        assert replaced["state"] == "replaced", replaced

        zero_path = Path(d, "zero.db")
        zero_path.write_bytes(b"")
        monkeypatch.setattr(main_mod, "_proc_fd_paths", lambda: [fd_path])
        zero = main_mod._linux_liveness(zero_path)
        assert zero["state"] == "truncated", zero

        monkeypatch.setattr(main_mod, "_proc_fd_paths", lambda: [])
        monkeypatch.setattr(main_mod, "_db_path", lambda: db)
        unknown = main_mod._linux_liveness(db)
        assert unknown["state"] == "unknown", unknown



def test_a4_health_scripts_reject_unknown_db_state(monkeypatch):
    """专门的 ready 端点必须有 Tridea 身份、ready=true 与成功 SQL 状态。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("verify_native_deploy_r3", SCRIPT_FILE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    good = {"status": "ok", "app": "Tridea", "ready": True, "github_token_configured": False,
            "db": {"state": "ok", "why": "ok"}}
    bad = {"status": "unknown", "app": "Tridea", "ready": False, "github_token_configured": False,
           "db": {"state": "unknown", "why": "未取得 SQL 读取证据"}}
    monkeypatch.setattr(mod, "_get", lambda url, timeout=2.0: (200, json.dumps(good)))
    assert mod.check_health("http://test")[0] is True
    monkeypatch.setattr(mod, "_get", lambda url, timeout=2.0: (200, json.dumps(bad)))
    assert mod.check_health("http://test", timeout=0.01)[0] is False

    clock = {"now": 0.0}
    attempts = []
    sequence = [(503, json.dumps(bad)), (503, json.dumps(bad)), (200, json.dumps(good))]
    diagnostic = {"status": "unknown", "app": "Tridea", "db": {"state": "unknown"}, "github_token_configured": False}
    def fake_get(url, timeout=2.0):
        assert 0 < timeout <= 2.0
        if url.endswith("/ready"):
            attempts.append(timeout)
            return sequence.pop(0) if sequence else (200, json.dumps(good))
        return 200, json.dumps(diagnostic)
    monkeypatch.setattr(mod, "_get", fake_get)
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: clock.__setitem__("now", clock["now"] + seconds))
    assert mod.check_health("http://test", timeout=3)[0] is True
    assert len(attempts) == 3 and max(attempts) <= 2 and clock["now"] < 3
    monkeypatch.setattr(mod, "_get", lambda url, timeout=2.0: (503, json.dumps(bad)))
    clock["now"] = 0
    assert mod.check_health("http://test", timeout=1)[0] is False
    assert clock["now"] <= 1

    rs = importlib.util.spec_from_file_location("run_app_r3", RUN_APP_FILE)
    rm = importlib.util.module_from_spec(rs)
    rs.loader.exec_module(rm)
    seen = []
    def fake_probe(url, *, ready, timeout):
        seen.append(timeout)
        return len(seen) >= 3, "fixture"
    monkeypatch.setattr(rm, "probe_backend", fake_probe)
    clock["now"] = 0
    rm.wait_for_server("http://test/api/health/ready", timeout=3)
    assert len(seen) == 3 and max(seen) <= 2
    monkeypatch.setattr(rm, "probe_backend", lambda *a, **k: (False, "unknown"))
    clock["now"] = 0
    with pytest.raises(RuntimeError, match="DB not live"):
        rm.wait_for_server("http://test/api/health/ready", timeout=0.01)


# ---------------------------------------------------------------------------
# R3-B1/B2/B3/B4: normalize_run_view, zero writes, POST /scan unchanged, UI
# ---------------------------------------------------------------------------

class _Run:
    def __init__(self, **kw):
        now = dt.datetime(2026, 11, 5)
        defaults = dict(
            id="run-1", status="running", scanned_count=0, new_count=0,
            updated_count=0, skipped_links=0, error_message=None,
            started_at=now - dt.timedelta(hours=7),
            finished_at=now - dt.timedelta(hours=6, minutes=59),
        )
        defaults.update(kw)
        for k, v in defaults.items():
            setattr(self, k, v)


def test_b1_normalize_run_view_four_cases():
    now = dt.datetime(2026, 11, 5)
    stale = files_api.normalize_run_view(_Run(), now)
    assert stale["status"] == "failed" and stale["normalized"] is True, stale
    assert stale["normalized_from"] == "running" and stale["normalized"], stale
    assert stale["error_message"] == "stale: running > 1800s (process restart?)", stale
    assert stale["finished_at"] == _Run().finished_at.isoformat(), stale
    assert stale["display_finished_at"] == _Run().finished_at.isoformat(), stale
    assert stale["stale_seconds"] == files_api.STALE_RUN_SECONDS == 1800, stale

    fresh = files_api.normalize_run_view(_Run(started_at=now - dt.timedelta(seconds=10)), now)
    assert fresh["status"] == "running" and fresh["normalized"] is False, fresh
    exact = files_api.normalize_run_view(_Run(started_at=now - dt.timedelta(seconds=1800)), now)
    assert exact["normalized"] is False, exact
    complete = files_api.normalize_run_view(_Run(status="complete"), now)
    assert complete["status"] == "complete" and complete["normalized"] is False, complete
    no_start = files_api.normalize_run_view(_Run(started_at=None), now)
    assert no_start["status"] == "running" and no_start["normalized"] is False, no_start
    injected = files_api.normalize_run_view(
        _Run(started_at=now - dt.timedelta(seconds=2400)), now, stale_seconds=1800)
    assert injected["normalized"] is True, injected


def _seed_runs_script(tmp: Path) -> str:
    return textwrap.dedent(r"""
    import asyncio, sys, datetime, json, sqlite3, pathlib, hashlib
    sys.path.insert(0, r'@@BACKEND@@')
    import app.models
    from app.database import init_db, async_session
    from app.models.file_scan import FileScanRun
    from app.main import app
    from sqlalchemy import event, select
    import httpx

    DB = pathlib.Path(r'@@DB@@')
    async def main():
        await init_db()
        now = datetime.datetime.utcnow()
        old = now - datetime.timedelta(hours=7)
        finished = old + datetime.timedelta(seconds=33)
        async with async_session() as s:
            s.add(FileScanRun(root_id='r3', status='running', scanned_count=0,
                              started_at=old, finished_at=finished))
            s.add(FileScanRun(root_id='r3', status='complete', scanned_count=822,
                              started_at=old - datetime.timedelta(hours=1),
                              finished_at=old))
            await s.commit()
        con = sqlite3.connect(DB)
        before = con.execute('select id,status,error_message,finished_at from file_scan_runs order by id').fetchall()
        before_meta = (hashlib.sha256(DB.read_bytes()).hexdigest(), DB.stat().st_mtime_ns, DB.stat().st_size)
        from app.database import engine
        sqls = []
        def capture(conn, cursor, statement, parameters, context, executemany):
            sqls.append(statement)
        event.listen(engine.sync_engine, 'before_cursor_execute', capture)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as c:
            r = await c.get('/api/files/runs?limit=5')
        event.remove(engine.sync_engine, 'before_cursor_execute', capture)
        after = con.execute('select id,status,error_message,finished_at from file_scan_runs order by id').fetchall()
        after_meta = (hashlib.sha256(DB.read_bytes()).hexdigest(), DB.stat().st_mtime_ns, DB.stat().st_size)
        payload = r.json()
        print('GET_STATUS', r.status_code)
        print('PAYLOAD', json.dumps(payload, ensure_ascii=False, default=str))
        print('SQLS', json.dumps(sqls))
        print('ROWS_EQUAL', before == after)
        print('FILE_UNCHANGED', before_meta == after_meta)
        print('ALL_SELECT', all(s.lstrip().upper().startswith('SELECT') for s in sqls))
        print('READ_TABLE', any('file_scan_runs' in s for s in sqls))
        assert r.status_code == 200
    asyncio.run(main())
    """).replace('@@BACKEND@@', str(BACKEND_ROOT)).replace('@@DB@@', str(tmp / 'r3.db'))


def test_b2_get_runs_normalizes_without_writing_db():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        script = _seed_runs_script(tmp)
        r = subprocess.run([PY, '-B', '-c', script], capture_output=True, text=True,
                           env=_env(tmp), cwd=str(BACKEND_ROOT), timeout=180)
        assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
        out = r.stdout
        marker = out[out.index('PAYLOAD ') + len('PAYLOAD '):].splitlines()[0]
        payload = json.loads(marker)
        running = next(x for x in payload['items'] if x['scanned_count'] == 0)
        assert running['status'] == 'failed' and running['normalized'] is True, running
        assert running['normalized_from'] == 'running', running
        assert running['finished_at'] and running['display_finished_at'] == running['finished_at'], running
        assert 'ROWS_EQUAL True' in out and 'FILE_UNCHANGED True' in out, out
        assert 'ALL_SELECT True' in out and 'READ_TABLE True' in out, out
        assert 'COMMIT' not in out.upper(), out


def test_b3_post_scan_stale_write_behavior_unchanged():
    """隔离 ASGI 的 POST /scan：超时 running 仍被写侧标 failed 且放行。"""
    body = textwrap.dedent(r"""
    import asyncio, sys, datetime, json, sqlite3, pathlib
    sys.path.insert(0, r'@@BACKEND@@')
    import app.models
    from app.database import init_db, async_session
    from app.models.file_scan import FileScanRun
    from app.main import app
    import httpx
    async def main():
        await init_db()
        now = datetime.datetime.utcnow()
        async with async_session() as s:
            run = FileScanRun(root_id='r3', status='running', scanned_count=0,
                              started_at=now - datetime.timedelta(hours=7), finished_at=now)
            s.add(run); await s.commit(); rid = run.id
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as c:
            r = await c.post('/api/files/scan')
            print('SCAN_STATUS', r.status_code, r.text[:200])
            assert r.status_code == 200, r.text
            assert r.json().get('run_id'), r.text
        async with async_session() as s:
            row = (await s.execute(select(FileScanRun).where(FileScanRun.id == rid))).scalar_one()
            print('POST_ROW', row.status, row.error_message, bool(row.finished_at))
            assert row.status == 'failed'
            assert 'stale: running > 1800s' in (row.error_message or ''), row.error_message
    from sqlalchemy import select
    asyncio.run(main())
    """).replace('@@BACKEND@@', str(BACKEND_ROOT))
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        r = subprocess.run([PY, '-B', '-c', body], capture_output=True, text=True,
                           env=_env(tmp), cwd=str(BACKEND_ROOT), timeout=180)
        assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
        assert 'POST_ROW failed' in r.stdout, r.stdout


def test_b4_frontend_footer_uses_normalized_fields():
    src = FRONTEND_FILE.read_text(encoding='utf-8')
    assert 'normalized?: boolean' in src, 'ScanRun 需带 normalized 可选字段'
    assert 'data-run-normalized' in src, '页脚需带可断言 DOM 属性'
    assert '展示归一化 · 库内未改动' in src, '页脚需说明展示归一化而非写库'
    assert "fmtStamp(lastRun.display_finished_at ?? lastRun.finished_at ?? lastRun.started_at)" in src
    assert 'lastRun.normalized' in src and 'lastRun.normalized_from' in src
    assert 'running · 扫到 0 个文件' not in src


# ---------------------------------------------------------------------------
# 同源变异：复制源码到临时 shadow，改坏判据后同一测试必须红
# ---------------------------------------------------------------------------

def _mutant_root(tmp: Path, mutations: dict[str, tuple[str, str]]) -> Path:
    """Copy the whole app package so the mutant is a real package, not a namespace stub."""
    shadow = tmp / ('shadow-' + str(len(list(tmp.glob('shadow-*')))))
    shutil.copytree(BACKEND_ROOT / 'app', shadow / 'app', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    for rel, pairs in mutations.items():
        target = shadow / rel
        text = target.read_text(encoding='utf-8')
        for old, new in [pairs] if isinstance(pairs[0], str) else pairs:
            assert old in text, (rel, old[:80])
            text = text.replace(old, new, 1)
        target.write_text(text, encoding='utf-8')
    return shadow


def _run_probe(script: str, tmp: Path, shadow: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = _env(tmp)
    if shadow:
        env['PYTHONPATH'] = str(shadow) + os.pathsep + str(BACKEND_ROOT)
        # The harness inserts BACKEND_ROOT at sys.path[0]; point a shadow package
        # alias at the mutant files by rewriting that insertion in the probe.
        script = script.replace("sys.path.insert(0, r'" + str(BACKEND_ROOT) + "')",
                               "sys.path.insert(0, r'" + str(shadow) + "')")
    return subprocess.run([PY, '-B', '-c', script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


def test_mutation_01_windows_branch_off_reverts_to_unknown():
    probe = textwrap.dedent(r"""
    import sys
    sys.path.insert(0, r'@@BACKEND@@')
    import app.main as m
    from pathlib import Path
    p = Path(r'@@DB@@')
    m._db_platform = lambda: 'win32'
    m._db_path = lambda: p
    from app.services.health_probe import HealthProbe
    m._health_probe = HealthProbe(lambda: p)
    m._health_probe._initialized = True
    m._health_probe.refresh()
    print('STATE', m._db_liveness()['state'])
    assert m._db_liveness()['state'] == 'ok'
    """)
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d); db = tmp / 'x.db'; _seed_db(db)
        common = probe.replace('@@BACKEND@@', str(BACKEND_ROOT)).replace('@@DB@@', str(db))
        good = _run_probe(common, tmp)
        assert good.returncode == 0, (good.stdout, good.stderr)
        shadow = _mutant_root(tmp, {'app/main.py': (
            '        linux = _linux_liveness(db_path) if platform == "linux" else None',
            '        linux = _linux_liveness(db_path)')})
        bad = _run_probe(common, tmp, shadow)
        assert bad.returncode != 0, (bad.stdout, bad.stderr)
        assert 'STATE unknown' in bad.stdout or 'assert' in bad.stderr, bad.stdout + bad.stderr
        print('MUTATION_RED[windows_branch_off]')


def test_mutation_02_health_status_always_ok():
    probe = textwrap.dedent(r"""
    import asyncio, sys
    sys.path.insert(0, r'@@BACKEND@@')
    import app.main as m
    bad = {'state': 'truncated', 'why': 'zero bytes'}
    print('DERIVED', m._derive_health_status(bad))
    assert m._derive_health_status(bad) != 'ok'
    """).replace('@@BACKEND@@', str(BACKEND_ROOT))
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        good = _run_probe(probe, tmp)
        assert good.returncode == 0, (good.stdout, good.stderr)
        shadow = _mutant_root(tmp, {'app/main.py': (
            '    return _DB_STATUS.get((db or {}).get("state"), "unknown")',
            '    return "ok"')})
        bad = _run_probe(probe, tmp, shadow)
        assert bad.returncode != 0, (bad.stdout, bad.stderr)
        assert 'DERIVED ok' in bad.stdout, bad.stdout
        print('MUTATION_RED[health_status_always_ok]')


def test_mutation_03_normalization_off_or_bad_threshold():
    probe = textwrap.dedent(r"""
    import sys, datetime
    sys.path.insert(0, r'@@BACKEND@@')
    from app.api import files as f
    class R:
        id='r'; status='running'; scanned_count=0; new_count=0; updated_count=0
        skipped_links=0; error_message=None
        started_at=datetime.datetime(2026,11,4,17,0,0)
        finished_at=datetime.datetime(2026,11,4,17,1,0)
        def __init__(self, **kw):
            self.__dict__.update(kw)
    now=datetime.datetime(2026,11,5,0,0,0)
    v=f.normalize_run_view(R(), now)
    print('VIEW', v['status'], v['normalized'])
    assert v['status']=='failed' and v['normalized'] is True
    exact=f.normalize_run_view(R(started_at=now-datetime.timedelta(seconds=1800)), now)
    print('EXACT', exact['normalized'])
    assert exact['normalized'] is False
    """).replace('@@BACKEND@@', str(BACKEND_ROOT))
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        good = _run_probe(probe, tmp)
        assert good.returncode == 0, (good.stdout, good.stderr)
        for old, new in [
            ('    if not is_stale:\n        return base', '    if True:\n        return base'),
            ('    is_stale = run.status == "running" and age is not None and age > stale_seconds',
             '    is_stale = run.status == "running" and age is not None and age >= stale_seconds'),
        ]:
            shadow = _mutant_root(tmp, {'app/api/files.py': (old, new)})
            bad = _run_probe(probe, tmp, shadow)
            assert bad.returncode != 0, (old, bad.stdout, bad.stderr)
            print('MUTATION_RED[normalization=' + old[:18].replace('\n', ' ') + ']')


def test_mutation_04_footer_raw_status():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        shadow = tmp / 'frontend'
        (shadow / 'src' / 'pages').mkdir(parents=True)
        src = FRONTEND_FILE.read_text(encoding='utf-8')
        assert 'data-run-normalized' in src
        mutated = src.replace('data-run-normalized', 'data-run-raw')
        (shadow / 'src' / 'pages' / 'FilesPage.tsx').write_text(mutated, encoding='utf-8')
        probe = textwrap.dedent(r"""
        from pathlib import Path
        p = Path(r'@@FRONT@@')
        src = p.read_text(encoding='utf-8')
        assert 'data-run-normalized' in src
        """).replace('@@FRONT@@', str(shadow / 'src' / 'pages' / 'FilesPage.tsx'))
        bad = _run_probe(probe, tmp)
        assert bad.returncode != 0, (bad.stdout, bad.stderr)
        print('MUTATION_RED[footer_raw_status]')


def test_mutation_05_check_health_db_gate_off():
    probe = textwrap.dedent(r"""
    import importlib.util, json, sys
    p = r'@@SCRIPT@@'
    spec = importlib.util.spec_from_file_location('vd_mutant', p)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    bad = {'status':'degraded','app':'Tridea','github_token_configured':False,
           'db':{'state':'degraded','why':'qc failed'}}
    good = {'status': 'ok', 'app': 'Tridea', 'ready': True, 'db': {'state': 'ok'}}
    m._get = lambda url, timeout=2.0: (200, json.dumps(good if url.endswith('/ready') else bad))
    result = m.check_health('http://test')
    print('RESULT', result)
    assert result[0] is False
    """).replace('@@SCRIPT@@', str(SCRIPT_FILE))
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        good = _run_probe(probe, tmp)
        assert good.returncode == 0, (good.stdout, good.stderr)
        shadow = tmp / 'shadow'; (shadow / 'scripts').mkdir(parents=True)
        src = SCRIPT_FILE.read_text(encoding='utf-8')
        old = '    if db_state not in {"ok", "unknown"}:\n        return False, f"db.state={db_state} why={db_why}"'
        assert old in src
        (shadow / 'scripts' / 'verify_native_deploy.py').write_text(src.replace(old, '    pass', 1), encoding='utf-8')
        probe_mut = probe.replace(str(SCRIPT_FILE), str(shadow / 'scripts' / 'verify_native_deploy.py'))
        bad = _run_probe(probe_mut, tmp)
        assert bad.returncode != 0, (bad.stdout, bad.stderr)
        print('MUTATION_RED[check_health_db_gate_off]')
