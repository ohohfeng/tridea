"""External documentation is scanned only after explicit configuration."""
import json
import sys

import pytest

from scripts import verify_doc_cli_commands as verify_docs


@pytest.fixture
def doc_roots(tmp_path, monkeypatch):
    root = tmp_path / "selected"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "commands.md").write_text("tridea task ls\n", encoding="utf-8")
    other = tmp_path / "unselected"
    (other / "docs").mkdir(parents=True)
    (other / "docs" / "wrong.md").write_text("tridea task forbidden\n", encoding="utf-8")
    monkeypatch.chdir(other)
    monkeypatch.delenv("TRIDEA_SKILL_ROOT", raising=False)
    monkeypatch.setattr(verify_docs, "_venv_python", lambda: "unused-python")
    monkeypatch.setattr(verify_docs, "_run_help", lambda *_: (0, "{ls,show}"))
    return root, other


@pytest.mark.parametrize("configured", [None, "", "   "])
def test_unconfigured_external_scan_is_disabled_without_cwd_fallback(doc_roots, monkeypatch, configured):
    root, other = doc_roots
    # Put a tempting command in the cwd itself as well as its docs/ directory.
    (other / "tempting.md").write_text("tridea task forbidden\n", encoding="utf-8")
    if configured is not None:
        monkeypatch.setenv("TRIDEA_SKILL_ROOT", configured)
    rc, report = verify_docs.verify(root=root, allow=set())
    assert rc == 0
    assert report["external_docs"] == {"status": "disabled", "scanned_docs": 0}
    assert report["scanned_docs"] == 1
    assert report["unknown_count"] == 0


def test_explicit_missing_root_is_reported_distinctly(doc_roots, monkeypatch):
    root, _ = doc_roots
    monkeypatch.setenv("TRIDEA_SKILL_ROOT", str(root / "missing"))
    rc, report = verify_docs.verify(root=root, allow=set())
    assert rc == 0
    assert report["external_docs"] == {"status": "missing", "scanned_docs": 0}
    assert report["scanned_docs"] == 1


def test_explicit_existing_external_root_is_scanned_and_can_fail(doc_roots, monkeypatch):
    root, other = doc_roots
    monkeypatch.setenv("TRIDEA_SKILL_ROOT", str(other / "docs"))
    rc, report = verify_docs.verify(root=root, allow=set())
    assert rc == 1
    assert report["external_docs"] == {"status": "scanned", "scanned_docs": 1}
    assert report["scanned_docs"] == 2
    assert report["unknown"][0]["cmd"] == "task forbidden"
    assert report["unknown"][0]["where"] == ["skill:wrong.md:1"]
    assert str(other) not in json.dumps(report)


def test_relative_explicit_external_root_uses_selected_root(doc_roots, monkeypatch):
    root, other = doc_roots
    (root / "extra").mkdir()
    (root / "extra" / "safe.md").write_text("tridea task show\n", encoding="utf-8")
    (other / "extra").mkdir()
    (other / "extra" / "wrong.md").write_text("tridea task forbidden\n", encoding="utf-8")
    monkeypatch.setenv("TRIDEA_SKILL_ROOT", "extra")
    rc, report = verify_docs.verify(root=root, allow=set())
    assert rc == 0
    assert report["external_docs"] == {"status": "scanned", "scanned_docs": 1}
    assert report["distinct_commands"] == 2


def test_empty_config_and_missing_repository_docs_cannot_pass(doc_roots, monkeypatch):
    root, _ = doc_roots
    monkeypatch.setenv("TRIDEA_SKILL_ROOT", "")
    rc, report = verify_docs.verify(root=root / "missing-repository", allow=set())
    assert rc == 2
    assert report["external_docs"]["status"] == "disabled"
    assert report["scanned_docs"] == 0


def test_cli_root_overrides_cwd_and_reports_external_state(doc_roots, monkeypatch, capsys):
    root, _ = doc_roots
    monkeypatch.setenv("TRIDEA_SKILL_ROOT", "")
    monkeypatch.setattr(sys, "argv", ["verify-docs", "--root", str(root), "--json"])
    assert verify_docs.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["external_docs"]["status"] == "disabled"
    assert report["scanned_docs"] == 1
    assert report["unknown_count"] == 0
