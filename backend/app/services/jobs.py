import asyncio
import logging
import socket
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database import get_async_session
from app.models.job import Job

logger = logging.getLogger("tridea.jobs")


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


JOB_POLL_INTERVAL = 3.0
JOB_LEASE_SECONDS = 120
JOB_RETRY_DELAYS = (5, 20, 60)
ACTIVE_STATUSES = ("queued", "running", "cancel_requested")
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")


class JobCancelledError(Exception):
    pass


JobHandler = Callable[["JobContext", dict], Awaitable[dict | None]]
_handlers: dict[str, JobHandler] = {}


def register_job_handler(job_type: str, handler: JobHandler) -> None:
    _handlers[job_type] = handler


class JobContext:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession], job_id: str, worker_id: str):
        self.session_factory = session_factory
        self.job_id = job_id
        self.worker_id = worker_id

    async def update(self, *, progress: float | None = None, stage: str | None = None) -> None:
        values = {
            "heartbeat_at": utcnow(),
            "lease_expires_at": utcnow() + timedelta(seconds=JOB_LEASE_SECONDS),
            "updated_at": utcnow(),
        }
        if progress is not None:
            values["progress"] = max(0.0, min(float(progress), 1.0))
        if stage is not None:
            values["stage"] = stage[:100]
        async with self.session_factory() as db:
            await db.execute(
                update(Job)
                .where(Job.id == self.job_id, Job.lease_owner == self.worker_id)
                .values(**values)
            )
            await db.commit()

    async def check_cancelled(self) -> None:
        async with self.session_factory() as db:
            job = await db.get(Job, self.job_id)
            if job and (job.status == "cancel_requested" or job.cancel_requested_at is not None):
                raise JobCancelledError("Job cancellation requested")


async def create_job(
    db: AsyncSession,
    *,
    job_type: str,
    payload: dict,
    max_attempts: int = 2,
    dedup_key: str | None = None,
) -> Job:
    if dedup_key:
        existing = await db.scalar(
            select(Job)
            .where(
                Job.job_type == job_type,
                Job.dedup_key == dedup_key,
                Job.status.in_(ACTIVE_STATUSES),
            )
            .order_by(Job.created_at.desc())
            .limit(1)
        )
        if existing:
            return existing
    job = Job(
        job_type=job_type,
        dedup_key=dedup_key,
        status="queued",
        stage="queued",
        progress=0.0,
        payload=payload,
        max_attempts=max(1, max_attempts),
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)
    return job


async def request_cancel(db: AsyncSession, job_id: str) -> Job | None:
    job = await db.get(Job, job_id)
    if not job:
        return None
    if job.status in TERMINAL_STATUSES:
        return job
    now = utcnow()
    job.cancel_requested_at = now
    if job.status == "queued":
        job.status = "cancelled"
        job.stage = "cancelled"
        job.finished_at = now
    else:
        job.status = "cancel_requested"
        job.stage = "cancelling"
    await db.commit()
    await db.refresh(job)
    return job


async def retry_job(db: AsyncSession, job_id: str) -> Job | None:
    job = await db.get(Job, job_id)
    if not job:
        return None
    if job.status not in ("failed", "cancelled"):
        return job
    job.status = "queued"
    job.stage = "queued"
    job.progress = 0.0
    job.error_code = None
    job.error_message = None
    job.result = {}
    job.result_type = None
    job.result_id = None
    job.payload = dict(job.payload or {})
    job.cancel_requested_at = None
    job.lease_owner = None
    job.lease_expires_at = None
    job.heartbeat_at = None
    job.started_at = None
    job.finished_at = None
    job.available_at = utcnow()
    job.attempt = 0
    await db.commit()
    await db.refresh(job)
    return job


