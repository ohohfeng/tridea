"""P2-4: 排期拓扑排序（GET /api/tasks/schedule/plan + topo_order_tasks）。

子进程隔离 harness（同 test_p2_activity_cli.py 模式）：database.py 在 import 时
绑定进程级 engine，进程内复用会撞库锁——每个测试在子进程里 init_db + ASGITransport。

覆盖验收（P2-4 任务单）：
1. 优先级排序（priority 升序，P0 在前）；
2. due_at 次序（空视为无穷大排最后）；
3. 依赖拓扑（A→B→C 按 C,B,A 出序，blocked_by 指向未完成依赖）；
4. 环检测（A→B→A 归 cycles，不进 plan）；
5. done/dropped 退出排期（done_excluded）；
6. 依赖不存在/已终态被忽略（不阻塞、不报错）。
"""

import sys
import textwrap
import subprocess
import tempfile
import os
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))

from app.models.task import Task  # noqa: E402
from app.services.scheduling import topo_order_tasks  # noqa: E402
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402


# ---------------------------------------------------------------------------
# HTTP 子进程 harness（P1/P2-1 同款隔离模式）
# ---------------------------------------------------------------------------

def run_http_script(script_body: str, *, token: str | None = None) -> subprocess.CompletedProcess[str]:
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


def expect_ok(proc: subprocess.CompletedProcess[str]):
    assert_ok(proc)


# ---------------------------------------------------------------------------
# HTTP 层：排期计划端点
# ---------------------------------------------------------------------------

def test_priority_ordering_p0_first():
    proc = run_http_script(
        """
        ids = {}
        for title, prio in [("low", 2), ("highest", 0), ("mid", 1)]:
            r = await c.post("/api/tasks", json={"title": title, "priority": prio})
            assert r.status_code == 201, r.text
            ids[title] = r.json()["id"]
        r = await c.get("/api/tasks/schedule/plan")
        assert r.status_code == 200, r.text
        plan = r.json()["plan"]
        titles = [i["title"] for i in plan]
        assert titles == ["highest", "mid", "low"], plan
        assert r.json()["open_count"] == 3
        assert r.json()["done_excluded"] == 0
        """
    )
    expect_ok(proc)


def test_due_at_ordering_none_last():
    proc = run_http_script(
        """
        await c.post("/api/tasks", json={"title": "no-due", "priority": 0})
        await c.post("/api/tasks", json={"title": "late", "priority": 0,
                                         "due_at": "2026-10-01T00:00:00"})
        await c.post("/api/tasks", json={"title": "soon", "priority": 0,
                                         "due_at": "2026-09-01T00:00:00"})
        r = await c.get("/api/tasks/schedule/plan")
        assert r.status_code == 200, r.text
        titles = [i["title"] for i in r.json()["plan"]]
        assert titles == ["soon", "late", "no-due"], titles
        """
    )
    expect_ok(proc)


def test_dependency_topo_a_b_c_and_blocked_by():
    proc = run_http_script(
        """
        a = (await c.post("/api/tasks", json={"title": "A"})).json()
        b = (await c.post("/api/tasks", json={"title": "B"})).json()
        cc = (await c.post("/api/tasks", json={"title": "C"})).json()
        # 用真实 id 建立依赖链 A->B->C（创建后 PATCH）
        assert (await c.patch(f"/api/tasks/{a['id']}", json={"depends_on": [b["id"]]})).status_code == 200
        assert (await c.patch(f"/api/tasks/{b['id']}", json={"depends_on": [cc["id"]]})).status_code == 200
        r = await c.get("/api/tasks/schedule/plan")
        assert r.status_code == 200, r.text
        plan = r.json()["plan"]
        assert [i["task_id"] for i in plan] == [cc["id"], b["id"], a["id"]], plan
        by_id = {i["task_id"]: i for i in plan}
        assert by_id[a["id"]]["blocked_by"] == [b["id"]]
        assert by_id[b["id"]]["blocked_by"] == [cc["id"]]
        assert by_id[cc["id"]]["blocked_by"] == []
        assert r.json()["cycles"] == []
        """
    )
    expect_ok(proc)


