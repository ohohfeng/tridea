"""批次 4：文件巡检**多扫描根** —— 契约测试（多根遍历 / 单飞闸 / caption 跨根预算 / 单根不变量）。

对应任务卡 c0eec5ac（A 线）。隔离纪律：全部走子进程 + `TRIDEA_DB_PATH` 临时库
（X:/Workspace/temp/2026-11-14-req-derived-batch4/pytest/<label>/）+ ASGITransport；
不碰生产库、不打 8010、不 git 提交。r16/r20/r25 冻结断言仍在原文件——本文件
只测批次 4 新增行为与「库里只有 1 根 ⇒ 与旧实现逐字一致」的不变量（M1/M2 变异证明判据可失败）。

两个测试缝的分工：
- T1/T3/M1 用 `TRIDEA_FILE_SCAN_BASE` 测试缝（与冻结测试同款）：所有根映射到 fixture 目录，
  验证"单根态行为不变"与"去重把同物理目录收敛成一遍"；
- T2/T4 用**原生模式**（不设该缝，pop TRIDEA_HOST_PREFIX）：根路径即真实 fixture 目录，
  验证多根真遍历顺序、逐根基线、root 亲和与 caption 跨根合计。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

sys.path.insert(0, str(BACKEND_ROOT))

#: 任务卡指定的临时根（Windows 形态绝对路径；库与 fixture 都落这里，不落仓库、不落 C 盘默认）
TEMP_ROOT = Path(tempfile.mkdtemp(prefix="tridea-release-tests-"))


def _mkwork(label: str) -> Path:
    d = TEMP_ROOT / f"{label}-{os.getpid()}"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    return d


def _mkfiles(root: Path, names: dict[str, str]) -> None:
    for rel, content in names.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


_PRELUDE = (
    "import asyncio, os, sys\n"
    "SENTINEL = '__SUBPROC_OK__'\n"
    "BACKEND = r'@@BACKEND@@'\n"
    "sys.path.insert(0, BACKEND)\n"
    "import app.models  # noqa\n"
    "from app.database import init_db, async_session\n"
    "from app.main import app\n"
    "from app.api import files as files_api\n"
    "from app.services import file_caption, file_scan as fs_service\n"
    "from app.models.file_scan import FileEntry, FileLocation, FileScanRun, ScanRoot\n"
    "from sqlalchemy import select, func\n"
    "import httpx\n"
    "from datetime import datetime, timedelta\n"
)

_WAIT_RUN = """
async def wait_run(run_id, timeout=30.0):
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        async with async_session() as s:
            row = (await s.execute(
                select(FileScanRun).where(FileScanRun.id == run_id))).scalar_one_or_none()
        if row is not None and row.status != "running":
            return row
        await asyncio.sleep(0.05)
    raise AssertionError("run did not finish in time")
