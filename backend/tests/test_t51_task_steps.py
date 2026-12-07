"""T-51：task_steps 结构化进度模型 —— 后端测试（本地 engine + HTTP harness）。

测试策略（同 T-48 范式）：
- 服务层：本进程自建本地 engine + async_sessionmaker，不碰真实库。
- HTTP 契约层：子进程隔离 harness，TRIDEA_DB_PATH 指向临时库。
- 迁移幂等：借 test_database_migrations.py 的 run_init 验证。
"""

import asyncio
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))

import app.models  # noqa: E402,F401
from app.database import Base  # noqa: E402
from app.models.task import Task  # noqa: E402
from app.models.task_step import TaskStep  # noqa: E402
from app.schemas.task import (  # noqa: E402
    STEP_FINAL_STATUSES,
    STEP_STATE_MACHINE,
    STEP_VALID_STATUSES,
)
from app.api.tasks_ext import _check_step_transition, _validate_step_status  # noqa: E402
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402


# ---------------------------------------------------------------------------
# 本地 engine harness（同 T-48 范式）
# ---------------------------------------------------------------------------

async def make_session():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "t51.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    return tmp, engine, sessions


async def add_task(session, title="测试任务", status="doing") -> Task:
    task = Task(title=title, status=status, source="manual")
    session.add(task)
    await session.commit()
    await session.refresh(task)
    return task


async def add_step(session, task_id: str, seq: int, title: str,
                   status: str = "pending") -> TaskStep:
    step = TaskStep(task_id=task_id, seq=seq, title=title, status=status)
    session.add(step)
    await session.commit()
    await session.refresh(step)
    return step


# ---------------------------------------------------------------------------
# 状态机函数测试（核心逻辑）
# ---------------------------------------------------------------------------

def test_step_valid_statuses():
    """STEP_VALID_STATUSES cover all legal values."""
    assert STEP_VALID_STATUSES == {"pending", "in_progress", "done", "failed"}


def test_step_state_machine_allowable():
    """允许的流转。"""
    assert "in_progress" in STEP_STATE_MACHINE["pending"]
    assert "done" in STEP_STATE_MACHINE["pending"]
    assert "failed" in STEP_STATE_MACHINE["pending"]

    assert "done" in STEP_STATE_MACHINE["in_progress"]
    assert "failed" in STEP_STATE_MACHINE["in_progress"]

    assert "pending" in STEP_STATE_MACHINE["failed"]


def test_step_state_machine_forbidden():
    """禁止的流转。"""
    # done 是终态，无任何允许流转
    assert STEP_STATE_MACHINE.get("done", set()) == set()
    # in_progress → pending 禁止
    assert "pending" not in STEP_STATE_MACHINE["in_progress"]
    # failed → done 禁止（须走 pending 重试链）
    assert "done" not in STEP_STATE_MACHINE["failed"]


def test_step_final_statuses():
    """done 是唯一的终态。"""
    assert STEP_FINAL_STATUSES == {"done"}


# ---------------------------------------------------------------------------
# 服务层直测：创建步骤
# ---------------------------------------------------------------------------

def test_create_steps_seq_increases():
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            async with sessions() as session:
                task = await add_task(session)

                # 创建 3 步
                for i, title in enumerate(["调研", "设计", "编码"], 1):
                    step = TaskStep(task_id=task.id, seq=i, title=title)
                    session.add(step)
                await session.commit()

                rows = await session.execute(
                    select(TaskStep).where(TaskStep.task_id == task.id).order_by(TaskStep.seq)
                )
                steps = rows.scalars().all()
                assert len(steps) == 3
                for i, s in enumerate(steps, 1):
                    assert s.seq == i
                    assert s.status == "pending"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_step_status_timestamps():
    """时间戳置/清逻辑走 PATCH 路由实测（返修：原版自设自证，未覆盖路由行为）。"""
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "时间戳测试"})
        tid = r.json()["id"]
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "编码"})
        sid = r.json()["items"][0]["id"]

        # pending → in_progress：started_at 落、completed_at 空
        r = await c.patch(f"/api/tasks/steps/{sid}", json={"status": "in_progress"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["started_at"] is not None, body
        assert body["completed_at"] is None, body

        # in_progress → done：completed_at 落
        r = await c.patch(f"/api/tasks/steps/{sid}", json={"status": "done"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["started_at"] is not None, body
        assert body["completed_at"] is not None, body

        # failed → pending 重试链清空时间戳
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "重试步"})
        sid2 = r.json()["items"][0]["id"]
        r = await c.patch(f"/api/tasks/steps/{sid2}", json={"status": "failed"})
        assert r.status_code == 200, r.text
        r = await c.patch(f"/api/tasks/steps/{sid2}", json={"status": "pending"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["started_at"] is None, body
        assert body["completed_at"] is None, body
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# HTTP 契约层（子进程隔离）
# ---------------------------------------------------------------------------

def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "t51.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
            text=True, capture_output=True, check=False,
        )


def expect_ok(proc):
    assert_ok(proc)


def test_batch_create_steps():
    """批量拆步 → 落库且 seq 递增。"""
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "T-51测试"})
        assert r.status_code == 201, r.text
        tid = r.json()["id"]

        r = await c.post(f"/api/tasks/{tid}/steps", json={
            "steps": [{"title": "调研"}, {"title": "设计"}, {"title": "编码"}]
        })
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["total"] == 3
        assert data["created"] == 3
        assert data["reused"] == 0
        assert len(data["items"]) == 3
        for i, s in enumerate(data["items"], 1):
            assert s["seq"] == i
            assert s["status"] == "pending"
        """
    )
    expect_ok(proc)


def test_single_step_via_title():
    """单条 {title} 形式。"""
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "单步测试"})
        tid = r.json()["id"]
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "调研"})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["total"] == 1
        assert data["created"] == 1
        assert len(data["items"]) == 1
        assert data["items"][0]["title"] == "调研"
        assert data["items"][0]["seq"] == 1
        """
    )
    expect_ok(proc)


