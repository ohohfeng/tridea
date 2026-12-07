import hashlib
import logging

from sqlalchemy import func, select

from app.ai.llm import create_llm
from app.database import get_async_session
from app.engine.auto_combiner import auto_combine
from app.engine.derived_data import content_hash
from app.models.job import Job
from app.models.note import Note
from app.sensitivity import hidden_project_ids, hidden_project_ref, visible_child_clause
from app.services.jobs import (
    ACTIVE_STATUSES,
    JobCancelledError,
    JobContext,
    create_job,
    register_job_handler,
)

logger = logging.getLogger("tridea.derived_jobs")

BACKFILL_LIMIT = 20


def _skipped(note_id: str) -> dict:
    return {"result_type": "note_embedding", "note_id": note_id, "status": "skipped"}


def _embed_provider_digest(payload: dict) -> str:
    """Secure digest of the embed provider config for a backfill dedup key.

    Never includes the raw API key: a sha256 over the provider tuple is enough
    to identify "the same provider" while keeping secrets out of the key.
    """
    raw = "|".join(
        [
            payload.get("embed_base_url") or "",
            payload.get("embed_api_key") or "",
            payload.get("embed_model") or "",
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _active_job_exists(db, job_type: str, dedup_key: str) -> bool:
    return bool(
        await db.scalar(
            select(Job.id)
            .where(
                Job.job_type == job_type,
                Job.dedup_key == dedup_key,
                Job.status.in_(ACTIVE_STATUSES),
            )
            .limit(1)
        )
    )


async def _enqueue_followups(db, payload: dict) -> list[str]:
    """Create the controlled follow-up jobs after an embedding persists.

    - embedding_backfill: one active job per embed provider config so the queue
      is not spammed with duplicate backfills.
    - auto_combo: only when a chat provider was supplied, deduped per note
      version so a note is combined at most once per content hash.
    """
    job_ids: list[str] = []

    backfill = await create_job(
        db,
        job_type="embedding_backfill",
        payload={
            "embed_base_url": payload.get("embed_base_url") or "",
            "embed_api_key": payload.get("embed_api_key") or "",
            "embed_model": payload.get("embed_model") or "",
        },
        dedup_key=_embed_provider_digest(payload),
        max_attempts=1,
    )
    job_ids.append(backfill.id)

    if payload.get("chat_api_key"):
        note_id = str(payload["note_id"])
        expected_hash = str(payload["expected_hash"])
        combo_job = await create_job(
            db,
            job_type="auto_combo",
            payload={
                "note_id": note_id,
                "expected_hash": expected_hash,
                "chat_base_url": payload.get("chat_base_url") or "",
                "chat_api_key": payload.get("chat_api_key") or "",
                "chat_model": payload.get("chat_model") or "",
                "auto_combo_similarity_threshold": payload.get("auto_combo_similarity_threshold"),
                "auto_combo_dedup_threshold": payload.get("auto_combo_dedup_threshold"),
                "auto_combo_top_k": payload.get("auto_combo_top_k"),
                "auto_combo_value_threshold": payload.get("auto_combo_value_threshold"),
                "auto_combo_max_per_note": payload.get("auto_combo_max_per_note"),
            },
            dedup_key=f"combo:{note_id}:{expected_hash[:32]}",
            max_attempts=2,
        )
        job_ids.append(combo_job.id)

    return job_ids


async def handle_note_embedding(context: JobContext, payload: dict) -> dict:
    """Persist a Note's embedding through the durable job queue.

    Semantics (kept idempotent against content changes):
    - Before and after calling the provider, re-check that the note is active
      and that content_hash(note.content) still equals payload["expected_hash"].
      Mismatched/inactive notes return `skipped` and are never overwritten.
    - On success writes embedding / ready / hash.
    - Empty provider vectors are treated as an exception.
    - On any error the note is marked failed only while the current hash still
      matches, then the error is re-raised so the job kernel can auto-retry.
    - JobCancelledError is always re-raised; it never fails the note. While the
      current hash still matches, processing is restored to pending so a later
      enqueue can pick it up.
    - When the payload carries trigger_followups=true, the enqueued follow-ups
      (embedding_backfill + optional auto_combo) are created in the same session
      and their ids returned as `followup_job_ids`.
    """
    note_id = str(payload["note_id"])
    expected_hash = str(payload["expected_hash"])
    session_factory = get_async_session()

    # Pre-check: only process the exact note version captured at enqueue time.
    async with session_factory() as db:
        note = await db.get(Note, note_id)
        # ── 敏感隔离（task-18）：身份无关的 embedding 作业不处理隐藏纸条 ────────────
        # 入队后项目可能被标记敏感（TOCTOU），所以在**取数后、外发前**再判一次：
        # 隐藏纸条的正文一个字节都不发 embed 提供方，也不写 embedding 派生列。
        if note is not None and await hidden_project_ref(db, note.project_id):
            logger.info(
                "SENSITIVE_SKIP job=note_embedding stage=precheck reason=hidden_project "
                "note_id=%s", note_id[:8],
            )
            return _skipped(note_id)
        if note is None or not note.is_active or content_hash(note.content) != expected_hash:
            logger.info(
                "Skipping note_embedding for %s: note missing/inactive or content hash mismatch",
                note_id[:8],
            )
            return _skipped(note_id)
        content = note.content
        note.embedding_status = "processing"
        note.embedding_error = None
        await db.commit()

    try:
        embed_llm = create_llm(
            embed_base_url=payload.get("embed_base_url") or None,
            embed_api_key=payload.get("embed_api_key") or None,
            embed_model=payload.get("embed_model") or None,
        )
        await context.update(progress=0.3, stage="embedding")
        embedding = await embed_llm.embed(content, model=payload.get("embed_model") or None)
        if not embedding:
            raise RuntimeError("Embedding provider returned no vector")
        await context.check_cancelled()
        await context.update(progress=0.9, stage="persisting")
        await context.check_cancelled()

        # Post-check: discard the result if a newer note version superseded us.
        async with session_factory() as db:
            current = await db.get(Note, note_id)
            if current is None or not current.is_active or content_hash(current.content) != expected_hash:
                logger.info("Discarding stale embedding result for note %s", note_id[:8])
                return _skipped(note_id)
            # 敏感隔离（task-18）：外发期间项目被标记敏感 ⇒ 结果不落库（派生行不新增）。
            # 向量已经发出去了（无法撤回），但至少不再把派生数据沉淀进主库。
            if await hidden_project_ref(db, current.project_id):
                logger.info(
                    "SENSITIVE_SKIP job=note_embedding stage=postcheck reason=hidden_project "
                    "note_id=%s (embedding result discarded)", note_id[:8],
                )
                return _skipped(note_id)
            current.embedding = embedding
            current.embedding_status = "ready"
            current.embedding_content_hash = expected_hash
            current.embedding_error = None
            await db.commit()
            followup_job_ids = (
                await _enqueue_followups(db, payload) if payload.get("trigger_followups") else []
            )
    except JobCancelledError:
        # Cancelled: never fail the note. If the exact version is still current,
        # restore processing -> pending for a future explicit retry/enqueue.
        async with session_factory() as db:
            current = await db.get(Note, note_id)
            if (
                current
                and current.is_active
                and current.embedding_status == "processing"
                and content_hash(current.content) == expected_hash
            ):
                current.embedding_status = "pending"
                current.embedding_error = None
                await db.commit()
        raise
    except Exception as exc:
        async with session_factory() as db:
            current = await db.get(Note, note_id)
            if (
                current
                and current.is_active
                and current.embedding_status == "processing"
                and content_hash(current.content) == expected_hash
            ):
                current.embedding_status = "failed"
                current.embedding_error = str(exc)[:500]
                await db.commit()
        raise

    result = {
        "result_type": "note_embedding",
        "note_id": note_id,
        "status": "ready",
        "dim": len(embedding),
    }
    if followup_job_ids:
        result["followup_job_ids"] = followup_job_ids
    return result


async def handle_embedding_backfill(context: JobContext, payload: dict) -> dict:
    """Enqueue note_embedding jobs for notes that still need an embedding.

    Scans active notes in `missing`/`failed` state with a null embedding and
    (re)queues a note_embedding job for each inside a single db session. The
    follow-up chain is disabled (trigger_followups=false) so a backfill cannot
    fan out into further backfills/combos (queue-storm guard).
    """
    session_factory = get_async_session()
    limit = max(1, min(int(payload.get("limit") or BACKFILL_LIMIT), 100))
    await context.check_cancelled()
    await context.update(progress=0.05, stage="scanning_notes")
    async with session_factory() as db:
        # ── 敏感隔离（task-18）：取数阶段排除隐藏纸条 ─────────────────────────────
        # 回填是身份无关后台作业；隐藏项目的纸条连候选都不进（否则正文会经后续
        # note_embedding 发 embed 提供方），也不改它的 embedding_status。
        hidden_skipped = int(
            await db.scalar(
                select(func.count()).select_from(Note).where(
                    Note.is_active == True,
                    Note.embedding.is_(None),
                    Note.embedding_status.in_(("missing", "failed")),
                    Note.project_id.in_(hidden_project_ids()),
                )
            )
            or 0
        )
        if hidden_skipped:
            logger.info(
                "SENSITIVE_SKIP job=embedding_backfill stage=select_candidates "
                "reason=hidden_project count=%s", hidden_skipped,
            )
        result = await db.execute(
            select(Note)
            .where(
                Note.is_active == True,
                Note.embedding.is_(None),
                Note.embedding_status.in_(("missing", "failed")),
                visible_child_clause(Note),
            )
            .order_by(Note.created_at.desc())
            .limit(limit)
        )
        notes = result.scalars().all()
        enqueued = 0
        total = max(len(notes), 1)
        for index, note in enumerate(notes):
            await context.check_cancelled()
            await context.update(
                progress=0.1 + (0.8 * index / total),
                stage="queuing_embeddings",
            )
            expected_hash = content_hash(note.content)
            note.embedding_status = "pending"
            note.embedding_content_hash = expected_hash
            note.embedding_error = None
            dedup_key = f"note:{note.id}:{expected_hash[:32]}"
            if not await _active_job_exists(db, "note_embedding", dedup_key):
                enqueued += 1
            await create_job(
                db,
                job_type="note_embedding",
                payload={
                    "note_id": note.id,
                    "expected_hash": expected_hash,
                    "embed_base_url": payload.get("embed_base_url") or "",
                    "embed_api_key": payload.get("embed_api_key") or "",
                    "embed_model": payload.get("embed_model") or "",
                    "trigger_followups": False,
                },
                dedup_key=dedup_key,
                max_attempts=2,
            )
        await db.commit()
    await context.update(progress=0.95, stage="queued_embeddings")
    return {
        "result_type": "embedding_backfill",
        "status": "ready",
        "scanned": len(notes),
        "enqueued": enqueued,
    }


async def handle_auto_combo(context: JobContext, payload: dict) -> dict:
    """Combine a ready note through the durable job queue.

    Re-validates the note is active/ready and that its current content hash
    matches the version captured at enqueue time before delegating to
    auto_combine with source_job_id so a replay of the same job is idempotent.
    """
    note_id = str(payload["note_id"])
    expected_hash = str(payload["expected_hash"])
    session_factory = get_async_session()
    await context.check_cancelled()
    await context.update(progress=0.2, stage="combining")
    async with session_factory() as db:
        note = await db.get(Note, note_id)
        # ── 敏感隔离（task-18）：handler 第二层 ────────────────────────────────────
        # 调度器已在取数阶段排除隐藏纸条，但 job 可能在"入队后、执行前"期间遇到项目
        # 被标记敏感（TOCTOU）⇒ 执行时再判一次：隐藏纸条的正文绝不发外部 chat LLM，
        # 也不产新 combo（`auto_combine` 内部还有第三层，防其他调用方绕过）。
        if note is not None and await hidden_project_ref(db, note.project_id):
            logger.info(
                "SENSITIVE_SKIP job=auto_combo stage=precheck reason=hidden_project "
                "note_id=%s", note_id[:8],
            )
            return {
                "result_type": "auto_combo",
                "note_id": note_id,
                "status": "skipped",
                "reason": "hidden_project",
                "created": 0,
                "combo_ids": [],
            }
        if (
            note is None
            or not note.is_active
            or note.embedding_status != "ready"
            or content_hash(note.content) != expected_hash
        ):
            logger.info(
                "Skipping auto_combo for %s: note missing/inactive/not-ready/hash mismatch",
                note_id[:8],
            )
            return {
                "result_type": "auto_combo",
                "note_id": note_id,
                "status": "skipped",
                "created": 0,
                "combo_ids": [],
            }
        created = await auto_combine(
            note_id,
            db,
            source_job_id=context.job_id,
            chat_base_url=payload.get("chat_base_url") or None,
            chat_api_key=payload.get("chat_api_key") or None,
            chat_model=payload.get("chat_model") or None,
            similarity_threshold=payload.get("auto_combo_similarity_threshold"),
            dedup_threshold=payload.get("auto_combo_dedup_threshold"),
            top_k=payload.get("auto_combo_top_k"),
            value_threshold=payload.get("auto_combo_value_threshold"),
            max_per_note=payload.get("auto_combo_max_per_note"),
        )
        combo_ids = [c.id for c in created]
    # auto_combine commits its results. Do not convert an already-persisted result
    # into a cancelled Job; cooperative cancellation must happen before entry or
    # eventually inside auto_combine at its LLM phase boundaries.
    await context.update(progress=0.95, stage="finalizing_combo")
    return {
        "result_type": "auto_combo",
        "note_id": note_id,
        "status": "ready",
        "created": len(combo_ids),
        "combo_ids": combo_ids,
    }


def register_derived_job_handlers() -> None:
    register_job_handler("note_embedding", handle_note_embedding)
    register_job_handler("embedding_backfill", handle_embedding_backfill)
    register_job_handler("auto_combo", handle_auto_combo)
