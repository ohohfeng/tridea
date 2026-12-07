"""Public launcher resources and real helper source wiring; never launch the app."""
import ast
import logging
import os
from pathlib import Path
import re

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_public_resources_are_real_repo_relative_entrypoints():
    native = (ROOT / "启动tridea（原生）.vbs").read_text(encoding="utf-8-sig")
    container = (ROOT / "启动tridea（容器+挂件）.vbs").read_text(encoding="utf-8-sig")
    batch = (ROOT / "backend/run-native.bat").read_text(encoding="ascii")
    for source in (native, container):
        assert "WScript.ScriptFullName" in source
        assert "GetParentFolderName" in source
        assert not re.search(r"\b[A-Za-z]:[\\/]", source)
        assert "taskkill" not in source.lower() and "winmgmts" not in source.lower()
    assert 'cd /d "%~dp0"' in batch
    assert "%~dp0.venv\\Scripts\\python.exe" in batch
    assert "TRIDEA_PYTHON" in batch and "--port-free" in batch
    assert "from run_app import port_free_cli" in batch
    assert "uvicorn.run('app.main:app',host='127.0.0.1',port=int(os.environ.get('TRIDEA_PORT','8010')))" in batch
    assert "run_app.py" in native and "--health-probe live" in native and "--health-probe ready" in native
    assert "compose.yml" in container and "docker compose" in container
    assert "widget" in container and "electron" in container
    assert 'fso.FileExists(fso.BuildPath(widgetDir, "electron\\main.cjs"))' in container


def test_native_loader_only_forwards_a_config_path_without_loading_other_keys():
    source = (ROOT / "backend/run-native.bat").read_text(encoding="ascii")
    start = source.index("REM Pending-delete staging:")
    finish = source.index("\n:pending_delete_configured", start) + len("\n:pending_delete_configured")
    loader = source[start:finish]
    assert 'TRIDEA_PENDING_DELETE_ENV_FILE=' in loader
    assert '%~dp0..\\.env' in loader
    assert re.search(r'if (?:not )?defined TRIDEA_PENDING_DELETE_ENV_FILE', loader, re.I)
    assert "for /f" not in loader.lower(), "CMD must not parse or expand dotenv values"
    assert "call " not in loader.lower() and "UNRELATED" not in loader


def test_native_cleanup_failure_remains_a_blocker_at_all_probe_entries():
    source = (ROOT / "启动tridea（原生）.vbs").read_text(encoding="utf-8-sig")
    for entry in ("ProbeCommand", "ProbeHealth", "PortListening", "WaitReady"):
        body = re.search(r"Function " + entry + r"\([^\n]*\)(.*?)End Function", source, re.S).group(1)
        assert "probeCleanupFailed" in body, entry
    probe = re.search(r"Function ProbeCommand\([^\n]*\)(.*?)End Function", source, re.S).group(1)
    assert "exec.Terminate" in probe and "exec.Status" in probe
    assert "probeCleanupFailed = True" in probe
    assert 'WScript.Quit 1' in probe


@pytest.mark.parametrize("case", ["absolute_file", "missing_file", "empty_path", "relative_path",
                                  "inherited", "inherited_empty", "missing_key", "prefix_key"])
def test_single_key_configuration_retains_empty_priority_and_fail_closed_paths(tmp_path, monkeypatch, case, capsys):
    source = ROOT / "backend/app/services/file_executor.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    node = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                and node.name == "_pending_delete_configuration")
    default = str(tmp_path / "default-pending")
    configured = str(tmp_path / "file selected")
    namespace = {"os": os, "logger": logging.getLogger("synthetic-pending-loader"),
                 "_PENDING_DELETE_ENV": "TRIDEA_PENDING_DELETE_DIR", "_DEFAULT_PENDING_DELETE_DIR": default}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"), namespace)
    env_file = tmp_path / "synthetic.env"
    key = "TRIDEA_PENDING_DELETE_DIR"
    if case in {"missing_key", "prefix_key"}:
        key = "OTHER" if case == "missing_key" else key + "_OLD"
    env_file.write_text("UNRELATED_SETTING=discard-me\n" + f"{key}={configured}\n", encoding="utf-8")
    monkeypatch.delenv("TRIDEA_PENDING_DELETE_DIR", raising=False)
    monkeypatch.setenv("TRIDEA_PENDING_DELETE_ENV_FILE", str(env_file))
    expected = configured
    if case == "missing_file":
        monkeypatch.setenv("TRIDEA_PENDING_DELETE_ENV_FILE", str(tmp_path / "not-present.env"))
        expected = default
    elif case in {"empty_path", "relative_path"}:
        monkeypatch.setenv("TRIDEA_PENDING_DELETE_ENV_FILE", "" if case == "empty_path" else "relative.env")
        expected = ""
    elif case in {"inherited", "inherited_empty"}:
        expected = str(tmp_path / "environment selected") if case == "inherited" else ""
        monkeypatch.setenv("TRIDEA_PENDING_DELETE_DIR", expected)
    elif case in {"missing_key", "prefix_key"}:
        expected = default
    assert namespace["_pending_delete_configuration"]() == expected
    captured = capsys.readouterr()
    assert "discard-me" not in captured.out + captured.err