"""


def _script(body: str, backend: Path | None = None) -> str:
    backend = backend or BACKEND_ROOT
    script = (
        "import asyncio, os, sys\n"
        + _PRELUDE.replace("@@BACKEND@@", str(backend))
        + _WAIT_RUN
        + "\nasync def main():\n"
        + "    await init_db()\n"
        + textwrap.indent(bodyscript(textwrap.dedent(body).strip(), strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    return finalize(script)


def _run_py(body: str, work: Path, *, backend: Path | None = None, db_name: str = "t.db",
            env_extra: dict | None = None, timeout: int = 240) -> subprocess.CompletedProcess[str]:
    backend = backend or BACKEND_ROOT
    script = _script(body, backend)
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(work / db_name)
    env["PYTHONPATH"] = str(backend)
    env.pop("TRIDEA_TOKEN", None)
    env.pop("TRIDEA_HOST_PREFIX", None)      # 原生模式：宿主路径逐字可读
    env.pop("TRIDEA_FILE_SCAN_BASE", None)   # 需要测试缝的用例显式在 env_extra 里给
    env.pop("TRIDEA_FILE_CAPTION_ENABLED", None)
    env.pop("TRIDEA_FILE_CAPTION_BATCH", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=timeout)


# ---------------------------------------------------------------------------
# T1 · 单根不变量：库里只有 1 根（默认根）⇒ 行为与旧实现逐字一致
# ---------------------------------------------------------------------------

_T1_BODY = r'''
async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
    r = await c.post("/api/files/scan")
    assert r.status_code == 200, r.text
    run_id = r.json()["run_id"]
    row = await wait_run(run_id)
    assert row.status == "complete", (row.status, row.error_message)
    # 单根 ⇒ 计数就是那一次扫描的计数（M1 变异把它翻倍 ⇒ 本行红）
    assert (row.scanned_count, row.new_count, row.updated_count) == (3, 3, 0), \
        (row.scanned_count, row.new_count, row.updated_count)
    async with async_session() as s:
        root_row = (await s.execute(select(ScanRoot))).scalar_one()
        run_row = (await s.execute(select(FileScanRun).where(FileScanRun.id == run_id))).scalar_one()
    # ensure_default_root 语义保留：无根时保底建默认根，run 的代表根 = 它
    assert root_row.host_root == "X:/Workspace/temp", root_row.host_root
    assert run_row.root_id == root_row.id, (run_row.root_id, root_row.id)
    assert root_row.first_scan_at is not None and root_row.last_scan_at is not None
    first1, last1 = root_row.first_scan_at, root_row.last_scan_at
    # 既有端点响应键集与冻结口径一致（normalize_run_view 的 14 键，不多不少）
    runs_resp = (await c.get("/api/files/runs", params={"limit": 5})).json()
    assert runs_resp["items"], runs_resp
    frozen_keys = {"id", "status", "scanned_count", "new_count", "updated_count",
                   "skipped_links", "error_message", "started_at", "finished_at",
                   "normalized", "normalized_from", "normalized_reason",
                   "display_finished_at", "stale_seconds"}
    assert set(runs_resp["items"][0]) == frozen_keys, \
        set(runs_resp["items"][0]) ^ frozen_keys
    files_resp = (await c.get("/api/files", params={"limit": 10})).json()
    assert files_resp["total"] == 3, files_resp["total"]
    # 新端点在单根态的表现：恰好 1 根全启用（新增面，不影响既有端点）
    roots_resp = (await c.get("/api/files/roots")).json()
    assert roots_resp["total"] == 1 and roots_resp["enabled_count"] == 1, roots_resp
    assert roots_resp["items"][0]["host_root"] == "X:/Workspace/temp"
    # 第二次扫描：幂等（new=0；R-20261122-03 起 updated 只计"真的变了"，未变=0）；first_scan_at 基线一次性、last_scan_at 前进
    r2 = await c.post("/api/files/scan")
    assert r2.status_code == 200, r2.text
    row2 = await wait_run(r2.json()["run_id"])
    assert row2.status == "complete", row2.status
    assert (row2.scanned_count, row2.new_count, row2.updated_count) == (3, 0, 0), \
        (row2.scanned_count, row2.new_count, row2.updated_count)
    async with async_session() as s:
        root_row2 = (await s.execute(select(ScanRoot))).scalar_one()
    assert root_row2.first_scan_at == first1, \
        (root_row2.first_scan_at, first1, "首扫基线不得被后续扫描改写")
    assert root_row2.last_scan_at >= last1
print(SENTINEL)
'''


def test_t1_single_root_invariant_and_default_root_semantics():
    work = _mkwork("t1")
    try:
        fix = work / "fix"
        _mkfiles(fix, {"a.md": "# A\n内容 A", "b.txt": "内容 B", "sub/c.py": "print('c')"})
        proc = _run_py(_T1_BODY, work, db_name="t1.db",
                       env_extra={"TRIDEA_FILE_SCAN_BASE": str(fix.as_posix())})
        assert_ok(proc, ctx="T1 single-root invariant")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# T2 · 多根遍历顺序 + 逐根基线 + root 亲和（原生模式：根路径 = 真实 fixture 目录）
# ---------------------------------------------------------------------------

_T2_BODY = r'''
RA, RB, RC = os.environ["T2_RA"], os.environ["T2_RB"], os.environ["T2_RC"]
ORDER = []
real_scan_root = fs_service.scan_root


async def spy_scan_root(session, root, host_prefix=None):
    ORDER.append(root.host_root)
    return await real_scan_root(session, root, host_prefix=host_prefix)


fs_service.scan_root = spy_scan_root

async with async_session() as s:
    t0 = datetime(2026, 11, 14, 10, 0, 0)
    ra = ScanRoot(host_root=RA, include_glob="**/*", enabled=True, created_at=t0)
    rb = ScanRoot(host_root=RB, include_glob="**/*", enabled=True,
                  created_at=t0 + timedelta(seconds=1))
    rc = ScanRoot(host_root=RC, include_glob="**/*", enabled=True,
                  created_at=t0 + timedelta(seconds=2))
    s.add_all([ra, rb, rc]); await s.flush()
    run1 = FileScanRun(root_id=rc.id, status="running", started_at=datetime.utcnow())
    s.add(run1); await s.commit(); await s.refresh(run1)
    run1_id = run1.id

# 代表根（run.root_id=RC）优先，其余按 created_at —— 排序判据可失败（顺序错即红）
res1 = await files_api.run_scan_worker(run1_id)
assert res1["status"] == "complete", res1
assert ORDER == [RC, RA, RB], ("代表根优先 + created_at 升序", ORDER)
assert res1["scanned"] == 5 and res1["new"] == 5 and res1["updated"] == 0, res1

async with async_session() as s:
    roots = (await s.execute(select(ScanRoot).order_by(ScanRoot.created_at))).scalars().all()
    assert len(roots) == 3
    for rt in roots:
        assert rt.first_scan_at is not None, rt.host_root       # 逐根基线：每根各写各的
        assert rt.last_scan_at is not None
    first_map = {rt.host_root: rt.first_scan_at for rt in roots}
    id_by_root = {rt.host_root: rt.id for rt in roots}
    locs = (await s.execute(select(FileLocation))).scalars().all()
    assert len(locs) == 5, len(locs)
    # root 亲和：location 归属它所在的根（多根模型的核心判据）
    for loc in locs:
        hit = next((h for h in (RA, RB, RC) if loc.host_path.startswith(h)), None)
        assert hit is not None, ("location 不属于任何已知根", loc.host_path)
        assert loc.root_id == id_by_root[hit], (loc.host_path, loc.root_id, hit)

# 第二轮：幂等 + 基线不动
ORDER.clear()
async with async_session() as s:
    ra_id = (await s.execute(select(ScanRoot).where(ScanRoot.host_root == RA))).scalar_one().id
    run2 = FileScanRun(root_id=ra_id, status="running", started_at=datetime.utcnow())
    s.add(run2); await s.commit(); await s.refresh(run2)
    run2_id = run2.id
res2 = await files_api.run_scan_worker(run2_id)
assert res2["status"] == "complete", res2
assert ORDER == [RA, RB, RC], ("代表根换成 RA 后顺序随之", ORDER)
# R-20261122-03：updated 只计真实变更（未变文件零写、计数 0），第二轮 updated 必须是 0
assert (res2["scanned"], res2["new"], res2["updated"]) == (5, 0, 0), res2
async with async_session() as s:
    roots2 = (await s.execute(select(ScanRoot).order_by(ScanRoot.created_at))).scalars().all()
    for rt in roots2:
        assert rt.first_scan_at == first_map[rt.host_root], \
            (rt.host_root, rt.first_scan_at, first_map[rt.host_root])
        assert rt.last_scan_at >= first_map[rt.host_root]

async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
    resp = (await c.get("/api/files/roots")).json()
assert resp["total"] == 3 and resp["enabled_count"] == 3, resp
print(SENTINEL)
'''


def test_t2_multi_root_order_baseline_and_affinity():
    work = _mkwork("t2")
    try:
        ra, rb, rc = work / "rootA", work / "rootB", work / "rootC"
        _mkfiles(ra, {"a1.txt": "内容 a1", "a2.md": "# a2"})
        _mkfiles(rb, {"b1.txt": "内容 b1"})
        _mkfiles(rc, {"c1.py": "print('c1')", "c2.txt": "内容 c2"})
        proc = _run_py(_T2_BODY, work, db_name="t2.db", env_extra={
            "T2_RA": ra.as_posix(), "T2_RB": rb.as_posix(), "T2_RC": rc.as_posix(),
        })
        assert_ok(proc, ctx="T2 multi-root order/baseline")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# T3 · 单飞闸 409 + 锁在握 409 + stale 恢复（多根下语义不变）
# ---------------------------------------------------------------------------

_T3_BODY = r'''
async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
    r1 = await c.post("/api/files/scan")
    assert r1.status_code == 200, r1.text
    run1_id = r1.json()["run_id"]
    r2 = await c.post("/api/files/scan")
    assert r2.status_code == 409, (r2.status_code, r2.text[:200])
    d = r2.json()["detail"]
    assert d["error"] == "scan_in_progress" and d["run_id"] == run1_id, d
    row1 = await wait_run(run1_id)
    assert row1.status == "complete", (row1.status, row1.error_message)
    # 锁在握（另一条互斥来源）⇒ 409 且 run_id=None —— 与 job/手动互斥同源，语义不变
    async with fs_service._scan_lock:
        r3 = await c.post("/api/files/scan")
        assert r3.status_code == 409, r3.status_code
        assert r3.json()["detail"]["run_id"] is None, r3.json()
    # stale 恢复：running > 1800s ⇒ 视为崩溃遗留（failed + stale 文案）并放行新 run
    async with async_session() as s:
        rid0 = (await s.execute(select(ScanRoot).limit(1))).scalar_one().id
        stale = FileScanRun(root_id=rid0, status="running",
                            started_at=datetime.utcnow() - timedelta(seconds=1900))
        s.add(stale); await s.commit(); await s.refresh(stale)
        stale_id = stale.id
    r4 = await c.post("/api/files/scan")
    assert r4.status_code == 200, r4.text
    async with async_session() as s:
        stale_row = (await s.execute(
            select(FileScanRun).where(FileScanRun.id == stale_id))).scalar_one()
    assert stale_row.status == "failed", stale_row.status
    assert "stale" in (stale_row.error_message or ""), stale_row.error_message
    row4 = await wait_run(r4.json()["run_id"])
    assert row4.status == "complete", (row4.status, row4.error_message)
print(SENTINEL)
'''


def test_t3_single_flight_gate_409_and_stale_recovery():
    work = _mkwork("t3")
    try:
        fix = work / "fix"
        _mkfiles(fix, {"one.txt": "内容 one"})
        proc = _run_py(_T3_BODY, work, db_name="t3.db",
                       env_extra={"TRIDEA_FILE_SCAN_BASE": str(fix.as_posix())})
        assert_ok(proc, ctx="T3 single-flight 409 + stale")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# T4 · caption 跨根合计预算：每 run 恰一次 caption_pass（多根不放大）
# ---------------------------------------------------------------------------

_T4_BODY = r'''
RA, RB = os.environ["T4_RA"], os.environ["T4_RB"]
CALLS = []


async def spy_caption_pass(*a, **k):
    CALLS.append({"args_n": len(a), "kwargs": dict(k)})
    return file_caption.CaptionStats(created=0, refreshed=0)


file_caption.caption_pass = spy_caption_pass

async with async_session() as s:
    t0 = datetime(2026, 11, 14, 11, 0, 0)
    ra = ScanRoot(host_root=RA, include_glob="**/*", enabled=True, created_at=t0)
    rb = ScanRoot(host_root=RB, include_glob="**/*", enabled=True,
                  created_at=t0 + timedelta(seconds=1))
    s.add_all([ra, rb]); await s.flush()
    run = FileScanRun(root_id=ra.id, status="running", started_at=datetime.utcnow())
    s.add(run); await s.commit(); await s.refresh(run)
    run_id = run.id

res = await files_api.run_scan_worker(run_id)
assert res["status"] == "complete", res
# M2 变异（caption_pass 调两次）⇒ 本断言红：跨根合计必须 = 每 run 一次
assert len(CALLS) == 1, ("caption_pass 每 run 恰一次（跨根合计），不得按根放大", CALLS)
assert CALLS[0]["args_n"] == 2 and not CALLS[0]["kwargs"], \
    (CALLS[0], "不得传大 batch_size 绕过默认预算")
assert file_caption.BATCH_SIZE == 20, \
    ("测试环境未设 TRIDEA_FILE_CAPTION_BATCH ⇒ run 级预算 = 20", file_caption.BATCH_SIZE)

async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
    resp = (await c.get("/api/files/roots")).json()
assert resp["total"] == 2 and resp["enabled_count"] == 2, resp   # 两根都被遍历（无 dedup 误伤）
print(SENTINEL)
'''


def test_t4_caption_budget_is_single_pass_across_roots():
    work = _mkwork("t4")
    try:
        ra, rb = work / "rootA", work / "rootB"
        _mkfiles(ra, {"a1.txt": "内容 a1"})
        _mkfiles(rb, {"b1.txt": "内容 b1"})
        proc = _run_py(_T4_BODY, work, db_name="t4.db", env_extra={
            "T4_RA": ra.as_posix(), "T4_RB": rb.as_posix(),
        })
        assert_ok(proc, ctx="T4 caption cross-root budget")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# T5 · roots 管理端点契约（校验 / 去重 / 启停 / 删除闸 / 新增不触发扫描）
# ---------------------------------------------------------------------------

_T5_BODY = r'''
async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
    async def runs_count():
        async with async_session() as s:
            return (await s.execute(select(func.count()).select_from(FileScanRun))).scalar()

    assert await runs_count() == 0
    # ── 路径校验（绝对路径三判据 + 类型）─────────────────────────────
    r = await c.post("/api/files/roots", json={"host_root": "AI/temp"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "invalid_path", r.text
    r = await c.post("/api/files/roots", json={"host_root": "./x"})
    assert r.status_code == 422, r.text
    r = await c.post("/api/files/roots", json={"host_root": "E:"})
    assert r.status_code == 422, r.text
    r = await c.post("/api/files/roots", json={"host_root": "X:/Workspace/te*st"})
    assert r.status_code == 422 and "通配" in r.json()["detail"]["message"], r.text
    r = await c.post("/api/files/roots", json={"host_root": 123})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "invalid_path", r.text
    r = await c.post("/api/files/roots", json={"host_root": "E:/ok", "include_glob": 5})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "invalid_glob", r.text
    r = await c.post("/api/files/roots", json={"host_root": "E:/ok2", "enabled": "yes"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "invalid_enabled", r.text
    # ── 合法新增（盘符 / UNC / POSIX；尾分隔符与大小写归一）────────────
    r = await c.post("/api/files/roots", json={"host_root": "X:/Workspace/temp/"})
    assert r.status_code == 200 and r.json()["host_root"] == "X:/Workspace/temp", r.text
    rid = r.json()["id"]
    r = await c.post("/api/files/roots", json={"host_root": "X:\\Workspace\\TEMP"})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "duplicate_root", r.text
    r = await c.post("/api/files/roots", json={"host_root": "//srv/share"})
    assert r.status_code == 200, r.text
    unc_id = r.json()["id"]
    r = await c.post("/api/files/roots", json={"host_root": "/posix/abs"})
    assert r.status_code == 200, r.text
    posix_id = r.json()["id"]
    # ── 新增**不自动触发扫描**：全程 runs == 0 ────────────────────────
    assert await runs_count() == 0, "POST /roots 不得创建 file_scan_runs"
    # ── 启停 + glob 可选改 ────────────────────────────────────────────
    r = await c.patch(f"/api/files/roots/{rid}", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False, r.text
    r = await c.patch(f"/api/files/roots/{rid}", json={"include_glob": "**/*.md"})
    assert r.status_code == 200 and r.json()["include_glob"] == "**/*.md", r.text
    r = await c.patch("/api/files/roots/nope", json={"enabled": True})
    assert r.status_code == 404, r.text
    r = await c.patch(f"/api/files/roots/{rid}", json={"enabled": "yes"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "invalid_enabled", r.text
    resp = (await c.get("/api/files/roots")).json()
    assert resp["total"] == 3 and resp["enabled_count"] == 2, resp
    assert set(x["host_root"] for x in resp["items"]) == {"X:/Workspace/temp", "//srv/share", "/posix/abs"}
    # ── 删除闸：有 location 挂靠 ⇒ 409；干净 ⇒ 200 ───────────────────
    async with async_session() as s:
        e = FileEntry(sha256="a" * 64, size=1, ext=".md", category="文档", is_text=True)
        s.add(e); await s.flush()
        s.add(FileLocation(file_entry_id=e.id, host_path="X:/Workspace/temp/x.md", rel_path="x.md",
                           root_id=rid, size=1, mtime=1.0, status="indexed"))
        await s.commit()
    r = await c.delete(f"/api/files/roots/{rid}")
    assert r.status_code == 409 and r.json()["detail"]["error"] == "root_in_use", r.text
    r = await c.delete(f"/api/files/roots/{posix_id}")
    assert r.status_code == 200 and r.json() == {"ok": True, "id": posix_id}, r.text
    r = await c.delete("/api/files/roots/nope")
    assert r.status_code == 404, r.text
    resp = (await c.get("/api/files/roots")).json()
    assert resp["total"] == 2, resp
print(SENTINEL)
'''


def test_t5_roots_api_contract():
    work = _mkwork("t5")
    try:
        proc = _run_py(_T5_BODY, work, db_name="t5.db")
        assert_ok(proc, ctx="T5 roots API contract")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# M1/M2 · 变异自检：判据必须能失败（影子副本，不改活树）
# ---------------------------------------------------------------------------

def _shadow_mutation(rel: str, old: str, new: str) -> Path:
    """影子 backend 副本 + 定点变异；锚点唯一性在父进程断言（唯一才可定点）。"""
    shadow = Path(tempfile.mkdtemp(prefix="tridea-mr-mut-")) / "backend"
    shutil.copytree(BACKEND_ROOT / "app", shadow / "app",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    f = shadow / rel
    src = f.read_text(encoding="utf-8")
    assert src.count(old) == 1, (rel, "anchor not unique", src.count(old))
    mutated = src.replace(old, new)
    compile(mutated, f"<mutation:{rel}>", "exec")
    f.write_text(mutated, encoding="utf-8")
    return shadow


_M1_OLD = "res.scanned += one.scanned"
_M1_NEW = "res.scanned += one.scanned * 2"

_M2_OLD = "cap = await file_caption.caption_pass(s, await _vision_client())"
_M2_NEW = (_M2_OLD + "\n"
           + "                        " + _M2_OLD)   # 双调 ⇒ 预算放大一倍


def _mutation_red(body: str, rel: str, old: str, new: str, env_extra: dict, label: str) -> None:
    shadow = _shadow_mutation(rel, old, new)
    work = _mkwork(label)
    try:
        proc = _run_py(body, work, backend=shadow, db_name="mut.db", env_extra=env_extra)
        out = (proc.stdout or "") + (proc.stderr or "")
        assert proc.returncode != 0, f"{label}: mutation stayed GREEN (fake judge)\n{out[-1500:]}"
        assert "AssertionError" in out or SENTINEL not in (proc.stdout or ""), \
            (label, out[-1200:])
        print(f"MUTATION_RED[{label}] rc={proc.returncode}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(shadow.parent, ignore_errors=True)


def test_m1_double_count_mutation_turns_invariant_red():
    """变异：多根累计把 scanned 翻倍 ⇒ 单根不变量判据必须红（防恒真判据）。"""
    work = _mkwork("m1-fix")
    try:
        fix = work / "fix"
        _mkfiles(fix, {"a.md": "# A", "b.txt": "B", "sub/c.py": "print('c')"})
        _mutation_red(_T1_BODY, "app/api/files.py", _M1_OLD, _M1_NEW,
                      {"TRIDEA_FILE_SCAN_BASE": str(fix.as_posix())}, "m1_double_count")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_m2_caption_double_call_mutation_turns_budget_red():
    """变异：caption_pass 每 run 调两次 ⇒ 跨根合计判据必须红。"""
    work = _mkwork("m2-fix")
    try:
        ra, rb = work / "rootA", work / "rootB"
        _mkfiles(ra, {"a1.txt": "a1"})
        _mkfiles(rb, {"b1.txt": "b1"})
        _mutation_red(_T4_BODY, "app/api/files.py", _M2_OLD, _M2_NEW,
                      {"T4_RA": ra.as_posix(), "T4_RB": rb.as_posix()}, "m2_caption_double")
    finally:
        shutil.rmtree(work, ignore_errors=True)
