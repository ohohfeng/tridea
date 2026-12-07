"""0ad57557 / 审计 F-10：CLI task handoff 人读渲染的**未知分组键降级**守卫。

缺陷（审计员 A 端到端实测：隔离桩服务端 + 真 CLI）：
  人读渲染器只按**本地**的 EVIDENCE_PREFIX_ORDER 去服务端分组里取值 —— 服务端先加了
  第 6 个分组键（未来新增前缀、CLI 未同步）时，该组**整条不显示**，而表头仍按 raw
  计数（「evidence: 2 条」却只打印 1 条）⇒ 计数自相矛盾，且 exit=0 零信号。
  --json 形态本来就对（payload 原样透传），本文件也把它钉住，防回归。

判据（全部落在**产物**上，不测内部函数）：
  ① 未知分组键里的条目必须出现在人读输出里；
  ② 表头条数 == 实际打印的条目数（自洽）；
  ③ 未知组按 other 同款降级（同一句「未识别前缀，原样展示」）；
  ④ 服务端分组没认领的 raw 条目也要照打（宁可按 raw 兜底，不静默丢条）；
  ⑤ --json 形态一字不变。
"""

import contextlib
import io
import json
import re
import sys
from pathlib import Path

import httpx

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app import cli as cli_mod                # noqa: E402
from app.api.tasks_ext import group_evidence  # noqa: E402

TASK_ID = "11111111-2222-3333-4444-555555555555"

_CARD = {
    "id": TASK_ID, "title": "F-10 探针卡", "status": "inbox", "priority": 3,
    "source": "manual", "detail": "evidence 含服务端已知、CLI 未加的前缀 combo:",
    "owner_hint": None, "due_at": None, "completed_note": "",
}
_STEPS = {"items": [], "summary": {"done": 0, "total": 0, "pending": 0,
                                   "in_progress": 0, "failed": 0}}
_ACTIVITY = {"items": [], "total": 0, "size": 20}


def _server_evidence(raw, extra_prefixes=()):
    """按**服务端真实实现** group_evidence 造分组，再模拟「服务端已支持、CLI 未支持」的新前缀。

    做法：先用后端实现分组，再把属于新前缀的条目从 other 里搬到它自己的组 ——
    服务端 EVIDENCE_PREFIXES 里加了这个前缀时，group_evidence 恰好就是这么分的。
    """
    ev = group_evidence(list(raw))
    for p in extra_prefixes:
        moved = [r for r in ev["other"]
                 if isinstance(r, str) and r.split(":", 1)[0] == p]
        ev["other"] = [r for r in ev["other"] if r not in moved]
        ev[p] = moved
    ev["raw"] = list(raw)
    return ev


def _payload(evidence):
    return {"card": dict(_CARD), "steps": dict(_STEPS),
            "activity": dict(_ACTIVITY), "evidence": evidence, "docs": None}


def _run(payload, argv_extra=()):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/handoff"), str(request.url)
        return httpx.Response(200, json=payload)

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli_mod.main(["task", "handoff", TASK_ID, *argv_extra],
                            transport=httpx.MockTransport(handler))
    return code, out.getvalue()


_HEADER = re.compile(r"^evidence: (\d+) 条$", re.M)
_GROUP = re.compile(r"^  (\S+) \((\d+)\)(.*)$")


def _parsed(text):
    """解析人读输出 → (表头条数, {组名: [条目...]})，并顺手断言「组声明数 == 实际打印数」。"""
    m = _HEADER.search(text)
    assert m, f"人读输出里没有 evidence 表头：\n{text}"
    refs, declared = {}, {}
    cur = None
    for line in text.splitlines():
        g = _GROUP.match(line)
        if g:
            cur = g.group(1)
            refs[cur] = []
            declared[cur] = int(g.group(2))
            continue
        if cur is not None and line.startswith("      "):
            refs[cur].append(line[6:].split("  exists=")[0].strip())
    for k, n in declared.items():
        assert len(refs[k]) == n, f"组 {k} 声明 {n} 条、实际打印 {len(refs[k])} 条：\n{text}"
    return int(m.group(1)), refs


def _printed_total(refs):
    return sum(len(v) for v in refs.values())


# ---------------------------------------------------------------------------
# ① 未知分组键不丢条 + ② 计数自洽
# ---------------------------------------------------------------------------

