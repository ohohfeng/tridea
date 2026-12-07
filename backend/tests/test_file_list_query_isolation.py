"""Files list API contract and SQLite pool isolation probes.

These tests use temporary SQLite databases and an in-process FastAPI router. They
never connect to the running native Tridea service or its database.
"""
from __future__ import annotations

from datetime import datetime

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 - register the complete test schema
from app.api.files import get_db as files_get_db
from app.api.files import router as files_router
from app.database import Base
from app.models.file_scan import FileEntry, FileLocation


pytestmark = pytest.mark.anyio


def _files_app(sessions):
    app = FastAPI()
    app.include_router(files_router)

    async def isolated_db():
        async with sessions() as db:
            yield db

    app.dependency_overrides[files_get_db] = isolated_db
    return app


async def _seed_location(
    db, *, location_id, entry_id, content, last_seen, status="indexed", category="文档",
):
    entry = FileEntry(
        id=entry_id,
        sha256=(entry_id.encode("ascii").hex() * 8)[:64],
        size=len(content or ""),
        ext=".txt",
        category=category,
        content_text=content,
        is_text=content is not None,
        content_bytes=len(content or ""),
        truncated=False,
    )
    db.add(entry)
    await db.flush()
    db.add(FileLocation(
        id=location_id,
        file_entry_id=entry_id,
        host_path=f"E:/fixture/{location_id}.txt",
        rel_path=f"{location_id}.txt",
        size=entry.size,
        mtime=1_700_000_000.0,
        ctime=0.0,
        st_dev="fixture",
        st_ino=location_id,
        first_seen=datetime(2026, 12, 1),
        last_seen=last_seen,
        status=status,
        origin_kind="user_file",
    ))


