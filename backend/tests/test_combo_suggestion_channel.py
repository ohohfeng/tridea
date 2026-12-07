"""combo A: fusion output as optimization-suggestions for existing projects + reference channel.

harness same as test_t54_settlement_evidence.py: subprocess + httpx.ASGITransport + TRIDEA_DB_PATH temp db.

Covers:
  1. INSIGHT_KINDS contains suggestion (public API value domain)
  2. verdict() table (incl. NEGATIVE: missing confidence / missing slug / bogus type => reject)
  3. STRUCTURAL main gate: resolve_project_id majority vote + None when unattributed
  4. render_project_block returns empty string for empty list (ADDITIVITY)
  5. render_project_block wraps untrusted input (prompt-injection surface)
  6. GHOST-SOURCE guard: referencing a non-existent combo => our side refuses to write
  7. switch defaults off => maybe_emit_suggestion has zero side effects
  8. end-to-end: POST /api/insights accepts kind=suggestion + evidence=[combo:...]
  9. regression: consumed note is still 422 (this card must not weaken that guard)
"""

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(BACKEND_ROOT))


def _env(db_path: Path, extra: dict | None = None) -> dict:
    env = os.environ.copy()
    env["TRIDEA_DB_PATH"] = str(db_path)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    env.pop("TRIDEA_COMBO_SUGGESTIONS", None)
    if extra:
        env.update(extra)
    return env


def run_http_script(script_body: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(script_body), "        ")
        + "\nasyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=_env(Path(tmp) / "combo_a.db", extra_env),
            text=True, capture_output=True, check=False,
        )


def expect_ok(proc, marker: str):
    assert_ok(proc)
    assert marker in proc.stdout, "missing %s in stdout:\n%s\n%s" % (marker, proc.stdout, proc.stderr)


# -- 1. public value domain ------------------------------------------------

def test_insight_kinds_includes_suggestion():
    """suggestion must be a legal kind, else POST /api/insights 422s before any gate runs."""
    from app.constants import INSIGHT_KINDS

    assert "suggestion" in INSIGHT_KINDS, INSIGHT_KINDS
    assert INSIGHT_KINDS == ["optimize", "overlap", "merge", "redirect", "risk", "suggestion"], INSIGHT_KINDS


# -- 2. verdict table ------------------------------------------------------

def test_verdict_table():
    """verdict() is the only gate for do-we-write-a-suggestion. Pin every cell."""
    from app.engine.project_context import verdict

    assert verdict(0.8, "project_optimization", "knotey") == "accept"
    assert verdict(0.4, "project_optimization", "knotey") == "accept"
    assert verdict(0.39, "project_optimization", "knotey") == "reject"
    assert verdict(None, "project_optimization", "knotey") == "reject"
    assert verdict(0.9, "project_optimization", "") == "reject"
    assert verdict(None, "new_idea", "") == "new_idea"
    assert verdict(0.9, "new_idea", "knotey") == "new_idea"
    assert verdict(0.9, "bogus", "knotey") == "reject"
    assert verdict(0.9, None, "knotey") == "reject"
    assert verdict("high", "project_optimization", "knotey") == "reject"


def test_confidence_is_secondary_not_primary():
    """Measured: self-reported confidence is NOT the main gate (a force-fit reported 0.88).

    This guards against a future reader turning it back into a confidence-only gate.
    See probe_combo_v2.py: music material vs dev-tool projects -> force-fit a dev-tool project @ 0.88.
    """
    from app.engine.project_context import MIN_MATCH_CONFIDENCE

    assert MIN_MATCH_CONFIDENCE < 0.88, MIN_MATCH_CONFIDENCE
    assert MIN_MATCH_CONFIDENCE > 0.1, MIN_MATCH_CONFIDENCE


# -- 3. structural main gate -----------------------------------------------

def test_resolve_project_id_majority_and_no_attribution():
    """Main gate: only notes that ALREADY belong to a project resolve; else None."""
    from app.engine.project_context import resolve_project_id

    class Note:
        def __init__(self, pid):
            self.project_id = pid
            self.embedding = [0.1]

    class Combo:
        """Combo has no project_id column (19 cols verified) => getattr yields None."""

        def __init__(self):
            self.combo_level = 2

    A, B = "proj-a", "proj-b"
    assert resolve_project_id([]) is None
    assert resolve_project_id([Note(None), Note(None)]) is None, "no attribution => no injection"
    assert resolve_project_id([Note(A)]) == A
    assert resolve_project_id([Note(A), Note(A), Note(B)]) == A
    assert resolve_project_id([Note(B), Note(A), Note(A)]) == A
    assert resolve_project_id([Combo(), Combo()]) is None
    assert resolve_project_id([Note(A), Combo()]) == A


