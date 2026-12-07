"""卡 bf150798：`rebuild_search_src` 分页化后「写与读交错」的写锁窗回归。

## 这套测试防的是什么

`abf3106` 把三处大读分页化，但写也逐页发生（旧 `flush_page_writes`）：写事务从
**第一个有变更的页**打开、一直持到调用方 commit ⇒ 新增写锁窗 ≈ 该页之后剩余的
分页读时长。生产影子实测（214,944 文件、1 新增 1 更新）：另一连接写 **max 4505ms**
（证据 `X:/Workspace/_audit/tridea-sensitive-isolation-20261122/scan-window-writeprobe.json`）。
0 变更的扫描根本不开这个窗，所以「探测 0 失败」不能证明它不存在。

本文件冻结 5 条判据（每条都能真的失败）：

  1. **读与写必须错开**：第一条 DML 的时间戳必须晚于**最后一个分页 SELECT**。
     修前（HEAD）伪造夹具实测：第一条 DML 落在 location×entry 第 1 页，后面还有
     23 页 SELECT ⇒ 这条必红。
  2. **有变更扫描的写锁窗**（12,000 行 / 250 处变更，分布在前/中/后页）：
     另一条 sqlite3 连接（`busy_timeout=1000ms`）扫描期间写 **<1s 且 0 次 locked**；
     本连接「第一条 DML → 下一次 commit」的单段时长 **<300ms**。
  3. **0 变更零写**：rebuild 期间 DML = 0、commit = 0、changes 清单 = []。
  4. **SAVEPOINT（R20）语义不许退**：`begin_nested()` 内 rebuild **不得 commit**
     （实测 SQLAlchemy 2.0 在 savepoint 内 commit 不报错但会提交整个外层事务，
     savepoint 从此失去回滚能力）；块内抛错后 src 行必须原样回滚。
  5. **冻结契约**：返回恰好 4 键；`session.info` 变更清单元素键集不变。

## 夹具与「修前基线」怎么来的

12,000 行合成库（entry/location/src 各 12,000）：240 处正文变更（前页 0-2 /
中页 5995-6004 / 后页 11990-11999 + 均匀铺开）、5 个新增文件、5 个 src 孤儿
（location 行删除）。读批 500 ⇒ 每处分页 24 页。

为了让「剩余分页时长」**可确定性复现**（生产 10 万行 0.5–2s），body 给
`_paginate` 注入 60ms/页延迟：写窗是否跨页与延迟本身无关，延迟只是把生产窗口
放大到可测。修前（HEAD）同夹具实测：**lock span 1865.6ms / 探针 max 1185.3ms +
1 次 `database is locked`**；修后：**16.9ms / 71.1ms / 0 次**（交付报告附原始 JSON）。

## 隔离纪律

子进程 + `TRIDEA_DB_PATH` 临时库 + `TRIDEA_FILE_SCAN_BASE` 临时根；不启动服务、
不打 8010、不碰生产库 / vault。夹具不落磁盘文件（直接造 entry/location/src 行）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

#: 变更清单的冻结键集（`sync_file_fts_incremental` 的唯一合法输入）。
CHANGE_KEYS = {"rid", "kind", "old_filename", "old_content_text",
               "filename", "content_text"}

PRELUDE = r'''
import asyncio, json, sqlite3, sys, threading, time, uuid
from datetime import datetime
sys.path.insert(0, r'@@BACKEND@@')
import app.models  # noqa: F401
from sqlalchemy import event, text
from app.database import async_session, engine, init_db
from app.services import file_scan as fs

SENTINEL = "__SUBPROC_OK__"
DB = sys.argv[1]
CHANGE_KEYS = {"rid", "kind", "old_filename", "old_content_text",
               "filename", "content_text"}
N = 12000
N_UPDATED, N_ADDED, N_REMOVED = 240, 5, 5
SEED_TEXT = "seedcontent%05d " + "x" * 40
EVENTS = []          # ("dml"|"commit"|"read_page", monotonic)


def install_capture():
    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _cap(conn, cursor, statement, parameters, context, executemany):
        st = statement or ""
        head = st.lstrip()[:8].upper()
        if head.startswith(("INSERT", "UPDATE", "DELETE")):
            EVENTS.append(("dml", time.monotonic()))
        elif ("ORDER BY file_locations.id" in st
              or "ORDER BY file_search_src.rid" in st
              or "ORDER BY file_notes.id" in st):
            EVENTS.append(("read_page", time.monotonic()))

    @event.listens_for(engine.sync_engine, "commit")
    def _commit(conn):
        EVENTS.append(("commit", time.monotonic()))


async def _insert(conn, table, rows):
    for start in range(0, len(rows), 500):
        batch = rows[start:start + 500]
        keys = list(batch[0])
        sql = "INSERT INTO %s(%s) VALUES(%s)" % (
            table, ",".join(keys), ",".join(":" + k for k in keys))
        await conn.execute(text(sql), batch)


async def seed():
    """12,000 条 entry/location/src + 240 改 / 5 增 / 5 删；返回被删 src 的 location id。"""
    ids = [str(uuid.uuid4()) for _ in range(N)]
    must = list(range(0, 3)) + list(range(5995, 6005)) + list(range(11990, 12000))
    spread = [i for i in range(50, 11950, 50) if i not in set(must)]
    changed = sorted(set(must + spread[: N_UPDATED - len(must)]))
    assert len(changed) == N_UPDATED, len(changed)
    removed = list(range(11950, 11950 + N_REMOVED))
    assert not set(removed) & set(changed)

    entries, locations, srcs = [], [], []
    for i in range(N):
        entries.append({
            "id": ids[i], "sha256": "%064x" % i, "size": 100, "ext": ".txt",
            "category": "文档", "content_text": SEED_TEXT % i, "is_text": True,
            "content_bytes": 100, "truncated": False,
            "created_at": datetime(2026, 1, 1),
        })
        locations.append({
            "id": str(uuid.uuid4()), "file_entry_id": ids[i],
            "host_path": "/fixture/f%05d.txt" % i, "rel_path": "f%05d.txt" % i,
            "size": 100, "mtime": 1000.0, "status": "indexed",
            "origin_kind": "unknown", "ctime": 0.0, "st_dev": "", "st_ino": "",
            "created_at": datetime(2026, 1, 1), "updated_at": datetime(2026, 1, 1),
        })
        srcs.append({
            "location_id": locations[-1]["id"], "filename": "f%05d.txt" % i,
            "content_text": SEED_TEXT % i,
        })
    async with engine.begin() as conn:
        await _insert(conn, "file_entries", entries)
        await _insert(conn, "file_locations", locations)
        await _insert(conn, "file_search_src", srcs)
    async with engine.begin() as conn:
        for start in range(0, len(changed), 100):
            batch = [{"id": ids[i], "txt": "changedbody%05d " % i + "y" * 40}
                     for i in changed[start:start + 100]]
            await conn.execute(text(
                "UPDATE file_entries SET content_text=:txt WHERE id=:id"), batch)
        new_entries, new_locations = [], []
        for k in range(N_ADDED):
            eid, lid = str(uuid.uuid4()), str(uuid.uuid4())
            new_entries.append({
                "id": eid, "sha256": "a" * 60 + "%04d" % k, "size": 10,
                "ext": ".txt", "category": "文档",
                "content_text": "brandnew%05d " % k + "z" * 20,
                "is_text": True, "content_bytes": 10, "truncated": False,
                "created_at": datetime(2026, 1, 1),
            })
            new_locations.append({
                "id": lid, "file_entry_id": eid,
                "host_path": "/fixture/new%02d.txt" % k,
                "rel_path": "new%02d.txt" % k, "size": 10, "mtime": 2000.0,
                "status": "indexed", "origin_kind": "unknown", "ctime": 0.0,
                "st_dev": "", "st_ino": "",
                "created_at": datetime(2026, 1, 1), "updated_at": datetime(2026, 1, 1),
            })
        await _insert(conn, "file_entries", new_entries)
        await _insert(conn, "file_locations", new_locations)
        await conn.execute(text(
            "DELETE FROM file_locations WHERE rel_path IN (%s)"
            % ",".join(":r%d" % k for k in range(N_REMOVED))),
            {"r%d" % k: "f%05d.txt" % removed[k] for k in range(N_REMOVED)})
    async with engine.connect() as conn:
        await conn.execute(text(
            "CREATE TABLE IF NOT EXISTS probe_t "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, v INTEGER)"))
        await conn.commit()
    return changed, removed


class WriteProbe(threading.Thread):
    """另一条 sqlite3 连接（busy_timeout=1000ms）反复写 —— 测扫描期间写延迟。"""

    def __init__(self, db, timeout_s=1.0, interval_s=0.02):
        super().__init__(daemon=True)
        self.db = db
        self.timeout_s = timeout_s
        self.interval = interval_s
        self.results = []
        self._stop = threading.Event()
        self.first_done = threading.Event()

    def run(self):
        while not self._stop.is_set():
            t0 = time.monotonic()
            code, err = 200, ""
            try:
                conn = sqlite3.connect(self.db, timeout=self.timeout_s)
                try:
                    conn.execute("INSERT INTO probe_t(v) VALUES(1)")
                    conn.commit()
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                code, err = -1, "%s: %s" % (type(exc).__name__, exc)
            self.results.append({"ms": (time.monotonic() - t0) * 1000.0,
                                 "code": code, "err": err})
            self.first_done.set()
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()


def lock_spans_ms(events):
    """逐段「第一条 DML → 其后的 commit」时长（没等到 commit 的尾巴不算）。"""
    spans, start = [], None
    for kind, ts in events:
        if kind == "dml" and start is None:
            start = ts
        elif kind == "commit" and start is not None:
            spans.append((ts - start) * 1000.0)
            start = None
    return spans


async def verify_src_matches_entries():
    async with async_session() as s:
        n = (await s.execute(text("SELECT count(*) FROM file_search_src"))).scalar()
        bad = (await s.execute(text(
            "SELECT count(*) FROM file_search_src s "
            "JOIN file_locations l ON l.id = s.location_id "
            "JOIN file_entries e ON e.id = l.file_entry_id "
            "WHERE COALESCE(s.content_text,'') <> COALESCE(e.content_text,'')"))).scalar()
    return n, bad
'''.replace("@@BACKEND@@", str(BACKEND_ROOT))


BODY = r'''
await init_db()
install_capture()
changed_idx, removed_idx = await seed()

# ── 分页延迟注入：确定性复现生产「剩余分页时长」（见文件头）──────────────
real_paginate = fs._paginate


async def slow_paginate(*a, **k):
    async for page in real_paginate(*a, **k):
        yield page
        await asyncio.sleep(0.06)


fs._paginate = slow_paginate

# ══ 判据 1+2：有变更扫描 —— 读写错开 / 写锁窗 / 探针 ═════════════════════
EVENTS.clear()
probe = WriteProbe(DB)
probe.start()
assert probe.first_done.wait(timeout=10), "探针首写没跑起来"
async with async_session() as s:
    t0 = time.monotonic()
    stats = await fs.rebuild_search_src(s)
    changes = fs.take_fts_changes(s)
    await s.commit()
    elapsed_ms = (time.monotonic() - t0) * 1000.0
probe.stop()
probe.join(timeout=10)
fs._paginate = real_paginate

dml_ts = [ts for kind, ts in EVENTS if kind == "dml"]
read_ts = [ts for kind, ts in EVENTS if kind == "read_page"]
commit_ts = [ts for kind, ts in EVENTS if kind == "commit"]
spans = lock_spans_ms(EVENTS)
probe_ms = [r["ms"] for r in probe.results]
probe_fail = [r for r in probe.results if r["code"] != 200]
print("WINDOW elapsed=%.1fms stats=%s changes=%d dml=%d commit=%d "
      "spans=%s probe_n=%d probe_max=%.1f probe_fail=%d"
      % (elapsed_ms, stats, len(changes), len(dml_ts), len(commit_ts),
         [round(x, 1) for x in spans], len(probe_ms),
         max(probe_ms or [0]), len(probe_fail)))

# 判据 5（返回/清单契约）
assert set(stats) == {"added", "updated", "removed", "unchanged"}, stats
assert stats == {"added": 5, "updated": 240, "removed": 5, "unchanged": 11755}, stats
assert len(changes) == 250, len(changes)
kinds = {}
for ch in changes:
    assert set(ch) == CHANGE_KEYS, ("清单元素键集变了", sorted(ch))
    assert isinstance(ch["rid"], int) and ch["rid"] is not None, ch
    kinds[ch["kind"]] = kinds.get(ch["kind"], 0) + 1
    if ch["kind"] in ("updated", "removed"):
        assert ch["old_filename"] is not None, ("旧值缺失（FTS5 delete 必须旧值）", ch)
    if ch["kind"] in ("added", "updated"):
        assert ch["content_text"] is not None, ch
    else:
        assert ch["content_text"] is None and ch["filename"] is None, ch
assert kinds == {"updated": 240, "added": 5, "removed": 5}, kinds

# 判据 1：第一条 DML 必须晚于最后一个分页 SELECT（修前第一位 DML 落地时还剩 23 页）
assert dml_ts and read_ts, (len(dml_ts), len(read_ts))
assert min(dml_ts) > max(read_ts), (
    "写与读仍在交错：第一条 DML 早于最后一个分页读 —— 写事务会横跨剩余分页",
    round((min(dml_ts) - max(read_ts)) * 1000.0, 1))

# 判据 2a：本连接单次写锁窗 <300ms（修前同夹具 1865.6ms）
assert spans, "有变更却测不到任何写锁窗（判据失效）"
assert max(spans) < 300.0, ("单次写锁持有 ≥300ms", spans)

# 判据 2b：另一连接写 <1s 且 0 次 locked（修前 max 1185.3ms + 1 次 locked）
assert probe_ms, "探针没有样本"
assert max(probe_ms) < 1000.0, ("扫描期间另一连接写 ≥1s", max(probe_ms), probe_fail)
assert not probe_fail, ("扫描期间另一连接写被 locked", probe_fail[:2])

# 判据 2c：写阶段确实分批 commit（read/write 批都是 100/500 ⇒ 至少 3 批）
assert len(dml_ts) >= 3 and len(commit_ts) >= 3, (
    "写阶段没有分批 commit（单事务 = 长写锁窗）", len(dml_ts), len(commit_ts))

# 落库正确性（独立 SQL 校验：src 与 entry 逐行一致、行数不变）
n_src, n_bad = await verify_src_matches_entries()
assert (n_src, n_bad) == (12000, 0), (n_src, n_bad)

# ══ 判据 3：0 变更零写 ══════════════════════════════════════════════════
EVENTS.clear()
async with async_session() as s:
    stats2 = await fs.rebuild_search_src(s)
    changes2 = fs.take_fts_changes(s)
    events_inside = list(EVENTS)
    await s.commit()
dml2 = [e for e in events_inside if e[0] == "dml"]
commit2 = [e for e in events_inside if e[0] == "commit"]
print("ZERO stats=%s dml=%d commit=%d changes=%d"
      % (stats2, len(dml2), len(commit2), len(changes2)))
assert stats2 == {"added": 0, "updated": 0, "removed": 0, "unchanged": 12000}, stats2
assert changes2 == [], ("0 变更不得产出 FTS 变更清单", changes2[:2])
assert dml2 == [], ("0 变更 rebuild 发了 DML", dml2[:2])
assert commit2 == [], ("0 变更 rebuild 发了 commit（零写语义）", commit2[:2])

# ══ 判据 4：SAVEPOINT（R20）—— 内层不许 commit、抛错必须能回滚 ═════════
async with engine.begin() as conn:
    await conn.execute(text(
        "UPDATE file_entries SET content_text='savepointchanged 00000' "
        "WHERE id = (SELECT file_entry_id FROM file_locations "
        "WHERE rel_path='f00000.txt')"))
async with async_session() as s:
    before_txt = (await s.execute(text(
        "SELECT s.content_text FROM file_search_src s "
        "JOIN file_locations l ON l.id = s.location_id "
        "WHERE l.rel_path='f00000.txt'"))).scalar()
EVENTS.clear()
stats3 = None
async with async_session() as s:
    try:
        async with s.begin_nested():
            stats3 = await fs.rebuild_search_src(s)
            inner_commits = [e for e in EVENTS if e[0] == "commit"]
            raise RuntimeError("injected after rebuild (savepoint rollback probe)")
    except RuntimeError:
        pass
    await s.rollback()
print("SAVEPOINT stats=%s inner_commits=%d" % (stats3, len(inner_commits)))
assert stats3 is not None and stats3["updated"] == 1, stats3
assert inner_commits == [], (
    "begin_nested() 内 rebuild 发了 commit —— SAVEPOINT 失去回滚能力（R20 语义退化）",
    len(inner_commits))
async with async_session() as s:
    after_txt = (await s.execute(text(
        "SELECT s.content_text FROM file_search_src s "
        "JOIN file_locations l ON l.id = s.location_id "
        "WHERE l.rel_path='f00000.txt'"))).scalar()
assert after_txt == before_txt, (
    "savepoint rollback 后 src 被提前提交（应保持 rebuild 前的旧值）", before_txt, after_txt)
print(SENTINEL)
'''


def run_probe() -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, sys\n"
        + PRELUDE
        + "\nasync def main():\n"
        + textwrap.indent(bodyscript(textwrap.dedent(BODY).strip(), strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    script = finalize(script)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-src-window-"))
    env = dict(os.environ)
    env.update({
        "TRIDEA_DB_PATH": str(tmp / "src-window.db"),
        "TRIDEA_FILE_SCAN_BASE": str(tmp / "scanroot"),
        "PYTHONPATH": str(BACKEND_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "TRIDEA_FILE_CAPTION_ENABLED": "0",
        "TRIDEA_FILE_SCAN_READ_BATCH": "500",     # 12k / 500 ⇒ 每处分页 24 页
        "TRIDEA_FILE_SCAN_WRITE_BATCH": "100",    # 240 updated ⇒ 至少 3 批
        "TRIDEA_INTEGRITY_CHECK": "off",
    })
    (tmp / "scanroot").mkdir()
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run(
        [PYTHON, "-B", "-c", script, env["TRIDEA_DB_PATH"]],
        capture_output=True, text=True, env=env, cwd=str(BACKEND_ROOT), timeout=300,
    )


def test_01_rebuild_search_src_defers_all_writes_until_after_reads():
    """判据 1–5：读/写错开、写锁窗 <300ms、探针 <1s、0 变更零写、SAVEPOINT 不 commit。"""
    proc = run_probe()
    assert_ok(proc, ctx="src write window (read/write ordering + savepoint)")
    out = proc.stdout or ""
    # 把实测数字落进输出，便于交付报告引用（父进程只做 rc+哨兵，判据全在子进程）
    for line in out.splitlines():
        if line.startswith(("WINDOW ", "ZERO ", "SAVEPOINT ")):
            print(line)