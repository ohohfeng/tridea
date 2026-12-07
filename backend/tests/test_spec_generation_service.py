import asyncio
import sys
import tempfile
from pathlib import Path

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.models  # noqa: E402,F401
from app.database import Base  # noqa: E402
from app.models.app_spec import AppSpec  # noqa: E402
from app.models.combo import Combo  # noqa: E402
from app.schemas.app_spec import RecommendRequest, RegenerateRequest  # noqa: E402
from app.services.spec_generation import (  # noqa: E402
    EmptySpecError,
    NoEligibleCombosError,
    SpecNotFoundError,
    _persist,
    generate_spec,
    regenerate_spec,
)
from app.ai.coder import detect_role_from_prompt  # noqa: E402


def generated(score: float, name: str = "新方案", truncated: bool = False) -> dict:
    return {
        "name": name,
        "spec_markdown": f"# {name}",
        "feasibility_score": score,
        "summary": "服务层测试",
        "attempt_count": 2,
        "attempt_history": [{"round": 1, "score": score}],
        "verified_sources": ["https://example.com"],
        "search_engine_used": "fake",
        "improvement_notes": "",
        "truncated": truncated,
        "open_fusion_used": False,
        "external_concepts": [],
        "total_input_tokens": 10,
        "total_output_tokens": 20,
    }


class DummyLLM:
    pass


def llm_factory(**kwargs):
    return DummyLLM()


async def make_session():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "spec-service.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    return tmp, engine, sessions


async def add_combo(session, content: str = "一个 Skill 自动化构想") -> Combo:
    combo = Combo(
        content=content,
        value_score=0.9,
        practicality_score=0.9,
        category="practical",
        is_active=True,
    )
    session.add(combo)
    await session.commit()
    await session.refresh(combo)
    return combo


def test_generate_spec_persists_auto_role_and_runtime_fields():
    async def run():
        tmp, engine, sessions = await make_session()
        captured = {}

        async def fake_generator(combos, db, **kwargs):
            captured.update(kwargs)
            return generated(0.85, truncated=True)

        try:
            async with sessions() as session:
                combo = await add_combo(session)
                result = await generate_spec(
                    session,
                    RecommendRequest(prompt="帮我创建一个 skill", role="auto"),
                    generator=fake_generator,
                    llm_factory=llm_factory,
                )
                assert result.app_spec.combo_id == combo.id
                assert result.app_spec.role == "skill-creator"
                assert result.app_spec.status == "verified"
                assert result.rounds_used == 2
                assert result.truncated is True
                assert captured["role"] == "skill-creator"
                stored = await session.get(AppSpec, result.app_spec.id)
                assert stored and stored.total_input_tokens == 10
                assert stored.truncated is True
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_generate_spec_reuses_result_for_same_source_job():
    async def run():
        tmp, engine, sessions = await make_session()
        calls = 0

        async def fake_generator(combos, db, **kwargs):
            nonlocal calls
            calls += 1
            return generated(0.85)

        try:
            async with sessions() as session:
                await add_combo(session)
                first = await generate_spec(
                    session,
                    RecommendRequest(),
                    generator=fake_generator,
                    llm_factory=llm_factory,
                    source_job_id="job-1",
                )
                second = await generate_spec(
                    session,
                    RecommendRequest(),
                    generator=fake_generator,
                    llm_factory=llm_factory,
                    source_job_id="job-1",
                )
                assert first.app_spec.id == second.app_spec.id
                assert first.app_spec.source_job_id == "job-1"
                assert calls == 1
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_generate_spec_rejects_empty_combo_pool():
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            async with sessions() as session:
                try:
                    await generate_spec(
                        session,
                        RecommendRequest(),
                        generator=lambda *args, **kwargs: None,
                        llm_factory=llm_factory,
                    )
                except NoEligibleCombosError:
                    return
                raise AssertionError("Expected NoEligibleCombosError")
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_generate_spec_rejects_empty_markdown():
    async def run():
        tmp, engine, sessions = await make_session()

        async def fake_generator(combos, db, **kwargs):
            return {**generated(0.9), "name": "未命名应用", "spec_markdown": ""}

        try:
            async with sessions() as session:
                await add_combo(session)
                try:
                    await generate_spec(
                        session,
                        RecommendRequest(prompt="桌面剪贴板智能分类"),
                        generator=fake_generator,
                        llm_factory=llm_factory,
                    )
                except EmptySpecError:
                    assert await session.scalar(select(AppSpec)) is None
                    return
                raise AssertionError("Expected EmptySpecError")
        finally:
            await engine.dispose()
            tmp.cleanup()

    from sqlalchemy import select
    asyncio.run(run())


def test_auto_role_ignores_unrelated_combo_keywords():
    async def run():
        tmp, engine, sessions = await make_session()
        captured = {}

        async def fake_generator(combos, db, **kwargs):
            captured.update(kwargs)
            return generated(0.85)

        try:
            async with sessions() as session:
                await add_combo(session, "Agent Skill 自动化工作流")
                await generate_spec(
                    session,
                    RecommendRequest(prompt="做一个桌面剪贴板和临时笔记应用", role="auto"),
                    generator=fake_generator,
                    llm_factory=llm_factory,
                )
                assert captured["role"] == "architect"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_auto_role_respects_explicit_skill_exclusion():
    assert detect_role_from_prompt("这是一个 Agent 桌面应用，不是 Skill，不要按 Skill 生成") == "architect"
    assert detect_role_from_prompt("自动化整理笔记的桌面工具") == "architect"