def test_cycle_detection_goes_to_cycles():
    proc = run_http_script(
        """
        a = (await c.post("/api/tasks", json={"title": "A"})).json()
        b = (await c.post("/api/tasks", json={"title": "B"})).json()
        # 真实双向依赖 A<->B → 环
        assert (await c.patch(f"/api/tasks/{a['id']}", json={"depends_on": [b["id"]]})).status_code == 200
        assert (await c.patch(f"/api/tasks/{b['id']}", json={"depends_on": [a["id"]]})).status_code == 200
        r = await c.get("/api/tasks/schedule/plan")
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["plan"] == []
        cyc = {i["task_id"] for i in data["cycles"]}
        assert cyc == {a["id"], b["id"]}, data
        assert data["open_count"] == 2
        """
    )
    expect_ok(proc)


def test_done_dropped_excluded_from_plan():
    proc = run_http_script(
        """
        done_id = (await c.post("/api/tasks", json={"title": "finished"})).json()["id"]
        r = await c.post(f"/api/tasks/{done_id}/done", json={"note": "commit x"})
        assert r.status_code == 200, r.text
        drop_id = (await c.post("/api/tasks", json={"title": "abandoned"})).json()["id"]
        r = await c.patch(f"/api/tasks/{drop_id}", json={"status": "dropped"})
        assert r.status_code == 200, r.text
        live_id = (await c.post("/api/tasks", json={"title": "open-task"})).json()["id"]
        r = await c.get("/api/tasks/schedule/plan")
        assert r.status_code == 200, r.text
        data = r.json()
        plan_ids = [i["task_id"] for i in data["plan"]]
        assert plan_ids == [live_id], data
        assert data["open_count"] == 1
        assert data["done_excluded"] == 2
        """
    )
    expect_ok(proc)


def test_missing_and_done_dependency_ignored():
    proc = run_http_script(
        """
        # done 任务作依赖：依赖已退出排期，不应阻塞 open 任务
        done_id = (await c.post("/api/tasks", json={"title": "base-done"})).json()["id"]
        await c.post(f"/api/tasks/{done_id}/done", json={"note": "ok"})
        a = (await c.post("/api/tasks", json={"title": "A",
                                              "depends_on": [done_id, "ghost-not-exist"]})).json()
        r = await c.get("/api/tasks/schedule/plan")
        assert r.status_code == 200, r.text
        data = r.json()
        assert len(data["plan"]) == 1, data
        item = data["plan"][0]
        assert item["task_id"] == a["id"]
        assert item["blocked_by"] == [], item  # 不存在/已终态依赖不阻塞
        assert data["cycles"] == []
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 纯函数层：topo_order_tasks 细节（环上 + 被环阻塞 + 自环）
# ---------------------------------------------------------------------------

def test_topo_blocked_by_cycle_in_cycle_ids():
    # A->B->A 成环；X 依赖 A → 被环阻塞；Y 独立可执行
    tasks = [
        Task(id="A", title="A", depends_on=["B"], priority=0),
        Task(id="B", title="B", depends_on=["A"], priority=1),
        Task(id="X", title="X", depends_on=["A"], priority=2),
        Task(id="Y", title="Y", depends_on=[], priority=3),
    ]
    ordered, cycles = topo_order_tasks(tasks)
    assert ordered == ["Y"], ordered
    assert set(cycles) == {"A", "B", "X"}, cycles


def test_topo_ignores_missing_and_keeps_order():
    tasks = [
        Task(id="a", title="a", depends_on=["ghost", "b"], priority=0),
        Task(id="b", title="b", depends_on=["ghost"], priority=1),
    ]
    ordered, cycles = topo_order_tasks(tasks)
    assert ordered == ["b", "a"]
    assert cycles == []


def test_topo_self_dependency_is_cycle():
    tasks = [Task(id="solo", title="solo", depends_on=["solo"])]
    ordered, cycles = topo_order_tasks(tasks)
    assert ordered == []
    assert cycles == ["solo"]
