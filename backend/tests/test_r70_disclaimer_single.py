"""R70 · 用户选 A：详情免责声明只留图下一句（req 448）。

从用户视角钉住：图下 data-preview-notice 保留；图注区 data-caption-frame 里
不再出现第二句「不是唯一真源」；详情区该短语恰好 1 次。
无图注空态分支的「过目原图」是另一分支事实说明，不在本批删除范围。
"""
from __future__ import annotations
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "frontend" / "src" / "pages" / "FilesPage.tsx"
KEEP = "预览与图注都是检索辅助，不是唯一真源；外接 AI 决策前仍须自己过目原图"
DROP = "图注只帮检索，不是唯一真源；外接 AI 决策前仍须自己过目原图"

def _src():
    return SOURCE.read_text(encoding="utf-8")

def test_01_keep_only_the_under_image_notice():
    s = _src()
    assert "export const PREVIEW_NOTICE = '" + KEEP + "'" in s
    assert "data-preview-notice>{PREVIEW_NOTICE}" in s
    assert DROP not in s, "图注区重复句仍在"

def test_02_caption_frame_has_no_disclaimer():
    s = _src()
    i = s.index("data-caption-frame")
    block = s[i:s.index("data-caption-empty")]
    assert "不是唯一真源" not in block, block[-400:]
    assert "data-caption-meta" in block and "data-caption-text" in block

def test_03_exactly_one_disclaimer_in_detail_region():
    s = _src()
    # 详情抽屉区（R4DrawerPreview 起，至空态分支前）只应出现一次「不是唯一真源」
    i = s.index("export const PREVIEW_NOTICE")
    j = s.index("data-caption-empty")
    region = s[i:j]
    assert region.count("不是唯一真源") == 1, region.count("不是唯一真源")
    assert "外接 AI 决策前仍须自己过目原图。" in s, "空态分支事实说明须保留"
