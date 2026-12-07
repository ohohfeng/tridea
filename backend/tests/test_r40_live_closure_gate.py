"""R40 · verify_live_closure.py 的判定逻辑测试（本地假服务，不依赖 8010）。

用 http.server 回放合成响应 ⇒ 12/12 PASS；注入坏态（health 无 capability /
preview 变 403 / 缺图注）⇒ 对应条 FAIL 且退出码 1。判据必须能失败。
"""
from __future__ import annotations
import json, subprocess, sys, threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "backend" / "scripts" / "verify_live_closure.py"
PY = sys.executable
NORMAL = "38d5ab53-a078-4f67-9bce-fdfc9a5576b4"
DENIED = "b2f29db0-1068-4e4f-ad59-7a33990dfa4d"
STATE = {"bad": None}
#: 与 app/services/file_scan.py 的 STALE_RUN_SECONDS 同值（夹具要造出「必 stale」的 run）。
#: 不 import 它：本测试按设计只依赖假服务 + 标准库，不拉 app.* 进进程。
STALE_RUN_SECONDS = 1800

def _payload(path: str):
    bad = STATE["bad"]
    if path == "/api/health":
        j = {"status": "ok", "app": "Tridea", "github_token_configured": False,
            "db": {"state": "ok", "why": "ok", "capability": "no-fd-proof"}}
        if bad == "health":
            j["db"].pop("capability")
        return 200, "application/json", json.dumps(j).encode()
    if path == "/":
        # bundle 名从真实 dist 取一个，保证 root_active_bundle_present 可过
        assets = ROOT / "frontend" / "dist" / "assets"
        js = next((p.name for p in assets.glob("index-*.js")), "index-X.js")
        return 200, "text/html", ("<script src=\"assets/" + js + "\"></script>").encode()
    if path.startswith("/api/files/search"):
        if "demo_ui_current" in path:
            items = [{"id": NORMAL, "rel_path": "agent-work/demo_ui_current.png"}]
        elif "apikey" in path:
            items = [{"id": DENIED, "rel_path": "agent-work/ui_v14_apikey.png"}]
        else:
            items = [{"id": NORMAL, "rel_path": "agent-work/demo_ui_current.png"}] * 4
        return 200, "application/json", json.dumps({"items": items}).encode()
    if path == "/api/files/" + NORMAL:
        j = {"id": NORMAL, "has_preview": True, "vision_status": "ok", "caption": "测试图注"}
        if bad == "caption":
            j.pop("caption")
        return 200, "application/json", json.dumps(j).encode()
    if path == "/api/files/" + NORMAL + "/preview":
        if bad == "preview":
            return 403, "application/json", b"{\"detail\":{\"error\":\"path_denied\"}}"
        return 200, "image/png", b"\x89PNG\r\n\x1a\nFAKE"
    if path == "/api/files/" + NORMAL + "/raw":
        return 415, "application/json", b"{\"readable\":false}"
    if path == "/api/files/" + DENIED:
        return 200, "application/json", json.dumps({"id": DENIED, "has_preview": False}).encode()
    if path == "/api/files/" + DENIED + "/preview":
        return 403, "application/json", b"{\"detail\":{\"error\":\"path_denied\"}}"
    if path.startswith("/api/files/runs"):
        # 卡 ec190ee7：夹具按 `normalize_run_view` 的**真实输出形状**构造（14 键，
        # 见 app/api/files.py 的 base + 归一分支），不再只回 2 键。
        #
        # 为什么必须补：闭环闸的 `runs_normalized` 判据已从「赌最近一条恰好是 stale」
        # 改成「正证归一逻辑正确 + 现役响应 14 键结构完整 + 重放一致」。只回
        # `{status, normalized}` 的残缺夹具会被如实判 FAIL —— 那是判据在防
        # 「服务返回残缺 run 却报绿」，不是假红。
        #
        # 这条 run 模拟**已归一的 stale running**，各字段与归一分支自洽：
        #   normalized=True      ⇒ 归一确实发生
        #   normalized_from      = "running"（归一**前**的原状态；闸按它重放）
        #   status="failed"       = 展示态（原 running 超时后归一为 failed）
        #   normalized_reason     非空，且与 error_message 同源（归一分支两者同值）
        #   started_at            取「当前 - (阈值+3600s)」⇒ age 恒大于阈值 ⇒ 必判 stale；
        #                         用相对值而非写死时刻，避免以后时间推进后夹具悄悄失真
        #   finished_at=None      = 该 run 从未完成（stale 的定义就是还在 running）
        #   display_finished_at 非空 = 归一分支用 now 兜底填的展示参考时刻
        stale_start = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            seconds=STALE_RUN_SECONDS + 3600)
        reason = f"stale: running > {STALE_RUN_SECONDS}s (process restart?)"
        run = {
            "id": "run-1",
            "status": "failed",
            "scanned_count": 0,
            "new_count": 0,
            "updated_count": 0,
            "skipped_links": 0,
            "error_message": reason,
            "started_at": stale_start.isoformat(),
            "finished_at": None,
            "normalized": True,
            "normalized_from": "running",
            "normalized_reason": reason,
            "display_finished_at": stale_start.isoformat(),
            "stale_seconds": STALE_RUN_SECONDS,
        }
        return 200, "application/json", json.dumps({"items": [run]}).encode()
    return 404, "application/json", b"{}"

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        code, ct, body = _payload(self.path)
        self.send_response(code)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a):
        pass

def _run(url, bad=None):
    STATE["bad"] = bad
    r = subprocess.run([PY, str(SCRIPT), "--url", url, "--json"], capture_output=True, text=True, timeout=30)
    return r.returncode, json.loads(r.stdout.strip())

def _serve():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, "http://127.0.0.1:" + str(srv.server_address[1])

def test_01_all_checks_pass_on_healthy_replay():
    srv, url = _serve()
    try:
        code, j = _run(url)
        assert code == 0 and j["failed"] == 0, j
        assert j["total"] == 12 and j["passed"] == 12
        assert len({row["name"] for row in j["results"]}) == 12
        assert any(row["name"] == "launcher_probe_shape" and row["ok"] for row in j["results"])
    finally:
        srv.shutdown()
        srv.server_close()

def test_02_bad_health_capability_is_red():
    srv, url = _serve()
    try:
        code, j = _run(url, bad="health")
        assert code == 1 and any(r["name"] == "health_200_capability" and not r["ok"] for r in j["results"]), j
    finally:
        srv.shutdown()
        srv.server_close()

def test_03_missing_caption_is_red():
    srv, url = _serve()
    try:
        code, j = _run(url, bad="caption")
        assert code == 1 and any(r["name"] == "normal_detail_caption" and not r["ok"] for r in j["results"]), j
    finally:
        srv.shutdown()
        srv.server_close()

def test_04_bad_preview_status_is_red():
    srv, url = _serve()
    try:
        code, j = _run(url, bad="preview")
        assert code == 1 and any(r["name"] == "normal_preview_bytes" and not r["ok"] for r in j["results"]), j
    finally:
        srv.shutdown()
        srv.server_close()
