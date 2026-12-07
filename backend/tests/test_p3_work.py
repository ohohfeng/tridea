"""P3: work 工作队列 + writer 租约（领取制 / 5min 租约 / dead_letter / 懒回收 / 互斥）。

子进程隔离 harness（同 test_p2_activity_cli.py 模式）：
- database.py 在 import 时绑定进程级 engine，进程内复用会撞库锁；
- HTTP 层：子进程内 init_db → ASGITransport 打 app 跑脚本；
- 服务层（懒回收/互斥）：子进程内 init_db → 直接调 services.work_queue / writer_lease。

覆盖验收（P3 任务单 #4 / #6 / #8）：
1. work 幂等入队：同一 (target_type,target_id,work_type) 未完成时重复入队合并，不堆积；
2. claim 租约：领取写入 running + lease_by，未过期的项无法被他人重复 claim（409）；
3. complete CAS 冲突转 conflict：非持有者 complete → 409 且该项转 conflict 态；
4. fail 连续 3 次进 dead_letter（<3 回 pending）；
5. 租约过期懒回收回 pending（claim 前 reap，无后台线程）；
6. agent acquire 互斥与 TTL：被占用 409 + 剩余 TTL，release 后他人可抢。
"""

import os
import subprocess
import sys
import tempfile
import textwrap
from datetime import datetime, timezone, timedelta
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


def run_service_script(script_body: str) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import init_db, async_session\n"
        "async def main():\n"
        "    await init_db()\n"
        + textwrap.indent(bodyscript(script_body), "    ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "p3.db")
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


def _enqueue(c, **kw):
    return f"await c.post('/api/work/enqueue', json={kw!r})"


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

def test_work_enqueue_idempotent():
    proc = run_http_script(
        """
        kw = {"target_type": "note", "target_id": "n1", "work_type": "triage"}
        r1 = await c.post("/api/work/enqueue", json=kw)
        assert r1.status_code == 201, r1.text
        r2 = await c.post("/api/work/enqueue", json=kw)
        assert r2.status_code == 201, r2.text
        assert r1.json()["id"] == r2.json()["id"]  # 合并，不新增
        r = await c.get("/api/work", params={"status": "pending"})
        assert r.json()["total"] == 1, r.json()
        """
    )
    expect_ok(proc)


def test_claim_sets_lease_and_blocks_others():
    proc = run_http_script(
        """
        kw = {"target_type": "note", "target_id": "n1", "work_type": "triage"}
        wid = (await c.post("/api/work/enqueue", json=kw)).json()["id"]

        # A 领取
        r = await c.post(f"/api/work/{wid}/claim", json={"by": "agent:A"})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "running"

        # 未过期，B 不能重复 claim → 409
        r = await c.post(f"/api/work/{wid}/claim", json={"by": "agent:B"})
        assert r.status_code == 409, r.text
        """
    )
    expect_ok(proc)


def test_complete_cas_conflict_transitions_to_conflict():
    proc = run_http_script(
        """
        # --- 成功路径：持有者 A complete → 200 done ---
        kw = {"target_type": "note", "target_id": "n1", "work_type": "triage"}
        wid = (await c.post("/api/work/enqueue", json=kw)).json()["id"]
        await c.post(f"/api/work/{wid}/claim", json={"by": "agent:A"})
        r = await c.post(f"/api/work/{wid}/complete",
                         json={"by": "agent:A", "result": "done", "tokens_used": 120})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "done"
        assert r.json()["tokens_used"] == 120

        # --- 冲突路径：非持有者 B complete → 409，且该项转 conflict（§5.3.6③ 不后写赢）---
        kw2 = {"target_type": "note", "target_id": "n2", "work_type": "triage"}
        wid2 = (await c.post("/api/work/enqueue", json=kw2)).json()["id"]
        await c.post(f"/api/work/{wid2}/claim", json={"by": "agent:A"})
        r = await c.post(f"/api/work/{wid2}/complete", json={"by": "agent:B", "result": "x"})
        assert r.status_code == 409, r.text
        r = await c.get("/api/work", params={"status": "conflict"})
        assert r.json()["total"] == 1, r.json()
        assert r.json()["items"][0]["id"] == wid2  # 状态已转移为 conflict
        """
    )
    expect_ok(proc)


def test_fail_three_times_to_dead_letter():
    proc = run_http_script(
        """
        kw = {"target_type": "note", "target_id": "n1", "work_type": "triage"}
        wid = (await c.post("/api/work/enqueue", json=kw)).json()["id"]
        await c.post(f"/api/work/{wid}/claim", json={"by": "agent:A"})
        for _ in range(3):
            r = await c.post(f"/api/work/{wid}/fail", json={"error": "boom"})
            assert r.status_code == 200, r.text
        r = await c.get("/api/work", params={"status": "dead_letter"})
        assert r.json()["total"] == 1, r.json()
        assert (await c.get("/api/work", params={"status": "dead_letter"})).json()["items"][0]["attempts"] == 3
        """
    )
    expect_ok(proc)


def test_agent_acquire_mutual_exclusion_and_ttl():
    proc = run_http_script(
        """
        # A 抢占
        r = await c.post("/api/agent/acquire", json={"name": "agent:A", "ttl": 300})
        assert r.status_code == 200, r.text
        assert r.json()["acquired"] is True

        # B 抢占失败 → 409 + holder + 剩余 TTL
        r = await c.post("/api/agent/acquire", json={"name": "agent:B"})
        assert r.status_code == 409, r.text
        assert r.json()["holder"] == "agent:A"
        assert r.json()["remaining_seconds"] > 0

        # 状态：holder = A
        r = await c.get("/api/agent/status")
        assert r.json()["holder"] == "agent:A"

        # A 释放
        r = await c.post("/api/agent/release", json={"name": "agent:A"})
        assert r.json()["released"] is True

        # B 现在可抢
        r = await c.post("/api/agent/acquire", json={"name": "agent:B"})
        assert r.status_code == 200, r.text
        assert r.json()["acquired"] is True
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 服务层：租约过期懒回收回 pending
# ---------------------------------------------------------------------------

def test_expired_lease_reaped_back_to_pending():
    proc = run_service_script(
        """
        from datetime import datetime, timezone, timedelta
        from app.services import work_queue as wq
        from app.models.work import WorkItem

        async with async_session() as db:
            item = await wq.enqueue(db, target_type="note", target_id="n1", work_type="triage")
            await db.commit()
            wid = item.id

            claimed = await wq.claim(db, work_type="triage", by="agent:A")
            assert claimed is not None and claimed.status == "running", claimed.status
            await db.commit()

            # 手动把租约改成已过期
            item2 = await db.get(WorkItem, wid)
            item2.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
            await db.commit()

            # 懒回收：过期 running → pending
            n = await wq.reap_expired(db)
            assert n == 1, n

            # 现在 B 可以领到
            claimed2 = await wq.claim(db, work_type="triage", by="agent:B")
            assert claimed2 is not None and claimed2.status == "running", claimed2.status
            assert claimed2.lease_by == "agent:B", claimed2.lease_by
            await db.commit()
        """
    )
    expect_ok(proc)