def test_idempotent_dedup():
    """同 title 幂等复用，done/failed 复用不重置状态。"""
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "幂等测试"})
        tid = r.json()["id"]

        # 第一次创建
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "调研"})
        assert r.json()["created"] == 1
        first_id = r.json()["items"][0]["id"]

        # 再创建同 title → 复用
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "调研"})
        data = r.json()
        assert data["created"] == 0
        assert data["reused"] == 1
        assert data["items"][0]["id"] == first_id
        assert data["items"][0]["status"] == "pending"

        # 标记为 done 再复用 → 不重置状态
        step_id = first_id
        r = await c.patch(f"/api/tasks/steps/{step_id}", json={"status": "done"})
        assert r.status_code == 200, r.text
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "调研"})
        assert r.json()["reused"] == 1
        assert r.json()["items"][0]["status"] == "done"
        """
    )
    expect_ok(proc)


def test_empty_title_422():
    """空 title → 422。"""
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "校验测试"})
        tid = r.json()["id"]
        r = await c.post(f"/api/tasks/{tid}/steps", json={"steps": [{"title": ""}]})
        assert r.status_code == 422, r.text
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": ""})
        assert r.status_code == 422, r.text
        """
    )
    expect_ok(proc)


def test_long_title_422():
    """超 200 字符 title → 422。"""
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "超长测试"})
        tid = r.json()["id"]
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "x" * 201})
        assert r.status_code == 422, r.text
        """
    )
    expect_ok(proc)


def test_get_steps_with_summary():
    """GET 返回 items + summary 计数正确。"""
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "摘要测试"})
        tid = r.json()["id"]

        # 建 3 步
        r = await c.post(f"/api/tasks/{tid}/steps", json={
            "steps": [{"title": "A"}, {"title": "B"}, {"title": "C"}]
        })
        ids = [s["id"] for s in r.json()["items"]]

        # 改状态
        await c.patch(f"/api/tasks/steps/{ids[0]}", json={"status": "done"})
        await c.patch(f"/api/tasks/steps/{ids[1]}", json={"status": "in_progress"})

        r = await c.get(f"/api/tasks/{tid}/steps")
        assert r.status_code == 200, r.text
        data = r.json()
        assert len(data["items"]) == 3
        summary = data["summary"]
        assert summary["done"] == 1
        assert summary["in_progress"] == 1
        assert summary["pending"] == 1
        assert summary["total"] == 3
        """
    )
    expect_ok(proc)


