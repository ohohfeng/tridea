"""job 重试上限与租约回收（卡 25984fb2 P1）。

## 这套测试防的是什么（每条都在 2026-11-17 前会失败）

现场证据（job `d023e316`，file_scan）：`attempt = 3` 但 `max_attempts = 2`，
且 `started_at → finished_at` 跨度 **59,578 秒（16.5 小时）**。

三个缺陷串联造成「无限重试」：

1. **`claim_next_job` 无 attempt 上限检查** —— 每次领取都 `attempt+1`，
   已超 max_attempts 的 job 照样被执行。
2. **`recover_expired_jobs` 回收时不看 attempt** —— 把 running 改回 queued
   （甚至 `startup=True` 时连租约都不看），于是「回收→领取→执行→失败→回收」
   构成永久循环，`max_attempts` 完全失效。
3. **`started_at` 用 coalesce 保留首值** —— 16.5 小时不是单次慢，是跨了整场重试风暴。

## 判据设计（必须能失败）

- `test_claim_refuses_job_over_max_attempts`：造 `attempt >= max_attempts` 的 queued job
  ⇒ claim 必须返回 **None**（不执行）。修复前它会返回该 job ⇒ 红。
- `test_recover_marks_exhausted_as_failed`：造 running 且 `attempt >= max_attempts`
  ⇒ 回收后必须 `status == "failed"`（不是 queued）。修复前是 queued ⇒ 红。
- `test_recover_keeps_retryable_as_queued`：`attempt < max_attempts` 的 running
  ⇒ 回收后仍 `queued`（**不能一刀切全 failed**，那是反向破坏）。
- `test_failing_job_stops_at_max_attempts`：端到端 —— handler 必抛，
  反复 claim+run 直到 claim 返回 None，最终 `status=failed` 且 `attempt <= max_attempts`。
  修复前会无限循环（测试里用固定轮数上限兜住，断言轮数被消耗完而非 job 停下）。
"""

from __future__ import annotations

import asyncio
import tempfile
from datetime import timedelta
from pathlib import Path

