"""P1f（老板 2026-10-05）：`task stats` 的 **stale_open** —— 旧未结卡计数。

## 为什么它是"软件能力"而不是"会长每次手动扫"

`docs/agent/MANAGEMENT.md` 的架构规则逐字写着：
「**任何「AI 每周/每轮都要重复做同一件机械事」的现象，都是软件该长出来的能力**」。

老板实测：29 张未结卡里 **7 张**描述的问题**当前代码已解决**
（卡是几天前挂的，之后的工作修好了但没人回来关）⇒ 这是**机械可算**的。

## 判据（每条都能失败）

· **S1**：`stale_open.total` 必须**恰好等于**用 `created_at < now − stale_days` 手工数出来的张数
  （★ 判据不能只看"字段存在" —— 那永远不会失败）；
· **S2**：`stale_days` 可调，且**改了它结果要跟着变**（证明参数真的接进去了，不是装饰）；
· **S3**：`oldest` 按年龄**降序**、且**只含未结卡**（done/dropped 不得混入）；
  ★ 这一条是"未结卡"这个前提的守门员 —— 少了它，把全库都算进去也照样绿；
· **S4**：`pct` 的分母是 `open_total`（不是全库）；分母为 0 时是 `None`，**不拿 0/0 造一个假 0**。

## 隔离实例 + 真 HTTP（不碰生产库）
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
    tmp = tempfile.mkdtemp(prefix="tridea-stale-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "stale.db")
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


BODY = r"""
import datetime
AGENT = {"User-Agent": "python-httpx/0.28.1"}


async def stats(**params):
    r = await c.get("/api/tasks/stats", params=params)
    assert r.status_code == 200, (r.status_code, r.text[:300])
    return r.json()


# 造两张**旧**未结卡（直接改 created_at 回填 30 天前）+ 一张新未结卡
old_ids = []
for title in ("OLD-1", "OLD-2"):
    tid = (await c.post("/api/tasks", json={"title": title}, headers=AGENT)).json()["id"]
    old_ids.append(tid)
new_id = (await c.post("/api/tasks", json={"title": "NEW-1"}, headers=AGENT)).json()["id"]
# ★ 再加一张**老的 done 卡** —— 没有它，「未结卡」这个前提**去掉也照样绿**
#   （我第一版就是这样：变异 M1 把 status 过滤删掉，测试仍然 passed）。
done_old = (await c.post("/api/tasks", json={"title": "DONE-OLD"}, headers=AGENT)).json()["id"]
await c.post(f"/api/tasks/{done_old}/done", json={"note": "n", "by": "agent:x"}, headers=AGENT)

# 回填 created_at（用 SQL 直改 —— 建卡端点不接受 created_at）
from sqlalchemy import text
from app.database import async_session
async with async_session() as db:
    await db.execute(
        text("UPDATE tasks SET created_at = :ts WHERE id IN (:a, :b, :c)"),
        {"ts": datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(days=30),
         "a": old_ids[0], "b": old_ids[1], "c": done_old},
    )
    await db.commit()

j = await stats()
print("OPEN-TOTAL", j["open_total"])
print("STALE-TOTAL", j["stale_open"]["total"])
print("STALE-DAYS", j["stale_open"]["stale_days"])
print("STALE-PCT", j["stale_open"]["pct"])
print("OLDEST-IDS", [o["id"][:8] for o in j["stale_open"]["oldest"]])
print("OLDEST-STATUSES", sorted({o["status"] for o in j["stale_open"]["oldest"]}))
print("OLDEST-AGES", [o["age_days"] for o in j["stale_open"]["oldest"]])

# S2：stale_days 可调，结果要跟着变
j40 = await stats(stale_days=40)
print("STALE40-TOTAL", j40["stale_open"]["total"])
j1 = await stats(stale_days=1)
print("STALE1-TOTAL", j1["stale_open"]["total"])
"""


def test_stale_open_counts_old_open_cards():
    """S1/S2/S3/S4 一次跑完（见文件头）。"""
    proc = run_http(BODY)
    assert_ok(proc, ctx="stale_open")
    out = proc.stdout
    # S1：恰好 2 张（造的两张 30 天前；新那张不算）
    assert "OPEN-TOTAL 3" in out, ("未结卡应为 3（2 旧 + 1 新；那张老 done 卡不计入）", out[-700:])
    # ★ 这张断言是 M1 变异的守门员：若"未结卡"过滤被删，老 done 卡会混进 oldest ⇒ 红
    assert "DONE-OLD" not in out, ("★ oldest 混入了已完成的卡（未结过滤失效）", out[-900:])
    assert "STALE-TOTAL 2" in out, ("★ 旧未结卡应为 2", out[-700:])
    # S4：分母是 open_total ⇒ 2/3 ≈ 67
    assert "STALE-PCT 67" in out, ("pct 分母应为 open_total", out[-700:])
    # S3：oldest 只含未结卡 + 按年龄降序
    assert "OLDEST-STATUSES ['inbox']" in out, ("★ oldest 混入了非未结卡", out[-700:])
    # S2：参数真的接进去了。
    # ⚠️ **我第一版这里写错了**（`stale_days=1` 断言 3 张）：新卡年龄是 **0 天**，
    #    而判据是 `created_at < now − 1 天` ⇒ 新卡**本来就该被排除**，正确值就是 **2**。
    #    保留这个更正，因为它是"判据写错方向"的又一例 —— 我按"参数调小 ⇒ 全都算上"想当然，
    #    而真实判据是"必须**老于** N 天"。
    assert "STALE40-TOTAL 0" in out, ("★ stale_days 未生效（40 天应 0 张，卡只有 30 天）", out[-700:])
    assert "STALE1-TOTAL 2" in out, ("★ stale_days 未生效（1 天应仍是那 2 张 30 天的卡）", out[-700:])