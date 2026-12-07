"""R35 · V10 并发/节流口径边界（源码机械 + 变异判据）。

需求台账 req 398 原话「并发改为3」context 是「文件巡检 P2 · LLM 摘要并发度」，
只约束 file_summary.py；file_caption.py 走串行 + 批间 30s 是另一条后台慢跑路径。
本测试把「两条口径不互相污染」钉死，防止后人把边界当 bug 改掉。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUMMARY = ROOT / "app" / "services" / "file_summary.py"
CAPTION = ROOT / "app" / "services" / "file_caption.py"
WORKER = ROOT / "scripts" / "caption_worker.py"
SCOPE_DOC = ROOT.parent / "docs" / "plans" / "2026-11-06_v10-concurrency-scope.md"


def test_01_summary_keeps_user_mandated_concurrency_and_throttle():
    src = SUMMARY.read_text(encoding="utf-8")
    assert 'MAX_CONCURRENCY = int(os.environ.get("TRIDEA_FILE_SUMMARY_CONCURRENCY", "3"))' in src, "user-mandated concurrency 3 (req 398) lost"
    assert "class _Throttle" in src and "MIN_INTERVAL_SECONDS" in src, "throttle lost"
    assert "RATE_LIMIT_BACKOFF_BASE" in src, "429 exponential backoff lost"
    assert "asyncio.Semaphore(MAX_CONCURRENCY)" in src, "semaphore lost"


def test_02_caption_stays_serial_batch_with_gap_and_no_concurrency():
    src = CAPTION.read_text(encoding="utf-8")
    assert "BATCH_SIZE = int(os.environ.get(\"TRIDEA_FILE_CAPTION_BATCH\", \"20\"))" in src
    assert "BATCH_GAP_SECONDS = float(os.environ.get(\"TRIDEA_FILE_CAPTION_GAP\", \"30\"))" in src
    assert "for loc, entry, note, want_sha in batch:" in src, "caption pass must stay serial"
    assert "asyncio.Semaphore" not in src and "MAX_CONCURRENCY" not in src, "caption must not inherit summary concurrency"
    worker = WORKER.read_text(encoding="utf-8")
    assert "await asyncio.sleep(args.gap)" in worker, "batch gap sleep lost"


def test_03_scope_boundary_is_documented():
    assert SCOPE_DOC.is_file(), "V10 scope doc missing"
    doc = SCOPE_DOC.read_text(encoding="utf-8")
    for needle in ("req 398", "LLM 摘要并发度", "file_summary.py", "file_caption.py", "不是缺陷", "不改并发数"):
        assert needle in doc, "scope doc missing: " + needle
