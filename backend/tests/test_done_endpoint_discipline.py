"""卡 948f07af：**done 端点自身**的结算纪律审计（5 项 × 合法/非法 × 软/硬档）。

## 为什么要单独审 done 端点
卡 52f87783 只堵了「绕过入口**造**成 done 的卡」；但若 **done 端点自己不校验**，
那么「我实现、我复核、我结算」这条路**依然走得通**，而它产出的凭据（`checked_by`）
会被当成「已复核」展示在看板上 —— **这比假卡更隐蔽**（假卡至少没有凭据）。

## 本文件是审计的**可复跑形态**（不是一次性报告）

五项逐条：
  1. `check_method` 白名单是否**服务端强制**；
  2. **复核者 ≠ 实现者** 是否被校验（红线二：作者自证不算）；
  3. `checked_by` **可否任意填**（含不存在的 actor / 脏字符）；
  4. `TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK` **开/关**两档行为；
  5. 与 `policy` 自述是否一致（**重点：policy 说 != 实现者 **且** != 开卡人**）。

## 本文件抓到的那个**真缺口**（第 5 项）

`policy.settlement.independent_required.rule` 逐字写着：

> checked_by 必须 != 实现者 **且 != 开卡人**（开卡人 = activity 里 action=create 的首条 actor，
> **不是** tasks.source，后者可被 PATCH 改写）

而实现（`_validate_second_check`）只比 `owner_hint or by` ⇒ **开卡人这一半从未实现**。
后果：**开卡人 = 实现者 ≠ owner_hint** 时（例如别人开的卡、我领了做），
我可以让 owner_hint 指向第三方、再让 checked_by 填自己 —— 但更直接的反例是：
**我自己开卡、自己不认领（owner_hint 为空）、自己 done** ⇒ `implementer = by = 我`，
`checked_by` 填**另一个人**（哪怕那人根本没参与）⇒ 通过。
⇒ 这条洞的本质不是"能自证"，而是**"checked_by 是一个纯自报字段，服务端不做任何交叉验证"**。

## 纪律

全部在**隔离实例**（临时库 + ASGITransport + 子进程）上跑，**绝不碰生产 8010**；
判据一律**回读库里的值**（`tasks.checked_by` / `activity.detail`），不看提示文字。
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


def run_http(body: str, *, hard: bool) -> subprocess.CompletedProcess[str]:
    """`hard=True` ⇒ 打开二次检测硬闸（隔离实例，只改子进程 env）。"""
    script = _TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@", textwrap.indent(bodyscript(body), "        ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-done-audit-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "audit.db")
    env.pop("TRIDEA_TOKEN", None)
    if hard:
        env["TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK"] = "true"
    else:
        env.pop("TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


HELPERS = r"""
UA = {"User-Agent": "python-httpx/0.28.1"}
IMPL = "agent:impl"
OTHER = "agent:other"


async def mk(title, by=IMPL, **kw):
    r = await c.post("/api/tasks", json={"title": title, "source": by, **kw}, headers=UA)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def done(tid, body):
    return await c.post(f"/api/tasks/{tid}/done", json={"note": "n", **body}, headers=UA)


async def card(tid):
    return (await c.get(f"/api/tasks/{tid}")).json()
"""


# ─────────────── 第 1 项：check_method 白名单是否服务端强制 ───────────────

def test_method_whitelist_is_enforced_in_both_modes():
    """非法 check_method ⇒ **422**，两档都一样（软档也不许塞野值）。"""
    body = HELPERS + r"""
for mode in ("soft", "hard"):
    pass
