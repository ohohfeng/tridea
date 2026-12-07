"""R46 · denied 图正文说明不得再说「上方预览可看」（源码机械 + 变异判据）。

FilesPage.tsx 二进制正文说明须按 detail.has_preview 分两支；
false 分支如实写 /preview 403 path_denied，且不得新增免责声明措辞。
R70 回写：用户 2026-11-07 选 A（只留图下一句），图注区重复句已删；本测试不再钉「两句都在」。
"""
from __future__ import annotations
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "frontend" / "src" / "pages" / "FilesPage.tsx"

def test_01_binary_copy_branches_on_has_preview():
    src = SOURCE.read_text(encoding="utf-8")
    assert "detail.has_preview ? (" in src, "binary copy must branch on has_preview"
    assert "上方预览来自 GET /preview 的真实字节" in src, "true branch copy lost"
    assert "403 path_denied" in src, "false branch must name the gate reason"
    assert "不输出字节" in src, "false branch must state no bytes are emitted"

def test_02_ab_disclaimers_untouched():
    src = SOURCE.read_text(encoding="utf-8")
    assert "export const PREVIEW_NOTICE = '预览与图注都是检索辅助，不是唯一真源；外接 AI 决策前仍须自己过目原图'" in src
    assert "图注只帮检索，不是唯一真源；外接 AI 决策前仍须自己过目原图" not in src
    assert src.count("不是唯一真源") == 1, "R70 A: only under-image notice remains in detail region"

def test_03_three_layer_semantics_preserved():
    src = SOURCE.read_text(encoding="utf-8")
    for needle in ("/raw 是文本端点", "内置视觉索引的图注/摘要只做前置索引",
                   "外接 AI 须另行过目原图", "/vision", "只供查看，不生成 evidence"):
        assert needle in src, "three-layer semantics lost: " + needle
