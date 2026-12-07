"""卡 e0753745 / 老板裁决 R-20261001-14 ②：**卡面必须能看出「同源复核」**（开闸的前半步）。

## 修前的形态（实测）

`done` 端点把复核信息写两处：`tasks.checked_by/check_method`（列）与 `activity.detail`
（`unchecked` / `same_source_check`）。而**卡面只读列** ⇒ 一张"自己开卡 + 自己实现 +
自己复核 + 自己结算"的卡，两列都齐 ⇒ 徽标显示 **「已复核」**，与真·独立复核**长得一模一样**。
"同源"这个事实只躺在 activity 里，要翻日志才看得见 —— 这正是"开闸前必须先修"的那件：
否则开闸之后，人会为了过闸随便填一个 `checked_by`，而卡面依旧分辨不出。

## 本文件的判据（**回读响应里的结构性字段**，不看文案）

五态各一张卡，逐个断言 `review_state`：

| 场景 | 期望 `review_state` |
|---|---|
| 未完成（inbox） | `none` |
| done 但没给 checked_by | `unchecked` |
| done 给了 checked_by 没给 check_method | `partial` |
| done 给了成对凭据、且 checked_by == 实现者 | `same_source` |
| done 给了成对凭据、且 checked_by != 实现者 | `checked` |

外加两条：**列表端点也要带上**（否则卡面拿不到）；**旧响应（缺列）回落列判据**。

子进程 + 临时库 + ASGITransport（不碰生产库/端口）。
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

_TEMPLATE = (
    "import asyncio, os, sys\n"
    "sys.path.insert(0, r'@@BACKEND@@')\n"
    "import app.models\n"  # noqa: F401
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
    tmp = tempfile.mkdtemp(prefix="tridea-revstate-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "revstate.db")
    env.pop("TRIDEA_TOKEN", None)
    env.pop("TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


BODY = r"""
AGENT = {"User-Agent": "python-httpx/0.28.1"}


async def mk(title):
    r = await c.post("/api/tasks", json={"title": title, "source": "agent:impl"}, headers=AGENT)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def done(tid, body):
    r = await c.post(f"/api/tasks/{tid}/done", json={"note": "n", **body}, headers=AGENT)
    assert r.status_code == 200, (r.status_code, r.text[:300])
    return r.json()


async def face(tid):
    j = (await c.get(f"/api/tasks/{tid}")).json()
    return j["review_state"], j.get("review_state_label")


# ① 未完成
a = await mk("未完成")
assert await face(a) == ("none", "未完成"), await face(a)

# ② done 无凭据
b = await mk("无凭据")
await done(b, {"by": "agent:impl"})
assert (await face(b))[0] == "unchecked", await face(b)

# ③ 半凭据（只给 checked_by）
d = await mk("半凭据")
await done(d, {"by": "agent:impl", "checked_by": "agent:other"})
assert (await face(d))[0] == "partial", await face(d)

# ④ 同源（自己实现 + 自己复核）—— **本卡的主角**
e = await mk("同源")
await c.patch(f"/api/tasks/{e}", json={"status": "doing", "by": "agent:impl"}, headers=AGENT)
await done(e, {"by": "agent:impl", "checked_by": "agent:impl", "check_method": "test"})
st, label = await face(e)
assert st == "same_source", (st, label)
assert "同源" in (label or ""), label

# ⑤ 独立复核
f = await mk("独立")
await c.patch(f"/api/tasks/{f}", json={"status": "doing", "by": "agent:impl"}, headers=AGENT)
await done(f, {"by": "agent:impl", "checked_by": "agent:other", "check_method": "probe"})
st5, label5 = await face(f)
assert st5 == "checked", (st5, label5)
# ⚠️ 文案在 P-02（2026-10-05）改了：原「已复核（**独立**）」→「已复核（**非同源声明**）」。
# 原因（第 3 轮对抗复核实测）：`checked` 的三个锚点（账本 / done_by / by）**全是自报字符串**，
# 一次 POST 即可伪造 ⇒ **"独立"这个词是我们给不出的保证**，继续写它 = 卡面替无法验证的命题背书。
assert "非同源声明" in (label5 or ""), label5

# ⑥ 列表端点也必须带上（否则卡面拿不到）
items = (await c.get("/api/tasks", params={"size": 50})).json()["items"]
assert items and all("review_state" in x for x in items), items[:1]
assert any(x["review_state"] == "same_source" for x in items), "列表里应能看到同源那张"

print("REVSTATE-OK")
"""


def test_review_state_is_exposed_on_every_read_path():
    """★ 主判据：五态逐个回读 + 列表端点也带（结构字段，不看文案）。"""
    r = run_http(BODY)
    assert_ok(r)
    assert "REVSTATE-OK" in r.stdout, r.stdout[-2000:]


def test_mutation_without_same_source_branch_breaks_it():
    """★ 负向对照：把"同源"那一支摘掉（内存变异）⇒ 主判据必须红。

    这条防的是"永不失败的自检"：若哪天有人把 `same_source` 分支删掉，
    而测试恰好只断言"done 的有复核"，那"自己复核自己"又会伪装成独立复核。
    变异**只改子进程内存里的模块属性**，不写回源文件。
    """
    body = r"""
import app.api.tasks_ext as te
te.REVIEW_STATE_LABELS["same_source"] = "已复核（独立）"   # 抹掉区分
_orig = te._attach_review_state
async def _mut(tasks, db):
    await _orig(tasks, db)
    for t in tasks:
        if t.review_state == "same_source":
            t.review_state = "checked"
te._attach_review_state = _mut
import app.api.tasks as tt
tt._attach_review_state = _mut
r = await c.post("/api/tasks", json={"title": "m", "source": "agent:m"}, headers={"User-Agent": "python-httpx/0.28.1"})
tid = r.json()["id"]
await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": "agent:m"}, headers={"User-Agent": "python-httpx/0.28.1"})
await c.post(f"/api/tasks/{tid}/done", json={"note": "n", "by": "agent:m", "checked_by": "agent:m", "check_method": "test"}, headers={"User-Agent": "python-httpx/0.28.1"})
j = (await c.get(f"/api/tasks/{tid}")).json()
assert j["review_state"] == "checked", ("变异未生效 ⇒ 本对照失去判别力", j["review_state"])
print("MUTANT-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "MUTANT-OK" in r.stdout, r.stdout[-2000:]