t = await mk("wl")
r = await done(t, {"by": IMPL, "checked_by": OTHER, "check_method": "smoke"})
assert r.status_code == 422, (r.status_code, r.text[:200])
assert "check_method" in r.text, r.text[:200]
# 合法值放行（回归腿）
r2 = await done(t, {"by": IMPL, "checked_by": OTHER, "check_method": "probe"})
assert r2.status_code == 200, (r2.status_code, r2.text[:200])
print("WL-OK")
"""
    for hard in (False, True):
        r = run_http(body, hard=hard)
        assert_ok(r)
        assert "WL-OK" in r.stdout, (hard, r.stdout[-1200:])


# ─────────────── 第 2/3 项：checked_by 可否任意填 ───────────────

def test_checked_by_can_be_an_actor_who_never_touched_the_card_soft():
    """**软档实测（本卡的核心发现）**：`checked_by` 填一个**从未参与**的 actor ⇒ 200。

    这不是"服务端漏了校验"那么简单 —— `checked_by` 本质是**自报字段**：
    服务端无法证明"那个人真的复核过"（那需要对方签名/单独确认，属更大设计）。
    本用例把它**钉成事实**：软档下它确实畅通，且卡面会显示「已复核」。
    结论登记在报告里，是否需要更严的机制**要老板拍板**。
    """
    body = HELPERS + r"""
t = await mk("ghost")
r = await done(t, {"by": IMPL, "checked_by": "agent:never-seen-this-card", "check_method": "test"})
assert r.status_code == 200, (r.status_code, r.text[:200])
j = await card(t)
assert j["checked_by"] == "agent:never-seen-this-card", j
assert j["check_method"] == "test", j
# 卡面复核态：软档下非空即 checked（review_state 见 tasks_ext._attach_review_state）
assert j["review_state"] == "checked", j
print("GHOST-OK")
"""
    r = run_http(body, hard=False)
    assert_ok(r)
    assert "GHOST-OK" in r.stdout, r.stdout[-1200:]


def test_checked_by_charset_is_enforced_but_blank_means_unchecked():
    """**两种输入两种语义**（服务端确实守着，但口径要分清）：

    · **脏形态**（`agent:x;DROP--` / 裸名 `just-a-name`）⇒ **422**（与 `by` 同一判据）；
    · **空/纯空白**（`""` / `"   "`）⇒ **200 且落库为「未提供」**（`checked_by` 存 NULL），
      即"没填"而不是"填错" —— 这是 T-54 的**刻意软路径**（见 `_validate_checked_by` 的 docstring：
      「空/空白 = 未提供（软规则路径，不报错）」）。

    ⚠️ 本用例第一版把空串也断言成 422 —— **那是我的检测写错了**，不是实现错。
    实测纠正：空串 200 且 `checked_by` 为 None、`review_state=unchecked`。
    这个区分很重要：**"没填"与"填错"必须可分**，否则软档下漏填会被当成非法输入挡住。
    """
    body = HELPERS + r"""
# ① 脏形态 ⇒ 422
t = await mk("dirty")
for bad in ("agent:x;DROP--", "just-a-name", "x" * 200):
    r = await done(t, {"by": IMPL, "checked_by": bad, "check_method": "test"})
    assert r.status_code == 422, (bad[:20], r.status_code, r.text[:200])
# ② 空/空白 ⇒ 200，且落库为「未提供」
for blank in ("", "   "):
    t2 = await mk("blank-" + str(len(blank)))
    r2 = await done(t2, {"by": IMPL, "checked_by": blank, "check_method": "test"})
    assert r2.status_code == 200, (blank, r2.status_code, r2.text[:200])
    j = await card(t2)
    assert j["checked_by"] is None, (blank, j["checked_by"])
    assert j["review_state"] == "unchecked", (blank, j["review_state"])
