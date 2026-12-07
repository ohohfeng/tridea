"""`POST /api/tasks/{id}/review` 契约（WS-E，2026-10-23）。

## 它解的真问题

生产 `unchecked_done.total = 60`，而且**没有任何路径能减小它**：
`done` 对已完成的卡走 `duplicate_complete`（只记 activity、**不落凭据**），
`PATCH` 又显式拒绝 `checked_by/check_method/checked_at`。
⇒ 「待复核」是个只增不减的列表。本端点就是那条缺失的写路径。

## 本文件守的六件事（判据落在**响应结构字段 / HTTP 码 / 数据库事实增量**上，不看文案）

| # | 场景 | 期望 |
|---|---|---|
| 1 | done + 未复核，复核者独立 | 200，`review_state=checked`，`unchecked_done` **减 1** |
| 2 | `checked_by` == 实现者 | **422**，且凭据**不动**（不是"写一半"） |
| 3 | `checked_by` == 开卡人 | **422** |
| 4 | 对非 done 卡复核 | **409**（状态冲突，不是 422） |
| 5 | 重复复核 | 200，事实**不变**（`checked_at` 一字不差） |
| 6 | 非法 `check_method` / 空 `note` | **422** |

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


def run_http(script_body: str):
    script = _TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@", textwrap.indent(bodyscript(script_body), "        ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-review-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "review.db")
    env.pop("TRIDEA_TOKEN", None)
    env.pop("TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


BODY = r"""
AGENT = {"User-Agent": "python-httpx/0.28.1"}


async def mk(title, creator="agent:creator"):
    r = await c.post("/api/tasks", json={"title": title, "source": creator}, headers=AGENT)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def start(tid, impl="agent:impl"):
    r = await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": impl}, headers=AGENT)
    assert r.status_code == 200, (r.status_code, r.text[:300])


async def finish(tid, impl="agent:impl"):
    r = await c.post(f"/api/tasks/{tid}/done", json={"note": "做完了", "by": impl}, headers=AGENT)
    assert r.status_code == 200, (r.status_code, r.text[:300])
    return r.json()


async def review(tid, **body):
    payload = {"note": "复核过了", **body}
    return await c.post(f"/api/tasks/{tid}/review", json=payload, headers=AGENT)


async def card(tid):
    return (await c.get(f"/api/tasks/{tid}")).json()


async def unchecked_total():
    s = (await c.get("/api/tasks/stats")).json()
    return s["unchecked_done"]["total"]


async def mk_done(title):
    tid = await mk(title)
    await start(tid)
    await finish(tid)
    j = await card(tid)
    assert j["review_state"] == "unchecked", j["review_state"]
    return tid


# ── ① 独立复核成功：凭据落库 + review_state 翻转 + unchecked_done 减 1 ──
a = await mk_done("可复核卡")
# 基线必须取在**建卡之后、复核之前**：早取会得到 0，减 1 就变成 -1（判据写反了）
before = await unchecked_total()
assert before >= 1, f"做完但未复核的卡应计入 unchecked_done，实际 {before}"
r = await review(a, by="agent:rev", checked_by="agent:rev", check_method="test")
assert r.status_code == 200, (r.status_code, r.text[:400])
j = r.json()
assert j["checked_by"] == "agent:rev", j.get("checked_by")
assert j["check_method"] == "test", j.get("check_method")
assert j["review_state"] == "checked", j.get("review_state")
after = await unchecked_total()
assert after == before - 1, f"unchecked_done 应减 1：{before} -> {after}"

# ── ② 复核者 == 实现者 ⇒ 422，且凭据一动不动 ──
b = await mk_done("实现者自审卡")
r = await review(b, by="agent:impl", checked_by="agent:impl", check_method="test")
assert r.status_code == 422, (r.status_code, r.text[:300])
jb = await card(b)
assert jb["checked_by"] is None and jb["check_method"] is None, "422 却把凭据写进去了"
assert jb["review_state"] == "unchecked", jb["review_state"]

