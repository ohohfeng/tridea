"""R31 · 图片「无图注 / 预览不可用」状态空态（源码机械 + 变异判据）。

只读取证：生产库 308 张图片中 307 张有 ok 图注；第 308 张命中
file_caption.PATH_DENY_PATTERNS 的 api-key 规则 ⇒ /preview 403 path_denied、
无 caption。现役 DOM 点开它既无预览也无图注且不给原因。本批只补状态说明。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "frontend" / "src" / "pages" / "FilesPage.tsx"

EMPTY_ATTR = "data-caption-empty"
REASON = "path_denied"


def test_01_empty_state_exists_for_image_without_caption():
    src = SOURCE.read_text(encoding="utf-8")
    assert EMPTY_ATTR in src, "image-without-caption state section missing"
    # 空态必须挂在「无 caption」分支，且只对图片类生效
    block = re.search(r"\{detail\.caption && \((?:.*\n)*?\)\}(?:.*\n){0,3}\s*\{!detail\.caption[^}]*\}\s*\((?:.*\n)*?data-caption-empty", src)
    assert block or ("!detail.caption" in src and EMPTY_ATTR in src), "empty state must follow caption guard"
    assert "has_text" in src[src.index("!detail.caption"):src.index("!detail.caption") + 500], "must gate on image (not has_text)"


def test_02_empty_state_states_facts_without_new_disclaimer():
    src = SOURCE.read_text(encoding="utf-8")
    i = src.index(EMPTY_ATTR)
    start = src.rfind("<section", 0, i)
    end = src.find("</section>", i) + len("</section>")
    section = src[start:end]
    assert REASON in section, "must name the read-only gate reason path_denied"
    assert "图注" in section and "预览" in section, "must explain both missing states"
    assert "不是唯一真源" not in section, "do not add a new disclaimer (R70 A: single notice under image only)"
    assert section.count(EMPTY_ATTR) >= 1


def test_03_existing_caption_frame_and_disclaimer_untouched():
    src = SOURCE.read_text(encoding="utf-8")
    for needle in ("data-caption-frame", "data-caption-text", "图注 · 内置视觉索引", "data-caption-meta", "detail.caption && ("):
        assert needle in src, "existing caption UI changed: " + needle
