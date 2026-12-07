"""精确路径 HTTP 集成测试：只挂 files router，合成磁盘与独立 DB，不启动生命周期。"""

from __future__ import annotations

import hashlib
import os
import socket
import stat
import subprocess
import uuid
from datetime import datetime
import tempfile
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

RUNTIME_ROOT = Path(tempfile.mkdtemp(prefix="tridea-release-tests-"))
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def api(monkeypatch):
    root = RUNTIME_ROOT / uuid.uuid4().hex
    for name in ("tmp", "local", "roaming", "files", "pending"):
        (root / name).mkdir(parents=True)
    for name, value in {
        "TEMP": root / "tmp", "TMP": root / "tmp", "TMPDIR": root / "tmp",
        "HOME": root, "USERPROFILE": root, "LOCALAPPDATA": root / "local",
        "APPDATA": root / "roaming", "TRIDEA_DB_PATH": root / "unused-import.db",
        "TRIDEA_FILE_SCAN_BASE": root / "files", "TRIDEA_PENDING_DELETE_DIR": root / "pending",
        "TRIDEA_HOST_PREFIX": "", "TRIDEA_ACTOR_BINDING_MODE": "off",
    }.items():
        monkeypatch.setenv(name, str(value))
    for name in ("TRIDEA_TOKEN", "TRIDEA_TOKEN_ACTOR", "TRIDEA_ACTOR_ALLOWLIST",
                 "TRIDEA_SENSITIVE_TOKEN", "TRIDEA_PENDING_DELETE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)

    def no_network(*args, **kwargs):
        raise AssertionError("isolated files HTTP tests must not use network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    import app.models  # noqa: F401
    from app.api import files, tasks_ext
    from app.config import settings
    from app.database import Base, get_db

    monkeypatch.setattr(settings, "TRIDEA_TOKEN", None)
    monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)
    engine = create_async_engine(f"sqlite+aiosqlite:///{(root / 'test.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("CREATE VIRTUAL TABLE file_fts USING fts5(content)"))
        await conn.execute(text("INSERT INTO file_fts(content) VALUES ('outside-fts-sentinel')"))
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def isolated_db():
        async with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(files.router)
    app.dependency_overrides[get_db] = isolated_db
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                    base_url="http://files.test", trust_env=False) as client:
            yield client, sessions, root
    finally:
        await engine.dispose()
        # 原件保留；测试不递归清理，不碰真实 derived store。


async def test_explicit_four_files_share_content_but_keep_four_locations(api):
    client, sessions, root = api
    from app.models.file_scan import FileEntry, FileLocation

    data = b"\x00synthetic identical binary\xff" * 64
    paths = [root / "files" / f"copy-{n}.exe" for n in range(4)]
    for path in paths:
        path.write_bytes(data)
    result = await client.post("/api/files/index-paths", json={
        "paths": [str(path) for path in paths], "by": "agent:exact-index-test",
    })
    assert result.status_code == 200, result.text
    items = result.json()["items"]
    assert len(items) == len({item["id"] for item in items}) == 4
    assert all(item["status"] == "indexed" and item["decision"] is None for item in items)
    async with sessions() as db:
        entries = (await db.execute(select(FileEntry))).scalars().all()
        locations = (await db.execute(select(FileLocation))).scalars().all()
    assert len(entries) == 1 and entries[0].sha256 == hashlib.sha256(data).hexdigest()
    assert len(locations) == 4
    assert all(loc.root_id is None and loc.origin_kind == "unknown" and loc.matched_rule_id is None
               for loc in locations)


async def test_exact_get_is_full_path_normalized_and_includes_terminal_without_revival(api):
    client, sessions, root = api
    from app.models.file_scan import FileEntry, FileLocation

    path = root / "files" / "exact.exe"
    path.write_bytes(b"terminal fixture")
    async with sessions() as db:
        entry = FileEntry(id="terminal-entry", sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                          size=path.stat().st_size, ext=".exe", category="其他")
        db.add(entry)
        db.add_all([FileLocation(id="terminal-location", file_entry_id=entry.id,
                                 host_path=str(path).replace("/", "\\"), status="disposed", decision="delete"),
                    FileLocation(id="prefix-neighbor", file_entry_id=entry.id,
                                 host_path=str(path) + ".not-the-file", status="indexed")])
        await db.commit()
    params = [("host_path", str(path).replace("\\", "/").upper()),
              ("host_path", str(root / "files" / "absent.exe")), ("limit", "1")]
    result = await client.get("/api/files", params=params)
    assert result.status_code == 200, result.text
    assert result.json()["total"] == 1
    assert [item["id"] for item in result.json()["items"]] == ["terminal-location"]
    assert result.json()["items"][0]["status"] == "disposed"
    for filters in ({"status": "indexed"}, {"category": "代码"}, {"offset": "1"}):
        result = await client.get("/api/files", params=params + list(filters.items()))
        assert result.status_code == 200 and result.json()["items"] == [], result.text
    repeated = await client.post("/api/files/index-paths", json={"paths": [str(path)], "by": "agent:exact-test"})
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["items"][0]["id"] == "terminal-location"
    assert repeated.json()["items"][0]["status"] == "disposed"


async def test_unicode_case_insensitive_get_and_repeat_post_keep_existing_location(api):
    client, sessions, root = api
    path = root / "files" / "Ä.exe"
    path.write_bytes(b"\x00unicode path fixture")

    first = await client.post("/api/files/index-paths", json={"paths": [str(path)], "by": "agent:unicode-test"})
    assert first.status_code == 200, first.text
    location_id = first.json()["items"][0]["id"]
    exact = await client.get("/api/files", params={"host_path": str(path)})
    assert exact.status_code == 200 and [item["id"] for item in exact.json()["items"]] == [location_id]
    lower_variant = str(path).replace("Ä.exe", "ä.exe")
    folded = await client.get("/api/files", params={"host_path": lower_variant})
    assert folded.status_code == 200 and [item["id"] for item in folded.json()["items"]] == [location_id]

    changes = []
    from sqlalchemy import event

    def watch(_conn, _cursor, statement, _params, _context, _many):
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            changes.append(statement)

    engine = sessions.kw["bind"]
    event.listen(engine.sync_engine, "before_cursor_execute", watch)
    try:
        repeated = await client.post("/api/files/index-paths", json={
            "paths": [str(path)], "by": "agent:unicode-test"})
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", watch)
    assert repeated.status_code == 200, repeated.text
    assert [item["id"] for item in repeated.json()["items"]] == [location_id]
    assert changes == []
    async with sessions() as db:
        from app.models.file_scan import FileLocation

        locations = (await db.execute(select(FileLocation))).scalars().all()
    assert [location.id for location in locations] == [location_id]


async def _snapshot(sessions):
    from app.database import Base

    async with sessions() as db:
        rows = {table.name: (await db.execute(select(table).order_by(*table.primary_key))).all()
                for table in Base.metadata.sorted_tables}
        rows["file_fts"] = (await db.execute(text("SELECT rowid, content FROM file_fts"))).all()
        return rows


async def test_index_changes_only_requested_rows_and_repeat_is_zero_dml(api, monkeypatch):
    client, sessions, root = api
    from app.models.file_scan import (DisposeApprovalBatch, DisposeApprovalBatchItem, FileEntry,
                                     FileLocation, FileNote, FileScanRun, PathRule, ScanRoot)
    from app.models.note import Note
    from app.models.work import WorkItem
    from sqlalchemy import event

    outside = root / "files" / "outside.exe"
    outside.write_bytes(b"outside-source-sentinel")
    async with sessions() as db:
        db.add_all([
            FileEntry(id="outside-entry", sha256=hashlib.sha256(outside.read_bytes()).hexdigest(), size=23),
            FileLocation(id="outside-location", file_entry_id="outside-entry", host_path=str(outside),
                         root_id="root-sentinel", status="approved", decision="delete",
                         decided_by="human", decided_reason="outside-decision-sentinel"),
            ScanRoot(id="root-sentinel", host_root=str(root / "files")),
            FileScanRun(root_id="root-sentinel", status="complete"),
            DisposeApprovalBatch(id="batch-sentinel", created_by="human", note="outside-batch-sentinel"),
            DisposeApprovalBatchItem(batch_id="batch-sentinel", location_id="outside-location"),
            WorkItem(id="work-sentinel", target_type="file", target_id="outside-location", work_type="file_dispose"),
            Note(id="note-sentinel", content="outside-note-sentinel"),
            FileNote(file_location_id="outside-location", summary="outside-file-note-sentinel"),
            PathRule(id="rule-sentinel", note="outside-rule-sentinel"),
        ])
        await db.commit()
    before = await _snapshot(sessions)
    outside_stat = outside.stat()
    paths = [root / "files" / f"precise-{n}.exe" for n in range(4)]
    for path in paths:
        path.write_bytes(b"\x00same-four-source-sentinel")
    from app.api import files as files_api
    from app.services import file_scan

    def forbidden_broad_work(*args, **kwargs):
        pytest.fail("exact indexing must not enumerate, scan, run a worker or start git")

    monkeypatch.setattr(os, "walk", forbidden_broad_work)
    monkeypatch.setattr(os, "scandir", forbidden_broad_work)
    monkeypatch.setattr(file_scan, "scan_root", forbidden_broad_work)
    monkeypatch.setattr(files_api, "run_scan_worker", forbidden_broad_work)
    monkeypatch.setattr(subprocess, "Popen", forbidden_broad_work)
    response = await client.post("/api/files/index-paths", json={"paths": list(map(str, paths)), "by": "agent:exact-test"})
    assert response.status_code == 200, response.text
    ids = [item["id"] for item in response.json()["items"]]
    after = await _snapshot(sessions)
    for name in before.keys() - {"file_entries", "file_locations"}:
        assert after[name] == before[name], name
    for name in ("file_entries", "file_locations"):
        assert all(row in after[name] for row in before[name]), name
    assert len(after["file_entries"]) - len(before["file_entries"]) == 1
    assert len(after["file_locations"]) - len(before["file_locations"]) == 4
    assert outside.read_bytes() == b"outside-source-sentinel"
    assert outside.stat().st_mtime_ns == outside_stat.st_mtime_ns
    changes = []

    def watch(_conn, _cursor, statement, _params, _context, _many):
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            changes.append(statement)

    engine = sessions.kw["bind"]
    event.listen(engine.sync_engine, "before_cursor_execute", watch)
    try:
        repeated = await client.post("/api/files/index-paths", json={
            "paths": [str(p).replace("\\", "/").upper() for p in paths], "by": "agent:exact-test"})
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", watch)
    assert repeated.status_code == 200, repeated.text
    assert [item["id"] for item in repeated.json()["items"]] == ids
    assert changes == [] and await _snapshot(sessions) == after
    exact = await client.get("/api/files", params=[("host_path", str(path)) for path in paths])
    assert exact.status_code == 200 and {item["id"] for item in exact.json()["items"]} == set(ids), exact.text
    queue = await client.get("/api/files/queue")
    assert queue.status_code == 200 and all(lid in queue.text for lid in ids), queue.text


async def test_invalid_bodies_paths_and_token_fail_before_disk_or_dml(api, monkeypatch):
    client, sessions, root = api
    from app.services import file_index_paths as indexing

    path = str(root / "files" / "only-fixture.exe")
    before = await _snapshot(sessions)

    def no_disk(*args, **kwargs):
        pytest.fail("invalid request reached disk collection")

    monkeypatch.setattr(indexing, "_collect", no_disk)
    bodies = [None, [], {}, {"paths": [], "by": "agent:test"}, {"paths": [path]},
              {"paths": [path], "by": "human"}, {"paths": [path], "by": "agent:bad name"},
              {"paths": [path], "by": "agent:"}, {"paths": [path], "by": None},
              {"paths": [path], "by": "agent:test", "extra": True},
              {"paths": [path, path.upper().replace("\\", "/")], "by": "agent:test"},
              {"paths": [path] * 201, "by": "agent:test"}]
    invalid = ["", "relative.exe", "E:relative.exe", path + "*", path + "?", path + ":stream",
               path + "\x00", path + ".", path + " ", str(root / "files" / "NUL.txt"),
               "//?/" + path.replace("\\", "/"), "//./" + path.replace("\\", "/"), 42, None]
    bodies += [{"paths": [bad], "by": "agent:test"} for bad in invalid]
    for body in bodies:
        response = await client.post("/api/files/index-paths", json=body)
        assert response.status_code == 422, (body, response.text)
    monkeypatch.setenv("TRIDEA_TOKEN", "fixture-write-secret")
    for headers in ({}, {"X-Tridea-Token": "wrong"}):
        response = await client.post("/api/files/index-paths", json={"paths": [path], "by": "agent:test"}, headers=headers)
        assert response.status_code == 401, response.text
    assert (await client.get("/api/files")).status_code == 200
    for params in ({"host_path": ""}, {"host_path": "relative"}, {"limit": 0}, {"offset": -1}, {"unknown": "x"}):
        assert (await client.get("/api/files", params=params)).status_code == 422
    assert (await client.get("/api/files", params=[("host_path", path)] * 201)).status_code == 422
    assert await _snapshot(sessions) == before


async def test_hidden_paths_are_denied_for_whole_request_before_any_disk_read(api, monkeypatch):
    client, sessions, root = api
    from app.models.project import Project
    from app.models.file_scan import FileEntry, FileLocation
    from app.services import file_index_paths as indexing

    hidden = root / "files" / "hidden-sentinel"
    hidden.mkdir()
    candidate = hidden / "secret.exe"
    candidate.write_bytes(b"hidden-content-sentinel")
    async with sessions() as db:
        db.add(Project(id="hidden-project", name="hidden-project-sentinel", slug="hidden", sensitive=True,
                       repo_path=str(hidden)))
        db.add(FileEntry(id="hidden-entry", sha256="a" * 64, size=23))
        db.add(FileLocation(id="hidden-location", file_entry_id="hidden-entry", host_path=str(candidate)))
        await db.commit()
    before = await _snapshot(sessions)

    def no_disk(*args, **kwargs):
        pytest.fail("a hidden request reached disk before being denied")

    monkeypatch.setattr(indexing, "_collect", no_disk)
    aliases = [str(candidate).upper(), str(hidden / "." / "secret.exe"),
               str(hidden.parent) + "/decoy/../hidden-sentinel/secret.exe"]
    for alias in aliases:
        result = await client.post("/api/files/index-paths", json={
            "paths": [str(root / "files" / "visible.exe"), alias], "by": "agent:test"})
        assert result.status_code == 403, result.text
        assert "sentinel" not in result.text and "hidden-location" not in result.text
    result = await client.get("/api/files", params={"host_path": str(candidate)})
    assert result.status_code == 200 and result.json()["total"] == 0 and result.json()["items"] == []
    assert await _snapshot(sessions) == before


async def test_missing_file_changed_content_and_ambiguous_path_roll_back_all(api):
    client, sessions, root = api
    from app.models.file_scan import FileEntry, FileLocation

    valid = root / "files" / "good.exe"
    valid.write_bytes(b"\x00good-fixture")
    before = await _snapshot(sessions)
    for bad in (root / "files" / "missing.exe", root / "files"):
        result = await client.post("/api/files/index-paths", json={"paths": [str(valid), str(bad)], "by": "agent:test"})
        assert result.status_code == 409, result.text
        assert await _snapshot(sessions) == before
    result = await client.post("/api/files/index-paths", json={"paths": [str(valid)], "by": "agent:test"})
    assert result.status_code == 200
    lid = result.json()["items"][0]["id"]
    async with sessions() as db:
        loc = await db.get(FileLocation, lid)
        loc.status, loc.decision, loc.decided_by = "approved", "delete", "human"
        await db.commit()
    valid.write_bytes(b"\x00changed-fixture")
    untouched = root / "files" / "new.exe"
    untouched.write_bytes(b"\x00new-fixture")
    before = await _snapshot(sessions)
    result = await client.post("/api/files/index-paths", json={"paths": [str(untouched), str(valid)], "by": "agent:test"})
    assert result.status_code == 409 and result.json()["detail"]["error"] == "existing_content_conflict", result.text
    assert await _snapshot(sessions) == before
    async with sessions() as db:
        loc = await db.get(FileLocation, lid)
        db.add(FileLocation(id="duplicate-path", file_entry_id=loc.file_entry_id,
                            host_path=str(valid).upper().replace("\\", "/")))
        await db.commit()
    before = await _snapshot(sessions)
    result = await client.post("/api/files/index-paths", json={"paths": [str(valid)], "by": "agent:test"})
    assert result.status_code == 409 and result.json()["detail"]["error"] == "ambiguous_existing_path", result.text
    assert await _snapshot(sessions) == before


async def test_links_busy_file_and_unstable_metadata_are_rejected(api, monkeypatch):
    client, sessions, root = api
    from app.services import file_index_paths as indexing

    source = root / "files" / "source.exe"
    source.write_bytes(b"\x00safe-tiny-fixture")
    link = root / "files" / "hardlink.exe"
    os.link(source, link)
    before = await _snapshot(sessions)
    result = await client.post("/api/files/index-paths", json={"paths": [str(source)], "by": "agent:test"})
    assert result.status_code == 409 and await _snapshot(sessions) == before
    link.unlink()  # 只摘本用例明确创建的文件链接，不递归清理。
    junction = root / "junction-fixture"
    created = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(junction), str(source.parent)],
                             capture_output=True, text=True)
    assert created.returncode == 0, created.stderr
    try:
        assert junction.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        result = await client.post("/api/files/index-paths", json={
            "paths": [str(junction / source.name)], "by": "agent:test"})
        assert result.status_code == 409 and await _snapshot(sessions) == before
    finally:
        # 明确核验 LinkType 等价的 reparse attribute；只摘此链接，不递归。
        assert junction.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        removed = subprocess.run(["cmd.exe", "/c", "rmdir", str(junction)], capture_output=True, text=True)
        assert removed.returncode == 0, removed.stderr
        assert source.read_bytes() == b"\x00safe-tiny-fixture"
    with source.open("rb"):
        result = await client.post("/api/files/index-paths", json={"paths": [str(source)], "by": "agent:test"})
        assert result.status_code == 409 and await _snapshot(sessions) == before
    original = indexing.os.fstat
    calls = 0

    def changed_metadata(fd):
        nonlocal calls
        st = original(fd)
        calls += 1
        if calls == 2:
            from types import SimpleNamespace
            values = {name: getattr(st, name) for name in dir(st) if name.startswith("st_")}
            values["st_mtime_ns"] += 1
            return SimpleNamespace(**values)
        return st

    with monkeypatch.context() as patch:
        patch.setattr(indexing.os, "fstat", changed_metadata)
        result = await client.post("/api/files/index-paths", json={"paths": [str(source)], "by": "agent:test"})
    assert result.status_code == 409 and await _snapshot(sessions) == before
    # 失败路径 handle 都已释放，随后同一真实文件可以正常索引。
    assert (await client.post("/api/files/index-paths", json={"paths": [str(source)], "by": "agent:test"})).status_code == 200


