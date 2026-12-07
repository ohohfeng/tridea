"""H：只用合成数据库验证健康契约与启动消费者。"""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from app.services import health_probe as hp
from app.services.health_probe import HealthProbe

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "health.db"
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE fixture(value TEXT)")
        con.execute("INSERT INTO fixture VALUES ('synthetic')")
    return path


def initialized_probe(db):
    probe = HealthProbe(lambda: db)
    probe._initialized = True
    probe.refresh()
    return probe


def test_integrity_online_check_can_be_disabled(db, monkeypatch):
    """大库关闭在线 quick_check：不发起全库校验，也不把「未校验」说成 ok。"""
    calls = []
    original = hp.sql_probe

    def spy(path, stop, *, integrity, timeout):
        calls.append(integrity)
        return original(path, stop, integrity=integrity, timeout=timeout)

    monkeypatch.setattr(hp, "sql_probe", spy)
    monkeypatch.setenv("TRIDEA_INTEGRITY_CHECK", "off")
    probe = HealthProbe(lambda: db)
    probe._initialized = True
    probe.refresh()
    state = probe.diagnostics(db, "win32")
    assert calls == [False], "disabled 模式不许发起 quick_check"
    assert state["quick_check"] == "disabled" and state["integrity_check"] == "disabled"
    assert state["integrity_in_progress"] is False
    assert state["state"] == "ok" and "未做全库校验" in state["why"]
    assert probe.readiness(db, "win32")["state"] == "ok"


def test_health_routes_are_separate_and_legacy_keys_preserved(db, monkeypatch):
    import app.main as main
    probe = HealthProbe(lambda: db)
    monkeypatch.setattr(main, "_health_probe", probe)
    monkeypatch.setattr(main, "_db_path", lambda: db)
    monkeypatch.setattr(main, "_db_platform", lambda: "win32")
    monkeypatch.setattr(main, "DB_LIVENESS_PLATFORM", "")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://fixture") as client:
            live = await client.get("/api/health/live")
            assert live.status_code == 200
            assert live.json() == {"app": "Tridea", "status": "ok", "alive": True}
            unknown = await client.get("/api/health/ready")
            assert unknown.status_code == 503 and unknown.json()["ready"] is False
            probe._initialized = True
            probe.refresh()
            ready = await client.get("/api/health/ready")
            assert ready.status_code == 200 and ready.json()["ready"] is True
            legacy = await client.get("/api/health")
            payload = legacy.json()
            assert legacy.status_code == 200
            assert set(payload) == {"app", "status", "db", "github_token_configured"}
            assert payload["status"] == payload["db"]["state"] == "ok"
            assert payload["github_token_configured"] is False
            db.write_bytes(b"")
            assert (await client.get("/api/health/live")).status_code == 200
            bad = await client.get("/api/health/ready")
            assert bad.status_code == 503 and bad.json()["db"]["state"] == "truncated"
            assert (await client.get("/api/health")).json()["status"] == "truncated"
    asyncio.run(exercise())


def test_readiness_and_diagnostics_do_not_write(db):
    before = (hashlib.sha256(db.read_bytes()).hexdigest(), db.stat().st_mtime_ns)
    probe = initialized_probe(db)
    assert probe.readiness(db, "win32")["state"] == "ok"
    diagnostic = probe.diagnostics(db, "win32")
    assert diagnostic["state"] == "ok" and diagnostic["quick_check"] == "ok"
    assert diagnostic["checked_at"] and diagnostic["stale"] is False
    assert (hashlib.sha256(db.read_bytes()).hexdigest(), db.stat().st_mtime_ns) == before


def test_read_identity_and_diagnostic_metadata_have_separate_freshness(db):
    probe = initialized_probe(db)
    previous = probe.diagnostics(db, "win32")["checked_at"]
    probe._integrity["monotonic"] -= 61
    stale = probe.diagnostics(db, "win32")
    assert stale["state"] == "unknown" and stale["stale"] is True and stale["checked_at"] == previous
    with sqlite3.connect(db) as con:
        con.execute("INSERT INTO fixture VALUES ('regular write')")
    assert probe.readiness(db, "win32")["state"] == "ok"
    assert probe.diagnostics(db, "win32")["state"] == "unknown"
    probe._integrity_retry_at = 0
    probe.refresh()
    assert probe.readiness(db, "win32")["state"] == "ok"
    assert probe.diagnostics(db, "win32")["state"] == "ok"
    probe._read["monotonic"] -= 16
    assert probe.readiness(db, "win32")["state"] == "unknown"


