"""T-33 回归：enqueue_scheduled_upstream_check 入队层（债4 拍板落地）。

背景：该函数曾因 create_job keyword-only 签名位置传参 TypeError 静默坏死
（scheduler.py:119，commit 6e2413d 修复时未补测试）——本文件防该事故形态复发。

harness 采用 test_persistent_jobs.py 的**自建本地 engine** 模式：
进程级 app.database engine 在 import 时绑定 TRIDEA_DB_PATH，若依赖它，
会与先导入模块的临时库生命周期耦合（曾导致全量跑时 unable to open database file）。
自建 engine + Base.metadata.create_all 完全隔离，只测入队层，不测 handler 真网络请求。

⚠️ 被测函数返回值语义：= 本轮 candidates 中拿到 Job 对象的数量
（dedup 命中返回 existing **也计入**），**不是新建数**。判 dedup 复用须看 job 总数不增长。
"""

import asyncio
import tempfile
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: E402,F401  （注册全部模型，供 create_all 建表）
from app.database import Base  # noqa: E402
from app.engine.scheduler import enqueue_scheduled_upstream_check  # noqa: E402
from app.models.job import Job  # noqa: E402
from app.models.project import Project  # noqa: E402
from app.models.settings import ScheduleConfig  # noqa: E402
from app.services.upstream_jobs import select_upstream_candidates  # noqa: E402
from app.services.upstream_jobs import utcnow as upstream_jobs_utcnow  # noqa: E402


async def make_session():
    """自建隔离库（模式同 test_persistent_jobs.py:23-29）。"""
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "upstream-schedule.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    return tmp, engine, sessions


def _project(name: str, *, locked: bool = False, url: str | None = None, tags: list | None = None) -> Project:
    return Project(name=name, slug=name, is_locked=locked, upstream_url=url, tags=tags or [])


def _config() -> ScheduleConfig:
    return ScheduleConfig(
        upstream_check_enabled=True,
        upstream_check_interval_hours=6,
        upstream_last_run_at=None,
    )


def test_locked_project_excluded_from_upstream_queue():
    """第一层防护：加锁项目不进队（不进队、不搜索、不比对）。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            async with sessions() as db:
                locked = _project("up-t-locked", locked=True, url="https://github.com/o/locked")
                unlocked = _project("up-t-free", url="https://github.com/o/free")
                db.add_all([locked, unlocked])
                await db.flush()
                config = _config()
                db.add(config)
                await db.commit()

                queued = await enqueue_scheduled_upstream_check(db, config)
                assert queued == 1, f"应只入队未锁那 1 条，实际 {queued}"

                jobs = list((await db.execute(
                    select(Job).where(Job.job_type == "upstream_check")
                )).scalars().all())
                assert len(jobs) == 1, f"库中 upstream_check job 应仅 1 条，实际 {len(jobs)}"
                assert jobs[0].dedup_key == f"upstream:{unlocked.id}"
                assert jobs[0].payload["project_id"] == unlocked.id
                assert locked.id not in [j.payload.get("project_id") for j in jobs]
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_upstream_queue_dedup_and_interval_gate():
    """第二层：间隔闸（未到期返回 0）+ dedup（活跃 job 复用，不新建）。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            async with sessions() as db:
                proj = _project("up-t-dedup", url="https://github.com/o/dedup")
                db.add(proj)
                await db.flush()
                config = _config()
                db.add(config)
                await db.commit()
                # 标成"已检查过"：本用例只测**纯间隔闸**。
                # 未检查过的新登记项目会走"立即补一轮"的放行分支（老板 2026-09-18），
                # 那条规则与它的风暴防护见 test_upstream_insight.py::
                # test_never_checked_project_bypasses_interval_gate
                proj.upstream_checked_at = upstream_jobs_utcnow()
                await db.commit()

                first = await enqueue_scheduled_upstream_check(db, config)
                assert first == 1, f"唯一跟踪项目应入队 1，实际 {first}"
                assert config.upstream_last_run_at is not None
                jobs_before = len((await db.execute(
                    select(Job).where(Job.job_type == "upstream_check")
                )).scalars().all())

                # 间隔闸：last_run_at 刚刷新，间隔未到 → 返回 0（不查库、不建）
                second = await enqueue_scheduled_upstream_check(db, config)
                assert second == 0, "间隔闸应拦截"

                # 强制间隔到期后重放 → dedup 命中复用，job 总数不得增长
                config.upstream_last_run_at = config.upstream_last_run_at - timedelta(hours=7)
                await db.commit()
                replayed = await enqueue_scheduled_upstream_check(db, config)
                assert replayed == 1, f"重放应命中 dedup 返回 1（candidates 数），实际 {replayed}"
                jobs_after = len((await db.execute(
                    select(Job).where(Job.job_type == "upstream_check")
                )).scalars().all())
                assert jobs_after == jobs_before, f"dedup 应复用：job 总数 {jobs_before} 不应涨到 {jobs_after}"

                active = list((await db.execute(
                    select(Job).where(
                        Job.job_type == "upstream_check",
                        Job.dedup_key == f"upstream:{proj.id}",
                        Job.status.in_(("queued", "running", "cancel_requested")),
                    )
                )).scalars().all())
                assert len(active) == 1, f"活跃 job 应恒为 1 条，实际 {len(active)}"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_select_upstream_candidates_pure_filter():
    """纯函数：锁排除 + 跟踪类判定（零 DB，显式 id 避免 None 弱断言）。

    跟踪类 = 填了 upstream_url，或 tags 命中 TRACKING_TAGS={"开源","只跟踪更新"}；
    加锁一律排除（第一层防护的根断言）。
    """
    locked_with_url = Project(id="p-locked", name="p-locked", slug="p-locked",
                              is_locked=True, upstream_url="https://github.com/o/a", tags=["开源"])
    unlocked_with_url = Project(id="p-free", name="p-free", slug="p-free",
                               is_locked=False, upstream_url="https://github.com/o/b", tags=[])
    unlocked_by_tag = Project(id="p-tag", name="p-tag", slug="p-tag",
                              is_locked=False, upstream_url=None, tags=["只跟踪更新"])
    unlocked_not_tracking = Project(id="p-own", name="p-own", slug="p-own",
                                    is_locked=False, upstream_url=None, tags=["自有"])

    out = select_upstream_candidates(
        [locked_with_url, unlocked_with_url, unlocked_by_tag, unlocked_not_tracking]
    )
    ids = [p.id for p in out]
    assert ids == ["p-free", "p-tag"], f"只应放行「未锁+跟踪」两条，实际 {ids}"