# ③ 合法形态放行
t3 = await mk("ok")
r3 = await done(t3, {"by": IMPL, "checked_by": "human", "check_method": "manual"})
assert r3.status_code == 200, (r3.status_code, r3.text[:200])
print("CHARSET-OK")
"""
    r = run_http(body, hard=False)
    assert_ok(r)
    assert "CHARSET-OK" in r.stdout, r.stdout[-1200:]


# ─────────────── 第 4 项：硬档行为 ───────────────

def test_hard_gate_allows_unchecked_done_but_blocks_self_check():
    """硬档：无凭据 done ⇒ 200/unchecked（进「待复核」）；同源 ⇒ 422；独立 ⇒ 200。

    2026-10-28「待复核断点」：修前无凭据 done 被 422 ⇒ review 只收 done ⇒ 死锁，
    卡只能停在 doing。修后 done 的「完工待复核」与「带凭据结算」分流。
    """
    body = HELPERS + r"""
a = await mk("h1")
r = await done(a, {"by": IMPL})
assert r.status_code == 200, (r.status_code, r.text[:200])
j = await card(a)
assert j["status"] == "done" and j["checked_by"] is None and j["check_method"] is None, j
assert j["review_state"] == "unchecked", j
# 「待复核」列数据源（与 UI isUncheckedDone 同源）
q = await c.get("/api/tasks", params={"status": "done", "unchecked": "true"}, headers=UA)
assert any(t["id"] == a for t in q.json()["items"]), q.json()
# 带凭据但缺一 ⇒ 422（硬档下"带凭据结算"仍必须齐）
b = await mk("h2")
r1 = await done(b, {"by": IMPL, "checked_by": OTHER})
assert r1.status_code == 422, (r1.status_code, r1.text[:200])
# 同源 ⇒ 422（且不落凭据、不结算）
await c.patch(f"/api/tasks/{b}", json={"status": "doing", "by": IMPL}, headers=UA)
r2 = await done(b, {"by": IMPL, "checked_by": IMPL, "check_method": "test"})
assert r2.status_code == 422, (r2.status_code, r2.text[:200])
assert "同源" in r2.text, r2.text[:200]
assert (await card(b))["status"] != "done"
# 独立复核者 + 合法方法 ⇒ 200，凭据落库
d = await mk("h3")
await c.patch(f"/api/tasks/{d}", json={"status": "doing", "by": IMPL}, headers=UA)
r3 = await done(d, {"by": IMPL, "checked_by": OTHER, "check_method": "probe"})
assert r3.status_code == 200, (r3.status_code, r3.text[:200])
assert r3.json()["checked_by"] == OTHER and r3.json()["review_state"] == "checked", r3.json()
print("HARD-OK")
"""
    r = run_http(body, hard=True)
    assert_ok(r)
    assert "HARD-OK" in r.stdout, r.stdout[-1200:]


def test_unchecked_done_can_be_reviewed_and_four_anchors_still_reject():
    """待复核闭环：unchecked done → review ⇒ checked；review 四锚点（含 done_by）仍 422。"""
    body = HELPERS + r"""
t = await mk("r1")
r = await done(t, {"by": IMPL})
assert r.status_code == 200 and r.json()["review_state"] == "unchecked", r.text[:300]
rv = await c.post(f"/api/tasks/{t}/review", json={
    "note": "独立复核", "by": OTHER, "checked_by": OTHER, "check_method": "readback"}, headers=UA)
assert rv.status_code == 200, (rv.status_code, rv.text[:300])
assert rv.json()["checked_by"] == OTHER and rv.json()["review_state"] == "checked", rv.json()
q = await c.get("/api/tasks", params={"status": "done", "unchecked": "true"}, headers=UA)
assert all(x["id"] != t for x in q.json()["items"]), q.json()
# 四锚点：review 的 checked_by = 结算者 done_by（IMPL）⇒ 仍 422
t2 = await mk("r2")
assert (await done(t2, {"by": IMPL})).status_code == 200
bad = await c.post(f"/api/tasks/{t2}/review", json={
    "note": "自证", "by": OTHER, "checked_by": IMPL, "check_method": "test"}, headers=UA)