def test_empty_schema_read_is_not_readiness(tmp_path):
    empty = tmp_path / "empty.db"
    with sqlite3.connect(empty) as con:
        con.execute("PRAGMA user_version=1")
    assert empty.stat().st_size > 0
    probe = HealthProbe(lambda: empty)
    probe._initialized = True
    probe.refresh()
    assert probe.readiness(empty, "win32")["state"] == "unknown"


def test_corrupt_missing_and_locked_reads_fail_closed(db):
    probe = initialized_probe(db)
    db.write_bytes(b"SQLite format 3\x00" + b"\x99" * 20000)
    probe.refresh()
    assert probe.readiness(db, "win32")["state"] == "degraded"
    assert probe.diagnostics(db, "win32")["state"] == "degraded"
    missing = db.with_name("gone.db")
    probe.path = lambda: missing
    probe.refresh()
    assert probe.readiness(missing, "win32")["state"] == "unknown"
    assert probe.diagnostics(missing, "win32")["state"] == "unknown"


def test_exclusive_lock_read_fails_bounded_then_recovers(db):
    probe = initialized_probe(db)
    with sqlite3.connect(db) as con:
        con.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        probe.refresh()
        assert time.monotonic() - started < 0.7
        assert probe.readiness(db, "win32")["state"] == "unknown"
        con.rollback()
    probe.refresh()
    assert probe.readiness(db, "win32")["state"] == "ok"


