import asyncio
import os
import sys
import tempfile
from pathlib import Path

TEMP_DIR = tempfile.TemporaryDirectory()
os.environ["TRIDEA_DB_PATH"] = str(Path(TEMP_DIR.name) / "derived-data.db")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.models  # noqa: E402,F401
from app.api.combos import trigger_auto_combo  # noqa: E402
from app.api.note import create_note, delete_note, update_note  # noqa: E402
from app.database import async_session, engine, init_db  # noqa: E402
from app.engine.derived_data import content_hash  # noqa: E402
from app.engine.scheduler import enqueue_scheduled_combo  # noqa: E402
from app.models.combo import Combo  # noqa: E402
from app.models.job import Job  # noqa: E402
from app.models.note import Note  # noqa: E402
from app.models.settings import ScheduleConfig  # noqa: E402
from app.schemas.note import NoteCreate, NoteUpdate  # noqa: E402
from app.services import derived_jobs  # noqa: E402
from app.services.jobs import JobCancelledError  # noqa: E402
from sqlalchemy import select  # noqa: E402


async def seed_chain():
    async with async_session() as db:
        note = Note(
            content="original",
            embedding=[1.0, 0.0],
            embedding_status="ready",
            embedding_content_hash=content_hash("original"),
        )
        db.add(note)
        await db.flush()
        direct = Combo(content="direct", parent_ids=[note.id], is_active=True)
        db.add(direct)
        await db.flush()
        downstream = Combo(content="downstream", parent_ids=[direct.id], is_active=True)
        db.add(downstream)
        await db.commit()
        return note.id, direct.id, downstream.id


class FakeContext:
    """Minimal JobContext stand-in for direct handle_note_embedding calls."""

    def __init__(self, cancel: bool = False):
        self.cancel = cancel
        self.progress = 0.0
        self.stage = None

    async def update(self, *, progress=None, stage=None):
        if progress is not None:
            self.progress = progress
        if stage is not None:
            self.stage = stage

    async def check_cancelled(self):
        if self.cancel:
            raise JobCancelledError("Job cancellation requested")


class FakeEmbedClient:
    def __init__(self, vector, error=None):
        self.vector = vector
        self.error = error

    async def embed(self, content, model=None):
        if self.error:
            raise self.error
        return self.vector


async def _assert_job_for_note(db, note_id: str, expected_hash: str):
    """Assert a note_embedding Job exists with the exact dedup_key and payload."""
    job = await db.scalar(
        select(Job).where(Job.dedup_key == f"note:{note_id}:{expected_hash[:32]}")
    )
    assert job is not None
    assert job.job_type == "note_embedding"
    assert job.dedup_key.startswith("note:")
    assert len(job.dedup_key) <= 100
    assert job.payload["note_id"] == note_id
    assert job.payload["expected_hash"] == expected_hash


async def check_update_invalidates_embedding_and_combo_chain():
    note_id, direct_id, downstream_id = await seed_chain()
    async with async_session() as db:
        updated = await update_note(
            note_id,
            NoteUpdate(content="updated"),
            db,
        )
        assert updated.embedding is None
        assert updated.embedding_status == "missing"
        assert updated.embedding_content_hash == content_hash("updated")

    async with async_session() as db:
        direct = await db.get(Combo, direct_id)
        downstream = await db.get(Combo, downstream_id)
        assert direct and not direct.is_active
        assert direct.stale_reason == "source_note_updated"
        assert downstream and not downstream.is_active
        assert downstream.stale_reason == "source_note_updated"


async def check_non_content_update_keeps_derived_data():
    note_id, direct_id, _ = await seed_chain()
    async with async_session() as db:
        updated = await update_note(
            note_id,
            NoteUpdate(author="owner"),
            db,
        )
        assert updated.embedding == [1.0, 0.0]
        assert updated.embedding_status == "ready"

    async with async_session() as db:
        direct = await db.get(Combo, direct_id)
        assert direct and direct.is_active
        assert direct.stale_reason is None


