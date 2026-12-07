"""task-8 B：语义去重与配额闸的**单元级**回归（纯判据，不碰 LLM、不碰网络）。

与 test_combo_semantic_dedup.py 的分工：
  · 本文件测**判据本身**（`app/engine/semantic_dedup.py` 的纯函数）：阈值行为、边界、负向路径。
  · 另一个文件测**接线**（auto_combiner 里这些闸真的被调用、真的能拦住，且真产出不被误伤）。

判据的数值依据见 `app/engine/semantic_dedup.py` 模块 docstring 与 `app/config.py` 的注释，
这里只把「选定阈值的行为」钉死，防止后人调阈值时静默改变语义。
"""

import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app.config import settings  # noqa: E402
from app.engine import semantic_dedup as sd  # noqa: E402


class _Note:
    def __init__(self, nid, vec):
        self.id = nid
        self.embedding = vec


class _Combo:
    def __init__(self, cid, parent_ids, created_at=None):
        self.id = cid
        self.parent_ids = list(parent_ids)
        self.created_at = created_at


def _note_sim(pairs):
    return sd.build_note_similarity([_Note(k, v) for k, v in pairs.items()])


# ── 向量工具 ────────────────────────────────────────────────────────────────


def test_unit_vector_normalizes_and_rejects_garbage():
    sim = _note_sim({"a": [3.0, 4.0], "b": [0.0, 0.0], "c": [], "d": None})
    assert len(sim) == 1, "零向量 / 空 / None 都不该进快照"
    unit = sim.get("a")
    assert pytest.approx(float((unit ** 2).sum()), rel=1e-6) == 1.0
    assert sim.get("b") is None and sim.get("c") is None and sim.get("d") is None


def test_cosine_is_none_for_missing_or_mismatched_vectors():
    sim = _note_sim({"a": [1.0, 0.0], "b": [1.0, 0.0, 0.0]})
    assert sim.cosine("a", "missing") is None
    assert sim.cosine("a", "b") is None, "维度不同不许硬算"


def test_centroid_from_notes_and_from_nested_combo():
    sim = _note_sim({"a": [1.0, 0.0], "b": [1.0, 0.0], "c": [0.0, 1.0]})
    combos = {"C1": _Combo("C1", ["a", "b"])}
    direct = sd.combo_centroid(["a", "b"], note_sim=sim, combos_by_id=combos)
    assert pytest.approx(float(direct[0]), rel=1e-6) == 1.0
    nested = sd.combo_centroid(["C1", "a"], note_sim=sim, combos_by_id=combos)
    assert pytest.approx(float(nested[0]), rel=1e-6) == 1.0
    assert sd.combo_centroid(["missing"], note_sim=sim, combos_by_id={}) is None
    assert sd.combo_centroid([], note_sim=sim, combos_by_id={}) is None


def test_centroid_depth_cap_stops_recursion():
    """环形 parent（脏数据）不得无限递归。"""
    sim = _note_sim({"a": [1.0, 0.0]})
    combos = {"C1": _Combo("C1", ["C2"]), "C2": _Combo("C2", ["C1"])}
    assert sd.combo_centroid(["C1"], note_sim=sim, combos_by_id=combos) is None


# ── 语义去重：正例（该拦的拦得住）───────────────────────────────────────────


def test_flags_duplicate_when_both_gates_pass():
    sim = _note_sim({"shared": [1.0, 0.0], "x": [1.0, 0.0], "x2": [1.0, 0.0]})
    old = _Combo("OLD", ["shared", "x"])
    combos = {"OLD": old}
    new_ids = ["shared", "x2"]
    new_centroid = sd.combo_centroid(new_ids, note_sim=sim, combos_by_id=combos)
    dup, twin = sd.find_semantic_duplicate(
        new_ids, new_centroid=new_centroid, siblings=[old], note_sim=sim, combos_by_id=combos
    )
    assert dup is not None and twin is old
    assert dup["reason"] == "semantic_duplicate"
    assert dup["duplicate_of"] == "OLD"
    assert dup["centroid_cosine"] >= dup["centroid_threshold"]
    assert dup["other_parent_cosine"] >= dup["diversity_threshold"]
    assert set(dup["new_note_ids"]) == {"shared", "x2"}


# ── 语义去重：负向（真产出不许被拦）─────────────────────────────────────────


