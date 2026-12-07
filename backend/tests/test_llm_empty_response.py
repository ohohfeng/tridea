import asyncio
import os
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.models  # noqa: E402,F401
from app.database import Base  # noqa: E402
from app.ai.coder import (  # noqa: E402
    SPEC_RESCUE_MAX_TOKENS,
    _ask_json_rescue,
    _flatten_to_spec_markdown,
    empty_spec_diagnostics,
    generate_app_spec,
)
from app.ai.llm import EMPTY_CONTENT_RETRIES, LLMClient  # noqa: E402
from app.schemas.app_spec import RecommendRequest  # noqa: E402
from app.services.spec_generation import (  # noqa: E402
    EmptySpecError,
    generate_spec,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402


def make_response(content, finish_reason="stop", prompt=10, completion=20):
    return types.SimpleNamespace(
        choices=[
            types.SimpleNamespace(
                message=types.SimpleNamespace(content=content),
                finish_reason=finish_reason,
            )
        ],
        usage=types.SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion),
    )


def make_client(responses):
    create = AsyncMock(side_effect=responses)
    client = LLMClient(chat_api_key=os.urandom(6).hex())
    client.chat_client = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
    )
    return client, create


EMPTY_RESULT = {
    "_empty_reason": "empty_content",
    "_finish_reason": "stop",
    "_raw_snippet": "",
    "_usage": {"input_tokens": 5, "output_tokens": 0},
}

GOOD_RESULT = {
    "name": "测试应用",
    "spec_markdown": "# 测试应用\n\n完整方案",
    "feasibility_score": 0.6,
    "summary": "测试",
    "tech_stack": [],
    "key_features": ["a"],
    "search_queries": [],
    "external_concepts": [],
    "_usage": {"input_tokens": 10, "output_tokens": 20},
}


def fake_combo():
    return types.SimpleNamespace(
        content="桌面笔记工具构想",
        value_score=0.9,
        practicality_score=0.9,
        category="practical",
        tags=[],
    )


def test_ask_json_empty_content_retries_then_diagnostics():
    async def run():
        client, create = make_client(
            [make_response(""), make_response("")]
        )
        result = await client.ask_json("s", "u", model="m")
        assert create.await_count == EMPTY_CONTENT_RETRIES
        assert result.get("_empty_reason") == "empty_content"
        assert result.get("_finish_reason") == "stop"
        assert result.get("_raw_snippet") == ""

    asyncio.run(run())


def test_ask_json_transient_empty_then_recovers():
    async def run():
        client, create = make_client(
            [make_response(""), make_response('{"name": "ok", "spec_markdown": "# OK"}')]
        )
        result = await client.ask_json("s", "u", model="m")
        assert result["spec_markdown"] == "# OK"
        assert "_empty_reason" not in result
        assert create.await_count == 2

    asyncio.run(run())


def test_ask_json_error_object_marks_diagnostics():
    # 2026-09-26: sentinel now only fires when the caller declares the spec contract
    # (expect_spec_markdown=True). It used to be unconditional, which made combiner
    # discard SUCCESSFUL fusion results (combos table: 0 new rows since 2026-09-10).
    async def run():
        client, create = make_client(
            [make_response('{"error": {"message": "rate limited", "code": 429}}')]
        )
        result = await client.ask_json("s", "u", model="m", expect_spec_markdown=True)
        assert result.get("_empty_reason") == "error_object"
        assert "rate limited" in result.get("_provider_error", "")
        assert result.get("_finish_reason") == "stop"

    asyncio.run(run())


def test_ask_json_no_spec_markdown_field_marks_diagnostics():
    # 2026-09-26: same opt-in change as above.
    async def run():
        client, create = make_client(
            [make_response('{"name": "只有名字"}')]
        )
        result = await client.ask_json("s", "u", model="m", expect_spec_markdown=True)
        assert result.get("_empty_reason") == "no_spec_markdown_field"
        assert '"name": "只有名字"' in result.get("_raw_snippet", "")

    asyncio.run(run())


def test_ask_json_no_client_returns_diagnostics():
    async def run():
        client = LLMClient()  # 无 API key -> chat_client is None
        result = await client.ask_json("s", "u", model="m")
        assert result.get("_empty_reason") == "no_client"

    asyncio.run(run())


def _proxy_trimmed_result():
    return {
        "name": "剪贴板记忆中枢",
        "summary": "摘要",
        "_empty_reason": "no_spec_markdown_field",
        "_finish_reason": "stop",
        "_raw_snippet": '{"name": "剪贴板记忆中枢"}',
        "_usage": {"input_tokens": 5, "output_tokens": 100},
    }


def test_ask_json_rescue_retries_with_reduced_tokens_on_proxy_trim():
    async def run():
        llm = types.SimpleNamespace()
        llm.ask_json = AsyncMock(side_effect=[_proxy_trimmed_result(), dict(GOOD_RESULT)])
        result = await _ask_json_rescue(
            llm, system="s", user="u", model="m", temperature=0.5, max_tokens=12000,
        )
        assert result["spec_markdown"].startswith("# 测试应用")
        assert llm.ask_json.await_count == 2
        assert llm.ask_json.call_args_list[1].kwargs["max_tokens"] == SPEC_RESCUE_MAX_TOKENS

    asyncio.run(run())