async def check_delete_invalidates_combo_chain():
    note_id, direct_id, downstream_id = await seed_chain()
    async with async_session() as db:
        # 卡 67ba210c：delete_note 现在要 request（租约闸门取身份）；直接调时传 None 即可
        await delete_note(note_id, None, db)

    async with async_session() as db:
        note = await db.get(Note, note_id)
        direct = await db.get(Combo, direct_id)
        downstream = await db.get(Combo, downstream_id)
        assert note and not note.is_active
        assert note.embedding_status == "inactive"
        assert direct and not direct.is_active
        assert direct.stale_reason == "source_note_deleted"
        assert downstream and not downstream.is_active
        assert downstream.stale_reason == "source_note_deleted"


async def check_create_with_embed_config_creates_job():
    async with async_session() as db:
        created = await create_note(
            NoteCreate(content="created with provider", embed_api_key="test-key", embed_model="test-model"),
            db,
        )
        assert created.embedding_status == "pending"
        await _assert_job_for_note(db, created.id, content_hash("created with provider"))


async def check_edit_with_embed_config_creates_job():
    note_id, direct_id, _ = await seed_chain()
    expected_hash = content_hash("updated with provider")
    async with async_session() as db:
        updated = await update_note(
            note_id,
            NoteUpdate(content="updated with provider", embed_api_key="test-key", embed_model="test-model"),
            db,
        )
        assert updated.embedding is None
        assert updated.embedding_status == "pending"
        assert updated.embedding_content_hash == expected_hash
        await _assert_job_for_note(db, note_id, expected_hash)

    async with async_session() as db:
        direct = await db.get(Combo, direct_id)
        assert direct and not direct.is_active


async def check_handler_success_writes_embedding():
    async with async_session() as db:
        note = Note(
            content="happy path",
            embedding_status="pending",
            embedding_content_hash=content_hash("happy path"),
        )
        db.add(note)
        await db.commit()
        note_id = note.id

    original_create_llm = derived_jobs.create_llm
    derived_jobs.create_llm = lambda **kwargs: FakeEmbedClient([0.1, 0.2])
    try:
        result = await derived_jobs.handle_note_embedding(
            FakeContext(),
            {"note_id": note_id, "expected_hash": content_hash("happy path")},
        )
    finally:
        derived_jobs.create_llm = original_create_llm

    assert result["status"] == "ready"
    assert result["note_id"] == note_id
    assert result["dim"] == 2
    async with async_session() as db:
        note = await db.get(Note, note_id)
        assert note.embedding == [0.1, 0.2]
        assert note.embedding_status == "ready"
        assert note.embedding_content_hash == content_hash("happy path")
        assert note.embedding_error is None


async def check_stale_embedding_result_is_discarded():
    async with async_session() as db:
        note = Note(
            content="first version",
            embedding_status="pending",
            embedding_content_hash=content_hash("first version"),
        )
        db.add(note)
        await db.commit()
        note_id = note.id

    started = asyncio.Event()
    release = asyncio.Event()

    class SlowEmbeddingClient:
        async def embed(self, content, model=None):
            started.set()
            await release.wait()
            return [9.0, 9.0]

    original_create_llm = derived_jobs.create_llm
    derived_jobs.create_llm = lambda **kwargs: SlowEmbeddingClient()
    task = None
    try:
        task = asyncio.create_task(
            derived_jobs.handle_note_embedding(
                FakeContext(),
                {"note_id": note_id, "expected_hash": content_hash("first version")},
            )
        )
        await started.wait()

        async with async_session() as db:
            updated = await db.get(Note, note_id)
            assert updated
            updated.content = "second version"
            updated.embedding = None
            updated.embedding_status = "missing"
            updated.embedding_content_hash = content_hash(updated.content)
            await db.commit()

        release.set()
        result = await task
        assert result["status"] == "skipped"
    finally:
        release.set()
        if task and not task.done():
            task.cancel()
        derived_jobs.create_llm = original_create_llm

    async with async_session() as db:
        note = await db.get(Note, note_id)
        assert note and note.content == "second version"
        assert note.embedding is None
        assert note.embedding_status == "missing"


async def check_inactive_note_is_skipped():
    async with async_session() as db:
        note = Note(
            content="inactive note",
            embedding_status="inactive",
            embedding_content_hash=content_hash("inactive note"),
            is_active=False,
        )
        db.add(note)
        await db.commit()
        note_id = note.id

    result = await derived_jobs.handle_note_embedding(
        FakeContext(),
        {"note_id": note_id, "expected_hash": content_hash("inactive note")},
    )
    assert result["status"] == "skipped"
    async with async_session() as db:
        note = await db.get(Note, note_id)
        assert note.embedding_status == "inactive"
        assert note.embedding is None