def test_keeps_when_second_parent_is_genuinely_different():
    """**反向测试（硬约束）**：换掉的素材与旧的毫不相干 ⇒ 必须放行。

    这是「不许为了降量而误伤真产出」的核心用例：正交向量（cos=0）远低于 0.97。
    """
    sim = _note_sim({"shared": [1.0, 0.0], "x": [1.0, 0.0], "different": [0.0, 1.0]})
    old = _Combo("OLD", ["shared", "x"])
    combos = {"OLD": old}
    new_ids = ["shared", "different"]
    new_centroid = sd.combo_centroid(new_ids, note_sim=sim, combos_by_id=combos)
    dup, _ = sd.find_semantic_duplicate(
        new_ids, new_centroid=new_centroid, siblings=[old], note_sim=sim, combos_by_id=combos
    )
    assert dup is None


def test_keeps_when_no_shared_parent():
    """没有任何共享 parent = 完全不同的组合方式 ⇒ 本判据不适用（放行）。"""
    sim = _note_sim({"a": [1.0, 0.0], "b": [1.0, 0.0], "c": [1.0, 0.0], "d": [1.0, 0.0]})
    old = _Combo("OLD", ["a", "b"])
    combos = {"OLD": old}
    new_ids = ["c", "d"]
    new_centroid = sd.combo_centroid(new_ids, note_sim=sim, combos_by_id=combos)
    dup, _ = sd.find_semantic_duplicate(
        new_ids, new_centroid=new_centroid, siblings=[old], note_sim=sim, combos_by_id=combos
    )
    assert dup is None


def test_keeps_when_parent_set_is_identical():
    """parent 集合完全相同 ⇒ 归精确去重管，语义判据**不越界**。"""
    sim = _note_sim({"a": [1.0, 0.0], "b": [1.0, 0.0]})
    old = _Combo("OLD", ["a", "b"])
    combos = {"OLD": old}
    new_ids = ["a", "b"]
    new_centroid = sd.combo_centroid(new_ids, note_sim=sim, combos_by_id=combos)
    dup, _ = sd.find_semantic_duplicate(
        new_ids, new_centroid=new_centroid, siblings=[old], note_sim=sim, combos_by_id=combos
    )
    assert dup is None


def test_keeps_when_partner_is_genuinely_different_from_every_alternative():
    """闸②真的在拦：另一半素材与既有侧**每一个** note 都不同（cos=0）⇒ 放行。

    这是「不许为了降量而误伤真产出」的判据级用例（正交向量远低于 0.97）。
    """
    sim = _note_sim({"shared": [1.0, 0.0], "x": [0.0, 1.0], "y": [0.0, 1.0], "z": [0.923879, 0.382683]})
    #  z 与 x/y 的余弦 = 0.3827（正交偏一点）=> 远低于阈值
    old = _Combo("OLD", ["shared", "x", "y"])
    combos = {"OLD": old}
    new_ids = ["shared", "z"]
    new_centroid = sd.combo_centroid(new_ids, note_sim=sim, combos_by_id=combos)
    dup, _ = sd.find_semantic_duplicate(
        new_ids, new_centroid=new_centroid, siblings=[old], note_sim=sim, combos_by_id=combos
    )
    assert dup is None


def test_flags_duplicate_when_candidate_swallows_an_existing_combo():
    """**实测修出来的分支**：候选的 note 集合是既有的**超集** ⇒ 必须判重。

    形态：[另一个等价, OLD] —— OLD 本身含 shared，展开后 new 的 note 集合 ⊇ old 的，
    only_old 为空。早期版本在这里 return None（当作「不越界」），结果**整条主路径绕过闸**：
    run1 产出 C1 后，run2 立刻走 merge 路径 [source2, C1]，实测照样烧 LLM。
    """
    sim = _note_sim({"shared": [1.0, 0.0], "x": [1.0, 0.0], "x2": [1.0, 0.0]})
    old = _Combo("OLD", ["shared", "x"])
    combos = {"OLD": old}
    new_ids = ["x2", "OLD"]          # 另一个等价素材 + OLD 本身
    new_centroid = sd.combo_centroid(new_ids, note_sim=sim, combos_by_id=combos)
    dup, twin = sd.find_semantic_duplicate(
        new_ids, new_centroid=new_centroid, siblings=[old], note_sim=sim, combos_by_id=combos
    )
    assert dup is not None and twin is old


