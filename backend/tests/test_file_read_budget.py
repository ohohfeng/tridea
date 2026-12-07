"""SQLite VM budget behavior through the real files router and get_db generator.

The engine is always backed by a disposable pytest database. SQL work used to
exercise the budget is injected as a recursive SQLite CTE, not a Python UDF.
"""
from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import datetime

import httpx
import aiosqlite
import pytest
from fastapi import FastAPI
from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.database as database
import app.models  # noqa: F401 - register the complete test schema
from app.api import files
from app.database import Base
from app.models.file_scan import FileEntry, FileLocation


pytestmark = pytest.mark.anyio


async def _app_with_real_get_db(engine, monkeypatch, tmp_path):
    """Use get_db itself, with only its module-level session factory isolated."""
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", sessions)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("CREATE TABLE fixture_writer(value INTEGER NOT NULL)"))
        await conn.execute(text("INSERT INTO fixture_writer VALUES (0)"))

    async with sessions() as db:
        entry = FileEntry(
            id="entry-budget", sha256="a" * 64, size=4, ext=".txt",
            category="文档", content_text="body", is_text=True,
            content_bytes=4, truncated=False,
        )
        db.add(entry)
        await db.flush()
        db.add(FileLocation(
            id="location-budget", file_entry_id=entry.id,
            host_path="E:/fixture/budget.txt", rel_path="budget.txt",
            size=4, mtime=1_700_000_000.0, ctime=0.0,
            st_dev="fixture", st_ino="budget",
            first_seen=datetime(2026, 12, 1), last_seen=datetime(2026, 12, 4),
            status="indexed", origin_kind="user_file",
        ))
        await db.commit()

    app = FastAPI()
    app.include_router(files.router)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://fixture",
    )
    return sessions, client


def _add_native_vm_work(engine, route: str):
    """Append finite native SQLite VM work to the selected real route's read SQL."""
    markers = {
        "/api/files": ("count(file_locations.id)", " AND "),
        "/api/files/tree": ("group by file_entries.category", " HAVING "),
        "/api/files/queue": (
            "sum(case when e.content_text is null then 1 else 0 end)", " AND ",
        ),
    }
    marker, insertion = markers[route]
    @event.listens_for(engine.sync_engine, "before_cursor_execute", retval=True)
    def inject_recursive_cte(conn, cursor, statement, params, context, executemany):
        if marker not in statement.lower():
            return statement, params
        statement += insertion + (
            "(WITH RECURSIVE work(x) AS (VALUES(1) "
            "UNION ALL SELECT x+1 FROM work WHERE x<5000000) "
            "SELECT sum(x) FROM work)>0"
        )
        return statement, params

    return inject_recursive_cte


def _independent_writer(db_path):
    conn = sqlite3.connect(db_path, timeout=0.1)
    try:
        conn.execute("UPDATE fixture_writer SET value=value+1")
        conn.commit()
        return "committed"
    except sqlite3.Error as exc:
        conn.rollback()
        if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in (
            sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
        ):
            return "busy"
        raise
    finally:
        conn.close()


@pytest.fixture
def handler_observer(monkeypatch):
    """Observe public driver calls while still executing real SQLite callbacks."""
    original = aiosqlite.Connection.set_progress_handler
    state = {"installed": set(), "callbacks": 0, "clears": 0, "listeners": []}
    original_listen = event.listen

    def observe_listener(target, identifier, listener, *args, **kwargs):
        original_listen(target, identifier, listener, *args, **kwargs)
        if identifier == "before_cursor_execute" and isinstance(target, Connection):
            state["listeners"].append((target, listener))

    async def observed(driver, callback, instructions):
        if callback is None:
            await original(driver, None, instructions)
            state["installed"].discard(id(driver))
            state["clears"] += 1
            return

        def counted():
            state["callbacks"] += 1
            return callback()

        await original(driver, counted, instructions)
        state["installed"].add(id(driver))

    monkeypatch.setattr(aiosqlite.Connection, "set_progress_handler", observed)
    monkeypatch.setattr(event, "listen", observe_listener)
    return state