async def recover_expired_jobs(
    session_factory: async_sessionmaker[AsyncSession], *, startup: bool = False
) -> int:
    """回收租约过期（或启动时残留）的 running job。

    ## ⚠️ attempt 上限在这里必须是硬闸（卡 25984fb2 P1，2026-11-17）

    原实现只把 `status` 改回 `queued`、**完全不看 `attempt`**，于是构成永久循环：

        running → (租约过期/重启) → recover 改 queued → claim 时 attempt+1
                → 再执行 → 再失败 → 再 recover → …… 直到进程死

    实测后果：job `d023e316` `attempt=3 > max_attempts=2`，
    `started_at → finished_at` 跨 **59,578 秒（16.5 小时）**，期间每次撞 SQLite
    写锁就重试一轮。`max_attempts` 形同虚设。

    修法：**先按 attempt 分流**——
    - `attempt >= max_attempts` ⇒ 置 `failed` + `error_code=recovery_exhausted`（不再回收）；
    - 否则 ⇒ 照旧回 `queued`（正常重试路径，不能一刀切判死）。

    `startup=True` 的语义保持不变（启动时旧进程的 lease 已无意义，强制回收），
    但**同样受 attempt 上限约束** —— 否则「重启」就成了绕过上限的后门。
    """
    now = utcnow()
    recovery_filter = Job.status.in_(("running", "cancel_requested"))
    if not startup:
        recovery_filter = recovery_filter & or_(
            Job.lease_expires_at.is_(None), Job.lease_expires_at < now
        )
    async with session_factory() as db:
        # ① 已耗尽的：直接判死（不能回 queued，否则又是无限循环）
        exhausted_filter = recovery_filter & (Job.attempt >= Job.max_attempts)
        exhausted = await db.execute(
            update(Job)
            .where(exhausted_filter)
            .values(
                status="failed",
                stage="failed",
                error_code="recovery_exhausted",
                error_message="attempt exhausted before lease recovery (max_attempts reached)",
                lease_owner=None,
                lease_expires_at=None,
                heartbeat_at=None,
                finished_at=now,
                updated_at=now,
            )
        )
        n_exhausted = int(exhausted.rowcount or 0)

        # ② 还能重试的：回 queued（与原行为一致）
        retryable_filter = recovery_filter & (Job.attempt < Job.max_attempts)
        retryable = await db.execute(
            update(Job)
            .where(retryable_filter)
            .values(
                status="queued",
                stage="recovered",
                lease_owner=None,
                lease_expires_at=None,
                heartbeat_at=None,
                available_at=now,
                updated_at=now,
            )
        )
        n_retryable = int(retryable.rowcount or 0)
        await db.commit()
        if n_exhausted:
            logger.warning(
                "Recovered %s exhausted job(s) as failed (attempt >= max_attempts) — "
                "these would otherwise retry forever (card 25984fb2)",
                n_exhausted,
            )
        return n_exhausted + n_retryable


async def claim_next_job(
    session_factory: async_sessionmaker[AsyncSession], worker_id: str
) -> Job | None:
    now = utcnow()
    async with session_factory() as db:
        candidate_id = await db.scalar(
            select(Job.id)
            .where(
                Job.status == "queued",
                Job.available_at <= now,
                # 卡 25984fb2 P1：已耗尽 attempt 的 job **不得再被领取**。
                # 与 recover_expired_jobs 的分流构成双保险 —— 那边负责「判死」，
                # 这边负责「即使漏判死也绝不执行」。两层都必要：
                # 单靠 recover 挡不住「队列里本来就躺着一个超限 job」的形态。
                Job.attempt < Job.max_attempts,
            )
            .order_by(Job.created_at.asc())
            .limit(1)
        )
        if not candidate_id:
            return None
        claimed = await db.execute(
            update(Job)
            .where(Job.id == candidate_id, Job.status == "queued")
            .values(
                status="running",
                stage="starting",
                attempt=Job.attempt + 1,
                lease_owner=worker_id,
                lease_expires_at=now + timedelta(seconds=JOB_LEASE_SECONDS),
                heartbeat_at=now,
                started_at=func.coalesce(Job.started_at, now),
                updated_at=now,
            )
        )
        if not claimed.rowcount:
            await db.rollback()
            return None
        await db.commit()
        return await db.get(Job, candidate_id)