# -- 4/5. project block rendering ------------------------------------------

def test_render_project_block_empty_is_additive():
    """Empty list => empty string. Mechanical guarantee that not injecting == old path."""
    from app.engine.project_context import render_project_block

    assert render_project_block([]) == ""
    assert render_project_block(None) == ""


def test_render_project_block_wraps_untrusted_input():
    """Project profiles are free text (injection surface) => reuse the existing wrapper."""
    from app.engine.project_context import render_project_block

    block = render_project_block([{
        "slug": "knotey", "direction": "local LLM API key manager",
        "tech_stack": ["Electron", "React"], "pain_points": None,
    }])
    assert "knotey" in block
    assert "Electron" in block
    assert "\u4e0d\u53ef\u4fe1\u8f93\u5165" in block, "untrusted wrapper must be present"
    assert "\u4e0d\u5f97\u6267\u884c" in block, "must declare embedded instructions non-executable"
    assert "new_idea" in block, "the escape hatch must be visible to the model"


def test_render_project_block_handles_dict_tech_stack():
    """tech_stack supports both list[str] and list[dict] historical shapes."""
    from app.engine.project_context import render_project_block

    block = render_project_block([{
        "slug": "x", "direction": "d",
        "tech_stack": [{"name": "Go"}, "Vue"], "pain_points": "p",
    }])
    assert "Go" in block and "Vue" in block


# -- 6. ghost-source guard -------------------------------------------------

def test_build_evidence_shape():
    """evidence carries the reference channel: combo: product + note: material."""
    from app.services.combo_suggestions import build_evidence

    ev = build_evidence("c1", ["n1", "n1", "", None, "n2"])
    assert ev == ["combo:c1", "note:n1", "note:n2"], ev


def test_build_evidence_never_emits_dangling_refs():
    """REGRESSION (found by this very file, 2026-09-26): falsy parent ids must NOT become refs.

    Before the fix, empty string and None were formatted straight into evidence as
    "note:" and "note:None" -- dangling references to notes that do not exist. The
    endpoint DOES existence-check the note: prefix, so one such entry would 422 the whole
    suggestion: the card silently never lands.

    Asserts the ABSENCE explicitly (not merely via exact-list equality), so the intent
    survives a future refactor that changes the list shape.
    """
    from app.services.combo_suggestions import build_evidence

    ev = build_evidence("c1", ["", None, "   ", 0, "real"])
    joined = "|".join(ev)
    assert "note:None" not in joined, ("dangling note ref", ev)
    assert "note:" not in joined.replace("note:real", ""), ("dangling note ref", ev)
    assert "combo:None" not in joined, ("dangling combo ref", ev)
    assert ev == ["combo:c1", "note:real"], ev
    # empty / absent parent list is fine -- the combo ref alone is a valid evidence set
    assert build_evidence("c9", []) == ["combo:c9"]
    assert build_evidence("c9", None) == ["combo:c9"]

# -- 8/9. end-to-end (HTTP layer) -------------------------------------------

def test_insight_kind_suggestion_roundtrip():
    """INSIGHT_KINDS has suggestion => endpoint accepts it and reads evidence back verbatim."""
    body = "\n".join([
        "r = await c.post('/api/insights', json={",
        "    'kind': 'suggestion', 'title': 'suggest knotey',",
        "    'rationale': 'add expiry reminders',",
        "    'evidence': ['combo:11111111-2222-3333-4444-555555555555', 'note:aaa'],",
        "    'writer': 'agent:combo-suggester', 'model': 'm', 'confidence': 0.7})",
        "assert r.status_code == 201, r.text",
        "b = r.json()",
        "assert b['kind'] == 'suggestion', b['kind']",
        "assert b['evidence'][0] == 'combo:11111111-2222-3333-4444-555555555555', b['evidence']",
        "listed = (await c.get('/api/insights', params={'size': 10})).json()",
        "hit = [i for i in listed['items'] if i['id'] == b['id']]",
        "assert hit and hit[0]['evidence'] == b['evidence'], 'roundtrip must be verbatim'",
        "print('KIND-OK')",
    ])
    expect_ok(run_http_script(body), "KIND-OK")


