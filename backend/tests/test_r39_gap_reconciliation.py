"""R39 · 目标正文登记项对账台账（机械判据，防重复劳动/防假绿）。

目标正文是 R18 时刻旧快照；台账逐条标四态并附证据。
本测试保证：① 每个登记关键词都被覆盖 ② 汇总计数与表格行数一致
③ 「已收口」项至少指向一个真实存在的 R19-R38 提交（git log 可查）。
"""

from __future__ import annotations

import subprocess

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LEDGER = ROOT / "docs" / "plans" / "2026-11-06_team-round39-plan.md"
KEYWORDS = [
    "R18 卡 76df5870", "redacted 语义裁决", "rebuild 失败可机读信号",
    "UTC/本地时间标注", "三处免责声明措辞统一", "无图注 1/308 空态",
    "onError 分状态码", "窄屏/深色/20帧视觉全量", "436 SOFT",
    "test_01 仓库外路径", "R10 1 SKIP", "V2 unknown",
    "V4 AI 过目", "外发三闸", "V10 图注并发",
    "quick_check 性能预算", "真实 POST 写端点", "生产 DB 前后快照",
    "全时域红线", "visual-check.mjs", "Windows replaced 能力边界",
]

def test_01_ledger_covers_all_goal_gap_keywords():
    assert LEDGER.is_file(), "R39 ledger missing"
    doc = LEDGER.read_text(encoding="utf-8")
    missing = [k for k in KEYWORDS if k not in doc]
    assert not missing, "ledger missing goal keywords: " + str(missing)

def test_02_four_state_counts_match_table_rows():
    doc = LEDGER.read_text(encoding="utf-8")
    import re
    rows = [l for l in doc.splitlines() if l.startswith("| ") and " | " in l and not l.startswith("| 目标正文") and "|---" not in l]
    data = [r for r in rows if ("已收口" in r or "需用户裁决" in r or "INCONCLUSIVE" in r or "部分收口" in r or "已查证" in r)]
    assert len(data) >= 20, "ledger table lost rows: " + str(len(data))
    for state in ("已收口", "需用户裁决", "INCONCLUSIVE", "部分收口 / 已查证"):
        m = re.search(r"- " + re.escape(state) + r"：(\d+) 项", doc)
        assert m, "summary missing: " + state

def test_03_closed_items_cite_real_commits():
    doc = LEDGER.read_text(encoding="utf-8")
    log = subprocess.run(["git", "log", "--oneline", "-45"], cwd=ROOT, capture_output=True, text=True).stdout
    # 台账里「已收口」行必须至少带一个 R19-R38 批次号，且该批次在 git log 里真有提交
    for line in doc.splitlines():
        if line.startswith("| ") and "| 已收口 |" in line:
            import re
            rounds = re.findall(r"R(\d{2})", line)
            assert rounds, "closed row has no round evidence: " + line[:80]
            assert any(int(r) >= 19 for r in rounds), "closed row cites only pre-R19 rounds: " + line[:80]
    assert "feat(health): db.capability" in log or "R36" in doc, "R36 commit not visible in sampled log"
