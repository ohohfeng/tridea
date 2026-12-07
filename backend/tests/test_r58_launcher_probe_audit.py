"""R58 · 全时域判活审计（仓内启动器部分）：结构化记录判活契约。

本测试只核：
  ① 原生启动器调用共享 ``run_app.py --health-probe`` JSON 解析器；
  ② 容器挂件使用 PowerShell ``ConvertFrom-Json`` 检查 /api/health/ready 的结构字段；
  ③ 强判活调用方仍在，外部监控保持 INCONCLUSIVE。

历史仅看 HTTP 200 的形状仍作为诊断事实，但不能让第 12 条通过。所有变异
都写入 tmp_path 副本或通过参数注入，不改用户 VBS、网关或生产源文件。
"""
from __future__ import annotations
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NATIVE = ROOT / "启动tridea（原生）.vbs"
CONTAINER = ROOT / "启动tridea（容器+挂件）.vbs"
GATE = ROOT / "backend" / "scripts" / "verify_live_closure.py"
RUN_APP = ROOT / "backend" / "run_app.py"
DEPLOY = ROOT / "backend" / "scripts" / "verify_native_deploy.py"

def test_01_launchers_use_structural_probes():
    n = NATIVE.read_text(encoding="utf-8", errors="replace").lower()
    c = CONTAINER.read_text(encoding="utf-8", errors="replace").lower()
    assert "run_app.py" in n and "--health-probe live" in n and "--health-probe ready" in n
    assert "--timeout" in n
    assert all(marker in c for marker in (
        "powershell.exe -noprofile -noninteractive -command", "convertfrom-json",
        "convertfrom-json", "/api/health/ready", "$response.statuscode -eq",
        "responsecontentread", "cancellationtokensource",
        "$j -is [system.management.automation.pscustomobject]",
        "$j.app -is [string]", "$j.app -ceq 'tridea'",
        "$j.status -is [string]", "$j.status -ceq 'ok'",
        "$j.ready -is [bool]", "$j.ready -eq $true",
        "$j.db -is [system.management.automation.pscustomobject]",
        "$j.db.state -is [string]", "$j.db.state -ceq 'ok'",
    ))
    assert "new regexp" not in n and "new regexp" not in c
    gate = GATE.read_text(encoding="utf-8")
    assert "launcher_probe_shape" in gate, "structural probes must be registered in the closure gate"

def test_02_strong_probes_still_present():
    r = RUN_APP.read_text(encoding="utf-8").lower()
    d = DEPLOY.read_text(encoding="utf-8")
    g = GATE.read_text(encoding="utf-8")
    assert all(marker in r for marker in (
        "def health_response_result", 'elif app_name != "tridea"',
        'elif status_code != 200 or status != "ok"', "readiness is not true",
        'db_state != "ok"', "alive is not true", "asyncio.timeout",
        "trust_env=false", "json.dumps", '"db_state"', '"error"',
    )), "shared Python health probe lost structural checks"
    assert all(marker in d for marker in ("required.issubset", "status != db_state", "db_state not in")), "deploy strong probe lost"
    assert "health_200_capability" in g, "closure strong probe lost"


def test_03_gate_records_structural_shapes_and_inconclusive_external_phase():
    g = GATE.read_text(encoding="utf-8")
    assert "real_known_proof" in g, "gate must classify recognized structural proof"
    assert "only_http_200" in g, "gate must retain weak legacy diagnostic"
    assert "changed_re_audit" in g, "gate must expose unknown/changed source"
    assert "external_monitor" in g and "INCONCLUSIVE" in g, "must not claim full-domain audit done"

def _gate_check(*, source_paths=None, external_monitor="INCONCLUSIVE"):
    """Run only the zero-network source classifier, with optional isolated copies."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("vlc", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._launcher_probe_shape(source_paths=source_paths, external_monitor=external_monitor)


def _structural_sources(tmp_path):
    """Copy the real launcher bytes to isolation; never synthesize marker lists."""
    import shutil
    native = tmp_path / "native.vbs"
    container = tmp_path / "container.vbs"
    shutil.copyfile(NATIVE, native)
    shutil.copyfile(CONTAINER, container)
    return {"launcher_native": native, "launcher_container": container}


def test_04_gate_fails_if_native_structural_marker_is_removed(tmp_path):
    """Mutation stays in a temporary copy; the actual launcher is read-only."""
    sources = _structural_sources(tmp_path)
    assert _gate_check(source_paths=sources)["ok"] is True
    original = sources["launcher_native"].read_bytes()
    marker = b"--health-probe live"
    assert marker in original, "native shared-probe marker changed; re-audit the fixture"
    mutated = tmp_path / "native-mutated.vbs"
    mutated.write_bytes(original.replace(marker, b"--health-probe altered", 1))
    result = _gate_check(source_paths={**sources, "launcher_native": mutated})
    assert not result["ok"], "gate must reject a launcher after structural marker removal"
    assert "changed_re_audit" in result["detail"]


def test_05_gate_fails_when_external_phase_is_not_inconclusive(tmp_path):
    sources = _structural_sources(tmp_path)
    assert _gate_check(source_paths=sources)["ok"] is True
    result = _gate_check(source_paths=sources, external_monitor="done")
    assert not result["ok"], "gate must not claim full-domain audit done"


def test_07_legacy_http_200_only_shape_is_diagnostic_not_pass(tmp_path):
    native = tmp_path / "legacy-native.vbs"
    container = tmp_path / "legacy-container.vbs"
    native.write_text("If xhr.Status = 200 Then ProbeHealth = True", encoding="utf-8")
    container.write_text('If code = "200" Then ok = True', encoding="utf-8")
    result = _gate_check(source_paths={
        "launcher_native": native,
        "launcher_container": container,
    })
    assert not result["ok"], "legacy HTTP-200-only launchers must not pass"
    assert result["detail"].count("only_http_200") == 2, result["detail"]


def test_06_classifier_does_not_modify_launcher_or_gate_sources():
    """Source-only audit and its tests leave the user launchers untouched."""
    before = {p: p.read_bytes() for p in (NATIVE, CONTAINER, GATE)}
    _gate_check()
    after = {p: p.read_bytes() for p in (NATIVE, CONTAINER, GATE)}
    assert after == before, "source-only audit/test modified live source bytes"