async def check_llm_failure_marks_note_failed():
    async with async_session() as db:
        note = Note(
            content="will fail",
            embedding_status="pending",
            embedding_content_hash=content_hash("will fail"),
        )
        db.add(note)
        await db.commit()
        note_id = note.id

    def boom(**kwargs):
        raise RuntimeError("provider is down")

    original_create_llm = derived_jobs.create_llm
    derived_jobs.create_llm = boom
    raised = None
    try:
        try:
            await derived_jobs.handle_note_embedding(
                FakeContext(),
                {"note_id": note_id, "expected_hash": content_hash("will fail")},
            )
        except RuntimeError as exc:
            raised = exc
    finally:
        derived_jobs.create_llm = original_create_llm

    assert raised is not None and "provider is down" in str(raised)
    async with async_session() as db:
        note = await db.get(Note, note_id)
        assert note.embedding_status == "failed"
        assert "provider is down" in (note.embedding_error or "")
        assert note.embedding is None


async def check_empty_embedding_fails_note():
    async with async_session() as db:
        note = Note(
            content="empty result",
            embedding_status="pending",
            embedding_content_hash=content_hash("empty result"),
        )
        db.add(note)
        await db.commit()
        note_id = note.id

    original_create_llm = derived_jobs.create_llm
    derived_jobs.create_llm = lambda **kwargs: FakeEmbedClient([])
    raised = None
    try:
        try:
            await derived_jobs.handle_note_embedding(
                FakeContext(),
                {"note_id": note_id, "expected_hash": content_hash("empty result")},
            )
        except RuntimeError as exc:
            raised = exc
    finally:
        derived_jobs.create_llm = original_create_llm

    assert raised is not None and "no vector" in str(raised)
    async with async_session() as db:
        note = await db.get(Note, note_id)
        assert note.embedding_status == "failed"
        assert "no vector" in (note.embedding_error or "")
        assert note.embedding is None


async def check_cancel_restores_pending():
    async with async_session() as db:
        note = Note(
            content="cancel me",
            embedding_status="pending",
            embedding_content_hash=content_hash("cancel me"),
        )
        db.add(note)
        await db.commit()
        note_id = note.id

    original_create_llm = derived_jobs.create_llm
    derived_jobs.create_llm = lambda **kwargs: FakeEmbedClient([0.5])
    raised = None
    try:
        try:
            await derived_jobs.handle_note_embedding(
                FakeContext(cancel=True),
                {"note_id": note_id, "expected_hash": content_hash("cancel me")},
            )
        except JobCancelledError as exc:
            raised = exc
    finally:
        derived_jobs.create_llm = original_create_llm

    assert raised is not None
    async with async_session() as db:
        note = await db.get(Note, note_id)
        assert note.embedding_status == "pending"
        assert note.embedding is None
        assert note.embedding_error is None


async def check_followups_and_backfill_are_bounded():
    async with async_session() as db:
        source = Note(
            content="followup source",
            embedding_status="pending",
            embedding_content_hash=content_hash("followup source"),
        )
        missing = Note(content="missing history", embedding_status="missing")
        db.add_all([source, missing])
        await db.commit()
        source_id = source.id
        missing_id = missing.id

    original_create_llm = derived_jobs.create_llm
    derived_jobs.create_llm = lambda **kwargs: FakeEmbedClient([0.8, 0.2])
    try:
        result = await derived_jobs.handle_note_embedding(
            FakeContext(),
            {
                "note_id": source_id,
                "expected_hash": content_hash("followup source"),
                "embed_api_key": os.urandom(6).hex(),
                "embed_model": "embed-model",
                "chat_api_key": os.urandom(6).hex(),
                "chat_model": "chat-model",
                "trigger_followups": True,
            },
        )
    finally:
        derived_jobs.create_llm = original_create_llm

    assert len(result["followup_job_ids"]) == 2
    async with async_session() as db:
        jobs = list((await db.execute(
            select(Job).where(Job.id.in_(result["followup_job_ids"]))
        )).scalars().all())
        assert {job.job_type for job in jobs} == {"embedding_backfill", "auto_combo"}
        backfill = next(job for job in jobs if job.job_type == "embedding_backfill")

    backfill_result = await derived_jobs.handle_embedding_backfill(
        FakeContext(), dict(backfill.payload)
    )
    assert backfill_result["enqueued"] >= 1
    async with async_session() as db:
        child = await db.scalar(
            select(Job).where(
                Job.job_type == "note_embedding",
                Job.payload.contains(missing_id),
            ).order_by(Job.created_at.desc())
        )
        assert child is not None
        assert child.payload["trigger_followups"] is False
        active_count = len(list((await db.execute(
            select(Job).where(
                Job.job_type == "note_embedding",
                Job.dedup_key == child.dedup_key,
                Job.status.in_(("queued", "running", "cancel_requested")),
            )
        )).scalars().all()))
        assert active_count == 1