# ── ③ 复核者 == 开卡人 ⇒ 422 ──
d = await mk_done("开卡人复核卡")
r = await review(d, by="agent:creator", checked_by="agent:creator", check_method="test")
assert r.status_code == 422, (r.status_code, r.text[:300])

# ── ④ 非 done 的卡 ⇒ 409（状态冲突，不是 422）──
e = await mk("还没做完的卡")
r = await review(e, by="agent:rev", checked_by="agent:rev", check_method="test")
assert r.status_code == 409, (r.status_code, r.text[:300])
assert "done" in r.text, r.text[:200]

# ── ⑤ 重复复核 ⇒ 200 且事实不变（checked_at 一字不差）──
f = await mk_done("重复复核卡")
r1 = await review(f, by="agent:rev", checked_by="agent:rev", check_method="test")
assert r1.status_code == 200, (r1.status_code, r1.text[:300])
stamp = r1.json()["checked_at"]
r2 = await review(f, by="agent:rev2", checked_by="agent:rev2", check_method="probe")
assert r2.status_code == 200, (r2.status_code, r2.text[:300])
jf = await card(f)
assert jf["checked_at"] == stamp, f"重复 review 改写了 checked_at：{stamp} -> {jf['checked_at']}"
assert jf["checked_by"] == "agent:rev", "重复 review 覆盖了原复核人"

# ── ⑥ 非法 check_method / 空 note ⇒ 422 ──
g = await mk_done("非法参数卡")
r = await review(g, by="agent:rev", checked_by="agent:rev", check_method="banana")
assert r.status_code == 422, (r.status_code, r.text[:300])
r = await c.post(f"/api/tasks/{g}/review",
                 json={"note": "", "by": "agent:rev", "checked_by": "agent:rev",
                       "check_method": "test"}, headers=AGENT)
assert r.status_code == 422, (r.status_code, r.text[:300])
jg = await card(g)
assert jg["checked_by"] is None, "非法参数却把凭据写进去了"
"""


def test_review_endpoint_contract():
    assert_ok(run_http(BODY), ctx="review 端点六组契约")


def test_review_rejects_unknown_field():
    """未知字段必须 422（本仓铁律：拼错键不能静默忽略 —— 否则又是一个"改了没生效"）。"""
    body = r"""
AGENT = {"User-Agent": "python-httpx/0.28.1"}
r = await c.post("/api/tasks", json={"title": "x", "source": "agent:creator"}, headers=AGENT)
tid = r.json()["id"]
await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": "agent:impl"}, headers=AGENT)
await c.post(f"/api/tasks/{tid}/done", json={"note": "n", "by": "agent:impl"}, headers=AGENT)
r = await c.post(f"/api/tasks/{tid}/review",
                 json={"note": "n", "by": "agent:rev", "checked_by": "agent:rev",
                       "check_method": "test", "checked_byy": "typo"}, headers=AGENT)
assert r.status_code == 422, (r.status_code, r.text[:300])
"""
    assert_ok(run_http(body), ctx="未知字段 422")


def test_review_rejects_done_by_self_check():
    """反例 A（复核者 CR 提的）：`checked_by` == **结算者 done_by** 必须 422。

    ## 为什么单独钉这一条

    独立性判据有**四个锚点**：实现者 / 开卡人 / owner_hint / **done_by**。
    前三个都有测试覆盖，`done_by` 只在代码里（`_validate_reviewer_independence` 的
    `anchors` 集含 `done_by=task.done_by`）。若哪天有人重构 `anchors` 时漏掉它，
    **现有用例不会红** —— 这条就是补那个洞。

    构造：实现者 ≠ 结算者（impl 开工、closer 收尾），再用 closer 做复核人
    ⇒ 只命中 done_by 这一个锚点（若闸门没判 done_by，就会错误地 200 并把凭据写进去）。
    """
    body = r"""