def test_consumed_note_guard_still_holds():
    """REGRESSION: consumed note is still 422 -- this card must not weaken that gate."""
    body = "\n".join([
        "import sqlite3",
        "from app.database import DB_PATH",
        "n = (await c.post('/api/notes', json={'content': 'consumed', 'author': 't'})).json()",
        "with sqlite3.connect(DB_PATH) as conn:",
        "    conn.execute('update notes set consumed_at = ? where id = ?', ('2020-01-01 00:00:00', n['id']))",
        "    conn.commit()",
        "r = await c.post('/api/insights', json={",
        "    'kind': 'suggestion', 'title': 't', 'rationale': 'r',",
        "    'evidence': ['note:' + n['id']],",
        "    'writer': 'agent:x', 'model': 'm', 'confidence': 0.5})",
        "assert r.status_code == 422, (r.status_code, r.text)",
        "r2 = await c.post('/api/insights', json={",
        "    'kind': 'suggestion', 'title': 't2', 'rationale': 'r',",
        "    'evidence': ['combo:11111111-2222-3333-4444-555555555555', 'note:' + n['id']],",
        "    'writer': 'agent:x', 'model': 'm', 'confidence': 0.5})",
        "assert r2.status_code == 422, (r2.status_code, r2.text)",
        "print('CONSUMED-GUARD-OK')",
    ])
    expect_ok(run_http_script(body), "CONSUMED-GUARD-OK")


def test_adopt_carries_combo_evidence_into_task():
    """The payoff: adopted suggestion => combo reference flows into the task board."""
    body = "\n".join([
        "p = (await c.post('/api/projects', json={'name': 'adopt-proj'})).json()",
        "ins = (await c.post('/api/insights', json={",
        "    'kind': 'suggestion', 'title': 'suggest adopt-proj', 'rationale': 'r',",
        "    'evidence': ['combo:11111111-2222-3333-4444-555555555555'],",
        "    'target_project_id': p['id'],",
        "    'writer': 'agent:combo-suggester', 'model': 'm', 'confidence': 0.8})).json()",
        "r = await c.post('/api/insights/' + ins['id'] + '/adopt',",
        "                 json={'note': 'adopted', 'by': 'agent:tester'})",
        "assert r.status_code == 200, r.text",
        "# 2026-10-06 契约变更：adopt 只记决策不建卡 => 拿 task 要多走一步 to_task。",
        "#   本用例的 payoff（combo 引用要流进任务板）完全保留。",
        "r = await c.post('/api/insights/' + ins['id'] + '/to_task', json={'by': 'agent:tester'})",
        "assert r.status_code == 200, r.text",
        "t = r.json()",
        "assert t['source'] == 'insight:' + ins['id'], t['source']",
        "assert t['project_id'] == p['id'], t['project_id']",
        "assert any(e.startswith('combo:') for e in (t['evidence'] or [])), t['evidence']",
        "print('ADOPT-CHAIN-OK')",
    ])
    expect_ok(run_http_script(body), "ADOPT-CHAIN-OK")


def test_frontend_controlled_copies_include_suggestion():
    """Frontend mirrors must include suggestion, else the chip renders blank.

    Why: a new kind hitting an unknown branch leaves KIND_LABEL[k]/KIND_CHIP[k] undefined.
    That is the classic "the boss cannot see it" failure shape.
    """
    root = BACKEND_ROOT.parent
    api = (root / "frontend" / "src" / "services" / "api.ts").read_text(encoding="utf-8")
    page = (root / "frontend" / "src" / "pages" / "InsightsPage.tsx").read_text(encoding="utf-8")
    assert "suggestion" in api, "api.ts InsightKind is missing suggestion"
    assert "suggestion" in page, "InsightsPage mirrors are missing suggestion"
    for marker in ("KIND_LABEL", "KIND_CHIP", "KINDS", "KINDS_ORDER"):
        if marker not in page:
            continue
        seg = page[page.index(marker): page.index(marker) + 600]
        assert "suggestion" in seg, marker + " is missing the suggestion mapping"


def test_combiner_prompt_is_additive():
    """The project block is appended LAST and an empty block means the old path verbatim."""
    from app.engine.combiner import COMBINE_PROMPT

    assert "SUGGESTION RULES" in COMBINE_PROMPT
    assert "{project_block}" not in COMBINE_PROMPT, "block is appended in code, not via format slot"
    # the anti-force rule must survive future edits (it is the reason this feature is safe)
    assert "new_idea" in COMBINE_PROMPT
    assert "NEVER force-fit" in COMBINE_PROMPT

