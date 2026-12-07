"""卡 67ba210c（老板 2026-10-04 裁决「只拦高风险写」）：租约闸门的三态 × 动作矩阵。

## 老板的原问题（本文件要能回答它）

> 「如果多个 AI 同时处理任务，由于租约唯一，A 在处理任务 1 的时候，
> B 是不是就无法挂新的任务？C 是不是就不能领取任务 2？」

**实测答案：不会。** 挂卡/领卡/留言/结算**全部不受租约影响** —— 本文件的
`test_low_risk_writes_are_not_blocked_for_non_holders` 就是这条结论的回归腿。

## 矩阵（三态 × 三类动作）

| 动作类别 | 无活跃租约 | 持有人 | **非持有人** |
|---|---|---|---|
| 挂卡 / 领卡 / 留言 / 结算（低风险） | 放行 | 放行 | **放行** ← 老板问题的答案 |
| 普通状态流转（inbox→doing 等） | 放行 | 放行 | **放行** |
| **删纸条 / 删方案**（高风险） | 放行 | 放行 | **409** |
| **恢复纸条**（高风险） | 放行 | 放行 | **409** |
| **重开终态**（高风险） | 放行 | 放行 | **409** |

## 三条设计铁律（为什么这么定）

① **无活跃租约 ⇒ 一律放行**。否则没人当值时谁都做不了高风险写 ⇒ 全员停摆。
   这条也让"生产当前 holder=null"下**行为一字不变**。
② **白名单四个动作**（`delete_note` / `delete_spec` / `restore_note` / `reopen`）。
   ⚠️ **本行必须与 `HIGH_RISK_ACTIONS` 同步** —— 独立复核 cf0dbd86（2026-10-07）抓到过：
   数组加了 `restore_note` 而**这里和用例都没跟** ⇒ 摘掉接线全部测试仍绿（判据空转）。
   白名单外的一律不拦 —— 默认放行是刻意的。
③ **不借"加闸"之名改输入契约**：这两个删端点此前没有身份通道，本闸只加"当值检查"，
   **不加新的必填参数**（身份从 `?by=` 或 header `X-Actor` 取，取不到就当非持有人）。

全部在**隔离实例**上跑（临时库 + ASGITransport + 子进程），**绝不碰生产 8010**。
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


def run_http(body: str, *, gate: bool = True) -> subprocess.CompletedProcess[str]:
    script = _TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        # 缩进 8：模板里 `    async with ... as c:` 是 4 ⇒ body 必须更深一层（与其它测试同款）
        "@@BODY@@", textwrap.indent(bodyscript(body), "        ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-leasegate-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "g.db")
    env.pop("TRIDEA_TOKEN", None)
    if gate:
        env.pop("TRIDEA_LEASE_GATE_HIGH_RISK", None)   # 默认开
    else:
        env["TRIDEA_LEASE_GATE_HIGH_RISK"] = "0"
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


HELPERS = r"""
UA = {"User-Agent": "python-httpx/0.28.1"}
A, B, C = "agent:A", "agent:B", "agent:C"


async def mk(title, by):
    r = await c.post("/api/tasks", json={"title": title, "source": by}, headers=UA)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def mk_note(body="n"):
    r = await c.post("/api/notes", json={"content": body}, headers=UA)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def acquire(name, ttl=3600):
    return await c.post("/api/agent/acquire", json={"name": name, "ttl": ttl}, headers=UA)
"""


def test_low_risk_writes_are_not_blocked_for_non_holders():
    """★ **老板问题 1 的答案**：A 持租约时，B 挂卡 / C 领卡 / B 留言 / C 结算**全部成功**。

    这条如果红了，说明"只拦高风险写"被做成了"全拦" ⇒ 多 AI 并行直接失效。
    """
    body = HELPERS + r"""
await acquire(A)
t = await mk("A 开的卡", A)
# ① B 挂新卡（B 无租约）
r1 = await c.post("/api/tasks", json={"title": "B 的新卡", "source": B}, headers=UA)
assert r1.status_code == 201, ("B 挂卡被拦了！", r1.status_code, r1.text[:200])
# ② C 领 A 开的卡
r2 = await c.patch(f"/api/tasks/{t}", json={"status": "doing", "by": C}, headers=UA)
assert r2.status_code == 200, ("C 领卡被拦了！", r2.status_code, r2.text[:200])
# ③ B 给卡留言
r3 = await c.post(f"/api/tasks/{t}/note", json={"note": "B 的留言", "by": B}, headers=UA)
assert r3.status_code == 200, ("B 留言被拦了！", r3.status_code, r3.text[:200])
# ④ C 结算该卡（C 是 owner，非持有人）
r4 = await c.post(f"/api/tasks/{t}/done", json={"note": "C 结算", "by": C,
                                            "checked_by": C, "check_method": "test"}, headers=UA)