AGENT = {"User-Agent": "python-httpx/0.28.1"}
r = await c.post("/api/tasks", json={"title": "结算者自证卡", "source": "agent:creator"}, headers=AGENT)
tid = r.json()["id"]
await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": "agent:impl"}, headers=AGENT)
# 收尾的是另一个人 ⇒ done_by=agent:closer（实现者仍是 agent:impl）
await c.post(f"/api/tasks/{tid}/done", json={"note": "收尾", "by": "agent:closer"}, headers=AGENT)
j = (await c.get(f"/api/tasks/{tid}")).json()
assert j["done_by"] == "agent:closer", j.get("done_by")
r = await c.post(f"/api/tasks/{tid}/review",
                 json={"note": "复核", "by": "agent:closer", "checked_by": "agent:closer",
                       "check_method": "test"}, headers=AGENT)
assert r.status_code == 422, (r.status_code, r.text[:400])
assert "结算者" in r.text, ("B7：命中 done_by 的 422 必须说清是结算者自写", r.text[:400])
assert "卡面会判 same_source" not in r.text, ("B7：只有 done_by 命中时不能说卡面会判 same_source", r.text[:400])
j = (await c.get(f"/api/tasks/{tid}")).json()
assert j["checked_by"] is None and j["check_method"] is None, "422 却把凭据写进去了"
assert j["review_state"] == "unchecked", j["review_state"]
"""
    assert_ok(run_http(body), ctx="done_by 自证 422")


def test_unchecked_false_only_returns_reviewed_done():
    """B1（2026-10-26）：`unchecked=false` 只能回**已复核的 done**。

    修前是 `~and_(status='done', 未复核)` ⇒ 把 inbox/doing/dropped 全收进来
    （生产实测 total=434）。本用例同时造 5 种卡（已复核 done / 未复核 done / inbox /
    doing / dropped）⇒ false 的 total 必须恰好 1，且 items 全是 done + 两项凭据非空。
    """
    body = r"""
AGENT = {"User-Agent": "python-httpx/0.28.1"}

async def mk(title):
    r = await c.post("/api/tasks", json={"title": title, "source": "agent:creator"}, headers=AGENT)
    assert r.status_code == 201, r.text
    return r.json()["id"]

async def start(tid):
    r = await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": "agent:impl"}, headers=AGENT)
    assert r.status_code == 200, (r.status_code, r.text[:200])

async def finish(tid):
    r = await c.post(f"/api/tasks/{tid}/done", json={"note": "做完了", "by": "agent:impl"}, headers=AGENT)
    assert r.status_code == 200, (r.status_code, r.text[:200])

checked = await mk("已复核 done")
await start(checked)
await finish(checked)
r = await c.post(f"/api/tasks/{checked}/review",
                 json={"note": "复核", "by": "agent:rev", "checked_by": "agent:rev",
                       "check_method": "test"}, headers=AGENT)
assert r.status_code == 200, (r.status_code, r.text[:300])

unchecked = await mk("未复核 done")
await start(unchecked)
await finish(unchecked)

await mk("inbox")
doing = await mk("doing")
await start(doing)
dropped = await mk("dropped")
r = await c.patch(f"/api/tasks/{dropped}", json={"status": "dropped", "by": "agent:creator"}, headers=AGENT)
assert r.status_code == 200, (r.status_code, r.text[:300])

r = await c.get("/api/tasks", params={"unchecked": "false", "size": 200})
assert r.status_code == 200, (r.status_code, r.text[:300])
d = r.json()
assert d["total"] == 1, ("unchecked=false 只能回已复核的 done；实际 total=%s items=%s"
                         % (d["total"], [(x["title"], x["status"], x.get("checked_by")) for x in d["items"]]))
assert all(x["status"] == "done" for x in d["items"]), d["items"]
assert all(x.get("checked_by") and x.get("check_method") for x in d["items"]), d["items"]

r = await c.get("/api/tasks", params={"unchecked": "true", "size": 200})
d = r.json()
assert d["total"] == 1, ("unchecked=true 只回未复核的 done", d["total"], d["items"])
assert d["items"][0]["status"] == "done" and not d["items"][0].get("checked_by"), d["items"]
"""
    assert_ok(run_http(body), ctx="unchecked=false 只回已复核 done")