import app.models  # noqa: F401
from app.database import Base
from app.models.job import Job
from app.services.jobs import (
    claim_next_job,
    create_job,
    recover_expired_jobs,
    register_job_handler,
    run_job,
    utcnow,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def make_session():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "jobs.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    return tmp, engine, sessions


# ── 判据 1：claim 必须拒绝已超上限的 job ─────────────────────────────────────

def test_claim_refuses_job_over_max_attempts():
    """`attempt >= max_attempts` 的 queued job **不得**被领取。

    修复前：claim 无上限检查 ⇒ 会被领取并再执行一次 ⇒ 本用例红。
    """

    async def run():
        tmp, engine, sessions = await make_session()
        try:
            async with sessions() as db:
                job = await create_job(db, job_type="noop", payload={}, max_attempts=2)
                job_id = job.id
            # 手工把它推到「已耗尽」状态并放回 queued（模拟 recover 造成的形态）
            async with sessions() as db:
                j = await db.get(Job, job_id)
                j.status = "queued"
                j.attempt = 2          # == max_attempts ⇒ 已耗尽
                j.available_at = utcnow() - timedelta(seconds=1)
                await db.commit()

            claimed = await claim_next_job(sessions, "w1")
            assert claimed is None, (
                f"已耗尽（attempt=2/max=2）的 job 竟被领取：{claimed.id if claimed else None} "
                f"—— 这就是无限重试的入口"
            )
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


# ── 判据 2：回收必须把已耗尽的 running 判死 ──────────────────────────────────

def test_recover_marks_exhausted_as_failed():
    """running 且 `attempt >= max_attempts` ⇒ 回收后应是 **failed**。

    修复前：回收只改 status=queued（不看 attempt）⇒ 永远转圈 ⇒ 本用例红。
    """

    async def run():
        tmp, engine, sessions = await make_session()
        try:
            async with sessions() as db:
                job = await create_job(db, job_type="noop", payload={}, max_attempts=2)
                job_id = job.id
            async with sessions() as db:
                j = await db.get(Job, job_id)
                j.status = "running"
                j.attempt = 2
                j.lease_owner = "dead-worker"
                j.lease_expires_at = utcnow() - timedelta(seconds=600)  # 租约已过期
                await db.commit()

            n = await recover_expired_jobs(sessions)
            assert n == 1, f"应回收 1 个，实际 {n}"

            async with sessions() as db:
                j = await db.get(Job, job_id)
                assert j.status == "failed", (
                    f"已耗尽 job 回收后应是 failed，实际 {j.status!r} "
                    f"—— 它会再次进入队列，构成无限循环"
                )
                assert j.error_code == "recovery_exhausted", (
                    f"error_code 应标明耗尽原因，实际 {j.error_code!r}"
                )
                assert j.lease_owner is None, "回收/判死后必须释放租约"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


# ── 判据 3：可重试的仍要回收成 queued（防一刀切）────────────────────────────

def test_recover_keeps_retryable_as_queued():
    """`attempt < max_attempts` 的 running ⇒ 回收后仍应 **queued**（正常重试路径）。"""

    async def run():
        tmp, engine, sessions = await make_session()
        try:
            async with sessions() as db:
                job = await create_job(db, job_type="noop", payload={}, max_attempts=3)
                job_id = job.id
            async with sessions() as db:
                j = await db.get(Job, job_id)
                j.status = "running"
                j.attempt = 1          # < max(3) ⇒ 还能重试
                j.lease_owner = "dead-worker"
                j.lease_expires_at = utcnow() - timedelta(seconds=600)
                await db.commit()

            n = await recover_expired_jobs(sessions)
            assert n == 1

            async with sessions() as db:
                j = await db.get(Job, job_id)
                assert j.status == "queued", (
                    f"未耗尽的 job 回收后应回 queued，实际 {j.status!r} —— 一刀切判死是反向破坏"
                )
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


# ── 判据 4：端到端 —— 必失败的 job 必须停下 ──────────────────────────────────

def test_failing_job_stops_at_max_attempts():
    """handler 必抛时，循环必须**自然停止**（claim 返回 None），而不是永远领到活。

    修复前：`attempt` 无上限 ⇒ 固定轮数内一直能领到 ⇒ 断言「某轮 claim 为 None」失败。
    """

    async def run():
        tmp, engine, sessions = await make_session()

        async def boom(context, payload):
            raise RuntimeError("always fails")

        register_job_handler("test_always_fail", boom)
        try:
            async with sessions() as db:
                await create_job(db, job_type="test_always_fail", payload={}, max_attempts=2)

            rounds = 0
            max_rounds = 30          # 兜住「无限循环」：修复前会耗尽而不停
            stopped = False
            while rounds < max_rounds:
                claimed = await claim_next_job(sessions, "w1")
                if claimed is None:
                    stopped = True
                    break
                await run_job(sessions, claimed, "w1")
                rounds += 1
                # 把 retry_wait 的可用时间拨到过去，避免测试等真实退避
                async with sessions() as db:
                    j = await db.get(Job, claimed.id)
                    if j.status == "queued":
                        j.available_at = utcnow() - timedelta(seconds=1)
                        await db.commit()

            assert stopped, (
                f"跑了 {rounds} 轮仍能领到 job —— attempt 无上限，max_attempts 失效"
            )
            assert rounds <= 3, f"不该重试这么多次：{rounds} 轮（max_attempts=2 应 ≤2 次执行）"

            async with sessions() as db:
                from sqlalchemy import select
                row = (await db.execute(select(Job))).scalars().first()
                assert row.status == "failed", f"最终应 failed，实际 {row.status!r}"
                assert row.attempt <= row.max_attempts, (
                    f"attempt({row.attempt}) 不得超 max_attempts({row.max_attempts})"
                )
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


# ── 判据 5：recover + claim 联合体（这才是 16.5h 的真实形态）──────────────────

def test_recover_then_claim_terminates():
    """`recover → claim → fail → recover` 反复若干轮，**必须收敛**。

    这是 16.5 小时那个 job 的真实形态：不是单纯的重试失败，而是
    「租约过期被回收 → 再领取 → 再撞锁失败」的循环。修复前 attempt 无上限，
    这个循环可以跑任意久；修复后必须在 max_attempts 处判死。
    """

    async def run():
        tmp, engine, sessions = await make_session()

        async def boom(context, payload):
            raise RuntimeError("always fails")

        register_job_handler("test_recover_loop", boom)
        try:
            async with sessions() as db:
                job = await create_job(db, job_type="test_recover_loop", payload={}, max_attempts=2)
                job_id = job.id

            executions = 0
            for _ in range(12):                       # 12 轮上限（够暴露无限循环）
                claimed = await claim_next_job(sessions, "w1")
                if claimed is not None:
                    executions += 1
                    await run_job(sessions, claimed, "w1")

                # 人为制造「租约过期」形态，迫使 recover 介入（模拟进程被杀/重启）
                async with sessions() as db:
                    j = await db.get(Job, job_id)
                    if j.status == "queued":
                        # 拨到过去，让下一轮能领取
                        j.available_at = utcnow() - timedelta(seconds=1)
                        await db.commit()
                    elif j.status == "running":
                        j.lease_expires_at = utcnow() - timedelta(seconds=600)
                        await db.commit()
                await recover_expired_jobs(sessions)

            async with sessions() as db:
                j = await db.get(Job, job_id)
                assert j.status == "failed", (
                    f"12 轮 recover 循环后仍未判死（status={j.status!r}, attempt={j.attempt}）"
                    f"—— 这正是 16.5 小时故障的形态"
                )
                assert j.attempt <= j.max_attempts, (
                    f"attempt({j.attempt}) 超过 max_attempts({j.max_attempts})"
                )
            assert executions <= 3, f"不该执行 {executions} 次（max_attempts=2）"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


# ── 判据 6：file_scan 撞锁应 deferred 而非重试 ──────────────────────────────

def test_file_scan_returns_deferred_on_db_lock(monkeypatch):
    """file_scan handler 遇 `database is locked` 必须返回 deferred，**不抛异常**。

    原行为：抛异常 ⇒ _retry_or_fail 走重试 ⇒ 60s 后再撞锁 ⇒ 重试风暴。
    修复后：返回 {"status": "deferred"}，job 正常结束，下一轮调度再来。
    """
    from sqlalchemy.exc import OperationalError

    import app.services.file_scan_jobs as fsj

    async def run():
        tmp, engine, sessions = await make_session()

        async def locked_begin(db):
            raise OperationalError("SELECT 1", {}, Exception("database is locked"))

        monkeypatch.setattr(fsj, "begin_scan_run", locked_begin)

        class FakeCtx:
            session_factory = sessions

        result = await fsj.handle_file_scan(FakeCtx(), {})
        assert result["status"] == "deferred", (
            f"撞锁应返回 deferred（不重试），实际 {result!r}"
        )
        assert result["reason"] == "database_busy"
        await engine.dispose()
        tmp.cleanup()

    asyncio.run(run())
