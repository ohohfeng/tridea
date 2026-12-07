"""技术栈验证 v2.7:多 registry + 别名归一化 + 模糊搜索 + 搜索证据合并"""
import asyncio
import types

import pytest

from app.ai.searcher import (
    _fuzzy_match,
    normalize_registry,
    verify_tech_stack,
)
from app.ai.coder import (
    _build_round_issues,
    _merge_search_evidence,
    _refine_with_search,
    _search_evidence_match,
    _stack_policy,
    _stack_weighted_ratio,
)


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json = json_data
        self.text = text

    def json(self):
        return self._json


class FakeClient:
    """按 (url 前缀, 响应) 顺序路由的假 httpx client"""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        match_url = url
        params = kwargs.get("params")
        if params:
            qs = "&".join(f"{k}={v}" for k, v in params.items())
            match_url = f"{url}?{qs}"
        for prefix, resp in self.routes:
            if match_url.startswith(prefix):
                return resp
        return FakeResponse(404)


def _run(monkeypatch, routes):
    client = FakeClient(routes)
    monkeypatch.setattr("app.ai.searcher.get_search_http_client", lambda: client)
    return client


# ---------- 1. registry 别名归一化 ----------

def test_normalize_registry_aliases():
    assert normalize_registry("crates.io") == "crates"
    assert normalize_registry("cargo") == "crates"
    assert normalize_registry("huggingface") == "hf"
    assert normalize_registry("huggingface.co") == "hf"
    assert normalize_registry("pypi.org") == "pypi"
    assert normalize_registry("NPM") == "npm"
    assert normalize_registry("npmjs") == "npm"
    assert normalize_registry("golang") == "go"
    assert normalize_registry("rubygems") == "rubygems"
    assert normalize_registry("system") == "builtin"
    assert normalize_registry("内置") == "builtin"
    assert normalize_registry("") == ""
    assert normalize_registry("docker") == "docker"


# ---------- 2. 模糊匹配 ----------

def test_fuzzy_match():
    assert _fuzzy_match("libsodium", "libsodium-sys") is True
    assert _fuzzy_match("libsodium-sys", "libsodium") is True
    assert _fuzzy_match("tauri", "tauri") is True
    assert _fuzzy_match("bge-m3", "BAAI/bge-m3") is True
    assert _fuzzy_match("vue", "vue") is True
    assert _fuzzy_match("ab", "abc") is False  # 过短必须全等
    assert _fuzzy_match("foo", "bar") is False


# ---------- 3. verify_tech_stack 多 registry ----------

def test_verify_builtin_without_http(monkeypatch):
    client = _run(monkeypatch, [])
    async def run():
        result = await verify_tech_stack([{"name": "sqlite", "registry": "builtin"}])
        assert result["details"][0]["exists"] is True
        assert result["details"][0]["method"] == "builtin"
        assert result["verified"] == 1
    asyncio.run(run())
    assert client.calls == []  # builtin 不发起网络请求


def test_verify_npm_exact_hit(monkeypatch):
    client = _run(monkeypatch, [
        ("https://registry.npmjs.org/vue", FakeResponse(200)),
    ])
    async def run():
        result = await verify_tech_stack([{"name": "vue", "registry": "npm"}])
        assert result["details"][0]["exists"] is True
        assert result["details"][0]["method"] == "registry"
    asyncio.run(run())


def test_verify_npm_fuzzy_fallback(monkeypatch):
    client = _run(monkeypatch, [
        ("https://registry.npmjs.org/tauri", FakeResponse(404)),
        ("https://registry.npmjs.org/-/v1/search", FakeResponse(200, {
            "objects": [{"package": {"name": "@tauri-apps/api"}}],
        })),
    ])
    async def run():
        result = await verify_tech_stack([{"name": "tauri", "registry": "npm"}])
        assert result["details"][0]["exists"] is True
    asyncio.run(run())


def test_verify_crates_fuzzy_hit(monkeypatch):
    client = _run(monkeypatch, [
        ("https://crates.io/api/v1/crates/libsodium", FakeResponse(404)),
        ("https://crates.io/api/v1/crates?q=libsodium", FakeResponse(200, {
            "crates": [{"name": "libsodium-sys"}],
        })),
    ])
    async def run():
        result = await verify_tech_stack([{"name": "libsodium", "registry": "crates.io"}])
        assert result["details"][0]["exists"] is True
    asyncio.run(run())


def test_verify_pypi_not_found(monkeypatch):
    client = _run(monkeypatch, [
        ("https://pypi.org/pypi/not-a-real-pkg-xyz/json", FakeResponse(404)),
    ])
    async def run():
        result = await verify_tech_stack([{"name": "not-a-real-pkg-xyz", "registry": "pypi"}])
        assert result["details"][0]["exists"] is False
        assert result["verified"] == 0
    asyncio.run(run())


def test_verify_unknown_registry_unresolved(monkeypatch):
    client = _run(monkeypatch, [])
    async def run():
        result = await verify_tech_stack([{"name": "something", "registry": "docker"}])
        assert result["details"][0]["exists"] is None
        assert result["details"][0]["method"] == "unresolved"
    asyncio.run(run())
    assert client.calls == []  # 未知 registry 不盲目探测


def test_verify_ratio_recompute(monkeypatch):
    client = _run(monkeypatch, [
        ("https://registry.npmjs.org/vue", FakeResponse(200)),
        ("https://pypi.org/pypi/badpkgxyz/json", FakeResponse(404)),
    ])
    async def run():
        result = await verify_tech_stack([
            {"name": "vue", "registry": "npm"},
            {"name": "badpkgxyz", "registry": "pypi"},
            {"name": "strange", "registry": "docker"},
        ])
        assert result["total"] == 3
        assert result["verified"] == 1
        assert result["ratio"] == pytest.approx(0.5)  # 3 项中 2 项可验证
    asyncio.run(run())


