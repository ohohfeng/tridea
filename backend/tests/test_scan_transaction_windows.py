"""扫描调用方尾批与收尾状态的隔离回归；仅使用新建小库和合成文件。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]

PRELUDE = r'''
import asyncio, json, os, pathlib, sqlite3, time
from datetime import datetime
import app.models
from sqlalchemy import event, select, text
from app.database import async_session, engine, init_db
from app.models.file_scan import FileLocation, FileNote, FileScanRun, ScanRoot
from app.services import file_scan as fs
BASE = pathlib.Path(os.environ["TRIDEA_FILE_SCAN_BASE"])
DB = pathlib.Path(os.environ["TRIDEA_DB_PATH"])
EVENTS = []

async def root_and_files():
    for name in ("a", "b", "c", "d"):
        (BASE / (name + ".txt")).write_text("seed " + name, encoding="utf-8")
    async with async_session() as s:
        root = ScanRoot(host_root=BASE.as_posix(), enabled=True)
        s.add(root)
        await s.commit()
        return root.id

async def scan(root_id):
    async with async_session() as s:
        return await fs.scan_root(s, await s.get(ScanRoot, root_id), host_prefix="")

async def probe():
    def sql():
        started = time.monotonic()
        result = {"start": started}
        try:
            with sqlite3.connect(DB, timeout=0.08) as conn:
                result["read"] = conn.execute("SELECT count(*) FROM file_locations").fetchone()[0]
                conn.execute("INSERT INTO writer_probe(v) VALUES(1)")
                conn.commit()
            result["error"] = None
        except sqlite3.Error as exc:
            result["error"] = str(exc)
            result["sqlite_errorcode"] = getattr(exc, "sqlite_errorcode", None)
        result["end"] = time.monotonic()
        result["ms"] = (result["end"] - started) * 1000
        return result
    return await asyncio.to_thread(sql)

async def main():
    await init_db()
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE writer_probe(id INTEGER PRIMARY KEY, v INTEGER)"))
'''

TAIL_BODY = r'''
    root_id = await root_and_files()
    await scan(root_id)
    async with async_session() as s:
        loc = (await s.execute(select(FileLocation).where(FileLocation.rel_path == "a.txt"))).scalar_one()
        s.add(FileNote(file_location_id=loc.id, caption="fixture caption", vision_status="ok"))
        await s.commit()
    (BASE / "c.txt").write_text("changed content tail batch", encoding="utf-8")
    (BASE / "d.txt").unlink()
    original = fs._paginate
    windows = []
    sampled = set()
    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record_sql(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            EVENTS.append(["dml", time.monotonic(), statement.splitlines()[0]])
    @event.listens_for(engine.sync_engine, "commit")
    def record_commit(conn):
        EVENTS.append(["commit", time.monotonic()])
    async def delayed_pages(session, stmt, *args, **kwargs):
        sql = str(stmt)
        phase = ("src" if "file_search_src" in sql else
                 "src_caption" if "file_notes" in sql else
                 "preload" if "LEFT OUTER JOIN" in sql else
                 "location_entry" if "file_entries" in sql else "reaper")
        async for page in original(session, stmt, *args, **kwargs):
            if phase not in sampled:
                sampled.add(phase)
                start = time.monotonic()
                state = {"in_transaction": session.in_transaction(),
                         "dirty": bool(session.new or session.dirty or session.deleted)}
                request = asyncio.create_task(probe())
                await asyncio.sleep(0.12)
                result = await request
                windows.append({"phase": phase, "start": start, "end": time.monotonic(),
                                "session": state, "probe": result})
            yield page
            await asyncio.sleep(0.01)
    fs._paginate = delayed_pages
    try:
        second = await scan(root_id)
    finally:
        fs._paginate = original
    async with async_session() as s:
        facts = (await s.execute(text("SELECT rel_path,status FROM file_locations ORDER BY rel_path"))).all()
        mismatch = (await s.execute(text(
            "SELECT count(*) FROM file_search_src s JOIN file_locations l ON l.id=s.location_id "
            "JOIN file_entries e ON e.id=l.file_entry_id "
            "WHERE s.content_text NOT LIKE e.content_text || '%'"))).scalar_one()
    print("RESULT " + json.dumps({"windows": windows, "events": EVENTS,
          "scan": {k: getattr(second,k) for k in ("scanned","new","updated","unchanged","commits")},
          "facts": [list(r) for r in facts], "mismatch": mismatch}))
'''


PURGE_RETRY_BODY = r'''
    from app.models.file_scan import FileEntry, FileSearchSrc
    root_id = await root_and_files()
    await scan(root_id)
    async with async_session() as s:
        initial_src = (await s.execute(select(FileSearchSrc))).scalars().all()
        await fs.sync_file_fts_incremental(s, [{"rid": row.rid, "kind": "added",
            "old_filename": None, "old_content_text": None, "filename": row.filename,
            "content_text": row.content_text} for row in initial_src])
        entry = FileEntry(sha256="f" * 64, size=4, ext=".txt", category="文档",
                          content_text="purgeretryunique", is_text=True)
        s.add(entry)
        await s.flush()
        legacy = FileLocation(file_entry_id=entry.id, root_id=root_id,
            host_path=os.environ["TRIDEA_FILE_SCAN_BASE"]+"/.git/objects/legacy.txt", rel_path=".git/objects/legacy.txt",
            size=4, mtime=1, status="indexed")
        s.add(legacy)
        await s.flush()
        source = FileSearchSrc(location_id=legacy.id, filename="legacy.txt", content_text=entry.content_text)
        s.add(source)
        await s.flush()
        legacy_id, legacy_rid = legacy.id, source.rid
        await fs.sync_file_fts_incremental(s, [{"rid": legacy_rid, "kind": "added",
            "old_filename": None, "old_content_text": None, "filename": source.filename,
            "content_text": source.content_text}])
    original = fs._paginate
    failed_read = False
    async def fail_first_src(session, stmt, *args, **kwargs):
        nonlocal failed_read
        if "file_search_src" in str(stmt) and not failed_read:
            failed_read = True
            raise RuntimeError("synthetic first src read failed after reaper")
        async for page in original(session, stmt, *args, **kwargs):
            yield page
    fs._paginate = fail_first_src
    try:
        try:
            await scan(root_id)
        except RuntimeError as exc:
            assert "synthetic first src read" in str(exc), exc
        else:
            raise AssertionError("failure injection did not execute")
    finally:
        fs._paginate = original
    async with async_session() as s:
        after_failure = {"location": await s.get(FileLocation,legacy_id) is not None,
            "source": await s.get(FileSearchSrc,legacy_rid) is not None,
            "hits": (await s.execute(text("SELECT count(*) FROM file_fts WHERE file_fts MATCH 'purgeretryunique'"))).scalar_one()}
    retried = await scan(root_id)
    assert retried.fts["removed"] == 1, retried.fts
    assert any(ch["kind"] == "removed" and ch["rid"] == legacy_rid
               and ch["old_filename"] == "legacy.txt"
               and ch["old_content_text"] == "purgeretryunique" for ch in retried.fts_changes), retried.fts_changes
    from app.api import files as api
    await api._sync_file_fts_after_scan(retried.fts_changes, retried.fts["removed"], "purge-retry")
    async with async_session() as s:
        facts = {"location": await s.get(FileLocation,legacy_id) is not None,
            "source": await s.get(FileSearchSrc,legacy_rid) is not None,
            "hits": (await s.execute(text("SELECT count(*) FROM file_fts WHERE file_fts MATCH 'purgeretryunique'"))).scalar_one()}
        await s.execute(text("INSERT INTO file_fts(file_fts,rank) VALUES('integrity-check',1)"))
        await s.rollback()
    print("RESULT " + json.dumps({"failed_read": failed_read, "after_failure": after_failure,
                                 "after_retry": facts, "retry_fts": retried.fts}))
'''


RUN_BODY = r'''
    from app.api import files as api
    root_id = await root_and_files()
    failed_root_id = None
    visited_roots = []
    if OUTCOME in ("failed", "failure-cancelled"):
        # 多根必须使用真实不同目录，不能被全局测试缝收敛成一根。
        os.environ.pop("TRIDEA_FILE_SCAN_BASE")
        other_base = BASE.parent / "second-root"
        other_base.mkdir()
        (other_base / "second.txt").write_text("secondrootfixture", encoding="utf-8")
        async with async_session() as s:
            other_root = ScanRoot(host_root=other_base.as_posix(), enabled=True)
            s.add(other_root)
            await s.commit()
            failed_root_id = other_root.id
    async with async_session() as s:
        run = FileScanRun(root_id=root_id, status="running")
        s.add(run)
        await s.commit()
        run_id = run.id
    entered, release = asyncio.Event(), asyncio.Event()
    original_sync = api._sync_file_fts_after_scan
    original_scan = fs.scan_root
    async def blocked_sync(*args, **kwargs):
        entered.set()
        await release.wait()
        await original_sync(*args, **kwargs)
    async def selected_scan(*args, **kwargs):
        root = args[1]
        visited_roots.append(root.id)
        if root.id == failed_root_id:
            raise RuntimeError("synthetic second-root failure")
        result = await original_scan(*args, **kwargs)
        if OUTCOME == "incomplete":
            result.incomplete = True
        return result
    api._sync_file_fts_after_scan = blocked_sync
    fs.scan_root = selected_scan
    async def view():
        async with async_session() as s:
            run = await s.get(FileScanRun, run_id)
            return {"status": run.status, "finished_at": run.finished_at.isoformat() if run.finished_at else None,
                    "scanned": run.scanned_count, "new": run.new_count, "error_message": run.error_message}
    task = asyncio.create_task(api.run_scan_worker(run_id))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        during = await view()
        during_probe = await probe()
        worker_done = task.done()
        if OUTCOME in ("cancelled", "failure-cancelled"):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("worker cancellation was swallowed")
            finished = time.monotonic()
        else:
            release_at = time.monotonic()
            release.set()
            result = await task
            finished = time.monotonic()
        after = await view()
    finally:
        release.set()
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        api._sync_file_fts_after_scan = original_sync
        fs.scan_root = original_scan
    async with async_session() as s:
        indexed = (await s.execute(text("SELECT count(*) FROM file_fts WHERE file_fts MATCH 'seed'"))).scalar_one()
    print("RESULT " + json.dumps({"during": during, "probe": during_probe, "worker_done": worker_done,
                                 "after": after, "indexed": indexed, "finished": finished,
                                 "visited_roots": visited_roots, "failed_root_id": failed_root_id}))
'''


FTS_BATCH_BODY = r'''
    import threading
    from app.models.file_scan import FileSearchSrc
    changes = [{"rid": index + 1, "kind": "added", "old_filename": None,
                "old_content_text": None, "filename": "f%04d.txt" % index,
                "content_text": "fixtureword %04d " % index + ("x" * 65520 if CASE == "bigtext" else "")}
               for index in range(500)]
    async with engine.begin() as conn:
        await conn.execute(FileSearchSrc.__table__.insert(), [
            {"rid": ch["rid"], "location_id": "fixture-%04d" % ch["rid"],
             "filename": ch["filename"], "content_text": ch["content_text"]} for ch in changes])
    probe_result = {}
    probe_started = threading.Event()
    probe_done = threading.Event()
    probe_thread = None
    probe_submitted = None
    statement_events = []
    commit_done = []
    started_sync = time.monotonic()
    async with async_session() as s:
        original_execute, original_commit = s.execute, s.commit
        async def execute_with_delay(statement, *args, **kwargs):
            nonlocal probe_thread, probe_submitted
            result = await original_execute(statement, *args, **kwargs)
            if str(statement).lstrip().upper().startswith("INSERT INTO FILE_FTS(ROWID"):
                statement_events.append(["dml", time.monotonic()])
                if len([e for e in statement_events if e[0] == "dml"]) == 2 and not probe_started.is_set():
                    probe_started.set()
                    def writer():
                        started = time.monotonic()
                        try:
                            with sqlite3.connect(DB, timeout=0.08) as probe_conn:
                                count = probe_conn.execute("SELECT count(*) FROM file_locations").fetchone()[0]
                                probe_conn.execute("INSERT INTO writer_probe(v) VALUES(1)")
                                probe_conn.commit()
                            probe_result.update({"error": None, "read": count})
                        except sqlite3.Error as exc:
                            probe_result.update({"error": str(exc),
                                                 "sqlite_errorcode": getattr(exc,"sqlite_errorcode",None)})
                        probe_result["started"] = started
                        probe_result["ended"] = time.monotonic()
                        probe_result["ms"] = (probe_result["ended"] - probe_submitted) * 1000
                        probe_result["execution_ms"] = (probe_result["ended"] - started) * 1000
                        probe_done.set()
                    probe_thread = threading.Thread(target=writer, daemon=True)
                    probe_submitted = time.monotonic()
                    probe_thread.start()
                await asyncio.sleep(0.001)
            return result
        async def record_commit():
            await original_commit()
            moment = time.monotonic()
            statement_events.append(["commit", moment])
            commit_done.append(moment)
        s.execute, s.commit = execute_with_delay, record_commit
        stats = await fs.sync_file_fts_incremental(s, changes, batch_size=500)
    ended_sync = time.monotonic()
    assert probe_thread is not None, "writer was never submitted"
    await asyncio.to_thread(probe_thread.join, 2)
    assert not probe_thread.is_alive() and probe_done.is_set(), "writer did not finish"
    assert probe_submitted <= probe_result["started"] <= probe_result["ended"] < ended_sync, (
        "writer did not finish while FTS sync was active", probe_result, ended_sync)
    spans = []
    opened = None
    for kind, moment in statement_events:
        if kind == "dml" and opened is None:
            opened = moment
        elif kind == "commit" and opened is not None:
            spans.append((moment - opened) * 1000)
            opened = None
    async with async_session() as s:
        found = (await s.execute(text("SELECT count(*) FROM file_fts WHERE file_fts MATCH 'fixtureword'"))).scalar_one()
        await s.execute(text("INSERT INTO file_fts(file_fts,rank) VALUES('integrity-check',1)"))
        await s.rollback()
    print("RESULT " + json.dumps({"stats": stats, "probe": probe_result, "spans_ms": spans,
          "case": CASE, "inserts": sum(1 for e in statement_events if e[0] == "dml"),
          "commit_done": commit_done, "elapsed_ms": (ended_sync-started_sync)*1000,
          "ended_sync": ended_sync, "found": found, "probe_submitted": probe_submitted,
          "probe_thread_exited": not probe_thread.is_alive()}))
'''


def _run(tmp_path: Path, body: str, *, outcome: str = "complete", case: str = "bigtext") -> dict:
    assert tmp_path.resolve().is_relative_to(Path(os.environ["TEMP"]).resolve()), tmp_path
    base = tmp_path / "scan"
    base.mkdir()
    temp = tmp_path / "tmp"
    temp.mkdir()
    env = {key: value for key, value in os.environ.items() if key.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE", "PYTHONPATH"}}
    env.update({
        "TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp),
        "TRIDEA_DB_PATH": str(tmp_path / "isolated.db"), "TRIDEA_FILE_SCAN_BASE": str(base),
        "TRIDEA_REQ_STORE_DIR": str(tmp_path / "derived"), "DOCS_OUTPUT_DIR": str(tmp_path / "docs"),
        "LOCALAPPDATA": str(tmp_path / "local"), "APPDATA": str(tmp_path / "roaming"),
        "USERPROFILE": str(tmp_path / "profile"), "TRIDEA_ISSUE_INDEX": str(tmp_path / "index.json"),
        "TRIDEA_ISSUE_INDEX_MD": str(tmp_path / "index.md"), "TRIDEA_ISSUE_INDEX_LOG": str(tmp_path / "index.log"),
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8", "TRIDEA_INTEGRITY_CHECK": "off",
        "TRIDEA_REQ_DERIVATION_SYNC": "0", "TRIDEA_FILE_EXECUTOR": "0", "TRIDEA_FILE_CAPTION_ENABLED": "0",
        "TRIDEA_FILE_SUMMARY_ENABLED": "0", "TRIDEA_FILE_SCAN_DISABLED": "1", "TRIDEA_SCAN_LAG_WATCHDOG": "0",
        "TRIDEA_FILE_SCAN_COMMIT_BATCH": "1000000", "TRIDEA_FILE_SCAN_COMMIT_SECONDS": "3600",
        "TRIDEA_FILE_SCAN_READ_BATCH": "1",
    })
    script = "import sys\nsys.path.insert(0," + repr(str(BACKEND)) + ")\nOUTCOME = " + repr(outcome) + "\nCASE = " + repr(case) + "\n" + PRELUDE + body
    script += "\n    await engine.dispose()\nasyncio.run(main())\n"
    proc = subprocess.run([sys.executable, "-B", "-c", script], cwd=BACKEND, env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=45)
    print(proc.stdout, end="")
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-4000:]
    results = [json.loads(line[7:]) for line in proc.stdout.splitlines() if line.startswith("RESULT ")]
    assert len(results) == 1, proc.stdout
    return results[0]


def test_purge_remains_recoverable_after_src_read_failure(tmp_path):
    out = _run(tmp_path, PURGE_RETRY_BODY)
    assert out["failed_read"] is True, out
    assert out["after_failure"] == {"location": True, "source": True, "hits": 1}, out
    assert out["after_retry"] == {"location": False, "source": False, "hits": 0}, out


def test_scan_tail_writes_release_before_reaper_and_src_reads(tmp_path):
    out = _run(tmp_path, TAIL_BODY)
    assert {w["phase"] for w in out["windows"]} == {"preload", "reaper", "src", "src_caption", "location_entry"}, out
    assert out["scan"] == {"scanned": 3, "new": 0, "updated": 1, "unchanged": 2, "commits": 0}, out
    assert out["facts"] == [["a.txt", "indexed"], ["b.txt", "indexed"], ["c.txt", "indexed"], ["d.txt", "missing"]], out
    assert out["mismatch"] == 0, out
    for window in out["windows"]:
        probe = window["probe"]
        assert window["start"] <= probe["start"] < probe["end"] <= window["end"], out
        assert probe["error"] is None and probe["ms"] < 100, (
            "scan caller retained a write transaction across read pagination", window, out)


@pytest.mark.parametrize("outcome", ["complete", "incomplete", "failed", "failure-cancelled", "cancelled"])
def test_run_stays_running_until_fts_cleanup_finishes(tmp_path, outcome):
    out = _run(tmp_path, RUN_BODY, outcome=outcome)
    assert out["worker_done"] is False, out
    assert out["during"]["status"] == "running" and out["during"]["finished_at"] is None, (
        "run advertised completion before FTS cleanup finished", out)
    assert out["probe"]["error"] is None, out
    if outcome in ("failed", "failure-cancelled"):
        assert len(out["visited_roots"]) == 2 and out["visited_roots"][-1] == out["failed_root_id"], out
        assert out["after"]["error_message"] == "synthetic second-root failure", out
    if outcome in ("cancelled", "failure-cancelled"):
        assert out["after"]["status"] == "running" and out["after"]["finished_at"] is None, out
    else:
        assert out["after"]["status"] == outcome and out["after"]["finished_at"] is not None, out
        if outcome != "failed":
            assert out["after"]["scanned"] == 4 and out["after"]["new"] == 4, out
        assert out["indexed"] == 4, out


@pytest.mark.parametrize("case", ["bigtext", "smalltext"])
def test_large_fts_batch_yields_to_independent_writer(tmp_path, case):
    out = _run(tmp_path, FTS_BATCH_BODY, case=case)
    assert out["inserts"] == 500 and out["stats"]["synced"] == 500, out
    assert out["probe"]["error"] is None, ("FTS batch exceeded independent writer timeout", out)
    # 合成夹具从提交到完成的总等待上限；不作为生产 SLA。
    assert out["probe"]["ms"] < 200, out
    assert max(out["spans_ms"]) < 200, out
