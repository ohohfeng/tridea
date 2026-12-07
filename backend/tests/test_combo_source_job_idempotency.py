import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from _subproc_harness import MARKER_CLI, assert_cli_ok  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def test_combo_source_job_idempotency():
    script = textwrap.dedent(
        """
        import asyncio
        from uuid import uuid4

        import app.models
        from app.database import async_session, engine, init_db
        from app.engine import auto_combiner
        from app.models.combo import Combo
        from app.models.note import Note
        from sqlalchemy import text

        def make_fake_combine(counter):
            async def fake_combine(parents, **kwargs):
                counter["n"] += 1
                return {
                    "content": f"fused-{counter['n']}-{uuid4().hex[:10]}",
                    "content_en": "en",
                    "value_score": 0.9,
                    "source": "synergy",
                    "category": "practical",
                    "practicality_score": 0.8,
                    "tags": ["t"],
                    "score_breakdown": {"k": 1},
                }
            return fake_combine

        async def seed_notes(prefix):
            async with async_session() as db:
                src = Note(content=f"{prefix}-source", embedding=[1.0, 0.0], embedding_status="ready")
                c1 = Note(content=f"{prefix}-cand-1", embedding=[1.0, 0.0], embedding_status="ready")
                c2 = Note(content=f"{prefix}-cand-2", embedding=[1.0, 0.0], embedding_status="ready")
                db.add_all([src, c1, c2])
                await db.commit()
                return src.id

        async def main():
            await init_db()
            source_id = await seed_notes("replay")
            counter = {"n": 0}
            original = auto_combiner.combine_with_llm
            auto_combiner.combine_with_llm = make_fake_combine(counter)
            try:
                async with async_session() as db:
                    created = await auto_combiner.auto_combine(
                        source_id, db, source_job_id="job-abc"
                    )
                    first_calls = counter["n"]
                    assert created and first_calls >= 1
                    created_ids = [combo.id for combo in created]
                    assert all(combo.source_job_id == "job-abc" for combo in created)

                async with async_session() as db:
                    combo = await db.get(Combo, created_ids[0])
                    combo.is_active = False
                    await db.commit()

                async with async_session() as db:
                    replayed = await auto_combiner.auto_combine(
                        source_id, db, source_job_id="job-abc"
                    )
                    assert counter["n"] == first_calls
                    assert {combo.id for combo in replayed} == set(created_ids)
                    assert all(combo.source_job_id == "job-abc" for combo in replayed)

                source_id = await seed_notes("null")
                async with async_session() as db:
                    await db.execute(text("DELETE FROM combos"))
                    await db.commit()
                    created = await auto_combiner.auto_combine(source_id, db)
                    assert created and all(combo.source_job_id is None for combo in created)
            finally:
                auto_combiner.combine_with_llm = original
                await engine.dispose()

        asyncio.run(main())
        print("__CLI_DONE__")
        """
    )
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "combo-source-job.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        result = subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
    assert_cli_ok(result, contains=("__CLI_DONE__",), ctx="combo idempotency probe")
