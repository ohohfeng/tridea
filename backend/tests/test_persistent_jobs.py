import asyncio
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.database import Base
from app.models.job import Job
from app.services.jobs import (
    claim_next_job,
    create_job,
    recover_expired_jobs,
    register_job_handler,
    request_cancel,
    retry_job,
    run_job,
)


async def make_session():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "jobs.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    return tmp, engine, sessions


def test_successful_job_clears_sensitive_payload():
    async def run():
        tmp, engine, sessions = await make_session()

        async def handler(context, payload):
            await context.update(progress=0.5, stage="halfway")
            return {"result_type": "app_spec", "result_id": payload["spec_id"]}

        register_job_handler("test_success", handler)
        try:
            async with sessions() as db:
                created = await create_job(
                    db,
                    job_type="test_success",
                    payload={"spec_id": "spec-1", "chat_api_key": "secret"},
                )
            claimed = await claim_next_job(sessions, "worker-1")
            assert claimed and claimed.id == created.id
            await run_job(sessions, claimed, "worker-1")
            async with sessions() as db:
                completed = await db.get(Job, created.id)
                assert completed.status == "succeeded"
                assert completed.result_id == "spec-1"
                assert completed.payload == {}
                assert completed.lease_owner is None
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_failed_job_keeps_last_persisted_progress():
    async def run():
        tmp, engine, sessions = await make_session()

        async def handler(context, payload):
            await context.update(progress=0.65, stage="working")
            raise RuntimeError("terminal failure")

        register_job_handler("test_progress_failure", handler)
        try:
            async with sessions() as db:
                created = await create_job(
                    db,
                    job_type="test_progress_failure",
                    payload={"x": 1},
                    max_attempts=1,
                )
            claimed = await claim_next_job(sessions, "worker-progress")
            assert claimed and claimed.id == created.id
            await run_job(sessions, claimed, "worker-progress")
            async with sessions() as db:
                completed = await db.get(Job, created.id)
                assert completed.status == "failed"
                assert completed.stage == "failed"
                assert completed.progress == 0.65
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_running_job_cancelled_during_failure_reaches_terminal_state():
    async def run():
        tmp, engine, sessions = await make_session()

        async def handler(context, payload):
            async with sessions() as db:
                cancelled = await request_cancel(db, context.job_id)
                assert cancelled.status == "cancel_requested"
            raise RuntimeError("failure after cancellation")

        register_job_handler("test_cancel_during_failure", handler)
        try:
            async with sessions() as db:
                created = await create_job(
                    db,
                    job_type="test_cancel_during_failure",
                    payload={"chat_api_key": "secret"},
                )
            claimed = await claim_next_job(sessions, "worker-cancel")
            assert claimed and claimed.id == created.id
            await run_job(sessions, claimed, "worker-cancel")
            async with sessions() as db:
                completed = await db.get(Job, created.id)
                assert completed.status == "cancelled"
                assert completed.error_code == "cancelled"
                assert completed.payload["chat_api_key"] == "secret"
                assert completed.lease_owner is None
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_cancel_retry_and_expired_lease_recovery():
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            async with sessions() as db:
                queued = await create_job(db, job_type="unknown", payload={"x": 1})
                cancelled = await request_cancel(db, queued.id)
                assert cancelled.status == "cancelled"
                retried = await retry_job(db, queued.id)
                assert retried.status == "queued"
                assert retried.attempt == 0
                assert retried.payload == {"x": 1}

                expired = Job(
                    job_type="unknown",
                    status="running",
                    stage="working",
                    payload={},
                    lease_owner="dead-worker",
                    lease_expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1),
                )
                db.add(expired)
                await db.commit()
                await db.refresh(expired)
                expired_id = expired.id

            recovered = await recover_expired_jobs(sessions)
            assert recovered == 1
            async with sessions() as db:
                recovered_job = await db.get(Job, expired_id)
                assert recovered_job.status == "queued"
                assert recovered_job.stage == "recovered"
                assert recovered_job.lease_owner is None
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())