def test_patch_state_machine_full():
    """状态机全路径（含 409 非法流转、422 非白名单、failed→pending 重试）。"""
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "状态机测试"})
        tid = r.json()["id"]

        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "A"})
        sid = r.json()["items"][0]["id"]

        # pending → in_progress ✓
        r = await c.patch(f"/api/tasks/steps/{sid}", json={"status": "in_progress"})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "in_progress"

        # in_progress → done ✓
        r = await c.patch(f"/api/tasks/steps/{sid}", json={"status": "done"})
        assert r.status_code == 200, r.text

        # done → in_progress ✗ (409 终态)
        r = await c.patch(f"/api/tasks/steps/{sid}", json={"status": "in_progress"})
        assert r.status_code == 409, r.text

        # 再次 done → done (409)
        r = await c.patch(f"/api/tasks/steps/{sid}", json={"status": "done"})
        assert r.status_code == 409, r.text

        # 新步：pending → failed ✓
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "B"})
        sid2 = r.json()["items"][0]["id"]
        r = await c.patch(f"/api/tasks/steps/{sid2}", json={"status": "failed"})
        assert r.status_code == 200, r.text

        # failed → pending ✓（重试）
        r = await c.patch(f"/api/tasks/steps/{sid2}", json={"status": "pending"})
        assert r.status_code == 200, r.text

        # 重试后 pending → done ✓（重试链走通）
        r = await c.patch(f"/api/tasks/steps/{sid2}", json={"status": "done"})
        assert r.status_code == 200, r.text

        # in_progress → pending ✗（409，禁止回退）
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "C"})
        sid3 = r.json()["items"][0]["id"]
        r = await c.patch(f"/api/tasks/steps/{sid3}", json={"status": "in_progress"})
        assert r.status_code == 200, r.text
        r = await c.patch(f"/api/tasks/steps/{sid3}", json={"status": "pending"})
        assert r.status_code == 409, r.text

        # failed → done ✗（409，须经 pending 重试链）
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "D"})
        sid4 = r.json()["items"][0]["id"]
        r = await c.patch(f"/api/tasks/steps/{sid4}", json={"status": "failed"})
        assert r.status_code == 200, r.text
        r = await c.patch(f"/api/tasks/steps/{sid4}", json={"status": "done"})
        assert r.status_code == 409, r.text

        # 非法 status 值 → 422
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "E"})
        sid5 = r.json()["items"][0]["id"]
        r = await c.patch(f"/api/tasks/steps/{sid5}", json={"status": "invalid_status"})
        assert r.status_code == 422, r.text
        """
    )
    expect_ok(proc)


def test_step_summary_in_task_response():
    """TaskResponse.step_summary 在列表/详情端点正确注入。"""
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "S1"})
        tid1 = r.json()["id"]
        r = await c.post("/api/tasks", json={"title": "S2"})
        tid2 = r.json()["id"]

        # S1 有 2 步（1 done, 1 pending）
        r = await c.post(f"/api/tasks/{tid1}/steps", json={
            "steps": [{"title": "X"}, {"title": "Y"}]
        })
        ids = [s["id"] for s in r.json()["items"]]
        await c.patch(f"/api/tasks/steps/{ids[0]}", json={"status": "done"})

        # 详情端点
        r = await c.get(f"/api/tasks/{tid1}")
        assert r.status_code == 200, r.text
        ss = r.json().get("step_summary", {})
        assert ss["done"] == 1
        assert ss["pending"] == 1
        assert ss["total"] == 2

        # 列表端点
        r = await c.get("/api/tasks")
        items = r.json().get("items", [])
        for it in items:
            if it["id"] == tid1:
                assert it["step_summary"]["done"] == 1
                assert it["step_summary"]["total"] == 2
            elif it["id"] == tid2:
                assert it["step_summary"]["total"] == 0

        # create 端点（没有步骤时默认全 0）
        r = await c.post("/api/tasks", json={"title": "S3"})
        assert r.json().get("step_summary") == {"done": 0, "in_progress": 0, "pending": 0, "failed": 0, "total": 0}

        # R1 修复：写端点（PATCH/note/done）响应注入真实 step_summary（此前恒全 0，
        # 前端直接采信响应 → 改一次任务进度条就消失）
        r = await c.patch(f"/api/tasks/{tid1}", json={"priority": 0})
        assert r.status_code == 200, r.text
        ss = r.json()["step_summary"]
        assert ss["done"] == 1 and ss["total"] == 2, ss
        r = await c.post(f"/api/tasks/{tid1}/note", json={"note": "留言"})
        assert r.status_code == 200, r.text
        assert r.json()["step_summary"]["total"] == 2, r.text

        # F4：未知状态也计入 total（全量计数，不静默漏计）
        import sqlite3 as _sq
        from app.database import DB_PATH as _dbp
        _conn = _sq.connect(str(_dbp))
        _conn.execute(
            "INSERT INTO task_steps (id, task_id, seq, title, status, created_at) "
            "VALUES ('f4-unknown-0000-0000-000000000000', ?, 99, '幽灵步', 'future_status', '2026-09-13 00:00:00.000000')",
            (tid1,),
        )
        _conn.commit()
        _conn.close()
        r = await c.get(f"/api/tasks/{tid1}")
        ss = r.json()["step_summary"]
        assert ss["total"] == 3, ss
        assert ss["done"] == 1 and ss["pending"] == 1, ss

        # done 端点响应同样注入真实值
        r = await c.post(f"/api/tasks/{tid1}/done", json={"note": "完成", "by": "agent:x"})
        assert r.status_code == 200, r.text
        assert r.json()["step_summary"]["total"] == 3, r.text
        """
    )
    expect_ok(proc)


