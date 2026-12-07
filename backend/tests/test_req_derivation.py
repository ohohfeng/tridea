"""批次 1：派生视图进 tridea（4 张派生表 + 回填服务 + job 调度 + 只读 API）契约测试。

纪律（同 req-ledger 系列）：
- 全部 `TRIDEA_DB_PATH` 临时文件 + 子进程（database.py 在 import 期绑定 engine，进程内复用会撞库锁）；
- 服务函数（sync_from_store / verify_sync / needs_sync）引擎无关：测试用独立 aio engine 直连临时库；
- 回填必须自证「源台账跑前跑后行数/摘要不变」；幂等必须有反向断言（二次 apply applied=0）。
"""
from __future__ import annotations

import json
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
sys.path.insert(0, str(BACKEND_ROOT / "scripts"))
from app.services import req_derivation as svc  # noqa: E402
import req_ledger_derived_store as dv_store  # noqa: E402

PID = "11111111-1111-1111-1111-111111111111"
PID2 = "22222222-2222-2222-2222-222222222222"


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
    con = sqlite3.connect(path)
    for pid, name in ((PID, "demo-one"), (PID2, "demo-two")):
        con.execute(
            "INSERT INTO projects (id, name, slug, status, completion, tech_stack, tags,"
            " is_locked, created_at, updated_at) VALUES (?,?,?,'active',0,'[]','[]',0,"
            "'2026-01-01','2026-01-01')", (pid, name, name))
    rows = [(1, PID, "要求 A", "2026-01-01"), (2, PID, "要求 A", "2026-01-02"),
            (3, PID, "要求 B", "2026-01-03")]
    for i, pid, text, ts in rows:
        con.execute(
            "INSERT INTO requirement_entries (id, project_id, verbatim, context, source,"
            " status, created_at) VALUES (?,?,?,'','user-original','active',?)",
            (i, pid, text, ts))
    con.commit()
    con.close()
    return path


@pytest.fixture()
def session_maker(prod_db):
    """独立 aio engine + NullPool：每个 asyncio.run 各自建连，杜绝跨 loop 连接复用。"""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool
    engine = create_async_engine(f"sqlite+aiosqlite:///{prod_db.as_posix()}", poolclass=NullPool)
    yield async_sessionmaker(engine, expire_on_commit=False)
    import asyncio
    asyncio.run(engine.dispose())


def _build_store(tmp_path: Path, *, bad_member: bool = False) -> Path:
    """离线构造派生库（同款 fixture 形状：1 run / 2 组 / 3 成员）。"""
    sdir = tmp_path / "store"
    con = dv_store.open_store(sdir)
    con.executemany(
        "INSERT INTO dv_entries VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(1, PID, "demo-one", "要求 A", "", "user-original", "", "2026-01-01", "active", ""),
         (2, PID, "demo-one", "要求 A", "", "user-original", "", "2026-01-02", "active", ""),
         (3, PID, "demo-one", "要求 B", "", "user-original", "", "2026-01-03", "active", "")])
    con.execute(
        "INSERT INTO dv_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("R1", "2026-01-04T00:00:00", "2026-01-04T00:01:00", "live", "agnes-3.0-flash",
         str(tmp_path / "ledger.db"), 3, "digest123", 1, "COMPLETE", 0.5,
         json.dumps({"usage": {"total_tokens": 42}})))
    groups = [
        ("g0", "R1", PID, "demo-one", "要求 A", "unresolved", "standalone",
         json.dumps(["vague"]), "指代不明", "要求 A", 1, "needs-review", 2),
        ("g1", "R1", PID, "demo-one", "要求 B", "current", "standalone",
         json.dumps([]), None, None, None, "certain", 1),
    ]
    for g in groups:
        con.execute("INSERT INTO dv_groups VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", g)
    con.executemany("INSERT INTO dv_members VALUES (?,?)",
                    [("g0", 1), ("g0", 2), ("g1", 3 if not bad_member else 999)])
    con.execute("INSERT INTO dv_project_state VALUES (?,?,?,?,?)",
                (PID, "demo-one", 3, "R1", "2026-01-04"))
    con.commit()
    con.close()
    return sdir