assert r4.status_code == 200, ("C 结算被拦了！", r4.status_code, r4.text[:200])
# 回读：真的落库了（不看提示文字）
j = (await c.get(f"/api/tasks/{t}")).json()
assert j["status"] == "done" and j["done_by"] == C, j
print("LOW-RISK-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "LOW-RISK-OK" in r.stdout, r.stdout[-1500:]


def test_high_risk_delete_is_409_for_non_holder():
    """高风险「删纸条」：无租约放行 / 持有人放行 / **非持有人 409**。三态一次跑完。"""
    body = HELPERS + r"""
# 无租约 ⇒ 放行（这条保证"没人当值时不瘫痪"）
n0 = await mk_note("无租约")
r0 = await c.delete(f"/api/notes/{n0}", headers=UA)
assert r0.status_code == 204, ("无租约时不该拦", r0.status_code, r0.text[:200])

await acquire(A)
# 持有人 ⇒ 放行
n1 = await mk_note("持有人")
r1 = await c.delete(f"/api/notes/{n1}?by={A}", headers=UA)
assert r1.status_code == 204, ("持有人该放行", r1.status_code, r1.text[:200])
# 非持有人 ⇒ 409
n2 = await mk_note("非持有人")
r2 = await c.delete(f"/api/notes/{n2}?by={B}", headers=UA)
assert r2.status_code == 409, ("非持有人该被拦", r2.status_code, r2.text[:200])
assert "高风险写" in r2.text, r2.text[:300]
# 回读：被拦的那条**还在**（软删后 is_active=False ⇒ active_only 查不到）
active = (await c.get("/api/notes", params={"active_only": "true", "size": 50})).json()
ids = [i["id"] for i in active["items"]]
assert n2 in ids, ("被 409 拦下的纸条不该被删", ids)
assert n1 not in ids, ("持有人删掉的纸条不该还在", ids)
print("DELETE-3STATE-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "DELETE-3STATE-OK" in r.stdout, r.stdout[-1500:]


def test_high_risk_reopen_is_409_for_non_holder():
    """高风险「重开终态」：非持有人 409；持有人放行。**普通状态流转不受影响**。"""
    body = HELPERS + r"""
await acquire(A)
t = await mk("要重开的卡", A)
await c.patch(f"/api/tasks/{t}", json={"status": "doing", "by": A}, headers=UA)
await c.post(f"/api/tasks/{t}/done", json={"note": "完成", "by": A,
                                     "checked_by": A, "check_method": "test"}, headers=UA)
# 非持有人重开 ⇒ 409
r = await c.patch(f"/api/tasks/{t}", json={"status": "inbox", "by": B,
                                          "reopen_reason": "B 想重开"}, headers=UA)
assert r.status_code == 409, ("非持有人重开该被拦", r.status_code, r.text[:200])
# 回读：状态没变
assert (await c.get(f"/api/tasks/{t}")).json()["status"] == "done"
# 持有人重开 ⇒ 放行
r2 = await c.patch(f"/api/tasks/{t}", json={"status": "inbox", "by": A,
                                           "reopen_reason": "A 重开"}, headers=UA)
assert r2.status_code == 200, ("持有人该放行", r2.status_code, r2.text[:200])
assert (await c.get(f"/api/tasks/{t}")).json()["status"] == "inbox"
# ⚠️ 普通状态流转**不该被这条闸碰到**（inbox→planned 不是重开）
t2 = await mk("普通流转", A)
r3 = await c.patch(f"/api/tasks/{t2}", json={"status": "planned", "by": B}, headers=UA)
assert r3.status_code == 200, ("普通流转被误拦！", r3.status_code, r3.text[:200])
print("REOPEN-3STATE-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "REOPEN-3STATE-OK" in r.stdout, r.stdout[-1500:]


def test_high_risk_restore_is_409_for_non_holder():
    """高风险「恢复纸条」：无租约放行 / 持有人放行 / **非持有人 409**。三态一次跑完。

    ⚠️ **本用例是补的**（独立复核 cf0dbd86 的 CR-1，2026-10-07）：
    修前 `HIGH_RISK_ACTIONS` 已加 `restore_note`，但**本文件零处提到它** ——
    复核者在隔离副本里**摘掉那个白名单项，全部测试仍绿**（判据空转），
    而闸门当时**已真的失效**（非持有人 restore 得到 200）。

    `test_note_restore.py` 抓不到，是因为它整条链路**不带 `by`、也不持有租约** ⇒
    `require_lease_for` 走「无活跃租约 ⇒ 放行」分支，与闸门无关。
    ⇒ 两处测试各自都绿，但**没有任何一条断言 restore_note 在白名单里或会被拦**。

    ★ 判据（三态 + 回读）：
      · 无租约 ⇒ 204（铁律①：没人当值时不瘫痪）；
      · 持有人 ⇒ 204；
      · **非持有人 ⇒ 409**（本用例的核心）；
      · **回读**：被 409 拦下的纸条**仍是死的**（is_active=false）——
        不看提示文字，直接查库（`active_only=true` 查不到 = 确实没恢复）。
    """
    body = HELPERS + r"""
async def mk_dead(content, actor=None):
    # 建一张纸条并软删它（这样 restore 才有意义）。
    # ⚠️ delete **也**是高风险管理写 ⇒ 有租约时必须带 by，否则前置步骤自己就被 409 拦了
    #    （我第一版就踩了这个：acquire 之后 mk_dead 的 delete 被拦）。
    nid = await mk_note(content)
    q = f"?by={actor}" if actor else ""
    d = await c.delete(f"/api/notes/{nid}{q}", headers=UA)
    assert d.status_code == 204, ("前置软删失败", d.status_code, d.text[:200])
    return nid

async def alive(nid):
    lst = (await c.get("/api/notes", params={"active_only": "true", "size": 50})).json()
    return nid in [i["id"] for i in lst["items"]]


# 无租约 ⇒ 放行（这条保证"没人当值时不瘫痪"）
x0 = await mk_dead("无租约恢复")
r0 = await c.post(f"/api/notes/{x0}/restore", headers=UA)
assert r0.status_code == 200, ("无租约时不该拦", r0.status_code, r0.text[:200])
assert await alive(x0), "无租约时恢复应真的生效"

await acquire(A)
# 持有人 ⇒ 放行
x1 = await mk_dead("持有人恢复", actor=A)
r1 = await c.post(f"/api/notes/{x1}/restore?by={A}", headers=UA)
assert r1.status_code == 200, ("持有人该放行", r1.status_code, r1.text[:200])
assert await alive(x1), "持有人恢复应真的生效"

# 非持有人 ⇒ 409
x2 = await mk_dead("非持有人恢复", actor=A)
r2 = await c.post(f"/api/notes/{x2}/restore?by={B}", headers=UA)
assert r2.status_code == 409, ("非持有人该被拦", r2.status_code, r2.text[:200])
assert "高风险写" in r2.text, r2.text[:300]
# 回读：被 409 拦下的纸条**仍是死的**（不看提示文字，查库）
assert not await alive(x2), ("被 409 拦下的纸条不该被恢复", x2)
print("RESTORE-GATE-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "RESTORE-GATE-OK" in r.stdout, r.stdout[-1500:]


def test_high_risk_whitelist_matches_the_documented_set():
    """★ **反向闸**（独立复核 cf0dbd86 的 CR-1）：白名单变了，测试必须跟着变。

    复核者的 M5 证明过：**摘掉 `restore_note`，全部测试仍绿**（判据空转）。
    本用例直接钉住**集合本身** —— 这样"改了白名单却没改测试"会立刻红。

    为什么用**恰等**而不是 `<=`：白名单是**安全边界**（进集合 = 会被拦）。
    多一项、少一项都必须是有意识的改动 ⇒ 恰等才能强制"改的时候看一眼"。
    """
    from app.services.lease_gate import HIGH_RISK_ACTIONS

    assert HIGH_RISK_ACTIONS == frozenset(
        {"delete_note", "delete_spec", "restore_note", "reopen"}
    ), (
        "★ 白名单变了 —— 若是有意的，请同步：本文件的三态用例 + policy 的 "
        "high_risk_write_gate 文案 + lease_gate 的矩阵表；若无意，这就是个洞",
        sorted(HIGH_RISK_ACTIONS),
    )

def test_gate_can_be_disabled():
    """开关关掉 ⇒ 非持有人也能删（**证明这个闸是可关的，不是硬编码**）。"""
    body = HELPERS + r"""
await acquire(A)
n = await mk_note("开关关")
r = await c.delete(f"/api/notes/{n}?by={B}", headers=UA)
assert r.status_code == 204, ("开关关时不该拦", r.status_code, r.text[:200])
print("DISABLED-OK")
"""
    r = run_http(body, gate=False)
    assert_ok(r)
    assert "DISABLED-OK" in r.stdout, r.stdout[-1500:]