def test_flags_duplicate_when_note_set_is_identical_but_parents_differ():
    """同一批 note、不同的直接 parent 写法（[shared, OLD] vs OLD 自己）⇒ 零新增素材，判重。"""
    sim = _note_sim({"shared": [1.0, 0.0], "x": [1.0, 0.0]})
    old = _Combo("OLD", ["shared", "x"])
    combos = {"OLD": old}
    new_ids = ["shared", "OLD"]      # 展开后 == {shared, x}，与 OLD 完全相同
    new_centroid = sd.combo_centroid(new_ids, note_sim=sim, combos_by_id=combos)
    dup, twin = sd.find_semantic_duplicate(
        new_ids, new_centroid=new_centroid, siblings=[old], note_sim=sim, combos_by_id=combos
    )
    assert dup is not None and twin is old
    assert dup["same_note_set"] is True


def test_keeps_when_direct_parents_are_identical():
    """直接 parent 完全相同（同 note 集合同写法）⇒ 归既有「精确 pair 去重」管，本判据**不越界**。"""
    sim = _note_sim({"shared": [1.0, 0.0], "x": [1.0, 0.0]})
    old = _Combo("OLD", ["shared", "x"])
    combos = {"OLD": old}
    new_ids = ["shared", "x"]
    new_centroid = sd.combo_centroid(new_ids, note_sim=sim, combos_by_id=combos)
    dup, _ = sd.find_semantic_duplicate(
        new_ids, new_centroid=new_centroid, siblings=[old], note_sim=sim, combos_by_id=combos
    )
    assert dup is None


def test_keeps_when_centroid_unavailable():
    """算不出质心（没有 embedding）⇒ 不判、放行 —— **宁可不拦，不可误伤**。"""
    sim = _note_sim({})
    old = _Combo("OLD", ["a", "b"])
    dup, _ = sd.find_semantic_duplicate(
        ["a", "c"], new_centroid=None, siblings=[old], note_sim=sim, combos_by_id={"OLD": old}
    )
    assert dup is None


def test_thresholds_are_configurable_per_call():
    """阈值可被调用方覆盖（测试与将来调参的入口）。"""
    sim = _note_sim({"shared": [1.0, 0.0], "x": [1.0, 0.0], "x2": [0.4, 0.916515]})
    old = _Combo("OLD", ["shared", "x"])
    combos = {"OLD": old}
    new_ids = ["shared", "x2"]
    new_centroid = sd.combo_centroid(new_ids, note_sim=sim, combos_by_id=combos)
    assert sd.find_semantic_duplicate(
        new_ids, new_centroid=new_centroid, siblings=[old], note_sim=sim, combos_by_id=combos
    )[0] is None, "默认阈值下：另一侧只有 ~0.4 ⇒ 放行"
    # 两条闸都可被调用方覆盖（测试 / 将来调参的入口）
    dup, _ = sd.find_semantic_duplicate(
        new_ids,
        new_centroid=new_centroid,
        siblings=[old],
        note_sim=sim,
        combos_by_id=combos,
        centroid_threshold=0.5,
        diversity_threshold=0.3,
    )
    assert dup is not None
    assert dup["centroid_threshold"] == 0.5 and dup["diversity_threshold"] == 0.3


# ── 配额闸 ──────────────────────────────────────────────────────────────────


def test_over_note_limit_only_counts_reached():
    assert sd.over_note_limit({"a": 7}, ["a", "b"], 8) is None
    assert sd.over_note_limit({"a": 8}, ["a", "b"], 8) == "a"
    assert sd.over_note_limit({"a": 0}, ["a"], 8) is None


def test_over_note_limit_defaults_to_settings():
    assert sd.over_note_limit({}, ["a"]) is None
    assert sd.over_note_limit({"a": settings.AUTO_COMBO_MAX_PER_NOTE}, ["a"]) == "a"


def test_round_and_day_limits():
    assert sd.over_round_limit(4, 5) is False
    assert sd.over_round_limit(5, 5) is True
    assert sd.over_day_limit(19, 20) is False
    assert sd.over_day_limit(20, 20) is True


def test_configured_limits_are_not_fake():
    """防回归：**假上限**（9999/99999 那种）不得再出现在默认配置里。"""
    assert settings.AUTO_COMBO_MAX_PER_NOTE < 100, settings.AUTO_COMBO_MAX_PER_NOTE
    assert settings.AUTO_COMBO_MAX_POPULATION < 10000, settings.AUTO_COMBO_MAX_POPULATION
    assert settings.AUTO_COMBO_MAX_PER_DAY < 1000, settings.AUTO_COMBO_MAX_PER_DAY
    assert settings.AUTO_COMBO_MAX_PER_ROUND < 100, settings.AUTO_COMBO_MAX_PER_ROUND
    assert settings.AUTO_COMBO_VALUE_THRESHOLD_SUGGESTION < settings.AUTO_COMBO_VALUE_THRESHOLD
