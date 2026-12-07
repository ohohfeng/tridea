"""R54 · 卡 cda9b0e6 验收②：四类锚点各给判据，不混成一个「不存在」。

四类：仓内相对路径 / 绝对Windows路径 / hindsight页id(note:) / commit:。
「判不了」与「判了不存在」严格分开；全部软警告，绝不拒绝写入。
"""
from __future__ import annotations
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
from app.api.tasks_ext import inspect_evidence_refs  # noqa: E402

def test_01_repo_relative_keeps_its_own_warning():
    w = inspect_evidence_refs(["doc:docs/plans/nope-r54.md"])
    assert any("evidence_ref_missing_path" in x for x in w), w
    assert not any("missing_abs" in x or "unverifiable_page" in x or "unverifiable_commit" in x for x in w), w

def test_02_absolute_windows_path_has_its_own_warning():
    # 本机可判的绝对盘符 + 不存在 ⇒ 明确「绝对路径不存在」，不是 suspicious 也不是 relative
    w = inspect_evidence_refs(["file:X:/Workspace/tridea/__r54_no_such__.md"])
    assert any("evidence_ref_missing_abs_path" in x for x in w), w
    assert not any("evidence_ref_missing_path" in x for x in w), w
    # 存在的绝对盘符路径 ⇒ 无该警告
    w2 = inspect_evidence_refs(["file:X:/Workspace/tridea/AGENTS.md"])
    assert not any("missing_abs" in x for x in w2), w2
    # UNC / 不可达盘符 ⇒ 判不了，单独一类，不冒充不存在
    w3 = inspect_evidence_refs(["file://host/share/nope.md"])
    assert any("evidence_ref_unverifiable_abs" in x for x in w3), w3
    assert not any("missing_abs" in x for x in w3), w3

def test_03_page_id_and_commit_are_separate_unverifiable_kinds():
    w = inspect_evidence_refs(["note:some-page-id", "commit:deadbeef"])
    assert any("evidence_ref_unverifiable_page" in x for x in w), w
    assert any("evidence_ref_unverifiable_commit" in x for x in w), w
    # 四类不得合并：这条引用既不是 relative missing，也不是 abs missing
    assert not any("evidence_ref_missing_path" in x or "missing_abs" in x for x in w), w

def test_04_still_soft_and_existing_warnings_intact():
    w = inspect_evidence_refs([None, "", "weird-ref", "commit:HEAD~1", "file:X:/Workspace/tridea/AGENTS.md"])
    assert any("evidence_ref_empty" in x for x in w), w
    assert any("evidence_ref_no_prefix" in x for x in w), w
    assert not any("missing" in x for x in w), w