def test_unknown_server_group_is_rendered_not_dropped():
    """F-10 复现形态：服务端有第 6 个组 combo、CLI 只认 5 个 ⇒ 该条必须仍然出现。"""
    ev = _server_evidence(["note:abc", "combo:deadbeef"], extra_prefixes=("combo",))
    code, text = _run(_payload(ev))
    assert code == 0, text
    assert "combo:deadbeef" in text, f"整条被静默丢弃（F-10 未修好）：\n{text}"
    total, refs = _parsed(text)
    assert total == 2, (total, text)
    assert _printed_total(refs) == 2, refs
    assert refs["combo"] == ["combo:deadbeef"], refs
    assert refs["note"] == ["note:abc"], refs


def test_header_count_equals_printed_entries_for_several_shapes():
    """三种形状下「表头 N 条」都等于实际打印条数（含未知组 / 含裸条目 / 全空）。"""
    shapes = {
        "only-known": (["note:a", "file:b"], ()),
        "unknown-group": (["note:a", "combo:b"], ("combo",)),
        "unknown+other": (["note:a", "combo:b", "no-colon"], ("combo",)),
    }
    for name, (raw, extra) in shapes.items():
        code, text = _run(_payload(_server_evidence(raw, extra_prefixes=extra)))
        assert code == 0, (name, text)
        total, refs = _parsed(text)
        assert total == len(raw), (name, total, text)
        assert _printed_total(refs) == total, (name, refs, text)


def test_empty_evidence_says_none_and_prints_no_group():
    code, text = _run(_payload(_server_evidence([])))
    assert code == 0, text
    assert "evidence: 无（本卡未挂引用）" in text, text
    assert not _GROUP.search(text.split("evidence:")[-1]), text


# ---------------------------------------------------------------------------
# ③ 同款降级话术
# ---------------------------------------------------------------------------

def test_unknown_group_uses_same_degradation_suffix_as_other():
    """未知组与 other 用**同一句**降级话术（不新造第二套说法）。"""
    ev = _server_evidence(["note:a", "no-colon-ref", "combo:x"], extra_prefixes=("combo",))
    code, text = _run(_payload(ev))
    assert code == 0, text
    assert "  other (1)  ← 未识别前缀，原样展示" in text, text
    assert "  combo (1)  ← 未识别前缀，原样展示" in text, text


def test_known_group_order_unchanged_and_unknown_appended_last():
    """已知组顺序不变；未知组排在已知组之后（other 空则不打印）。"""
    ev = _server_evidence(["file:f", "note:a", "commit:c", "doc:d", "no-colon", "weird:w"],
                          extra_prefixes=("weird",))
    code, text = _run(_payload(ev))
    assert code == 0, text
    _, refs = _parsed(text)
    assert list(refs) == ["note", "doc", "commit", "file", "other", "weird"], list(refs)


# ---------------------------------------------------------------------------
# ④ raw 兜底：服务端分组漏条也照打
# ---------------------------------------------------------------------------

def test_raw_entries_missing_from_every_group_are_still_printed():
    """服务端分组少给了一条（raw 才是权威全量）⇒ 按 raw 兜底打印，绝不静默丢。"""
    ev = _server_evidence(["note:a", "combo:x", "file:y"], extra_prefixes=("combo",))
    del ev["file"]                       # 故意让服务端不认领这条
    ev["raw"] = ["note:a", "combo:x", "file:y"]
    code, text = _run(_payload(ev))
    assert code == 0, text
    assert "file:y" in text, text
    total, refs = _parsed(text)
    assert total == 3, (total, text)
    assert _printed_total(refs) == 3, refs
    assert refs.get("(未分组)") == ["file:y"], refs


# ---------------------------------------------------------------------------
# ⑤ --json 形态一字不变（它本来就对）
# ---------------------------------------------------------------------------

def test_json_form_passes_payload_through_untouched():
    ev = _server_evidence(["note:abc", "combo:deadbeef"], extra_prefixes=("combo",))
    code, text = _run(_payload(ev), ("--json",))
    assert code == 0, text
    d = json.loads(text)
    assert d["evidence"]["combo"] == ["combo:deadbeef"], d["evidence"]
    assert d["evidence"]["raw"] == ["note:abc", "combo:deadbeef"], d["evidence"]
    assert d["docs"] == {}, d["docs"]
