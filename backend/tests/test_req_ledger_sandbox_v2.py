"""v2 沙盒离线契约测试：异构剧本 / 标签 / 噪声过滤 / 复核闭环 / 隔离。

全部离线、不联网、不读密钥、不碰生产 DB/API。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "req_ledger_sandbox_v2.py"
spec = importlib.util.spec_from_file_location("v2", SCRIPT)
v2 = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = v2
spec.loader.exec_module(v2)


@pytest.fixture()
def projects():
    return v2.build_all_projects()


@pytest.fixture()
def run_root(tmp_path, monkeypatch):
    monkeypatch.setattr(v2, "TASK_TEMP_ROOT", tmp_path.parent)
    fx = tmp_path / "fixtures"
    v2.write_fixtures(fx)
    return tmp_path, fx


# ---- 数据面 ----
def test_three_heterogeneous_projects_150_records_each(projects):
    assert len(projects) == 3
    assert {g["project"] for _, g in projects} == set(v2.PROJECTS)
    all_kinds = []
    for rows, gold in projects:
        needs = [r for r in rows if not r.is_noise]
        noise = [r for r in rows if r.is_noise]
        assert len(rows) == 150 and len(needs) == 120 and len(noise) == 30
        assert len({r.id for r in rows}) == 150
        v2.validate_gold(rows, gold)
        all_kinds.append(tuple(gold["kinds"]))
    # 三套剧本真正异构：类型集合不同
    assert all_kinds[0] != all_kinds[1] != all_kinds[2]
    # 口语化：存在短句/口语碎片
    texts = [r.text for rows, _ in projects for r in rows]
    assert any(len(t) < 15 for t in texts)
    assert any("…" in t or "吧" in t or "别" in t for t in texts)


def test_gold_covers_every_need_once_and_zero_noise_leak(projects):
    for rows, gold in projects:
        need_ids = {r.id for r in rows if not r.is_noise}
        assigned = [s for g in gold["groups"] for s in g["source_ids"]]
        assert len(assigned) == len(need_ids) == 120
        assert set(assigned) == need_ids and len(set(assigned)) == len(assigned)
        assert not (set(assigned) & set(gold["noise_ids"]))
        assert set(gold["noise_ids"]) == {r.id for r in rows if r.is_noise}


def test_gold_never_enters_model_prompt(projects):
    rows, gold = projects[0]
    scores = v2.build_scores(rows)
    payload = v2._token_payload(gold["project"], rows, None)
    blob = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("must_include", "review_required_ids", "source_states", "gold", "group_id"):
        assert forbidden not in blob


# ---- 标签机制 ----
def test_needs_review_groups_carry_reason_and_are_never_current(projects):
    for rows, gold in projects:
        for g in gold["groups"]:
            if g["confidence"] == "needs-review":
                assert g["review_reason"] in v2.REVIEW_REASONS
                assert g["state"] != "current"


def test_review_recall_100pct_across_projects(run_root):
    root, fx = run_root
    rep = asyncio.run(v2.run_experiment(root, fx, mode="fake"))
    for p, s in rep["projects"].items():
        assert s["review_recall"] == 1.0, (p, s["failures"][:3])
        assert s["review_precision"] >= 0.70
        assert s["review_current_isolation_ok"]


def test_checkpoint_validator_rejects_noise_leak(projects):
    rows, gold = projects[0]
    scores = v2.build_scores(rows)
    need = [r for r in rows if not r.is_noise][:5]
    noise = [r for r in rows if r.is_noise][0]
    fake_group = {"project": gold["project"], "kind": need[0].kind, "scope": need[0].scope,
                  "source_ids": [noise.id, need[0].id], "state": "current", "confidence": "certain",
                  "review_reason": None, "claim_text": "x",
                  "citations": [{"source_id": noise.id, "quote": noise.text},
                                {"source_id": need[0].id, "quote": need[0].text}],
                  "conflict_source_ids": [], "supersedes_source_ids": [], "basis_source_id": need[0].id}
    with pytest.raises(v2.InconclusiveError, match="noise"):
        v2.validate_claims(gold["project"], need + [noise], [fake_group],
                           {r.id for r in need} | {noise.id}, scores)


def test_checkpoint_validator_rejects_review_as_current(projects):
    rows, gold = projects[0]
    scores = v2.build_scores(rows)
    r = [x for x in rows if not x.is_noise][0]
    g = {"project": gold["project"], "kind": r.kind, "scope": r.scope, "source_ids": [r.id],
         "state": "current", "confidence": "needs-review", "review_reason": "vague-reference",
         "claim_text": r.text, "citations": [{"source_id": r.id, "quote": r.text}],
         "conflict_source_ids": [], "supersedes_source_ids": [], "basis_source_id": r.id}
    # validator 层允许（隔离由评测器/下游 payload 强制）；评测器必须报错
    ev = v2.evaluate_claims([r], [g], {"groups": [], "review_required_ids": [], "noise_ids": [],
                                      "source_states": {}}, scores)
    assert not ev["review_current_isolation_ok"]


# ---- 负向变异（判据必须能失败） ----
def test_evaluator_catches_missing_claim_text_fact(projects):
    rows, gold = projects[0]
    scores = v2.build_scores(rows)
    g = json.loads(json.dumps(gold["groups"][0], ensure_ascii=False))
    g["claim_text"] = "完全不相干的重写"
    g["citations"] = [{"source_id": s, "quote": next(r.text for r in rows if r.id == s)} for s in g["source_ids"]]
    ev = v2.evaluate_claims(rows, [g], gold, scores)
    assert "must-include" in " ".join(ev["failures"]) or any("must-include" in f for f in ev["failures"])


def test_evaluator_catches_noise_leak_in_claims(projects):
    rows, gold = projects[0]
    scores = v2.build_scores(rows)
    noise = [r for r in rows if r.is_noise][0]
    leaky = dict(gold["groups"][0])
    leaky["source_ids"] = list(leaky["source_ids"]) + [noise.id]
    leaky["citations"] = [{"source_id": s, "quote": next(r.text for r in rows if r.id == s)}
                          for s in leaky["source_ids"]]
    ev = v2.evaluate_claims(rows, [leaky], gold, scores)
    assert ev["noise_leaks"] > 0


# ---- 端到端 ----
def test_fake_e2e_three_projects_full_pipeline_passes_contracts(run_root):
    root, fx = run_root
    fake = v2.FakeClient()
    rep = asyncio.run(v2.run_experiment(root, fx, mode="fake", client=fake))
    assert rep["status"] == "INCONCLUSIVE"          # fake 永不宣称 live 通过
    assert rep["mode"] == "fake"
    assert rep["criteria"]["all_projects_gold_ge_95"]
    assert rep["criteria"]["hard_constraints_ok"]
    assert rep["criteria"]["noise_leaks"] == 0
    assert rep["criteria"]["cross_scope_false_merges"] == 0
    for p, s in rep["projects"].items():
        assert s["gold_accuracy"] == 1.0
        assert s["source_coverage"] == 1.0
        assert len(s["checkpoints"]) == 6
    assert len(rep["review_loop"]["decisions"]) > 0
    assert rep["review_loop"]["append_only"]
    assert (root / "output" / "report.json").is_file()
    # 6 批 × 3 项目 + 3 embedding + 6 probe + 复核（每项目 1）= 27 次 fusion 类调用内
    assert len(fake.calls) >= 21


def test_live_config_rejects_remote_without_exposing_key(tmp_path):
    cfg = tmp_path / ".env"
    cfg.write_text("AGNES_BASE_URL=https://remote.example/v1\nAGNES_API_KEY=sentinel-secret\n", encoding="utf-8")
    with pytest.raises(ValueError):
        v2._load_config(cfg)


def test_usage_parsing_is_strict():
    with pytest.raises(v2.InconclusiveError):
        v2._response_usage({"usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 99}})
    with pytest.raises(v2.InconclusiveError):
        v2._response_usage({"usage": {"prompt_tokens": 10}})
    assert v2._response_usage({"usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}})["total_tokens"] == 12
    assert v2._response_usage({"usage": {"prompt_tokens": 4, "total_tokens": 4}},
                              allow_missing_completion=True)["completion_tokens"] == 0


def test_retry_after_numeric_and_http_date():
    from datetime import datetime, timezone
    now = datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)
    assert v2._retry_after_seconds("25", now) == 25
    assert v2._retry_after_seconds("Thu, 12 Nov 2026 10:00:35 GMT", now) == 35


def test_preflight_rejects_over_budget_without_creating_client(run_root, tmp_path):
    root, fx = run_root
    with pytest.raises(ValueError, match="exceeds send cap"):
        v2.preflight(root, fx, max_sends=20)