def test_by_actor():
    """任意合法 actor 可更新步骤状态。"""
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "actor测试"})
        tid = r.json()["id"]
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "A"})
        sid = r.json()["items"][0]["id"]

        # agent 更新
        r = await c.patch(f"/api/tasks/steps/{sid}", json={"status": "done", "by": "agent:hermes"})
        assert r.status_code == 200, r.text
        assert r.json()["assignee"] == "agent:hermes"

        # human 更新
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "B"})
        sid2 = r.json()["items"][0]["id"]
        r = await c.patch(f"/api/tasks/steps/{sid2}", json={"status": "done", "by": "human"})
        assert r.status_code == 200, r.text
        assert r.json()["assignee"] == "human"

        # 创建时 by 落 assignee（R3④ 修复）
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "C", "by": "agent:planner"})
        assert r.status_code == 200, r.text
        assert r.json()["items"][0]["assignee"] == "agent:planner"

        # 复用已有步骤不重置/不改 assignee
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "C", "by": "human"})
        assert r.status_code == 200, r.text
        assert r.json()["reused"] == 1
        assert r.json()["items"][0]["assignee"] == "agent:planner"
        """
    )
    expect_ok(proc)


def test_step_summary_no_n_plus_1():
    """列表端点整页仅 1 条 task_steps 查询（SQL 计数实测，返修：原用例名实不符只验正确性）。"""
    proc = run_http_script(
        """
        from sqlalchemy import event
        from app.database import engine

        # 创建多条任务，部分有步骤
        tids = []
        for name in ["A", "B", "C"]:
            r = await c.post("/api/tasks", json={"title": f"批量{name}"})
            tids.append(r.json()["id"])

        # 只给 A 和 C 加步骤
        for t in [tids[0], tids[2]]:
            await c.post(f"/api/tasks/{t}/steps", json={"title": "步骤1"})

        # 正确性：每个任务都拿到真实 step_summary
        r = await c.get("/api/tasks")
        items = r.json().get("items", [])
        for it in items:
            if it["id"] == tids[0] or it["id"] == tids[2]:
                assert it["step_summary"]["total"] == 1
            else:
                assert it["step_summary"]["total"] == 0

        # N+1 实测：挂 SQL 计数器，GET /api/tasks 触发的 task_steps 查询必须恰好 1 条
        step_queries = []

        def _count_step_queries(conn, cursor, statement, parameters, context, executemany):
            if "FROM task_steps" in statement:
                step_queries.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", _count_step_queries)
        try:
            r = await c.get("/api/tasks")
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _count_step_queries)
        assert r.status_code == 200, r.text
        assert len(step_queries) == 1, f"expected exactly 1 task_steps query, got {len(step_queries)}: {step_queries}"
        """
    )
    expect_ok(proc)


def test_activity_trail_steps_and_done():
    """F7：steps 增/改留痕 activity_log；R2/F6：done 时未完成步骤记 warnings（响应契约不变）。"""
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "留痕测试"})
        tid = r.json()["id"]
        r = await c.post(f"/api/tasks/{tid}/steps", json={
            "steps": [{"title": "甲"}, {"title": "乙"}], "by": "agent:executor"
        })
        assert r.status_code == 200, r.text
        sid_done = r.json()["items"][0]["id"]
        assert r.json()["items"][0]["assignee"] == "agent:executor"
        r = await c.patch(f"/api/tasks/steps/{sid_done}", json={"status": "done", "by": "agent:executor"})
        assert r.status_code == 200, r.text

        # steps 写入留痕
        r = await c.get(f"/api/activity?task_id={tid}")
        actions = [a["action"] for a in r.json()["items"]]
        assert "steps_add" in actions, actions
        assert "step_status" in actions, actions

        # done：乙步仍 pending → activity detail 带 warnings；响应 step_summary 是真实值
        r = await c.post(f"/api/tasks/{tid}/done", json={"note": "收尾", "by": "agent:executor"})
        assert r.status_code == 200, r.text
        assert r.json()["step_summary"]["done"] == 1, r.text

        r = await c.get(f"/api/activity?task_id={tid}&action=done")
        done_items = r.json()["items"]
        assert done_items, "done activity missing"
        warnings = done_items[0]["detail"].get("warnings")
        assert warnings and "1 step(s) not done" in warnings[0], done_items[0]["detail"]
        """
    )
    expect_ok(proc)


def test_migration_333_creates_index():
    """迁移 333 创建 ix_task_steps_task_id 索引。"""
    proc = run_http_script(
        """
        import sqlite3
        from app.database import DB_PATH
        conn = sqlite3.connect(DB_PATH)
        indexes = {row[1] for row in conn.execute("PRAGMA index_list('task_steps')")}
        assert "ix_task_steps_task_id" in indexes, indexes
        conn.close()
        """
    )
    expect_ok(proc)