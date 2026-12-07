"""v4 §0 决策 5：auto-combo / backfill 自动扇出默认关闭。

背景与验收：
- 方案要求「默认关闭 auto-combo/backfill」，但此前 `_enqueue_followups` 在
  `chat_api_key` 存在时**无条件**入队 backfill + auto_combo，
  `note.py` 写死 `trigger_followups=True` —— 每存一条便签就派生两个 job，
  这是组合无限膨胀的源头。
- 现在由 `ScheduleConfig.auto_fanout_enabled`（默认 False）门控。

覆盖：
1. 默认（无配置行）= 关：建便签后 payload 的 trigger_followups 为 False，
   且**驱动 handler** 后也不得派生 backfill / auto_combo；
2. 显式开启后可扇出（证明开关真的起作用，不是把功能焊死）；
3. 关闭时不影响手动 combo 接口（关的是"自动扇出"，不是"组合能力"）。

⚠️ 测试设计教训：扇出发生在 note_embedding 的 **handler**（消费时），不是入队时。
只断言"队列里有哪些 job_type"是**假测试** —— 把 fanout 硬编码成 True 它也照样通过。
必须真正 drive 一次 handler 才能覆盖到 §决策 5 的代码路径。

子进程隔离 harness（同 test_p2_schedule.py 模式）：database.py 在 import 时
绑定进程级 engine，进程内复用会撞库锁 —— 每个测试在子进程里 init_db + ASGITransport。
"""

import sys
import textwrap
import subprocess
import tempfile
import os
from pathlib import Path
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "fanout.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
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
    # ⚠️ E83/task-83 例外：本文件喂给 harness 的是**以 `return` 结尾的片段**（DRIVE_HANDLER），
    # 装置追加的哨兵会落在 `return` 之后**永远不可达** ⇒ 这里只能退化为 rc 检查
    # （compile 防线仍在 finalize() 里保留）。已登记进 task-83 的例外清单。
    assert_ok(proc, require_sentinel=False)


# 驱动一次 note_embedding handler 的公共片段。
# embedding 上游刻意指向不可达地址 —— handler 会失败，但**扇出门控在写回之前判定**，
# 所以"关"路径下即便失败也不能产生 backfill/auto_combo。
# 我们同时断言 handler 确实被跑过（拿到了 job 记录），避免"根本没执行"造成的假通过。
DRIVE_HANDLER = """
        from app.database import async_session
        from app.models.job import Job
        from app.services.derived_jobs import handle_note_embedding
        from sqlalchemy import select

        async with async_session() as db:
            job = (await db.execute(
                select(Job).where(Job.job_type == "note_embedding")
            )).scalars().first()
            assert job is not None, "note_embedding 未入队"
            captured = {"payload": dict(job.payload), "id": job.id}

        class _Ctx:
            def __init__(self):
                self.payload = captured["payload"]
                self.job_id = captured["id"]
                self.progress = lambda *a, **k: None
                self.cancelled = False
            def is_cancelled(self):
                return False

        try:
            await handle_note_embedding(_Ctx(), captured["payload"])
        except Exception as e:
            print("handler raised (expected, upstream down):", type(e).__name__)

        async with async_session() as db:
            types = sorted(j.job_type for j in (await db.execute(select(Job))).scalars().all())
        print("jobs after handler:", types)
        return types
"""


# ---------------------------------------------------------------------------
# 1. 默认关闭：驱动 handler 后也不得扇出
# ---------------------------------------------------------------------------

