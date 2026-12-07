"""R37 · V4 外发三闸现状（机械判据，只钉现状不假装缺口已修）。

设计 file_caption.py:15-26 要求路径黑名单/体积/脱敏/egress_log 四闸；
批量 caption_pass 实装前三闸；POST /vision 只留脱敏且 docstring 承诺 egress 未落地。
本测试把「承诺 vs 实现」的差异钉成可回归事实，防止后人误以为已修。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CAPTION = ROOT / "app" / "services" / "file_caption.py"
FILES_API = ROOT / "app" / "api" / "files.py"
SCOPE_DOC = ROOT.parent / "docs" / "plans" / "2026-11-06_v4-egress-scope.md"


def test_01_design_declares_four_gates_including_egress():
    src = CAPTION.read_text(encoding="utf-8")
    assert "egress_log 必记" in src, "design gate 4 (egress) missing"
    assert "def is_path_denied" in src and "MAX_IMAGE_BYTES" in src
    assert "def redact_caption" in src


def test_02_batch_has_three_gates_vision_endpoint_only_redaction():
    cap = CAPTION.read_text(encoding="utf-8")
    assert "if is_path_denied(loc.host_path):" in cap
    assert "if entry.size and entry.size > MAX_IMAGE_BYTES:" in cap
    api = FILES_API.read_text(encoding="utf-8")
    i = api.index('async def vision_one(')
    body = api[i:api.index('@router.get("/dispose-queue")', i)]
    assert "redact_caption(caption)" in body, "vision endpoint must keep redaction"
    assert "不受路径黑名单拦截" in body, "vision endpoint (currently) bypasses path blacklist"
    assert "egress" in body and "egress_id" not in body.replace("egress 记录 id", ""), "docstring promise kept verbatim"
    # 实现里没有任何 egress 落库/返回字段（只出现在 docstring 承诺里）
    code_lines = [l for l in body.splitlines() if not l.strip().startswith(("#", "\"\"\"", "·"))]
    assert not any(("egress" in l and ("db.add" in l or "insert" in l.lower() or "\"egress\"" in l)) for l in code_lines), "egress unexpectedly implemented - update the gap card"


def test_03_gap_is_documented_and_marked_user_decision():
    assert SCOPE_DOC.is_file(), "V4 egress scope doc missing"
    doc = SCOPE_DOC.read_text(encoding="utf-8")
    for needle in ("egress", "不受路径黑名单", "需用户", "不擅自改", "零外发"):
        assert needle in doc, "scope doc missing: " + needle
