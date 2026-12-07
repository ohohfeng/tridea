"""P2-4: 决策谱系基础表 lineage_nodes + 服务 + API + CLI。

子进程隔离 harness（同 test_p2_activity_cli.py / test_p2_schedule.py 模式）。

覆盖验收（P2-4 任务单）：
1. task done 写 complete 节点（node_type/source_ref/project_id/note/actor 落库正确）；
2. 空 note 拒绝（422，record_lineage 决策理由必填铁律）；
3. GET /api/lineage 过滤（project_id / source_ref / limit / total）；
4. activity_log 联动（action=lineage_complete）+ 重复 done 不重复写谱系节点。
"""

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))


def run_http_script(script_body: str, *, token: str | None = None) -> subprocess.CompletedProcess[str]:
    """子进程内：init_db → ASGITransport 起 app → 执行脚本（变量 c = AsyncClient）。"""
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"  # noqa: F401  (register all models)
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(script_body), "        ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "p2.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        if token is None:
            env.pop("TRIDEA_TOKEN", None)
        else:
            env["TRIDEA_TOKEN"] = token
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def run_service_script(script_body: str) -> subprocess.CompletedProcess[str]:
    """子进程内：init_db → 直接调用服务层（测 record_lineage 422 校验）。"""
    script = (
        "import asyncio, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"  # noqa: F401
        "from app.database import init_db, async_session\n"
        "async def main():\n"
        "    await init_db()\n"
        + textwrap.indent(bodyscript(script_body), "    ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "p2.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str]):
    assert_ok(proc)


# ---------------------------------------------------------------------------
# HTTP 层：done 写谱系节点 + 查询 + activity 联动
# ---------------------------------------------------------------------------

def test_done_writes_complete_lineage_node():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "Repo A"})).json()
        task = (await c.post("/api/tasks", json={"title": "T", "project_id": proj["id"]})).json()
        r = await c.post(f"/api/tasks/{task['id']}/done",
                         json={"note": "done in commit abc123", "by": "agent:hermes"})
        assert r.status_code == 200, r.text

        r = await c.get("/api/lineage", params={"source_ref": task["id"]})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["total"] == 1, data
        node = data["items"][0]
        assert node["node_type"] == "complete"
        assert node["source_ref"] == task["id"]
        assert node["project_id"] == proj["id"]
        assert node["note"] == "done in commit abc123"
        assert node["actor"] == "agent:hermes"
        assert node["created_at"] is not None
        """
    )
    expect_ok(proc)


def test_activity_lineage_linked_and_no_dup_node():
    proc = run_http_script(
        """
        task = (await c.post("/api/tasks", json={"title": "T"})).json()
        tid = task["id"]
        await c.post(f"/api/tasks/{tid}/done", json={"note": "first", "by": "agent:x"})
        # 重复 done：幂等成功，但不写第二个 complete 谱系节点
        r = await c.post(f"/api/tasks/{tid}/done", json={"note": "again", "by": "agent:x"})
        assert r.status_code == 200, r.text

        # activity 联动：lineage_complete 留痕（action + 决策理由），重复 done 不重复写
        log = (await c.get("/api/activity", params={"action": "lineage_complete", "size": 50})).json()
        assert log["total"] == 1, log
        row = log["items"][0]
        assert row["note"] == "first"
        assert row["detail"]["node_type"] == "complete"
        assert row["actor"] == "agent:x"

        # task 时间线本身：create + done + duplicate_complete（不含 lineage 重复行）
        tl = (await c.get("/api/activity", params={"task_id": tid, "size": 50})).json()
        actions = [i["action"] for i in tl["items"]]
        assert len(actions) == 3, actions
        assert actions.count("done") == 1 and actions.count("duplicate_complete") == 1, actions

        # 谱系节点只有一个
        data = (await c.get("/api/lineage", params={"source_ref": tid})).json()
        assert data["total"] == 1, data
        assert data["items"][0]["note"] == "first"
        """
    )
    expect_ok(proc)


def test_query_filters_project_and_source_ref_and_limit():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "Filter Proj"})).json()
        pid = proj["id"]
        t1 = (await c.post("/api/tasks", json={"title": "in-proj", "project_id": pid})).json()
        t2 = (await c.post("/api/tasks", json={"title": "no-proj"})).json()
        await c.post(f"/api/tasks/{t1['id']}/done", json={"note": "n1"})
        await c.post(f"/api/tasks/{t2['id']}/done", json={"note": "n2"})

        # 全量 = 2（t1、t2 各一个 complete 节点）
        r = await c.get("/api/lineage")
        assert r.json()["total"] == 2, r.text

        # project_id 过滤 → 只剩 t1 的节点
        r = await c.get("/api/lineage", params={"project_id": pid})
        data = r.json()
        assert data["total"] == 1, data
        assert data["items"][0]["source_ref"] == t1["id"]

        # source_ref 过滤 → 只剩 t2 的节点
        r = await c.get("/api/lineage", params={"source_ref": t2["id"]})
        data = r.json()
        assert data["total"] == 1, data
        assert data["items"][0]["source_ref"] == t2["id"]

        # limit 生效
        r = await c.get("/api/lineage", params={"limit": 1})
        data = r.json()
        assert data["total"] == 2 and len(data["items"]) == 1, data

        # 组合过滤无匹配 → 空
        r = await c.get("/api/lineage",
                        params={"project_id": pid, "source_ref": t2["id"]})
        assert r.json()["total"] == 0, r.text
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 服务层：record_lineage 校验铁律（note 必填 + node_type 白名单）
# ---------------------------------------------------------------------------

def test_record_lineage_empty_note_and_bad_type_rejected():
    proc = run_service_script(
        """
        from fastapi import HTTPException
        from app.services.lineage import record_lineage

        async with async_session() as db:
            # 空/空白 note → 422
            for bad in ("", "   "):
                try:
                    await record_lineage(db, node_type="complete", note=bad, actor="human")
                    raise SystemExit("empty note should raise 422")
                except HTTPException as e:
                    assert e.status_code == 422, e.status_code

            # node_type 不在白名单 → 422
            try:
                await record_lineage(db, node_type="bogus", note="ok", actor="human")
                raise SystemExit("bad node_type should raise 422")
            except HTTPException as e:
                assert e.status_code == 422, e.status_code

            # 合法写入 → LineageNode 落库（同事务 flush）
            await record_lineage(db, node_type="complete", note="ok note",
                                 source_ref="src-1", actor="agent:x")
            await db.commit()

        from sqlalchemy import select
        from app.models.lineage import LineageNode
        async with async_session() as db:
            rows = (await db.execute(select(LineageNode))).scalars().all()
            assert len(rows) == 1, rows
            assert rows[0].note == "ok note" and rows[0].node_type == "complete"
        """
    )
    expect_ok(proc)
