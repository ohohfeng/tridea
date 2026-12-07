"""卡 task-11：扫描事件循环滞后看门狗 + git 探测 / caption 候选的回归与验收。

## 这套测试防的是什么（生产实测，2026-11-22 12:0x）

部署分页化（`abf3106`）后生产全窗口探测（100,438 文件 / 153 新增 / 97.9s）：
写 p95 **1005ms**、`/api/health/ready` max **2538ms**、写失败 2/56，而同窗口
`database is locked` = **0** ⇒ 剩下的是**事件循环被同步代码堵住**，不是 DB 锁。
看门狗归因（本卡取证，见 `X:\\Workspace\\_audit\\tridea-loop-lag-20261122\\RESULTS.md`）：
`git_probe` 单段 **1381ms**、`caption_load` **123ms**；`caption_network` 只有 **6.7ms**
（= 网络阶段本来就是 `await`）；`upsert` 只有 **2.2ms**（每文件 flush 不是瓶颈）。

本文件冻结的判据：
  1. 看门狗真能记到「同步阻塞」并按 phase 打 top3；关闭时零副作用；开销可忽略
     （10 万次 set_phase < 100ms）。**反例**：直接 `time.sleep(0.3)` 必须被记到
     `git_probe` 且 max ≥ 250ms —— 做不到就说明看门狗是假的。
  2. `_sync_git_repos` 的 `find_repos` / `probe_repo` **必须跑在工作线程**：
     子进程里把两个函数换成 `time.sleep(0.25)`，断言调用线程 ≠ 主线程、且看门狗
     `git_probe` max < 100ms。**修前**（同步调用）两条都会红。
  3. `_load_caption_candidates` **必须 keyset 分页 + 只取列**：1.2 万行夹具下
     捕获的 SQL 必须出现多条 `ORDER BY file_locations.id ... LIMIT`，且不含
     `content_text` / `rel_path`；`stats.scanned` / `skipped` / 候选数语义不变。
  4. caption 网络阶段**必须是异步等待**：桩客户端 `await asyncio.sleep(0.2)`×6 时
     看门狗 `caption_network` max < 150ms；同一等待改成 `time.sleep`（反例）时
     必须 ≥ 150ms —— 证明第 4 条不是恒真。
  5. 端到端验收（12k 文件 + 7 个「探测要 0.2s/个」的假仓库）：跑一整轮
     `run_scan_worker`（真实 ASGI `/api/health/ready` 每 100ms 探），ready max < 1s、
     全程 200、计数/scanned 正确。若 git 探测被改回同步（7×0.2=1.4s），这条必红。

## 隔离纪律

所有子进程在 `import app.*` **之前**由父进程给定 `TRIDEA_DB_PATH`（临时库）+
`TRIDEA_FILE_SCAN_BASE`（临时夹具）；body 顶部不再 import app 之外的任何东西前
先做路径断言（见各 body）。不启动服务、不打 8010、不碰生产库 / vault。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

LOOP_LAG_SRC = BACKEND_ROOT / "app" / "services" / "loop_lag.py"
SCAN_SRC = BACKEND_ROOT / "app" / "services" / "file_scan.py"
CAPTION_SRC = BACKEND_ROOT / "app" / "services" / "file_caption.py"
FILES_SRC = BACKEND_ROOT / "app" / "api" / "files.py"

#: 卡面点名的 9 个 phase 标签（看门狗必须都能承载）。
REQUIRED_PHASES = ("walk", "git_probe", "preload", "reaper", "upsert",
                   "src_sync", "caption_load", "caption_network", "fts_sync")


def _run_iso(body: str, *, timeout: int = 600, extra_env: dict | None = None) -> dict:
    """在隔离子进程里跑 body（临时 DB / 夹具），返回 body 打印的 RESULT JSON。"""
    tmp = Path(tempfile.mkdtemp(prefix="tridea-loop-lag-"))
    scan_base = tmp / "scan"
    scan_base.mkdir()
    body = textwrap.dedent(body).replace("@@BACKEND@@", str(BACKEND_ROOT))
    script = finalize(bodyscript(body))
    env = dict(os.environ)
    env.update({
        "TRIDEA_DB_PATH": str(tmp / "lag.db"),
        "TRIDEA_FILE_SCAN_BASE": str(scan_base),
        "PYTHONPATH": str(BACKEND_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "TRIDEA_FILE_CAPTION_ENABLED": "0",
        # 与生产启动器同口径（run-native.bat: TRIDEA_INTEGRITY_CHECK=off）：
        # quick_check 会持读锁数秒，开着测会把 DB 锁等待混进事件循环判据。
        "TRIDEA_INTEGRITY_CHECK": "off",
    })
    if extra_env:
        env.update(extra_env)
    env.pop("TRIDEA_TOKEN", None)
    proc = subprocess.run(
        [PYTHON, "-B", "-c", script], capture_output=True, text=True,
        cwd=str(BACKEND_ROOT), env=env, timeout=timeout,
    )
    assert_ok(proc, ctx="scan_loop_lag")
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln.startswith("RESULT ")]
    assert lines, f"body 没有打印 RESULT\nstdout:\n{proc.stdout[-3000:]}"
    return json.loads(lines[-1][len("RESULT "):])


# ---------------------------------------------------------------------------
# 1 · 看门狗本身：能记到阻塞 / phase 归因 / top3 日志 / 关闭 no-op / 开销
# ---------------------------------------------------------------------------

BODY_WATCHDOG = r'''
import asyncio, json, logging, os, sys, time
sys.path.insert(0, r"@@BACKEND@@")
from app.services import loop_lag


async def main():
    # (a) 关闭时：start/stop/set_phase 全部 no-op（生产关开关 = 零行为）
    os.environ["TRIDEA_SCAN_LAG_WATCHDOG"] = "0"
    assert loop_lag.enabled() is False
    assert loop_lag.start() is None
    assert loop_lag.active() is None
    loop_lag.set_phase("git_probe")
    assert loop_lag.stop() is None

    # (b) 默认开启；同步阻塞必须记到**当前 phase**
    os.environ["TRIDEA_SCAN_LAG_WATCHDOG"] = "1"
    assert loop_lag.enabled() is True
    lines = []

    class _H(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    lg = logging.getLogger("tridea.scan_lag")
    h = _H()
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    try:
        wd = loop_lag.start(interval_ms=20, slow_ms=50)
        assert wd is not None and loop_lag.active() is wd
        loop_lag.set_phase("preload")
        await asyncio.sleep(0.05)
        loop_lag.set_phase("git_probe")
        time.sleep(0.30)                       # 同步阻塞事件循环 300ms
        await asyncio.sleep(0.06)
        loop_lag.set_phase("walk")
        await asyncio.sleep(0.05)
        stats = loop_lag.stop()
    finally:
        lg.removeHandler(h)
    assert loop_lag.active() is None
    assert loop_lag.stop() is None
    assert stats["phases"]["git_probe"]["max_ms"] >= 250, ("阻塞没记到 phase", stats)
    assert stats["phases"]["git_probe"]["count"] >= 1, stats
    assert stats["phases"]["preload"]["max_ms"] < 100, stats
    top = [name for name, _ in stats["top"]]
    assert top[0] == "git_probe", ("top1 必须是阻塞所在 phase", stats["top"])
    line = [m for m in lines if "scan loop lag top3" in m]
    assert line, lines
    assert "#1 git_probe" in line[-1] and "ms x" in line[-1], line[-1]

    # stop 之后不许再采样（定时器必须真的取消）
    n = wd.samples
    await asyncio.sleep(0.12)
    assert wd.samples == n, ("stop 之后还在采样", n, wd.samples)

    # (c) 开销：10 万次 set_phase（10 万文件扫描的调用量级）必须 < 100ms
    wd2 = loop_lag.start(interval_ms=1000.0)
    t0 = time.perf_counter()
    for _ in range(100000):
        loop_lag.set_phase("walk")
    dt = time.perf_counter() - t0
    loop_lag.stop()
    assert dt < 0.10, ("set_phase 10 万次耗时过高 —— 看门狗不是可忽略开销", dt)
    print("RESULT " + json.dumps({"stats": stats, "line": line[-1],
                                  "set_phase_100k_s": round(dt, 4)}))


asyncio.run(main())
'''


def test_01_watchdog_records_blocking_by_phase_and_logs_top3():
    out = _run_iso(BODY_WATCHDOG)
    stats = out["stats"]
    assert stats["phases"]["git_probe"]["max_ms"] >= 250
    assert out["set_phase_100k_s"] < 0.10
    print("WATCHDOG", json.dumps(out, ensure_ascii=False)[:600])


# ---------------------------------------------------------------------------
# 2 · git 探测必须在工作线程（修前这条红：同步 os.walk/subprocess 堵事件循环）
# ---------------------------------------------------------------------------

BODY_GIT_OFFLOAD = r'''
import asyncio, json, os, sys, threading, time
sys.path.insert(0, r"@@BACKEND@@")
import app.models  # noqa: F401
from sqlalchemy import func, select
from app.database import async_session, init_db
from app.models.file_scan import GitRepo, ScanRoot
from app.services import file_scan as fs, git_probe, loop_lag


async def main():
    await init_db()
    base = os.environ["TRIDEA_FILE_SCAN_BASE"]
    for i in range(5):
        with open(os.path.join(base, f"f{i}.txt"), "w", encoding="utf-8") as fh:
            fh.write(f"content {i}\n")
    repo = os.path.join(base, "repo")
    os.makedirs(repo, exist_ok=True)

    main_name = threading.main_thread().name
    calls = []

    def fake_find(scan_base, max_depth=6):
        calls.append(("find", threading.current_thread().name))
        time.sleep(0.25)
        return [repo]

    def fake_probe(repo_root):
        calls.append(("probe", threading.current_thread().name))
        time.sleep(0.25)
        return git_probe.RepoInfo(
            repo_root=repo_root, remote_url=None, remote_kind="none",
            last_commit_at=None, last_commit_sha=None, worktree_clean=None,
            has_sync_trace=False, size_bytes=0, pack_bytes=0, file_count=0)

    git_probe.find_repos = fake_find
    git_probe.probe_repo = fake_probe
    loop_lag.start(interval_ms=20, slow_ms=50)
    try:
        async with async_session() as s:
            root = ScanRoot(host_root=base, include_glob="**/*", enabled=True)
            s.add(root)
            await s.commit()
            await s.refresh(root)
            res = await fs.scan_root(s, root)
            await s.commit()
            n_repos = (await s.execute(
                select(func.count()).select_from(GitRepo))).scalar()
    finally:
        wd = loop_lag.stop()

    assert len(calls) == 2, ("find_repos/probe_repo 必须各调一次", calls)
    off_loop = [c for c in calls if c[1] != main_name]
    assert len(off_loop) == 2, (
        "git 探测仍在主线程（事件循环）上跑 —— 必须 asyncio.to_thread", calls, main_name)
    gp = wd["phases"]["git_probe"]
    assert gp["max_ms"] < 100, ("git 探测仍堵事件循环", gp)
    assert res.scanned == 5, res.scanned
    assert res.git_repos == 1, res.git_repos
    assert n_repos == 1, n_repos
    print("RESULT " + json.dumps({"threads": calls, "main": main_name,
                                  "git_phase": gp, "scanned": res.scanned}))


asyncio.run(main())
'''


def test_02_git_probe_runs_on_worker_thread():
    out = _run_iso(BODY_GIT_OFFLOAD)
    assert out["git_phase"]["max_ms"] < 100
    assert out["scanned"] == 5
    print("GIT_OFFLOAD", json.dumps(out, ensure_ascii=False))


def test_02b_git_probe_source_anchors():
    """静态锚：同步调用形态一出现就红（运行期测试抓的是行为，这条抓的是写法）。"""
    src = SCAN_SRC.read_text(encoding="utf-8")
    assert "await asyncio.to_thread(git_probe.find_repos" in src, (
        "find_repos 必须经 asyncio.to_thread（卡 task-11：修前它同步跑 os.walk）")
    assert "await asyncio.to_thread(git_probe.probe_repo" in src, (
        "probe_repo 必须经 asyncio.to_thread（修前每仓 4 个 git 子进程同步跑）")
    assert "repos = git_probe.find_repos(scan_base)" not in src, "同步 find_repos 调用复活了"
    assert "info = git_probe.probe_repo(repo_abs)" not in src, "同步 probe_repo 调用复活了"


# ---------------------------------------------------------------------------
# 3 · caption 候选：keyset 分页 + 列式 + 计数语义不变
# ---------------------------------------------------------------------------

BODY_CAPTION_PAGED = r'''
import asyncio, json, os, sys, time, uuid
sys.path.insert(0, r"@@BACKEND@@")
import app.models  # noqa: F401
from sqlalchemy import event, insert
from app.database import async_session, engine, init_db
from app.models.file_scan import FileEntry, FileLocation, FileNote
from app.services import file_caption, loop_lag

N_IMG, N_TEXT = 1000, 11000


async def main():
    await init_db()
    assert file_caption.caption_load_batch_size() == 1000, (
        "默认页大小变了（卡面要求页 1000，env TRIDEA_FILE_CAPTION_LOAD_BATCH 可调）")
    entries, locs, notes = [], [], []
    for i in range(N_IMG + N_TEXT):
        img = i < N_IMG
        ext = ".png" if img else ".txt"
        eid, lid = str(uuid.uuid4()), str(uuid.uuid4())
        entries.append({
            "id": eid, "sha256": f"{i:064d}", "size": 1, "ext": ext,
            "category": "图片" if img else "文档",
            "content_text": None if img else "x",
            "is_text": False if img else True, "content_bytes": 1, "truncated": False,
        })
        locs.append({
            "id": lid, "file_entry_id": eid,
            "host_path": f"/fixture/f{i:05d}{ext}", "rel_path": f"f{i:05d}{ext}",
            "size": 1, "mtime": 0.0, "status": "indexed",
        })
        if img and i % 100 == 0:      # 100 张已有同 sha 图注 ⇒ 应计入 skipped
            notes.append(FileNote(file_location_id=lid, caption=f"caption {i}",
                                  caption_input_sha256=f"{i:064d}"))
    async with async_session() as s:
        await s.execute(insert(FileEntry), entries)
        await s.execute(insert(FileLocation), locs)
        s.add_all(notes)
        await s.commit()

    selects = []

    def _before(conn, cursor, statement, parameters, context, executemany):
        if "FROM file_locations" in statement.replace("\n", " "):
            selects.append(statement.replace("\n", " "))

    event.listen(engine.sync_engine, "before_cursor_execute", _before)
    loop_lag.start(interval_ms=20, slow_ms=50)
    loop_lag.set_phase("caption_load")
    try:
        t0 = time.perf_counter()
        stats, todo, total = await file_caption._load_caption_candidates(20)
        elapsed = time.perf_counter() - t0
    finally:
        wd = loop_lag.stop()
        event.remove(engine.sync_engine, "before_cursor_execute", _before)

    assert stats.scanned == N_IMG + N_TEXT, stats
    assert stats.skipped == len(notes), (stats.skipped, len(notes))
    assert total == N_IMG - len(notes), (total, N_IMG - len(notes))
    assert len(todo) == 20, len(todo)
    assert len(selects) >= 5, (
        "候选加载没有分页（修前是 1 条 .all()；1.2 万行夹具必须出现多页）", len(selects))
    assert all("file_locations.id" in stmt and "LIMIT" in stmt for stmt in selects), (
        "分页读必须是 keyset（ORDER BY file_locations.id ... LIMIT）", selects[:2])
    lowered = " ".join(selects).lower()
    assert "content_text" not in lowered, "候选元数据不许载入正文列（content_text）"
    assert "rel_path" not in lowered, "候选元数据不许载入 rel_path"
    cl = wd["phases"]["caption_load"]
    assert cl["max_ms"] < 100, ("候选加载仍堵事件循环", cl)
    print("RESULT " + json.dumps({"scanned": stats.scanned, "skipped": stats.skipped,
                                  "total": total, "pages": len(selects),
                                  "elapsed": round(elapsed, 3),
                                  "caption_load": cl}))


asyncio.run(main())
'''


def test_03_caption_candidates_are_paged_and_column_only():
    out = _run_iso(BODY_CAPTION_PAGED)
    assert out["pages"] >= 5
    assert out["total"] == 990      # 1000 张图 - 10 张已有同 sha 图注
    print("CAPTION_PAGED", json.dumps(out, ensure_ascii=False))


# ---------------------------------------------------------------------------
# 4 · caption 网络必须异步（正例） + 同步阻塞时看门狗必须抓到（反例）
# ---------------------------------------------------------------------------

BODY_CAPTION_NETWORK = r'''
import asyncio, hashlib, json, os, sys, time, uuid
sys.path.insert(0, r"@@BACKEND@@")
import app.models  # noqa: F401
from sqlalchemy import insert
from app.database import async_session, init_db
from app.models.file_scan import FileEntry, FileLocation
from app.services import file_caption, loop_lag

SLEEP = 0.2
N = 6


def _resp():
    from types import SimpleNamespace
    return SimpleNamespace(choices=[
        SimpleNamespace(message=SimpleNamespace(content="一张测试图片"))])


class AsyncSleepClient:
    """正常形态：异步等待（AsyncOpenAI 就是这样）。"""
    chat_model = "fake-async"

    def __init__(self):
        from types import SimpleNamespace
        self.calls = 0
        self.chat_client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=self._create)))

    async def _create(self, **kwargs):
        self.calls += 1
        await asyncio.sleep(SLEEP)
        return _resp()


class SyncBlockingClient(AsyncSleepClient):
    """反例：在 async 路径里用同步 sleep（若网络真的同步阻塞，看门狗应看到这个）。"""
    chat_model = "fake-sync"

    async def _create(self, **kwargs):
        self.calls += 1
        time.sleep(SLEEP)
        return _resp()


async def seed(prefix):
    base = os.path.join(os.environ["TRIDEA_FILE_SCAN_BASE"], prefix)
    os.makedirs(base, exist_ok=True)
    entries, locs = [], []
    for i in range(N):
        raw = b"\x89PNG\r\n\x1a\n" + f"{prefix}-{i}".encode()
        path = os.path.join(base, f"i{i}.png")
        with open(path, "wb") as fh:
            fh.write(raw)
        eid, lid = str(uuid.uuid4()), str(uuid.uuid4())
        entries.append({
            "id": eid, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw),
            "ext": ".png", "category": "图片", "content_text": None,
            "is_text": False, "content_bytes": len(raw), "truncated": False,
        })
        locs.append({
            "id": lid, "file_entry_id": eid, "host_path": path,
            "rel_path": f"{prefix}/i{i}.png", "size": len(raw),
            "mtime": 0.0, "status": "indexed",
        })
    async with async_session() as s:
        await s.execute(insert(FileEntry), entries)
        await s.execute(insert(FileLocation), locs)
        await s.commit()


async def main():
    await init_db()
    # 正例：异步等待 6×0.2s ⇒ 事件循环应保持空闲
    await seed("async1")
    client1 = AsyncSleepClient()
    loop_lag.start(interval_ms=20, slow_ms=150)
    stats1 = await file_caption.caption_pass(None, client1, host_prefix="", batch_size=N)
    wd1 = loop_lag.stop()
    assert client1.calls == N and stats1.created == N and stats1.llm_calls == N, stats1
    net1 = wd1["phases"].get("caption_network")
    assert net1 is not None, wd1
    assert net1["max_ms"] < 150, ("异步网络等待不该堵事件循环", net1)

    # 反例：同一段等待改成同步 sleep ⇒ 看门狗必须抓到（正例断言因此可失败）
    await seed("sync2")
    client2 = SyncBlockingClient()
    loop_lag.start(interval_ms=20, slow_ms=150)
    stats2 = await file_caption.caption_pass(None, client2, host_prefix="", batch_size=N)
    wd2 = loop_lag.stop()
    assert client2.calls == N and stats2.created == N, stats2
    net2 = wd2["phases"].get("caption_network")
    assert net2 is not None, wd2
    assert net2["max_ms"] >= 150, (
        "同步阻塞没被看门狗抓到 —— 上面的正例断言是假绿", net2)
    print("RESULT " + json.dumps({"async": net1, "sync": net2,
                                  "created": stats1.created}))


asyncio.run(main())
'''


def test_04_caption_network_is_async_and_watchdog_catches_sync():
    out = _run_iso(BODY_CAPTION_NETWORK)
    assert out["async"]["max_ms"] < 150
    assert out["sync"]["max_ms"] >= 150
    print("CAPTION_NETWORK", json.dumps(out, ensure_ascii=False))


# ---------------------------------------------------------------------------
# 5 · 端到端验收：12k 文件 + 7 个「0.2s/个」的假 git 仓库，ready max < 1s
# ---------------------------------------------------------------------------

BODY_ACCEPT = r'''
import asyncio, hashlib, json, os, pathlib, sys, threading, time, uuid
sys.path.insert(0, r"@@BACKEND@@")
import httpx
from sqlalchemy import func, insert, select, text
import app.models  # noqa: F401
import app.main as main_mod
from app.api import files as files_mod
from app.database import async_session, init_db
from app.models.file_scan import FileEntry, FileLocation, FileScanRun, GitRepo, ScanRoot
from app.services import file_scan as fs, git_probe
from app.services.health_probe import HealthProbe
import app.services.loop_lag as loop_lag

N_DIRS, N_FILES = 120, 100
N_REPOS = 7
REPO_PROBE_SLEEP = 0.20     # 7×0.2=1.4s：同步跑必然顶穿 ready 1s 判据（反例可红）


async def main():
    await init_db()
    base = os.environ["TRIDEA_FILE_SCAN_BASE"]
    t0 = time.perf_counter()
    for d in range(N_DIRS):
        dp = os.path.join(base, f"d{d:03d}")
        os.makedirs(dp)
        for f in range(N_FILES):
            with open(os.path.join(dp, f"f{f:04d}.txt"), "w", encoding="utf-8") as fh:
                fh.write(f"# file {d}-{f}\nunique token u{d}-{f}\n")
    repos = []
    for r in range(N_REPOS):
        rp = os.path.join(base, "repos", f"r{r:02d}")
        os.makedirs(rp)
        with open(os.path.join(rp, "a.txt"), "w", encoding="utf-8") as fh:
            fh.write(f"repo {r} working file\n")
        repos.append(rp)
    fixture_seconds = time.perf_counter() - t0

    # ── 合成「上一轮扫描后」的库（与 scan_root 首扫产物对齐，Core 批量插入）──
    files = []
    for dirpath, _dirnames, filenames in os.walk(base):
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            files.append((os.path.relpath(full, base).replace("\\", "/"), full))
    now = fs.utcnow()
    async with async_session() as s:
        root = ScanRoot(host_root=base, include_glob="**/*", enabled=True,
                        first_scan_at=now, last_scan_at=now)
        s.add(root)
        await s.commit()
        await s.refresh(root)
        for start in range(0, len(files), 1000):
            chunk = files[start:start + 1000]
            ents, locs, srcs = [], [], []
            for rel, full in chunk:
                st = os.lstat(full)
                with open(full, "rb") as fh:
                    raw = fh.read()
                body = raw.decode("utf-8")
                eid, lid = str(uuid.uuid4()), str(uuid.uuid4())
                ents.append({
                    "id": eid, "sha256": hashlib.sha256(raw).hexdigest(),
                    "size": st.st_size, "ext": os.path.splitext(full)[1].lower(),
                    "category": "文档", "content_text": body, "is_text": True,
                    "content_bytes": st.st_size, "truncated": False,
                })
                locs.append({
                    "id": lid, "file_entry_id": eid, "root_id": root.id,
                    "host_path": f"{base}/{rel}", "rel_path": rel,
                    "size": st.st_size, "mtime": st.st_mtime, "status": "indexed",
                    "first_seen": now,
                })
                srcs.append({"location_id": lid, "filename": os.path.basename(rel),
                             "content_text": body})
            await s.execute(insert(FileEntry), ents)
            await s.execute(insert(FileLocation), locs)
            await s.execute(text(
                "INSERT INTO file_search_src(location_id, filename, content_text) "
                "VALUES(:location_id, :filename, :content_text)"), srcs)
            await s.commit()
        run = FileScanRun(root_id=root.id, status="running")
        s.add(run)
        await s.commit()
        await s.refresh(run)
        run_id = run.id

    # ── 假 git 探测：线程里 0.2s/仓（同步 = 1.4s 阻塞）──
    main_name = threading.main_thread().name
    calls = []

    def fake_find(scan_base, max_depth=6):
        calls.append(("find", threading.current_thread().name))
        time.sleep(0.05)
        return list(repos)

    def fake_probe(repo_root):
        calls.append(("probe", threading.current_thread().name))
        time.sleep(REPO_PROBE_SLEEP)
        return git_probe.RepoInfo(
            repo_root=repo_root, remote_url=None, remote_kind="none",
            last_commit_at=None, last_commit_sha=None, worktree_clean=None,
            has_sync_trace=False, size_bytes=0, pack_bytes=0, file_count=0)

    git_probe.find_repos = fake_find
    git_probe.probe_repo = fake_probe

    # ── 真实 /api/health/ready 路径（ASGI，同一事件循环）───────────────
    probe = HealthProbe(lambda: pathlib.Path(os.environ["TRIDEA_DB_PATH"]))
    probe.start()
    main_mod._health_probe = probe
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main_mod.app),
                               base_url="http://probe")
    for _ in range(50):
        resp = await client.get("/api/health/ready")
        if resp.status_code == 200:
            break
        await asyncio.sleep(0.1)
    else:
        raise AssertionError("health probe never became ready")

    samples = []
    stop = threading.Event()
    loop = asyncio.get_running_loop()

    def prober():
        while not stop.is_set():
            ts = time.monotonic()

            async def one(t=ts):
                status = -1
                try:
                    r = await client.get("/api/health/ready")
                    status = r.status_code
                except Exception:  # noqa: BLE001
                    status = -2
                samples.append({"t": t, "ms": (time.monotonic() - t) * 1000.0,
                                "status": status})

            asyncio.run_coroutine_threadsafe(one(), loop)
            stop.wait(0.1)

    th = threading.Thread(target=prober, name="accept-prober", daemon=True)
    th.start()
    await asyncio.sleep(0.5)

    captured = {}
    orig_stop = loop_lag.stop

    def capped_stop():
        res = orig_stop()
        captured["watchdog"] = res
        return res

    loop_lag.stop = capped_stop
    t_start = time.monotonic()
    result = await files_mod.run_scan_worker(run_id)
    t_end = time.monotonic()
    await asyncio.sleep(0.3)
    stop.set()
    th.join(timeout=10)
    await client.aclose()
    probe.stop()
    loop_lag.stop = orig_stop

    during = [s for s in samples if t_start <= s["t"] <= t_end]
    assert during, ("扫描窗口内没有探针样本（窗口太短？）", time.monotonic() - t_start)
    ms = [s["ms"] for s in during]
    statuses = {}
    for s in during:
        statuses[str(s["status"])] = statuses.get(str(s["status"]), 0) + 1
    assert max(ms) < 1000, ("扫描期 /api/health/ready max ≥ 1s —— 事件循环仍被堵", max(ms), ms)
    assert set(statuses) == {"200"}, ("扫描期 ready 不应非 200", statuses)
    assert result["status"] == "complete", result
    assert result["scanned"] == N_DIRS * N_FILES + N_REPOS, result
    assert result["new"] == 0 and result["updated"] == 0, result
    async with async_session() as s:
        n_repos = (await s.execute(select(func.count()).select_from(GitRepo))).scalar()
    assert n_repos == N_REPOS, n_repos
    assert len(calls) == N_REPOS + 1, calls
    assert all(thread != main_name for _kind, thread in calls), (
        "git 探测跑在主线程（事件循环）", calls)
    wd = captured.get("watchdog") or {}
    print("RESULT " + json.dumps({
        "fixture_seconds": round(fixture_seconds, 2),
        "scan_seconds": round(t_end - t_start, 2),
        "ready_n": len(ms), "ready_max_ms": round(max(ms), 1),
        "ready_statuses": statuses, "calls": len(calls),
        "watchdog_max_ms": wd.get("max_ms"), "watchdog_top": wd.get("top"),
    }))


asyncio.run(main())
'''


def test_05_acceptance_scanned_12k_with_git_repos_keeps_ready_under_1s():
    out = _run_iso(BODY_ACCEPT, timeout=900)
    assert out["ready_max_ms"] < 1000, out
    assert out["ready_statuses"] == {"200": out["ready_n"]}, out
    assert out["watchdog_max_ms"] is not None and out["watchdog_max_ms"] < 1000, out
    print("ACCEPT", json.dumps(out, ensure_ascii=False))


# ---------------------------------------------------------------------------
# 6 · 接线 / 冻结锚：看门狗默认开启、phase 标签齐全、wrap 不挪冻结代码
# ---------------------------------------------------------------------------

def test_06_watchdog_wiring_default_on_and_phase_labels(monkeypatch):
    import asyncio

    from app.services import loop_lag

    assert tuple(loop_lag.PHASES) == REQUIRED_PHASES, loop_lag.PHASES

    # 默认开启（env 未设）；env=0 关闭
    env_backup = os.environ.pop("TRIDEA_SCAN_LAG_WATCHDOG", None)
    try:
        assert loop_lag.enabled() is True
        os.environ["TRIDEA_SCAN_LAG_WATCHDOG"] = "0"
        assert loop_lag.enabled() is False
    finally:
        os.environ.pop("TRIDEA_SCAN_LAG_WATCHDOG", None)
        if env_backup is not None:
            os.environ["TRIDEA_SCAN_LAG_WATCHDOG"] = env_backup

    # 看门狗只允许 call_later（不许 create_task：那会引入额外调度与生命周期问题）
    watchdog_src = LOOP_LAG_SRC.read_text(encoding="utf-8")
    assert "call_later" in watchdog_src
    assert "create_task" not in watchdog_src

    files_src = FILES_SRC.read_text(encoding="utf-8")
    assert "async def run_scan_worker(run_id: int) -> dict:" in files_src
    assert "loop_lag.start()" in files_src and "loop_lag.stop()" in files_src
    # watchdog 包装整个 FTS 收尾；终态和 finished_at 必须在同步返回后。
    worker = files_src[files_src.index("async def _run_scan_worker_body"):files_src.index("# 扫描收尾的 FTS 同步")]
    assert worker.index("await _sync_file_fts_after_scan(") < worker.index("r.status = terminal_status") < worker.index("r.finished_at =")
    assert "loop_lag.set_phase(\"fts_sync\")" in files_src

    scan_src = SCAN_SRC.read_text(encoding="utf-8")
    for phase in ("walk", "git_probe", "preload", "reaper", "upsert", "src_sync"):
        assert f'loop_lag.set_phase("{phase}")' in scan_src, phase

    caption_src = CAPTION_SRC.read_text(encoding="utf-8")
    for phase in ("caption_load", "caption_network"):
        assert f'loop_lag.set_phase("{phase}")' in caption_src, phase
    assert "_caption_paginate" in caption_src
    assert "await asyncio.to_thread(git_probe.find_repos" in scan_src

    # run_scan_worker 包装层真的启动/停止看门狗（行为测试：body 里能看到 active）
    from app.api import files as files_api

    seen = {}

    async def fake_body(run_id):
        seen["active"] = loop_lag.active() is not None
        return {"status": "complete"}

    # 此段验证默认开启的 wrapper；外部隔离运行器可显式关闭看门狗。
    monkeypatch.delenv("TRIDEA_SCAN_LAG_WATCHDOG", raising=False)
    orig = files_api._run_scan_worker_body
    files_api._run_scan_worker_body = fake_body
    try:
        out = asyncio.run(files_api.run_scan_worker(1))
    finally:
        files_api._run_scan_worker_body = orig
    assert out == {"status": "complete"}
    assert seen["active"] is True, "run_scan_worker 没启动看门狗"
    assert loop_lag.active() is None, "run_scan_worker 结束后看门狗没停"
    print("WIRING OK")