"""R30 · 可见时间必须标注「本地时间」（源码机械 + 变异判据）。

只读取证：date.ts parseUtc 把 naive ISO 当 UTC，fmtStamp 用本地时区格式化；
现役 DOM 实测 caption_at=17:02Z 显示为次日 01:02、first_seen=07:20Z 显示为 15:20，
换算正确但所有时间都是裸的，用户/外接 AI 无从判定口径。本批只补事实标注。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "frontend" / "src" / "pages" / "FilesPage.tsx"
DATE = ROOT / "frontend" / "src" / "services" / "date.ts"
LABEL = "（本地时间）"
DASH = "\u2014"


def test_01_fmtstamp_appends_local_label():
    src = SOURCE.read_text(encoding="utf-8")
    m = re.search(r"function fmtStamp\(iso: string \| null\): string \{(?:.*\n)*?\}", src)
    assert m, "fmtStamp definition missing"
    block = m.group(0)
    assert LABEL in block, "fmtStamp must append the local-time label"
    dash_line = [l for l in block.splitlines() if "return " in l and DASH in l]
    assert dash_line, "fmtStamp must keep the bare-dash invalid branch"
    assert LABEL not in dash_line[0], "invalid/missing timestamp must NOT carry the local-time label"


def test_02_all_visible_timestamps_still_go_through_fmtstamp():
    src = SOURCE.read_text(encoding="utf-8")
    for needle in ("fmtStamp(detail.caption_at", "fmtStamp(detail.mtime)", "fmtStamp(detail.first_seen)", "fmtStamp(lastRun"):
        assert needle in src, "timestamp display bypassed fmtStamp: " + needle
    assert "parseUtc" in src and "parseUtc" in DATE.read_text(encoding="utf-8")


def test_03_label_is_single_source_not_copy_pasted():
    src = SOURCE.read_text(encoding="utf-8")
    assert src.count(LABEL) == 1, "label must live only in fmtStamp (single source)"
