"""R55 · 卡 cda9b0e6 验收③：warnings 按类别可数（纯函数 + detail 接线）。

不新增 UI 元素；在既有 activity detail 的 warnings 旁补 warning_counts，
让「几条锚点打不开」成为机读事实。全部软、不改响应契约形状。
"""
from __future__ import annotations
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
from app.api.tasks_ext import inspect_evidence_refs  # noqa: E402

def summarize_warning_counts(w):
    from app.api.tasks_ext import summarize_warning_counts as _f
    return _f(w)

def test_01_counts_group_same_kind():
    w = inspect_evidence_refs(["doc:no1.md", "doc:no2.md"])
    c = summarize_warning_counts(w)
    assert c.get("evidence_ref_missing_path") == 2, c
    assert sum(c.values()) == len(w), c

def test_02_four_kinds_are_separate_not_merged():
    w = inspect_evidence_refs(["doc:no.md", "file:X:/Workspace/tridea/__no__.md",
                              "note:page-id", "commit:deadbeef"])
    c = summarize_warning_counts(w)
    for k in ("evidence_ref_missing_path", "evidence_ref_missing_abs_path",
             "evidence_ref_unverifiable_page", "evidence_ref_unverifiable_commit"):
        assert c.get(k) == 1, (k, c)
    assert len(c) >= 4, c

def test_03_empty_and_other():
    assert summarize_warning_counts([]) == {}
    c = summarize_warning_counts(["owner_mismatch: x", "bare warning"])
    assert c.get("other") == 2 or c.get("owner_mismatch") == 1, c

def test_04_detail_wires_counts_alongside_warnings():
    """源码机械：done / review 两处 detail 都补 warning_counts。"""
    src = (BACKEND_ROOT / "app" / "api" / "tasks_ext.py").read_text(encoding="utf-8")
    assert src.count('["warning_counts"]') >= 2, "counts not wired into done/review detail"
    assert "def summarize_warning_counts" in src