@pytest.mark.parametrize("route", ["/api/files", "/api/files/tree", "/api/files/queue"])
async def test_native_vm_over_budget_returns_504_and_releases_connection(
    route, tmp_path, monkeypatch, handler_observer,
):
    """Each specified files route interrupts an over-budget SELECT and recovers."""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'read-budget.db').as_posix()}",
        pool_size=1, max_overflow=0, pool_timeout=0.05,
    )
    sessions, client = await _app_with_real_get_db(engine, monkeypatch, tmp_path)
    capture = _add_native_vm_work(engine, route)
    checkins = []

    @event.listens_for(engine.sync_engine, "checkin")
    def check_clean(conn, record):
        if conn is not None:
            checkins.append(id(conn.driver_connection) not in handler_observer["installed"])

    # This is the test-only accelerated budget. The production default is fixed.
    monkeypatch.setattr(files, "FILE_READ_VM_BUDGET_SECONDS", 0.05, raising=False)
    try:
        response = await client.get(route, params={"limit": 10} if route.endswith("queue") else None)

        assert response.status_code == 504, response.text
        assert response.json()["detail"]["error"] == "file_read_timeout"
        assert handler_observer["callbacks"] > 0
        assert handler_observer["clears"] == 1
        assert len(handler_observer["listeners"]) == 1
        assert all(
            not event.contains(connection, "before_cursor_execute", listener)
            for connection, listener in handler_observer["listeners"]
        )
        assert checkins == [True]
        assert engine.pool.checkedout() == 0
        assert _independent_writer(tmp_path / "read-budget.db") == "committed"

        # Reusing the one pooled connection must not inherit an expired callback.
        runs = await client.get("/api/files/runs", params={"limit": 1})
        assert runs.status_code == 200, runs.text
        callbacks_before_reuse = handler_observer["callbacks"]
        async with sessions() as db:
            # If the expired callback remained installed, this native VM query
            # would be interrupted immediately instead of returning its literal sum.
            value = await db.scalar(text(
                "WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL "
                "SELECT x+1 FROM n WHERE x<5000) SELECT sum(x) FROM n"
            ))
        assert value == 12_502_500
        assert handler_observer["callbacks"] == callbacks_before_reuse
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
        await client.aclose()
        await engine.dispose()


async def test_files_read_budget_preserves_get_db_dependency_override(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'override.db').as_posix()}")
    sessions, client = await _app_with_real_get_db(engine, monkeypatch, tmp_path)
    app = client._transport.app

    async def isolated_override():
        async with sessions() as db:
            yield db

    app.dependency_overrides[files.get_db] = isolated_override
    try:
        response = await client.get("/api/files", params={"limit": 10})
        assert response.status_code == 200, response.text
        assert set(response.json()) == {"total", "limit", "offset", "items"}
        assert response.json()["total"] == 1
        spec = app.openapi()["paths"]
        file_params = spec["/api/files"]["get"]["parameters"]
        queue_params = spec["/api/files/queue"]["get"]["parameters"]
        assert [item["name"] for item in file_params] == [
            "status", "category", "limit", "offset", "host_path",
        ]
        assert [item["name"] for item in queue_params] == ["limit"]
        assert spec["/api/files/tree"]["get"].get("parameters", []) == []
    finally:
        await client.aclose()
        await engine.dispose()


@pytest.mark.parametrize("pool_saturated", [False, True], ids=["free", "held"])
@pytest.mark.parametrize("path,query", [
    ("/api/files", "limit=0"),
    ("/api/files", "offset=-1"),
    ("/api/files/queue", "limit=0"),
    ("/api/files/queue", "limit=nope"),
    ("/api/files", "host_path=relative.txt"),
    pytest.param(
        "/api/files", "&".join(["host_path=E:/fixture/path.txt"] * 201),
        id="too-many-host-paths",
    ),
])
async def test_invalid_typed_query_stays_422_when_pool_is_saturated(
    path, query, pool_saturated, tmp_path, monkeypatch,
):
    """Invalid requests never check out a connection, whether free or held."""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'invalid-query.db').as_posix()}",
        pool_size=1, max_overflow=0, pool_timeout=0.01,
    )
    _, client = await _app_with_real_get_db(engine, monkeypatch, tmp_path)
    checkouts = 0

    @event.listens_for(engine.sync_engine, "checkout")
    def count_checkouts(conn, record, proxy):
        nonlocal checkouts
        checkouts += 1

    try:
        holder = await engine.connect() if pool_saturated else None
        try:
            if holder is not None:
                await holder.exec_driver_sql("SELECT 1")
            checkouts_before_request = checkouts
            response = await client.get(path + "?" + query)
            assert response.status_code == 422, response.text
            assert engine.pool.checkedout() == int(pool_saturated)
            assert checkouts == checkouts_before_request
            unknown = await client.get(path + "?unknown_probe=1")
            assert unknown.status_code == 422, unknown.text
            assert checkouts == checkouts_before_request
        finally:
            if holder is not None:
                await holder.close()
        assert engine.pool.checkedout() == 0
    finally:
        await client.aclose()
        await engine.dispose()


