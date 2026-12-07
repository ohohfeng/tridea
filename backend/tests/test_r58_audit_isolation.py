"""R58 启动器审计测试的**隔离性**（卡 eeb37701）。

## 这套测试防的是什么（2026-11-17 前必然失败）

`test_r58_launcher_probe_audit.py::test_04` previously depended on a live service:

    _gate_check() → verify_live_closure.check(<service URL>)

The test now invokes the source-only classifier directly, and the HTTP contrast
uses a synthetic hostname with `urlopen` patched. No live gateway URL is read.

## 判据设计（必须能失败）

把服务地址指到一个**必然不可达**的端口（`127.0.0.1:9`，discard 端口，几乎不会被监听），
然后调用启动器审计的取数路径：

- 修复前：`check()` 抛 `URLError` ⇒ 本测试红；
- 修复后：仍能取到 `launcher_probe_shape` 这一条（因为它只读源文件），
  且必须断言**它不依赖 HTTP 结果** —— 这正是 `_launcher_probe_shape()` 存在的前提。

⚠️ 注意：不能只断言「不抛异常」。真正的判据是「第 12 条的内容与 HTTP 无关」，
所以要拿一条**已知会被 HTTP 影响的项**（如 `health_200_capability`）做对照：
在服务不可达时它应该是 `ok=False`（而不是让整个函数崩掉）。
"""

from __future__ import annotations

import importlib.util
import socket
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
GATE = BACKEND_ROOT / "scripts" / "verify_live_closure.py"

#: 必然不可达的端口（RFC 863 discard，几乎不会有服务监听）
DEAD_URL = "http://127.0.0.1:9"


