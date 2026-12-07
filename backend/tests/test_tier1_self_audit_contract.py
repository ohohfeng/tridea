"""Tier 1 例外当前未实现、不生效；creator 不得复核自己的卡仍由独立硬闸执行。

    测试保留设计意图原文、未生效状态与部分已生效规则，并在临时库的进程内
    ASGI 请求中验证：硬档下同源复核即使有非 manual 方法及证据仍返回422。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402
from app.constants import POLICY_VERSION, SETTLEMENT_POLICY  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def test_self_audit_is_marked_not_enforced():
    """T1–T4 —— 见文件头。"""
    sa = SETTLEMENT_POLICY["self_audit"]
    # T1 ★ 修前没有这个键
    assert sa.get("enforced") is False, (
        "★ Tier 1 必须显式标为未实现（老板 2026-10-07 选 B）", sa.get("enforced"),
    )
    # T2
    assert sa.get("status") == "not_implemented", sa.get("status")
    note = sa.get("status_note") or ""
    assert "不生效" in note, ("status_note 必须说清当前不生效", note)
    # T3 ★ 原文保留 + 各带标记（删掉会让"当初想做什么"失传）
    for key in ("when", "rule", "never_allowed"):
        v = sa.get(key) or ""
        assert v, (f"★ {key} 原文不得删除（它是设计意图的记录）", sa)
        assert "未生效" in v, (f"★ {key} 必须标「未生效」，否则读者会当成当前行为", v)
    # T4 ★ 成对：必须指出那条**真在跑**的
    pe = sa.get("partially_enforced") or ""
    assert "开卡人" in pe, ("★ 必须指出「开卡人不得做复核人」是真在跑的", pe)
    assert "已由硬闸实现" in pe or "实现" in pe, pe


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


def _run_http(script_body: str) -> subprocess.CompletedProcess[str]:
    script = _TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@", textwrap.indent(bodyscript(script_body), "        ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-tier1-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "t.db")
    env.pop("TRIDEA_TOKEN", None)
    # ★ 硬档开着 —— 契约说"Tier1 不生效"，那就在这里验它**真的不生效**
    env["TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK"] = "1"
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


_BODY = r"""
AGENT = {"User-Agent": "python-httpx/0.28.1"}
# ⚠️ **必须让 agent:impl 真的是「实现者」** —— 而按 CR-3 的修正，**结算者不算实现者**：
#   第一版我写成 by=agent:impl + checked_by=agent:impl，结果 200 —— 那不是 Tier1 被放行，
#   而是「结算者不并入实现者集合」这条**正确**的规则在起作用。
#   ⇒ 正确构造：**另一个人**进 doing（成为账本锚点里的实现者），
#     然后由别人结算、checked_by 填那个实现者 ⇒ 这才是「同源」。
r = await c.post("/api/tasks", json={"title": "Tier1 探针", "source": "agent:author"}, headers=AGENT)
tid = r.json()["id"]
# agent:impl 进 doing ⇒ 它成为「最早进入 doing 的 actor」（实现者锚点）
await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": "agent:impl"}, headers=AGENT)
# ★ 契约说 Tier 1「满足 when 条件 ⇒ 允许 checked_by == 实现者」。
#   下面就是那个"满足"的形态：非 manual 方法（test）+ 带 check_evidence + 同源。
r = await c.post(f"/api/tasks/{tid}/done", json={
    "by": "agent:runner", "note": "n", "checked_by": "agent:impl",
    "check_method": "test", "check_evidence": ["commit:x"]}, headers=AGENT)
print("TIER1-SAME-SOURCE", r.status_code)
"""


def test_contract_matches_the_implementation():
    """★ **反向闸**：契约说 Tier 1 不生效 ⇒ 硬档下「同源 + 非 manual 方法 + 带证据」必须 **422**。

    若将来有人**落地了 Tier 1** 却忘了改契约，这条会红；反之若有人把实现改回"允许同源"，也会红。
    ⇒ **契约与实现绑在一起**，不再各说各话。
    """
    proc = _run_http(_BODY)
    assert_ok(proc, ctx="Tier1 契约↔实现一致性")
    assert "TIER1-SAME-SOURCE 422" in proc.stdout, (
        "★ 契约说 Tier1 未实现，但硬档下同源竟被放行了 —— 契约与实现不符",
        proc.stdout[-800:],
    )


def test_policy_version_covers_this_change():
    """当前 policy 版本必须覆盖既有契约演进；本次文字脱敏不改变版本。"""
    # 保持既有契约版本断言，不因说明文字清理而更改预期值。
    assert POLICY_VERSION == "23", POLICY_VERSION  # v22 = 卡 71559806（done 完工待复核与带凭据结算分流）
