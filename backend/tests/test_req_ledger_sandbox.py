"""Sandbox contract, isolation and complete offline workflow tests."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "req_ledger_sandbox.py"
spec = importlib.util.spec_from_file_location("req_ledger_sandbox", SCRIPT)
sandbox = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = sandbox
assert spec.loader is not None
spec.loader.exec_module(sandbox)


@pytest.fixture()
def dataset(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "TASK_TEMP_ROOT", tmp_path.parent)
    fixture_root = tmp_path / "fixtures"
    generated = sandbox.write_fixtures(fixture_root)
    manifest = sandbox.load_fixture_manifest(fixture_root)
    return fixture_root, generated, manifest


def test_fixture_manifest_has_three_projects_fifty_events_each_and_full_gold(dataset):
    _, generated, manifest = dataset
    assert len(generated) == 6
    assert {rows[0].project for rows, _ in manifest} == set(sandbox.PROJECTS)
    assert len({row.id for rows, _ in manifest for row in rows}) == 150
    for rows, gold in manifest:
        assert len(rows) == 50
        assert len(gold["groups"]) == 40
        assert len(gold["source_states"]) == 50
        assert {kind: sum(row.kind == kind for row in rows) for kind in sandbox.KINDS} == {kind: 10 for kind in sandbox.KINDS}
        sandbox.validate_gold(rows, gold)


def test_fixture_write_refuses_to_overwrite(dataset):
    fixture_root, _, _ = dataset
    with pytest.raises(FileExistsError):
        sandbox.write_fixtures(fixture_root)


def test_prompt_export_has_no_gold_oracle_and_keeps_scope_fences(dataset):
    _, _, manifest = dataset
    rows, gold = manifest[0]
    scores = sandbox.build_scores(rows)
    payload = sandbox.export_prompt_records(rows, scores, {}, checkpoint="test")
    blob = json.dumps(payload, ensure_ascii=False).casefold()
    assert len(payload["records"]) == 50
    assert all(set(item) == {"id", "project", "kind", "occurred_at", "source", "scope", "text", "score"}
               for item in payload["records"])
    for oracle_field in ("source_states", "basis_source_id", "must_include", "must_not_include",
                         "conflict_source_ids", "supersedes_source_ids", "oracle", "expected"):
        assert oracle_field not in blob
    assert "gold" not in blob
    assert gold["project"] == rows[0].project  # The evaluator owns the sidecar independently.


def test_weighted_recency_is_largest_and_explicit_correction_beats_old_high_score(dataset):
    _, _, manifest = dataset
    rows = next(rows for rows, _ in manifest if rows[0].project == "demo-writing")
    rows = sorted(rows, key=lambda row: (row.kind, int(row.id.rsplit(":", 1)[1])))
    assert sandbox.FUSION_WEIGHTS["recency"] == 0.35
    assert sandbox.FUSION_WEIGHTS["recency"] == max(sandbox.FUSION_WEIGHTS.values())
    source = {row.id: row for row in rows}
    old = source[f"{rows[0].project}:format:001"]
    correction = source[f"{rows[0].project}:format:003"]
    scores = sandbox.build_scores(rows)
    assert scores[old.id].total > scores[correction.id].total
    claims = sandbox._fake_fuse(sandbox.export_prompt_records(rows, scores, {})["records"])
    old_claim = next(group for group in claims if old.id in group["source_ids"])
    correction_claim = next(group for group in claims if correction.id in group["source_ids"])
    assert old_claim["state"] == "superseded"
    assert correction_claim["state"] == "current"
    assert correction_claim["supersedes_source_ids"] == [old.id, f"{rows[0].project}:format:002"]


def test_date_only_newer_compatible_clauses_are_both_preserved(dataset):
    _, _, manifest = dataset
    rows, gold = manifest[0]
    scores = sandbox.build_scores(rows)
    claims = sandbox._fake_fuse(sandbox.export_prompt_records(rows, scores, {})["records"])
    group = next(g for g in claims if g["scope"] == "format:compatible")
    expected = next(g for g in gold["groups"] if g["scope"] == "format:compatible")
    assert group["source_ids"] == expected["source_ids"]
    assert group["state"] == "current"
    assert "来源名称" in group["claim_text"] and "可读形式" in group["claim_text"]
    assert not group["supersedes_source_ids"]


def test_two_ambiguous_sides_are_linked_and_remain_unresolved(dataset):
    _, _, manifest = dataset
    rows, gold = manifest[0]
    scores = sandbox.build_scores(rows)
    claims = sandbox._fake_fuse(sandbox.export_prompt_records(rows, scores, {})["records"])
    left = next(g for g in claims if g["scope"] == "format:unresolved" and "方案甲" in g["claim_text"])
    right = next(g for g in claims if g["scope"] == "format:unresolved" and "方案乙" in g["claim_text"])
    assert left["state"] == right["state"] == "unresolved"
    assert left["conflict_source_ids"] == right["source_ids"]
    assert right["conflict_source_ids"] == left["source_ids"]
    assert sandbox.evaluate_claims(rows, claims, gold, scores)["cross_scope_false_merges"] == 0


def test_gold_rejects_cross_scope_conflict_and_supersession_edges(dataset):
    _, _, manifest = dataset
    rows, gold = manifest[0]
    corrupted = json.loads(json.dumps(gold, ensure_ascii=False))
    lookup = {group["group_id"]: group for group in corrupted["groups"]}
    lookup["format-format-unresolved-a"]["conflict_source_ids"] = ["demo-writing:tone:004"]
    with pytest.raises(ValueError, match="relation crosses"):
        sandbox.validate_gold(rows, corrupted)

    corrupted = json.loads(json.dumps(gold, ensure_ascii=False))
    lookup = {group["group_id"]: group for group in corrupted["groups"]}
    lookup["format-format-correction"]["supersedes_source_ids"] = ["demo-writing:tone:001"]
    with pytest.raises(ValueError, match="relation crosses"):
        sandbox.validate_gold(rows, corrupted)


def test_checkpoint_validation_rejects_missing_duplicate_cross_scope_and_bad_relations(dataset):
    _, _, manifest = dataset
    rows = next(rows for rows, _ in manifest if rows[0].project == "demo-writing")
    scores = sandbox.build_scores(rows)
    groups = sandbox._fake_fuse(sandbox.export_prompt_records(rows, scores, {})["records"])
    expected = {row.id for row in rows}
    sandbox.validate_checkpoint_groups("demo-writing", rows, groups, expected, scores)

    with pytest.raises(sandbox.InconclusiveError, match="partition"):
        sandbox.validate_checkpoint_groups("demo-writing", rows, groups[:-1], expected, scores)

    duplicate = groups + [groups[0]]
    with pytest.raises(sandbox.InconclusiveError, match="partition"):
        sandbox.validate_checkpoint_groups("demo-writing", rows, duplicate, expected, scores)

    cross_scope = json.loads(json.dumps(groups, ensure_ascii=False))
    cross_scope[0]["conflict_source_ids"] = ["demo-writing:format:004"]
    with pytest.raises(sandbox.InconclusiveError, match="relation crosses"):
        sandbox.validate_checkpoint_groups("demo-writing", rows, cross_scope, expected, scores)


def test_precision_recall_penalizes_duplicate_claim_groups(dataset):
    _, _, manifest = dataset
    rows, gold = manifest[0]
    scores = sandbox.build_scores(rows)
    claims = sandbox._fake_fuse(sandbox.export_prompt_records(rows, scores, {})["records"])
    duplicate = claims + [claims[0]]
    result = sandbox.evaluate_claims(rows, duplicate, gold, scores)
    assert not result["passed"]
    assert result["group_precision"] < 1.0
    assert result["group_recall"] == 1.0


def test_live_usage_rejects_missing_fractional_or_inconsistent_counters():
    with pytest.raises(sandbox.InconclusiveError, match="complete"):
        sandbox._response_usage({"usage": {"prompt_tokens": 100, "total_tokens": 100}})
    with pytest.raises(sandbox.InconclusiveError, match="integer"):
        sandbox._response_usage({"usage": {"prompt_tokens": 10.5, "completion_tokens": 2, "total_tokens": 12.5}})
    with pytest.raises(sandbox.InconclusiveError, match="inconsistent"):
        sandbox._response_usage({"usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 99}})


def test_checkpoint_candidates_exclude_unseen_future_sources(dataset):
    _, _, manifest = dataset
    rows, _ = manifest[0]
    scores = sandbox.build_scores(rows)
    first = rows[:25]
    vectors = {row.id: sandbox._fake_vector(row.text) for row in rows}
    archive = {row.id: row for row in first}
    candidates = sandbox.compute_similarity_candidates([first[0]], archive, vectors, scores)
    all_sources = {row.id for row in rows}
    assert all(option["source_id"] in {row.id for row in first} for option in candidates[first[0].id])
    assert set(archive) < all_sources


def test_call_plan_is_exactly_21_sends_and_four_event_checkpoints_each():
    plan = sandbox.build_call_plan(sandbox.PROJECTS)
    assert len(plan) == sandbox.PLANNED_SENDS == 21
    assert sum(item["operation"] == "embedding" for item in plan) == 3
    assert sum(item["operation"] == "fusion" for item in plan) == 12
    assert sum(item["operation"] == "probe" for item in plan) == 6
    for project in sandbox.PROJECTS:
        project_calls = [item for item in plan if item["project"] == project]
        assert len(project_calls) == 7
        assert len([item for item in project_calls if item["operation"] == "fusion"]) == 4
        assert {item["checkpoint"] for item in project_calls if item["operation"] == "fusion"} == {
            "explicit-revision", "ambiguous-conflict", "same-type-threshold", "mandatory-eof-flush"}


def test_retry_after_accepts_numeric_and_http_date():
    now = datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)
    assert sandbox.retry_after_seconds("25", now=now) == 25
    assert sandbox.retry_after_seconds("Thu, 12 Nov 2026 10:00:35 GMT", now=now) == 35
    assert sandbox.retry_after_seconds("Thu, 12 Nov 2026 09:59:35 GMT", now=now) == 0
    assert sandbox.retry_after_seconds("not-a-delay", now=now) == 0


def test_rate_gate_uses_response_deadline_and_global_retry_slots():
    clock = [100.0]
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)
        clock[0] += delay

    budget = sandbox.SendBudget(max_sends=5, retry_slots=1)
    gate = sandbox.RateGate(interval=10, budget=budget, clock=lambda: clock[0], sleep=fake_sleep)
    asyncio.run(gate.wait_turn())
    clock[0] += 2  # response was received two seconds after start
    assert gate.defer_after_429("30", response_time=clock[0]) == 30
    asyncio.run(gate.wait_turn(retry=True))
    assert sleeps == [30]
    assert gate.last_start == 132
    with pytest.raises(sandbox.InconclusiveError, match="retry slots"):
        asyncio.run(gate.wait_turn(retry=True))


def test_http_client_refuses_non_loopback_or_wrong_port_without_sending():
    for url in ("https://localhost:3003/v1", "http://192.0.2.1:3003/v1", "http://127.0.0.1:8010/v1"):
        with pytest.raises(ValueError, match="loopback"):
            sandbox.AgnesLocalClient(url, "do-not-print-this-key")


def test_sandbox_database_is_immutable_and_paths_cannot_escape(dataset, tmp_path):
    _, _, manifest = dataset
    temp_root = tmp_path / "sandbox"
    temp_root.mkdir()
    db_path = temp_root / "sandbox.sqlite3"
    initial_hash = sandbox.create_sandbox_db(db_path, manifest)
    sandbox.append_snapshot(db_path, "demo-writing", "fixture-check", [{"claim_text": "test"}])
    check = sandbox.verify_sandbox_db(db_path, initial_hash)
    assert check["row_count"] == 150
    assert check["raw_hash_unchanged"]
    assert check["raw_update_blocked"] and check["raw_delete_blocked"]
    assert check["derived_update_blocked"] and check["derived_delete_blocked"]
    assert check["derived_snapshot_count"] == 1
    with pytest.raises(ValueError, match="escapes"):
        sandbox.ensure_inside(temp_root, Path("X:/Workspace/tridea-data/tridea.db"))


def test_preflight_rejects_over_budget_before_any_client_is_created(dataset, tmp_path):
    fixture_root, _, _ = dataset
    temp_root = tmp_path
    with pytest.raises(ValueError, match="send cap"):
        sandbox.preflight(temp_root, fixture_root, max_sends=23)
    plan, _ = sandbox.preflight(temp_root, fixture_root)
    assert plan.planned_sends == 21
    assert plan.retry_slots == 3


def test_fake_client_runs_all_three_projects_and_writes_inconclusive_live_report(dataset, tmp_path):
    fixture_root, _, _ = dataset
    temp_root = tmp_path
    fake = sandbox.FakeClient()
    report = asyncio.run(sandbox.run_experiment(temp_root, fixture_root, mode="fake", client=fake))
    assert report["status"] == "INCONCLUSIVE"
    assert report["mode"] == "fake"
    assert report["requests"]["actual_http_sends"] == 0
    assert len(fake.calls) == sandbox.PLANNED_SENDS == 21
    assert report["criteria"]["all_projects_gold_100_percent"]
    assert report["criteria"]["source_citation_and_state_coverage"]
    assert report["criteria"]["cross_scope_false_merges"] == 0
    for project in sandbox.PROJECTS:
        result = report["projects"][project]
        assert result["gold_accuracy"] == 1.0
        assert result["source_coverage"] == 1.0
        assert result["cross_scope_false_merges"] == 0
        assert result["threshold_fusions"] == 3
        assert result["eof_flushes"] == 1
        assert len(result["checkpoints"]) == 4
        assert result["usage"]["actual_usage_is_synthetic"]
        assert result["token_saving_fraction"] is None
    assert report["criteria"]["token_saving_passed"] is None
    assert report["limitations"]
    assert len(fake.checkpoints) == 12
    for checkpoint in fake.checkpoints:
        prior_ids = [sid for group in checkpoint["prior_groups"] for sid in group["source_ids"]]
        groups = checkpoint["groups"]
        actual_ids = [sid for group in groups for sid in group["source_ids"]]
        assert len(actual_ids) == len(set(actual_ids))
        assert set(actual_ids) == set(prior_ids) | set(checkpoint["new_ids"])
    assert "fake" in report["status"].casefold() or report["mode"] == "fake"
    assert (temp_root / "output" / "report.json").is_file()


def test_live_config_rejects_remote_and_credential_never_in_report(dataset, tmp_path):
    config = tmp_path / ".env"
    config.write_text("AGNES_BASE_URL=https://remote.example/v1\nAGNES_API_KEY=sentinel-secret\n", encoding="utf-8")
    with pytest.raises(ValueError, match="loopback"):
        sandbox._load_local_config(config)
    assert "sentinel-secret" not in repr(sandbox._build_parser())


def test_local_url_and_audit_facts_never_expose_key(tmp_path):
    key = "test-secret-never-log"
    events = []
    client = sandbox.AgnesLocalClient(
        "http://127.0.0.1:3003/v1", key,
        audit_callback=lambda event: events.append(event))
    client._audit("probe", b"request-body", 200, b"response-body", {"prompt_tokens": 1}, 1)
    assert client.base_url == "http://127.0.0.1:3003/v1/"
    assert key not in repr(events)
    assert events[0]["request"]["sha256"]
    assert "request-body" not in repr(events)
