"""卡 948f07af / F-3（老板 2026-10-04 授权）：**开卡人锚点**落地。

## 缺口（独立复核 2026-10-04 抓到的真缺口）

`policy.settlement.independent_required.rule` 逐字写着：

> `checked_by` 必须 != 实现者 **且 != 开卡人**
> （开卡人 = `activity` 里 `action=create` 的首条 actor，**不是** `tasks.source`，后者可被 PATCH 改写）

而实现（`_validate_second_check`）只查了前半句：

```python
implementer = owner_hint or by
if checked_by == implementer:   # 只比这一个
```

**实测反例**（硬档下都放行 ⇒ 与档位无关）：

```
A 开卡（activity.create.actor = agent:creator）
  -> 把卡交给 B 做（owner_hint = agent:impl）
  -> B 结算时 checked_by = agent:creator（**开卡人**）
  -> 实测 200（按 policy 应当被拒）
```

## 本文件判据（三态 + 一条负向对照）

① **开卡人锚点真的被查**：开卡人做复核 ⇒ **422**（修前 200）；
② **锚点取自 activity，不是 tasks.source**：PATCH 改掉 `source` 后，锚点**不变**（仍按开卡人拒）；
③ **不误伤**：第三方复核 ⇒ 200；实现者自证 ⇒ 仍 422（原有那条不能松）；
④ **软档不受影响**：开关关时三态全放行（本批只收紧硬档）；
⑤ **留痕**：拒绝时 detail 要**说清是谁**（否则调用方只知道"被拒"，不知道"该换谁"）。

全部在**隔离实例**（临时库 + ASGITransport + 子进程）跑，**绝不碰生产**。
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
    script = _TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@", textwrap.indent(bodyscript(body), "        ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-creator-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "c.db")
    env.pop("TRIDEA_TOKEN", None)
    if hard:
        env["TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK"] = "true"
    else:
        env.pop("TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


HELPERS = r"""
UA = {"User-Agent": "python-httpx/0.28.1"}
CREATOR = "agent:creator"
IMPL = "agent:impl"
THIRD = "agent:third"


async def mk(title, by=CREATOR):
    r = await c.post("/api/tasks", json={"title": title, "source": by}, headers=UA)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def hand_to(tid, owner=IMPL):
    r = await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": owner,
                                            "owner_hint": owner}, headers=UA)
    assert r.status_code == 200, r.text


async def done(tid, checked_by, method="test"):
    return await c.post(f"/api/tasks/{tid}/done",
                        json={"note": "n", "by": IMPL, "checked_by": checked_by,
                              "check_method": method}, headers=UA)
"""


def test_creator_cannot_be_the_checker_in_hard_mode():
    """★ ① 开卡人做复核 ⇒ **422**（修前实测 200 —— 这就是那个缺口）。

    ⑤ 同时断言 detail **说清是谁**（只说"被拒"不够用）。
    """
    body = HELPERS + r"""
t = await mk("creator-anchor")
await hand_to(t)
r = await done(t, CREATOR)
assert r.status_code == 422, ("开卡人复核本该被拒（修前放行）", r.status_code, r.text[:200])
assert "开卡人" in r.text, r.text[:300]          # ⑤ 说清原因
assert CREATOR in r.text, r.text[:300]          # ⑤ 说清是谁
print("CREATOR-BLOCKED")
"""
    r = run_http(body, hard=True)
    assert_ok(r)
    assert "CREATOR-BLOCKED" in r.stdout, r.stdout[-1500:]


def test_anchor_comes_from_activity_not_source():
    """② 锚点取自 `activity` 的 create 记录，**不是** `tasks.source`（后者可被 PATCH 改写）。

    做法：开卡后**把 source 改成第三方**，再让开卡人复核 ⇒ **仍须 422**。
    若实现错误地读 `tasks.source`，这条会**放行** ⇒ 红。
    """
    body = HELPERS + r"""