def _load_gate():
    spec = importlib.util.spec_from_file_location("vlc_isolation", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _port_is_dead() -> bool:
    """确认 127.0.0.1:9 真的不可达（否则本文件的前提不成立）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", 9)) != 0


def test_precondition_dead_port_is_actually_dead():
    """前提守卫：127.0.0.1:9 必须不可达。

    若这台机器上真有机密服务监听 9 端口，本文件的「不可达」前提就破了 ——
    那时应换端口而不是让断言静默变弱。
    """
    assert _port_is_dead(), "127.0.0.1:9 竟然可达 —— 请换一个不可达端口再跑本文件"


# ── 核心判据 1：第 12 条取数不得依赖 HTTP ───────────────────────────────────

def test_launcher_probe_shape_available_without_server():
    """服务不可达时，`launcher_probe_shape` 仍必须能取到且内容正确。

    修复前：`check()` 首行 `_get` 抛 `URLError` ⇒ 用例红。
    修复后：存在独立的 `_launcher_probe_shape()`（只读源文件）⇒ 取得到。
    """
    mod = _load_gate()
    assert hasattr(mod, "_launcher_probe_shape"), (
        "缺少 _launcher_probe_shape()：第 12 条仍绑在 check() 里，"
        "而 check() 会发 HTTP ⇒ 服务离线时测试必然假红（卡 eeb37701）"
    )
    r = mod._launcher_probe_shape()
    assert r["name"] == "launcher_probe_shape", f"名称不对：{r['name']!r}"
    assert r["ok"] is True, (
        f"现役源文件未被改动时第 12 条应为 ok=True，实际 {r['ok']} detail={r['detail']!r}"
    )
    # 内容必须与 HTTP 无关：facts 里 5 个启动器/探针键 + INCONCLUSIVE
    detail = r["detail"]
    for key in ("launcher_native", "launcher_container", "run_app",
                "verify_native_deploy", "verify_live_closure", "external_monitor"):
        assert key in detail, f"detail 缺键 {key}：{detail!r}"


# ── 核心判据 2：check() 本身也必须优雅降级（不是崩）─────────────────────────

def test_check_degrades_gracefully_when_server_unreachable():
    """`check()` 在服务不可达时**不得抛异常**，应返回带 ok=False 的项。

    这是比修测试更根本的修法：`check()` 是部署闸，连不上时应该报
    「connect failed」而不是崩掉（崩掉会让调用方拿不到任何诊断）。
    修复前：抛 `URLError` ⇒ 本用例红。
    """
    mod = _load_gate()
    results = mod.check(DEAD_URL)          # 不得抛
    assert isinstance(results, list) and results, "check() 应返回非空列表"
    names = {r["name"] for r in results}
    assert "health_200_capability" in names, (
        f"服务不可达时仍应给出 health 项（ok=False），实际项：{sorted(names)}"
    )
    health = next(r for r in results if r["name"] == "health_200_capability")
    assert health["ok"] is False, f"连不上时 health 项必须 ok=False，实际 {health!r}"
    # 第 12 条与 HTTP 无关 ⇒ 服务离线时仍应 ok=True（它只看仓内源文件）
    shape = next((r for r in results if r["name"] == "launcher_probe_shape"), None)
    assert shape is not None, "check() 结果里必须仍有 launcher_probe_shape"
    assert shape["ok"] is True, (
        f"第 12 条只看仓内源文件，服务离线不该影响它，实际 ok={shape['ok']} "
        f"detail={shape['detail']!r}"
    )


# ── 核心判据 3：单调用方（test_04 的取数路径）不再触网 ─────────────────────

def test_gate_check_helper_does_not_touch_network(monkeypatch):
    """测试文件里的 `_gate_check()` 必须**零 HTTP**。

    这一条直接钉住「测试不该依赖生产服务」这个契约。

    ## 判据演化史（两版都不能用的原因，别再踩）

    - **v1「服务离线 + `_get` 打桩必炸」⇒ 判别力为零**：服务离线时 `check()` 走
      unreachable 兜底分支，**根本不调用 `_get`**，所以把 `_gate_check()` 改回
      「调 check()」照样绿。
    - **v2「patch `gate_mod._get` + 断言 calls==0」⇒ 也无效**：`_gate_check()`
      内部用 `spec_from_file_location` **重新加载** GATE 模块，得到的是**新模块实例**，
      patch 旧实例的 `_get` 影响不到它。

    ## v3（本实现）：patch 最底层的 `urllib.request.urlopen`

    无论模块被重新加载多少次、调用链怎么绕，只要真的发 HTTP，就必然经过
    `urllib.request.urlopen`。桩返回「服务在线」的合法响应，让 `check()` 走
    **完整主路径**（而非降级分支），从而真正检验「会不会触网」。
    """
    import sys
    import urllib.request

    sys.path.insert(0, str(BACKEND_ROOT / "tests"))
    calls = {"n": 0}

    class _FakeResp:
        """最小可用的 urlopen 响应桩（够 check() 解析 /api/health 等）。"""

        def __init__(self, path):
            self.status = 200
            self.headers = {}
            if path == "/api/health":
                self._body = (
                    b'{"status":"ok","app":"Tridea","github_token_configured":false,'
                    b'"db":{"state":"ok","capability":"no-fd-proof"}}'
                )
            else:
                self._body = b"{}"

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    real_urlopen = urllib.request.urlopen

    def counting_urlopen(req, *a, **kw):
        calls["n"] += 1
        url = req.full_url if hasattr(req, "full_url") else str(req)
        path = url.split("://", 1)[-1].split("/", 1)[-1]
        path = "/" + path if path else "/"
        return _FakeResp(path)

    try:
        monkeypatch.setattr(urllib.request, "urlopen", counting_urlopen)

        mod_path = BACKEND_ROOT / "tests" / "test_r58_launcher_probe_audit.py"
        spec = importlib.util.spec_from_file_location("r58_audit_v3", mod_path)
        audit = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(audit)

        r = audit._gate_check()
        assert r["name"] == "launcher_probe_shape"
        assert calls["n"] == 0, (
            f"_gate_check() 发了 {calls['n']} 次 HTTP —— 测试仍依赖生产服务；"
            f"应直接调 _launcher_probe_shape()（零 HTTP）"
        )

        # 对照：确认桩本身有效（check() 走一遍必然计数 > 0，否则上面的 0 是假绿）
        gate_mod = _load_gate()
        before = calls["n"]
        gate_mod.check("http://synthetic.invalid")
        assert calls["n"] > before, (
            "对照组失败：check() 应当触发 urlopen 调用，但计数没涨 —— "
            "说明桩没生效，'calls==0' 是假绿"
        )
    finally:
        monkeypatch.setattr(urllib.request, "urlopen", real_urlopen)
        sys.path.remove(str(BACKEND_ROOT / "tests"))
