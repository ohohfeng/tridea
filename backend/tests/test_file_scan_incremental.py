"""增量文件巡检验收（R-20261122-03 / task-1，2026-11-22）。

## 这套测试在防什么

文件巡检的失效模式**全是静默的**：未变的 46k 行仍被回写 last_seen、每轮都跑一次
全量 FTS rebuild、reaper 与 src 同步全表载入 —— 它们都不报错，只是让整站
（写 503 / 读超时 / ready=false）不可用。所以每条验收都必须**能真的失败**：

  1. 首扫行数 = 独立 `os.walk` 复算（不读库自证）；
  2. 二次 0 变更 ⇒ `unchanged=N`、`updated=0`，且 file_locations/file_entries
     **零 DML**（逐列快照 + SQL 语句捕获双判据；旧实现会 UPDATE 320 次 last_seen，
     本用例必红）；
  3. 改 1 个文件 ⇒ 只有 1 行 location 变、src updated=1、FTS rebuild 后新词命中；
  4. 删 1 个文件 ⇒ 只有该行 status=missing，行不删；
  5. glob / 软链（junction）/ .git / 裸仓库语义回归 + 被排除行的 purge（连 src 一起删）；
  6. 分批提交（批次=2）⇒ commit 次数 ≥ 文件数/2，无半行；异常路径保留已提交批、
     run 标 failed 并写 error_message，后续扫描能自愈；
  7. （api 层）0 变更 run 不执行 `INSERT INTO file_fts(rebuild)`；多根任一有变更才
     rebuild 一次；有变更后搜索新词命中。

## 隔离纪律

子进程 + `TRIDEA_DB_PATH` 临时库 + `TRIDEA_FILE_SCAN_BASE` 临时目录，不启动服务、
不打 8010、不碰生产库与真实文件。多根用例用原生模式（根 = 临时真实目录）。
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

#: 夹具文件数（卡面要求 300–800；测试首扫 + 二次扫描都在这个量级）。
N_FILES = 320


# ---------------------------------------------------------------------------
# 子进程装置：临时库 / 临时扫描根 / 可选 junction / 可选原生多根
# ---------------------------------------------------------------------------

PRELUDE = r'''
import asyncio, logging, os, pathlib, re, sys, time
from datetime import datetime, timedelta
sys.path.insert(0, r'@@BACKEND@@')
import app.models  # noqa: F401
from app.database import init_db, async_session, engine
from app.models.file_scan import (
    FileEntry, FileLocation, FileScanRun, FileSearchSrc, ScanRoot,
)
from app.services import file_scan as svc
from app.api import files as files_api
from sqlalchemy import event, select, text

SENTINEL = "__SUBPROC_OK__"
BASE = (pathlib.Path(os.environ["TRIDEA_FILE_SCAN_BASE"])
        if os.environ.get("TRIDEA_FILE_SCAN_BASE") else None)

LOC_COLS = ("id", "file_entry_id", "host_path", "rel_path", "root_id", "size", "mtime",
            "ctime", "status", "first_seen", "last_seen", "origin_kind", "matched_rule_id")
DML = []          # INSERT/UPDATE/DELETE 语句
SEL = []          # SELECT 语句（只用于"有没有退回逐文件查库"的判据）
LOGS = []         # tridea.files 日志消息


class _LogCap(logging.Handler):
    def emit(self, record):
        LOGS.append(record.getMessage())


def install_capture():
    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _cap(conn, cursor, statement, parameters, context, executemany):
        head = statement.lstrip().upper()
        if head.startswith(("INSERT", "UPDATE", "DELETE")):
            DML.append(statement)
        elif head.startswith("SELECT"):
            SEL.append(statement)
    lg = logging.getLogger("tridea.files")
    lg.setLevel(logging.INFO)
    lg.addHandler(_LogCap())


def take_sql():
    out = {"dml": list(DML), "sel": list(SEL)}
    DML.clear()
    SEL.clear()
    return out


async def make_root(host_root="/fixture", include_glob="**/*", exclude_glob="", enabled=True):
    async with async_session() as s:
        root = ScanRoot(host_root=host_root, include_glob=include_glob,
                        exclude_glob=exclude_glob, enabled=enabled)
        s.add(root)
        await s.commit()
        await s.refresh(root)
        return root.id


async def scan(root_id):
    """扫一次（scan_root 自己按批 commit；这里再 commit 是因为测试会话可能还有别的写）。"""
    async with async_session() as s:
        root = (await s.execute(select(ScanRoot).where(ScanRoot.id == root_id))).scalar_one()
        res = await svc.scan_root(s, root)
        await s.commit()
        return res


async def new_run(root_id):
    async with async_session() as s:
        run = FileScanRun(root_id=root_id, status="running", started_at=datetime.utcnow())
        s.add(run)
        await s.commit()
        await s.refresh(run)
        return run.id


async def run_row(run_id):
    async with async_session() as s:
        return (await s.execute(select(FileScanRun).where(FileScanRun.id == run_id))).scalar_one()


async def rows_by_path():
    """file_locations 全列快照（raw SQL，绕过 ORM identity map）。"""
    async with async_session() as s:
        rows = (await s.execute(
            text("SELECT " + ",".join(LOC_COLS) + " FROM file_locations"))).mappings().all()
    return {r["host_path"]: dict(r) for r in rows}


async def table_counts():
    async with async_session() as s:
        return {t: (await s.execute(text("SELECT count(*) FROM " + t))).scalar()
                for t in ("file_locations", "file_entries", "file_search_src", "file_scan_runs")}


def walk_rels():
    out = []
    for dp, dn, fn in os.walk(str(BASE), followlinks=False):
        for f in fn:
            p = os.path.join(dp, f)
            if os.path.islink(p):
                continue
            out.append(os.path.relpath(p, str(BASE)).replace("\\", "/"))
    return sorted(out)


async def rebuild_fts():
    async with async_session() as s:
        await s.execute(text("INSERT INTO file_fts(file_fts) VALUES('rebuild')"))
        await s.commit()


async def fts_hits(token):
    async with async_session() as s:
        rows = (await s.execute(text(
            "SELECT s.location_id FROM file_fts f JOIN file_search_src s ON s.rid = f.rowid "
            "WHERE file_fts MATCH :q"), {"q": token})).all()
    return [r[0] for r in rows]


def fts_rebuild_dml(sql):
    """从 DML 列表里挑出「全量 FTS 索引重建」语句（R-20261122-03 的门控对象）。

    task-5（2026-11-22）：有变更已改走 FTS5 逐行增量同步（`INSERT INTO
    file_fts(rowid, ...)`），这里**只认全量 rebuild**（`VALUES('rebuild')`）——
    否则增量同步的 INSERT 会被误算成 rebuild，判据说不清「重建了几次」。
    """
    return [st for st in sql["dml"]
            if "file_fts" in st.lower()
            and st.lstrip().upper().startswith("INSERT")
            and "values('rebuild')" in st.lower()]


def per_file_loc_selects(sql):
    """数"引用了 file_locations 的 SELECT"：预载/范围查询是常数条，逐文件查库会爆炸。"""
    return [st for st in sql["sel"] if "file_locations" in st.lower()]
'''

PRELUDE = PRELUDE.replace("@@BACKEND@@", str(BACKEND_ROOT))


def _script(body: str) -> str:
    script = (
        "import asyncio, os, sys\n"
        + PRELUDE
        + "\nasync def main():\n"
        "    await init_db()\n"
        "    install_capture()\n"
        + textwrap.indent(bodyscript(textwrap.dedent(body).strip(), strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    return finalize(script)


def _mkfiles(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


def _bulk_files(n: int = N_FILES) -> dict[str, str]:
    return {
        f"docs/d{i % 8}/note-{i}.md": f"# note {i}\n\nbody token{i:04d} 内容"
        for i in range(n)
    }


def run_script(body: str, *, files: dict[str, str] | None = None,
               native_roots: dict[str, dict[str, str]] | None = None,
               junction: tuple[str, str] | None = None,
               env_extra: dict | None = None,
               timeout: int = 300) -> subprocess.CompletedProcess[str]:
    """跑一段子进程脚本。

    - 默认 seam 模式：`TRIDEA_FILE_SCAN_BASE` 指向临时扫描根（root host = /fixture）；
    - `native_roots`：原生多根模式（不设 seam），每根 = 临时目录，路径经 ROOT_<NAME> 暴露。
    """
    tmp = Path(tempfile.mkdtemp(prefix="tridea-scan-incr-"))
    base = tmp / "scanroot"
    base.mkdir()
    _mkfiles(base, files or {})
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "scan-incr.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(base)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env["TRIDEA_FILE_CAPTION_ENABLED"] = "0"     # 不跑图注（无 LLM；只测扫描/FTS）
    env.pop("TRIDEA_TOKEN", None)
    env.pop("TRIDEA_HOST_PREFIX", None)
    env.pop("TRIDEA_FILE_SUMMARY_ENABLED", None)
    if native_roots is not None:
        env.pop("TRIDEA_FILE_SCAN_BASE", None)
        for name, tree in native_roots.items():
            d = tmp / name
            _mkfiles(d, tree)
            env[f"ROOT_{name.upper()}"] = str(d)
    link_path = None
    if junction is not None:
        link_name, target_name = junction
        link_path = base / link_name
        r = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(base / target_name)],
            capture_output=True, text=True,
        )
        # junction 建不出来必须 FAIL，不能静默跳过（否则"链接跳过"断言变假绿）
        assert r.returncode == 0, f"cannot create junction: {r.stdout} {r.stderr}"
    if env_extra:
        env.update(env_extra)
    try:
        return subprocess.run(
            [PYTHON, "-c", _script(body)], capture_output=True, text=True,
            env=env, cwd=str(BACKEND_ROOT), timeout=timeout,
        )
    finally:
        if link_path is not None:
            # junction 铁律：只允许 `cmd /c rmdir` 摘链，绝不递归删除穿透目标目录
            subprocess.run(["cmd", "/c", "rmdir", str(link_path)], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 1 · 首扫：行数 = 独立 os.walk 复算
# ---------------------------------------------------------------------------

FIRST_SCAN_BODY = r'''
root = await make_root()
res = await scan(root)
expected = walk_rels()
print("FIRST scanned=%s new=%s updated=%s unchanged=%s commits=%s" %
      (res.scanned, res.new, res.updated, res.unchanged, res.commits))
assert res.scanned == len(expected), (res.scanned, len(expected))
assert res.new == len(expected), (res.new, len(expected))
assert res.updated == 0 and res.unchanged == 0, (res.updated, res.unchanged)
# 320 < 默认批次 500 ⇒ scan_root 内部不应提前 commit（最后那次提交由调用方做）
assert res.commits == 0, res.commits
counts = await table_counts()
print("FIRST counts", counts)
assert counts["file_locations"] == len(expected), counts
# 每个文件正文都不同 ⇒ entry 数也等于文件数（同 sha 才合并）
assert counts["file_entries"] == len(expected), counts
rows = await rows_by_path()
assert len(rows) == len(expected), len(rows)
rels = sorted(r["rel_path"] for r in rows.values())
assert rels == expected, (rels[:5], expected[:5])
assert all(r["status"] == "indexed" for r in rows.values()), "首扫必须全部 indexed"
assert all(r["root_id"] == root for r in rows.values()), "root_id 必须回填"
assert all(r["first_seen"] for r in rows.values()), "first_seen 必须写"
print(SENTINEL)
'''


def test_01_first_scan_indexes_every_file():
    proc = run_script(FIRST_SCAN_BODY, files=_bulk_files())
    assert_ok(proc, ctx="增量首扫")


# ---------------------------------------------------------------------------
# 2 · 二次扫描 0 变更：updated=0、unchanged=N、file_locations/file_entries 零 DML
# ---------------------------------------------------------------------------

SECOND_SCAN_BODY = r'''
root = await make_root()
res1 = await scan(root)
assert res1.new == 320, res1.new
snap1 = await rows_by_path()
take_sql()          # 丢掉首扫的 SQL

res2 = await scan(root)
sql = take_sql()
print("SECOND scanned=%s new=%s updated=%s unchanged=%s commits=%s fts=%s" %
      (res2.scanned, res2.new, res2.updated, res2.unchanged, res2.commits, res2.fts))
assert res2.scanned == 320, res2.scanned
assert res2.new == 0, res2.new
assert res2.updated == 0, ("未变文件不得再计入 updated（旧实现把 320 个未变都算进去）", res2.updated)
assert res2.unchanged == 320, ("未变必须计入新增的 unchanged 计数", res2.unchanged)
assert res2.commits == 0, res2.commits

# 判据 A：逐列快照逐位相等（行数 + 每一列都没被弄脏；last_seen 也不许前进）
snap2 = await rows_by_path()
assert len(snap2) == len(snap1), (len(snap2), len(snap1))
dirty = {hp: (snap1[hp], snap2[hp]) for hp in snap1 if snap1[hp] != snap2[hp]}
assert not dirty, ("0 变更扫描把行弄脏了", list(dirty)[:3])

# 判据 B：SQL 层零写（total_changes 的精确版：直接数 DML 语句）
bad_writes = [st for st in sql["dml"]
              if "file_locations" in st.lower() or "file_entries" in st.lower()]
assert not bad_writes, ("0 变更扫描仍写了 file_locations/file_entries", bad_writes[:3])

# 判据 C：没有退回"逐文件 2 次 SELECT"（预载/范围查询是常数条；旧实现 640 条）
loc_selects = per_file_loc_selects(sql)
print("SECOND loc_selects=%d" % len(loc_selects))
assert len(loc_selects) <= 8, ("每文件查库退化（SELECT 引用 file_locations 太多）", len(loc_selects))

# 判据 D：src 表同步 stats 必须是"全 unchanged"（→ api 层据此跳过 FTS 全量 rebuild）
assert res2.fts == {"added": 0, "updated": 0, "removed": 0, "unchanged": 320}, res2.fts
print(SENTINEL)
'''


def test_02_second_scan_is_truly_zero_write():
    proc = run_script(SECOND_SCAN_BODY, files=_bulk_files())
    assert_ok(proc, ctx="0 变更二次扫描")


# ---------------------------------------------------------------------------
# 3 · 改 1 个文件：只有 1 行变；src updated=1；FTS rebuild 后新词命中
# ---------------------------------------------------------------------------

ONE_CHANGE_BODY = r'''
root = await make_root()
await scan(root)
snap1 = await rows_by_path()
take_sql()

target_rel = "docs/d0/note-0.md"
target_host_suffix = "/docs/d0/note-0.md"
tgt = BASE / target_rel
tgt.write_text("# changed\n\nbrand new token epsilonuniq-new 换了正文\n", encoding="utf-8")

res2 = await scan(root)
sql = take_sql()
print("CHANGE scanned=%s new=%s updated=%s unchanged=%s fts=%s" %
      (res2.scanned, res2.new, res2.updated, res2.unchanged, res2.fts))
assert res2.scanned == 320, res2.scanned
assert (res2.new, res2.updated, res2.unchanged) == (0, 1, 319), \
    (res2.new, res2.updated, res2.unchanged)
assert res2.fts["updated"] == 1 and res2.fts["added"] == 0 and res2.fts["removed"] == 0, res2.fts

snap2 = await rows_by_path()
changed = [hp for hp in snap2 if snap2[hp] != snap1[hp]]
print("CHANGE changed_rows", changed)
assert len(changed) == 1, ("只有被改的那个文件的行该变", changed)
assert changed[0].endswith(target_host_suffix), changed
assert snap2[changed[0]]["status"] == "indexed", snap2[changed[0]]["status"]

# src 新正文必须进了索引：rebuild 后新词命中该 location、旧词不再命中
loc_id = snap2[changed[0]]["id"]
await rebuild_fts()
new_hits = await fts_hits('"epsilonuniq-new"')
old_hits = await fts_hits('"token0000"')
print("CHANGE new_hits=%d old_hits=%d" % (len(new_hits), len(old_hits)))
assert loc_id in new_hits, ("改后的新词搜不到（src 没更新/没 rebuild）", new_hits)
assert loc_id not in old_hits, ("旧正文仍在索引里（src 陈旧）", old_hits)
print(SENTINEL)
'''


def test_03_one_changed_file_updates_one_row_and_search_finds_new_word():
    proc = run_script(ONE_CHANGE_BODY, files=_bulk_files())
    assert_ok(proc, ctx="单文件变更")


# ---------------------------------------------------------------------------
# 4 · 删 1 个文件：只有该行 status=missing，行不删
# ---------------------------------------------------------------------------

DELETE_BODY = r'''
root = await make_root()
await scan(root)
snap1 = await rows_by_path()
take_sql()
victim_suffix = "/docs/d1/note-1.md"
victim = [hp for hp in snap1 if hp.endswith(victim_suffix)]
assert len(victim) == 1, victim
victim_id = snap1[victim[0]]["id"]
(BASE / "docs/d1/note-1.md").unlink()

res2 = await scan(root)
print("DELETE scanned=%s new=%s updated=%s unchanged=%s fts=%s" %
      (res2.scanned, res2.new, res2.updated, res2.unchanged, res2.fts))
assert res2.scanned == 319, res2.scanned
assert (res2.new, res2.updated, res2.unchanged) == (0, 0, 319), \
    (res2.new, res2.updated, res2.unchanged)

snap2 = await rows_by_path()
assert len(snap2) == 320, ("missing 判定不删行", len(snap2))
assert snap2[victim[0]]["id"] == victim_id, "missing 行必须是同一行（不是删了重建）"
assert snap2[victim[0]]["status"] == "missing", snap2[victim[0]]["status"]
others = [hp for hp, r in snap2.items() if hp != victim[0]]
assert all(snap2[hp]["status"] == "indexed" for hp in others), "其他行不该被改成 missing"
assert all(snap2[hp] == snap1[hp] for hp in others), ("除被删行外不该有任何行变化", others[:3])
# 正文/文件名都没变 ⇒ src 无变化（missing 行仍在 src 里，语义与旧实现一致）
assert res2.fts["added"] == 0 and res2.fts["updated"] == 0 and res2.fts["removed"] == 0, res2.fts
print(SENTINEL)
'''


def test_04_one_deleted_file_marked_missing_without_deleting_row():
    proc = run_script(DELETE_BODY, files=_bulk_files())
    assert_ok(proc, ctx="单文件删除")


# ---------------------------------------------------------------------------
# 5 · 语义回归：glob / junction / .git / 裸仓库 + 被排除行的 purge（连 src 一起删）
# ---------------------------------------------------------------------------

SEMANTICS_FILES = {
    "keep/a.md": "# a\n",
    "keep/b.txt": "内容 b\n",
    "sub/c.py": "print('c')\n",
    "dist/app.js": "console.log('built')\n",
    ".git/config": "[core]\nrepositoryformatversion = 0\n",
    "bk.git/HEAD": "ref: refs/heads/main\n",
    "bk.git/objects/aa": "obj\n",
    "bk.git/refs/heads/main": "sha\n",
}

SEMANTICS_BODY = r'''
root = await make_root(include_glob="**/*", exclude_glob="dist/**")
res = await scan(root)
snap = await rows_by_path()
rels = sorted(r["rel_path"] for r in snap.values())
print("SEM rels=%s skipped_glob=%s skipped_links=%s git_skipped=%s" %
      (rels, res.skipped_glob, res.skipped_links, res.git_files_skipped))
assert rels == ["keep/a.md", "keep/b.txt", "sub/c.py"], rels
assert res.skipped_glob == 1, ("dist/** 必须被 exclude_glob 排除", res.skipped_glob)
assert res.skipped_links >= 1, ("junction 必须跳过并计数", res.skipped_links)
assert res.git_files_skipped >= 1, ("裸仓库 .git 子树必须跳过", res.git_files_skipped)
hosts = list(snap)
assert not any("/dist/" in hp for hp in hosts), "exclude_glob 命中的路径不得入库"
assert not any("/.git/" in hp or "/bk.git/" in hp for hp in hosts), "git 内部文件不得入库"
assert not any("jlink" in hp for hp in hosts), "junction 路径不得入库"
# junction 不得造成目标目录重复索引
assert len([hp for hp in hosts if hp.endswith("/keep/a.md")]) == 1, hosts

# ── purge 语义：legacy 的 .git 内部行（含 src）下一轮必须真删，不是标 missing ──
async with async_session() as s:
    e = FileEntry(sha256="z" * 64, size=1, ext="", category="其他",
                  content_text=None, is_text=False)
    s.add(e)
    await s.flush()
    stale = FileLocation(file_entry_id=e.id,
                         host_path=str(BASE) + "/.git/objects/stale",
                         rel_path=".git/objects/stale", size=1, mtime=1.0,
                         status="indexed", root_id=root)
    s.add(stale)
    await s.flush()
    s.add(FileSearchSrc(location_id=stale.id, filename="stale",
                        content_text="stale-src-word"))
    await s.commit()
    stale_id = stale.id

res2 = await scan(root)
snap2 = await rows_by_path()
ids2 = {r["id"] for r in snap2.values()}
print("SEM purge stale_present=%s fts_removed=%s" % (stale_id in ids2, res2.fts["removed"]))
assert stale_id not in ids2, "被排除路径要真删（不是标 missing）"
assert len(snap2) == 3, len(snap2)
assert res2.fts["removed"] >= 1, ("purge 掉的 location 其 src 行必须一起删", res2.fts)
async with async_session() as s:
    n_src = (await s.execute(
        select(FileSearchSrc).where(FileSearchSrc.location_id == stale_id))).scalars().all()
assert n_src == [], "purged location 的 src 行成了孤儿（范围化后必须显式删）"
print(SENTINEL)
'''


def test_05_glob_link_git_and_purge_semantics():
    proc = run_script(SEMANTICS_BODY, files=SEMANTICS_FILES, junction=("jlink", "keep"))
    assert_ok(proc, ctx="glob/链接/裸仓库/purge 语义回归")


# ---------------------------------------------------------------------------
# 6 · 分批提交：批次=2 ⇒ commit 次数 ≥ 文件数/2，且无半行
# ---------------------------------------------------------------------------

BATCH_COMMIT_BODY = r'''
root = await make_root()
res = await scan(root)
print("BATCH scanned=%s new=%s commits=%s" % (res.scanned, res.new, res.commits))
assert res.scanned == 40 and res.new == 40, (res.scanned, res.new)
assert res.commits >= 40 // 2, ("批次=2 时 commit 次数必须够（让出写锁）", res.commits)
counts = await table_counts()
assert counts["file_locations"] == 40, counts
# 无半行：每条 location 都必须能 join 到 entry，且每个磁盘文件都有行
async with async_session() as s:
    orphan = (await s.execute(text(
        "SELECT count(*) FROM file_locations l LEFT JOIN file_entries e "
        "ON e.id = l.file_entry_id WHERE e.id IS NULL"))).scalar()
assert orphan == 0, ("分批提交丢了半行（location 没有 entry）", orphan)
rels = sorted(r["rel_path"] for r in (await rows_by_path()).values())
assert rels == walk_rels(), (rels, walk_rels())
print(SENTINEL)
'''


def test_06_batch_commits_release_write_lock_without_half_rows():
    files = {f"batch/f{i:03d}.txt": f"batch content {i}\n" for i in range(40)}
    proc = run_script(BATCH_COMMIT_BODY, files=files,
                      env_extra={"TRIDEA_FILE_SCAN_COMMIT_BATCH": "2"})
    assert_ok(proc, ctx="分批提交")


# ---------------------------------------------------------------------------
# 7 · 异常路径：回滚当前批、保留已提交批、run 标 failed + error_message，可自愈
# ---------------------------------------------------------------------------

FAILURE_BODY = r'''
root = await make_root()
real_upsert = svc._upsert_location
calls = {"n": 0}


async def boom(*a, **k):
    calls["n"] += 1
    if calls["n"] == 7:
        raise RuntimeError("injected mid-scan failure")
    return await real_upsert(*a, **k)


svc._upsert_location = boom
run1 = await new_run(root)
result = await files_api.run_scan_worker(run1)
row1 = await run_row(run1)
counts1 = await table_counts()
print("FAIL result=%s run=%s counts=%s" %
      (result["status"], row1.status, counts1))
assert result["status"] == "failed", result
assert row1.status == "failed", row1.status
assert "injected mid-scan failure" in (row1.error_message or ""), row1.error_message
# 批次=2 ⇒ 第 2/4/6 个文件后各 commit 一次；第 7 个文件抛错回滚当批 ⇒ 恰好 6 行落地
assert counts1["file_locations"] == 6, ("已提交批必须保留", counts1)
async with async_session() as s:
    orphan = (await s.execute(text(
        "SELECT count(*) FROM file_locations l LEFT JOIN file_entries e "
        "ON e.id = l.file_entry_id WHERE e.id IS NULL"))).scalar()
assert orphan == 0, ("回滚后的当批留下了半行", orphan)

# 自愈：失败后再扫一次必须补齐（可以继续在同一 session/进程里跑）
svc._upsert_location = real_upsert
run2 = await new_run(root)
result2 = await files_api.run_scan_worker(run2)
row2 = await run_row(run2)
counts2 = await table_counts()
print("RECOVER result=%s run=%s counts=%s" % (result2["status"], row2.status, counts2))
assert result2["status"] == "complete", result2
assert row2.status == "complete", row2.status
assert counts2["file_locations"] == 20, ("失败批不能丢，重扫要补齐", counts2)
assert result2["new"] == 14, ("前 6 行已落地 ⇒ 只该新建 14 行", result2)
assert result2["updated"] == 0, result2
print(SENTINEL)
'''


def test_07_failure_rolls_back_current_batch_but_keeps_committed():
    files = {f"fail/f{i:02d}.txt": f"failure content {i}\n" for i in range(20)}
    proc = run_script(FAILURE_BODY, files=files,
                      env_extra={"TRIDEA_FILE_SCAN_COMMIT_BATCH": "2"})
    assert_ok(proc, ctx="异常路径分批回滚")


# ---------------------------------------------------------------------------
# 8 · api 层 FTS 门控：0 变更 run 不 rebuild；多根任一有变更才 rebuild 一次
# ---------------------------------------------------------------------------

FTS_GATE_BODY = r'''
RA, RB = os.environ["ROOT_A"], os.environ["ROOT_B"]
RA_PATH, RB_PATH = pathlib.Path(RA), pathlib.Path(RB)

async with async_session() as s:
    t0 = datetime(2026, 11, 22, 0, 0, 0)
    ra = ScanRoot(host_root=RA, include_glob="**/*", enabled=True, created_at=t0)
    rb = ScanRoot(host_root=RB, include_glob="**/*", enabled=True,
                  created_at=t0 + timedelta(seconds=1))
    s.add_all([ra, rb])
    await s.commit()
    await s.refresh(ra)
    await s.refresh(rb)
    ra_id, rb_id = ra.id, rb.id

take_sql()
run1 = await new_run(ra_id)
res1 = await files_api.run_scan_worker(run1)
sql1 = take_sql()
print("GATE run1=%s scanned=%s new=%s fts_calls=%d" %
      (res1["status"], res1["scanned"], res1["new"], len(fts_rebuild_dml(sql1))))
assert res1["status"] == "complete", res1
assert (res1["scanned"], res1["new"]) == (5, 5), res1     # 两根各 3/2 个文件
# task-5：有变更走 FTS5 逐行增量同步，**不再**跑全量 rebuild（回退路径由
# tests/test_file_fts_incremental.py 覆盖）。这里只数「全量 rebuild」。
assert len(fts_rebuild_dml(sql1)) == 0, ("有变更走增量同步，不得全量 rebuild", fts_rebuild_dml(sql1))

take_sql()
LOGS.clear()
run2 = await new_run(ra_id)
res2 = await files_api.run_scan_worker(run2)
sql2 = take_sql()
print("GATE run2=%s updated=%s fts_calls=%d logs=%s" %
      (res2["status"], res2["updated"], len(fts_rebuild_dml(sql2)),
       [m for m in LOGS if "file_fts" in m]))
assert res2["status"] == "complete", res2
assert res2["updated"] == 0, ("0 变更 run 的 updated 必须为 0", res2)
assert fts_rebuild_dml(sql2) == [], ("0 变更 run 不得再跑全量 FTS rebuild", fts_rebuild_dml(sql2))
assert any("file_fts rebuild skipped" in m for m in LOGS), \
    ("跳过 rebuild 必须留日志（静默跳过不可接受）", LOGS)

# 只改 rootB 的一个文件 ⇒ 多根聚合后仍只 rebuild 一次，且搜索新词命中
(RB_PATH / "b1.txt").write_text("root-b changed rbnewtoken 内容\n", encoding="utf-8")
take_sql()
LOGS.clear()
run3 = await new_run(ra_id)
res3 = await files_api.run_scan_worker(run3)
sql3 = take_sql()
print("GATE run3=%s updated=%s fts_calls=%d" %
      (res3["status"], res3["updated"], len(fts_rebuild_dml(sql3))))
assert res3["status"] == "complete", res3
assert res3["updated"] == 1, res3
# task-5：改 1 个文件也走增量（delete 旧值 + insert 新值），不跑全量 rebuild。
assert len(fts_rebuild_dml(sql3)) == 0, ("有变更走增量同步，不得全量 rebuild", fts_rebuild_dml(sql3))
hits = await fts_hits('"rbnewtoken"')
assert hits, ("gating 不得让搜索陈旧：改后的词必须命中", hits)
print(SENTINEL)
'''


def test_08_fts_rebuild_gated_by_real_changes_across_roots():
    proc = run_script(
        FTS_GATE_BODY,
        native_roots={
            "a": {"a1.txt": "内容 a1\n", "a2.md": "# a2\n", "a3.py": "print('a3')\n"},
            "b": {"b1.txt": "内容 b1\n", "b2.txt": "内容 b2\n"},
        },
        env_extra={"TRIDEA_FILE_CAPTION_ENABLED": "0"},
    )
    assert_ok(proc, ctx="FTS rebuild 门控（多根）")


# ---------------------------------------------------------------------------
# 9 · 变体自检：把"未变零写"改坏（模拟旧行为）时，本套判据必须变红
# ---------------------------------------------------------------------------

MUTATION_OLD = """    elif state.mtime == st.st_mtime and state.size == size and not state.entry_text_missing:
        # 未变：零 ORM 写、零 SELECT。last_seen 也不回写（见 scan_root 的取舍说明）。
        result.unchanged += 1
        return False"""
MUTATION_NEW = """    elif state.mtime == st.st_mtime and state.size == size and not state.entry_text_missing:
        # MUTATION（模拟旧实现）：回写 last_seen 并计入 updated
        existing = await session.get(FileLocation, state.id)
        existing.last_seen = now
        result.updated += 1
        return False"""


def _shadow(mutate: dict[str, str]) -> Path:
    """影子 backend 副本 + 定点变异（只改副本，不动活树）。"""
    shadow = Path(tempfile.mkdtemp(prefix="tridea-scan-incr-mut-")) / "backend"
    shutil.copytree(BACKEND_ROOT / "app", shadow / "app",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for rel, (old, new) in mutate.items():
        f = shadow / rel
        src = f.read_text(encoding="utf-8")
        assert src.count(old) == 1, (rel, "mutation anchor not unique", src.count(old))
        mutated = src.replace(old, new)
        compile(mutated, f"<mutation:{rel}>", "exec")
        f.write_text(mutated, encoding="utf-8")
    return shadow


def _run_shadow_second_scan(shadow: Path) -> subprocess.CompletedProcess[str]:
    tmp = Path(tempfile.mkdtemp(prefix="tridea-scan-incr-mutdb-"))
    base = tmp / "scanroot"
    base.mkdir()
    _mkfiles(base, _bulk_files())
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "mut.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(base)
    env["PYTHONPATH"] = str(shadow)
    env["TRIDEA_FILE_CAPTION_ENABLED"] = "0"
    env.pop("TRIDEA_TOKEN", None)
    env.pop("TRIDEA_HOST_PREFIX", None)
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'" + str(shadow) + "')\n"
        + PRELUDE.replace("sys.path.insert(0, r'", "sys.path.insert(1, r'", 1)
        + "\nasync def main():\n"
        "    await init_db()\n"
        "    install_capture()\n"
        + textwrap.indent(bodyscript(textwrap.dedent(SECOND_SCAN_BODY).strip(), strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    try:
        return subprocess.run([PYTHON, "-c", finalize(script)], capture_output=True, text=True,
                              env=env, cwd=str(shadow), timeout=300)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_09_mutation_zero_write_assertions_are_red():
    """变异：把未变文件改回"回写 last_seen + 计入 updated" ⇒ 第 2 条判据必须红。

    这条证明第 2 条用例不是恒真：没有它，任何"看起来零写"的实现都能蒙过。
    """
    shadow = _shadow({"app/services/file_scan.py": (MUTATION_OLD, MUTATION_NEW)})
    try:
        proc = _run_shadow_second_scan(shadow)
        out = (proc.stdout or "") + (proc.stderr or "")
        assert proc.returncode != 0, (
            "MUTATION 未变行回写 last_seen 竟仍绿 —— 零写判据是假绿\n" + out[-1500:])
        assert "AssertionError" in out or SENTINEL not in (proc.stdout or ""), out[-1500:]
        print("MUTATION_RED[unchanged_row_still_written]", proc.returncode)
    finally:
        shutil.rmtree(shadow.parent, ignore_errors=True)