async def _finish_job(
    session_factory: async_sessionmaker[AsyncSession],
    job_id: str,
    worker_id: str,
    *,
    status: str,
    stage: str,
    progress: float | None,
    result: dict | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    now = utcnow()
    result = result or {}
    async with session_factory() as db:
        values = {
            "status": status,
            "stage": stage,
            "result": result,
            "result_type": result.get("result_type"),
            "result_id": result.get("result_id"),
            "error_code": error_code,
            "error_message": error_message[:1000] if error_message else None,
            "lease_owner": None,
            "lease_expires_at": None,
            "heartbeat_at": None,
            "finished_at": now,
            "updated_at": now,
        }
        if progress is not None:
            values["progress"] = progress
        # Successful jobs cannot be retried, so do not retain request payloads
        # that may contain provider API keys. Failed/cancelled jobs keep theirs
        # to support the explicit retry endpoint.
        if status == "succeeded":
            values["payload"] = {}
        await db.execute(
            update(Job)
            .where(Job.id == job_id, Job.lease_owner == worker_id)
            .values(**values)
        )
        await db.commit()


async def _retry_or_fail(
    session_factory: async_sessionmaker[AsyncSession], job: Job, worker_id: str, exc: Exception
) -> None:
    now = utcnow()
    message = str(exc) or exc.__class__.__name__
    async with session_factory() as db:
        current = await db.get(Job, job.id)
        if not current or current.lease_owner != worker_id:
            return
        if current.cancel_requested_at is not None:
            current.status = "cancelled"
            current.stage = "cancelled"
            current.error_code = "cancelled"
            current.error_message = "Job cancelled by user"
            current.lease_owner = None
            current.lease_expires_at = None
            current.heartbeat_at = None
            current.finished_at = now
            current.updated_at = now
            await db.commit()
            return
        if current.attempt < current.max_attempts:
            delay = JOB_RETRY_DELAYS[min(current.attempt - 1, len(JOB_RETRY_DELAYS) - 1)]
            current.status = "queued"
            current.stage = "retry_wait"
            current.available_at = now + timedelta(seconds=delay)
            current.error_code = exc.__class__.__name__
            current.error_message = message[:1000]
            current.lease_owner = None
            current.lease_expires_at = None
            current.heartbeat_at = None
            await db.commit()
            return
    await _finish_job(
        session_factory, job.id, worker_id,
        status="failed", stage="failed", progress=None,
        error_code=exc.__class__.__name__, error_message=message,
    )


async def run_job(
    session_factory: async_sessionmaker[AsyncSession], job: Job, worker_id: str
) -> None:
    handler = _handlers.get(job.job_type)
    if not handler:
        await _finish_job(
            session_factory, job.id, worker_id,
            status="failed", stage="failed", progress=None,
            error_code="unknown_job_type", error_message=f"No handler for {job.job_type}",
        )
        return
    context = JobContext(session_factory, job.id, worker_id)
    try:
        await context.check_cancelled()
        result = await handler(context, dict(job.payload or {}))
        await context.check_cancelled()
        await _finish_job(
            session_factory, job.id, worker_id,
            status="succeeded", stage="completed", progress=1.0, result=result,
        )
    except JobCancelledError:
        await _finish_job(
            session_factory, job.id, worker_id,
            status="cancelled", stage="cancelled", progress=None,
            error_code="cancelled", error_message="Job cancelled by user",
        )
    except Exception as exc:
        logger.exception("Job %s (%s) failed", job.id, job.job_type)
        await _retry_or_fail(session_factory, job, worker_id, exc)


async def job_worker_loop() -> None:
    session_factory = get_async_session()
    if not session_factory:
        logger.warning("Job worker did not start: no database session factory")
        return
    worker_id = f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
    recovered = await recover_expired_jobs(session_factory, startup=True)
    if recovered:
        logger.info("Recovered %s expired jobs", recovered)
    logger.info("Job worker started: %s", worker_id)
    while True:
        try:
            job = await claim_next_job(session_factory, worker_id)
            if not job:
                await asyncio.sleep(JOB_POLL_INTERVAL)
                continue
            await run_job(session_factory, job, worker_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Job worker loop error")
            await asyncio.sleep(JOB_POLL_INTERVAL)
