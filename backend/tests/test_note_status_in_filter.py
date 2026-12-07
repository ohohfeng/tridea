"""notes 多状态筛 status_in（2026-10-26 · 卡 44468b86）。

墙的「问题（未修）」必须同时含 open+working，「已修」必须同时含 fixed+wontfix；
原来只发单值 status，会让 working / wontfix 静默从视图里消失。本测试守住：
1. kind=issue&status_in=open,working ⇒ 恰好 2 条（open/working）；
2. fixed,wontfix ⇒ 恰好 2 条；
3. 与单值 status 同时给出 ⇒ AND（不是并集）；
4. 空值/未登记值 ⇒ 422（不静默返全量）；
5. 与 kind/project 组合仍是 AND。

子进程 + ASGITransport（临时库）—— 不碰生产库/端口。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(BACKEND_ROOT))


def run_http_script(body: str) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'" + str(BACKEND_ROOT) + "')\n"
        "import app.models\n"
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(body), "        ")
        + "\nasyncio.run(main())\n"
    )
    script = finalize(script)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "statusin.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env["TRIDEA_ISSUE_INDEX_REFRESH"] = "0"
        env["TRIDEA_ISSUE_INDEX"] = str(Path(tmp) / "missing-index.json")
        env.pop("TRIDEA_TOKEN", None)
        return subprocess.run(
            [PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
            text=True, capture_output=True, check=False, timeout=180,
        )


def test_status_in_multivalue_filter():
    body = """
        proj = (await c.post("/api/projects", json={"name": "status-in"})).json()
        pid = proj["id"]
        for st in ("open", "working", "fixed", "wontfix"):
            r = await c.post("/api/notes", json={
                "content": f"issue {st}", "kind": "issue", "status": st, "project_id": pid,
            })
            assert r.status_code == 201, (st, r.status_code, r.text)

        async def list_notes(params):
            r = await c.get("/api/notes", params=params)
            assert r.status_code == 200, (params, r.status_code, r.text)
            return r.json()

        d = await list_notes({"kind": "issue", "status_in": "open,working", "size": 200})
        assert d["total"] == 2, ("未修必须含 working", d["total"], [n["status"] for n in d["items"]])
        assert sorted(n["status"] for n in d["items"]) == ["open", "working"], d["items"]

        d = await list_notes({"kind": "issue", "status_in": "fixed,wontfix", "size": 200})
        assert d["total"] == 2, ("已修必须含 wontfix", d["total"])
        assert sorted(n["status"] for n in d["items"]) == ["fixed", "wontfix"], d["items"]

        d = await list_notes({"kind": "issue", "status_in": "open, working", "size": 200})
        assert d["total"] == 2, ("逗号后空格也要容忍", d["total"])

        d = await list_notes({"kind": "issue", "status_in": "open", "status": "working", "size": 200})
        assert d["total"] == 0, ("status 与 status_in 必须 AND，不是并集", d["total"])

        d = await list_notes({"kind": "note", "status_in": "open,working", "size": 200})
        assert d["total"] == 0, ("kind=note 下没有 issue 状态", d["total"])

        d = await list_notes({"kind": "issue", "status_in": "open,working", "project": pid, "size": 200})
        assert d["total"] == 2, ("project 与 status_in 仍是 AND", d["total"])

        r = await c.get("/api/notes", params={"kind": "issue", "status_in": ""})
        assert r.status_code == 422, ("空 status_in 必须 422", r.status_code, r.text[:300])

        r = await c.get("/api/notes", params={"kind": "issue", "status_in": "open,bogus"})
        assert r.status_code == 422, ("未登记值必须 422", r.status_code, r.text[:300])
        assert "bogus" in r.text, ("报错要指出坏值", r.text[:300])
        """
    assert_ok(run_http_script(body))
