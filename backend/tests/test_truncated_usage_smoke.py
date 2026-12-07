import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai.llm import LLMClient


class FakeCompletions:
    async def create(self, **kwargs):
        return SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content='{"name":"截断方案","spec_markdown":"# test"'),
                finish_reason="length",
            )],
            usage=SimpleNamespace(prompt_tokens=123, completion_tokens=456),
        )


async def run_checks():
    client = LLMClient(chat_api_key="fake", chat_model="fake")
    client.chat_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    result = await client.ask_json("system", "user")
    assert result["_truncated"] is True
    assert result["_usage"] == {"input_tokens": 123, "output_tokens": 456}
    print("Truncated usage checks: OK")


def test_truncated_usage():
    asyncio.run(run_checks())


if __name__ == "__main__":
    test_truncated_usage()
