"""ask_json 的 `_empty_reason` 哨兵**只该作用于声明了契约的调用方**（2026-09-26 修）。

背景（独立复核 arch-auditor 发现 + Lead 独立读码确认）：
  修前 `llm.ask_json` **无条件**检查 `spec_markdown`，任何缺该字段的合法 JSON 都会被贴上
  `_empty_reason=no_spec_markdown_field`。而 `spec_markdown` 是 **spec 生成链路**的字段，
  **不是 `ask_json` 的通用契约** —— `engine/combiner.py` 的融合结果契约是
  `{content, score_breakdown, ...}`（`ComboGenerationResult`），没有这个字段。

  后果（生产吻合）：combiner 的哨兵闸把**已经成功的融合结果**判成"LLM 未配置"而丢弃 ——
  combos 表 2026-09-10 之后再无新增；容器日志 74 行 `Auto-combo rejected ...
  (no_spec_markdown_field)`。

本文件钉住修后的语义：
  ① 默认（不声明）= **不做** spec_markdown 检查 ⇒ 缺该字段的合法 JSON **不**被打哨兵；
  ② 显式 `expect_spec_markdown=True` ⇒ **行为与修前逐字一致**（spec 链路不受影响）；
  ③ 真"无 client"哨兵（`no_client`）**两种模式都保留**（combiner 的可读报错仍要它）。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))


def _stub_llm(payload_json: str):
    """造一个 LLMClient，它的 chat.completions.create 固定返回 payload_json（不联网）。"""
    from app.ai.llm import LLMClient

    llm = LLMClient.__new__(LLMClient)
    llm.chat_model = "stub-model"
    choice = MagicMock()
    choice.message.content = payload_json
    choice.finish_reason = "stop"
    resp = MagicMock()
    resp.choices = [choice]
    resp.usage = MagicMock(prompt_tokens=1, completion_tokens=1)
    create = MagicMock()

    async def _create(**kwargs):
        return resp

    create.side_effect = _create
    llm.chat_client = MagicMock()
    llm.chat_client.chat.completions.create = create
    return llm


COMBINER_SHAPED = '{"content":"融合内容","content_en":"fused","value_score":0.72,' \
                  '"score_breakdown":{"novelty":0.2,"synergy":0.3,"usefulness":0.1,"feasibility":0.12},"tags":["a"]}'


def test_default_does_not_tag_missing_spec_markdown():
    """① 默认模式：融合形状的合法 JSON **不得**被打哨兵（这是本次修的 bug）。"""
    llm = _stub_llm(COMBINER_SHAPED)
    out = asyncio.run(llm.ask_json(system="s", user="u"))
    assert "_empty_reason" not in out, f"默认模式不该打哨兵，实得 {out.get(chr(95)+chr(101)+chr(109)+chr(112)+chr(116)+chr(121)+chr(95)+chr(114)+chr(101)+chr(97)+chr(115)+chr(111)+chr(110))!r}"
    assert out.get("content") == "融合内容"
    assert out.get("score_breakdown"), out


def test_opt_in_keeps_pre_fix_behavior():
    """② 显式声明：行为与修前逐字一致（spec 链路依赖它）。"""
    llm = _stub_llm(COMBINER_SHAPED)
    out = asyncio.run(llm.ask_json(system="s", user="u", expect_spec_markdown=True))
    assert out.get("_empty_reason") == "no_spec_markdown_field", out
    assert out.get("_finish_reason") == "stop"
    assert "_raw_snippet" in out


def test_opt_in_passes_when_spec_markdown_present():
    """②b 声明了契约且字段存在 ⇒ 不打哨兵（真成功不能被误判）。"""
    llm = _stub_llm('{"spec_markdown":"# 标题\\n正文"}')
    out = asyncio.run(llm.ask_json(system="s", user="u", expect_spec_markdown=True))
    assert "_empty_reason" not in out, out
    assert out["spec_markdown"].startswith("# 标题")


def test_no_client_sentinel_survives_in_both_modes():
    """③ 真"无 client"哨兵两种模式都要保留（combiner 的可读报错依赖它）。"""
    from app.ai.llm import LLMClient

    for expect in (False, True):
        llm = LLMClient.__new__(LLMClient)
        llm.chat_client = None
        llm.chat_model = "stub-model"
        out = asyncio.run(llm.ask_json(system="s", user="u", expect_spec_markdown=expect))
        assert out.get("_empty_reason") == "no_client", (expect, out)


def test_error_object_still_reported_under_opt_in():
    """②c 上游返回 error 对象时仍走 error_object（spec 链路的瞬时故障重试靠它）。"""
    llm = _stub_llm('{"error":{"message":"rate limited","type":"rate_limit"}}')
    out = asyncio.run(llm.ask_json(system="s", user="u", expect_spec_markdown=True))
    assert out.get("_empty_reason") == "error_object", out
    assert "rate limited" in out.get("_provider_error", "")
