"""R64 · 现役闭环闸 detail 截断：机读消费方必须读得到第 12 条全部事实。

R63 独立 reviewer 发现 `str(detail)[:160]` 把 facts 截在 verify_live_clos，
external_monitor=INCONCLUSIVE 从 --json 里消失。本测试直接调 check() 断言。
"""
from __future__ import annotations
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "backend" / "scripts" / "verify_live_closure.py"

def _check(monkeypatch):
    spec = importlib.util.spec_from_file_location("vlc_r64", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class FakeResponse:
        status = 200
        headers = {}

        def __init__(self, path):
            self.path = path

        def read(self):
            if self.path == "/api/health":
                return (b'{"status":"ok","app":"Tridea","github_token_configured":false,'
                        b'"db":{"state":"ok","capability":"no-fd-proof"}}')
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, *args, **kwargs):
        from urllib.parse import urlsplit
        return FakeResponse(urlsplit(req.full_url).path)

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return mod.check("http://synthetic.invalid")

def _item(rows, name):
    return [r for r in rows if r["name"] == name][0]

def test_01_item12_detail_exposes_all_fact_keys(monkeypatch):
    r = _item(_check(monkeypatch), "launcher_probe_shape")
    d = r["detail"]
    for key in ("external_monitor", "INCONCLUSIVE", "real_known_proof",
                "shared_python_json", "powershell_convertfrom_json",
                "verify_live_closure", "verify_native_deploy"):
        assert key in d, (key, len(d), d)
    assert len(d) <= 400, ("detail must stay bounded", len(d))


def test_02_no_item_is_clipped_at_exactly_160(monkeypatch):
    """The audit detail remains bounded but no longer truncates at byte 160."""
    r = _item(_check(monkeypatch), "launcher_probe_shape")
    assert not (len(r["detail"]) == 160 and r["detail"].endswith("verify_live_clos")), r["detail"]

def test_03_add_still_bounds_detail(monkeypatch):
    """放宽不等于取消边界：超长 detail 仍被夹住，且仍是 str（契约形状不变）。"""
    spec = importlib.util.spec_from_file_location("vlc_r64_b", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    src = GATE.read_text(encoding="utf-8")
    assert "[:400]" in src, "add() must still bound detail"
    assert isinstance(_item(_check(monkeypatch), "health_200_capability")["detail"], str)
