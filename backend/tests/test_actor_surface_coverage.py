"""E86 第二轮复核发现 (b)/(c) 的守卫：**actor 的每个写入面都必须过同一套判据**。

为什么要有这条：E86 收紧 `by` / `checked_by` / 领取者 / 建卡 `source` / 谱系 actor 之后，
复核者逐个实测发现**还有三个口开着**（隔离实例实测，不碰生产）：
  · `POST /api/insights` 的 `writer` —— 兄弟写入体（adopt/dismiss/revise 的 `by`）都挂了判据，
    唯独建卡本体没挂：`writer="hermes"` / `writer="agent:x;DROP--"` 都 201 落库；
  · `POST`/`PATCH /api/projects` 的 `X-Actor` 头 —— `_audit_actor` 只判"是非空 str"；
  · `POST /api/specs/ingest` 的 `by` —— 它以 `validate_explicit=False` 特批绕过 `_validate_actor`。

本文件把"actor 面"逐个钉住。**方法统一**：能在隔离实例上打的就打真实请求；
纯 schema 形态的用模型直接校验。不碰生产库。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(BACKEND_ROOT))

DIRTY = "agent:x;DROP--"
BARE = "hermes"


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
        "    t = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=t, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(script_body), "        ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "actorsurface.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        return subprocess.run([PYTHON, "-c", finalize(script)], cwd=BACKEND_ROOT, env=env,
                              text=True, capture_output=True, check=False)


def test_insights_writer_channel_is_validated():
    """`POST /api/insights` 的 `writer` 是 actor 通道 —— 复核实测它漏挂判据（201 接受脏值）。"""
    proc = run_http_script(
        """
        good = {"kind": "optimize", "title": "t", "writer": "agent:e86",
                "model": "m", "confidence": 0.5, "evidence": ["note:x"]}
        for bad in ("hermes", "agent:x;DROP--", "agent:has space"):
            r = await c.post("/api/insights", json={**good, "writer": bad})
            assert r.status_code == 422, (bad, r.status_code, r.text[:200])
        # 合法 writer 仍放行（别把正常调用一起拒了）
        r = await c.post("/api/insights", json=good)
        assert r.status_code in (200, 201), (r.status_code, r.text[:300])
        print("INSIGHT-WRITER-OK")
        """
    )
    assert_ok(proc)
    assert "INSIGHT-WRITER-OK" in proc.stdout, proc.stdout + proc.stderr


def test_project_audit_actor_header_is_validated():
    """`X-Actor` 头（项目写端点的审计身份）也必须过同一套判据。"""
    proc = run_http_script(
        """
        body = {"name": "E86 project", "slug": "e86-actorsurface"}
        for bad in ("hermes", "agent:x;DROP--", "agent:has space"):
            r = await c.post("/api/projects", json=body, headers={"X-Actor": bad})
            assert r.status_code == 422, (bad, r.status_code, r.text[:200])
            assert "X-Actor" in r.text, (bad, r.text[:200])
        # 合法 X-Actor 仍放行
        r = await c.post("/api/projects", json=body, headers={"X-Actor": "agent:e86"})
        assert r.status_code in (200, 201), (r.status_code, r.text[:300])
        # 不带头也照旧（回落 human）—— 别把开放模式打断
        r2 = await c.post("/api/projects", json={"name": "E86 p2", "slug": "e86-actorsurface-2"})
        assert r2.status_code in (200, 201), (r2.status_code, r2.text[:300])
        print("PROJECT-ACTOR-OK")
        """
    )
    assert_ok(proc)
    assert "PROJECT-ACTOR-OK" in proc.stdout, proc.stdout + proc.stderr


def test_spec_ingest_by_is_now_full_actor_judged():
    """`spec_ingest.by` **已收紧**（卡 `539e61cc` / `c3700337` 定夺结果）。

    历史：E85 时这里只查"形态"（必须 `agent:` 前缀 + 无 CR/LF/NUL），**不查字符集与长度** ——
    理由是当时要"行为零变化"。代价是它成了**唯一一个身份值域比别处宽的入口**，
    即本仓反复消灭的"同一概念在 N 个入口只挂 M 处判据"。

    **定夺依据（Lead 2026-09-26 拍板，属授权"自行判断"范围）**：
      ① 它与 `by`/`checked_by`/claim/writer/X-Actor/work.by 是**同一概念**，值域必须同集合；
      ② **收紧前已普查存量**：全库 activity_log 里 agent: 形态的长值/特殊字符 = **0**
         （仅有的非常规值是裸 `hermes` 12 行 + `env:vm2` 1 行，两者都**不走这个端点**）
         ⇒ 收紧**不误伤任何存量**；③ 顺带把长度上界统一（卡 `c3700337` 的那条不一致也一并消掉）。
    """
    from pydantic import ValidationError

    from app.api.spec_ingest import SpecIngestBody

    # 形态判据仍在
    for bad in ("human", "", "agent:", "agent:a\nb", "agent:a\x00b"):
        with pytest.raises(ValidationError):
            SpecIngestBody(name="n", spec_markdown="m", by=bad)
    # **新增**：字符集与长度也管（这正是本次收紧的部分）
    for bad in ("agent:x;DROP--", "agent:has space", "agent:" + "a" * 200, "agent:o'brien"):
        with pytest.raises(ValidationError):
            SpecIngestBody(name="n", spec_markdown="m", by=bad)
    # 合法值仍放行
    for good in ("agent:dsh-b", "agent:hermes-cron", "agent:" + "a" * 64):
        SpecIngestBody(name="n", spec_markdown="m", by=good)

def test_work_queue_actor_channels_are_validated():
    """E86 第三轮复核发现（同族第四个漏口）：`WorkClaimBody.by` / `WorkCompleteBody.by` /
    `AgentAcquireBody.name` 三个身份通道都没挂判据（实测裸名与分号注入 全 200 落库）。

    `by` 在这里不是标记：`claim` 写进 `lease_by`，`complete` 拿它做 CAS 匹配 ⇒
    脏值会让"谁领的"这条审计线索不可信。
    """
    proc = run_http_script(
        """
        # 建两个工作项（每条 claim 用不同 target，避开幂等合并）
        ids = []
        for i in (1, 2):
            r = await c.post("/api/work/enqueue", json={
                "target_type": "note", "target_id": f"e86-t{i}", "work_type": "triage"})
            assert r.status_code in (200, 201), r.text[:200]
            ids.append(r.json()["id"])

        # ① claim 的 by：脏值必须 422（且不能落 lease_by）
        for bad in ("hermes", "agent:x;DROP--", "agent:o" + chr(39) + "brien"):
            r = await c.post(f"/api/work/{ids[0]}/claim", json={"by": bad})
            assert r.status_code == 422, (bad, r.status_code, r.text[:200])
        # 合法 by 放行
        r = await c.post(f"/api/work/{ids[0]}/claim", json={"by": "agent:e86"})
        assert r.status_code in (200, 201), (r.status_code, r.text[:200])

        # ② complete 的 by：脏值 422
        for bad in ("hermes", "agent:x;DROP--"):
            r = await c.post(f"/api/work/{ids[0]}/complete", json={"by": bad, "result": "x"})
            assert r.status_code == 422, (bad, r.status_code, r.text[:200])

        # ③ writer lease acquire 的 name：脏值 422（注释写的就是 agent:<name> | human）
        for bad in ("hermes", "agent:x;DROP--"):
            r = await c.post("/api/agent/acquire", json={"name": bad})
            assert r.status_code == 422, (bad, r.status_code, r.text[:200])
        r = await c.post("/api/agent/acquire", json={"name": "agent:e86"})
        assert r.status_code in (200, 201), (r.status_code, r.text[:200])
        print("WORK-ACTOR-OK")
        """
    )
    assert_ok(proc)
    assert "WORK-ACTOR-OK" in proc.stdout, proc.stdout + proc.stderr


def test_insight_writer_error_message_names_its_own_field():
    """复核提的小瑕疵：`writer` 通道的报错文案曾写 "by must be ..."（字段名不一致）。"""
    from pydantic import ValidationError

    from app.schemas.insight import InsightCreate

    with pytest.raises(ValidationError) as ei:
        InsightCreate(kind="optimize", title="t", writer="agent:x;DROP--",
                      model="m", confidence=0.5, evidence=["note:x"])
    assert "writer" in str(ei.value), str(ei.value)

def test_patch_task_by_channel_is_validated():
    """E86 第四轮复核发现（同族第五个漏口）：`PATCH /api/tasks/{id}` 的 `by` 无人校验。

    实测（隔离实例）：脏 `by` **全 200** 并落进 `activity_log.actor`；
    同批对照 note/done/建卡 source/steps 都是 422 —— 唯独这条放行。
    根因：`by` 只在**领取路径**（非 doing → doing）经 `_validate_claim_actor`，非领取路径没人管。
    """
    proc = run_http_script(
        """
        t = (await c.post("/api/tasks", json={"title": "E86 patch by", "source": "agent:e86"})).json()
        tid = t["id"]
        for bad in ("hermes", "agent:x;DROP--", "agent:o" + chr(39) + "brien"):
            r = await c.patch(f"/api/tasks/{tid}", json={"by": bad, "priority": 1})
            assert r.status_code == 422, (bad, r.status_code, r.text[:200])
        # ⚠️ 关键回归：**不传 by** 的既有 PATCH 必须照旧成功（by 是 Optional）
        r = await c.patch(f"/api/tasks/{tid}", json={"priority": 2})
        assert r.status_code == 200, (r.status_code, r.text[:200])
        # 合法 by 放行（顺带证明非领取路径的合法写入没被误伤）
        r = await c.patch(f"/api/tasks/{tid}", json={"by": "agent:e86", "priority": 3})
        assert r.status_code == 200, (r.status_code, r.text[:300])
        assert r.json()["priority"] == 3, r.json().get("priority")
        print("PATCH-BY-OK")
        """
    )
    assert_ok(proc)
    assert "PATCH-BY-OK" in proc.stdout, proc.stdout + proc.stderr


def test_step_endpoints_enforce_charset_at_endpoint_layer():
    """复核未验项 2：`StepCreateBody.by` / `StepStatusUpdate.by` **模型层没有**判据，
    但端点在 `_resolve_write_actor` 里过了同一套 —— 故实测应是 422。

    这条用例的意义：把"判据落在端点层"**登记成事实**（复核者提的"判据位置二义性"——
    只扫模型层会把它们**假红**判成漏口）。同时它也证明 `StepStatusUpdate` 那条路径确实被覆盖
    （复核者当时因为拿不到 step id 而列为未验）。
    """
    proc = run_http_script(
        """
        t = (await c.post("/api/tasks", json={"title": "E86 steps by", "source": "agent:e86"})).json()
        tid = t["id"]
        # 建步：脏 by 必须 422（模型层无判据，端点层拦）
        for bad in ("hermes", "agent:x;DROP--"):
            r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "s1", "by": bad})
            assert r.status_code == 422, (bad, r.status_code, r.text[:200])
        # 合法 by 建步，并从响应里取 step 列表拿 id（复核者当时正是卡在这）
        r = await c.post(f"/api/tasks/{tid}/steps", json={"title": "s1", "by": "agent:e86"})
        assert r.status_code == 200, (r.status_code, r.text[:200])
        items = r.json().get("items") or []
        assert items, r.json()
        sid = items[0]["id"]
        # 改步状态：脏 by 同样必须 422（这是复核者未验到的那条）
        for bad in ("hermes", "agent:x;DROP--"):
            r = await c.patch(f"/api/tasks/steps/{sid}", json={"status": "in_progress", "by": bad})
            assert r.status_code == 422, (bad, r.status_code, r.text[:200])
        # 合法 by 放行
        r = await c.patch(f"/api/tasks/steps/{sid}", json={"status": "in_progress", "by": "agent:e86"})
        assert r.status_code == 200, (r.status_code, r.text[:300])
        print("STEP-BY-OK")
        """
    )
    assert_ok(proc)
    assert "STEP-BY-OK" in proc.stdout, proc.stdout + proc.stderr