async def test_files_list_keeps_json_contract_without_loading_body_text(tmp_path):
    """The public list response remains exact while its SQL avoids content_text."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'files-list.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            await _seed_location(
                db, location_id="older", entry_id="entryolder", content="body-old",
                last_seen=datetime(2026, 12, 2),
            )
            await _seed_location(
                db, location_id="newest", entry_id="entrynewest", content="body-new",
                last_seen=datetime(2026, 12, 4),
            )
            await _seed_location(
                db, location_id="empty", entry_id="entryempty", content="",
                last_seen=datetime(2026, 12, 3),
            )
            await _seed_location(
                db, location_id="binary", entry_id="entrybinary", content=None,
                last_seen=datetime(2026, 12, 1), category="代码",
            )
            await _seed_location(
                db, location_id="disposed", entry_id="entrydisposed", content="hidden",
                last_seen=datetime(2026, 12, 5), status="disposed",
            )
            # A legacy orphan location is excluded by the original inner join;
            # keep the count contract identical after simplifying its SQL.
            db.add(FileLocation(
                id="orphan", file_entry_id="missing-entry",
                host_path="E:/fixture/orphan.txt", rel_path="orphan.txt", size=0,
                mtime=0.0, ctime=0.0, st_dev="fixture", st_ino="orphan",
                first_seen=datetime(2026, 12, 1), last_seen=datetime(2026, 12, 6),
                status="indexed", origin_kind="user_file",
            ))
            await db.commit()

        statements: list[tuple[str, object]] = []

        def capture(_conn, _cursor, statement, params, _context, _many):
            statements.append((statement, params))

        event.listen(engine.sync_engine, "before_cursor_execute", capture)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=_files_app(sessions)),
                base_url="http://fixture",
            ) as client:
                response = await client.get("/api/files", params={"limit": 2, "offset": 0})
                category_response = await client.get(
                    "/api/files", params={"category": "代码", "limit": 10},
                )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", capture)

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["total"] == 4
        assert payload["limit"] == 2 and payload["offset"] == 0
        assert [item["id"] for item in payload["items"]] == ["newest", "empty"]
        expected_keys = {
            "id", "host_path", "rel_path", "size", "ext", "category", "status",
            "decision", "has_text", "truncated", "mtime", "first_seen", "last_seen",
            "content_age_days", "path_age_days",
        }
        assert all(set(item) == expected_keys for item in payload["items"])
        assert payload["items"][0]["has_text"] is True
        assert payload["items"][1]["has_text"] is False
        assert category_response.status_code == 200, category_response.text
        assert category_response.json()["total"] == 1
        assert [item["id"] for item in category_response.json()["items"]] == ["binary"]

        page_sql, page_params = next(
            pair for pair in statements
            if "order by" in pair[0].lower() and "last_seen" in pair[0].lower()
        )
        page_sql = page_sql.lower()
        page_projection = page_sql.split(" from ", 1)[0]
        assert "file_entries.content_text" not in page_projection, page_projection
        flag_sql = next(
            sql.lower() for sql, _ in statements
            if "file_entries.content_text is not null" in sql.lower()
        )
        assert "file_entries.content_text is not null" in flag_sql, flag_sql
        assert "file_entries.content_text != ?" in flag_sql, flag_sql
        assert "order by" not in flag_sql and "limit" not in flag_sql, flag_sql
        count_sql = next(sql.lower() for sql, _ in statements if "count(" in sql.lower())
        assert "file_locations" in count_sql
        assert "join file_entries" in count_sql, count_sql
        assert "content_text" not in count_sql, count_sql

        category_count_sql = next(
            sql.lower() for sql, _ in statements
            if "count(" in sql.lower() and "category" in sql.lower()
        )
        assert "join file_entries" in category_count_sql, category_count_sql
        assert "file_entries.category" in category_count_sql, category_count_sql

        async with engine.connect() as conn:
            plan = await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + page_sql, page_params)
            plan_rows = [str(row[3]) for row in plan.fetchall()]
        assert any("TEMP B-TREE FOR ORDER BY" in row for row in plan_rows), plan_rows
        async with engine.begin() as conn:
            await conn.exec_driver_sql(
                "CREATE INDEX ix_isolated_last_seen ON file_locations(last_seen DESC)"
            )
        async with engine.connect() as conn:
            indexed_plan = await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + page_sql, page_params)
            indexed_rows = [str(row[3]) for row in indexed_plan.fetchall()]
        assert not any("TEMP B-TREE FOR ORDER BY" in row for row in indexed_rows), indexed_rows
    finally:
        await engine.dispose()


async def test_tree_and_queue_counts_keep_their_public_meaning(tmp_path):
    """Tree and decision queue remain correct under the same isolated dataset."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tree-queue.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            await _seed_location(
                db, location_id="old-text", entry_id="entryoldtext", content="body",
                last_seen=datetime(2026, 12, 2),
            )
            await _seed_location(
                db, location_id="empty-text", entry_id="entryemptytext", content="",
                last_seen=datetime(2026, 12, 3),
            )
            await _seed_location(
                db, location_id="binary", entry_id="entrybinary2", content=None,
                last_seen=datetime(2026, 12, 1),
            )
            await _seed_location(
                db, location_id="disposed", entry_id="entrydisposed2", content="hidden",
                last_seen=datetime(2026, 12, 4), status="disposed",
            )
            await db.commit()

        statements: list[tuple[str, object]] = []

        def capture(_conn, _cursor, statement, params, _context, _many):
            statements.append((statement, params))

        event.listen(engine.sync_engine, "before_cursor_execute", capture)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=_files_app(sessions)),
                base_url="http://fixture",
            ) as client:
                tree_response = await client.get("/api/files/tree")
                queue_response = await client.get("/api/files/queue", params={"limit": 2})
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", capture)

        assert tree_response.status_code == 200, tree_response.text
        assert tree_response.json()["tree"] == [{"category": "文档", "count": 3}]
        assert queue_response.status_code == 200, queue_response.text
        queue = queue_response.json()
        assert queue["counts"] == {
            "agent_actionable": 2, "awaiting_human": 0, "needs_human": 1,
        }
        assert queue["total_locations"] == 3
        assert len(queue["buckets"]["agent_actionable"]) == 2
        assert len(queue["buckets"]["needs_human"]) == 1

        tree_sql = next(sql.lower() for sql, _ in statements if "group by" in sql.lower())
        assert "group by" in tree_sql and "file_locations" in tree_sql
        queue_sql = [sql.lower() for sql, _ in statements if "from file_locations" in sql.lower()]
        assert any("sum(case" in sql for sql in queue_sql), queue_sql
        assert any("order by file_locations.mtime" in sql for sql in queue_sql), queue_sql
        assert any("json_each" in sql for sql in queue_sql), queue_sql
    finally:
        await engine.dispose()


@pytest.mark.parametrize("route", ["/api/files", "/api/files/tree", "/api/files/queue"])
async def test_pool_checkout_timeout_returns_to_200_after_release(tmp_path, route):
    """The UI list endpoint fails closed during pool exhaustion and recovers."""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'pool-limit.db'}",
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.05,
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            await _seed_location(
                db, location_id="recover", entry_id="entryrecover", content="recovered",
                last_seen=datetime(2026, 12, 4),
            )
            await db.commit()

        app = _files_app(sessions)
        holder = await engine.connect()
        try:
            await holder.exec_driver_sql("SELECT 1")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://fixture",
            ) as client:
                saturated = await client.get(route)
                assert saturated.status_code == 503, saturated.text
                assert saturated.json() == {"detail": {"error": "file_read_pool_timeout"}}
        finally:
            await holder.close()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://fixture",
        ) as client:
            recovered = await client.get("/api/files", params={"limit": 1})
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["total"] == 1
        assert recovered.json()["items"][0]["id"] == "recover"
    finally:
        await engine.dispose()