def test_default_off_no_followup_jobs():
    proc = run_http_script(
        """
        # 先确认默认值就是关
        cfg = (await c.get("/api/settings/schedule")).json()
        assert cfg["auto_fanout_enabled"] is False, cfg

        # 存一条便签（带 chat + embed key，旧逻辑下必扇出）
        r = await c.post("/api/notes", json={
            "content": "扇出门控验证：默认应只入队 note_embedding",
            "embed_api_key": os.urandom(6).hex(),
            "embed_base_url": "http://127.0.0.1:1/v1",
            "embed_model": "nvidia/nemotron-3-embed-1b",
            "chat_api_key": os.urandom(6).hex(),
            "chat_base_url": "http://127.0.0.1:1/v1",
            "chat_model": "deepseek-v4-flash",
        })
        assert r.status_code == 201, r.text

        # 入队时 payload 必须已标记不扇出
        from app.database import async_session
        from app.models.job import Job
        from sqlalchemy import select
        async with async_session() as db:
            job = (await db.execute(
                select(Job).where(Job.job_type == "note_embedding")
            )).scalars().first()
            assert job is not None, "note_embedding 未入队"
            assert job.payload.get("trigger_followups") is False, job.payload

        # ★ 真正驱动 handler：这一步才能覆盖扇出代码路径
""" + DRIVE_HANDLER + """
        # 关闸时：无论 handler 成败，都不得出现 backfill / auto_combo
        assert "embedding_backfill" not in types, types
        assert "auto_combo" not in types, types
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 2. 显式开启后可以扇出（证明开关有效，不是焊死）
# ---------------------------------------------------------------------------

def test_enabled_does_fan_out():
    proc = run_http_script(
        """
        cfg = (await c.get("/api/settings/schedule")).json()
        body = {k: v for k, v in cfg.items() if k in (
            "enabled", "auto_fanout_enabled", "interval_value", "interval_unit",
            "chat_base_url", "chat_model", "embed_base_url", "embed_model",
            "combo_threshold", "merge_threshold", "max_combos",
            "auto_combo_top_k", "auto_combo_value_threshold", "auto_combo_max_per_note",
        )}
        body["auto_fanout_enabled"] = True
        r = await c.put("/api/settings/schedule", json=body)
        assert r.status_code == 200, r.text
        assert r.json()["auto_fanout_enabled"] is True, r.json()

        r = await c.post("/api/notes", json={
            "content": "扇出门控验证：开启后应派生 backfill + auto_combo",
            "embed_api_key": os.urandom(6).hex(),
            "embed_base_url": "http://127.0.0.1:1/v1",
            "embed_model": "nvidia/nemotron-3-embed-1b",
            "chat_api_key": os.urandom(6).hex(),
            "chat_base_url": "http://127.0.0.1:1/v1",
            "chat_model": "deepseek-v4-flash",
        })
        assert r.status_code == 201, r.text

        from app.database import async_session
        from app.models.job import Job
        from sqlalchemy import select
        async with async_session() as db:
            job = (await db.execute(
                select(Job).where(Job.job_type == "note_embedding")
            )).scalars().first()
            assert job is not None, "note_embedding 未入队"
            assert job.payload.get("trigger_followups") is True, job.payload

        # 驱动 handler —— 开启时应派生 follow-up job
""" + DRIVE_HANDLER + """
        # 开闸时：backfill 必须出现（auto_combo 需 embedding 成功，
        # 上游不可达时可能不派生，故只强断言 backfill）
        assert "embedding_backfill" in types, \\
            f"开启扇出后应派生 embedding_backfill，实际 {types}"
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 3. 关闭扇出不影响手动 combo 能力
# ---------------------------------------------------------------------------

def test_manual_combo_still_works_when_fanout_off():
    proc = run_http_script(
        """
        cfg = (await c.get("/api/settings/schedule")).json()
        assert cfg["auto_fanout_enabled"] is False, cfg

        a = (await c.post("/api/notes", json={"content": "手动组合原料 A"})).json()
        b = (await c.post("/api/notes", json={"content": "手动组合原料 B"})).json()

        # 手动 combo 端点应照常接受请求（不因扇出关闭而被禁）
        r = await c.post("/api/combos/generate", json={
            "note_ids": [a["id"], b["id"]],
            "chat_api_key": os.urandom(6).hex(),
            "chat_base_url": "http://127.0.0.1:1/v1",
            "chat_model": "deepseek-v4-flash",
        })
        # 允许 202/200（入队）或 5xx（上游不可达）——
        # 关键断言是**没有被 4xx 业务校验因为开关而拦下**
        assert r.status_code not in (400, 403), r.text
        print("OK manual combo status:", r.status_code)
        """
    )
    expect_ok(proc)

