import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai.coder import _refine_with_search


class CapturingLLM:
    def __init__(self):
        self.kwargs = {}

    async def ask_json(self, **kwargs):
        self.kwargs = kwargs
        return {"spec_markdown": "# Skill"}


def test_search_refinement_keeps_skill_role_constraints():
    async def run():
        llm = CapturingLLM()
        result = await _refine_with_search(
            llm,
            "model",
            "组合内容",
            "生成一个 Skill",
            {"spec_markdown": "---\nname: demo\n---"},
            "搜索证据",
            role="skill-creator",
        )
        assert result["spec_markdown"] == "# Skill"
        assert "Tridea Skill Creator" in llm.kwargs["system"]
        assert "SKILL.md" in llm.kwargs["user"]
        assert "without changing its content type" in llm.kwargs["user"]

    asyncio.run(run())
