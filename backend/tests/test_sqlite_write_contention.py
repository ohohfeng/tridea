"""真实 DELETE SQLite + 注册 ASGI 路由：忙时原子失败、连接清理、无写请求重放。

每个子进程独立绑定 tempfile 库；不启动 lifespan/HTTP 服务，不读实际库或凭据。
health 场景在实际 quick_check VM 的 progress handler 内用事件保留读锁。
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parents[1]


def _worker(tmp_path, case):
    env = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR", "PATH") if name in os.environ}
    env.update(TRIDEA_DB_PATH=str(tmp_path / "synthetic.db"), PYTHONPATH=str(BACKEND),
               PYTHONDONTWRITEBYTECODE="1", TRIDEA_LOG_LEVEL="CRITICAL", TRIDEA_TOKEN="",
               OPENAI_API_KEY="", GITHUB_TOKEN="", TEMP=str(tmp_path), TMP=str(tmp_path),
               USERPROFILE=str(tmp_path), LOCALAPPDATA=str(tmp_path / "local"),
               DOCS_OUTPUT_DIR=str(tmp_path / "generated"))
    proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), case],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stdout[-8000:] + proc.stderr[-8000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("route", ["req", "task"])
@pytest.mark.parametrize("blocker", ["reader", "cursor", "health", "writer"])
@pytest.mark.parametrize("release", [False, True], ids=["timeout", "release"])
def test_registered_writes_are_atomic_and_pool_is_clean(tmp_path, route, blocker, release):
    result = _worker(tmp_path, f"{route}:{blocker}:{int(release)}")
    assert result["status"] == (201 if release else 503)
    assert result["cleanup_before_response"] is True
    assert result["next_request_clean"] is True


@pytest.mark.parametrize("blocker", ["reader", "writer"])
def test_settings_lock_reaches_shared_busy_response(tmp_path, blocker):
    result = _worker(tmp_path, f"settings:{blocker}:0")
    assert result["status"] == 503 and result["row_delta"]["schedule_config"] == 0


def test_activity_first_write_does_not_swallow_sqlite_busy(tmp_path):
    result = _worker(tmp_path, "note:writer:0")
    assert result["status"] == 503 and result["row_delta"]["activity_log"] == 0


def test_busy_after_successful_commit_keeps_rows_and_warns_to_check_result(tmp_path):
    result = _worker(tmp_path, "refresh")
    assert result["status"] == 503
    assert result["row_delta"] == {"requirement_entries": 1, "tasks": 0, "activity_log": 1, "schedule_config": 0}


def test_busy_handler_uses_sqlite_codes_and_preserves_other_errors(tmp_path):
    assert _worker(tmp_path, "classification")["statuses"] == [503, 503, 503, 503, 500, 500, 500]


def test_pool_reset_skips_unsafe_or_terminated_connections(tmp_path):
    assert _worker(tmp_path, "reset_guards")["rollback_counts"] == [0, 0, 1]


def test_failed_pool_reset_discards_dirty_connection_before_next_write(tmp_path):
    result = _worker(tmp_path, "reset_failure")
    assert result["reset_failure_invalidated"] is True
    assert result["row_delta"]["requirement_entries"] == 0
    assert result["next_request_clean"] is True


async def _exercise(case):
    import httpx
    from sqlalchemy import event, text
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session
    from app import database
    from app.api.tasks_ext import require_write_token
    from app.main import app
    from app.models.project import Project
    from app.models.task import Task
    from app.services import health_probe as hp

    path = Path(os.environ["TRIDEA_DB_PATH"]).resolve()
    assert path.parent == Path.cwd().resolve() and path.name == "synthetic.db"
    pid, tid = "synthetic-project", "synthetic-existing-task"
    drivers, adapters, trace, errors, checkouts, response_states = [], [], [], [], [], []
    reset_failure = case == "reset_failure"
    if reset_failure:
        case = "req:reader:0"
    reset_fault = {"seen": False}
    rollback_restore = None

    def raw_transaction(raw):
        try:
            return raw.in_transaction
        except (ValueError, sqlite3.ProgrammingError):
            return None  # 连接已被池作废并物理关闭。

    operation = threading.Event()
    busy_ms = 80
    active_word = "COMMIT"

    @event.listens_for(database.engine.sync_engine, "connect")
    def configure(connection, _record):
        adapters.append(connection)
        drivers.append(connection.driver_connection)
        def observed(sql):
            word = sql.strip().split(" ", 1)[0].upper()
            if word in {"BEGIN", "INSERT", "UPDATE", "COMMIT", "ROLLBACK"}:
                trace.append((word, time.monotonic()))
            if word == active_word:
                operation.set()
        connection.run_async(lambda raw: raw.set_trace_callback(observed))
        cursor = connection.cursor()
        cursor.execute(f"PRAGMA busy_timeout={busy_ms}")
        cursor.close()

    @event.listens_for(database.engine.sync_engine, "checkout")
    def checkout(connection, _record, _proxy):
        raw = connection.driver_connection
        checkouts.append((id(raw), raw.in_transaction))

    async def get_fixture_db():
        original = database.get_db()
        try:
            session = await anext(original)
            try:
                yield session
            except Exception as exc:
                original_error = getattr(exc, "orig", exc)
                errors.append({"code": getattr(original_error, "sqlite_errorcode", None),
                               "frames": [f"{Path(f.filename).name}:{f.lineno}:{f.name}"
                                          for f in traceback.extract_tb(exc.__traceback__)
                                          if "/app/" in f.filename.replace("\\", "/")]})
                raise
        finally:
            await original.aclose()

    async def no_auth():
        return "agent:contention-test"

    async def observe_response(scope, receive, send):
        async def observed_send(message):
            if message["type"] == "http.response.start":
                response_states.append([raw_transaction(raw) for raw in drivers])
            await send(message)
        await app(scope, receive, observed_send)

    app.dependency_overrides[database.get_db] = get_fixture_db
    app.dependency_overrides[require_write_token] = no_auth
    transport = httpx.ASGITransport(app=observe_response, raise_app_exceptions=False)
    busy_body = {"detail": "数据库繁忙，请先核对本次操作结果，再稍后重试", "code": "database_busy"}
    if case == "reset_guards":
        class Adapter:
            calls = 0
            def rollback(self):
                self.calls += 1
        adapter = Adapter()
        calls = []
        for terminate, safe in ((True, True), (False, False), (False, True)):
            database._rollback_sqlite_on_pool_reset(
                adapter, None, SimpleNamespace(terminate_only=terminate, asyncio_safe=safe, transaction_was_reset=True))
            calls.append(adapter.calls)
        assert calls == [0, 0, 1]
        print(json.dumps({"rollback_counts": calls}))
        return

    def counts():
        with sqlite3.connect(path, timeout=0.02) as connection:
            return {table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in ("requirement_entries", "tasks", "activity_log", "schedule_config")}

    async def request(client, route, label):
        if route == "req":
            return await client.post(f"/api/projects/{pid}/requirements", json={
                "verbatim": label, "source": "user-original", "r_id": label, "by": "agent:contention-test"})
        if route == "task":
            return await client.post("/api/tasks", json={
                "title": label, "project_id": pid, "source": "agent:contention-test"})
        if route == "note":
            return await client.post(f"/api/tasks/{tid}/note", json={"note": label, "by": "agent:contention-test"})
        return await client.put("/api/settings/schedule", json={"enabled": True, "search_engines": ["github"]})

    async with httpx.AsyncClient(transport=transport, base_url="http://fixture.invalid", trust_env=False) as client:
        if case == "classification":
            statuses = []
            for code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_BUSY_SNAPSHOT, sqlite3.SQLITE_LOCKED,
                         sqlite3.SQLITE_LOCKED_SHAREDCACHE, sqlite3.SQLITE_CORRUPT, None, "non-sqlite"):
                original_error = sqlite3.OperationalError("private SQL arguments must not leak")
                if isinstance(code, int):
                    original_error.sqlite_errorcode = code
                elif code == "non-sqlite":
                    original_error = RuntimeError("database is locked")
                async def broken_dependency():
                    raise OperationalError("sensitive SQL", {"private": "synthetic-only"}, original_error)
                    yield  # generator dependency; no actual session is opened
                app.dependency_overrides[database.get_db] = broken_dependency
                response = await request(client, "task", "classification")
                statuses.append(response.status_code)
                if response.status_code == 503:
                    assert response.json() == busy_body and response.headers["Retry-After"] == "1"
                else:
                    assert response.status_code == 500 and response.text == "Internal Server Error"
            await database.engine.dispose()
            print(json.dumps({"statuses": statuses}))
            return

        async with database.engine.begin() as connection:
            await connection.run_sync(database.Base.metadata.create_all)
            await connection.execute(text("CREATE TABLE contention_payload(id INTEGER PRIMARY KEY, payload TEXT)"))
        async with database.async_session() as session:
            session.add(Project(id=pid, name="Synthetic fixture", slug="synthetic-fixture"))
            if case.startswith("note:"):
                session.add(Task(id=tid, title="existing fixture task", project_id=pid, source="agent:contention-test"))
            await session.commit()
        with sqlite3.connect(path) as connection:
            assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
            connection.executemany("INSERT INTO contention_payload VALUES (?, ?)", ((i, "x" * 256) for i in range(4096)))
        before = counts()
        if reset_failure:
            adapter_type = type(adapters[0])
            rollback_restore = adapter_type.rollback
            def fail_once(adapter):
                if not reset_fault["seen"] and adapter.driver_connection.in_transaction:
                    reset_fault["seen"] = True
                    raise sqlite3.OperationalError("synthetic pool-reset rollback failure")
                return rollback_restore(adapter)
            adapter_type.rollback = fail_once
        trace.clear()
        checkouts.clear()
        response_states.clear()
        operation.clear()
        holder = cursor = thread = health_result = health_release = health_entered = None
        committed_reader = []
        hp_sqlite = hp.sqlite3

        if case == "refresh":
            # This event occurs AFTER the real DBAPI COMMIT. The following real
            # refresh SELECT then meets a separate EXCLUSIVE transaction.
            @event.listens_for(Session, "after_commit")
            def lock_after_commit(_session):
                connection = sqlite3.connect(path, timeout=0.1)
                connection.execute("BEGIN EXCLUSIVE")
                committed_reader.append(connection)
            route, blocker, release = "req", "refresh", False
        else:
            route, blocker, raw_release = case.split(":")
            release = raw_release == "1"
            active_word = "INSERT" if blocker == "writer" else "COMMIT"
            if blocker in {"reader", "cursor", "writer"}:
                holder = sqlite3.connect(path, timeout=0.1)
                if blocker == "reader":
                    holder.execute("BEGIN")
                    holder.execute("SELECT id FROM projects").fetchall()
                elif blocker == "cursor":
                    cursor = holder.execute("SELECT payload FROM contention_payload")
                    assert cursor.fetchone() is not None
                else:
                    holder.execute("BEGIN IMMEDIATE")
                    holder.execute("UPDATE contention_payload SET payload=payload WHERE id=1")
            elif blocker == "health":
                health_release, health_entered = threading.Event(), threading.Event()
                health_result, health_sql = [], []
                real_connect = sqlite3.connect

                class FencedConnection(sqlite3.Connection):
                    def set_progress_handler(self, callback, n):
                        def progress():
                            if health_sql[-1].lower() == "pragma quick_check" and not health_entered.is_set():
                                health_entered.set()
                                assert health_release.wait(3), "quick_check fence timed out"
                            return callback()
                        super().set_progress_handler(progress, n)

                def connect(*args, **kwargs):
                    connection = real_connect(*args, factory=FencedConnection, **kwargs)
                    connection.set_trace_callback(health_sql.append)
                    return connection

                hp.sqlite3 = SimpleNamespace(connect=connect, Error=sqlite3.Error,
                                             SQLITE_CORRUPT=sqlite3.SQLITE_CORRUPT, SQLITE_NOTADB=sqlite3.SQLITE_NOTADB)
                def probe():
                    health_result.append(hp.sql_probe(path, threading.Event(), integrity=True, timeout=1.0))
                thread = threading.Thread(target=probe, name="synthetic-health")
                thread.start()
                assert await asyncio.to_thread(health_entered.wait, 3), "real quick_check did not acquire its read lock"

        def release_holder():
            if cursor is not None:
                cursor.close()
            if holder is not None:
                holder.rollback()
            if health_release is not None:
                health_release.set()
            for connection in committed_reader:
                connection.rollback()
                connection.close()
            committed_reader.clear()

        async def release_at_operation():
            assert await asyncio.to_thread(operation.wait, 3), "expected SQLite operation not reached"
            release_holder()

        releaser = asyncio.create_task(release_at_operation()) if release else None
        started = time.monotonic()
        try:
            response = await request(client, route, "single-attempt")
            elapsed_ms = (time.monotonic() - started) * 1000
            if releaser is not None:
                await releaser
        finally:
            release_holder()
            if holder is not None:
                holder.close()
            if thread is not None:
                await asyncio.to_thread(thread.join, 3)
                assert not thread.is_alive()
                assert health_entered.is_set() and "PRAGMA quick_check" in health_sql and health_result
            hp.sqlite3 = hp_sqlite

        # No manual rollback here: the real dependency and engine reset must have
        # cleaned SQLite BEFORE the first HTTP response started.
        words = [word for word, _when in trace]
        clean = bool(response_states) and not any(response_states[0])
        assert clean, {"response_start": response_states, "trace": words, "errors": errors}
        after = counts()
        delta = {key: after[key] - before[key] for key in before}
        expected = dict.fromkeys(before, 0)
        failed = not release and blocker != "refresh"
        if not failed:
            if route in {"req", "task", "settings"}:
                expected[{"req": "requirement_entries", "task": "tasks", "settings": "schedule_config"}[route]] = 1
            expected["activity_log"] = 1
        assert delta == expected, delta
        if response.status_code == 503:
            assert response.json() == busy_body and response.headers["Retry-After"] == "1"
        assert response.status_code == (201 if release and route in {"req", "task"} else 503)
        if failed:
            assert errors[-1]["code"] == sqlite3.SQLITE_BUSY, errors
            assert ("COMMIT" in words) == (blocker != "writer"), words
            if reset_failure:
                assert reset_fault["seen"] and raw_transaction(drivers[0]) is None
            else:
                assert "ROLLBACK" in words, words
            # The following distinct request must reuse the SAME clean physical
            # connection, or a new connection if reset failed and invalidated it.
            original_driver = checkouts[0][0]
            checkouts.clear()
            recovery = await request(client, "task", "a-different-request")
            assert recovery.status_code == 201, recovery.text
            if reset_failure:
                assert checkouts[0][0] != original_driver and checkouts[0][1] is False, checkouts
            else:
                assert checkouts[0] == (original_driver, False), checkouts
            recovered = counts()
            assert recovered == {**before, "tasks": before["tasks"] + 1, "activity_log": before["activity_log"] + 1}, recovered
        await database.engine.dispose()
        if rollback_restore is not None:
            adapter_type.rollback = rollback_restore
        app.dependency_overrides.clear()
        print(json.dumps({"status": response.status_code, "row_delta": delta, "cleanup_before_response": clean,
                          "reset_failure_invalidated": reset_fault["seen"] and raw_transaction(drivers[0]) is None,
                          "next_request_clean": True, "request_ms": round(elapsed_ms, 2), "trace": words,
                          "errors": errors}, ensure_ascii=True))


if __name__ == "__main__":
    asyncio.run(_exercise(sys.argv[1]))
