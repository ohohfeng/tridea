"""3090cc04: 任务卡归属软限制（owner_hint）+ 写作用域冲突感知（write_scopes）。

子进程隔离 harness（同 test_p2_lineage.py 的 run_http_script 模式）。

覆盖验收（卡面 3090cc04）：
① 卡可携带 owner_hint；创建时能按项目推断默认值（PROJECT_OWNER_HINTS，显式传入优先）；
② 非归属领取（agent →doing）不阻断但必留痕（activity action=claim_override 含 override_reason），
   无理由的越权领取返回 422；human 天然越权不需要理由；done 时 by != owner_hint → 告警留痕（不阻断）；
③ 归属 != 执行者可筛（done_by 落库 + owner_hint 回显，UI/调用方对比即可筛）；
④ 同 write_scope 被两张卡同时 doing → claim 端感知（PATCH 响应 + 看板 scope_conflicts 注入）；
⑤ 向后兼容：owner_hint 为 null 时行为完全不变（无归属校验、无 422）。
"""

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
    """子进程内：init_db → ASGITransport 起 app → 执行脚本（变量 c = AsyncClient）。"""
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "from app.constants import PROJECT_OWNER_HINTS\n"
        "PROJECT_OWNER_HINTS.update({'demo-alpha': 'agent:demo-owner', 'demo-beta': 'agent:demo-peer'})\n"
        "import app.models\n"  # noqa: F401  (register all models)
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(script_body), "        ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "owner.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)  # 开放模式：写放行
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str]):
    assert_ok(proc)


def test_owner_hint_create_and_project_inference():
    """验收①：显式 owner_hint 落库；按 project slug 推断默认值；显式传入优先于推断。"""
    proc = run_http_script(
        """
        # 项目 slug 命中 PROJECT_OWNER_HINTS（demo-alpha → agent:demo-owner）
        proj = (await c.post("/api/projects", json={"name": "demo-alpha"})).json()
        assert proj["slug"] == "demo-alpha", proj

        # 1) 不传 owner_hint → 按 slug 推断
        t1 = (await c.post("/api/tasks", json={"title": "inferred", "project_id": proj["id"]})).json()
        assert t1["owner_hint"] == "agent:demo-owner", t1

        # 2) 显式传入优先于推断
        t2 = (await c.post("/api/tasks", json={
            "title": "explicit", "project_id": proj["id"], "owner_hint": "agent:zcode"})).json()
        assert t2["owner_hint"] == "agent:zcode", t2

        # 3) 未命中 slug 的项目 → 不推断（null）
        proj2 = (await c.post("/api/projects", json={"name": "Unknown Proj"})).json()
        t3 = (await c.post("/api/tasks", json={"title": "no-slug", "project_id": proj2["id"]})).json()
        assert t3["owner_hint"] is None, t3

        # 4) 无项目 → null
        t4 = (await c.post("/api/tasks", json={"title": "no-project"})).json()
        assert t4["owner_hint"] is None, t4

        # 5) write_scopes 落库 + 回显
        t5 = (await c.post("/api/tasks", json={
            "title": "scoped", "write_scopes": ["repo:X:/Workspace/x"]})).json()
        assert t5["write_scopes"] == ["repo:X:/Workspace/x"], t5
        """
    )
    expect_ok(proc)