def _store_data(sdir: Path) -> dict:
    return svc.load_store(sdir)


# ---------------------------------------------------------------------------
# 建表 / 服务
# ---------------------------------------------------------------------------


def test_init_db_creates_four_derivation_tables(prod_db):
    con = sqlite3.connect(f"file:{prod_db.as_posix()}?mode=ro", uri=True)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    assert {"requirement_derivation_runs", "requirement_derivations",
            "requirement_derivation_members",
            "requirement_derivation_project_state"} <= tables


async def _apply(session_maker, sdir: Path):
    async with session_maker() as s:
        return await svc.sync_from_store(s, _store_data(sdir), apply=True)


def test_sync_apply_is_idempotent_and_never_touches_source(prod_db, session_maker, tmp_path):
    sdir = _build_store(tmp_path)
    digest_before, rows_before = svc.entry_digest(prod_db)

    dry = asyncio_run(_dry(session_maker, sdir))
    assert dry["mode"] == "dry-run" and dry["totals"]["groups"] == 2
    con = sqlite3.connect(prod_db)
    assert con.execute("SELECT COUNT(*) FROM requirement_derivations").fetchone()[0] == 0
    con.close()

    out = asyncio_run(_apply(session_maker, sdir))
    assert out["applied"] == 1 and out["totals"]["members"] == 3
    con = sqlite3.connect(prod_db)
    assert con.execute("SELECT COUNT(*) FROM requirement_derivations").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(*) FROM requirement_derivation_members").fetchone()[0] == 3
    assert con.execute("SELECT flags FROM requirement_derivations WHERE group_key='g0'"
                       ).fetchone()[0] == '["vague"]'
    assert con.execute("SELECT last_max_entry_id FROM requirement_derivation_project_state"
                       ).fetchone()[0] == 3
    con.close()

    again = asyncio_run(_apply(session_maker, sdir))
    assert again["applied"] == 0                     # 幂等：二次 apply 零写入
    digest_after, rows_after = svc.entry_digest(prod_db)
    assert (digest_after, rows_after) == (digest_before, rows_before)  # 源台账逐行不变

    ver = asyncio_run(_verify(session_maker, sdir))
    assert ver["ok"] is True and not ver["problems"]


async def _dry(session_maker, sdir):
    async with session_maker() as s:
        return await svc.sync_from_store(s, _store_data(sdir), apply=False)


async def _verify(session_maker, sdir):
    async with session_maker() as s:
        return await svc.verify_sync(s, _store_data(sdir))


def asyncio_run(coro):
    import asyncio
    return asyncio.run(coro)


def test_sync_rejects_member_from_other_project(prod_db, session_maker, tmp_path):
    sdir = _build_store(tmp_path, bad_member=True)
    with pytest.raises(svc.SyncError):
        asyncio_run(_apply(session_maker, sdir))


def test_needs_sync_false_when_up_to_date(prod_db, session_maker, tmp_path):
    """freshness：同步后再次检查必须 False（job 才能安静跳过）。"""
    sdir = _build_store(tmp_path)
    asyncio_run(_apply(session_maker, sdir))

    async def check():
        async with session_maker() as s:
            return await svc.needs_sync(s, _store_data(sdir))
    need, reason = asyncio_run(check())
    assert need is False and reason == "up-to-date"