async def test_database_failure_after_insert_rolls_back_all_entries_and_locations(api):
    client, sessions, root = api
    paths = [root / "files" / f"rollback-{n}.exe" for n in range(2)]
    for n, path in enumerate(paths):
        path.write_bytes(f"\x00rollback-{n}".encode())
    async with sessions() as db:
        await db.execute(text("CREATE TRIGGER reject_exact_insert BEFORE INSERT ON file_locations "
                              "BEGIN SELECT RAISE(ABORT, 'fixture write failure'); END"))
        await db.commit()
    before = await _snapshot(sessions)
    from sqlalchemy.exc import IntegrityError
    with pytest.raises(IntegrityError, match="fixture write failure"):
        await client.post("/api/files/index-paths", json={"paths": list(map(str, paths)), "by": "agent:test"})
    assert await _snapshot(sessions) == before


async def test_files_route_taxonomies_match_actual_mounted_router(api):
    client, _sessions, _root = api
    import test_business_write_boundary as business
    import test_files_write_auth as auth
    import test_query_param_contract as query
    import test_sensitivity_write_gate as sensitivity
    from app.api.tasks_ext import require_write_token

    app = client._transport.app
    writes = {(method.upper(), path) for path, methods in app.openapi()["paths"].items()
              for method in methods if method.upper() not in {"GET", "HEAD", "OPTIONS"}}
    assert writes == {(m, p) for m, p in business.WRITES if p.startswith("/api/files")}
    assert writes == {(m, p) for m, p, *_ in auth.WRITE_ENDPOINTS}
    assert {f"{m} {p}" for m, p in writes} == {
        key for key in sensitivity.WRITE_GATED | set(sensitivity.EXEMPT)
        if key.split(" ", 1)[1].startswith("/api/files")}
    assert ("/api/files/index-paths", "POST") in query._NO_QUERY_ENDPOINTS
    assert "host_path" in {param["name"] for param in app.openapi()["paths"]["/api/files"]["get"]["parameters"]}

    def routes(router):
        for route in router.routes:
            if hasattr(route, "dependant"):
                yield route
            elif hasattr(route, "original_router"):
                yield from routes(route.original_router)

    def gated(dependant):
        return dependant.call is require_write_token or any(gated(dep) for dep in dependant.dependencies)

    assert {(method, route.path) for route in routes(app) for method in route.methods
            if gated(route.dependant)} == writes


