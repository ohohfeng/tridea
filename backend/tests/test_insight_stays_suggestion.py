"""老板 2026-10-06 定调：**建议页停在「建议阶段」；落卡 = 开始「计划」**。

老板逐字：
> 「建议页面他就应该停留在**建议阶段**，落卡的话，那就是开始**计划**了。」
> 「**建议页面 不应该直接生成任务卡片的，只有通过授权的才能写成任务卡片。**
>  不然任务卡片上面会挂很多没有授权的任务，导致混淆。」

## 缺陷（实测）

修前 `POST /insights/{id}/adopt` **直接建 `Task(status=inbox)`** ——
点一下「采纳」就把"开始计划"这个决定替人做了。
佐证：62 张升级信号**只被采纳过 2 次**（且那 2 张不是升级类）——
因为没人会去"采纳"一条"要不要升级"，那不是待办。

## 判据（★ V1/V2 必须成对）

| # | 判据 |
|---|---|
| **V1** | 采纳 ⇒ `state=adopted` 且 **tasks 行数不变**（不建卡） |
| **V2** | 转任务 ⇒ **恰好 +1 张卡** |
| **V3** | 重复转 ⇒ **仍只 1 张**（幂等） |
| **V4** | **未采纳**就转 ⇒ **409**（不能跳过"判断"直接"计划"） |

★ **V1 与 V2 必须成对**：只断言 V1（"采纳不建卡"）的话，
把 `to_task` 也改坏（永远不建卡）照样绿 —— 那是把功能砍了，不是改对了。

隔离实例 + 真 HTTP（不碰生产库）。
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

_TEMPLATE = (
    "import asyncio, os, sys\n"
    "sys.path.insert(0, r'@@BACKEND@@')\n"
    "import app.models\n"
    "from app.database import init_db\n"
    "import httpx\n"
    "async def main():\n"
    "    await init_db()\n"
    "    from app.main import app\n"
    "    transport = httpx.ASGITransport(app=app)\n"
    "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
    "@@BODY@@"
    "\nasyncio.run(main())\n"
)


def run_http(script_body: str) -> subprocess.CompletedProcess[str]:
    script = _TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@", textwrap.indent(bodyscript(script_body), "        ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-totask-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "t.db")
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


BODY = r"""
AGENT = {"User-Agent": "python-httpx/0.28.1"}


async def task_count():
    r = await c.get("/api/tasks", params={"size": 500})
    return r.json()["total"]


async def mk_insight(title):
    r = await c.post("/api/insights", json={
        "kind": "optimize", "writer": "agent:upstream-check", "title": title,
        "rationale": "测试理由", "evidence": ["doc:x"], "confidence": 0.8, "model": "m"},
        headers=AGENT)
    assert r.status_code == 201, (r.status_code, r.text[:300])
    return r.json()["id"]


n0 = await task_count()
print("N0", n0)
iid = await mk_insight("建议 A")

# V4：未采纳就转任务 ⇒ 409
r = await c.post(f"/api/insights/{iid}/to_task", json={"by": "agent:x"}, headers=AGENT)
print("V4", r.status_code)

# V1：采纳 ⇒ 不建卡
r = await c.post(f"/api/insights/{iid}/adopt", json={"by": "agent:x", "note": "值得做"}, headers=AGENT)
assert r.status_code == 200, (r.status_code, r.text[:300])
print("V1-STATE", r.json().get("state"))
print("V1-IS-INSIGHT", "state" in r.json() and "title" in r.json())
print("V1-N", await task_count())

# V2：转任务 ⇒ 恰好 +1
r = await c.post(f"/api/insights/{iid}/to_task", json={"by": "agent:x"}, headers=AGENT)
assert r.status_code == 200, (r.status_code, r.text[:300])
print("V2-N", await task_count())
print("V2-SOURCE", r.json().get("source", "").startswith("insight:"))

# V3：重复转 ⇒ 幂等
r = await c.post(f"/api/insights/{iid}/to_task", json={"by": "agent:x"}, headers=AGENT)
print("V3-N", await task_count())

# ★ V5（**生产实测抓到的 500**）：对一条**已采纳且已转任务**的建议再 adopt。
#   那是新语义下的常见态（卡已经建好了），而既有测试没覆盖 ⇒
#   我第一版在幂等分支里 `return existing`（**Task**），而本端点 `response_model=InsightResponse`
#   ⇒ FastAPI 校验失败 ⇒ **500**。
#   判据：必须 **200**，且返回体是 Insight（有 state、没有 task 的 status）。
r = await c.post(f"/api/insights/{iid}/adopt", json={"by": "agent:x"}, headers=AGENT)
print("V5", r.status_code)
body = r.json() if r.status_code == 200 else {}
print("V5-HAS-STATE", "state" in body)
print("V5-N", await task_count())
"""


def test_insight_stays_a_suggestion_until_explicitly_turned_into_a_task():
    """V1/V2/V3/V4 —— 见文件头（V1 与 V2 必须成对）。"""
    proc = run_http(BODY)
    assert_ok(proc, ctx="建议→任务 生命周期")
    out = proc.stdout
    # V4：跳过"判断"直接"计划" ⇒ 拒
    assert "V4 409" in out, ("★ 未采纳就能转任务（跳过了建议阶段）", out[-800:])
    # V1：采纳不建卡
    assert "V1-STATE adopted" in out, ("采纳后 state 应为 adopted", out[-800:])
    assert "V1-IS-INSIGHT True" in out, ("adopt 应返回 Insight（不是 Task）", out[-800:])
    assert "V1-N 0" in out, ("★ 采纳不该建卡（tasks 行数应不变）", out[-800:])
    # V2：转任务恰好 +1 —— ★ 与 V1 成对，防止"两边都不建卡"假绿
    assert "V2-N 1" in out, ("★ 转任务应恰好建 1 张卡", out[-800:])
    assert "V2-SOURCE True" in out, ("卡应带 source=insight:<id>（来源凭据）", out[-800:])
    # V3：幂等
    assert "V3-N 1" in out, ("★ 重复转任务不该建第二张", out[-800:])
    # ★ V5：已采纳+已转任务后再 adopt ⇒ 200（不是 500）
    assert "V5 200" in out, ("★ 对已采纳且已转任务的建议再 adopt 报错（生产实测是 500）", out[-800:])
    assert "V5-HAS-STATE True" in out, ("adopt 必须返回 Insight（含 state）", out[-800:])
    assert "V5-N 1" in out, ("重复 adopt 不该建卡", out[-800:])