def test_fresh_run_detected_and_synced_via_handler(prod_db, session_maker, tmp_path):
    """handler e2e：派生库出现新 run（R2，指针推进）⇒ needs_sync=True ⇒ 同步后组替换。"""
    sdir = _build_store(tmp_path)
    asyncio_run(_apply(session_maker, sdir))
    con = dv_store.open_store(sdir)
    con.execute("INSERT INTO dv_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("R2", "2026-01-05T00:00:00", "2026-01-05T00:01:00", "live",
                 "agnes-3.0-flash", "x", 3, "digest456", 1, "COMPLETE", 0.6, "{}"))
    # 真实 warm-start 语义：整项目组的 run_id 归到新 run；g1 的 claim 被新条目修订
    con.execute("UPDATE dv_groups SET run_id='R2'")
    con.execute("UPDATE dv_groups SET claim='要求 B（v2）' WHERE group_key='g1'")
    con.execute("UPDATE dv_project_state SET last_run_id='R2', last_max_entry_id=3")
    con.commit()
    con.close()

    async def check():
        async with session_maker() as s:
            return await svc.needs_sync(s, _store_data(sdir))
    need, reason = asyncio_run(check())
    assert need is True and "R2" in reason

    from app.services.jobs import JobContext
    ctx = JobContext(session_maker, job_id="test", worker_id="test")
    result = asyncio_run(svc.handle_req_derivation_sync(ctx, {"store_dir": str(sdir)}))
    assert result["status"] == "synced" and result["groups"] == 2
    con = sqlite3.connect(prod_db)
    # 旧 run 的组被整项目替换；runs 表追加 R2
    assert con.execute("SELECT COUNT(*) FROM requirement_derivations WHERE run_id='R1'"
                       ).fetchone()[0] == 0
    assert con.execute("SELECT claim FROM requirement_derivations WHERE group_key='g1'"
                       ).fetchone()[0] == "要求 B（v2）"
    assert con.execute("SELECT COUNT(*) FROM requirement_derivation_runs"
                       ).fetchone()[0] == 2
    con.close()


def test_handler_skips_when_store_missing(prod_db, session_maker, tmp_path):
    from app.services.jobs import JobContext
    ctx = JobContext(session_maker, job_id="test", worker_id="test")
    result = asyncio_run(svc.handle_req_derivation_sync(ctx, {"store_dir": tmp_path / "nope"}))
    assert result["status"] == "skipped"


def test_one_run_covering_two_projects_does_not_crash(prod_db, session_maker, tmp_path):
    """回归（复核 2026-11-14）：全量 run 覆盖 2+ 项目时共享 run 行，不得撞主键。

    旧实现按项目循环重复 session.add(RequirementDerivationRun)，第二项目 flush 即
    IntegrityError（UNIQUE run_id）。修复后：run 只插一次（之后原地更新），两项目组各自落表。
    """
    sdir = _build_store(tmp_path)
    # 生产库补第二个项目 + 它的一条源条目
    con = sqlite3.connect(prod_db)
    con.execute(
        "INSERT INTO requirement_entries (id, project_id, verbatim, context, source,"
        " status, created_at) VALUES (4, ?, '要求 C', '', 'user-original', 'active', '2026-01-06')",
        (PID2,))
    con.commit()
    con.close()
    # 派生库：同一 R1 下给 PID2 一组
    con = dv_store.open_store(sdir)
    con.execute("INSERT INTO dv_entries VALUES (?,?,?,?,?,?,?,?,?,?)",
                (4, PID2, "demo-two", "要求 C", "", "user-original", "", "2026-01-06",
                 "active", ""))
    con.execute("INSERT INTO dv_groups VALUES "
                "('g2','R1',?, 'demo-two','要求 C','current','standalone','[]',"
                "NULL,NULL,NULL,'certain',1)", (PID2,))
    con.execute("INSERT INTO dv_members VALUES ('g2',4)")
    con.execute("INSERT INTO dv_project_state VALUES (?,?,?,?,?)",
                (PID2, "demo-two", 4, "R1", "2026-01-04"))
    con.commit()
    con.close()

    out = asyncio_run(_apply(session_maker, sdir))
    assert out["applied"] == 2, out                      # 两个项目都同步
    assert out["totals"]["groups"] == 3
    con = sqlite3.connect(prod_db)
    assert con.execute("SELECT COUNT(*) FROM requirement_derivation_runs"
                       ).fetchone()[0] == 1              # 共享 run 只落一行
    assert con.execute("SELECT COUNT(*) FROM requirement_derivations"
                       ).fetchone()[0] == 3
    assert con.execute("SELECT COUNT(*) FROM requirement_derivation_members"
                       ).fetchone()[0] == 4
    con.close()


