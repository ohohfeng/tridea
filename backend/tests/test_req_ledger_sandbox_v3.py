"""v3 沙盒离线契约测试：外置复核必经、append-only 裁决、收敛三项、影子视图。

全部离线、不联网、不读密钥、不碰生产 DB/API。
每条负向变异都必须真的失败 —— 不会失败的检查等于没有检查。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

SCRIPT = SCRIPTS / "req_ledger_sandbox_v3.py"
spec = importlib.util.spec_from_file_location("v3", SCRIPT)
v3 = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = v3
spec.loader.exec_module(v3)
v2 = v3.v2


@pytest.fixture()
def run_root(tmp_path, monkeypatch):
    monkeypatch.setattr(v2, "TASK_TEMP_ROOT", tmp_path.parent)
    fixtures = tmp_path / "fixtures"
    v2.write_fixtures(fixtures)
    return tmp_path, fixtures


@pytest.fixture()
def fake_report(run_root):
    root, fixtures = run_root
    report = asyncio.run(v3.run_experiment(root, fixtures, mode="fake"))
    return root, report


def _group(source_ids, *, scope="s", kind="format"):
    return {"scope": scope, "kind": kind, "source_ids": list(source_ids)}


def _decision(group, action="keep-flag", **extra):
    out = {"action": action, "group_id": v3.group_id_of(group), "note": "n"}
    out.update(extra)
    return out


# ---------- 1. 复核必经性 ----------
def test_review_stage_runs_every_checkpoint(fake_report):
    _, report = fake_report
    assert report["criteria"]["mandatory_review_ok"] is True
    for project, summary in report["projects"].items():
        assert summary["review_stages_executed"] == v3.CHECKPOINTS_PER_PROJECT, project
        assert [t["checkpoint"] for t in summary["review_executions"]] == [1, 2, 3, 4, 5, 6]
        # 每个 checkpoint 都留痕（含零标记的空执行）
        assert all("skipped_reason" in t for t in summary["review_executions"])


def test_mandatory_review_gate_can_fail():
    """负向变异 1：少跑一次复核必须被判失败。"""
    ok = {"p": {"review_stages_executed": v3.CHECKPOINTS_PER_PROJECT}}
    skipped = {"p": {"review_stages_executed": v3.CHECKPOINTS_PER_PROJECT - 1}}
    assert v3.mandatory_review_ok(ok) is True
    assert v3.mandatory_review_ok(skipped) is False
    assert v3.mandatory_review_ok({}) is True  # 空集合是真空，不是通过证据


def test_runner_fails_when_review_answers_nothing(run_root):
    """负向变异 1b：复核不发决策（等于跳过）⇒ 整轮必须 INCONCLUSIVE。"""
    class SilentReview(v3.FakeClientV3):
        async def complete_json(self, operation, payload, *, is_retry=False):
            if operation == "review":
                return {"decisions": []}, {"prompt_tokens": 1, "completion_tokens": 1,
                                           "total_tokens": 2}
            return await super().complete_json(operation, payload, is_retry=is_retry)

    root, fixtures = run_root
    report = asyncio.run(v3.run_experiment(root, fixtures, mode="fake", client=SilentReview()))
    assert report["status"] == "INCONCLUSIVE"
    assert "ReviewContractError" in report["reason"]


# ---------- 2. append-only 裁决 ----------
def test_resolve_decisions_all_append_records(fake_report):
    _, report = fake_report
    assert report["criteria"]["append_only_ok"] is True
    for project, summary in report["projects"].items():
        assert summary["resolve_append_rate"] == 1.0, project
        if summary["resolve_decisions"]:
            assert summary["resolve_appends"] == summary["resolve_decisions"]
    assert report["sandbox"]["appended_row_count"] > 0
    assert report["sandbox"]["original_hash_unchanged"] is True
    assert report["sandbox"]["update_delete_blocked"] is True


def test_validate_decisions_rejects_resolve_without_new_record():
    """负向变异 2：直接翻状态而不落追加条目必须被拒。"""
    group = _group(["a"])
    with pytest.raises(v3.ReviewContractError, match="new_record"):
        v3.validate_decisions("p", [group], [_decision(group, "resolve-choose",
                                                       chosen_source_id="a")])


def test_validate_decisions_rejects_missing_group():
    """负向变异 2b：漏组（只答一半）必须被拒。"""
    groups = [_group(["a"]), _group(["b"])]
    with pytest.raises(v3.ReviewContractError, match="omitted"):
        v3.validate_decisions("p", groups, [_decision(groups[0])])


def test_validate_decisions_rejects_illegal_actions():
    group = _group(["a"])
    with pytest.raises(v3.ReviewContractError, match="action invalid"):
        v3.validate_decisions("p", [group], [_decision(group, "set-current")])


def test_validate_decisions_accepts_legal_keep_flag():
    group = _group(["a"])
    out = v3.validate_decisions("p", [group], [_decision(group)])
    assert out[0]["action"] == "keep-flag"


def test_validate_decisions_normalizes_illegal_source_but_keeps_audit():
    """模型写非法 source 时归一为合法值并留原值，不丢弃整条裁决（丢弃等同漏裁决）。"""
    group = _group(["a"])
    decision = _decision(group, "resolve-merge",
                         new_record={"text": "合并后的重述内容足够长", "source": "external-ai",
                                     "scope": "s", "kind": "format"})
    out = v3.validate_decisions("p", [group], [decision])
    assert out[0]["new_record"]["source"] == "user-confirmed-brief"
    assert out[0]["new_record"]["source_normalized_from"] == "external-ai"


def test_validate_decisions_downgrades_unresolvable_choose_to_keep_flag():
    """chosen_source_id 不在组内 = 无法定位裁决目标 ⇒ 降级 keep-flag（不许猜），原值留审计。"""
    group = _group(["a"])
    out = v3.validate_decisions("p", [group], [_decision(group, "resolve-choose",
                                                         chosen_source_id="zzz",
                                                         new_record={"text": "x" * 20,
                                                                     "source": "user-original",
                                                                     "scope": "s", "kind": "format"})])
    assert out[0]["action"] == "keep-flag"
    assert out[0]["action_downgraded_from"] == "resolve-choose"
    assert out[0]["chosen_source_id_invalid"] == "zzz"


# ---------- 3. 收敛三项（各自能独立失败） ----------
def test_convergence_catches_reflag_resolved():
    """负向变异 5：已 resolve 的来源又被标记 ⇒ 不收敛。"""
    claims = [{"source_ids": ["a"], "state": "unresolved", "confidence": "needs-review"}]
    conv = v3.convergence_report(claims, {"a"}, set(), {"a"})
    assert conv["no_reflag_resolved"] is False
    assert conv["convergence_ok"] is False


def test_convergence_catches_keep_flag_promoted():
    """负向变异 3：keep-flag 的来源被静默转正 ⇒ 不收敛。"""
    claims = [{"source_ids": ["a"], "state": "current", "confidence": "certain"}]
    conv = v3.convergence_report(claims, set(), {"a"}, set())
    assert conv["keep_flag_not_promoted"] is False
    assert conv["convergence_ok"] is False


def test_convergence_catches_new_flags():
    """re-fusion 新打标（含给裁决条目自己打标）⇒ 不收敛。"""
    claims = [{"source_ids": ["rev-1"], "state": "unresolved", "confidence": "needs-review"}]
    conv = v3.convergence_report(claims, set(), set(), set())
    assert conv["refusion_new_flags"] == 1
    assert conv["convergence_ok"] is False


def test_convergence_passes_when_clean():
    claims = [{"source_ids": ["a"], "state": "current", "confidence": "certain"}]
    conv = v3.convergence_report(claims, set(), set(), set())
    assert conv["convergence_ok"] is True


# ---------- 4. 影子视图：内置产出与复核结果必须分开评测 ----------
def test_builtin_shadow_restores_pre_adjudication_state():
    claims = [{"source_ids": ["a", "b"], "state": "superseded", "confidence": "certain",
               "review_reason": None}]
    states = {frozenset(["a", "b"]): {"state": "unresolved", "confidence": "needs-review",
                                     "review_reason": "conflict-detected"}}
    shadow = v3.builtin_shadow_view(claims, states)
    assert shadow[0]["state"] == "unresolved"
    assert shadow[0]["confidence"] == "needs-review"
    assert shadow[0]["review_reason"] == "conflict-detected"


def test_shadow_view_keeps_review_recall_at_100(fake_report):
    _, report = fake_report
    for project, summary in report["projects"].items():
        assert summary["review_recall"] == 1.0, (project, summary["failures"][:3])


# ---------- 5. gold 隔离 / 提示词 ----------
def test_gold_never_enters_review_context_or_payload(fake_report):
    _, report = fake_report
    blob = json.dumps(report["review_loop"], ensure_ascii=False)
    for forbidden in ("must_include", "review_required_ids", "source_states"):
        assert forbidden not in blob


def test_review_context_is_verbatim_ledger_lines_only(run_root):
    root, fixtures = run_root
    rows = v2.load_records(fixtures / "demo-writing.jsonl", allowed_root=root)
    context = v3.build_review_context(rows, rows[40].occurred_at)
    assert v3.REVIEW_CONTEXT_RULE in context
    # 上下文里的每一行都必须是某条真实原文
    texts = {r.text for r in rows}
    for line in context.splitlines():
        if line.startswith("["):
            assert line.split("] ", 1)[1] in texts


def test_v3_prompts_extend_v2_without_mutating_it():
    assert v3.FUSION_SYSTEM_V3.startswith(v2.FUSION_SYSTEM)
    assert "adjudicates_source_ids" in v3.FUSION_SYSTEM_V3
    assert v3.REVIEW_SYSTEM_V3.startswith(v2.REVIEW_SYSTEM)
    assert "不得漏组" in v3.REVIEW_SYSTEM_V3
    assert "adjudicates_source_ids" not in v2.FUSION_SYSTEM  # v2 常量未被改写


# ---------- 6. 预算 / 状态 ----------
def test_preflight_rejects_over_budget_without_sending(run_root):
    root, fixtures = run_root
    with pytest.raises(ValueError, match="exceeds send cap"):
        v3.preflight(root, fixtures, max_sends=40)


def test_fake_e2e_never_claims_live_pass(fake_report):
    _, report = fake_report
    assert report["status"] == "INCONCLUSIVE"
    assert report["mode"] == "fake"
    assert report["usage"]["actual_usage_is_synthetic"] is True
    assert any("not language-model quality" in x for x in report["limitations"])


def test_fake_e2e_hard_lines_and_convergence(fake_report):
    _, report = fake_report
    criteria = report["criteria"]
    assert criteria["hard_constraints_ok"] is True
    assert criteria["noise_leaks"] == 0
    assert criteria["cross_scope_false_merges"] == 0
    assert criteria["convergence_ok"] is True
    assert criteria["gold_accuracy_is_pass_line"] is False
    assert report["sandbox"]["original_row_count"] == 450
    assert report["sandbox"]["derived_snapshot_count"] == 3 * (v3.CHECKPOINTS_PER_PROJECT + 1)


# ---------- 7. 记账字段归一化（不得因记账幻觉毁掉整轮） ----------
def test_normalize_basis_repairs_hallucinated_member():
    scores = {"a": v2.Score(0, 0, 0, 0, 0, 0.5), "b": v2.Score(0, 0, 0, 0, 0, 0.9)}
    groups = [{"source_ids": ["a", "b"], "basis_source_id": "zzz"},
              {"source_ids": ["a"], "basis_source_id": "a"}]
    out = v3._normalize_basis(groups, scores)
    assert out[0]["basis_source_id"] == "b"
    assert out[0]["basis_normalized_from"] == "zzz"
    assert out[1]["basis_source_id"] == "a"
    assert "basis_normalized_from" not in out[1]


# ---------- 8. 末轮 re-fusion 路径覆盖（live 全量跑未触发的分支） ----------
class _ResolveAtLastCheckpoint(v3.FakeClientV3):
    """桩：在第 6 轮制造 1 个「末轮才出现」的标记，并在同轮裁决它。

    为什么要造：fake 管道里标记在第 1 轮就出现完了，`decided` 集合会让它们不再进入 pending；
    而第 k 轮产生的裁决追加条目会在第 k+1 轮被消费掉 ⇒ 末轮天然 pending 为空。
    因此要覆盖 re-fusion 分支，必须让**末轮本身**产生一条待融合追加条目。
    """

    async def complete_json(self, operation, payload, *, is_retry=False):
        if operation == "review":
            decisions = []
            for group in payload["groups"]:
                decisions.append({
                    "action": "resolve-merge", "group_id": group["group_id"],
                    "note": "上下文确认可合并（覆盖测试桩）",
                    "new_record": {"text": f"裁决重述：{group['claim_text']}",
                                   "source": "user-original",
                                   "scope": group["scope"], "kind": group["kind"]}})
            prompt_size = len(json.dumps(payload, ensure_ascii=False))
            return ({"decisions": decisions},
                    {"prompt_tokens": prompt_size, "completion_tokens": 64,
                     "total_tokens": prompt_size + 64})
        result, usage = await super().complete_json(operation, payload, is_retry=is_retry)
        if operation == "fusion" and payload.get("checkpoint") == v3.CHECKPOINTS_PER_PROJECT:
            # 末轮新增一个标记组：模拟「用户在最后一批才说出含糊要求」
            for group in result["groups"]:
                if group.get("confidence") == "certain" and group.get("state") == "current":
                    group["confidence"] = "needs-review"
                    group["state"] = "unresolved"
                    group["review_reason"] = "merge-uncertain"
                    break
        return result, usage


def test_runner_executes_refusion_when_last_checkpoint_resolves(run_root):
    root, fixtures = run_root
    report = asyncio.run(v3.run_experiment(root, fixtures, mode="fake",
                                           client=_ResolveAtLastCheckpoint()))
    assert report["status"] == "INCONCLUSIVE"   # fake 仍不宣称 live 通过
    ran = [p for p, s in report["projects"].items() if s["refusion"]["used_http"]]
    assert ran, "末轮 re-fusion 必须真的发起调用，否则本判据是空证据"
    for project in ran:
        summary = report["projects"][project]
        assert summary["refusion"]["checkpoint"] == v3.REFUSION_CHECKPOINT
        assert summary["refusion"]["skipped_reason"] is None
        assert summary["resolve_append_rate"] == 1.0
        assert summary["convergence"]["convergence_ok"] is True
        assert summary["definite_view"]["appended_records"] > 0
    # 快照必须多出 refusion 那一份
    assert report["sandbox"]["derived_snapshot_count"] == 3 * (v3.CHECKPOINTS_PER_PROJECT + 1)
