"""R57 · Web 板面显示 evidence 锚点可数状态（源码机械 + 变异判据）。

R55 已把 warning_counts 落进 activity detail；本测试钉住前端渲染接线与过期说明修正。
"""
from __future__ import annotations
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "frontend" / "src" / "pages" / "TasksPage.tsx"

def test_01_feed_renders_warning_counts():
    src = SOURCE.read_text(encoding="utf-8")
    assert "data-warning-counts" in src, "feed item must expose warning counts"
    assert "warning_counts" in src, "must read backend warning_counts field"
    assert "evidence_ref_" in src, "must filter to evidence anchor kinds"

def test_02_stale_copy_removed():
    src = SOURCE.read_text(encoding="utf-8")
    old = "长文/文件路径存在性须在仓库侧核对（UI 读不到文件系统）"
    assert old not in src, "stale copy about UI cannot check paths must be gone"
    assert "计数见最近动态" in src or "软校验" in src, "must point to the new countable state"

def test_03_no_new_element_when_no_counts():
    """无 counts 的条目零新增 DOM：条件渲染必须存在。"""
    src = SOURCE.read_text(encoding="utf-8")
    i = src.index("data-warning-counts")
    block = src[max(0, i - 700):i + 300]
    assert "warning_counts" in block and ("?" in block or "&&" in block or "Object.keys" in block), "must be conditional"