def test_claim_override_soft_gate():
    """验收②：非归属 agent 领取 —— 无理由 422；有理由 200 + activity claim_override；human 免校验。"""
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "demo-alpha"})).json()
        t = (await c.post("/api/tasks", json={"title": "owned", "project_id": proj["id"]})).json()
        tid = t["id"]
        assert t["owner_hint"] == "agent:demo-owner"

        # 1) 非归属 agent 无理由领取 → 422
        r = await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": "agent:demo-peer"})
        assert r.status_code == 422, r.text
        assert "override_reason" in r.json()["detail"], r.text

        # 2) 状态未变（422 拒绝后仍是 inbox）
        cur = (await c.get(f"/api/tasks/{tid}")).json()
        assert cur["status"] == "inbox", cur

        # 3) 带理由 → 200 不阻断
        r = await c.patch(f"/api/tasks/{tid}", json={
            "status": "doing", "by": "agent:demo-peer",
            "override_reason": "demo-owner 离线，接力处理"})
        assert r.status_code == 200, r.text

        # 4) activity 留痕：action=claim_override + override_reason 入 detail
        log = (await c.get("/api/activity", params={"task_id": tid, "action": "claim_override"})).json()
        assert log["total"] == 1, log
        entry = log["items"][0]
        assert entry["actor"] == "agent:demo-peer", entry
        assert entry["detail"].get("override_reason") == "demo-owner 离线，接力处理", entry
        assert entry["detail"].get("owner_hint") == "agent:demo-owner", entry

        # 5) human 领取（另一张卡）→ 天然越权，不需要理由
        t2 = (await c.post("/api/tasks", json={"title": "human-take", "project_id": proj["id"]})).json()
        r = await c.patch(f"/api/tasks/{t2['id']}", json={"status": "doing"})
        assert r.status_code == 200, r.text
        log2 = (await c.get("/api/activity", params={"task_id": t2["id"], "action": "claim_override"})).json()
        assert log2["total"] == 0, log2

        # 6) 归属者本人领取 → 无 override（action=update）
        t3 = (await c.post("/api/tasks", json={"title": "owner-take", "project_id": proj["id"]})).json()
        r = await c.patch(f"/api/tasks/{t3['id']}", json={"status": "doing", "by": "agent:demo-owner"})
        assert r.status_code == 200, r.text
        log3 = (await c.get("/api/activity", params={"task_id": t3["id"], "action": "claim_override"})).json()
        assert log3["total"] == 0, log3
        """
    )
    expect_ok(proc)


def test_done_owner_mismatch_warning():
    """验收②(done)：by != owner_hint → 200 不阻断 + done activity warnings 留痕；human/归属者无告警。"""
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "demo-alpha"})).json()

        # 1) 非归属 agent 完成 → 200 + warnings
        t1 = (await c.post("/api/tasks", json={"title": "done-mismatch", "project_id": proj["id"]})).json()
        r = await c.post(f"/api/tasks/{t1['id']}/done", json={"note": "n1", "by": "agent:demo-peer"})
        assert r.status_code == 200, r.text
        log = (await c.get("/api/activity", params={"task_id": t1["id"], "action": "done"})).json()
        assert log["total"] == 1, log
        warns = log["items"][0]["detail"].get("warnings") or []
        assert any("owner_mismatch" in w and "agent:demo-peer" in w for w in warns), warns

        # 2) human 完成 → 无 owner_mismatch 告警
        t2 = (await c.post("/api/tasks", json={"title": "done-human", "project_id": proj["id"]})).json()
        r = await c.post(f"/api/tasks/{t2['id']}/done", json={"note": "n2", "by": "human"})
        assert r.status_code == 200, r.text
        log2 = (await c.get("/api/activity", params={"task_id": t2["id"], "action": "done"})).json()
        warns2 = log2["items"][0]["detail"].get("warnings") or []
        assert not any("owner_mismatch" in w for w in warns2), warns2

        # 3) 归属者本人完成 → 无告警
        t3 = (await c.post("/api/tasks", json={"title": "done-owner", "project_id": proj["id"]})).json()
        r = await c.post(f"/api/tasks/{t3['id']}/done", json={"note": "n3", "by": "agent:demo-owner"})
        assert r.status_code == 200, r.text
        log3 = (await c.get("/api/activity", params={"task_id": t3["id"], "action": "done"})).json()
        warns3 = log3["items"][0]["detail"].get("warnings") or []
        assert not any("owner_mismatch" in w for w in warns3), warns3
        """
    )
    expect_ok(proc)


