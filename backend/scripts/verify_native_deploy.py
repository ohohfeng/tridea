"""原生模式部署断言（P5，2026-11-05）：替代 Docker 时代的 parity 门禁。

## 为什么要替代而不是保留

`verify_deploy_parity` 比对的是「仓库文件 vs 容器 /app 文件」的 md5。
原生模式下**没有容器** —— 风险不是「它没用」，而是**它会静默变绿**：
拿不到容器就当成「0 差异」，这正是 2026-09-23 那次事故的形态（以为部署了其实没部署）。

## 替代判据（每条都必须能失败）

  ① `import app.main` 成功 —— 代码能加载（语法/导入/循环依赖）
  ② GET /api/health/ready 证明只读就绪，/api/health 兼容字段完整
  ③ frontend/dist/index.html 的 mtime 晚于 frontend/src 里最新的 .tsx/.ts
     —— 防止「改了前端没重新 build」（这是最容易忘、且界面完全不报错的那种）
  ④ GET /api/files/tree 返回非空 —— 数据库真的连上了

用法：
    python -m scripts.verify_native_deploy
    python -m scripts.verify_native_deploy --url http://127.0.0.1:8010
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
DIST = Path(os.environ.get("TRIDEA_FRONTEND_DIST", str(REPO / "frontend" / "dist")))
SRC = REPO / "frontend" / "src"


def _get(url: str, timeout: float = 2.0, *, transport=None) -> tuple[int, str]:
    """Read at most 2 KB under one wall-clock deadline, including slow body chunks."""
    budget = max(0.001, min(2.0, timeout))

    async def fetch() -> tuple[int, str]:
        async with asyncio.timeout(budget):
            async with httpx.AsyncClient(trust_env=False, timeout=budget, transport=transport) as client:
                async with client.stream("GET", url, headers={"Accept": "application/json"}) as response:
                    cap = 2000 if response.status_code < 400 else 500
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk[:cap - len(body)])
                        if len(body) >= cap:
                            break
                    return response.status_code, bytes(body).decode("utf-8", "replace")

    try:
        return asyncio.run(fetch())
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {exc}"


def check_import() -> tuple[bool, str]:
    r = subprocess.run(
        [sys.executable, "-c", "import app.main"],
        cwd=str(BACKEND), capture_output=True, text=True, timeout=120,
    )
    if r.returncode != 0:
        return False, (r.stderr or r.stdout).strip().splitlines()[-1][:200]
    return True, "app.main imports"


def check_health(url: str, *, timeout: float = 90.0) -> tuple[bool, str]:
    deadline = time.monotonic() + min(90.0, timeout)
    ready_body = ""
    code = 0
    readiness = None
    while (remaining := deadline - time.monotonic()) > 0:
        code, ready_body = _get(f"{url}/api/health/ready", timeout=min(2.0, remaining))
        try:
            candidate = json.loads(ready_body)
        except (ValueError, TypeError):
            candidate = None
        if (isinstance(candidate, dict) and code == 200 and candidate.get("app") == "Tridea"
                and candidate.get("ready") is True and candidate.get("status") == "ok"
                and isinstance(candidate.get("db"), dict) and candidate["db"].get("state") == "ok"):
            readiness = candidate
            break
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.5, remaining))
    if readiness is None:
        return False, f"ready did not succeed within 90 seconds: HTTP {code} {ready_body[:120]}"

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False, "readiness succeeded at the deadline; no budget remains for diagnostic parity"
    code, body = _get(f"{url}/api/health", timeout=min(2.0, remaining))
    if code != 200:
        return False, f"health={code} {body[:120]}"
    try:
        payload = json.loads(body)
    except Exception as exc:  # noqa: BLE001
        return False, f"health body is not JSON: {type(exc).__name__}"
    if not isinstance(payload, dict) or payload.get("app") != "Tridea":
        return False, "app != Tridea"
    required = {"status", "app", "db", "github_token_configured"}
    if not required.issubset(set(payload)):
        return False, "health compatible keys missing"
    if not isinstance(payload.get("github_token_configured"), bool) or not isinstance(payload.get("db"), dict):
        return False, "health compatible field types invalid"
    status = payload.get("status")
    db = payload.get("db") or {}
    db_state = db.get("state")
    db_why = db.get("why")
    if status != db_state or db_state not in {"ok", "unknown", "degraded", "replaced", "truncated"}:
        return False, f"health status/db parity invalid: {status}/{db_state}"
    if db_state not in {"ok", "unknown"}:
        return False, f"db.state={db_state} why={db_why}"
    return True, f"ready=200; health=200 status={status} db={db_state} qc={db.get('quick_check')}"


def check_dist_fresh(dist: Path = DIST) -> tuple[bool, str]:
    idx = dist / "index.html"
    if not idx.is_file():
        return False, "frontend/dist/index.html missing (run npm run build)"
    newest_src = None
    newest_name = ""
    for p in SRC.rglob("*"):
        if p.suffix in (".ts", ".tsx", ".css") and p.is_file():
            m = p.stat().st_mtime
            if newest_src is None or m > newest_src:
                newest_src, newest_name = m, str(p.relative_to(SRC))
    if newest_src is None:
        return False, "no frontend sources found"
    dist_m = idx.stat().st_mtime
    if dist_m < newest_src:
        return False, (
            f"dist is STALE: index.html {time.strftime('%H:%M:%S', time.localtime(dist_m))} "
            f"< {newest_name} {time.strftime('%H:%M:%S', time.localtime(newest_src))} "
            f"(run: cd frontend && npm run build)"
        )
    return True, f"dist newer than {newest_name}"


def check_tree(url: str) -> tuple[bool, str]:
    code, body = _get(f"{url}/api/files/tree")
    if code != 200:
        return False, f"tree={code}"
    if len(body) < 30:
        return False, f"tree body too small ({len(body)}B) - db probably empty: {body[:100]}"
    return True, f"tree={code} ({len(body)}B)"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8010")
    ap.add_argument("--dist-dir", type=Path, default=DIST)
    args = ap.parse_args()

    checks = [
        ("import app.main", check_import()),
        ("GET /api/health/ready + diagnostic parity", check_health(args.url)),
        ("frontend dist freshness", check_dist_fresh(args.dist_dir)),
        ("GET /api/files/tree", check_tree(args.url)),
    ]
    failed = 0
    for name, (ok, detail) in checks:
        mark = "OK  " if ok else "FAIL"
        print(f"  [{mark}] {name}: {detail}")
        if not ok:
            failed += 1

    if failed:
        print(f"\n原生部署断言：{failed}/{len(checks)} 条失败 —— 不许声称已部署")
        return 1
    print(f"\n原生部署断言：{len(checks)}/{len(checks)} 全过 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