async def check_auto_trigger_only_queues_jobs():
    async with async_session() as db:
        config = await db.scalar(select(ScheduleConfig).limit(1))
        if not config:
            config = ScheduleConfig()
            db.add(config)
        config.chat_api_key = os.urandom(6).hex()
        config.chat_model = "scheduled-model"
        ready = Note(
            content="auto trigger ready",
            embedding=[1.0, 0.0],
            embedding_status="ready",
            embedding_content_hash=content_hash("auto trigger ready"),
        )
        db.add(ready)
        await db.commit()
        response = await trigger_auto_combo(db)
        assert response.queued >= 1
        jobs = list((await db.execute(
            select(Job).where(Job.id.in_(response.job_ids))
        )).scalars().all())
        assert jobs and all(job.job_type == "auto_combo" for job in jobs)
        assert all(job.status == "queued" for job in jobs)


async def check_scheduler_only_queues_and_deduplicates():
    async with async_session() as db:
        config = await db.scalar(select(ScheduleConfig).limit(1))
        if not config:
            config = ScheduleConfig()
            db.add(config)
        config.enabled = True
        config.interval_value = 1
        config.interval_unit = "minutes"
        config.chat_api_key = os.urandom(6).hex()
        config.chat_model = "scheduler-model"
        config.last_run_at = None
        note = Note(
            content="scheduler ready",
            embedding=[0.9, 0.1],
            embedding_status="ready",
            embedding_content_hash=content_hash("scheduler ready"),
        )
        db.add(note)
        await db.commit()

        first = await enqueue_scheduled_combo(db, config)
        assert first is not None and first.job_type == "auto_combo"
        first_run = config.last_run_at
        assert first_run is not None

        # Keep only the selected Note eligible, then force the schedule due again
        # while the first Job is still active so dedup is deterministic.
        selected_note_id = first.payload["note_id"]
        all_notes = list((await db.execute(select(Note))).scalars().all())
        for candidate in all_notes:
            if candidate.id != selected_note_id:
                candidate.embedding_status = "missing"
                candidate.embedding = None
        config.last_run_at = None
        await db.commit()
        replay = await enqueue_scheduled_combo(db, config)
        assert replay is not None and replay.id == first.id
        assert config.last_run_at is not None
        active = list((await db.execute(
            select(Job).where(
                Job.job_type == "auto_combo",
                Job.dedup_key == first.dedup_key,
                Job.status.in_(("queued", "running", "cancel_requested")),
            )
        )).scalars().all())
        assert len(active) == 1


async def run_checks():
    await init_db()
    await check_update_invalidates_embedding_and_combo_chain()
    await check_non_content_update_keeps_derived_data()
    await check_delete_invalidates_combo_chain()
    await check_create_with_embed_config_creates_job()
    await check_edit_with_embed_config_creates_job()
    await check_handler_success_writes_embedding()
    await check_stale_embedding_result_is_discarded()
    await check_inactive_note_is_skipped()
    await check_llm_failure_marks_note_failed()
    await check_empty_embedding_fails_note()
    await check_cancel_restores_pending()
    await check_followups_and_backfill_are_bounded()
    await check_auto_trigger_only_queues_jobs()
    await check_scheduler_only_queues_and_deduplicates()
    print("Derived data lifecycle checks: OK")


def test_derived_data_lifecycle():
    try:
        asyncio.run(run_checks())
    finally:
        asyncio.run(engine.dispose())
        TEMP_DIR.cleanup()


if __name__ == "__main__":
    test_derived_data_lifecycle()