# ---------- 4. 搜索证据合并 ----------

def test_search_evidence_exact_segment():
    urls = ["https://docs.rs/libsodium-rs", "https://huggingface.co/BAAI/bge-m3"]
    assert _search_evidence_match("bge-m3", urls) == "https://huggingface.co/BAAI/bge-m3"


def test_search_evidence_prefix_match():
    assert _search_evidence_match("libsodium", ["https://docs.rs/libsodium-rs"]) == "https://docs.rs/libsodium-rs"
    assert _search_evidence_match("sqlite", ["https://sqlite.org/index.html"]) == "https://sqlite.org/index.html"


def test_search_evidence_no_false_positive_short_names():
    # "image" 是 Rust crate,不能因为普通网页出现 images 段就判定存在
    assert _search_evidence_match("image", ["https://blog.example.com/images/logo.png"]) == ""
    assert _search_evidence_match("image", ["https://docs.rs/image"]) == "https://docs.rs/image"


def test_merge_search_evidence_only_rescues_none():
    stack = {
        "total": 3, "verified": 1, "ratio": 0.5,
        "details": [
            {"name": "vue", "exists": True},
            {"name": "bge-m3", "exists": None},
            {"name": "badpkg", "exists": False},
        ],
    }
    _merge_search_evidence(stack, ["https://huggingface.co/BAAI/bge-m3"])
    assert stack["details"][0]["exists"] is True
    assert stack["details"][1]["exists"] is True
    assert stack["details"][1]["evidence"] == "https://huggingface.co/BAAI/bge-m3"
    assert stack["details"][2]["exists"] is False  # 已确认为不存在,不覆盖
    assert stack["verified"] == 2
    assert stack["ratio"] == pytest.approx(2 / 3)


# ---------- 5. 角色严格度评分 ----------

def test_stack_policy_mapping():
    assert _stack_policy("architect")["credit"] < _stack_policy("creative")["credit"]
    assert _stack_policy("architect")["report_unverified"] is True
    assert _stack_policy("creative")["report_unverified"] is False
    assert _stack_policy("unknown-role") == _stack_policy("architect")  # 未知角色回退最严


def test_stack_weighted_ratio_roles():
    stack = {
        "details": [
            {"name": "vue", "exists": True},
            {"name": "missing", "exists": False},
            {"name": "strange", "exists": None, "method": "unresolved"},
        ],
    }
    # architect: (1 + 0 + 0.2) / 3
    assert _stack_weighted_ratio(stack, "architect") == pytest.approx(1.2 / 3)
    # creative: (1 + 0 + 0.85) / 3
    assert _stack_weighted_ratio(stack, "creative") == pytest.approx(1.85 / 3)


def test_stack_weighted_ratio_network_failure_neutral():
    stack = {
        "details": [
            {"name": "vue", "exists": True},
            {"name": "bge-m3", "exists": None, "method": "registry"},  # 网络探测失败
        ],
    }
    # 网络失败中性 0.5,不按未验证折算
    assert _stack_weighted_ratio(stack, "architect") == pytest.approx(0.75)


def test_stack_weighted_ratio_no_details_by_role():
    assert _stack_weighted_ratio({"details": []}, "architect") == 0.0  # 实用类空栈=未完成验证
    assert _stack_weighted_ratio({"details": []}, "creative") == 1.0  # 创作类纯概念不惩罚
    assert _stack_weighted_ratio({}, "architect") == 0.0


def test_build_round_issues_by_role():
    stack = {
        "details": [
            {"name": "badpkg", "exists": False},
            {"name": "strange", "exists": None, "method": "unresolved"},
            {"name": "bge-m3", "exists": None, "method": "registry"},
        ],
    }
    current = {"search_queries": [{"purpose": "x"}]}
    issues_strict = _build_round_issues(stack, current, [], "architect")
    assert "包 badpkg 不存在" in issues_strict
    assert any("strange 未验证" in i for i in issues_strict)
    assert not any("bge-m3" in i for i in issues_strict)  # 网络失败不入 issues
    assert "搜索无结果" in issues_strict

    issues_loose = _build_round_issues(stack, current, [], "creative")
    assert "包 badpkg 不存在" in issues_loose
    assert not any("未验证" in i for i in issues_loose)  # 创作类不要求处理未验证


def test_refine_prompt_includes_known_issues():
    from unittest.mock import AsyncMock

    async def run():
        llm = types.SimpleNamespace()
        captured = {}

        # 2026-09-26: ask_json 新增 expect_spec_markdown 形参（哨兵改为调用方声明）。
        # 桩必须跟真实签名一致，否则 TypeError —— 这条红正是它抓出来的。
        async def fake_ask_json(system, user, model, temperature=0.5, max_tokens=12000,
                                expect_spec_markdown=False):
            captured["user"] = user
            return {
                "spec_markdown": "# 修订版",
                "tech_stack": [{"name": "fastapi", "registry": "pypi"}],
                "search_queries": [],
                "feasibility_score": 0.8,
            }

        llm.ask_json = fake_ask_json
        result = await _refine_with_search(
            llm, "m", "", "u",
            prev_result={"spec_markdown": "# 原版"},
            search_evidence="(无)",
            role="architect",
            issues=["包 badpkg 不存在", "技术项 strange 未验证"],
        )
        assert result["spec_markdown"] == "# 修订版"
        assert "Known verification issues" in captured["user"]
        assert "包 badpkg 不存在" in captured["user"]
        assert "strange 未验证" in captured["user"]

    asyncio.run(run())