def test_auto_role_uses_specific_content_intent():
    assert detect_role_from_prompt("请生成一个 AtomCode Skill 工作流") == "skill-creator"
    assert detect_role_from_prompt("请编写一份 API 使用指南") == "tech-writer"
    assert detect_role_from_prompt("设计一个库存管理系统") == "architect"
    assert detect_role_from_prompt("设计一个科幻小说世界观") == "creative"
    assert detect_role_from_prompt("增加失败重试和增量同步", default_role="skill-creator") == "skill-creator"


def test_regenerate_improved_supersedes_and_backfills_thread():
    async def run():
        tmp, engine, sessions = await make_session()
        captured = {}

        async def fake_generator(combos, db, **kwargs):
            captured.update(kwargs)
            return generated(0.9, "提升方案")

        try:
            async with sessions() as session:
                await add_combo(session)
                previous = AppSpec(
                    name="旧方案",
                    spec_markdown="# 旧方案",
                    feasibility_score=0.6,
                    status="draft",
                    user_prompt="旧需求",
                    thread_id="",
                    role="architect",
                )
                session.add(previous)
                await session.commit()
                await session.refresh(previous)

                result = await regenerate_spec(
                    session,
                    previous.id,
                    RegenerateRequest(prompt="新需求", role="creative"),
                    generator=fake_generator,
                    llm_factory=llm_factory,
                )
                await session.refresh(previous)
                assert previous.status == "superseded"
                assert previous.thread_id == result.app_spec.thread_id
                assert result.app_spec.parent_spec_id == previous.id
                assert result.app_spec.user_prompt == "新需求"
                assert result.app_spec.role == "creative"
                assert result.comparison == {
                    "prev_score": 0.6,
                    "new_score": 0.9,
                    "verdict": "improved",
                }
                assert captured["previous_spec"]["spec_markdown"] == "# 旧方案"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_regenerate_degraded_preserves_previous_current_status():
    async def run():
        tmp, engine, sessions = await make_session()

        async def fake_generator(combos, db, **kwargs):
            return generated(0.4, "下降方案")

        try:
            async with sessions() as session:
                await add_combo(session)
                previous = AppSpec(
                    name="当前方案",
                    spec_markdown="# 当前方案",
                    feasibility_score=0.8,
                    status="verified",
                    user_prompt="需求",
                    thread_id="thread-1",
                    role="architect",
                )
                session.add(previous)
                await session.commit()
                await session.refresh(previous)

                result = await regenerate_spec(
                    session,
                    previous.id,
                    RegenerateRequest(),
                    generator=fake_generator,
                    llm_factory=llm_factory,
                )
                await session.refresh(previous)
                assert previous.status == "verified"
                assert result.app_spec.status == "draft"
                assert "下降,已尝试提升" in result.app_spec.improvement_notes
                assert result.comparison["verdict"] == "degraded"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_regenerate_redetects_role_when_prompt_changes():
    async def run():
        tmp, engine, sessions = await make_session()
        captured = {}

        async def fake_generator(combos, db, **kwargs):
            captured.update(kwargs)
            return generated(0.85, "应用方案")

        try:
            async with sessions() as session:
                await add_combo(session)
                previous = AppSpec(
                    name="旧 Skill",
                    spec_markdown="# 旧 Skill",
                    feasibility_score=0.8,
                    status="verified",
                    user_prompt="生成一个 Skill",
                    thread_id="thread-role",
                    role="skill-creator",
                )
                session.add(previous)
                await session.commit()
                await session.refresh(previous)

                result = await regenerate_spec(
                    session,
                    previous.id,
                    RegenerateRequest(prompt="这不是 Skill，请生成一个桌面知识管理应用"),
                    generator=fake_generator,
                    llm_factory=llm_factory,
                )
                assert captured["role"] == "architect"
                assert result.app_spec.role == "architect"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_regenerate_preserves_role_for_ambiguous_revision():
    async def run():
        tmp, engine, sessions = await make_session()
        captured = {}

        async def fake_generator(combos, db, **kwargs):
            captured.update(kwargs)
            return generated(0.85, "增强 Skill")

        try:
            async with sessions() as session:
                await add_combo(session)
                previous = AppSpec(
                    name="旧 Skill",
                    spec_markdown="# 旧 Skill",
                    feasibility_score=0.8,
                    status="verified",
                    user_prompt="生成一个笔记整理 Skill",
                    thread_id="thread-preserve-role",
                    role="skill-creator",
                )
                session.add(previous)
                await session.commit()
                await session.refresh(previous)

                result = await regenerate_spec(
                    session,
                    previous.id,
                    RegenerateRequest(prompt="增加失败重试和增量同步"),
                    generator=fake_generator,
                    llm_factory=llm_factory,
                )
                assert captured["role"] == "skill-creator"
                assert result.app_spec.role == "skill-creator"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_persist_rolls_back_failed_commit():
    class FailingSession:
        def __init__(self):
            self.added = None
            self.rolled_back = False

        def add(self, spec):
            self.added = spec

        async def commit(self):
            raise RuntimeError("commit failed")

        async def rollback(self):
            self.rolled_back = True

        async def refresh(self, spec):
            raise AssertionError("refresh must not run after failed commit")

    async def run():
        session = FailingSession()
        spec = AppSpec(name="失败方案", spec_markdown="# 失败")
        try:
            await _persist(session, spec)
        except RuntimeError as exc:
            assert str(exc) == "commit failed"
            assert session.added is spec
            assert session.rolled_back is True
            return
        raise AssertionError("Expected commit failure")

    asyncio.run(run())


def test_regenerate_missing_spec_is_explicit():
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            async with sessions() as session:
                try:
                    await regenerate_spec(
                        session,
                        "missing",
                        RegenerateRequest(),
                        generator=lambda *args, **kwargs: None,
                        llm_factory=llm_factory,
                    )
                except SpecNotFoundError:
                    return
                raise AssertionError("Expected SpecNotFoundError")
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())
