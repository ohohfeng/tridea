"""批次 2：文件巡检定时化（migration 341 + 调度闸 + job handler 接线）契约测试。

离线纪律：不真扫 X:/Workspace/temp（那是 193MB 全量）；handler 的扫描执行体已在
r16/r20/r25/file_scan 系列里被冻结测试钉死，本文件只测**批次 2 新增的接线**：
- migration 341 三列落库（DEFAULT 进 DDL）；
- 调度闸：enabled=0 零动作 / 间隔闸 / 入队即推进 last_run / 活跃 job 存在不重复入队；
- handler 接线：begin_scan_run（skip 路径）+ 懒导入 run_scan_worker（monkeypatch 假执行体）。
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

sys.path.insert(0, str(BACKEND_ROOT))


def _run_py(code: str, db_path: Path, *, check: bool = True):
    script = (
        "import asyncio, os, sys\n"
        f"sys.path.insert(0, r'{BACKEND_ROOT}')\n"
        "import app.models\n"
        "from app.database import init_db\n"
        "async def main():\n"
        "    await init_db()\n"
        "@@BODY@@\n"
        "asyncio.run(main())\n"
    ).replace("@@BODY@@", textwrap.indent(textwrap.dedent(code).strip(), "    "))
    script = finalize(script)
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(db_path)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    proc = subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)
    if check:
        assert_ok(proc)
    return proc


@pytest.fixture()
def prod_db(tmp_path):
    path = tmp_path / "tridea.db"
    _run_py(f"print({SENTINEL!r})", path)
    return path


@pytest.fixture()
def session_maker(prod_db):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool
    engine = create_async_engine(f"sqlite+aiosqlite:///{prod_db.as_posix()}", poolclass=NullPool)
    yield async_sessionmaker(engine, expire_on_commit=False)
    asyncio.run(engine.dispose())


# ---------------------------------------------------------------------------
# migration 341
# ---------------------------------------------------------------------------


def test_migration_341_adds_file_scan_columns_with_ddl_defaults(tmp_path):
    """纪律 1（DEFAULT 进 DDL）的真判据：**存量行**吃 DDL 默认，而不是 ORM default。

    构造一个「老形状」库（schedule_config 无三列 + 一行存量），跑 init_db 后：
    ALTER TABLE ... DEFAULT 0/24 必须把存量行填上默认值。
    （全新库走 create_all，列同样存在但无 DDL 默认 —— 本仓全表同例，不在此测。）
    """
    db = tmp_path / "legacy.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE schedule_config (id TEXT PRIMARY KEY, enabled BOOLEAN)")
    con.execute("INSERT INTO schedule_config (id, enabled) VALUES ('legacy-row', 1)")
    con.commit()
    con.close()
    _run_py(f"print({SENTINEL!r})", db)

    con = sqlite3.connect(db)
    cols = {r[1]: r[4] for r in con.execute("PRAGMA table_info(schedule_config)")}
    row = con.execute("SELECT file_scan_enabled, file_scan_interval_hours "
                      "FROM schedule_config WHERE id='legacy-row'").fetchone()
    versions = [r[0] for r in con.execute(
        "SELECT version FROM schema_migrations ORDER BY version")]
    con.close()
    assert cols.get("file_scan_enabled") == "0", cols
    assert cols.get("file_scan_interval_hours") == "24", cols
    assert "file_scan_last_run_at" in cols
    assert row == (0, 24), row            # 存量行吃到 DDL 默认
    assert 341 in versions


def test_fresh_db_has_all_three_columns(prod_db):
    con = sqlite3.connect(f"file:{prod_db.as_posix()}?mode=ro", uri=True)
    cols = {r[1] for r in con.execute("PRAGMA table_info(schedule_config)")}
    versions = [r[0] for r in con.execute(
        "SELECT version FROM schema_migrations ORDER BY version")]
    con.close()
    assert {"file_scan_enabled", "file_scan_interval_hours", "file_scan_last_run_at"} <= cols
    assert 341 in versions


# ---------------------------------------------------------------------------
# 调度闸
# ---------------------------------------------------------------------------


async def _seed_config(session_maker, *, enabled: bool, last_run, hours: int = 24):
    from app.models.settings import ScheduleConfig
    async with session_maker() as s:
        cfg = ScheduleConfig(enabled=False, file_scan_enabled=enabled,
                             file_scan_interval_hours=hours, file_scan_last_run_at=last_run)
        s.add(cfg)
        await s.commit()
        await s.refresh(cfg)
        return cfg.id


async def _enqueue(session_maker):
    from sqlalchemy import select
    from app.engine.scheduler import enqueue_scheduled_file_scan
    from app.models.settings import ScheduleConfig
    async with session_maker() as db:
        cfg = (await db.execute(select(ScheduleConfig).limit(1))).scalar_one()
        return await enqueue_scheduled_file_scan(db, cfg)


def _job_count(prod_db) -> int:
    con = sqlite3.connect(prod_db)
    n = con.execute("SELECT COUNT(*) FROM jobs WHERE job_type='file_scan'").fetchone()[0]
    con.close()
    return n


def test_enqueue_disabled_is_noop(prod_db, session_maker):
    asyncio_run(_seed_config(session_maker, enabled=False, last_run=None))
    assert asyncio_run(_enqueue(session_maker)) is False
    assert _job_count(prod_db) == 0


def test_enqueue_due_creates_job_and_advances_last_run(prod_db, session_maker):
    asyncio_run(_seed_config(session_maker, enabled=True, last_run=None))
    assert asyncio_run(_enqueue(session_maker)) is True
    assert _job_count(prod_db) == 1
    con = sqlite3.connect(prod_db)
    last = con.execute("SELECT file_scan_last_run_at FROM schedule_config").fetchone()[0]
    con.close()
    assert last is not None, "入队即推进 last_run（失败也等下一轮，不连打）"

    # 间隔内第二次 ⇒ False（interval 闸）
    assert asyncio_run(_enqueue(session_maker)) is False
    assert _job_count(prod_db) == 1


def test_enqueue_again_after_interval_and_dedup(prod_db, session_maker):
    from datetime import datetime, timedelta
    asyncio_run(_seed_config(session_maker, enabled=True, last_run=None))
    assert asyncio_run(_enqueue(session_maker)) is True
    # 把 last_run 拨回 25h 前 ⇒ 间隔闸放行；但活跃 job 仍在（测试进程无 worker 消费）⇒ False
    con = sqlite3.connect(prod_db)
    old = (datetime.utcnow() - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S")
    con.execute("UPDATE schedule_config SET file_scan_last_run_at=?", (old,))
    con.commit()
    con.close()
    assert asyncio_run(_enqueue(session_maker)) is False, "活跃 file_scan job 存在时不重复入队"
    assert _job_count(prod_db) == 1


def asyncio_run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# handler 接线（扫描执行体已由 r16/r20/r25/file_scan 系列冻结测试钉死，这里只测接线）
# ---------------------------------------------------------------------------


def test_handler_skips_when_a_run_is_already_running(prod_db, session_maker, tmp_path):
    """单飞：已有 running run ⇒ handler 返回 skipped（不进重试、不重复扫描）。"""
    from app.models.file_scan import FileScanRun
    from app.services.jobs import JobContext

    async def seed_running():
        async with session_maker() as s:
            root = __import__("app").models.file_scan.ScanRoot(
                host_root="/fixture", include_glob="**/*", enabled=True)
            s.add(root)
            await s.flush()
            s.add(FileScanRun(root_id=root.id, status="running",
                              started_at=__import__("datetime").datetime.utcnow()))
            await s.commit()
    asyncio_run(seed_running())

    ctx = JobContext(session_maker, job_id="t", worker_id="t")
    result = asyncio_run(svc_handle(ctx))
    assert result["status"] == "skipped" and result["reason"] == "scan_in_progress"


async def svc_handle(ctx):
    from app.services.file_scan_jobs import handle_file_scan
    return await handle_file_scan(ctx, {})


def test_handler_runs_worker_and_reports_result(prod_db, session_maker, tmp_path, monkeypatch):
    """无 running ⇒ begin 建 run → 懒导入 run_scan_worker（本测试替换为假执行体，不扫磁盘）。

    handler 是 fire-and-forget（job 返回 queued，扫描后台跑）——等待假执行体落地后断言。
    """
    from app.models.file_scan import FileScanRun
    from app.services.jobs import JobContext
    import app.api.files as files_api

    calls = {"n": 0}

    async def fake_worker(run_id: int) -> dict:
        calls["n"] += 1
        async with session_maker() as s:
            run = (await s.execute(
                __import__("sqlalchemy").select(FileScanRun)
                .where(FileScanRun.id == run_id))).scalar_one()
            run.status = "complete"
            run.scanned_count = 2
            await s.commit()
        return {"status": "complete", "scanned": 2, "new": 2, "updated": 0}

    monkeypatch.setattr(files_api, "run_scan_worker", fake_worker)

    async def flow():
        """handler 返回 queued 后任务在**同一循环**里继续跑（生产 = uvicorn 常驻循环）。"""
        ctx = JobContext(session_maker, job_id="t", worker_id="t")
        result = await svc_handle(ctx)
        for _ in range(60):
            if calls["n"] >= 1:
                break
            await asyncio.sleep(0.05)
        for _ in range(60):
            con = sqlite3.connect(prod_db)
            st = con.execute("SELECT status FROM file_scan_runs WHERE id=?",
                             (result["run_id"],)).fetchone()[0]
            con.close()
            if st == "complete":
                break
            await asyncio.sleep(0.05)
        return result, st

    result, st = asyncio_run(flow())
    assert result["status"] == "queued" and result["run_id"], result
    assert calls["n"] == 1, "handler 必须走懒导入的 run_scan_worker（可被打桩）"
    assert st == "complete", st


def test_settings_roundtrip_persists_file_scan_fields(prod_db):
    """PUT /api/settings/schedule 必须读写 file_scan_* 三字段（前端开关的数据通道）。"""
    body = f"""
    import httpx
    from app.main import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.get("/api/settings/schedule")
        assert r.status_code == 200, r.text
        cur = r.json()
        assert "file_scan_enabled" in cur and "file_scan_interval_hours" in cur, cur.keys()
        payload = {{"enabled": cur["enabled"], "auto_fanout_enabled": cur["auto_fanout_enabled"],
                   "interval_value": cur["interval_value"], "interval_unit": cur["interval_unit"],
                   "chat_base_url": cur["chat_base_url"], "chat_model": cur["chat_model"],
                   "embed_base_url": cur["embed_base_url"], "embed_model": cur["embed_model"],
                   "combo_threshold": cur["combo_threshold"], "merge_threshold": cur["merge_threshold"],
                   "max_combos": cur["max_combos"], "auto_combo_top_k": cur["auto_combo_top_k"],
                   "auto_combo_value_threshold": cur["auto_combo_value_threshold"],
                   "auto_combo_max_per_note": cur["auto_combo_max_per_note"],
                   "file_scan_enabled": True, "file_scan_interval_hours": 12}}
        r2 = await c.put("/api/settings/schedule", json=payload)
        assert r2.status_code == 200, r2.text
        d = r2.json()
        assert d["file_scan_enabled"] is True and d["file_scan_interval_hours"] == 12, d
        r3 = await c.get("/api/settings/schedule")
        assert r3.json()["file_scan_enabled"] is True, r3.json()
    print({SENTINEL!r})
    """
    script = (
        "import asyncio, os, sys\n"
        f"sys.path.insert(0, r'{BACKEND_ROOT}')\n"
        "import app.models\n"
        "from app.database import init_db\n"
        "async def main():\n"
        "    await init_db()\n"
        + textwrap.indent(bodyscript(textwrap.dedent(body)), "    ")
        + "\nasyncio.run(main())\n"
    )
    script = finalize(script)
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(prod_db)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    proc = subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)
    assert_ok(proc)