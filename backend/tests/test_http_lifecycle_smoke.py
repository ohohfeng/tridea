import asyncio
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai.llm import (
    _is_retryable_error,
    _salvage_partial_json,
    close_http_client,
    get_shared_http_client,
)
import app.ai.searcher as searcher
from app.ai.searcher import (
    GitHubSearchEngine,
    close_search_http_client,
    get_search_http_client,
    verify_feasibility,
)


async def run_checks():
    salvaged = _salvage_partial_json('{"name":"x","spec_markdown":"abc')
    assert salvaged["name"] == "x"

    request = httpx.Request("GET", "https://example.com")
    response = httpx.Response(429, request=request)
    error = httpx.HTTPStatusError("rate limited", request=request, response=response)
    assert _is_retryable_error(error)

    llm_client = get_shared_http_client()
    assert llm_client is get_shared_http_client()
    await close_http_client()
    assert llm_client.is_closed

    search_client = get_search_http_client()
    assert search_client is get_search_http_client()

    original_get_client = searcher.get_search_http_client

    class FakeSearchClient:
        async def get(self, *args, **kwargs):
            return httpx.Response(
                200,
                request=httpx.Request("GET", "https://api.github.com/search/repositories"),
                json={"items": [{
                    "full_name": "fastapi/fastapi",
                    "html_url": "https://github.com/fastapi/fastapi",
                    "description": "FastAPI framework",
                }]},
            )

    searcher.get_search_http_client = lambda: FakeSearchClient()
    try:
        results = await GitHubSearchEngine().search("fastapi", 1)
    finally:
        searcher.get_search_http_client = original_get_client
    assert results and results[0]["url"] == "https://github.com/fastapi/fastapi"

    original_search_web = searcher.search_web

    async def unavailable_search(query, num_results=5):
        return {"results": [], "engine": "none", "status": "unavailable"}

    searcher.search_web = unavailable_search
    try:
        unavailable = await verify_feasibility("fastapi")
    finally:
        searcher.search_web = original_search_web
    assert unavailable["feasibility_score"] == 0.5
    assert unavailable["search_status"] == "unavailable"
    await close_search_http_client()
    assert search_client.is_closed

    print("HTTP lifecycle and retry checks: OK")


def test_http_lifecycle_and_retry():
    asyncio.run(run_checks())


if __name__ == "__main__":
    test_http_lifecycle_and_retry()
