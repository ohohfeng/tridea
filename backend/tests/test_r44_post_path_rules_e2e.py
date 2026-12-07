"""R44 · POST /api/files/path-rules 端到端（隔离 temp DB + ASGITransport）。

不发任何请求到现役 8010、不连生产库、不调 /vision、零外发。
子进程注入 TRIDEA_DB_PATH 指向 temp 文件，真发 POST，回读 path_rules 表证实落库。
"""
from __future__ import annotations
import os, subprocess, sys, tempfile, textwrap
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable

BODY = r"""
import asyncio, json, sys
sys.path.insert(0, r"@@BACKEND@@")
import app.models  # noqa
from app.database import init_db, async_session
from app.main import app
from app.models.file_scan import FileLocation, FileEntry, PathRule
from sqlalchemy import select
import httpx

async def main():
    await init_db()
    async with async_session() as s:
        e = FileEntry(sha256="r44sha", size=10, ext=".txt", category="文档", content_text="x", is_text=True)
        s.add(e)
        await s.flush()
        for i in range(3):
            s.add(FileLocation(file_entry_id=e.id, host_path=f"X:/Workspace/temp/r44/f{i}.txt",
                              rel_path=f"r44/f{i}.txt", size=10, mtime=0.0, status="indexed"))
        await s.commit()
    results = {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/api/files/path-rules", json={
            "name_pattern": "f0.txt", "verdict": "ask", "by": "r44-probe", "note": "e2e"})
        results["ok"] = {"code": r.status_code, "body": r.json()}
        r2 = await c.post("/api/files/path-rules", json={"name_pattern": "nothing.txt", "verdict": "ask"})
        results["no_match"] = {"code": r2.status_code, "body": r2.json()}
        r3 = await c.post("/api/files/path-rules", json={"rel_dir_prefix": "r44/*", "verdict": "ask"})
        results["wildcard"] = {"code": r3.status_code, "body": r3.json()}
        r4 = await c.post("/api/files/path-rules", json={"name_pattern": "", "verdict": "keep"})
        results["too_broad"] = {"code": r4.status_code, "body": r4.json()}
        r5 = await c.get("/api/files/path-rules")
        results["get"] = {"code": r5.status_code, "body": r5.json()}
    async with async_session() as s:
        rows = (await s.execute(select(PathRule))).scalars().all()
        results["db_rules"] = [{"verdict": x.verdict, "decided_by": x.decided_by, "note": x.note} for x in rows]
    print("JSONSTART" + json.dumps(results, ensure_ascii=False))
asyncio.run(main())
"""

def _run(mutate=None):
    body = BODY
    if mutate:
        body = mutate(body)
    script = body.replace("@@BACKEND@@", str(BACKEND_ROOT))
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-r44-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "r44.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(Path(tmp) / "scan")
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("TRIDEA_TOKEN", None)
    r = subprocess.run([PY, "-c", script], capture_output=True, text=True, env=env,
                       cwd=str(BACKEND_ROOT), timeout=120)
    return r

def _payload(r):
    assert r.returncode == 0, (r.stdout[-800:], r.stderr[-800:])
    import json as _j
    return _j.loads(r.stdout.split("JSONSTART", 1)[1])

def test_01_post_writes_and_readback():
    out = _payload(_run())
    ok = out["ok"]
    assert ok["code"] == 200 and ok["body"]["matched"] == 1 and ok["body"]["total"] == 3, ok
    assert ok["body"]["verdict"] == "ask"
    assert len(out["db_rules"]) == 1 and out["db_rules"][0]["decided_by"] == "r44-probe", out["db_rules"]
    assert out["get"]["code"] == 200

def test_02_three_gates_reject_and_no_extra_rows():
    out = _payload(_run())
    assert out["no_match"]["code"] == 422 and out["no_match"]["body"]["detail"]["error"] == "no_matches"
    assert out["wildcard"]["code"] == 422 and out["wildcard"]["body"]["detail"]["error"] == "wildcard_forbidden"
    assert out["too_broad"]["code"] == 422 and out["too_broad"]["body"]["detail"]["error"] == "too_broad"
    assert len(out["db_rules"]) == 1, "rejected rules must not be committed"

def test_03_commit_is_real_not_in_memory_only():
    out = _payload(_run())
    assert out["db_rules"], "a fresh session must still see the committed rule"
