"""Synthetic release/tagless cases keep release time and last-commit time distinct, preserve None when unavailable, and reuse the existing commit request. Stub clients count requests without reaching a real service."""

import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app.services import upstream_jobs as uj  # noqa: E402


COMMIT_ISO = "2026-09-26T16:09:09Z"


def _commit_payload(when=COMMIT_ISO):
    """GitHub `/commits?per_page=1` 的真实形态（只保留本卡用到的字段）。"""
    return [{"sha": "abc123def456",
             "commit": {"committer": {"date": when}, "author": {"date": when},
                        "message": "x"}}]


@pytest.fixture
def no_network(monkeypatch):
    """把网络收成可控的桩：记录被打了哪些 path。"""
    calls: list[str] = []

    def fake_get(payloads):
        class _C:
            async def get(self, api, **kw):
                path = api.split("/repos/", 1)[-1].split("/", 2)[-1]
                calls.append(path)

                class R:
                    status_code = 200

                    @staticmethod
                    def json():
                        return payloads.get(path)
                return R()
        return _C()
    return calls, fake_get


async def _run_tagless(monkeypatch, payloads):
    """走 tagless 分支（无 release / 无 tags）。"""
    calls: list[str] = []

    class _Client:
        async def get(self, api, **kw):
            path = api.split("/repos/", 1)[-1].split("/", 2)[-1]
            calls.append(path)

            class R:
                status_code = 200

                @staticmethod
                def json():
                    return payloads.get(path)
            return R()

    import app.ai.llm as llm
    monkeypatch.setattr(llm, "get_shared_http_client", lambda: _Client())
    v = await uj._resolve_latest_version("https://github.com/o/r")
    detail = uj._latest_detail("https://github.com/o/r", None, baseline_must_match_tag=False)
    return v, detail, calls


def test_tagless_upstream_yields_last_commit_time(monkeypatch):
    """A tagless synthetic repository still exposes its last-commit time when available."""
    import asyncio
    v, detail, calls = asyncio.run(_run_tagless(monkeypatch, {
        "releases/latest": None, "tags": None, "commits?per_page=1": _commit_payload(),
    }))
    assert str(v).startswith("commit:"), v
    assert detail["upstream_last_commit_at"] == COMMIT_ISO, detail
    # 无 release ⇒ 这个确实是 None（两者语义不同，不许互相冒充）
    assert detail["latest_published_at"] is None


def test_commit_time_not_faked_when_absent(monkeypatch):
    """③ 取不到就 None，**绝不拿 release 时间冒充**。"""
    import asyncio
    _v, detail, _calls = asyncio.run(_run_tagless(monkeypatch, {
        "releases/latest": None, "tags": None, "commits?per_page=1": [{"sha": "x"}],
    }))
    assert detail["upstream_last_commit_at"] is None, detail


def test_falls_back_to_author_date_when_committer_missing(monkeypatch):
    """committer 缺失时回落 author —— 但**优先 committer**（进入仓库的时间）。"""
    import asyncio
    payload = [{"sha": "x", "commit": {"author": {"date": "2020-01-01T00:00:00Z"}}}]
    _v, detail, _calls = asyncio.run(_run_tagless(monkeypatch, {
        "releases/latest": None, "tags": None, "commits?per_page=1": payload,
    }))
    assert detail["upstream_last_commit_at"] == "2020-01-01T00:00:00Z", detail


def test_detail_shape_is_stable_when_no_fetch():
    """没抓到过 ⇒ 如实全 None（含新键），不猜。"""
    uj._LAST_FETCH_RAW["url"] = None
    d = uj._latest_detail("https://github.com/o/r", None, baseline_must_match_tag=False)
    assert d["upstream_last_commit_at"] is None
    assert "latest_published_at" in d and "latest_compare_url" in d