t = await mk("source-rewritten")
await hand_to(t)
# 改写 source（policy 特意点名这个字段"可被 PATCH 改写，不得作为判据"）
r0 = await c.patch(f"/api/tasks/{t}", json={"source": THIRD, "by": IMPL}, headers=UA)
assert r0.status_code == 200, r0.text
r = await done(t, CREATOR)
assert r.status_code == 422, ("source 被改写不该影响锚点", r.status_code, r.text[:200])
print("ANCHOR-FROM-ACTIVITY")
"""
    r = run_http(body, hard=True)
    assert_ok(r)
    assert "ANCHOR-FROM-ACTIVITY" in r.stdout, r.stdout[-1500:]


def test_third_party_passes_and_self_check_still_fails():
    """③ 不误伤：第三方复核 ⇒ 200；实现者自证 ⇒ **仍 422**（原有那条不能松）。"""
    body = HELPERS + r"""
t1 = await mk("third-party")
await hand_to(t1)
r1 = await done(t1, THIRD)
assert r1.status_code == 200, ("第三方复核该放行", r1.status_code, r1.text[:200])

t2 = await mk("self-check")
await hand_to(t2)
r2 = await done(t2, IMPL)
assert r2.status_code == 422, ("实现者自证仍须被拒", r2.status_code, r2.text[:200])
assert "同源" in r2.text, r2.text[:200]
print("NO-REGRESSION")
"""
    r = run_http(body, hard=True)
    assert_ok(r)
    assert "NO-REGRESSION" in r.stdout, r.stdout[-1500:]


def test_soft_mode_is_untouched():
    """④ 软档（开关关）三态全放行 —— 本批只收紧硬档，不改软档契约。"""
    body = HELPERS + r"""
for who in (CREATOR, IMPL, THIRD):
    t = await mk("soft-" + who)
    await hand_to(t)
    r = await done(t, who)
    assert r.status_code == 200, (who, r.status_code, r.text[:200])
print("SOFT-UNTOUCHED")
"""
    r = run_http(body, hard=False)
    assert_ok(r)
    assert "SOFT-UNTOUCHED" in r.stdout, r.stdout[-1500:]


def test_actor_comparison_is_case_insensitive():
    """★ **独立复核 2026-10-05 抓到的真绕过**：actor 比较此前**大小写敏感**。

    实测（修前）：硬档下 `checked_by="agent:Creator"` —— 这是**合法 actor 形态**
    （`is_valid_actor` 放行），却**绕过了开卡人闸**；`"agent:Impl"` 同样绕过
    "实现者同源"那条（后者非本批引入，但同源同修）。

    这条判据的价值：它守的是"**判据要落在归一化后的值上**"这个更普遍的原则 ——
    身份类字段的比较不归一化，等于给了一个**改个大小写就能过**的后门。
    """
    body = HELPERS + r"""
# ① 开卡人闸：大小写变体必须也被拒
for variant in (CREATOR, CREATOR.upper(), "agent:Creator", "AGENT:CREATOR"):
    t = await mk("case-" + variant)
    await hand_to(t)
    r = await done(t, variant)
    assert r.status_code == 422, ("开卡人的大小写变体绕过了闸", variant, r.status_code, r.text[:200])
# ② 实现者闸：同理
for variant in (IMPL, "agent:Impl", "AGENT:IMPL"):
    t = await mk("implcase-" + variant)
    await hand_to(t)
    r = await done(t, variant)
    assert r.status_code == 422, ("实现者的大小写变体绕过了闸", variant, r.status_code, r.text[:200])
# ③ 不误伤：真正的第三方（大小写也不同）仍放行
t = await mk("third-ok")
await hand_to(t)
r = await done(t, "agent:THIRD")
assert r.status_code == 200, ("第三方该放行", r.status_code, r.text[:200])
print("CASE-OK")
"""
    r = run_http(body, hard=True)
    assert_ok(r)
    assert "CASE-OK" in r.stdout, r.stdout[-1500:]