def test_scope_conflict_awareness():
    """验收④：同 write_scope 两卡并行 doing → claim 响应与看板均感知（advisory 不阻断）。"""
    proc = run_http_script(
        """
        s = ["repo:X:/Workspace/tridea"]
        a = (await c.post("/api/tasks", json={"title": "A", "write_scopes": s})).json()
        b = (await c.post("/api/tasks", json={"title": "B", "write_scopes": s})).json()
        c2 = (await c.post("/api/tasks", json={"title": "C", "write_scopes": ["repo:X:/Workspace/other"]})).json()

        # A 先领取 doing：无冲突
        r = await c.patch(f"/api/tasks/{a['id']}", json={"status": "doing", "by": "agent:x"})
        assert r.status_code == 200, r.text
        assert r.json()["scope_conflicts"] == [], r.text

        # B 领取 doing：claim 响应带冲突（对 A）
        r = await c.patch(f"/api/tasks/{b['id']}", json={"status": "doing", "by": "agent:y"})
        assert r.status_code == 200, r.text  # advisory：不阻断
        conflicts = r.json()["scope_conflicts"]
        assert len(conflicts) == 1 and conflicts[0]["task_id"] == a["id"], conflicts
        assert conflicts[0]["scopes"] == s, conflicts

        # C（不同 scope）领取：无冲突
        r = await c.patch(f"/api/tasks/{c2['id']}", json={"status": "doing", "by": "agent:z"})
        assert r.status_code == 200 and r.json()["scope_conflicts"] == [], r.text

        # 看板列表：两张同 scope 的 doing 卡互相看到冲突对
        listing = (await c.get("/api/tasks", params={"status": "doing"})).json()
        by_id = {t["id"]: t for t in listing["items"]}
        assert len(by_id[a["id"]]["scope_conflicts"]) == 1, by_id[a["id"]]
        assert by_id[a["id"]]["scope_conflicts"][0]["task_id"] == b["id"]
        assert len(by_id[b["id"]]["scope_conflicts"]) == 1, by_id[b["id"]]
        assert by_id[c2["id"]]["scope_conflicts"] == [], by_id[c2["id"]]
        """
    )
    expect_ok(proc)


def test_backward_compat_null_owner_hint():
    """验收⑤：owner_hint 为 null 的卡行为完全不变（任何 agent 领取无 422、无 override 留痕）。"""
    proc = run_http_script(
        """
        # 无归属卡：任何 agent 直接领取 → 200，无 claim_override
        t = (await c.post("/api/tasks", json={"title": "legacy"})).json()
        assert t["owner_hint"] is None
        r = await c.patch(f"/api/tasks/{t['id']}", json={"status": "doing", "by": "agent:anyone"})
        assert r.status_code == 200, r.text
        log = (await c.get("/api/activity", params={"task_id": t["id"], "action": "claim_override"})).json()
        assert log["total"] == 0, log

        # PATCH 改 owner_hint（显式置空/赋值均可）
        r = await c.patch(f"/api/tasks/{t['id']}", json={"owner_hint": "agent:hermes-cron"})
        assert r.status_code == 200 and r.json()["owner_hint"] == "agent:hermes-cron", r.text
        r = await c.patch(f"/api/tasks/{t['id']}", json={"owner_hint": None})
        assert r.status_code == 200 and r.json()["owner_hint"] is None, r.text

        # done 无 owner_hint → 无告警
        r = await c.post(f"/api/tasks/{t['id']}/done", json={"note": "n", "by": "agent:anyone"})
        assert r.status_code == 200, r.text
        log2 = (await c.get("/api/activity", params={"task_id": t["id"], "action": "done"})).json()
        warns = log2["items"][0]["detail"].get("warnings") or []
        assert not any("owner_mismatch" in w for w in warns), warns
        """
    )
    expect_ok(proc)