def test_one_checker_slow_polling_and_shutdown_are_bounded(db, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = hp.sql_probe
    calls = []
    def slow(path, stop, *, integrity, timeout):
        if integrity:
            calls.append(threading.get_ident())
            entered.set()
            while not release.wait(0.005) and not stop.is_set():
                pass
        return original(path, stop, integrity=integrity, timeout=timeout)
    monkeypatch.setattr(hp, "sql_probe", slow)
    probe = HealthProbe(lambda: db)
    try:
        assert probe.start() is True and entered.wait(1)
        assert probe.start() is False
        started = time.monotonic()
        for _ in range(100):
            assert probe.readiness(db, "win32")["state"] == "ok"
            state = probe.diagnostics(db, "win32")
            assert state["state"] == "unknown" and state["integrity_in_progress"] is True
        assert time.monotonic() - started < 0.5
        assert len(calls) == 1
        assert len([t for t in threading.enumerate() if t.name == "tridea-health-checker"]) == 1
    finally:
        assert probe.stop(timeout=0.5)
        release.set()
    assert probe.readiness(db, "win32")["state"] == "unknown"


def test_wake_throttle_does_not_extend_integrity_retry_and_recovers_clock_regression(db, monkeypatch):
    probe = initialized_probe(db)
    calls = []
    original = hp.sql_probe
    def counted(path, stop, *, integrity, timeout):
        calls.append(integrity)
        return original(path, stop, integrity=integrity, timeout=timeout)
    monkeypatch.setattr(hp, "sql_probe", counted)
    clock = {"now": 1000.0}
    monkeypatch.setattr(hp.time, "monotonic", lambda: clock["now"])
    probe._integrity_retry_at = 1005.0
    probe._last_wake_at = None
    for poll in range(10):
        clock["now"] = 1000.0 + poll * 0.5
        probe._wake.clear()
        probe._wake_checker()
        assert probe._integrity_retry_at == 1005.0
    assert calls == []
    probe._integrity.clear()
    probe._read.clear()
    clock["now"] = 1005.0
    probe.refresh()
    assert calls == [False, True], calls

    probe._integrity_retry_at = 1200.0
    probe._last_wake_at = 1100.0
    clock["now"] = 1099.0  # injected backwards movement must not postpone wake forever
    probe._wake.clear()
    probe._wake_checker()
    assert probe._wake.is_set()
    assert probe._integrity_retry_at == 0.0


def test_same_inode_write_during_slow_check_keeps_ready_without_retry_storm(db, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = hp.sql_probe
    calls = []
    def slow_scan(path, stop, *, integrity, timeout):
        if integrity:
            calls.append(1)
            entered.set()
            release.wait(1.0)
        return original(path, stop, integrity=integrity, timeout=timeout)
    monkeypatch.setattr(hp, "sql_probe", slow_scan)
    probe = HealthProbe(lambda: db)
    try:
        assert probe.start() is True and entered.wait(1)
        with sqlite3.connect(db) as con:
            con.execute("INSERT INTO fixture VALUES ('routine write')")
        for _ in range(100):
            assert probe.readiness(db, "win32")["state"] == "ok"
            state = probe.diagnostics(db, "win32")
            assert state["state"] == "unknown" and state["integrity_in_progress"] is True
        assert len(calls) == 1
    finally:
        release.set()
        assert probe.stop(timeout=1.5)
    assert probe.diagnostics(db, "win32")["state"] == "unknown"
    assert len(calls) == 1


def test_sql_vm_deadline_interrupts_and_closes_connection(db, monkeypatch):
    real_connect, closed = sqlite3.connect, []
    class SlowConnection:
        def __init__(self, *args, **kwargs): self.connection = real_connect(*args, **kwargs)
        def set_progress_handler(self, *args): self.connection.set_progress_handler(*args)
        def execute(self, sql):
            if sql == "PRAGMA quick_check":
                sql = "WITH RECURSIVE slow(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM slow WHERE n < 1000000000) SELECT sum(n) FROM slow"
            return self.connection.execute(sql)
        def close(self):
            self.connection.close()
            closed.append(1)
    monkeypatch.setattr(hp.sqlite3, "connect", SlowConnection)
    started = time.monotonic()
    for _ in range(3):
        state, detail, duration = hp.sql_probe(db, threading.Event(), integrity=True, timeout=0.03)
        assert state == "unknown" and "interrupted" in detail and duration < 250
    assert time.monotonic() - started < 0.7 and len(closed) == 3


def test_linux_liveness_cannot_be_fooled_by_checker_fd_after_replacement(tmp_path, monkeypatch):
    import app.main as main
    db, replacement = tmp_path / "engine.db", tmp_path / "replacement.db"
    with sqlite3.connect(db) as con: con.execute("CREATE TABLE old(value)")
    with sqlite3.connect(replacement) as con: con.execute("CREATE TABLE new(value)")
    old_stat, new_stat = db.stat(), replacement.stat()
    monkeypatch.setattr(main, "_ENGINE_DB_IDENTITIES", {(old_stat.st_dev, old_stat.st_ino)})
    fake_fd = str(tmp_path / "checker-fd")
    monkeypatch.setattr(main, "_proc_fd_paths", lambda: [fake_fd])
    real_readlink, real_stat = os.readlink, os.stat
    monkeypatch.setattr(os, "readlink", lambda fd: str(db) if fd == fake_fd else real_readlink(fd))
    def stat(path, *args, **kwargs):
        return new_stat if str(path) in {str(db), fake_fd} else real_stat(path, *args, **kwargs)
    monkeypatch.setattr(os, "stat", stat)
    result = main._linux_liveness(db)
    assert result["state"] == "replaced" and result["size_bytes"] > 0


def test_isolated_uvicorn_real_lifespan_and_health_endpoints(tmp_path):
    root = tmp_path.resolve()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = os.environ.copy()
    env.pop("TRIDEA_FRONTEND_DIST", None)
    env.update({
        "TRIDEA_DB_PATH": str(root / "synthetic.db"),
        "TRIDEA_FILE_SCAN_BASE": str(root / "files"),
        "DOCS_OUTPUT_DIR": str(root / "generated"),
        "LOCALAPPDATA": str(root / "localapp"), "USERPROFILE": str(root / "profile"),
        "HOME": str(root / "home"), "TEMP": str(root / "temp"), "TMP": str(root / "temp"),
        "PYTHONPATH": str(BACKEND), "TRIDEA_TOKEN": "", "GITHUB_TOKEN": "", "GH_TOKEN": "",
        "OPENAI_API_KEY": "", "ANTHROPIC_API_KEY": "", "PYTHONDONTWRITEBYTECODE": "1",
    })
    root.mkdir(parents=True, exist_ok=True)
    log_path = root / "uvicorn.log"
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
            cwd=BACKEND, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        base, live, ready, diagnostic = f"http://127.0.0.1:{port}", None, None, None
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise AssertionError(log_path.read_text(encoding="utf-8", errors="replace")[-1200:])
                try:
                    live = httpx.get(base + "/api/health/live", timeout=2, trust_env=False)
                    ready = httpx.get(base + "/api/health/ready", timeout=2, trust_env=False)
                    if live.status_code == 200 and ready.status_code == 200:
                        diagnostic = httpx.get(base + "/api/health", timeout=2, trust_env=False)
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
            assert live is not None and live.status_code == 200 and live.json()["app"] == "Tridea"
            assert ready is not None and ready.status_code == 200 and ready.json()["ready"] is True
            assert diagnostic is not None and diagnostic.status_code == 200
            payload = diagnostic.json()
            assert set(payload) == {"status", "app", "db", "github_token_configured"}
            assert payload["status"] == payload["db"]["state"]
        finally:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        assert process.returncode is not None
    assert (root / "synthetic.db").is_file() and log_path.stat().st_size > 0


def test_shared_parser_rejects_nested_decoys_and_malformed_payloads():
    spec = importlib.util.spec_from_file_location("health_parser_run_app", BACKEND / "run_app.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    assert module.health_response_result(200, {"app": "Tridea", "status": "ok", "alive": True}, ready=False)["ok"]
    good_ready = {"app": "Tridea", "status": "ok", "ready": True, "db": {"state": "ok"}}
    assert module.health_response_result(200, good_ready, ready=True)["ok"]
    invalid = [
        {"status": "ok", "alive": True, "nested": {"app": "Tridea"}},
        {"app": "Wrong", "status": "ok", "alive": True, "nested": {"app": "Tridea"}},
        {"app": "Tridea", "status": "ok", "nested": {"alive": True}},
        {"app": "Tridea", "status": "ok", "ready": False, "db": {"state": "ok", "nested": {"ready": True}}},
        {"app": "Tridea", "status": "ok", "ready": True, "db": {"state": "unknown", "nested": {"state": "ok"}}},
        None,
    ]
    for payload in invalid:
        assert module.health_response_result(200, payload, ready=False)["ok"] is False
        assert module.health_response_result(200, payload, ready=True)["ok"] is False
    assert module.health_response_result(503, good_ready, ready=True)["ok"] is False


def test_verify_get_timeout_covers_a_trickling_body(tmp_path):
    spec = importlib.util.spec_from_file_location("health_verify_stream", BACKEND / "scripts" / "verify_native_deploy.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    closed = threading.Event()
    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"first":'
            await asyncio.sleep(0.25)
            yield b'"second"}'
        async def aclose(self):
            closed.set()
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, stream=SlowBody()))
    started = time.monotonic()
    code, body = module._get("http://fixture/slow", timeout=0.05, transport=transport)
    elapsed = time.monotonic() - started
    assert code == 0 and "Timeout" in body, (code, body)
    assert elapsed < 0.2, elapsed
    assert closed.is_set()


def test_native_entrypoint_reuses_identity_and_rejects_foreign_listener(monkeypatch):
    spec = importlib.util.spec_from_file_location("health_probe_run_app", BACKEND / "run_app.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    calls = []
    monkeypatch.setattr(module, "probe_backend", lambda url, *, ready, timeout: (True, "fixture"))
    module.ensure_server("http://127.0.0.1:1", lambda: calls.append("start"), timeout=3)
    assert calls == []
    class OccupiedSocket:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def settimeout(self, timeout): assert 0 < timeout <= 2
        def connect_ex(self, address): return 0
    monkeypatch.setattr(socket, "socket", OccupiedSocket)
    monkeypatch.setattr(module, "probe_backend", lambda url, *, ready, timeout: (False, "unknown identity"))
    with pytest.raises(RuntimeError, match="identity is unconfirmed"):
        module.ensure_server("http://127.0.0.1:1", lambda: calls.append("start"), timeout=3)
    assert calls == []


def test_launcher_consumers_use_bounded_structural_health_contract():
    native = (REPO / "启动tridea（原生）.vbs").read_text(encoding="utf-8")
    container = (REPO / "启动tridea（容器+挂件）.vbs").read_text(encoding="utf-8")
    deploy = (REPO / "scripts/deploy.sh").read_text(encoding="utf-8")
    docker = (REPO / "Dockerfile").read_text(encoding="utf-8")
    widget = (REPO / "widget/src/api.ts").read_text(encoding="utf-8")
    assert '" --health-probe ready "' in native
    assert '" --health-probe live "' in native
    assert "run_app.py" in native and "--timeout 1" in native
    assert "taskkill" not in native and "Function KillPort" not in native and "New RegExp" not in native
    assert "Function PortListening(p)" in native and "backend remains alive" in native
    assert "ElapsedSince(probeStarted) < attempt" in native
    assert "powershell.exe -NoProfile -NonInteractive -Command" in container
    assert "ConvertFrom-Json" in container and "/api/health/ready" in container
    for field in ("$j.app -is [string] -and $j.app -ceq 'Tridea'", "$j.status -is [string] -and $j.status -ceq 'ok'",
                  "$j.ready -is [bool] -and $j.ready -eq $true", "$j.db -is [System.Management.Automation.PSCustomObject]",
                  "$j.db.state -is [string] -and $j.db.state -ceq 'ok'"):
        assert field in container
    assert "$handler.UseProxy=$false" in container
    assert "CancelAfter(1500)" in container and "ElapsedSince(probeStarted) < attempt" in container
    assert "New RegExp" not in container and "taskkill" not in container
    assert container.index("If Not ok Then") < container.index('sh.Run """" & electron')
    assert "/api/health/ready" in deploy and "timeout=90" in deploy
    assert "/api/health/ready" in docker and "timeout=2" in docker
    assert "'/api/health/ready'" in widget and "setTimeout(() => controller.abort(), 2000)" in widget


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell JSON contract")
def test_container_powershell_json_predicate_rejects_nested_decoys_without_running_vbs():
    import base64
    import shutil
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    assert powershell, "Windows launcher requires Windows PowerShell"
    source = (REPO / "启动tridea（容器+挂件）.vbs").read_text(encoding="utf-8")
    import re
    predicate_source = re.search(r"Function ReadyPredicate\(\)(.*?)End Function", source, re.S).group(1)
    predicate = "".join(value.replace('""', '"') for value in re.findall(r'"((?:[^"\n]|"")*)"', predicate_source))
    assert "$j.app -is [string] -and $j.app -ceq 'Tridea'" in source
    assert "$j.ready -is [bool] -and $j.ready -eq $true" in source
    payloads = [
        json.dumps({"app": "Tridea", "status": "ok", "ready": True, "db": {"state": "ok"}}),
        json.dumps([{"app": "Tridea", "status": "ok", "ready": True, "db": {"state": "ok"}}]),
        json.dumps({"app": ["Tridea"], "status": "ok", "ready": True, "db": {"state": "ok"}}),
        json.dumps({"app": "Other", "status": "ok", "ready": True, "db": {"state": "ok", "nested": {"app": "Tridea"}}}),
        json.dumps({"app": "Tridea", "status": ["ok"], "ready": True, "db": {"state": "ok"}}),
        json.dumps({"app": "Tridea", "status": "ok", "ready": [True], "db": {"state": "ok"}}),
        json.dumps({"app": "Tridea", "status": "ok", "ready": True, "db": [{"state": "ok"}]}),
        json.dumps({"app": "Tridea", "status": "ok", "ready": True, "db": {"state": True}}),
        json.dumps({"app": "Tridea", "status": "ok", "ready": True, "db": {"state": "unknown", "nested": {"state": "ok"}}}),
        "{malformed-json",
    ]
    encoded = [base64.b64encode(item.encode()).decode() for item in payloads]
    powershell_array = ",".join("'" + item + "'" for item in encoded)
    script = ("$values=@(" + powershell_array + ");foreach($v in $values){" +
              "$body=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($v));" +
              "try{$j=ConvertFrom-Json -InputObject $body;" +
              "if(" + predicate + "){'PASS'}else{'FAIL'}}catch{'FAIL'}}")
    result = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, timeout=8)
    assert result.returncode == 0, result.stderr
    outcomes = [line.strip() for line in result.stdout.splitlines() if line.strip() in {"PASS", "FAIL"}]
    assert outcomes == ["PASS"] + ["FAIL"] * 9, result.stdout


def test_verify_native_deploy_uses_isolated_dist_candidate(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("health_probe_verify_native", BACKEND / "scripts" / "verify_native_deploy.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    candidate = tmp_path / "dist-candidate"
    source = tmp_path / "src" / "page.tsx"
    candidate.mkdir()
    source.parent.mkdir()
    index = candidate / "index.html"
    index.write_text("<html>synthetic</html>", encoding="utf-8")
    source.write_text("export const synthetic = true", encoding="utf-8")
    monkeypatch.setattr(module, "SRC", source.parent)
    os.utime(source, (200, 200))
    os.utime(index, (201, 201))
    assert module.check_dist_fresh(candidate)[0] is True
    os.utime(index, (199, 199))
    ok, detail = module.check_dist_fresh(candidate)
    assert ok is False and "STALE" in detail