def test_ask_json_rescue_preserves_diagnostics_when_rescue_fails():
    async def run():
        llm = types.SimpleNamespace()
        llm.ask_json = AsyncMock(
            side_effect=[_proxy_trimmed_result(), _proxy_trimmed_result()]
        )
        result = await _ask_json_rescue(
            llm, system="s", user="u", model="m", temperature=0.5, max_tokens=12000,
        )
        assert result.get("_empty_reason") == "no_spec_markdown_field"
        assert result.get("_rescue_failed") is True
        assert llm.ask_json.await_count == 2

    asyncio.run(run())


def test_ask_json_rescue_does_not_retry_other_reasons():
    async def run():
        llm = types.SimpleNamespace()
        llm.ask_json = AsyncMock(side_effect=[dict(EMPTY_RESULT)])
        result = await _ask_json_rescue(
            llm, system="s", user="u", model="m", temperature=0.5, max_tokens=12000,
        )
        assert result.get("_empty_reason") == "empty_content"
        assert llm.ask_json.await_count == 1

    asyncio.run(run())


ERROR_OBJECT_RESULT = {
    "status": "error",
    "tool": "thought",
    "error": "code = 40400 message = invalid request: input too long",
    "_empty_reason": "error_object",
    "_provider_error": '"code = 40400 message = invalid request: input too long"',
    "_finish_reason": "stop",
    "_raw_snippet": '{"status": "error", "tool": "thought"}',
    "_usage": {"input_tokens": 2654, "output_tokens": 515},
}


def test_ask_json_rescue_retries_error_object_with_same_tokens():
    async def run():
        llm = types.SimpleNamespace()
        llm.ask_json = AsyncMock(side_effect=[dict(ERROR_OBJECT_RESULT), dict(GOOD_RESULT)])
        result = await _ask_json_rescue(
            llm, system="s", user="u", model="m", temperature=0.5, max_tokens=12000,
        )
        assert result["spec_markdown"].startswith("# 测试应用")
        assert llm.ask_json.await_count == 2
        # error_object 是瞬时故障,重试保持原 max_tokens,不降级
        assert llm.ask_json.call_args_list[1].kwargs["max_tokens"] == 12000

    asyncio.run(run())


def test_ask_json_rescue_error_object_retry_failure_preserves_diagnostics():
    async def run():
        llm = types.SimpleNamespace()
        llm.ask_json = AsyncMock(side_effect=[dict(ERROR_OBJECT_RESULT), dict(ERROR_OBJECT_RESULT)])
        result = await _ask_json_rescue(
            llm, system="s", user="u", model="m", temperature=0.5, max_tokens=12000,
        )
        assert result.get("_empty_reason") == "error_object"
        assert result.get("_rescue_failed") is True
        assert "input too long" in str(result.get("_provider_error", ""))
        assert llm.ask_json.await_count == 2

    asyncio.run(run())


DEVIATED_RESULT = {
    "name": "ClipMind",
    "executive_summary": (
        "一款本地剪贴板记忆中枢工具，自动捕获文本与图片，"
        "支持语义归档与秒级检索。内置加密凭证管家，敏感信息安全存档。"
    ),
    "core_features": ["剪贴板自动捕获", "语义归档引擎", "全局快捷键搜索"],
    "architecture": {
        "frontend": "PyWebView",
        "backend": "FastAPI",
        "storage": "SQLite",
    },
    "security_model": "本地 AES-256-GCM 加密",
}


def test_flatten_to_spec_markdown_renders_sections():
    md = _flatten_to_spec_markdown(dict(DEVIATED_RESULT))
    assert "## executive_summary" in md
    assert "## core_features" in md
    assert "- 剪贴板自动捕获" in md
    assert "## architecture" in md
    assert "**backend**: FastAPI" in md
    assert "ClipMind" not in md  # name 是元数据字段,不进入正文


EXTERNAL_ONLY_RESULT = {
    "name": "灵犀剪贴中枢（Clipboard Nexus）",
    "summary": "一款本地后台效率工具，专为解决桌面TXT泛滥问题，复制即归档，语义引导检索",
    "spec_markdown": "",
    "external_concepts": [
        {
            "name": "libsodium",
            "kind": "library",
            "purpose": "AES-256-GCM等加密原语，用于本地敏感数据存储",
            "registry": "github.com/jedisct1/libsodium",
            "verification_query": "libsodium rust binding sodiumoxide",
        }
    ],
}


def test_flatten_includes_external_concepts_when_body_missing():
    md = _flatten_to_spec_markdown(dict(EXTERNAL_ONLY_RESULT))
    assert "## external_concepts" in md
    assert "libsodium" in md
    assert "AES-256-GCM" in md
    assert len(md.strip()) >= 200


