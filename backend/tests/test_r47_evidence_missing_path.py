"""R47 · evidence 仓内相对路径锚点：不存在必须有软警告（卡 cda9b0e6 验收①）。

R54 翻案：四类锚点各给判据；绝对路径有独立类别、commit/裸 UUID 为 unverifiable。
原 R47 只判仓内相对路径，见 team-round47-plan.md 翻案节。
commit / 裸 UUID 判不了 ⇒ 明确不判，避免把「判不了」写成「不存在」。
"""
from __future__ import annotations
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
from app.api.tasks_ext import inspect_evidence_refs  # noqa: E402

def test_01_valid_shape_missing_repo_path_warns():
    w = inspect_evidence_refs(["doc:docs/plans/definitely-not-here-r47.md"])
    assert any("evidence_ref_missing_path" in x for x in w), w
    w2 = inspect_evidence_refs(["file:docs/plans/definitely-not-here-r47.md"])
    assert any("evidence_ref_missing_path" in x for x in w2), w2

def test_02_existing_repo_path_no_missing_warning():
    w = inspect_evidence_refs(["doc:AGENTS.md", "file:backend/tridea.py"])
    assert not any("evidence_ref_missing_path" in x for x in w), w

def test_03_absolute_path_and_commit_are_not_judged_missing():
    # R54 翻案：绝对路径现在有**独立类别** missing_abs_path（不再是 suspicious，
    # 也不混进相对路径的 missing_path）；commit 是 unverifiable_commit。
    # 原 R47 断言「绝对路径不报 missing」已过期，见 team-round47-plan.md 翻案节。
    w = inspect_evidence_refs(["file:X:/Workspace/tridea/__r54_no_such__.md"])
    assert any("evidence_ref_missing_abs_path" in x for x in w), w
    assert not any("evidence_ref_missing_path" in x for x in w), w
    w2 = inspect_evidence_refs(["commit:deadbeef",
                               "12345678-1234-1234-1234-1234567890ab"])
    assert any("evidence_ref_unverifiable_commit" in x for x in w2), w2
    assert not any("missing" in x for x in w2), w2

def test_04_still_soft_never_rejects():
    """软警告：绝不抛异常；空引用/无前缀等既有警告照旧。"""
    w = inspect_evidence_refs([None, "", "weird-ref", "doc:docs/plans/definitely-not-here-r47.md"])
    assert any("evidence_ref_empty" in x for x in w), w
    assert any("evidence_ref_no_prefix" in x for x in w), w
    assert any("evidence_ref_missing_path" in x for x in w), w
