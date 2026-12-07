"""P3: insights 建议卡 API + adopt 生成 Task + lineage 节点 + 幂等 + dismiss。

子进程隔离 harness（同 test_p2_activity_cli.py / test_p2_lineage.py 模式）：
- database.py 在 import 时绑定进程级 engine，进程内复用会撞库锁；
- 每个测试在子进程里以 httpx ASGITransport 打 app，TRIDEA_DB_PATH 由子进程环境变量控制。

覆盖验收（P3 任务单 #5 / #8）：
1. POST /api/insights 缺 writer/evidence/confidence/model 之一 → 422（§5.3.9 约束 5）；
2. adopt → 生成 Task（source=insight:<id>，project 继承 target_project_id）+ record_lineage 写 adopt 节点；
3. adopt 幂等：state 已 adopted 时再次 adopt 不重复生成（返回现有 Task，不写新 lineage 节点）；
4. dismiss 默认 dismissed / --state snoozed。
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
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "p3.db")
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


def expect_ok(proc: subprocess.CompletedProcess[str]):
    assert_ok(proc)


VALID_INSIGHT = {
    "title": "Extract shared util layer",
    "writer": "agent:hermes-advisor",
    "model": "gpt-4o",
    "confidence": 0.8,
    "evidence": ["note:abc", "task:xyz"],
    "kind": "optimize",
    "rationale": "Two projects duplicate the same retry helper",
    "target_project_id": None,
}


def test_create_insight_requires_writer_and_evidence_and_confidence_and_model():
    proc = run_http_script(
        """
        # 缺 writer → 422
        r = await c.post("/api/insights", json={"title": "T", "model": "m", "confidence": 0.5, "evidence": ["x"]})
        assert r.status_code == 422, r.text
        # 缺 evidence → 422
        r = await c.post("/api/insights", json={"title": "T", "writer": "human", "model": "m", "confidence": 0.5})
        assert r.status_code == 422, r.text
        # 空 evidence 列表 → 422（无依据拒绝落库）
        r = await c.post("/api/insights", json={"title": "T", "writer": "human", "model": "m",
                                               "confidence": 0.5, "evidence": []})
        assert r.status_code == 422, r.text
        # 缺 confidence → 422
        r = await c.post("/api/insights", json={"title": "T", "writer": "human", "model": "m", "evidence": ["x"]})
        assert r.status_code == 422, r.text
        # 缺 model → 422
        r = await c.post("/api/insights", json={"title": "T", "writer": "human", "confidence": 0.5, "evidence": ["x"]})
        assert r.status_code == 422, r.text
        # 合法 → 201
        r = await c.post("/api/insights", json={
            "title": "Good", "writer": "agent:x", "model": "m", "confidence": 0.7, "evidence": ["note:1"]})
        assert r.status_code == 201, r.text
        assert r.json()["state"] == "new"
        assert r.json()["writer"] == "agent:x"
        """
    )
    expect_ok(proc)


def test_adopt_generates_task_and_lineage_node():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "Repo A"})).json()
        pid = proj["id"]
        ins = (await c.post("/api/insights", json={
            "title": "Adopt me", "writer": "agent:hermes", "model": "m", "confidence": 0.9,
            "evidence": ["note:99"], "kind": "optimize", "rationale": "dup helper",
            "target_project_id": pid})).json()
        iid = ins["id"]

        # ⚠️ **契约在 2026-10-06 变了**（老板：建议页停在「建议阶段」，落卡才开始「计划」）：
        #    adopt **只记决策、不建卡**；卡由 `to_task` 建。
        #    本用例原意（「采纳会生成任务卡 + 写谱系节点」）**完全保留**，只是拆成两步。
        r = await c.post(f"/api/insights/{iid}/adopt")
        assert r.status_code == 200, r.text
        assert r.json()["state"] == "adopted", r.json()
        r = await c.post(f"/api/insights/{iid}/to_task")
        assert r.status_code == 200, r.text
        task = r.json()
        assert task["source"] == f"insight:{iid}", task
        assert task["title"] == "Adopt me"
        assert task["project_id"] == pid

        # insight state 翻转
        r = await c.get(f"/api/insights?state=adopted")
        assert r.json()["total"] == 1, r.text

        # lineage 写 adopt 节点
        # 卡 d50be7be（批A）：这里原本多传了一个 `action=""` —— `GET /api/lineage`
        # **从来没有** action 参数，它被 FastAPI 静默忽略（请求照常 200）。
        # 新守卫让"写了不存在的参数"变成 422，于是这条测试第一次把那个多余参数暴露出来。
        # 这不是守卫误伤：**删掉它**，本测试要断言的语义一字不变。
        r = await c.get("/api/lineage", params={"source_ref": iid})
        nodes = [n for n in r.json()["items"] if n["node_type"] == "adopt"]
        assert len(nodes) == 1, nodes
        # T-49：actor 记调用方（UI/HTTP 默认 human）；原 insight.writer 已不再作为谱系 actor
        assert nodes[0]["actor"] == "human"
        """
    )
    expect_ok(proc)


def test_adopt_is_idempotent():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "Repo B"})).json()
        ins = (await c.post("/api/insights", json={
            "title": "Idempotent", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:1"], "target_project_id": proj["id"]})).json()
        iid = ins["id"]

        await c.post(f"/api/insights/{iid}/adopt")
        await c.post(f"/api/insights/{iid}/adopt")
        t1 = (await c.post(f"/api/insights/{iid}/to_task")).json()
        t2 = (await c.post(f"/api/insights/{iid}/to_task")).json()
        assert t1["id"] == t2["id"], (t1, t2)  # 不重复生成

        # Task 来源为该 insight 的只有一条
        from sqlalchemy import select, func
        from app.database import async_session
        from app.models.task import Task
        async with async_session() as db:
            n = await db.scalar(select(func.count()).select_from(Task).where(Task.source == f"insight:{iid}"))
            assert n == 1, n

        # lineage adopt 节点只有一个（幂等不重复写）
        r = await c.get("/api/lineage", params={"source_ref": iid})
        adopt = [n for n in r.json()["items"] if n["node_type"] == "adopt"]
        assert len(adopt) == 1, adopt
        """
    )
    expect_ok(proc)


def test_dismiss_default_and_snooze():
    proc = run_http_script(
        """
        ins = (await c.post("/api/insights", json={
            "title": "Drop", "writer": "human", "model": "m", "confidence": 0.3,
            "evidence": ["n:1"]})).json()
        iid = ins["id"]

        # 默认 dismissed
        r = await c.post(f"/api/insights/{iid}/dismiss")
        assert r.status_code == 200, r.text
        assert r.json()["state"] == "dismissed"

        # 显式 snoozed
        ins2 = (await c.post("/api/insights", json={
            "title": "Later", "writer": "human", "model": "m", "confidence": 0.3,
            "evidence": ["n:2"]})).json()
        r = await c.post(f"/api/insights/{ins2['id']}/dismiss", json={"state": "snoozed"})
        assert r.json()["state"] == "snoozed", r.text
        """
    )
    expect_ok(proc)
