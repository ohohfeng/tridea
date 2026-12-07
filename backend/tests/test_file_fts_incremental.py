"""增量 FTS 同步验收（卡 task-5，2026-11-22）。

## 这套测试在防什么

旧实现只要本轮有 ≥1 个文件变更，就在收尾执行全量
`INSERT INTO file_fts(file_fts) VALUES('rebuild')`：7.7 万文档重建期间持
SQLite 单写锁数分钟 ⇒ 所有写请求 503（2026-11-22 05:00 实测）。所以每条验收
都必须**能真的失败**：

  a. 新增文件 ⇒ 搜索命中（且走逐行 INSERT，不是全量 rebuild）；
  b. 改内容 ⇒ 旧词不再命中、新词命中（delete 用旧值 + insert 新值）；
  c. src 行被删（purge 语义）⇒ 从索引删掉、不再命中；
  d. 每一步之后 rank=1 完整性校验都通过；
  e. 增量路径**没有**调用全量 rebuild（monkeypatch 计数；另带负向对照证明计数会红）；
  f. 注入错值 delete（传新值而非旧值）⇒ rank=1 失败 ⇒ 自动回退全量 rebuild
     且最终搜索结果正确；
  g. 分批：batch_size=2 时 5 行必须 ≥3 次 DBAPI commit（禁止整轮一个事务）；
  h. r16/r20/r25 的冻结源码锚仍在（回归命令见交付报告）。

## 为什么用 rank=1（不是卡面最初的裸形态）

实测（SQLite 3.53.1）：external content 表上裸
`INSERT INTO file_fts(file_fts) VALUES('integrity-check')` 只查索引内部一致性 ——
「内容表已更新但索引陈旧」与「delete 传错旧值」两种坏态都返回 OK（假绿）。
SQLite 文档 §6.7：external content 表只有
`INSERT INTO ft(ft, rank) VALUES('integrity-check', 1)` 才把索引与内容表比对。

## 校验降频（Lead 2026-11-22 裁决 B）

rank=1 是全索引比对（7.7 万行实测 4.3s），不能每轮跑。默认 `dirty` 模式：
增量前建 `.file-fts-dirty`、成功后删；只有「上轮被打断（标记存在）」或「本次
走了回退」才校验。env `TRIDEA_FILE_FTS_INTEGRITY=always|dirty|off`。

## 隔离纪律

子进程 + `TRIDEA_DB_PATH` 临时库 + `TRIDEA_FILE_SCAN_BASE` 临时目录；不启动
服务、不打现役 8010、不碰生产库与真实扫描根。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
SOURCE = BACKEND_ROOT / "app" / "api" / "files.py"

PRELUDE = r'''
import asyncio, logging, os, pathlib, sqlite3, sys, time
from datetime import datetime
sys.path.insert(0, r'@@BACKEND@@')
import app.models  # noqa: F401
from app.database import init_db, async_session, engine
from app.models.file_scan import (
    FileEntry, FileLocation, FileNote, FileScanRun, FileSearchSrc, ScanRoot,
)
from app.services import file_scan as svc
from app.api import files as api
from sqlalchemy import event, select, text

SENTINEL = "__SUBPROC_OK__"
BASE = pathlib.Path(os.environ["TRIDEA_FILE_SCAN_BASE"])
SQL = []          # before_cursor_execute 的语句原文
LOGS = []         # tridea.files 日志消息
COMMITS = []      # DBAPI commit 次数（分批提交判据）


class _LogCap(logging.Handler):
    def emit(self, record):
        LOGS.append(record.getMessage())


def install_capture():
    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _cap(conn, cursor, statement, parameters, context, executemany):
        SQL.append(statement)

    @event.listens_for(engine.sync_engine, "commit")
    def _commit(conn):
        COMMITS.append(1)

    lg = logging.getLogger("tridea.files")
    lg.setLevel(logging.INFO)
    lg.addHandler(_LogCap())


def take_sql():
    out = list(SQL)
    SQL.clear()
    return out


def rebuild_stmts(stmts):
    """全量 rebuild 语句（task-5 的兜底路径；增量路径必须 0 条）。"""
    return [s for s in stmts
            if "file_fts" in s.lower() and "values('rebuild')" in s.lower()]


def integrity_stmts(stmts):
    """rank=1 完整性校验语句。"""
    return [s for s in stmts
            if "file_fts" in s.lower() and "integrity-check" in s.lower()]


def incremental_stmts(stmts):
    """FTS5 external-content 逐行插入（增量同步的主协议）。"""
    return [s for s in stmts if "insert into file_fts(rowid" in s.lower()]


def delete_stmts(stmts):
    """FTS5 external-content 的 delete 命令（必须带旧值）。"""
    return [s for s in stmts
            if "insert into file_fts(file_fts, rowid" in s.lower()
            and "values('delete'" in s.lower()]


def write_files(files: dict):
    for rel, content in files.items():
        p = BASE / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


async def make_root(host_root="/fixture", include_glob="**/*"):
    async with async_session() as s:
        root = ScanRoot(host_root=host_root, include_glob=include_glob, enabled=True)
        s.add(root)
        await s.commit()
        await s.refresh(root)
        return root.id


async def new_run(root_id):
    async with async_session() as s:
        run = FileScanRun(root_id=root_id, status="running", started_at=datetime.utcnow())
        s.add(run)
        await s.commit()
        await s.refresh(run)
        return run.id


async def scan_once(root_id):
    """跑一整轮 run_scan_worker（含收尾 FTS 同步），返回 (结果, 本轮 SQL)。"""
    take_sql()
    res = await api.run_scan_worker(await new_run(root_id))
    return res, take_sql()


async def fts_hits(token):
    async with async_session() as s:
        rows = (await s.execute(text(
            "SELECT s.location_id FROM file_fts f JOIN file_search_src s ON s.rid = f.rowid "
            "WHERE file_fts MATCH :q"), {"q": token})).all()
    return [r[0] for r in rows]


async def loc_id_by_suffix(suffix):
    async with async_session() as s:
        rows = (await s.execute(text("SELECT id, host_path FROM file_locations"))).all()
    hits = [r[0] for r in rows if (r[1] or "").endswith(suffix)]
    assert len(hits) == 1, (suffix, rows)
    return hits[0]


async def integrity_ok():
    """直接执行 rank=1 校验（独立 session）；失败返回 False。"""
    try:
        async with async_session() as s:
            await s.execute(text(api.FTS_INTEGRITY_CHECK_SQL))
            await s.commit()
        return True
    except Exception:  # noqa: BLE001
        return False


def marker_path():
    return api._fts_dirty_marker()
'''.replace("@@BACKEND@@", str(BACKEND_ROOT))


def run_script(body: str, *, env_extra: dict | None = None, timeout: int = 240):
    """在隔离子进程里跑一段 body（临时库 + 临时扫描根 + SQL/日志/commit 捕获）。"""
    script = (
        "import asyncio, os, sys\n"
        + PRELUDE
        + "\nasync def main():\n"
        "    await init_db()\n"
        "    install_capture()\n"
        + textwrap.indent(bodyscript(textwrap.dedent(body).strip(), strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    script = finalize(script)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-fts-incr-"))
    base = tmp / "scanroot"
    base.mkdir()
    env = dict(os.environ)
    env.update({
        "TRIDEA_DB_PATH": str(tmp / "fts-incr.db"),
        "TRIDEA_FILE_SCAN_BASE": str(base),
        "TRIDEA_FILE_CAPTION_ENABLED": "0",   # 图注路径不参与本卡（r16 单独覆盖）
        "PYTHONPATH": str(BACKEND_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    env.pop("TRIDEA_TOKEN", None)
    env.pop("TRIDEA_FILE_FTS_INTEGRITY", None)
    if env_extra:
        env.update(env_extra)
    try:
        return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                              env=env, cwd=str(BACKEND_ROOT), timeout=timeout)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# a · 新增文件 → 增量同步进索引 → 搜索命中
# ---------------------------------------------------------------------------

A_BODY = r'''
write_files({"notes/a.txt": "alphauniquefirst 内容 patch one\n"})
root = await make_root()
res, sql = await scan_once(root)
print("A res=%s rebuild=%d integrity=%d increment=%d" %
      (res, len(rebuild_stmts(sql)), len(integrity_stmts(sql)), len(incremental_stmts(sql))))
assert res["status"] == "complete", res
assert res["new"] == 1, res
loc = await loc_id_by_suffix("/notes/a.txt")
hits = await fts_hits('"alphauniquefirst"')
print("A hits=%s loc=%s" % (hits, loc))
assert loc in hits, ("新增文件必须被同步进 FTS 索引", hits)
# 主路径必须是逐行 INSERT INTO file_fts(rowid, ...) —— 不是全量 rebuild
assert incremental_stmts(sql), ("增量路径必须走 FTS5 external-content 逐行插入", sql)
assert not rebuild_stmts(sql), ("有变更不得再跑全量 rebuild", rebuild_stmts(sql))
# 裁决 B：正常增量路径不跑 rank=1
assert not integrity_stmts(sql), ("正常增量路径不得跑 rank=1 校验", integrity_stmts(sql))
# 一轮成功后「未收尾」脏标记必须清掉
assert not marker_path().exists(), ("增量成功后脏标记必须清理", marker_path())
# d：增量之后索引与内容表一致
assert await integrity_ok(), "增量同步后 rank=1 校验必须通过"
print(SENTINEL)
'''


def test_a_added_file_is_searchable_via_incremental():
    assert_ok(run_script(A_BODY), ctx="a 新增文件增量同步")


# ---------------------------------------------------------------------------
# b · 改内容 → 旧词不再命中、新词命中（delete 旧值 + insert 新值）
# ---------------------------------------------------------------------------

B_BODY = r'''
write_files({"notes/b.txt": "olduniquebeta 第一版内容\n"})
root = await make_root()
res1, _ = await scan_once(root)
assert res1["status"] == "complete", res1
loc = await loc_id_by_suffix("/notes/b.txt")
assert loc in await fts_hits('"olduniquebeta"'), "首轮新词必须命中"

(BASE / "notes/b.txt").write_text("newuniquegamma 第二版内容\n", encoding="utf-8")
res2, sql = await scan_once(root)
print("B res=%s rebuild=%d delete=%d increment=%d" %
      (res2, len(rebuild_stmts(sql)), len(delete_stmts(sql)), len(incremental_stmts(sql))))
assert res2["status"] == "complete", res2
assert res2["updated"] == 1, res2
# 更新必须「先按旧值 delete，再插新值」
assert delete_stmts(sql), ("更新必须先执行 FTS5 delete 命令（旧值）", sql)
assert incremental_stmts(sql), ("更新必须插入新值", sql)
assert not rebuild_stmts(sql), ("更新应走增量，不得全量 rebuild", rebuild_stmts(sql))
# 旧词必须真的不再命中、新词必须命中
old_hits = await fts_hits('"olduniquebeta"')
new_hits = await fts_hits('"newuniquegamma"')
print("B old=%s new=%s" % (old_hits, new_hits))
assert old_hits == [], ("旧正文不得再命中（delete 没生效/没有重建索引）", old_hits)
assert loc in new_hits, ("新正文必须命中", new_hits)
assert await integrity_ok(), "更新后 rank=1 校验必须通过"
print(SENTINEL)
'''


def test_b_updated_content_old_word_gone_new_word_hits():
    assert_ok(run_script(B_BODY), ctx="b 改内容增量同步")


# ---------------------------------------------------------------------------
# c · src 行被删（purge 语义）→ 从索引里删掉 → 不再命中
# ---------------------------------------------------------------------------

C_BODY = r'''
write_files({"notes/c.txt": "removeduniquedelta 会从索引消失\n"})
root = await make_root()
res1, _ = await scan_once(root)
assert res1["status"] == "complete", res1
loc = await loc_id_by_suffix("/notes/c.txt")
assert loc in await fts_hits('"removeduniquedelta"'), "首轮必须命中"

# 模拟 purge：location 行被真删（不是标 missing）⇒ 对应 src 行成为孤儿
async with async_session() as s:
    await s.execute(text("DELETE FROM file_locations WHERE id = :i"), {"i": loc})
    await s.commit()

async with async_session() as s:
    stats = await svc.rebuild_search_src(s)          # 无 scope = 旧调用方语义
    changes = svc.take_fts_changes(s)
    print("C stats=%s changes=%s" % (stats, changes))
    assert stats["removed"] == 1, stats
    assert len(changes) == 1 and changes[0]["kind"] == "removed", changes
    assert changes[0]["rid"] is not None, changes
    assert changes[0]["old_filename"] == "c.txt", changes
    assert "removeduniquedelta" in (changes[0]["old_content_text"] or ""), \
        ("removed 变更必须携带旧正文（FTS5 delete 要旧值）", changes)
    st = await svc.sync_file_fts_incremental(s, changes, batch_size=2)
    print("C sync=%s" % (st,))
    assert st["removed"] == 1 and st["synced"] == 1, st

hits = await fts_hits('"removeduniquedelta"')
print("C hits=%s" % (hits,))
assert hits == [], ("removed 的 src 行必须同步从索引删掉", hits)
assert await integrity_ok(), "删除后 rank=1 校验必须通过"
print(SENTINEL)
'''


def test_c_removed_src_row_disappears_from_index():
    assert_ok(run_script(C_BODY), ctx="c 删除源行增量同步")


# ---------------------------------------------------------------------------
# d · 每一步（新增/更新/删除）之后 rank=1 校验都通过
# ---------------------------------------------------------------------------

D_BODY = r'''
write_files({"notes/d.txt": "integrityfirst 第一版词\n"})
root = await make_root()

res1, _ = await scan_once(root)
assert res1["status"] == "complete", res1
assert await integrity_ok(), "step1（新增）后 rank=1 必须通过"

(BASE / "notes/d.txt").write_text("integritysecond 第二版词\n", encoding="utf-8")
res2, _ = await scan_once(root)
assert res2["status"] == "complete", res2
assert res2["updated"] == 1, res2
assert await integrity_ok(), "step2（更新）后 rank=1 必须通过"

loc = await loc_id_by_suffix("/notes/d.txt")
async with async_session() as s:
    await s.execute(text("DELETE FROM file_locations WHERE id = :i"), {"i": loc})
    await s.commit()
async with async_session() as s:
    await svc.rebuild_search_src(s)
    changes = svc.take_fts_changes(s)
    assert changes and changes[0]["kind"] == "removed", changes
    await svc.sync_file_fts_incremental(s, changes)
assert await integrity_ok(), "step3（删除）后 rank=1 必须通过"
assert await fts_hits('"integritysecond"') == [], "删除后旧词不得再命中"
print(SENTINEL)
'''


def test_d_integrity_check_passes_after_each_step():
    assert_ok(run_script(D_BODY), ctx="d 每步 rank=1 校验")


# ---------------------------------------------------------------------------
# e · 增量路径不调用全量 rebuild（monkeypatch 计数 + 负向对照）
# ---------------------------------------------------------------------------

E_BODY = r'''
counts = {"full": 0}
real_full = api._fts_full_rebuild


async def counted_full(run_id=None):
    counts["full"] += 1
    return await real_full(run_id)


api._fts_full_rebuild = counted_full

write_files({"notes/e.txt": "enormaluniq first version\n"})
root = await make_root()
res1, sql1 = await scan_once(root)
assert res1["status"] == "complete", res1
assert counts["full"] == 0, ("首扫也不得全量 rebuild", counts)

(BASE / "notes/e.txt").write_text("enormaluniq second changed version\n", encoding="utf-8")
res2, sql2 = await scan_once(root)
assert res2["status"] == "complete", res2
assert res2["updated"] == 1, res2
assert counts["full"] == 0, ("增量路径不得调用全量 rebuild", counts)
assert not rebuild_stmts(sql1) and not rebuild_stmts(sql2), (sql1, sql2)
assert await fts_hits('"enormaluniq"'), "增量后新词必须命中"

# 负向对照：证明 counts 不是恒 0 的假判据 —— 注入「增量同步必失败」⇒ 必须走兜底。
real_sync = svc.sync_file_fts_incremental


async def boom_sync(session, changes, batch_size=None):
    raise RuntimeError("injected incremental sync failure")


svc.sync_file_fts_incremental = boom_sync
try:
    (BASE / "notes/e.txt").write_text("enormaluniq third changed again\n", encoding="utf-8")
    res3, sql3 = await scan_once(root)
finally:
    svc.sync_file_fts_incremental = real_sync
print("E counts=%s res3=%s" % (counts, res3))
assert res3["status"] == "complete", res3
assert counts["full"] == 1, ("增量失败必须回退全量 rebuild（否则计数是假判据）", counts)
assert len(rebuild_stmts(sql3)) == 1, ("兜底路径必须真的执行 rebuild", sql3)
assert any("FTS_SYNC_FALLBACK" in m for m in LOGS), ("回退必须留结构化 warning", LOGS)
print(SENTINEL)
'''


def test_e_incremental_path_never_calls_full_rebuild():
    assert_ok(run_script(E_BODY), ctx="e 增量不调用全量 rebuild + 负向对照")


# ---------------------------------------------------------------------------
# e2 · 正常增量路径不执行 rank=1（裁决 B 的降频判据）
# ---------------------------------------------------------------------------

E2_BODY = r'''
write_files({"notes/m.txt": "markeruniq first version\n"})
root = await make_root()
res1, sql1 = await scan_once(root)
assert res1["status"] == "complete", res1
assert not integrity_stmts(sql1), ("正常增量路径不得执行 rank=1", integrity_stmts(sql1))
assert not marker_path().exists(), ("成功后不得留脏标记", marker_path())
print(SENTINEL)
'''


def test_e2_normal_incremental_skips_rank1_check():
    assert_ok(run_script(E2_BODY), ctx="e2 正常路径不跑 rank=1")


# ---------------------------------------------------------------------------
# e3 · 上轮被打断（脏标记已存在）→ 本轮恰好跑一次 rank=1 → 通过后清标记
# ---------------------------------------------------------------------------

E3_BODY = r'''
write_files({"notes/m.txt": "markeruniq first version\n"})
root = await make_root()
res1, _ = await scan_once(root)
assert res1["status"] == "complete", res1

# 造「上轮同步被打断」：脏标记已存在
marker = marker_path()
marker.parent.mkdir(parents=True, exist_ok=True)
marker.write_text("interrupted-last-run", encoding="utf-8")
assert marker.exists()

(BASE / "notes/m.txt").write_text("markeruniq second changed version\n", encoding="utf-8")
LOGS.clear()
res2, sql2 = await scan_once(root)
ic = integrity_stmts(sql2)
print("E3 res=%s ic=%d logs=%s" % (res2, len(ic), [m for m in LOGS if "FTS_SYNC" in m]))
assert res2["status"] == "complete", res2
assert len(ic) == 1, ("脏标记存在 ⇒ 本轮必须恰好跑一次 rank=1", ic)
assert not rebuild_stmts(sql2), ("校验通过不应回退全量 rebuild", rebuild_stmts(sql2))
assert not marker.exists(), ("校验通过后脏标记必须清掉", marker)
assert any("integrity_trigger=dirty" in m for m in LOGS), \
    ("日志必须写明校验由脏标记触发", [m for m in LOGS if "FTS_SYNC" in m])
assert await fts_hits('"markeruniq"'), "增量后新词必须命中"
print(SENTINEL)
'''


def test_e3_dirty_marker_triggers_single_rank1_check():
    assert_ok(run_script(E3_BODY), ctx="e3 脏标记降频校验")


# ---------------------------------------------------------------------------
# f · 注入错值 delete → rank=1 失败 → 自动回退全量 rebuild 且结果正确
# ---------------------------------------------------------------------------

F_BODY = r'''
counts = {"full": 0}
real_full = api._fts_full_rebuild


async def counted_full(run_id=None):
    counts["full"] += 1
    return await real_full(run_id)


api._fts_full_rebuild = counted_full

write_files({"notes/f.txt": "falphabet old unique content sharedtail\n"})
root = await make_root()
res1, _ = await scan_once(root)
assert res1["status"] == "complete", res1
assert counts["full"] == 0, counts
assert await fts_hits('"falphabet"'), "首轮旧词必须命中"

# 新旧正文故意保留共同词（sharedtail/unique/content）：错值 delete 因此**静默**改坏
# 索引（不报错），只能被 rank=1 的「索引 vs 内容表」比对抓住 —— 这正是本用例要防的。
(BASE / "notes/f.txt").write_text(
    "fbrandnew changed unique payload sharedtail\n", encoding="utf-8")

# 注入「错值 delete」：FTS5 协议要求 delete 传**完整的旧值**，这里只传旧值的前半段。
# 实测：这种错值 delete 不报错、静默只删掉一部分 posting ⇒ 索引与内容表不一致，
# 只能被 rank=1 的「索引 vs 内容表」比对抓住（这正是校验门存在的理由）。
real_svc_rebuild = svc.rebuild_search_src


def _truncate_old_values(rows):
    for ch in rows:
        if ch.get("kind") == "updated":
            old = ch.get("old_content_text") or ""
            assert len(old) > 8, ("need old content to truncate", old)
            ch["old_content_text"] = old[: max(4, len(old) // 2)]
            return True
    return False


async def tampered_rebuild(session, *a, **k):
    stats = await real_svc_rebuild(session, *a, **k)
    info = session.info.get(svc.FTS_CHANGES_INFO_KEY) or []
    assert info, ("expected fts change rows", stats)
    assert _truncate_old_values(info), ("no updated change to truncate", info)
    return stats


svc.rebuild_search_src = tampered_rebuild
try:
    LOGS.clear()
    res2, sql2 = await scan_once(root)
finally:
    svc.rebuild_search_src = real_svc_rebuild

fallback_logs = [m for m in LOGS if "FTS_SYNC_FALLBACK" in m]
print("F res2=%s counts=%s fallback_logs=%s" % (res2, counts, fallback_logs))
assert res2["status"] == "complete", res2
assert counts["full"] == 1, ("错值 delete 必须被 rank=1 抓住并回退全量 rebuild", counts)
assert fallback_logs, ("回退必须留结构化 warning", LOGS)
assert "integrity_check_failed" in fallback_logs[0], \
    ("回退原因必须是校验失败（不是别的异常）", fallback_logs)
# 最终结果必须正确：旧词被 rebuild 清掉、新词命中、索引一致
old_hits = await fts_hits('"falphabet"')
new_hits = await fts_hits('"fbrandnew"')
print("F old=%s new=%s" % (old_hits, new_hits))
assert old_hits == [], ("回退 rebuild 后旧词必须消失", old_hits)
assert new_hits, ("回退 rebuild 后新词必须命中", new_hits)
assert await integrity_ok(), "回退 rebuild 之后 rank=1 必须通过"
print(SENTINEL)
'''


def test_f_wrong_delete_value_triggers_integrity_fallback():
    # always 模式：让本轮必跑 rank=1（注入的错值 delete 必须被校验门抓住）
    assert_ok(run_script(F_BODY, env_extra={"TRIDEA_FILE_FTS_INTEGRITY": "always"}),
              ctx="f 错值 delete → 校验失败 → 全量回退")


# ---------------------------------------------------------------------------
# g · 分批提交：batch_size=2、5 行 ⇒ ≥3 次 DBAPI commit（禁止整轮一个事务）
# ---------------------------------------------------------------------------

G_BODY = r'''
async def seed_locations(n=5):
    async with async_session() as s:
        for i in range(n):
            e = FileEntry(sha256=("%02d" % i) * 32, size=10, ext=".txt", category="文档",
                          content_text="batch content %d uniquebatch%04d" % (i, i),
                          content_bytes=10, truncated=False, is_text=True)
            s.add(e)
            await s.flush()
            s.add(FileLocation(file_entry_id=e.id, host_path="/fixture/g%d.txt" % i,
                               rel_path="g%d.txt" % i, size=10, mtime=1.0,
                               status="indexed"))
        await s.commit()


await seed_locations(5)
async with async_session() as s:
    stats = await svc.rebuild_search_src(s)
    changes = svc.take_fts_changes(s)
    print("G stats=%s n=%d" % (stats, len(changes)))
    assert stats["added"] == 5, stats
    assert len(changes) == 5, changes
    before = len(COMMITS)
    st = await svc.sync_file_fts_incremental(s, changes, batch_size=2)
    n_commits = len(COMMITS) - before
    print("G sync=%s commits=%d" % (st, n_commits))
    assert st["synced"] == 5 and st["batches"] == 3, st
    assert n_commits >= 3, ("每 2 行必须 commit 一次（禁止整轮一个事务）", n_commits)
    assert n_commits == 3, ("提交次数应等于 ceil(5/2)", n_commits)
assert await integrity_ok(), "分批同步后 rank=1 必须通过"
print(SENTINEL)
'''


def test_g_batched_commits_release_the_write_lock():
    assert_ok(run_script(G_BODY), ctx="g 分批提交")


# ---------------------------------------------------------------------------
# h · r16/r20/r25 冻结源码锚仍在（回归套件另跑，见交付命令）
# ---------------------------------------------------------------------------

def test_h_frozen_anchors_still_present():
    src = SOURCE.read_text(encoding="utf-8")
    # r16：图注补调的 src 同步必须仍在全量 rebuild SQL 之前（rb < fts）
    rb = src.find("await fs_service.rebuild_search_src(s)")
    full = src.find("INSERT INTO file_fts(file_fts) VALUES('rebuild')")
    assert rb > 0, "r16: caption src rebuild call missing"
    assert full > rb, "r16: full rebuild SQL must stay after caption src sync"
    # r20：SAVEPOINT 配对（32/36 缩进逐字）
    pair = ("                                async with s.begin_nested():\n"
            "                                    await fs_service.rebuild_search_src(s)")
    assert pair in src, "r20: savepoint pair changed"
    assert "                                await s.rollback()" not in src, \
        "r20/r16: main path must not rollback"
    # r25：主路径恰好一条结构化失败事件
    assert src.count("FTS_SYNC_FAILED") == 1, "r25: main path must keep exactly one event"
    # FTS 收尾必须先完成，再发布 run 终态；新 barrier 行为测试覆盖实际时序。
    worker = src[src.index("async def _run_scan_worker_body"):src.index("# 扫描收尾的 FTS 同步")]
    sync = worker.index("await _sync_file_fts_after_scan(")
    terminal = worker.index("r.status = terminal_status")
    finished = worker.index("r.finished_at =")
    assert sync < terminal < finished, "run completed before FTS cleanup"
    assert "r.status = \"complete\"" not in worker[:sync], "early complete status"
    # 兜底函数必须在 run_scan_worker 之后（r16 的 rb < fts 依赖源码顺序）
    assert src.find("async def _fts_full_rebuild") > src.find("async def run_scan_worker"), \
        "fallback rebuild helper must stay after run_scan_worker"
    # 校验必须是 rank=1 形态（裸形态对 external content 是假绿）
    assert "rank) VALUES('integrity-check', 1)" in src, "integrity check must use rank=1"
    # 回归文件仍在
    for name in ("test_r16_caption_fts_refresh.py", "test_r20_savepoint_and_count.py",
                 "test_r25_fts_sync_failed_event.py", "test_file_scan_incremental.py"):
        assert (BACKEND_ROOT / "tests" / name).exists(), name


# ---------------------------------------------------------------------------
# i · 卡 task-10：rebuild_search_src 必须**分页 + 列式**读（不再物化 ORM 对象）
#
# 旧实现一次 `.all()` 把 10 万行 `FileLocation`+`FileEntry` 物化成 ORM 对象、再同步
# for 循环：合成 10 万行实测单段连续占用 3.3s（生产 10 万文件稳态 ready 最长 6982ms）。
# 本用例的两条判据都能真的失败：
#   1) 分页：捕获到的 SQL 里必须出现 `ORDER BY <pk> ... LIMIT` 的四类读
#      （preload / reaper / src / row）；旧实现 0 条。
#   2) 列式：SELECT 里不许出现 `file_locations.rel_path` / `file_entries.content_bytes`
#      / `file_notes.summary` —— 这三列只有「物化整行 ORM 对象」时才会被选中。
# 另用「统计 asyncio.sleep(0) 让出次数」作运行时旁证：5 行 × 页大小 2 ⇒ 多页 ⇒ 必须让出。
# ---------------------------------------------------------------------------

I_BODY = r'''
write_files({"notes/i%d.txt" % n: "pageduniq content %d\n" % n for n in range(5)})
root = await make_root()

res1, _ = await scan_once(root)          # 首扫先落库（本用例判的是稳态第二次扫描的读路径）
assert res1["status"] == "complete" and res1["new"] == 5, res1

real_sleep = asyncio.sleep
sleeps = []


async def counting_sleep(delay=0, *a, **k):
    sleeps.append(delay)
    return await real_sleep(delay, *a, **k)


asyncio.sleep = counting_sleep
try:
    res, sql = await scan_once(root)
finally:
    asyncio.sleep = real_sleep
print("I res=%s sleeps=%d" % (res, len(sleeps)))
assert res["status"] == "complete", res
assert res["scanned"] == 5 and res["new"] == 0 and res["updated"] == 0, res

selects = [s for s in sql if s.lstrip().upper().startswith("SELECT")]

# ── 判据 1：四处大读都必须分页（旧实现一次 .all()，一条 ORDER BY/LIMIT 都没有）──
patterns = {
    "preload": ("LEFT OUTER JOIN file_entries", "ORDER BY file_locations.id"),
    "reaper": ("file_locations.status", "ORDER BY file_locations.id"),
    "src": ("ORDER BY file_search_src.rid",),
    "row": ("JOIN file_entries ON file_entries.id = file_locations.file_entry_id",
            "ORDER BY file_locations.id"),
}
for name, needles in patterns.items():
    assert any(all(n in s for n in needles) for s in selects), (
        "读路径必须分页（keyset）: " + name, needles, [s[:200] for s in selects])
print("I paged_sites=%d" % len(
    [1 for s in selects if "ORDER BY file_locations.id" in s
     or "ORDER BY file_search_src.rid" in s or "ORDER BY file_notes.id" in s]))
assert len(sleeps) >= 6, ("分页之间必须让出事件循环", len(sleeps))

# ── 判据 2：列式读取（不许物化整行 ORM 对象）──
for needle, why in (
    ("file_locations.rel_path", "FileLocation ORM 物化"),
    ("file_entries.content_bytes", "FileEntry ORM 物化"),
    ("file_notes.summary", "FileNote ORM 物化"),
):
    assert not any(needle in s for s in selects), (
        "不得物化 ORM 对象：" + why, needle)
# 正向对照：需要的列必须在（防"SELECT 变成别的表/空集"也蒙过）
assert any("file_locations.host_path" in s and "file_entries.content_text" in s
           for s in selects), [s[:200] for s in selects]
assert any("file_search_src.rid" in s and "file_search_src.location_id" in s
           for s in selects), [s[:200] for s in selects]
# 返回值仍是恰好 4 键（本卡不能扩返回契约）；无 scope 的旧调用方 0 变更 ⇒ 零变更清单
async with async_session() as s:
    st = await svc.rebuild_search_src(s)
    info = svc.take_fts_changes(s)
print("I stats=%s info_n=%d" % (st, len(info)))
assert set(st) == {"added", "updated", "removed", "unchanged"}, st
assert st["unchanged"] == 5 and st["added"] == 0 and st["updated"] == 0, st
assert info == [], ("0 变更不得产出 FTS 变更清单（零写语义）", info)
print(SENTINEL)
'''


def test_i_rebuild_search_src_is_paged_and_column_only():
    assert_ok(run_script(I_BODY, env_extra={"TRIDEA_FILE_SCAN_READ_BATCH": "2"}),
              ctx="i rebuild_search_src 分页 + 列式")


# ---------------------------------------------------------------------------
# j · 卡 task-10：分页写路径在「同一轮里既有 updated 又有 added」时仍正确
#
# 分段落库后新增行走 ORM flush、更新行走 Core UPDATE executemany —— 两条写路径
# 在同一轮里混用必须不冲突，且 FTS 增量清单/索引结果逐项正确（旧实现只有 updated
# 路径被覆盖，混合场景没测过）。
# ---------------------------------------------------------------------------

J_BODY = r'''
write_files({"notes/j%d.txt" % n: "juniqv1 content %d\n" % n for n in range(5)})
root = await make_root()
res1, _ = await scan_once(root)
assert res1["status"] == "complete" and res1["new"] == 5, res1

# 混合变更：2 个改内容（updated）+ 2 个新增（added）⇒ 同一轮 rebuild 两条写路径都走
(BASE / "notes/j0.txt").write_text("juniqv2 zero changed\n", encoding="utf-8")
(BASE / "notes/j1.txt").write_text("juniqv2 one changed\n", encoding="utf-8")
write_files({"notes/j5.txt": "juniqv2five brand new five\n",
             "notes/j6.txt": "juniqv2six brand new six\n"})

res2, sql = await scan_once(root)
print("J res=%s" % (res2,))
assert res2["status"] == "complete", res2
assert (res2["new"], res2["updated"]) == (2, 2), res2

async with async_session() as s:
    n = (await s.execute(text("SELECT count(*) FROM file_search_src"))).scalar()
print("J src_rows=%s" % n)
assert n == 7, ("新行必须落库、旧行不得丢", n)

# 索引必须同步正确：改后的新词命中 4 个（2 改 + 2 新增，trigram 是子串匹配）、
# 未变 3 行的旧内容仍在
v2 = await fts_hits('"juniqv2"')
print("J v2_hits=%d old_hits=%d" % (len(v2), len(await fts_hits('"juniqv1"'))))
assert len(v2) == 4, ("2 行改内容 + 2 行新增都必须命中新词", v2)
assert await fts_hits('"brand new five"'), "新增行必须可搜"
assert await fts_hits('"brand new six"'), "新增行必须可搜"
assert len(await fts_hits('"juniqv1"')) == 3, ("未变的 3 行旧内容必须仍在索引里")
print(SENTINEL)
'''


def test_j_mixed_added_and_updated_in_one_rebuild():
    assert_ok(run_script(J_BODY, env_extra={"TRIDEA_FILE_SCAN_READ_BATCH": "2"}),
              ctx="j 同一轮 added+updated 混合")