async def test_cancelled_read_releases_pool_and_writer(tmp_path, monkeypatch, handler_observer):
    """Task cancellation interrupts/invalidate-cleans the real in-flight VM read."""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'cancel.db').as_posix()}",
        pool_size=1, max_overflow=0, pool_timeout=0.05,
    )
    sessions, client = await _app_with_real_get_db(engine, monkeypatch, tmp_path)
    _add_native_vm_work(engine, "/api/files")
    entered = threading.Event()
    errors = []
    original_handler = aiosqlite.Connection.set_progress_handler

    async def observe_vm(driver, callback, instructions):
        if callback is None:
            return await original_handler(driver, None, instructions)

        def progress():
            entered.set()
            return callback()

        await original_handler(driver, progress, instructions)

    monkeypatch.setattr(aiosqlite.Connection, "set_progress_handler", observe_vm)

    @event.listens_for(engine.sync_engine, "handle_error")
    def error(context):
        errors.append(getattr(context.original_exception, "sqlite_errorcode", None))

    try:
        task = asyncio.create_task(client.get("/api/files"))
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert engine.pool.checkedout() == 0
        assert not handler_observer["installed"]
        assert handler_observer["clears"] == 1
        assert len(handler_observer["listeners"]) == 1
        assert all(
            not event.contains(connection, "before_cursor_execute", listener)
            for connection, listener in handler_observer["listeners"]
        )
        assert await asyncio.to_thread(_independent_writer, tmp_path / "cancel.db") == "committed"
        runs = await client.get("/api/files/runs")
        assert runs.status_code == 200, runs.text
        assert sqlite3.SQLITE_INTERRUPT in errors
        async with sessions() as db:
            assert await db.scalar(text("SELECT 1")) == 1
    finally:
        await client.aclose()
        await engine.dispose()


async def test_unrelated_sql_error_is_not_mislabeled_timeout(tmp_path, monkeypatch, handler_observer):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'sql-error.db').as_posix()}")
    _, client = await _app_with_real_get_db(engine, monkeypatch, tmp_path)

    @event.listens_for(engine.sync_engine, "before_cursor_execute", retval=True)
    def bad_sql(conn, cursor, statement, params, context, many):
        if "count(file_locations.id)" in statement.lower():
            return "SELECT * FROM nonexistent_budget_fixture", ()
        return statement, params

    try:
        response = await client.get("/api/files")
        assert response.status_code == 500, response.text
        assert engine.pool.checkedout() == 0
        assert not handler_observer["installed"]
        assert _independent_writer(tmp_path / "sql-error.db") == "committed"
        assert (await client.get("/api/files/runs")).status_code == 200
    finally:
        await client.aclose()
        await engine.dispose()


async def test_cleanup_failure_invalidates_instead_of_reusing_dirty_handler(tmp_path, monkeypatch):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'cleanup-error.db').as_posix()}",
        pool_size=1, max_overflow=0,
    )
    _, client = await _app_with_real_get_db(engine, monkeypatch, tmp_path)
    original = aiosqlite.Connection.set_progress_handler
    invalidated = []

    async def fail_clear(driver, callback, instructions):
        if callback is None:
            raise RuntimeError("injected handler removal failure")
        await original(driver, callback, instructions)

    monkeypatch.setattr(aiosqlite.Connection, "set_progress_handler", fail_clear)

    @event.listens_for(engine.sync_engine, "invalidate")
    def invalidation(conn, record, exc):
        invalidated.append(True)

    try:
        response = await client.get("/api/files")
        assert response.status_code == 500, response.text
        assert invalidated == [True]
        assert engine.pool.checkedout() == 0
        assert (await client.get("/api/files/runs")).status_code == 200
        assert _independent_writer(tmp_path / "cleanup-error.db") == "committed"
    finally:
        await client.aclose()
        await engine.dispose()
