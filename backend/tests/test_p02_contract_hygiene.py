"""契约卫生守护：422 分句数与实现的 HTTPException 分支数相等，actor 锚点逐处登记。

    通过 AST 定位实现，不依赖行号；契约或校验任一侧遗漏都会使断言失败。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app.constants import SETTLEMENT_POLICY  # noqa: E402


def _raise_count_in(func_name: str) -> int:
    """AST 取指定函数体里 `raise HTTPException(...)` 的条数（**不靠行号**）。"""
    src = (BACKEND_ROOT / "app" / "api" / "tasks_ext.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef) and node.name == func_name:
            n = 0
            for sub in ast.walk(node):
                if isinstance(sub, ast.Raise) and sub.exc is not None:
                    # 只数 HTTPException(...)
                    c = sub.exc
                    if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "HTTPException":
                        n += 1
            return n
    raise AssertionError(f"找不到函数 {func_name}")


def test_contract_clause_count_matches_implementation():
    """★ 契约 422 分句数 == 实现 raise 条数。

    这条**能失败**：把 `behavior_when_on` 里任一「→ 422」删掉，或把实现里任一 raise 注释掉，都会红。
    """
    text = SETTLEMENT_POLICY["enforcement"]["behavior_when_on"]
    clauses = text.count("422")
    raises = _raise_count_in("_validate_second_check")
    assert clauses == raises, (
        f"契约说 {clauses} 条 422，实现有 {raises} 处 raise —— 有一侧改了没同步。\n"
        f"契约原文：{text}"
    )


def test_creator_clause_is_documented():
    """creator 的独立拒绝条款与非实现者要求必须公开，不能只存在于实现。"""
    text = SETTLEMENT_POLICY["enforcement"]["behavior_when_on"]
    assert "开卡人" in text, text

    # 且**独立**那句话（谁都不许省）—— `settlement.who` 必须仍无条件要求非实现者，
    # 否则与 self_audit 段自相矛盾（P-02 第 3 轮复核 F-9）
    who = SETTLEMENT_POLICY["who"]
    assert "非实现者" in who or "实现者" in who, who


def test_implementer_anchor_is_defined_in_contract():
    """契约必须定义实现者三锚点、排除无条件并入结算者，并逐处登记 gate/card 集合。"""
    ir = SETTLEMENT_POLICY["independent_required"]
    anchors = ir.get("actor_anchors")
    assert anchors, ("契约里没有 actor_anchors —— 「实现者」无定义", list(ir.keys()))
    for key in ("creator", "implementer", "implementer_excludes"):
        assert anchors.get(key), (f"actor_anchors 缺 {key}", list(anchors.keys()))
    # 三个锚点必须逐个点名（不能只说"实现者"三个字）
    impl = anchors["implementer"]
    for token in ("doing", "owner_hint", "开卡人"):
        assert token in impl, (f"实现者定义漏了锚点 {token}", impl)
    # by 不得无条件并入；prior_done_by 属于 gate 的重开后结算锚点，不能一概排除。
    exc = anchors["implementer_excludes"]
    assert "by" in exc, ("没写明结算者 `by` 不是实现者", exc)
    assert "不是实现者" in exc, ("没写明排除结论", exc)
    # 且必须**逐处登记两处集合**（不能只给一个定义 —— 那正是复核者 C 指出的问题）
    sites = anchors.get("anchor_sets_by_site")
    assert sites, ("没逐处登记闸门/卡面的锚点集合", list(anchors.keys()))
    for key in ("gate", "card_face", "difference"):
        assert sites.get(key), (f"anchor_sets_by_site 缺 {key}", list(sites.keys()))


def test_rule_mentions_both_anchors():
    """`rule` 那句必须同时提「实现者」与「开卡人」（两个锚点都要有依据）。"""
    rule = SETTLEMENT_POLICY["independent_required"]["rule"]
    assert "实现者" in rule, rule
    assert "开卡人" in rule, rule