async def test_unknown_root_index_connects_to_existing_human_batch_decide_and_executor(api, monkeypatch):
    client, sessions, root = api
    from app.services import file_executor as executor
    from app.models.work import WorkItem
    import json

    source = root / "files" / "tiny-approved.exe"
    original = b"\x00approved fixture"
    source.write_bytes(original)
    result = await client.post("/api/files/index-paths", json={"paths": [str(source)], "by": "agent:test"})
    assert result.status_code == 200, result.text
    lid = result.json()["items"][0]["id"]
    batch = await client.post("/api/files/approval-batches", json={"location_ids": [lid], "by": "human"})
    assert batch.status_code == 200, batch.text
    decision = await client.post(f"/api/files/{lid}/decide", json={"action": "delete", "by": "agent:test"})
    assert decision.status_code == 200 and decision.json()["queued"] is True, decision.text
    monkeypatch.setattr(executor, "async_session", sessions)
    monkeypatch.setattr(executor, "PENDING_DELETE_DIR", str(root / "pending"))
    monkeypatch.setattr(executor, "EXECUTOR_ENABLED", True)
    stats = await executor.run_once()
    assert stats["ok"] == 1 and stats["failed"] == stats["rejected"] == 0, stats
    async with sessions() as db:
        work = await db.get(WorkItem, decision.json()["work_id"])
        receipt = json.loads(work.result)
    assert not source.exists() and Path(receipt["dst"]).read_bytes() == original
    assert datetime.fromisoformat(receipt["delete_not_before"]) > datetime.fromisoformat(receipt["staged_at"])
