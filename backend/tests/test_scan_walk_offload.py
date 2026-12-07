"""卡 task-8 / a6445d72：**扫描走盘移出事件循环**（消除扫描期卡顿）。

## 这套测试防的是什么（生产实测，2026-11-22 09:53-09:54）

数据库锁窗修完之后（FTS 增量、入口提前 commit、图注短事务、git 探测前后提交），
全窗口写探测 p95 已从 8.0s 降到 0.72s，但一轮 78,379 文件的扫描里
`/api/health/ready` 最长仍有 **5.1 秒**，同时段日志**没有**持续 `database is locked`
⇒ 剩下的是**事件循环被同步走盘堵住**：`os.walk` + 每文件多次 `os.lstat` + glob 过滤
全在 async 函数里同步跑。

本卡把「走盘 + stat + 软链/junction 判定 + .git/裸仓库判定 + glob 过滤」挪进工作线程
（`asyncio.to_thread` + 分批产出），事件循环侧只做 preload 查表 / upsert / 分批提交。
**数据库写仍全部在事件循环上**（async session 不跨线程 —— 硬约束）。

## 判据（每条都能真的失败）

1. **批次语义**：`walk_root_batched` 分批产出、最后一批 `done=True`、批大小不超限；
   entry 是纯数据（host_path/rel/full/stat），跳过计数（软链/.git/裸仓库/glob）与
   改造前逐项一致；env 非法值回退默认 + warning。
2. **线程边界（d）**：静态 AST —— 线程侧 `_walk_batched_impl` / `_advance_walk` 内
   不得出现 await / async 语句 / session / ORM / 模型名；运行时 —— 走盘确实发生在
   非主线程，而**每一条 SQL 都发生在主线程**（修前两者都在主线程 ⇒ 必红）。
3. **验收 a/b/c（合成 2 万文件，隔离临时库）**：
   a) 扫描进行中每 100ms 探 `/api/health/ready`（ASGI 同一事件循环）：**走盘窗口**
      p95 < 200ms、max < 1s；修前基线（`git show HEAD:...`）同夹具应明显更差；
   b) 扫描结果与修前**逐项一致**：scanned/new/updated/unchanged/skipped_links/
      skipped_glob/git_files_skipped + file_locations/file_entries/file_search_src 行数
      + 归一化内容指纹（不含 id/时间戳）；
   c) 扫描总时长不比修前劣化 20% 以上。

## 为什么 a 的判据限定「走盘窗口」

（历史背景，卡 task-8）改完后整体窗口里还有一段既有阻塞：`rebuild_search_src` 把
2 万行 `FileLocation`+`FileEntry` 一次性物化成 ORM 对象、再同步循环。20k 规模实测
它单次阻塞约 0.5s（rescan）/1.2s（首扫）。所以：
  · 「修前 vs 修后」的归因判据用**走盘窗口**（本卡改的就是这段）；
  · 整体窗口数字一并输出（`during_probe` / `after_walk_probe`），不隐藏残差。

**卡 task-10 已把该残差与 preload / reaper 一起修掉**（三处大读改 keyset 分页 +
列式读取，事件循环单段 ≤ 数十 ms），机械判据见本文件 test_07；这里保留窗口口径
不变（走盘窗口仍是 task-8 改动的精确归因判据）。

## 隔离纪律

子进程 + `TRIDEA_DB_PATH` 临时库 + `TRIDEA_FILE_SCAN_BASE` 临时根；不启动服务、
不打 8010、不碰生产库与真实文件；junction 只用 `cmd /c rmdir` 摘链（不递归删）。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, finalize  # noqa: E402

#: 验收夹具规模 = 卡面「合成 2 万文件」。
ACCEPT_DIRS = 200
ACCEPT_FILES = 100
ACCEPT_TOTAL = ACCEPT_DIRS * ACCEPT_FILES

#: 首扫两个实现并发跑（同机同夹具，读竞争对两者对称）。
FIRST_SCAN_TIMEOUT = 600
PROBE_TIMEOUT = 300

#: 本卡走盘批次的默认值（与实现里的 DEFAULT_WALK_BATCH 一致）。
DEFAULT_WALK_BATCH = 500


# ---------------------------------------------------------------------------
# 夹具（20k 验收树）：d0000..d0199/f0000..f0099.txt + dist/(glob 排除) +
# .git + 裸仓库 bk.git + junction jlink（链接目录必须跳过且不重复索引）
# ---------------------------------------------------------------------------

def make_fixture(base: Path, n_dirs: int, n_files: int) -> dict:
    base.mkdir(parents=True, exist_ok=True)
    for d in range(n_dirs):
        p = base / f"d{d:04d}"
        p.mkdir()
        for f in range(n_files):
            i = d * n_files + f
            # 每 2000 个文件共享一段正文（验证 sha256 身份去重：entries < locations）
            if i % 2000 == 0:
                body = "shared content duplicate token\n"
            else:
                body = f"# file {i}\nunique token u{i} 内容\n"
            (p / f"f{f:04d}.txt").write_text(body, encoding="utf-8")
    # glob 排除：dist/**
    (base / "dist").mkdir()
    (base / "dist" / "bundle.js").write_text("console.log('built')\n", encoding="utf-8")
    (base / "dist" / "map").mkdir()
    (base / "dist" / "map" / "a.js").write_text("//map\n", encoding="utf-8")
    # .git 子树（整棵跳过）
    (base / ".git").mkdir()
    (base / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (base / ".git" / "objects").mkdir()
    (base / ".git" / "objects" / "aa").write_text("obj\n", encoding="utf-8")
    (base / ".git" / "refs" / "heads").mkdir(parents=True)
    (base / ".git" / "refs" / "heads" / "main").write_text("sha\n", encoding="utf-8")
    # 裸仓库 bk.git（objects/refs/HEAD 齐 ⇒ 必须按裸仓库跳过，不能只认 ".git" 字面名）
    bare = base / "bk.git"
    (bare / "objects").mkdir(parents=True)
    (bare / "refs" / "heads").mkdir(parents=True)
    (bare / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (bare / "config").write_text("[core]\nbare = true\n", encoding="utf-8")
    (bare / "objects" / "bb").write_text("obj\n", encoding="utf-8")
    # junction：链接目录必须跳过（宿主 Windows 用 mklink /J，无需管理员）
    link = base / "jlink"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(base / "d0000")],
                          capture_output=True, text=True)
    assert proc.returncode == 0, f"cannot create junction: {proc.stdout} {proc.stderr}"
    return {
        "files": n_dirs * n_files, "dirs": n_dirs,
        "skipped_links": 1,        # jlink 目录
        "skipped_glob": 2,         # dist/bundle.js + dist/map/a.js
        "git_files_skipped": 2,    # .git + bk.git
    }


def remove_junction_links(base: Path) -> None:
    """junction 铁律：只用 `cmd /c rmdir` 摘链，绝不递归删除（会穿透到目标目录）。"""
    link = base / "jlink"
    if link.exists() or link.is_symlink():
        subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True)


# ---------------------------------------------------------------------------
# 子进程探针脚本：scan（首扫，不打探针）/ measure（二次扫描 + /api/health/ready 探测）
# ---------------------------------------------------------------------------

_PROBE_SCRIPT = r'''
import asyncio, hashlib, importlib.util, json, math, os, pathlib, statistics, sys, threading, time

BACKEND = r"@@BACKEND@@"
sys.path.insert(0, BACKEND)


def load_module(kind, baseline_file):
    if kind == "fixed":
        from app.services import file_scan as mod
        return mod
    spec = importlib.util.spec_from_file_location("file_scan_baseline", baseline_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["file_scan_baseline"] = mod
    spec.loader.exec_module(mod)
    return mod


def pct(values, q):
    if not values:
        return float("nan")
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return ordered[k]


def probe_stats(samples):
    ms = [s["ms"] for s in samples]
    if not ms:
        return {"n": 0}
    statuses = {}
    for s in samples:
        statuses[str(s["status"])] = statuses.get(str(s["status"]), 0) + 1
    return {"n": len(ms), "p50_ms": round(pct(ms, 0.50), 1),
            "p95_ms": round(pct(ms, 0.95), 1), "max_ms": round(max(ms), 1),
            "mean_ms": round(statistics.fmean(ms), 2), "statuses": statuses}


def counters(res):
    return {k: getattr(res, k) for k in (
        "scanned", "new", "updated", "unchanged", "commits",
        "skipped_links", "skipped_glob", "git_files_skipped", "io_errors")}


async def db_facts():
    """行数 + 每 rel 的归一化内容指纹（不含 id/时间戳 ⇒ 跨实现可比）。"""
    from sqlalchemy import text
    from app.database import async_session
    async with async_session() as s:
        counts = {}
        for tbl in ("file_locations", "file_entries", "file_search_src"):
            counts[tbl] = (await s.execute(text("SELECT count(*) FROM " + tbl))).scalar()
        rows = (await s.execute(text(
            "SELECT l.rel_path, l.status, l.origin_kind, l.size, l.mtime, "
            "l.first_seen IS NOT NULL AS has_first_seen, "
            "e.sha256, e.ext, e.category, e.is_text, e.content_text, e.content_bytes, "
            "e.truncated, s.filename, s.content_text AS src_text "
            "FROM file_locations l "
            "LEFT JOIN file_entries e ON e.id = l.file_entry_id "
            "LEFT JOIN file_search_src s ON s.location_id = l.id "
            "ORDER BY l.rel_path"))).mappings().all()
        statuses = dict((await s.execute(text(
            "SELECT status, count(*) FROM file_locations GROUP BY status"))).all())
    normalized = []
    for r in rows:
        d = dict(r)
        d["mtime"] = round(float(d["mtime"] or 0.0), 6)
        normalized.append(d)
    digest = hashlib.sha256(
        json.dumps(normalized, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    return {"counts": counts, "status_counts": statuses, "digest": digest, "rows": len(rows)}


async def run_scan(fixture, mode, kind, baseline_file):
    import app.models  # noqa: F401
    from app.database import async_session, init_db
    from app.models.file_scan import ScanRoot

    scan_mod = load_module(kind, baseline_file)
    await init_db()

    # 固定实现的线程入口套一层时间戳：只读观测，不改行为。
    walk_win = {}
    orig_adv = getattr(scan_mod, "_advance_walk", None)
    if orig_adv is not None:
        def timed_adv(gen):
            t0 = time.monotonic()
            walk_win.setdefault("start", t0)
            try:
                return orig_adv(gen)
            finally:
                walk_win["end"] = time.monotonic()
        scan_mod._advance_walk = timed_adv

    client = probe_obj = None
    if mode == "measure":
        import httpx
        import app.main as main_mod
        from app.services.health_probe import HealthProbe
        # 与生产同一条 /api/health/ready 路径：真实 HealthProbe + ASGI 客户端
        probe_obj = HealthProbe(lambda: pathlib.Path(os.environ["TRIDEA_DB_PATH"]))
        probe_obj.start()
        main_mod._health_probe = probe_obj
        await asyncio.sleep(0.4)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main_mod.app),
                                   base_url="http://probe")
        warm = await client.get("/api/health/ready")
        print("WARM", warm.status_code, file=sys.stderr)

    async with async_session() as s:
        root = ScanRoot(host_root=str(fixture), include_glob="**/*",
                        exclude_glob="dist/**", enabled=True)
        s.add(root)
        await s.commit()
        await s.refresh(root)
        root_id = root.id

        samples, control, during = [], [], []
        if mode == "measure":
            loop = asyncio.get_running_loop()
            stop = threading.Event()

            def prober():
                while not stop.is_set():
                    t_submit = time.monotonic()

                    async def one(t=t_submit):
                        status = -1
                        try:
                            resp = await client.get("/api/health/ready")
                            status = resp.status_code
                        except Exception:  # noqa: BLE001
                            status = -2
                        samples.append({"t": t, "ms": (time.monotonic() - t) * 1000.0,
                                        "status": status})

                    asyncio.run_coroutine_threadsafe(one(), loop)
                    time.sleep(0.1)

            th = threading.Thread(target=prober, name="ready-prober", daemon=True)
            th.start()
            await asyncio.sleep(0.7)
            t_scan_start = time.monotonic()

        async with async_session() as s2:
            root2 = await s2.get(ScanRoot, root_id)
            t0 = time.monotonic()
            res = await scan_mod.scan_root(s2, root2)
            await s2.commit()
            seconds = round(time.monotonic() - t0, 2)

        if mode == "measure":
            t_scan_end = time.monotonic()
            await asyncio.sleep(0.3)
            stop.set()
            th.join(timeout=5)
            control = [x for x in samples if x["t"] < t_scan_start]
            during = [x for x in samples if t_scan_start <= x["t"] <= t_scan_end]
            await client.aclose()
            probe_obj.stop()

    facts = await db_facts()
    ws, we = walk_win.get("start"), walk_win.get("end")
    during_walk = [x for x in during if ws is not None and ws <= x["t"] <= we]
    after_walk = [x for x in during if we is not None and x["t"] > we]
    print("__SENTINEL__")
    return {
        "kind": kind, "mode": mode, "seconds": seconds, "counters": counters(res),
        "db": facts,
        "control_probe": probe_stats(control) if mode == "measure" else None,
        "during_probe": probe_stats(during) if mode == "measure" else None,
        "walk_window_seconds": (round(we - ws, 2) if ws is not None and we is not None else None),
        "during_walk_probe": probe_stats(during_walk) if mode == "measure" else None,
        "after_walk_probe": probe_stats(after_walk) if mode == "measure" else None,
    }


def main():
    argv = sys.argv[1:]
    fixture, mode, kind = pathlib.Path(argv[0]), argv[1], argv[2]
    baseline_file = argv[3] if len(argv) > 3 else None
    os.environ["TRIDEA_DB_PATH"] = str(pathlib.Path(os.environ["TRIDEA_DB_PATH"]).resolve())
    os.environ["TRIDEA_FILE_SCAN_BASE"] = str(fixture.resolve())
    os.environ["TRIDEA_FILE_CAPTION_ENABLED"] = "0"
    os.environ.pop("TRIDEA_TOKEN", None)
    out = asyncio.run(run_scan(fixture.resolve(), mode, kind, baseline_file))
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
'''


def _probe_script() -> str:
    return finalize(_PROBE_SCRIPT.replace("@@BACKEND@@", str(BACKEND_ROOT))
                    .replace("__SENTINEL__", repr(SENTINEL)))


def _run_scan(fixture: Path, mode: str, kind: str, db: Path,
              baseline_file: Path | None = None, timeout: int = PROBE_TIMEOUT) -> dict:
    script = _probe_script()
    env = dict(os.environ)
    env.update({
        "TRIDEA_DB_PATH": str(db),
        "TRIDEA_FILE_SCAN_BASE": str(fixture),
        "PYTHONPATH": str(BACKEND_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "TRIDEA_FILE_CAPTION_ENABLED": "0",
    })
    env.pop("TRIDEA_TOKEN", None)
    cmd = [PYTHON, "-B", "-c", script, str(fixture), mode, kind,
           str(baseline_file) if baseline_file else ""]
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(BACKEND_ROOT),
                          env=env, timeout=timeout)
    assert proc.returncode == 0, (
        f"探针子进程失败（{mode}/{kind}）\nstdout:\n{(proc.stdout or '')[-3000:]}"
        f"\nstderr:\n{(proc.stderr or '')[-3000:]}")
    assert SENTINEL in (proc.stdout or ""), (
        f"探针子进程没跑完（缺哨兵）\nstdout:\n{(proc.stdout or '')[-3000:]}"
        f"\nstderr:\n{(proc.stderr or '')[-3000:]}")
    return json.loads((proc.stdout or "").strip().splitlines()[-1])


# ---------------------------------------------------------------------------
# 1 · walk_root_batched：分批语义（同步单测，不碰库）
# ---------------------------------------------------------------------------

def test_01_walk_root_batched_batches_and_skip_semantics(tmp_path):
    """分批产出 + 跳过计数（软链/.git/裸仓库/glob）与改造前逐项一致。"""
    import os as _os
    from app.services import file_scan as fs

    base = tmp_path / "tree"
    info = make_fixture(base, n_dirs=2, n_files=3)   # 6 个待索引文件
    try:
        root = SimpleNamespace(include_glob="**/*", exclude_glob="dist/**")
        stats = fs.WalkStats()
        gen = fs.walk_root_batched(str(base), root, batch_size=2,
                                   host_base="/host", stats=stats)

        batches, entries = [], []
        for batch, done in gen:
            assert isinstance(batch, list), batch
            assert len(batch) <= 2, f"批大小超过 batch_size: {len(batch)}"
            if not done:
                assert batch, "非最后一批不该是空批"
            batches.append((len(batch), done))
            entries.extend(batch)

        assert batches and batches[-1][1] is True, ("最后一批必须 done=True", batches)
        assert all(d is False for _, d in batches[:-1]), ("只有最后一批 done=True", batches)
        assert [n for n, d in batches if not d] == [2, 2, 2], ("6 文件/批 2 ⇒ 3 个满批", batches)

        # entry 是纯数据：4 个不可变标量 / stat 结果，没有 ORM 对象
        assert len(entries) == 6 and stats.files == 6
        for e in entries:
            assert isinstance(e, fs.WalkEntry)
            assert isinstance(e.host_path, str) and isinstance(e.rel, str) and isinstance(e.full, str)
            assert isinstance(e.st, _os.stat_result)
            assert e.host_path == "/host/" + e.rel
            assert _os.path.isfile(e.full)
        assert sorted(e.rel for e in entries) == [
            "d0000/f0000.txt", "d0000/f0001.txt", "d0000/f0002.txt",
            "d0001/f0000.txt", "d0001/f0001.txt", "d0001/f0002.txt",
        ], sorted(e.rel for e in entries)

        # 跳过计数与改造前的同步实现逐项一致
        assert stats.skipped_links == 1, ("junction 目录必须计数", stats.skipped_links)
        assert stats.git_files_skipped == 2, ("`.git` + 裸仓库 `bk.git` 各计一次", stats.git_files_skipped)
        assert stats.skipped_glob == 2, ("dist/** 下 2 个文件被 glob 排除", stats.skipped_glob)
        assert stats.dirs == 5, ("os.walk 实走 5 个目录（base/d0000/d0001/dist/dist-map）", stats.dirs)
        # 空批 + done 的边界：目录里没有可收文件时也要以 done 收尾
        empty_root = tmp_path / "empty"
        empty_root.mkdir()
        got = list(fs.walk_root_batched(str(empty_root), root, batch_size=2))
        assert got == [([], True)], got
    finally:
        remove_junction_links(base)


def test_02_walk_batch_size_env_default_and_invalid_fallback(monkeypatch, caplog):
    """`TRIDEA_FILE_SCAN_WALK_BATCH`：默认 500；非法/≤0 回退 + warning；合法生效。"""
    from app.services import file_scan as fs

    caplog.set_level(logging.WARNING, logger="tridea.file_scan")
    monkeypatch.delenv(fs.WALK_BATCH_ENV, raising=False)
    assert fs.walk_batch_size() == DEFAULT_WALK_BATCH
    for bad in ("abc", "0", "-7", "  "):
        monkeypatch.setenv(fs.WALK_BATCH_ENV, bad)
        caplog.clear()
        assert fs.walk_batch_size() == DEFAULT_WALK_BATCH, bad
        if bad.strip():
            msgs = [r.getMessage() for r in caplog.records]
            assert any("回退默认" in m for m in msgs), ("非法值必须留 warning", bad, msgs)
    monkeypatch.setenv(fs.WALK_BATCH_ENV, "7")
    assert fs.walk_batch_size() == 7
    monkeypatch.setenv(fs.WALK_BATCH_ENV, " 12 ")
    assert fs.walk_batch_size() == 12


def test_03_walk_side_is_pure_no_session_or_orm():
    """（d 静态）线程侧函数里不许出现 await / async 语句 / session / ORM 模型名。"""
    import ast

    src = (BACKEND_ROOT / "app" / "services" / "file_scan.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    targets = {"_walk_batched_impl": None, "_advance_walk": None}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in targets:
            targets[node.name] = node
    for name, node in targets.items():
        assert node is not None, f"{name} 不见了"
        assert not isinstance(node, ast.AsyncFunctionDef), (
            f"{name} 必须是同步函数（线程侧不许 await）")
        forbidden = {
            "Await", "AsyncFor", "AsyncWith",                       # 线程里不许 await
            "session", "AsyncSession", "select", "text", "update", "delete",  # 不许碰库
            "FileLocation", "FileEntry", "FileSearchSrc", "FileNote", "ScanRoot", "PathRule",
            "_upsert_location", "_preload_location_states", "_sync_git_repos",
            "commit_batch", "rebuild_search_src", "root", "getattr", "await",
        }
        for sub in ast.walk(node):
            if isinstance(sub, ast.Await):
                raise AssertionError(f"{name} 里出现了 await —— 线程侧不许")
            if isinstance(sub, ast.Name) and sub.id in forbidden:
                raise AssertionError(f"{name} 里引用了 {sub.id!r} —— 越过线程边界")
            if isinstance(sub, ast.Attribute) and sub.attr in forbidden:
                raise AssertionError(f"{name} 里访问了 .{sub.attr} —— 越过线程边界")

    # 线程侧只接收纯数据：入口把 glob 快照成 str 后再进线程（ORM 属性不跨线程求值）
    from app.services import file_scan as fs
    with pytest.raises(TypeError):
        fs.walk_root_batched(str(BACKEND_ROOT), SimpleNamespace(include_glob=b"**/*"),
                             batch_size=5)
    with pytest.raises(TypeError):
        fs.walk_root_batched(str(BACKEND_ROOT), SimpleNamespace(
            include_glob="**/*", exclude_glob=object()), batch_size=5)


# ---------------------------------------------------------------------------
# 2 · 运行时线程边界（d）：走盘在非主线程，SQL 全在主线程
# ---------------------------------------------------------------------------

_THREAD_BODY = r'''
import asyncio, json, logging, os, pathlib, sys, threading, time
sys.path.insert(0, r"@@BACKEND@@")
import app.models  # noqa: F401
from sqlalchemy import event, select
from app.database import engine, init_db, async_session
from app.models.file_scan import ScanRoot
from app.services import file_scan as fs

WALK_THREADS = []
SQL_THREADS = []
LOGS = []


class _LogCap(logging.Handler):
    def emit(self, record):
        LOGS.append(record.getMessage())


_scan_log = logging.getLogger("tridea.file_scan")
_scan_log.setLevel(logging.INFO)   # 默认 effective level=WARNING，info 会被丢弃
_scan_log.addHandler(_LogCap())


async def main():
    await init_db()
    base = pathlib.Path(os.environ["TRIDEA_FILE_SCAN_BASE"])

    orig_adv = fs._advance_walk
    def adv(gen):
        WALK_THREADS.append(threading.current_thread().name)
        return orig_adv(gen)
    fs._advance_walk = adv

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _cap(conn, cursor, statement, parameters, context, executemany):
        SQL_THREADS.append(threading.current_thread().name)

    async with async_session() as s:
        root = ScanRoot(host_root=str(base), include_glob="**/*", enabled=True)
        s.add(root)
        await s.commit()
        await s.refresh(root)
        res = await fs.scan_root(s, root)
        await s.commit()

    main_name = threading.main_thread().name
    print("THREADS", json.dumps({
        "main": main_name, "walk": sorted(set(WALK_THREADS)),
        "sql": sorted(set(SQL_THREADS)), "sql_n": len(SQL_THREADS),
        "walk_calls": len(WALK_THREADS),
        "walk_log": next((m for m in LOGS if "walk offloaded" in m), None),
    }))
    # 走盘必须在工作线程（修前：全部在主线程 ⇒ 红）
    assert WALK_THREADS, "没有任何走盘批次 —— 走盘没被 to_thread 驱动"
    assert main_name not in set(WALK_THREADS), (
        "走盘跑在主线程（事件循环）上 —— 未 offload", WALK_THREADS)
    # 数据库工作必须全在主线程（硬约束：async session 绝不跨线程）
    assert SQL_THREADS, "没有捕获到 SQL —— 判据失效"
    assert set(SQL_THREADS) == {main_name}, (
        "SQL 出现在非主线程 —— async session 跨线程（硬约束）", sorted(set(SQL_THREADS)))
    print("RES", json.dumps({"scanned": res.scanned, "new": res.new,
                             "skipped_links": res.skipped_links,
                             "skipped_glob": res.skipped_glob,
                             "git_files_skipped": res.git_files_skipped}))
    print(SENTINEL)


asyncio.run(main())
'''


def _run_thread_probe(tmp_path: Path, files: int = 40,
                      env_extra: dict | None = None) -> dict:
    base = tmp_path / "scanroot"
    base.mkdir()
    for i in range(files):
        (base / f"f{i:03d}.txt").write_text(f"content {i}\n", encoding="utf-8")
    (base / ".git").mkdir()
    (base / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    script = _THREAD_BODY.replace("@@BACKEND@@", str(BACKEND_ROOT))
    script = script.replace("SENTINEL", repr(SENTINEL))
    env = dict(os.environ)
    env.update({
        "TRIDEA_DB_PATH": str(tmp_path / "thread.db"),
        "TRIDEA_FILE_SCAN_BASE": str(base),
        "PYTHONPATH": str(BACKEND_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "TRIDEA_FILE_CAPTION_ENABLED": "0",
    })
    if env_extra:
        env.update(env_extra)
    env.pop("TRIDEA_TOKEN", None)
    proc = subprocess.run([PYTHON, "-B", "-c", finalize(script)], capture_output=True,
                          text=True, cwd=str(BACKEND_ROOT), env=env, timeout=180)
    assert proc.returncode == 0, (
        f"线程边界探针失败\nstdout:\n{(proc.stdout or '')[-3000:]}"
        f"\nstderr:\n{(proc.stderr or '')[-3000:]}")
    assert SENTINEL in (proc.stdout or ""), ("探针没跑完（缺哨兵）", proc.stdout[-2000:])
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln.startswith(("THREADS ", "RES "))]
    out = {}
    for ln in lines:
        tag, payload = ln.split(" ", 1)
        out[tag] = json.loads(payload)
    return out


def test_04_scan_root_walk_runs_off_loop_and_all_sql_stays_on_loop(tmp_path):
    """（d 运行时）走盘确实在非主线程；每条 SQL 都在主线程（修前两者都在主线程）。"""
    out = _run_thread_probe(tmp_path, files=40)
    threads, res = out["THREADS"], out["RES"]
    assert threads["walk"], threads
    assert threads["main"] not in threads["walk"], (
        "走盘批次跑在主线程上 —— 没有 offload", threads)
    assert threads["sql"] == [threads["main"]], (
        "SQL 出现在非主线程 —— async session 跨线程（硬约束）", threads)
    assert threads["walk_calls"] >= 1, threads
    assert res == {"scanned": 40, "new": 40, "skipped_links": 0,
                   "skipped_glob": 0, "git_files_skipped": 1}, res
    # 卡面要求 4：线程累计耗时与事件循环等待耗时**分开记**
    log = threads["walk_log"]
    assert log and "thread_walk=" in log and "loop_wait=" in log, (
        "走盘日志必须分开记线程耗时/事件循环等待耗时", log)


def test_05_walk_batch_env_is_consumed_by_scan_root(tmp_path):
    """`TRIDEA_FILE_SCAN_WALK_BATCH=3` 真的改变走盘批次数（env → scan_root 接线）。"""
    out = _run_thread_probe(tmp_path, files=10,
                            env_extra={"TRIDEA_FILE_SCAN_WALK_BATCH": "3"})
    threads = out["THREADS"]
    # 10 文件 / 批 3 ⇒ 3 满批 + 收尾 1 批 + 1 次 None（耗尽）= 5 次推进
    assert threads["walk_calls"] >= 4, ("批大小没有生效", threads)
    assert out["RES"]["scanned"] == 10, out["RES"]


# ---------------------------------------------------------------------------
# 3 · 验收 a/b/c：合成 2 万文件 + 修前基线（git HEAD）同夹具对比
# ---------------------------------------------------------------------------

def _baseline_source(tmp_path: Path) -> Path | None:
    """把 `git show HEAD:backend/app/services/file_scan.py` 落成可导入的基线模块。

    返回 None ⇒ 基线不可用（没 git / HEAD 已含本卡改动）。跳过而不是假绿：
    默认说明写在 skip reason 里。
    """
    git = shutil.which("git")
    if not git:
        return None
    rel = "backend/app/services/file_scan.py"
    cur = (BACKEND_ROOT / "app" / "services" / "file_scan.py").read_bytes()
    proc = subprocess.run([git, "show", f"HEAD:{rel}"], cwd=str(BACKEND_ROOT.parent),
                          capture_output=True)
    if proc.returncode != 0 or not proc.stdout:
        return None
    # HEAD 已包含本卡改动 ⇒ 修前基线不存在（按内容归一比较 + 本卡符号探测，防换行差异）
    norm = lambda b: b.replace(b"\r\n", b"\n")
    if norm(proc.stdout) == norm(cur) or b"walk_root_batched" in proc.stdout:
        return None
    target = tmp_path / "file_scan_baseline.py"
    target.write_bytes(proc.stdout)
    return target


@pytest.mark.skipif(shutil.which("git") is None, reason="没有 git，取不到修前基线")
def test_06_acceptance_20k_walk_offload(tmp_path):
    """验收 a–c：20k 合成夹具，修前（HEAD）/修后同夹具对比（隔离临时库）。"""
    baseline_file = _baseline_source(tmp_path)
    if baseline_file is None:
        pytest.skip("HEAD 已包含本卡改动（或无 git）—— 修前基线不可得，"
                    "本用例只在改动未提交时提供 a–c 前后对比")

    fixture = tmp_path / "fx20k"
    info = make_fixture(fixture, ACCEPT_DIRS, ACCEPT_FILES)
    try:
        # ── 首扫（两实现并发跑，仅对比语义/时长；并发对两者对称）──
        fixed_db = tmp_path / "fixed.db"
        base_db = tmp_path / "baseline.db"
        script = _probe_script()
        env = dict(os.environ)
        env.update({"PYTHONPATH": str(BACKEND_ROOT), "PYTHONDONTWRITEBYTECODE": "1",
                    "TRIDEA_FILE_CAPTION_ENABLED": "0"})
        env.pop("TRIDEA_TOKEN", None)

        def _cmd(db: Path, kind: str) -> list[str]:
            e = dict(env)
            e["TRIDEA_DB_PATH"] = str(db)
            e["TRIDEA_FILE_SCAN_BASE"] = str(fixture)
            return [PYTHON, "-B", "-c", script, str(fixture), "scan", kind,
                    str(baseline_file) if kind == "baseline" else ""]

        procs = {}
        for kind, db in (("fixed", fixed_db), ("baseline", base_db)):
            e = dict(env)
            e["TRIDEA_DB_PATH"] = str(db)
            e["TRIDEA_FILE_SCAN_BASE"] = str(fixture)
            procs[kind] = subprocess.Popen(_cmd(db, kind), stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True,
                                           cwd=str(BACKEND_ROOT), env=e)
        first = {}
        for kind, proc in procs.items():
            out, err = proc.communicate(timeout=FIRST_SCAN_TIMEOUT)
            assert proc.returncode == 0, (
                f"首扫失败（{kind}）\nstdout:\n{out[-3000:]}\nstderr:\n{err[-3000:]}")
            assert SENTINEL in out, (f"首扫没跑完（{kind}，缺哨兵）", out[-2000:])
            first[kind] = json.loads(out.strip().splitlines()[-1])

        # ── b) 逐项一致 ──
        semantic = ("scanned", "new", "updated", "unchanged",
                    "skipped_links", "skipped_glob", "git_files_skipped", "io_errors")
        f_cnt = {k: first["fixed"]["counters"][k] for k in semantic}
        b_cnt = {k: first["baseline"]["counters"][k] for k in semantic}
        assert f_cnt == b_cnt, ("首扫计数与修前不一致", f_cnt, b_cnt)
        assert f_cnt["scanned"] == ACCEPT_TOTAL, f_cnt
        assert f_cnt["new"] == ACCEPT_TOTAL, f_cnt
        assert f_cnt["skipped_links"] == info["skipped_links"], (f_cnt, info)
        assert f_cnt["skipped_glob"] == info["skipped_glob"], (f_cnt, info)
        assert f_cnt["git_files_skipped"] == info["git_files_skipped"], (f_cnt, info)
        assert first["fixed"]["db"]["counts"] == first["baseline"]["db"]["counts"], (
            "库内行数与修前不一致", first["fixed"]["db"]["counts"],
            first["baseline"]["db"]["counts"])
        assert first["fixed"]["db"]["counts"]["file_locations"] == ACCEPT_TOTAL
        assert first["fixed"]["db"]["digest"] == first["baseline"]["db"]["digest"], (
            "归一化内容指纹与修前不一致（正文/分类/状态/src 有差异）")

        # ── c) 首扫总时长不比修前劣化 20% 以上（并发跑，对两者对称）──
        ratio_first = first["fixed"]["seconds"] / first["baseline"]["seconds"]
        assert ratio_first <= 1.2, (
            f"首扫时长劣化 {ratio_first:.2f}x（>20%）",
            first["fixed"]["seconds"], first["baseline"]["seconds"])

        # ── 二次扫描（0 变更，生产形态）：修前基线 vs 修后，各自从自己的首扫库继续 ──
        fixed_rescan_db = tmp_path / "fixed-rescan.db"
        base_rescan_db = tmp_path / "baseline-rescan.db"
        shutil.copyfile(fixed_db, fixed_rescan_db)
        shutil.copyfile(base_db, base_rescan_db)
        fixed_2 = _run_scan(fixture, "measure", "fixed", fixed_rescan_db)
        base_2 = _run_scan(fixture, "measure", "baseline", base_rescan_db, baseline_file)

        # 场景自证：确实是 0 变更
        for res in (fixed_2, base_2):
            assert res["counters"]["updated"] == 0, res["counters"]
            assert res["counters"]["unchanged"] == ACCEPT_TOTAL, res["counters"]
            assert res["counters"]["commits"] == 0, res["counters"]
        # 0 变更扫描零改写（首扫指纹 == 二次扫描指纹）
        assert fixed_2["db"]["digest"] == first["fixed"]["db"]["digest"], "0 变更扫描改了库"
        assert base_2["db"]["digest"] == first["baseline"]["db"]["digest"], (
            "修前基线 0 变更扫描改了库（对照失效）")

        walk_fixed = fixed_2["during_walk_probe"]
        dur_fixed = fixed_2["during_probe"]
        dur_base = base_2["during_probe"]
        walk_seconds = fixed_2["walk_window_seconds"]
        assert walk_seconds and walk_seconds > 0.1, ("走盘窗口没被观测到", fixed_2)
        assert walk_fixed["n"] >= 3, ("走盘窗口内探针太少（窗口太短？）", walk_fixed)

        # ── a) 修后：走盘窗口 p95 < 200ms、max < 1s ──
        assert walk_fixed["p95_ms"] < 200, (
            f"走盘窗口 p95={walk_fixed['p95_ms']}ms ≥ 200ms —— 事件循环仍被走盘堵住", walk_fixed)
        assert walk_fixed["max_ms"] < 1000, (
            f"走盘窗口 max={walk_fixed['max_ms']}ms ≥ 1s", walk_fixed)
        # 整体窗口 max < 1s（20k 规模；production 78k 的 rebuild_search_src 残差见文件头注释）
        assert dur_fixed["max_ms"] < 1000, (
            f"扫描整体 max={dur_fixed['max_ms']}ms ≥ 1s", dur_fixed)
        # ── a) 修前应明显更差（证明探针不是恒真）──
        assert dur_base["p50_ms"] >= 200, (
            f"修前基线 p50={dur_base['p50_ms']}ms 没有明显更差 —— 夹具/探针失效", dur_base)
        assert dur_base["p95_ms"] >= 800, (
            f"修前基线 p95={dur_base['p95_ms']}ms 没有明显更差", dur_base)
        # 修后典型延迟必须回到正常量级
        assert dur_fixed["p50_ms"] < 50, (
            f"修后 p50={dur_fixed['p50_ms']}ms 仍偏高", dur_fixed)

        # ── c) 二次扫描总时长不比修前劣化 20% 以上 ──
        ratio_rescan = fixed_2["seconds"] / base_2["seconds"]
        assert ratio_rescan <= 1.2, (
            f"二次扫描时长劣化 {ratio_rescan:.2f}x（>20%）",
            fixed_2["seconds"], base_2["seconds"])

        print("ACCEPT",
              json.dumps({
                  "first_scan_seconds": {"fixed": first["fixed"]["seconds"],
                                         "baseline": first["baseline"]["seconds"],
                                         "ratio": round(ratio_first, 3)},
                  "rescan_seconds": {"fixed": fixed_2["seconds"],
                                     "baseline": base_2["seconds"],
                                     "ratio": round(ratio_rescan, 3)},
                  "walk_window_seconds": walk_seconds,
                  "fixed_walk_probe": walk_fixed,
                  "fixed_overall_probe": dur_fixed,
                  "fixed_after_walk_probe": fixed_2["after_walk_probe"],
                  "baseline_overall_probe": dur_base,
                  "counters": f_cnt,
              }, ensure_ascii=False))
    finally:
        remove_junction_links(fixture)


# ---------------------------------------------------------------------------
# 4 · 卡 task-10：走盘之外的**三处大读**也必须分页 + 列式（preload / reaper / rebuild）
#
# 走盘 offload 之后（task-8）生产 ready 最长仍有 6982ms：剩下的是三处一次性物化
# 10 万行的同步读。本用例在**同一事件循环**里跑一次 scan_root，机械抓两条判据：
#   1) 每处大读都是 keyset 分页（SQL 里出现 `ORDER BY <pk> ... LIMIT` 的四类形状）；
#   2) 列式读取 —— SELECT 里不许出现只有「物化整行 ORM 对象」才会选中的列；
#   3) 运行时旁证：分页之间必须真的 `await asyncio.sleep(0)`（统计让出次数）。
# 旧实现三条全红（0 条分页、ORM 全列、0 次主动让出）。
# ---------------------------------------------------------------------------

_PAGED_SCAN_BODY = r'''
import asyncio, json, os, pathlib, sys
sys.path.insert(0, r"@@BACKEND@@")
import app.models  # noqa: F401
from sqlalchemy import event
from app.database import engine, init_db, async_session
from app.models.file_scan import ScanRoot
from app.services import file_scan as fs

SQL = []


async def main():
    await init_db()

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _cap(conn, cursor, statement, parameters, context, executemany):
        SQL.append(statement)

    # 首扫先落库；判据全部取**稳态第二次扫描**（生产形态：preload/reaper 都有 10 万行可读，
    # 且 0 变更时不会走 _upsert_location 的单行 ORM 查询 —— 那不在本卡三处大读之列）。
    async with async_session() as s:
        root = ScanRoot(host_root=os.environ["TRIDEA_FILE_SCAN_BASE"],
                        include_glob="**/*", enabled=True)
        s.add(root)
        await s.commit()
        await s.refresh(root)
        first = await fs.scan_root(s, root)
        await s.commit()
        root_id = root.id
    assert first.scanned == 5 and first.new == 5, first.scanned
    SQL.clear()

    # 统计「主动让出事件循环」的次数：只 patch 窗口内的 asyncio.sleep。
    real_sleep = asyncio.sleep
    sleeps = []

    async def counting_sleep(delay=0, *a, **k):
        sleeps.append(delay)
        return await real_sleep(delay, *a, **k)

    asyncio.sleep = counting_sleep
    try:
        async with async_session() as s:
            root = await s.get(ScanRoot, root_id)
            res = await fs.scan_root(s, root)
            await s.commit()
    finally:
        asyncio.sleep = real_sleep

    selects = [st for st in SQL if st.lstrip().upper().startswith("SELECT")]
    paged = {
        "preload": any("LEFT OUTER JOIN file_entries" in st
                       and "ORDER BY file_locations.id" in st for st in selects),
        "reaper": any("file_locations.status" in st
                      and "ORDER BY file_locations.id" in st for st in selects),
        "src": any("ORDER BY file_search_src.rid" in st for st in selects),
        "row": any("JOIN file_entries ON file_entries.id = file_locations.file_entry_id" in st
                   and "ORDER BY file_locations.id" in st for st in selects),
    }
    bad_cols = [n for n in ("file_locations.rel_path",
                            "file_entries.content_bytes",
                            "file_notes.summary")
                if any(n in st for st in selects)]
    print("PAGED", json.dumps({"scanned": res.scanned, "new": res.new,
                               "sleeps": len(sleeps), "paged": paged,
                               "bad_cols": bad_cols}))
    assert res.scanned == 5 and res.new == 0 and res.updated == 0, (
        res.scanned, res.new, res.updated)
    for name, ok in paged.items():
        assert ok, ("大读必须分页: " + name, paged)
    assert not bad_cols, ("不得物化整行 ORM 对象", bad_cols)
    assert len(sleeps) >= 6, ("分页之间必须让出事件循环", len(sleeps))
    print(SENTINEL)


asyncio.run(main())
'''


def test_07_scan_big_reads_are_paged_and_column_only(tmp_path):
    """卡 task-10：preload / reaper / rebuild 三处大读分页 + 列式（修前全红）。"""
    base = tmp_path / "paged"
    base.mkdir()
    for i in range(5):
        (base / f"p{i}.txt").write_text(f"paged content {i}\n", encoding="utf-8")
    script = (_PAGED_SCAN_BODY.replace("@@BACKEND@@", str(BACKEND_ROOT))
              .replace("SENTINEL", repr(SENTINEL)))
    env = dict(os.environ)
    env.update({
        "TRIDEA_DB_PATH": str(tmp_path / "paged.db"),
        "TRIDEA_FILE_SCAN_BASE": str(base),
        "TRIDEA_FILE_SCAN_READ_BATCH": "2",      # 5 行 / 页 2 ⇒ 多页 ⇒ 必须让出
        "PYTHONPATH": str(BACKEND_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "TRIDEA_FILE_CAPTION_ENABLED": "0",
    })
    env.pop("TRIDEA_TOKEN", None)
    proc = subprocess.run([PYTHON, "-B", "-c", finalize(script)], capture_output=True,
                          text=True, cwd=str(BACKEND_ROOT), env=env, timeout=180)
    assert proc.returncode == 0, (
        f"分页探针失败\nstdout:\n{(proc.stdout or '')[-3000:]}"
        f"\nstderr:\n{(proc.stderr or '')[-3000:]}")
    assert SENTINEL in (proc.stdout or ""), ("探针没跑完（缺哨兵）", proc.stdout[-2000:])
    line = next(ln for ln in proc.stdout.splitlines() if ln.startswith("PAGED "))
    payload = json.loads(line.split(" ", 1)[1])
    assert payload["scanned"] == 5 and payload["new"] == 0, payload
