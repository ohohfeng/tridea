"""SPA 回退：前端路由子页深链接不再 404（既有缺口修复，随 T-52 一起部署）。

背景：原先 main.py 把 StaticFiles 挂在 "/"（html=True），未知路径不回落 ⇒ /inbox、/tasks、
/legacy 刷新或直链一律 404 JSON（线上同现象）。本测试锁定修好后的行为：
1. 前端路由子页（/inbox /tasks /legacy）回 200 + index.html（含标记串）；
2. 真实静态文件（dist 根的 app-icon.png、/assets/app.js）回文件本体，不被回退吞掉；
3. 未匹配的 /api/* 仍是 404 且为 JSON（不能吞掉 API 的错误语义）；
4. 目录穿越（/%2e%2e/secret.txt）不得读到 dist 之外的文件。
"""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from _subproc_harness import MARKER_CLI, assert_cli_ok  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
MARKER = "T52-SPA-FALLBACK-MARKER"


def _health_is_live(body: str) -> bool:
    """R38: 与 run_app.wait_for_server / verify_native_deploy.check_health 同口径。

    body 子串 "ok" 不是活性证明：status=unknown 但 quick_check="ok" 的坏态也会含 ok。
    """
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return False
    if not isinstance(payload, dict):
        return False
    if not {"status", "app", "db", "github_token_configured"}.issubset(payload):
        return False
    if payload.get("app") != "Tridea" or payload.get("status") != "ok":
        return False
    db = payload.get("db") or {}
    return isinstance(db, dict) and db.get("state") == "ok"


def test_no_body_substring_liveness_left():
    """R38: 防止后人把 "ok" in body 弱判据又加回来（能失败）。"""
    src = Path(__file__).read_text(encoding="utf-8")
    banned = '"ok" in ' + 'out["/api/health"]["body"]'  # 拼接构造，避免读到自身字面量恒红
    assert banned not in src
    assert '_health_is_live(out["/api/health"]["body"])' in src

def test_weak_ok_substring_is_not_liveness_proof():
    """R38 反例：body 含 "ok" 但活性未知 ⇒ 强判据必须判 False（弱断言会误绿）。"""
    bad = json.dumps({
        "status": "unknown", "app": "Tridea", "github_token_configured": False,
        "db": {"state": "unknown", "why": "进程尚未持有 db fd", "quick_check": "ok"},
    })
    assert "ok" in bad, "fixture must contain the weak substring"
    assert _health_is_live(bad) is False, "body-substring liveness must be rejected"
    good = json.dumps({
        "status": "ok", "app": "Tridea", "github_token_configured": False,
        "db": {"state": "ok", "why": "ok", "quick_check": "ok"},
    })
    assert _health_is_live(good) is True
    # 专用反例：只让 status 核对失败（db.state 仍是 ok），删掉 status 核对必误绿。
    bad_status_only = json.dumps({
        "status": "unknown", "app": "Tridea", "github_token_configured": False,
        "db": {"state": "ok", "why": "ok", "quick_check": "ok"},
    })
    assert _health_is_live(bad_status_only) is False, "status!=ok must be rejected even when db.state=ok"

def _run(dist: Path, db: Path):
    script = textwrap.dedent(
        """
        import asyncio, json, sys
        sys.path.insert(0, r'%s')
        import app.models
        from app.database import init_db, engine
        import httpx
        PATHS = ["/", "/inbox", "/tasks", "/legacy", "/app-icon.png", "/assets/app.js", "/api/health", "/api/nope", "/%%2e%%2e/secret.txt"]
        async def main():
            await init_db()
            from app.main import app, _health_probe
            _health_probe._initialized = True
            _health_probe.refresh()
            transport = httpx.ASGITransport(app=app)
            out = {}
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
                for p in PATHS:
                    r = await c.get(p)
                    body = r.text if p == "/api/health" else r.text[:300]
                    out[p] = {"status": r.status_code, "ct": r.headers.get("content-type", ""), "body": body}
            await engine.dispose()
            print("JSONSTART" + json.dumps(out))
        asyncio.run(main())
        print("__CLI_DONE__")
        """
    ) % (BACKEND_ROOT,)
    env = os.environ.copy()
    env["TRIDEA_DB_PATH"] = str(db)
    env["TRIDEA_FRONTEND_DIST"] = str(dist)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env, text=True, capture_output=True, check=False)


def test_spa_fallback_serves_subpages_and_keeps_api_404():
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        dist = tmpdir / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text("<!doctype html><div id=root>" + MARKER + "</div>", encoding="utf-8")
        (dist / "app-icon.png").write_text("PNG-BYTES", encoding="utf-8")
        (dist / "assets" / "app.js").write_text("console.log('hi')", encoding="utf-8")
        (tmpdir / "secret.txt").write_text("SECRET-LEAK", encoding="utf-8")

        cp = _run(dist, tmpdir / "spa.db")
        assert_cli_ok(cp, contains=("__CLI_DONE__",), forbid=("SECRET-LEAK",), ctx="spa-probe")
        # 标记行由装置追加在**探针所有输出之后** ⇒ 解析 JSON 前先摘掉它（顺序即判据的代价）
        out = json.loads(cp.stdout.split("JSONSTART", 1)[1].replace("__CLI_DONE__", ""))

        for p in ("/", "/inbox", "/tasks", "/legacy"):
            assert out[p]["status"] == 200, (p, out[p])
            assert MARKER in out[p]["body"], (p, out[p])
        assert out["/app-icon.png"]["status"] == 200 and "PNG-BYTES" in out["/app-icon.png"]["body"], out["/app-icon.png"]
        assert out["/assets/app.js"]["status"] == 200 and "console.log" in out["/assets/app.js"]["body"], out["/assets/app.js"]
        assert out["/api/health"]["status"] == 200, out["/api/health"]
        assert _health_is_live(out["/api/health"]["body"]), "health body is not a valid liveness proof"
        assert out["/api/nope"]["status"] == 404, out["/api/nope"]
        assert "json" in out["/api/nope"]["ct"], out["/api/nope"]
        assert "SECRET-LEAK" not in out["/%2e%2e/secret.txt"]["body"], out["/%2e%2e/secret.txt"]
