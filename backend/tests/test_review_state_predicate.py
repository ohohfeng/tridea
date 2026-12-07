"""Synthetic independent-review cases: checked_by is compared with the earliest doing actor, owner and creator. The settler alone does not establish implementation ownership. Temporary databases and in-process ASGI transport verify same-source and third-party cases."""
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


def run_http(script_body: str, *, require_second_check: bool = False) -> subprocess.CompletedProcess[str]:
    script = _TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@", textwrap.indent(bodyscript(script_body), "        ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-pred-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "pred.db")
    env.pop("TRIDEA_TOKEN", None)
    if require_second_check:
        env["TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK"] = "1"
    else:
        env.pop("TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


BODY = r"""
AGENT = {"User-Agent": "python-httpx/0.28.1"}


async def face(tid):
    return (await c.get(f"/api/tasks/{tid}")).json()


async def mk_card(title, *, source, claim_by=None, owner=None, done_by, checked_by):
    r = await c.post("/api/tasks", json={"title": title, "source": source}, headers=AGENT)
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    if claim_by:
        body = {"status": "doing", "by": claim_by}
        if owner:
            body["owner_hint"] = owner
        r = await c.patch(f"/api/tasks/{tid}", json=body, headers=AGENT)
        assert r.status_code == 200, r.text
    r = await c.post(f"/api/tasks/{tid}/done", json={
        "note": "n", "by": done_by, "checked_by": checked_by, "check_method": "test"}, headers=AGENT)
    assert r.status_code == 200, (r.status_code, r.text[:300])
    return tid


# ★ J-1：实现者=impl（账本锚点），建卡人=owner，归属=impl；
#         结算者与复核者都是 verifier（真第三方，三个锚点都不等）
#         ⇒ 修前（判据含 done_by）会误判 same_source
j1 = await mk_card("J1", source="agent:owner", claim_by="agent:impl",
                   owner="agent:impl", done_by="agent:verifier", checked_by="agent:verifier")
f1 = await face(j1)
print("J1-REVIEW-STATE", f1["review_state"])
print("J1-LABEL", f1.get("review_state_label"))

# J-2：复核者 == 建卡人（≠ 锚点、≠ 归属）
j2 = await mk_card("J2", source="agent:owner", claim_by="agent:impl",
                   owner="agent:impl", done_by="agent:runner", checked_by="agent:owner")
f2 = await face(j2)
print("J2-REVIEW-STATE", f2["review_state"])

# J-3：复核者 == 账本锚点
j3 = await mk_card("J3", source="agent:owner", claim_by="agent:impl",
                   owner="agent:other", done_by="agent:runner", checked_by="agent:impl")
f3 = await face(j3)
print("J3-REVIEW-STATE", f3["review_state"])

# J-4：复核者 == owner_hint（该卡没有 doing 记录 ⇒ 账本锚点为空）
j4 = await mk_card("J4", source="agent:owner", claim_by="agent:runner",
                   owner="agent:impl", done_by="agent:runner", checked_by="agent:impl")
f4 = await face(j4)
print("J4-REVIEW-STATE", f4["review_state"])

"""


def test_card_face_same_source_predicate():
    """四态各一张卡，断言 `review_state`（**回读结构性字段，不看文案**）。"""
    proc = run_http(BODY)
    # `assert_ok(proc, ctx=...)` —— ctx 是**关键字**参数（`_subproc_harness.py:115`）。
    assert_ok(proc, ctx="四态卡面判据")
    out = proc.stdout
    assert "J1-REVIEW-STATE checked" in out, ("★ CR-3 镜像回归：结算者==复核者但复核者是真第三方，被误判成同源", out[-800:])
    assert "结算者自写" in out, ("B7：结算者自写必须在卡面 label 里可见（不并入 same_source）", out[-800:])
    assert "J2-REVIEW-STATE same_source" in out, ("复核者==建卡人应判同源", out[-800:])
    assert "J3-REVIEW-STATE same_source" in out, ("复核者==账本锚点应判同源", out[-800:])
    assert "J4-REVIEW-STATE same_source" in out, ("复核者==owner_hint 应判同源", out[-800:])


# ─────────────────────────────────────────────────────────────────────────────
# ★ 闸门层判据（**硬闸必须打开** —— 卡面测试那个装置会刻意关掉它，见 run_http 的 env.pop）
#
# 这两条对应两个真实回归，都是我自己引入的：
#   · **A5**：闸门集合 {账本锚点, owner_hint, prior_done_by} 可能**全空** ⇒ `any()` 恒 False
#     ⇒ **自证被放行**。（CR-3 把 `by` 从集合里拿掉时，同时拿掉了这条兜底。）
#   · **CR-3**：集合**无条件**含 `by`（本次结算者）⇒ 标准形态 `by == checked_by` **恒被拒**。
# 两条互为镜像 —— 所以必须**同时**钉住，只钉一条会往另一头翻。
# ─────────────────────────────────────────────────────────────────────────────
GATE_BODY = r"""
AGENT = {"User-Agent": "python-httpx/0.28.1"}


async def mk(title, source="agent:owner", claim=None, owner=None):
    r = await c.post("/api/tasks", json={"title": title, "source": source}, headers=AGENT)
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    if claim:
        b = {"status": "doing", "by": claim}
        if owner:
            b["owner_hint"] = owner
        r = await c.patch(f"/api/tasks/{tid}", json=b, headers=AGENT)
        assert r.status_code == 200, r.text
    return tid


async def done(tid, by, cb):
    return await c.post(f"/api/tasks/{tid}/done", json={
        "note": "n", "by": by, "checked_by": cb, "check_method": "test"}, headers=AGENT)


# ★ A5：三锚点全空（从未 claim、owner_hint 空、从未结算），建卡人 != 复核者
a5 = await mk("A5")
r = await done(a5, "agent:impl", "agent:impl")
print("A5-GATE-STATUS", r.status_code)

# ★ CR-3：标准结算形态 —— 账本锚点=impl、归属=impl，by == checked_by == 真第三方
std = await mk("STD", claim="agent:impl", owner="agent:impl")
r = await done(std, "agent:reviewer", "agent:reviewer")
print("STD-GATE-STATUS", r.status_code)

# 对照：真自证必须仍被拒
self_card = await mk("SELF", claim="agent:impl", owner="agent:impl")
r = await done(self_card, "agent:impl", "agent:impl")
print("SELF-GATE-STATUS", r.status_code)
"""


def test_gate_is_fail_closed_and_standard_form_passes():
    """★ 闸门层两条互为镜像的回归钉子（A5 / CR-3）。"""
    proc = run_http(GATE_BODY, require_second_check=True)
    assert_ok(proc, ctx="闸门层 A5/CR-3")
    out = proc.stdout
    assert "A5-GATE-STATUS 422" in out, (
        "★ A5 回归：三锚点全空时闸门 fail-open（自证被放行）", out[-900:]
    )
    assert "STD-GATE-STATUS 200" in out, (
        "★ CR-3 回归：标准结算形态（by==checked_by 且复核者非实现者）被误拒", out[-900:]
    )
    assert "SELF-GATE-STATUS 422" in out, (
        "真自证被放行（闸门被改松）", out[-900:]
    )