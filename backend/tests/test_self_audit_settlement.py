"""自审自动结算 + 自进化：契约登记守卫（v6 / 2026-09-27 老板授权 A 方案）。

背景：老板 2026-09-24 指令 = 「任务完成后自审一次风险，通过就自动转已完成，别一直等确认
导致堆积任务卡」+「发现 bug 可自行开卡维护（自进化）」。
但**接入方读不到这套规则** —— 实测 `TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK` 在 policy 里
grep **0 命中**，而 agent 的推荐接入顺序是先跑一次 `policy` 拿全规则
（`docs/agent/SKILL.md` / `MANAGEMENT.md`）⇒ 它们读到软规则、线上却可能开着硬闸，
撞 422 却不知违反了哪条。本卡（A 方案）**只登记契约、零行为变更**。

本文件钉四件事（每条都可失败）：
  ① 四段登记存在（否则回到「grep 0 命中」）
  ② `enforcement.default` 与**实现同源**（防「文档写关、代码写开」的漂移）
  ③ 反自证锚点写在契约里（防后人回去用可被 PATCH 改写的 `tasks.source`）
  ④ **零行为变更**：登记前后，结算的实际判定不变（开关仍默认关）
"""

import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))


@pytest.fixture(scope="module")
def pol():
    from app.policy import build_policy
    return build_policy()


# ── ① 四段登记存在 ────────────────────────────────────────────────────────

@pytest.mark.parametrize("key", ["self_audit", "independent_required", "enforcement", "self_evolution"])
def test_settlement_registers_v6_sections(pol, key):
    """四段都必须在 `settlement` 里可发现 —— 这就是本卡要修的那个「grep 0 命中」。"""
    st = pol["settlement"]
    assert key in st, f"settlement 缺少 {key}；实际键 {sorted(st)}"


def test_self_audit_has_when_and_rule(pol):
    sa = pol["settlement"]["self_audit"]
    assert sa.get("when") and sa.get("rule")
    # 防「自己开卡自己秒过」这条必须在契约里明写（老板指令的边界）
    assert "开卡人" in sa.get("never_allowed", ""), sa


def test_independent_required_has_triggers(pol):
    ir = pol["settlement"]["independent_required"]
    triggers = ir.get("triggers")
    assert isinstance(triggers, list) and triggers, ir
    # 契约面触达必须能在触发条件里表达（否则独立复核形同虚设）
    joined = " ".join(triggers)
    assert "constants.py" in joined, joined


# ── ② enforcement.default 与实现同源 ──────────────────────────────────────

def test_enforcement_default_matches_implementation(pol):
    """契约里的默认值必须与**实现**同源 —— 防「文档写关、代码写开」。

    实现源：`app/api/tasks_ext.py::_second_check_required()`（env 优先、回落 settings）。
    这里读同一个 settings 字段比对，而不是抄一个字面值。
    """
    from app.config import settings

    enf = pol["settlement"]["enforcement"]
    assert enf["switch"] == "TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK"
    assert isinstance(enf["default"], bool)
    assert enf["default"] == bool(getattr(settings, "settlement_require_second_check", False)), (
        "契约里的默认开关与 settings 不同源 —— 会漂"
    )


def test_enforcement_default_is_off_this_card(pol):
    """本卡是 **A 方案（只登记、零行为变更）** ⇒ 开关必须仍默认关。

    这条是**卡级判据**不是永久判据：将来单独开闸的那张卡应连同本用例一起改，
    改的时候会强制作者重新读一遍「为什么当初只登记不开启」。
    """
    assert pol["settlement"]["enforcement"]["default"] is False


# ── ③ 反自证锚点 ──────────────────────────────────────────────────────────

def test_self_evolution_anchors_use_non_rewritable_source(pol):
    """开卡人必须锚在**不可改写**的 activity 上，不能用可被 PATCH 的 tasks.source。"""
    anchors = pol["settlement"]["self_evolution"]["anchors"]
    assert "activity" in anchors["author_of_record"], anchors
    # 必须显式写明"另一个不可用"，否则后人会重犯
    assert "tasks.source" in anchors["not_author_of_record"], anchors


def test_self_evolution_loop_is_ordered(pol):
    loop = pol["settlement"]["self_evolution"]["loop"]
    assert isinstance(loop, list) and len(loop) >= 4, loop
    assert "自动结算" in " ".join(loop), loop


# ── ④ 零行为变更：既有键一字未动 ──────────────────────────────────────────

def test_existing_settlement_keys_untouched(pol):
    """A 方案是**只增不改** ⇒ 既有 6 键必须原样还在（防有人顺手改了老口径）。"""
    st = pol["settlement"]
    for key in ("name", "outcome", "who", "method", "on_fail", "exceptions"):
        assert key in st, f"既有键被删：{key}"
    assert isinstance(st["method"], list) and len(st["method"]) >= 4
    assert isinstance(st["exceptions"], list) and st["exceptions"]


def test_policy_version_matches_constant(pol):
    """版本号与常量同值（原写死 "6"，v7 递增后改成「同值」断言）。

    ⚠️ 原用字面量 `== "6"`：每次契约递增都要来改一处**与语义无关的数字**，
    而真正要保的性质是「契约里的 version 与常量一致」。改成同值断言后，
    递增由 `test_t81_stats_in_policy.py` 的「注释链最后一段 == 常量」把关
    （那条能抓跳号，这条抓不一致）。
    """
    from app.constants import POLICY_VERSION
    assert pol["version"] == POLICY_VERSION, (pol["version"], POLICY_VERSION)