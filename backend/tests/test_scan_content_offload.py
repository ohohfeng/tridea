"""扫描内容 I/O 的真实 scan_root / ASGI ready 回归（task-17）。

只对合成文件的 open/read 边界加短等待；独立线程在读取窗口向同一事件循环
提交实际 /api/health/ready。计时从线程提交开始，不能被循环堵塞掩盖。
所有 app 导入都在显式隔离环境的子进程中，不运行生产 lifespan。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402


PRELUDE = r'''
import asyncio, builtins, hashlib, json, os, pathlib, queue, sys, threading, time
sys.path.insert(0, BACKEND)
import app.models
from app.database import async_session, engine, init_db
from app.models.file_scan import FileEntry, FileLocation, ScanRoot
from app.services import file_scan as fs
from sqlalchemy import event, select, text, update

BASE = pathlib.Path(os.environ["TRIDEA_FILE_SCAN_BASE"])
MAIN_THREAD = threading.get_ident()
SQL = []
READS = []
REAL_OPEN = builtins.open

@event.listens_for(engine.sync_engine, "before_cursor_execute")
def capture_sql(conn, cursor, statement, parameters, context, executemany):
    SQL.append({"thread": threading.get_ident(), "statement": statement})

async def scan(root_id):
    async with async_session() as session:
        root = await session.get(ScanRoot, root_id)
        result = await fs.scan_root(session, root)
        await session.commit()
        return result

async def make_root():
    async with async_session() as session:
        root = ScanRoot(host_root="/fixture-content-io", include_glob="**/*", enabled=True)
        session.add(root)
        await session.commit()
        return root.id

def counters(result):
    return {key: getattr(result, key) for key in (
        "scanned", "new", "updated", "unchanged", "io_errors")}

async def facts():
    async with async_session() as session:
        rows = (await session.execute(text(
            "SELECT l.id AS location_id, l.rel_path, l.file_entry_id, l.size, l.mtime, "
            "l.first_seen, l.last_seen, l.status, e.sha256, e.is_text, e.content_text, "
            "e.content_bytes, e.truncated FROM file_locations l "
            "JOIN file_entries e ON e.id=l.file_entry_id ORDER BY l.rel_path"
        ))).mappings().all()
        entries = (await session.execute(text("SELECT count(*) FROM file_entries"))).scalar_one()
    return {row["rel_path"]: dict(row) for row in rows}, entries

async def main():
    await init_db()
'''


READY_BODY = r'''
import httpx
import app.main as main_mod
from app.services.health_probe import HealthProbe

root_id = await make_root()
target = BASE / "fresh.txt"
target.write_bytes(b"content-io readiness fixture\n")
windows = []
futures = []
incoming = queue.Queue()
loop = asyncio.get_running_loop()
phase = "new"

class SlowRead:
    def __init__(self, handle):
        self.handle = handle
        self.first = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return self.handle.__exit__(*args)

    def __getattr__(self, key):
        return getattr(self.handle, key)

    def read(self, size=-1):
        if self.first:
            self.first = False
            window = {"phase": phase, "size": size, "thread": threading.get_ident(),
                      "start": time.monotonic(), "submitted": threading.Event()}
            windows.append(window)
            incoming.put(window)
            assert window["submitted"].wait(1), "readiness requester did not submit"
            time.sleep(0.30)
            window["end"] = time.monotonic()
        return self.handle.read(size)

def slow_open(file, mode="r", *args, **kwargs):
    handle = REAL_OPEN(file, mode, *args, **kwargs)
    if os.fspath(file) == str(target) and mode == "rb":
        return SlowRead(handle)
    return handle

async def request_ready(window, submitted_at):
    response = await client.get("/api/health/ready")
    finished = time.monotonic()
    window["request"] = {"submitted_at": submitted_at, "finished": finished,
                         "ms": (finished - submitted_at) * 1000,
                         "status": response.status_code,
                         "ready": response.json().get("ready")}

def requester():
    while True:
        window = incoming.get()
        if window is None:
            return
        submitted_at = time.monotonic()
        future = asyncio.run_coroutine_threadsafe(request_ready(window, submitted_at), loop)
        futures.append(future)
        window["submitted"].set()

# 负控只把这三个只读函数调回同步执行，其余走盘/git to_thread 保持真实行为。
original_to_thread = asyncio.to_thread
content_functions = (fs.sha256_of, fs.is_text_file, fs.read_text_excerpt)
async def synchronous_content(function, *args, **kwargs):
    if function in content_functions:
        return function(*args, **kwargs)
    return await original_to_thread(function, *args, **kwargs)

probe = HealthProbe(lambda: pathlib.Path(os.environ["TRIDEA_DB_PATH"]))
assert probe.start()
main_mod._health_probe = probe
thread = threading.Thread(target=requester, name="content-ready-requester", daemon=True)
client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main_mod.app),
                           base_url="http://content-io", trust_env=False)
try:
    for _ in range(100):
        warm = await client.get("/api/health/ready")
        if warm.status_code == 200:
            break
        await asyncio.sleep(0.01)
    assert warm.status_code == 200, warm.text
    thread.start()
    if MODE == "synchronous-control":
        asyncio.to_thread = synchronous_content
    builtins.open = slow_open
    first = await scan(root_id)
    assert counters(first) == {"scanned": 1, "new": 1, "updated": 0,
                               "unchanged": 0, "io_errors": 0}, counters(first)
    # 同一 hash、mtime/size 不变的存量正文缺失，覆盖第二条 sniff/excerpt 分支。
    async with async_session() as session:
        await session.execute(update(FileEntry).values(content_text=None, is_text=None))
        await session.commit()
    phase = "backfill"
    second = await scan(root_id)
    assert counters(second) == {"scanned": 1, "new": 0, "updated": 1,
                                "unchanged": 0, "io_errors": 0}, counters(second)
    await asyncio.gather(*(asyncio.wrap_future(future) for future in futures))
finally:
    builtins.open = REAL_OPEN
    asyncio.to_thread = original_to_thread
    incoming.put(None)
    if thread.ident is not None:
        await asyncio.to_thread(thread.join, 2)
        assert not thread.is_alive()
    await client.aclose()
    assert await asyncio.to_thread(probe.stop), "health checker did not stop"

rows, entry_count = await facts()
assert rows["fresh.txt"]["content_text"] == "content-io readiness fixture\n"
assert entry_count == 1
assert len(windows) == 6, windows
assert [window["phase"] for window in windows] == ["new"] * 3 + ["backfill"] * 3
assert SQL and {item["thread"] for item in SQL} == {MAIN_THREAD}, SQL
result = {"mode": MODE, "main_thread": MAIN_THREAD,
          "sql_threads": sorted({item["thread"] for item in SQL}), "sql_count": len(SQL),
          "windows": [{key: value for key, value in window.items() if key != "submitted"}
                      for window in windows]}
print("RESULT " + json.dumps(result), flush=True)
await engine.dispose()
print(SENTINEL)
'''


SEMANTICS_BODY = r'''
# 已知的文件系统生成器顺序：跨 walk 批次后仍须逐文件消费，不并发预读。
order = ["tail.txt", "nul.blob", "blank", "huge.md", "copy.txt", "legacy.txt", "denied.txt"]
contents = {"tail.txt": b"alpha text\n", "nul.blob": b"\x00opaque", "blank": b"",
            "huge.md": b"H" * 70000, "copy.txt": b"alpha text\n",
            "legacy.txt": b"legacy content\n", "denied.txt": b"unreadable content\n"}
for name, content in contents.items():
    (BASE / name).write_bytes(content)
original_walk = os.walk
def known_walk(path, *args, **kwargs):
    if os.path.normcase(os.path.abspath(path)) == os.path.normcase(str(BASE)):
        yield str(BASE), [], list(order)
    else:
        yield from original_walk(path, *args, **kwargs)

class ReadCapture:
    def __init__(self, handle, name):
        self.handle, self.name = handle, name
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return self.handle.__exit__(*args)
    def __getattr__(self, key):
        return getattr(self.handle, key)
    def read(self, size=-1):
        READS.append({"name": self.name, "thread": threading.get_ident()})
        return self.handle.read(size)

attempts = []
def tracked_open(file, mode="r", *args, **kwargs):
    name = pathlib.Path(file).name
    if pathlib.Path(file).parent == BASE and mode == "rb":
        attempts.append(name)
        if name == "denied.txt":
            raise PermissionError("synthetic hash read denied")
        return ReadCapture(REAL_OPEN(file, mode, *args, **kwargs), name)
    return REAL_OPEN(file, mode, *args, **kwargs)

root_id = await make_root()
os.walk = known_walk
builtins.open = tracked_open
try:
    first = await scan(root_id)
    rows, count = await facts()
    assert counters(first) == {"scanned": 7, "new": 6, "updated": 0,
                               "unchanged": 0, "io_errors": 0}, counters(first)
    assert set(rows) == set(order) - {"denied.txt"} and count == 5, (rows, count)
    assert rows["tail.txt"]["content_text"] == "alpha text\n"
    assert rows["tail.txt"]["file_entry_id"] == rows["copy.txt"]["file_entry_id"]
    assert rows["nul.blob"]["is_text"] == 0 and rows["nul.blob"]["content_text"] is None
    assert rows["blank"]["is_text"] == 1 and rows["blank"]["content_text"] == ""
    assert rows["blank"]["content_bytes"] == 0 and rows["blank"]["truncated"] == 0
    assert rows["huge.md"]["content_text"] == "H" * 65536
    assert rows["huge.md"]["content_bytes"] == 70000 and rows["huge.md"]["truncated"] == 1
    consumed = [name for index, name in enumerate(attempts)
                if index == 0 or name != attempts[index - 1]]
    assert consumed == order, (consumed, order)
    assert attempts.count("copy.txt") == 1 and attempts.count("denied.txt") == 1, attempts
    initial_reads = len(READS)
    assert READS and all(item["thread"] != MAIN_THREAD for item in READS), READS

    # 模拟历史未抽正文；文件字节及 stat 不变，必须补抽而不能当 unchanged。
    async with async_session() as session:
        await session.execute(update(FileEntry).where(
            FileEntry.id == rows["legacy.txt"]["file_entry_id"]
        ).values(content_text=None, is_text=None))
        await session.commit()
    old_stat = (BASE / "tail.txt").stat()
    (BASE / "tail.txt").write_bytes(b"changed body and size\n")
    os.utime(BASE / "tail.txt", ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 2000000000))
    READS.clear()
    attempts.clear()
    second = await scan(root_id)
    changed, count = await facts()
    assert counters(second) == {"scanned": 7, "new": 0, "updated": 2,
                                "unchanged": 4, "io_errors": 0}, counters(second)
    assert count == 6
    assert changed["tail.txt"]["location_id"] == rows["tail.txt"]["location_id"]
    assert changed["tail.txt"]["first_seen"] == rows["tail.txt"]["first_seen"]
    assert changed["tail.txt"]["content_text"] == "changed body and size\n"
    assert changed["tail.txt"]["file_entry_id"] != changed["copy.txt"]["file_entry_id"]
    assert changed["copy.txt"]["content_text"] == "alpha text\n"
    assert changed["legacy.txt"]["content_text"] == "legacy content\n"
    assert changed["legacy.txt"]["file_entry_id"] == rows["legacy.txt"]["file_entry_id"]
    assert changed["legacy.txt"]["mtime"] == rows["legacy.txt"]["mtime"]
    assert set(attempts) == {"tail.txt", "legacy.txt", "denied.txt"}, attempts
    assert READS and all(item["thread"] != MAIN_THREAD for item in READS), READS
    assert SQL and {item["thread"] for item in SQL} == {MAIN_THREAD}, SQL

    # denied 的 hash 失败仍是原语义；移出夹具后只测六个已收录文件的稳态零读。
    order.remove("denied.txt")
    READS.clear()
    attempts.clear()
    SQL.clear()
    third = await scan(root_id)
    scan_sql = list(SQL)
    steady, count = await facts()
    assert counters(third) == {"scanned": 6, "new": 0, "updated": 0,
                               "unchanged": 6, "io_errors": 0}, counters(third)
    assert not READS and not attempts, (READS, attempts)
    assert steady == changed, (steady, changed)
    content_dml = [item["statement"] for item in scan_sql
                   if item["statement"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                   and any(table in item["statement"].lower()
                           for table in ("file_locations", "file_entries"))]
    assert not content_dml, content_dml
    assert SQL and {item["thread"] for item in SQL} == {MAIN_THREAD}, SQL
    print("RESULT " + json.dumps({"initial": counters(first), "modified": counters(second),
          "steady": counters(third), "initial_reads": initial_reads,
          "steady_content_reads": len(READS), "steady_content_dml": content_dml,
          "known_generator_order": consumed, "sql_threads": sorted({item["thread"] for item in SQL})}))
finally:
    os.walk = original_walk
    builtins.open = REAL_OPEN
    await engine.dispose()
print(SENTINEL)
'''


def _run(tmp_path: Path, body: str, *, mode: str = "candidate") -> dict:
    task_root = tmp_path.resolve()
    # tmp_path must be owned by the explicit test runner TEMP, never an old TEST_ROOT.
    assert task_root.is_relative_to(Path(os.environ["TEMP"]).resolve()), task_root
    base = task_root / "scan"
    base.mkdir()
    temp = task_root / "tmp"
    temp.mkdir()
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
                              "SYSTEMDRIVE", "NUMBER_OF_PROCESSORS"}}
    env.update({
        "TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp),
        "TRIDEA_DB_PATH": str(task_root / "isolated.db"),
        "TRIDEA_FILE_SCAN_BASE": str(base),
        "TRIDEA_REQ_STORE_DIR": str(task_root / "derived"),
        "DOCS_OUTPUT_DIR": str(task_root / "docs"),
        "LOCALAPPDATA": str(task_root / "local"),
        "APPDATA": str(task_root / "roaming"), "USERPROFILE": str(task_root / "profile"),
        "TRIDEA_ISSUE_INDEX": str(task_root / "issues.json"),
        "TRIDEA_ISSUE_INDEX_MD": str(task_root / "issues.md"),
        "TRIDEA_ISSUE_INDEX_LOG": str(task_root / "issues.log"),
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(BACKEND_ROOT), "TRIDEA_INTEGRITY_CHECK": "off",
        "TRIDEA_REQ_DERIVATION_SYNC": "0", "TRIDEA_FILE_EXECUTOR": "0",
        "TRIDEA_FILE_CAPTION_ENABLED": "0", "TRIDEA_FILE_SUMMARY_ENABLED": "0",
        "TRIDEA_FILE_SCAN_DISABLED": "1", "TRIDEA_SCAN_LAG_WATCHDOG": "0",
        "TRIDEA_FILE_SCAN_COMMIT_BATCH": "2", "TRIDEA_FILE_SCAN_WALK_BATCH": "2",
    })
    script = finalize(
        f"BACKEND = {str(BACKEND_ROOT)!r}\nMODE = {mode!r}\nSENTINEL = {SENTINEL!r}\n"
        + PRELUDE + textwrap.indent(bodyscript(body, strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    proc = subprocess.run([PYTHON, "-B", "-c", script], cwd=BACKEND_ROOT,
                          env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
    print(proc.stdout, end="")
    assert_ok(proc, ctx=f"content I/O {mode}")
    outputs = [line[7:] for line in proc.stdout.splitlines() if line.startswith("RESULT ")]
    assert len(outputs) == 1, proc.stdout
    return json.loads(outputs[0])


def _assert_responsive(result: dict) -> None:
    windows = result["windows"]
    assert windows and all(window["thread"] != result["main_thread"] for window in windows), (
        "content I/O blocked the event loop: reads ran on the loop thread", result)
    assert all(window["request"]["status"] == 200 and window["request"]["ready"] is True
               for window in windows), result
    assert all(window["start"] <= window["request"]["submitted_at"]
               <= window["request"]["finished"] <= window["end"] for window in windows), (
        "content I/O blocked the event loop: ready did not finish inside read", result)
    assert max(window["request"]["ms"] for window in windows) < 200, (
        "content I/O blocked the event loop: submission-to-response latency", result)


def test_slow_new_and_backfill_content_reads_leave_same_loop_ready_responsive(tmp_path):
    _assert_responsive(_run(tmp_path, READY_BODY))


def test_synchronous_content_negative_control_is_rejected(tmp_path):
    result = _run(tmp_path, READY_BODY, mode="synchronous-control")
    assert all(window["thread"] == result["main_thread"] for window in result["windows"])
    assert min(window["request"]["ms"] for window in result["windows"]) >= 250, result
    assert all(window["request"]["finished"] > window["end"] for window in result["windows"])
    with pytest.raises(AssertionError, match="content I/O blocked the event loop"):
        _assert_responsive(result)
    print("NEGATIVE_CONTROL rejected synchronous content I/O")


def test_content_semantics_dedup_updates_backfill_and_unchanged_zero_reads(tmp_path):
    _run(tmp_path, SEMANTICS_BODY)