def test_ask_json_rescue_flattens_external_concepts_only_response():
    async def run():
        llm = types.SimpleNamespace()
        llm.ask_json = AsyncMock(side_effect=[dict(EXTERNAL_ONLY_RESULT)])
        result = await _ask_json_rescue(
            llm, system="s", user="u", model="m", temperature=0.5, max_tokens=12000,
        )
        assert "libsodium" in result["spec_markdown"]
        assert result.get("_schema_deviated") is True
        assert llm.ask_json.await_count == 1

    asyncio.run(run())


def test_ask_json_rescue_flattens_deviated_schema_without_extra_call():
    async def run():
        llm = types.SimpleNamespace()
        llm.ask_json = AsyncMock(side_effect=[dict(DEVIATED_RESULT)])
        result = await _ask_json_rescue(
            llm, system="s", user="u", model="m", temperature=0.5, max_tokens=12000,
        )
        assert "## executive_summary" in result["spec_markdown"]
        assert "已自动重构为 Markdown" in result["spec_markdown"]
        assert result.get("_schema_deviated") is True
        assert result.get("_empty_reason") is None
        assert llm.ask_json.await_count == 1

    asyncio.run(run())


def test_ask_json_rescue_flattens_rescued_response_too():
    async def run():
        llm = types.SimpleNamespace()
        llm.ask_json = AsyncMock(
            side_effect=[_proxy_trimmed_result(), dict(DEVIATED_RESULT)]
        )
        result = await _ask_json_rescue(
            llm, system="s", user="u", model="m", temperature=0.5, max_tokens=12000,
        )
        assert "## executive_summary" in result["spec_markdown"]
        assert llm.ask_json.await_count == 2

    asyncio.run(run())


def test_generate_app_spec_raises_with_diagnostics_and_skips_refine():
    async def run():
        llm = types.SimpleNamespace()
        llm.ask_json = AsyncMock(side_effect=[dict(EMPTY_RESULT), dict(EMPTY_RESULT)])
        try:
            await generate_app_spec(
                [fake_combo()],
                None,
                user_prompt="做一个笔记应用",
                llm=llm,
                model="m",
                role="architect",
            )
            raise AssertionError("Expected ValueError")
        except ValueError as exc:
            message = str(exc)
            assert "LLM returned an empty spec_markdown" in message
            assert "reason=empty_content" in message
            # 首轮为空 -> 跳过 refine 循环,只有初始生成 + open fusion 两次调用
            assert llm.ask_json.await_count == 2

    asyncio.run(run())


def test_generate_app_spec_open_fusion_rescues_after_empty_first():
    async def run():
        llm = types.SimpleNamespace()
        llm.ask_json = AsyncMock(side_effect=[dict(EMPTY_RESULT), dict(GOOD_RESULT)])
        with tempfile.TemporaryDirectory() as tmp:
            from app.ai import coder

            old_dir = coder.settings.DOCS_OUTPUT_DIR
            coder.settings.DOCS_OUTPUT_DIR = tmp
            try:
                result = await generate_app_spec(
                    [fake_combo()],
                    None,
                    user_prompt="做一个笔记应用",
                    llm=llm,
                    model="m",
                    role="architect",
                )
            finally:
                coder.settings.DOCS_OUTPUT_DIR = old_dir
        assert result["spec_markdown"].startswith("# 测试应用")
        assert result["open_fusion_used"] is True

    asyncio.run(run())


def test_empty_spec_diagnostics_renders_fields():
    diag = empty_spec_diagnostics({
        "_empty_reason": "error_object",
        "_finish_reason": "stop",
        "_provider_error": '{"message": "boom"}',
        "_raw_snippet": "raw content",
    })
    assert "reason=error_object" in diag
    assert "finish_reason=stop" in diag
    assert "boom" in diag
    assert "raw content" in diag


async def make_session():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "spec-empty.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    return tmp, engine, sessions


async def add_combo(session):
    from app.models.combo import Combo

    combo = Combo(
        content="桌面笔记工具构想",
        value_score=0.9,
        practicality_score=0.9,
        category="practical",
        is_active=True,
    )
    session.add(combo)
    await session.commit()
    await session.refresh(combo)
    return combo


def test_spec_generation_backstop_error_includes_diagnostics():
    async def run():
        tmp, engine, sessions = await make_session()

        async def fake_generator(combos, db, **kwargs):
            return {
                "feasibility_score": 0.5,
                "_empty_reason": "no_spec_markdown_field",
                "_raw_snippet": "raw",
            }

        try:
            async with sessions() as session:
                await add_combo(session)
                try:
                    await generate_spec(
                        session,
                        RecommendRequest(prompt="做一个笔记应用"),
                        generator=fake_generator,
                        llm_factory=lambda **kwargs: types.SimpleNamespace(),
                    )
                except EmptySpecError as exc:
                    assert "reason=no_spec_markdown_field" in str(exc)
                    return
                raise AssertionError("Expected EmptySpecError")
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())