assert bad.status_code == 422, (bad.status_code, bad.text[:300])
assert "结算者" in bad.text or "同源" in bad.text, bad.text[:300]
print("REVIEW-OK")
"""
    r = run_http(body, hard=True)
    assert_ok(r)
    assert "REVIEW-OK" in r.stdout, r.stdout[-1200:]


# ─────────────── 第 5 项：policy 自述 vs 实现（**真缺口**） ───────────────

def test_creator_anchor_is_now_enforced():
    """**本卡的核心发现 —— 已于 2026-10-04 修好**（老板授权）。

    审计时（2026-10-04 上午）实测：policy 说「!= 实现者 **且 != 开卡人**」，
    实现只查前者 ⇒ 开卡人做复核 **放行**。

    本用例当时断言的是「放行」并注明"将来谁修好了它会红，逼他回来看这条差异"。
    **现在它红了 —— 所以我按约定回来改了**（这正是那条注释的目的）。

    修后行为：开卡人做复核 ⇒ **422**（与 policy 一致）。
    完整三态 + 负向对照见 `tests/test_creator_anchor.py`；
    本用例只保留"曾经的那个反例"作为**回归钉子**（防止将来有人把这条判定删掉）。
    """
    body = HELPERS + r"""
# A 开卡（source=A 且 activity.actor=A）
t = await mk("creator-anchor", by="agent:creator")
# 交给 B 做
await c.patch(f"/api/tasks/{t}", json={"status": "doing", "by": IMPL, "owner_hint": IMPL}, headers=UA)
# B 结算，checked_by 填**开卡人**（policy 说这该被拒）
r = await done(t, {"by": IMPL, "checked_by": "agent:creator", "check_method": "test"})
# 修后：**422**（修前这里断言的是 200 —— 那个"当前行为"已被纠正）。
# 完整三态 + 负向对照见 tests/test_creator_anchor.py。
assert r.status_code == 422, ("开卡人复核本该被拒", r.status_code, r.text[:200])
assert "开卡人" in r.text, r.text[:300]
# ⚠️ 被 422 拦下 ⇒ 卡**不应**被结算（修前这里还会断言 checked_by 落库 ——
#    那个断言建立在"放行"的前提上，前提已变）。
j = await card(t)
assert j["status"] == "doing", ("被拒的 done 不该改动状态", j["status"])
assert j["checked_by"] is None, ("被拒的 done 不该落复核凭据", j["checked_by"])
# 留痕确认：activity 里 create 的 actor 确实是开卡人（这正是 policy 要用的锚点）
acts = (await c.get("/api/activity", params={"task_id": t, "size": 50})).json()["items"]
creates = [a for a in acts if a["action"] == "create"]
assert creates and creates[0]["actor"] == "agent:creator", creates
print("CREATOR-ANCHOR-ENFORCED")
"""
    r = run_http(body, hard=True)   # 硬档下都放行 ⇒ 说明这条洞与档位无关
    assert_ok(r)
    assert "CREATOR-ANCHOR-ENFORCED" in r.stdout, r.stdout[-1200:]


def test_soft_mode_self_settlement_is_fully_open():
    """软档（**生产当前档位**）：自己开卡 + 自己实现 + 自己复核 + 自己结算 ⇒ 畅通。

    这是卡面第 5 问的答案，也是 P0 复核已经点过的事实；本用例把它**钉成可复跑判据**。
    """
    body = HELPERS + r"""
t = await mk("self-settle", by=IMPL)
await c.patch(f"/api/tasks/{t}", json={"status": "doing", "by": IMPL}, headers=UA)
r = await done(t, {"by": IMPL, "checked_by": IMPL, "check_method": "test"})
assert r.status_code == 200, (r.status_code, r.text[:200])
j = await card(t)
assert j["review_state"] == "same_source", j    # 卡面**会**标出同源（本会话刚修的）
assert j["checked_by"] == IMPL and j["check_method"] == "test", j
print("SOFT-OPEN-OK")
"""
    r = run_http(body, hard=False)
    assert_ok(r)
    assert "SOFT-OPEN-OK" in r.stdout, r.stdout[-1200:]
