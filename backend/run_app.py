"""Desktop entry point: FastAPI + PyWebView single-file app."""
import os
import sys
import time
import traceback
import threading
from pathlib import Path

def log(msg: str):
    from app.config import default_data_dir

    log_file = default_data_dir() / "logs" / "tridea_debug.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")


def get_frontend_dist():
    if getattr(sys, "frozen", False):
        base = Path(sys._MEIPASS)
    else:
        base = Path(__file__).resolve().parent.parent / "frontend"
    for name in ("dist", "frontend_dist"):
        p = base / name
        if p.is_dir():
            return str(p)
    return None


def health_response_result(status_code: int, payload, *, ready: bool) -> dict:
    check = "ready" if ready else "live"
    obj = payload if isinstance(payload, dict) else {}
    app_name = obj.get("app")
    status = obj.get("status")
    alive = obj.get("alive") if isinstance(obj.get("alive"), bool) else None
    readiness = obj.get("ready") if isinstance(obj.get("ready"), bool) else None
    db = obj.get("db")
    db_state = db.get("state") if isinstance(db, dict) and isinstance(db.get("state"), str) else None
    error = None
    if not isinstance(payload, dict):
        error = "invalid_json_object"
    elif app_name != "Tridea":
        error = "app_identity_mismatch"
    elif status_code != 200 or status != "ok":
        error = "http_or_status_mismatch"
    elif ready and (readiness is not True or db_state != "ok"):
        error = "readiness_mismatch"
    elif not ready and alive is not True:
        error = "liveness_mismatch"
    ok = error is None
    return {"ok": ok, "check": check, "app": app_name if isinstance(app_name, str) else None,
            "status": status if isinstance(status, str) else None, "alive": alive,
            "ready": readiness, "db_state": db_state, "error": error}


def probe_backend_result(url: str, *, ready: bool, timeout: float = 2.0, transport=None) -> tuple[bool, dict]:
    """One strict health probe; total HTTP/JSON work is bounded by asyncio.timeout."""
    import asyncio
    import httpx

    budget = max(0.001, min(2.0, timeout))

    async def request():
        async with asyncio.timeout(budget):
            async with httpx.AsyncClient(trust_env=False, timeout=budget, transport=transport) as client:
                response = await client.get(url)
                try:
                    payload = response.json()
                except (ValueError, TypeError):
                    payload = None
                return health_response_result(response.status_code, payload, ready=ready)

    try:
        result = asyncio.run(request())
        return result["ok"], result
    except Exception as exc:
        result = health_response_result(0, None, ready=ready)
        result["error"] = type(exc).__name__
        return False, result


def probe_backend(url: str, *, ready: bool, timeout: float = 2.0) -> tuple[bool, str]:
    """One request has a strict two-second ceiling including body receipt and parsing."""
    ok, result = probe_backend_result(url, ready=ready, timeout=timeout)
    if ok:
        return True, "Tridea ready" if ready else "Tridea identity"
    return False, result["error"] or "health_contract_mismatch"


def health_probe_cli() -> int:
    """Shared structural health check used by the VBS launchers."""
    import argparse
    import json
    parser = argparse.ArgumentParser()
    parser.add_argument("--health-probe", choices=("live", "ready"), required=True)
    parser.add_argument("url")
    parser.add_argument("--timeout", type=float, default=2.0)
    args = parser.parse_args(sys.argv[1:])
    ok, result = probe_backend_result(args.url, ready=args.health_probe == "ready", timeout=args.timeout)
    if sys.stdout is not None:  # pythonw may have no stdout; the exit code is authoritative.
        print(json.dumps(result, separators=(",", ":"), ensure_ascii=False))
    return 0 if ok else 1


def port_free_cli() -> int:
    """Read-only native-launch precheck: only an exclusive loopback bind is free."""
    import argparse
    import socket
    parser = argparse.ArgumentParser()
    parser.add_argument("--port-free", type=int, required=True)
    args = parser.parse_args(sys.argv[1:])
    if not 1 <= args.port_free <= 65535:
        return 1
    try:
        with socket.socket() as probe:
            if sys.platform == "win32":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(("127.0.0.1", args.port_free))
        return 0
    except OSError:
        return 1


def wait_for_server(url: str, timeout: float = 90.0, *, deadline: float | None = None):
    deadline = deadline if deadline is not None else time.monotonic() + min(90.0, timeout)
    last = "no response"
    while (remaining := deadline - time.monotonic()) > 0:
        ok, last = probe_backend(url, ready=True, timeout=min(2.0, remaining))
        if ok:
            return
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.5, remaining))
    raise RuntimeError(f"Tridea backend failed to start or DB not live: {last}")


def ensure_server(base_url: str, start_server, timeout: float = 90.0):
    """已有 Tridea（包括未就绪的实例）只等待，不再起第二个 scheduler。"""
    import socket
    from urllib.parse import urlsplit
    deadline = time.monotonic() + min(90.0, timeout)
    identity, _ = probe_backend(base_url + "/api/health/live", ready=False, timeout=min(2.0, timeout))
    if not identity:
        target = urlsplit(base_url)
        with socket.socket() as connection:
            connection.settimeout(max(0.001, min(2.0, deadline - time.monotonic())))
            occupied = connection.connect_ex((target.hostname, target.port or 80)) == 0
        if occupied:
            raise RuntimeError("Backend port is occupied but Tridea identity is unconfirmed")
        if time.monotonic() >= deadline:
            raise RuntimeError("Backend startup deadline expired")
        start_server()
    wait_for_server(base_url + "/api/health/ready", deadline=deadline)


class DesktopApi:
    def __init__(self):
        self.window = None

    def save_markdown(self, filename: str, content: str):
        try:
            paths = self.window.create_file_dialog(
                30,
                save_filename=filename,
                file_types=("Markdown files (*.md)",),
            )
            if not paths:
                return {"success": False}
            path = Path(paths[0])
            path.write_text(content, encoding="utf-8")
            return {"success": True, "path": str(path)}
        except Exception as exc:
            return {"success": False, "error": str(exc)}


def run_server():
    try:
        import uvicorn
        # Disable default logging config that colors log output
        # (breaks when exe is built with console=False and sys.stderr is None)
        uvicorn.run(
            "app.main:app",
            host="127.0.0.1",
            port=8010,
            log_level="info",
            use_colors=False,
            log_config=None,
        )
    except Exception as e:
        log("SERVER THREAD ERROR: " + traceback.format_exc())


if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "--health-probe":
    raise SystemExit(health_probe_cli())


if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "--port-free":
    raise SystemExit(port_free_cli())


if __name__ == "__main__":
    try:
        dist = get_frontend_dist()
        if dist:
            os.environ["TRIDEA_FRONTEND_DIST"] = dist
            log(f"Frontend dist: {dist}")
        else:
            raise RuntimeError("Frontend dist not found")

        log("Starting or reusing Tridea backend...")
        ensure_server("http://127.0.0.1:8010", lambda: threading.Thread(target=run_server, daemon=True).start())
        log("Server is ready")

        log("Loading pywebview...")
        import webview
        log(f"pywebview loaded, creating window...")
        desktop_api = DesktopApi()
        window = webview.create_window("Tridea", "http://127.0.0.1:8010", width=1200, height=800, js_api=desktop_api)
        desktop_api.window = window
        log(f"Window object: {window}")
        log("Starting GUI loop...")
        webview.start()
        log("GUI loop exited")
    except Exception:
        log("FATAL ERROR:\n" + traceback.format_exc())