def test_scheduler_enqueue_creates_job_only_when_fresh(prod_db, session_maker, tmp_path,
                                                       monkeypatch):
    """调度钩子：up-to-date 不入队；新 run 入队（dedup_key 防重复）；节流可复位。"""
    sdir = _build_store(tmp_path)
    monkeypatch.setattr(svc, "STORE_DIR", sdir)
    monkeypatch.setattr(svc, "_req_sync_next_check", 0.0)

    async def enqueue():
        async with session_maker() as s:
            return await svc.enqueue_req_derivation_sync_if_due(s)
    # up-to-date（派生库 R1 还没同步进生产）⇒ 其实需要同步 ⇒ 会入队。
    # 先同步一次再测「不入队」分支：
    asyncio_run(_apply(session_maker, sdir))
    monkeypatch.setattr(svc, "_req_sync_next_check", 0.0)
    assert asyncio_run(enqueue()) is False            # up-to-date：不入队

    # 派生库推进到 R2 ⇒ 入队；再调一次被节流挡住；dedup 防重复堆叠
    con = dv_store.open_store(sdir)
    con.execute("INSERT INTO dv_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("R2", "2026-01-05T00:00:00", "2026-01-05T00:01:00", "live",
                 "agnes-3.0-flash", "x", 3, "digest456", 1, "COMPLETE", 0.6, "{}"))
    con.execute("UPDATE dv_project_state SET last_run_id='R2'")
    con.commit()
    con.close()
    monkeypatch.setattr(svc, "_req_sync_next_check", 0.0)
    assert asyncio_run(enqueue()) is True
    monkeypatch.setattr(svc, "_req_sync_next_check", 0.0)
    assert asyncio_run(enqueue()) is True             # dedup_key：仍 True（复用活跃 job）
    con = sqlite3.connect(prod_db)
    assert con.execute("SELECT COUNT(*) FROM jobs WHERE job_type='req_derivation_sync'"
                       ).fetchone()[0] == 1
    con.close()


def test_api_returns_derived_view_members_and_404(prod_db, tmp_path):
    sdir = _build_store(tmp_path)
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool
    maker = async_sessionmaker(
        create_async_engine(f"sqlite+aiosqlite:///{prod_db.as_posix()}", poolclass=NullPool),
        expire_on_commit=False)
    asyncio_run(_apply(maker, sdir))
    body = f"""
    import httpx
    from app.main import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.get("/api/projects/{PID}/requirements/derived")
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["totals"]["groups"] == 2, data
        assert data["totals"]["entries"] == 3, data
        assert data["totals"]["flagged_groups"] == 1, data
        g0 = next(g for g in data["groups"] if g["group_key"] == "g0")
        assert g0["flags"] == ["vague"], g0
        assert g0["member_ids"] == [1, 2], g0
        assert g0["quote_literal"] is True, g0
        assert [m["id"] for m in g0["members"]] == [1, 2], g0
        assert g0["members"][0]["verbatim"] == "要求 A", g0
        assert data["run"]["run_id"] == "R1", data
        r2 = await c.get("/api/projects/{PID2}/requirements/derived")
        assert r2.status_code == 200 and r2.json()["totals"]["groups"] == 0
        r3 = await c.get("/api/projects/99999999-9999-9999-9999-999999999999/requirements/derived")
        assert r3.status_code == 404, r3.text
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


def test_cli_parser_has_req_derive():
    from app.cli import build_parser
    args = build_parser().parse_args(["req", "derive", "-p", "demo-one", "--json"])
    assert args.sub == "derive" and args.project == "demo-one" and args.json is True