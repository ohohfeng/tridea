import asyncio
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# The lightweight test environment does not include bs4. Search functions are stubbed below.
bs4 = types.ModuleType("bs4")
bs4.BeautifulSoup = lambda *args, **kwargs: None
sys.modules.setdefault("bs4", bs4)

from app.ai import coder
from app.ai.roles import get_role_prompt, reload_role


class FakeLLM:
    def __init__(self, responses):
        self.responses = list(responses)

    async def ask_json(self, **kwargs):
        return self.responses.pop(0)


class Combo:
    value_score = 0.8
    practicality_score = 0.8
    category = "practical"
    tags = []
    content = "用户需要一个本地创意整理工具"


async def fake_stack(packages):
    if not packages:
        return {"total": 0, "verified": 0, "ratio": 0.0, "details": []}
    return {"total": 1, "verified": 1, "ratio": 1.0, "details": [{"name": "fastapi", "exists": True}]}


async def fake_search(queries):
    if not queries:
        return []
    return [{"purpose": "verify", "search_status": "verified", "results": [{"title": "FastAPI docs library", "url": "https://fastapi.tiangolo.com", "snippet": "library docs tutorial"}]}]


async def fake_external(concepts):
    if not concepts:
        return [], []
    return [dict(concepts[0], verified=True)], ["https://example.com/external"]


def response(score, external=False):
    is_low_combo = score < 0.4 and not external
    data = {
        "name": "测试方案",
        "summary": "测试",
        "spec_markdown": "# 测试方案",
        "feasibility_score": score,
        "tech_stack": [] if is_low_combo else [{"name": "fastapi", "registry": "pypi"}],
        "key_features": ["feature"],
        "search_queries": [] if is_low_combo else [{"purpose": "verify", "query_zh": "fastapi", "query_en": "fastapi"}],
        "_usage": {"input_tokens": 100, "output_tokens": 200},
    }
    if external:
        data["external_concepts"] = [{"name": "FastAPI", "kind": "library", "registry": "pypi", "purpose": "实现 API"}]
    return data


def truncated_response(score=0.5):
    return {
        **response(score),
        "spec_markdown": "# 截断但可用的方案",
        "_truncated": True,
    }


async def run_case(responses):
    original_stack = coder.verify_tech_stack
    original_search = coder._run_searches_for_queries
    original_external = coder._verify_external_concepts
    original_output = coder.settings.DOCS_OUTPUT_DIR
    try:
        coder.verify_tech_stack = fake_stack
        coder._run_searches_for_queries = fake_search
        coder._verify_external_concepts = fake_external
        with tempfile.TemporaryDirectory() as tmp:
            coder.settings.DOCS_OUTPUT_DIR = tmp
            return await coder.generate_app_spec([Combo()], None, "测试需求", FakeLLM(responses), role="architect")
    finally:
        coder.verify_tech_stack = original_stack
        coder._run_searches_for_queries = original_search
        coder._verify_external_concepts = original_external
        coder.settings.DOCS_OUTPUT_DIR = original_output


async def run_checks():
    for role in ("architect", "skill-creator", "creative", "tech-writer"):
        reload_role(role)
        assert get_role_prompt(role, "open_fusion_prompt", "")

    high = await run_case([response(0.9)])
    assert not high["open_fusion_used"]
    assert high["total_input_tokens"] == 100

    improved = await run_case([response(0.1), response(0.1), response(0.1), response(0.9, external=True)])
    assert improved["open_fusion_used"]
    assert improved["external_concepts"][0]["verified"]
    assert improved["total_input_tokens"] == 400

    degraded = await run_case([response(0.1), response(0.1), response(0.1), response(0.05)])
    assert not degraded["open_fusion_used"]
    assert "未提升评分" in degraded["improvement_notes"]

    truncated = await run_case([
        truncated_response(),
        truncated_response(),
        truncated_response(),
        truncated_response(),
    ])
    assert 0.0 <= truncated["feasibility_score"] <= 1.0
    assert truncated["truncated"] is True
    assert "-100.0%" not in truncated["spec_markdown"]

    print("Two-stage recommendation checks: OK")


def test_two_stage_recommendation():
    asyncio.run(run_checks())


if __name__ == "__main__":
    test_two_stage_recommendation()
