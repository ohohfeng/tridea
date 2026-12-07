"""D3（task-8）：归属写入口径 —— 领取动作写 owner_hint（「谁领谁的」）。

背景：`PROJECT_OWNER_HINTS` 的唯一读取点是**建卡推断**（api/tasks.py 的 create 路径），
claim 路径只**读** owner_hint 做软闸、从不写 —— 归属长期只能靠前端手工编辑框填。
本卡补上唯一缺失的写入点，并把四条口径钉死成可回归的断言。

四条口径（与 api/tasks.py 注释、api/policy.py 的 tasks.rules 文案逐条对齐）：
  ① 归属者本人领取（值无变化）→ **不重写列**（避免无意义列更新与 activity 噪声）；
  ② 带 override_reason 的越权领取 → **保留原归属**，只记录越权 —— 越权者不因领取变成归属者；
     直接后果（本文件用行为断言，不靠注释）：done 的 owner_mismatch 告警
     （tasks_ext.py:508-526）与二次检测实现者判据（同文件 519-527）继续按**原归属**判定；
  ③ 释放 / 状态回退（→inbox/planned）→ 归属**不回退**；清空只能显式 PATCH owner_hint=null；
  ④ 与 `PROJECT_OWNER_HINTS` 优先级：**领取写入赢**（项目级默认只在建卡时读一次、只作种子；
     显式动作 > 静态推断），且推断不会在 PATCH 时被重新施加。

负向覆盖：非法 actor（422 且不写）、无归属卡（正常写入，不做多余校验）、
越权且无 override_reason（拒绝且不写归属、不落 activity）。

harness 同 test_owner_hint_and_scopes.py / test_t54_policy.py：子进程隔离
（database.py 在 import 时绑定进程级 engine）+ `TRIDEA_DB_PATH` 临时库 + httpx.ASGITransport。
**绝不碰真实库 / 板面**，也不回填存量 owner_hint=None 的卡（写生产数据需授权）。

证据强度说明（为什么每条都不是"只信响应"）：
- 列值一律 `GET /api/tasks/{id}` 回读，不采信写响应；
- 「有没有真的改写 owner_hint 列」用 **ORM 级旁证**：mapper 事件 `before_update` 里读
  `inspect(target).attrs.owner_hint.history`（UPDATE 语句实际带了哪些列）。
  这比读 activity detail 更强 —— activity 的 `changed_keys` 会被凭据脱敏规则
  （services/activity.py:29 `key` 子串命中）脱成 `"[REDACTED]"`，落库后不可读，
  所以「无变化不写」不能靠它取证（该脱敏面为既有行为，本卡不动）。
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


def run_http_script(script_body: str, extra_env: dict | None = None) -> subprocess.CompletedProcess[str]:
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "claim_owner.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)  # 开放模式：写放行
        env.pop("TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK", None)
        if extra_env:
            env.update(extra_env)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str], marker: str) -> None:
    assert_ok(proc)
    assert marker in proc.stdout, f"missing {marker} in stdout:\n{proc.stdout}"


# 子进程脚本里复用的 ORM 级旁证：记录每次 tasks UPDATE 是否真的带上了 owner_hint 列。
# 注意：整体缩进必须与各测试脚本体一致（8 空格）—— 脚本要过 textwrap.dedent 才拼得起来。
WATCH_OWNER_HINT = """
        import sqlalchemy
        from sqlalchemy import inspect as sa_inspect
        from app.models.task import Task

        flushed = []

        def _watch_owner_hint(mapper, connection, target):
            hist = sa_inspect(target).attrs.owner_hint.history
            flushed.append({
                "changed": bool(hist.has_changes()),
                "added": [v for v in hist.added],
                "deleted": [v for v in hist.deleted],
            })

        sqlalchemy.event.listen(Task, "before_update", _watch_owner_hint)
"""


# ---------------------------------------------------------------------------
# 主口径：领取成功写归属 + 合法形态 + 显式优先
# ---------------------------------------------------------------------------

def test_claim_writes_owner_hint_on_success():
    """成功领取（→doing）= 谁领谁的：owner_hint=by；未传 by 记 human；env:<machine> 合法；显式 owner 优先。"""
    proc = run_http_script(
        WATCH_OWNER_HINT + """
        # 1) 无归属卡：合法 agent 领取 → 归属落领取者（响应 + 回读双证）
        t = (await c.post("/api/tasks", json={"title": "no-owner"})).json()
        assert t["owner_hint"] is None, t
        r = await c.patch(f"/api/tasks/{t['id']}", json={"status": "doing", "by": "agent:demo-peer"})
        assert r.status_code == 200, r.text
        assert r.json()["owner_hint"] == "agent:demo-peer", r.text
        got = (await c.get(f"/api/tasks/{t['id']}")).json()
        assert got["owner_hint"] == "agent:demo-peer" and got["status"] == "doing", got
        # ORM 旁证：这条 UPDATE 确实带了 owner_hint 列，且新值 = 领取者
        assert flushed[-1]["changed"] is True, flushed
        assert flushed[-1]["added"] == ["agent:demo-peer"], flushed

        # activity 可机读回读（claim_actor / owner_hint_written / owner_hint_after）
        log = (await c.get("/api/activity", params={"task_id": t["id"], "action": "update"})).json()
        assert log["total"] == 1, log
        entry = log["items"][0]
        d = entry["detail"]
        assert entry["actor"] == "agent:demo-peer", entry
        assert d["claim_actor"] == "agent:demo-peer", d
        assert d["owner_hint_written"] is True, d
        assert d["owner_hint_after"] == "agent:demo-peer", d

        # 2) 未传 by 的领取 → claimer=human（human 是合法 actor，同样写入）
        t2 = (await c.post("/api/tasks", json={"title": "human-claim"})).json()
        r = await c.patch(f"/api/tasks/{t2['id']}", json={"status": "doing"})
        assert r.status_code == 200 and r.json()["owner_hint"] == "human", r.text

        # 3) env:<machine> 形态合法（owner_hint 值空间本就含 env:<machine>）
        t3 = (await c.post("/api/tasks", json={"title": "env-claim"})).json()
        r = await c.patch(f"/api/tasks/{t3['id']}", json={"status": "doing", "by": "env:vm2"})
        assert r.status_code == 200 and r.json()["owner_hint"] == "env:vm2", r.text

        # 4) 请求显式带 owner_hint → 显式值优先，领取写入不覆盖
        #    （human 领取走免闸分支，是唯一能隔离出该优先级的组合）
        t4 = (await c.post("/api/tasks", json={"title": "explicit-wins"})).json()
        r = await c.patch(f"/api/tasks/{t4['id']}", json={
            "status": "doing", "owner_hint": "agent:demo-owner"})
        assert r.status_code == 200, r.text
        assert r.json()["owner_hint"] == "agent:demo-owner", r.text
        log4 = (await c.get("/api/activity", params={"task_id": t4["id"], "action": "update"})).json()
        d4 = log4["items"][0]["detail"]
        assert d4["owner_hint_written"] is False and d4["owner_hint_after"] == "agent:demo-owner", d4
        print("D3-CLAIM-WRITE-OK")
        """
    )
    expect_ok(proc, "D3-CLAIM-WRITE-OK")


# ---------------------------------------------------------------------------
# 口径①：归属者本人领取不重写
# ---------------------------------------------------------------------------

def test_owner_self_claim_does_not_rewrite():
    """① 归属者本人领取 → 值无变化，不重写列（changed_keys 不含 owner_hint）；重复领取不算领取。"""
    proc = run_http_script(
        WATCH_OWNER_HINT + """
        proj = (await c.post("/api/projects", json={"name": "demo-alpha"})).json()
        t = (await c.post("/api/tasks", json={"title": "self-claim", "project_id": proj["id"]})).json()
        assert t["owner_hint"] == "agent:demo-owner", t  # 建卡推断（本卡不改推断）

        r = await c.patch(f"/api/tasks/{t['id']}", json={"status": "doing", "by": "agent:demo-owner"})
        assert r.status_code == 200, r.text
        assert r.json()["owner_hint"] == "agent:demo-owner", r.text

        log = (await c.get("/api/activity", params={"task_id": t["id"], "action": "update"})).json()
        d = log["items"][0]["detail"]
        assert d["claim_actor"] == "agent:demo-owner", d
        assert d["owner_hint_written"] is False, d

        # 领取后再 PATCH status=doing（doing→doing）不是领取：无 claim 标记、无写入
        r = await c.patch(f"/api/tasks/{t['id']}", json={"status": "doing", "by": "agent:demo-peer"})
        assert r.status_code == 200, r.text
        assert r.json()["owner_hint"] == "agent:demo-owner", r.text

        # ORM 旁证（本测试的核心证据）：两次 PATCH 都落了 UPDATE，
        # 但**没有一次**的 UPDATE 带 owner_hint 列 —— 「无变化不写列」成立。
        assert flushed, flushed
        assert all(f["changed"] is False for f in flushed), flushed
        assert all(f["added"] == [] and f["deleted"] == [] for f in flushed), flushed

        # 第二行（doing→doing，按 from_status 定位，不依赖排序）无 claim 标记
        log2 = (await c.get("/api/activity", params={"task_id": t["id"], "action": "update"})).json()
        assert log2["total"] == 2, log2
        d2 = [i["detail"] for i in log2["items"] if i["from_status"] == "doing"][0]
        assert "claim_actor" not in d2, d2
        print("D3-SELF-CLAIM-NOOP-OK")
        """
    )
    expect_ok(proc, "D3-SELF-CLAIM-NOOP-OK")


# ---------------------------------------------------------------------------
# 口径②：越权领取保留原归属 + 对 owner_mismatch / 二次检测判据的影响
# ---------------------------------------------------------------------------

def test_override_claim_keeps_owner_and_mismatch_survives():
    """② 带 override_reason 的越权领取 → 保留原归属；done 的 owner_mismatch 与同源判据仍指原归属。"""
    proc = run_http_script(
        WATCH_OWNER_HINT + """
        proj = (await c.post("/api/projects", json={"name": "demo-alpha"})).json()
        t = (await c.post("/api/tasks", json={"title": "override-keep", "project_id": proj["id"]})).json()
        tid = t["id"]
        assert t["owner_hint"] == "agent:demo-owner", t

        # 越权且无 override_reason → 拒绝（既有软闸语义：422），状态与归属都不动、不落 activity
        r = await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": "agent:demo-peer"})
        assert r.status_code == 422, r.text
        assert "override_reason" in r.json()["detail"], r.text
        cur = (await c.get(f"/api/tasks/{tid}")).json()
        assert cur["status"] == "inbox" and cur["owner_hint"] == "agent:demo-owner", cur
        log0 = (await c.get("/api/activity", params={"task_id": tid, "action": "update"})).json()
        assert log0["total"] == 0, log0

        # 带理由越权领取 → 200 不阻断，但归属**不改写**
        r = await c.patch(f"/api/tasks/{tid}", json={
            "status": "doing", "by": "agent:demo-peer", "override_reason": "demo-owner 离线，接力处理"})
        assert r.status_code == 200, r.text
        assert r.json()["owner_hint"] == "agent:demo-owner", r.text
        log = (await c.get("/api/activity", params={"task_id": tid, "action": "claim_override"})).json()
        assert log["total"] == 1, log
        d = log["items"][0]["detail"]
        assert d["override_reason"] == "demo-owner 离线，接力处理", d
        assert d["owner_hint"] == "agent:demo-owner", d
        assert d["owner_hint_written"] is False and d["owner_hint_after"] == "agent:demo-owner", d
        # ORM 旁证：这次领取确实落了 UPDATE（status 改了），但 UPDATE **没有**带 owner_hint 列
        assert flushed and flushed[-1]["changed"] is False, flushed

        # 影响面实证：越权者做完了，告警与实现者判据仍按**原归属**判 —— 越权者没被洗白
        r = await c.post(f"/api/tasks/{tid}/done", json={
            "note": "越权接力完成", "by": "agent:demo-peer",
            "checked_by": "agent:demo-peer", "check_method": "probe"})
        assert r.status_code == 200, r.text
        dlog = (await c.get("/api/activity", params={"task_id": tid, "action": "done"})).json()
        dd = dlog["items"][0]["detail"]
        warns = dd.get("warnings") or []
        assert any("owner_mismatch" in w and "agent:demo-peer" in w for w in warns), (warns, dd)
        # ★ **本段在 2026-10-07 改过**（自审角度 C 的 CR-1）：
        #
        # 原文逐字：「实现者判据 = `owner_hint or by` = `agent:demo-owner` ≠ checked_by(`agent:demo-peer`)
        #   → 不算同源复核」。**那正是 CR-3 判为错的那条规则**（把 `by` 当实现者）。
        #
        # 新口径（与闸门、卡面同源）：实现者 = {账本锚点, owner_hint, 开卡人}。
        # 实测本场景的账本（隔离复跑）：
        #   `update | actor=agent:demo-peer | to_status=doing`  ← **B 确实进了 doing**
        #   `create | actor=unattributed | to_status=inbox`
        # ⇒ 按账本锚点，**B 就是实现者** ⇒ `checked_by(B) == 实现者(B)` ⇒ **判同源是对的**
        #   （B 越权接力、又自己复核自己 —— 那**本来就该被标成同源**）。
        #
        # ⚠️ **原意完全保留**：本用例要守的是「**越权者没被洗白**」。
        #   而"没被洗白"的正确证据**不是** `same_source_check` 缺席（那是旧判据的产物），
        #   而是**下面那两条**：`owner_mismatch` 告警指名 demo-peer，且卡面归属**仍是 demo-owner**。
        #   新判据下同源**应当成立** —— 所以这里改成**断言它成立**（并说明为什么）。
        assert dd.get("same_source_check") is True, (
            "★ B 越权接力后又自己复核 ⇒ 按三锚点（B 是账本里的实现者）**应当**判同源", dd)
        # 越权后卡面归属仍是原归属（回读，不是只信 done 响应）
        cur2 = (await c.get(f"/api/tasks/{tid}")).json()
        assert cur2["owner_hint"] == "agent:demo-owner", cur2
        print("D3-OVERRIDE-KEEP-OWNER-OK")
        """
    )
    expect_ok(proc, "D3-OVERRIDE-KEEP-OWNER-OK")


def test_override_claim_not_self_certified_under_second_check_gate():
    """② 补充硬证据：二次检测硬闸开着时，越权者仍被算「实现者」→ 不能自证（反证闸真的开着）。"""
    proc = run_http_script(
        """
        os.environ["TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK"] = "1"

        proj = (await c.post("/api/projects", json={"name": "demo-alpha"})).json()
        t = (await c.post("/api/tasks", json={"title": "gate", "project_id": proj["id"]})).json()
        tid = t["id"]
        r = await c.patch(f"/api/tasks/{tid}", json={
            "status": "doing", "by": "agent:demo-peer", "override_reason": "demo-owner 离线"})
        assert r.status_code == 200, r.text
        assert r.json()["owner_hint"] == "agent:demo-owner", r.text

        # ⚠️ **契约在 P-02（2026-10-05）变了，本断言随之更新**：修前判据 `implementer = owner_hint or by`
        # ⇒ 越权者 demo-peer 自证时 `implementer = owner_hint(demo-owner)` ≠ demo-peer ⇒ 放行（原本断言 200）。
        # P-02 改为「实现者**集合**」= {账本锚点, done_by, by}，任一相等即拒（因 owner_hint 可被 PATCH 改写）
        # ⇒ 现在 checked_by(demo-peer) == by(demo-peer) ⇒ **422**。本用例原意由下面那条反事实断言继续承担。
        # 越权者自己复核自己 → 硬闸判「与实现者(agent:demo-owner)不同源」→ 放行；
        # 反事实：若归属被改写成 agent:demo-peer，这里会 422（作者自证）。
        r = await c.post(f"/api/tasks/{tid}/done", json={
            "note": "越权者自证", "by": "agent:demo-peer",
            "checked_by": "agent:demo-peer", "check_method": "probe"})
        assert r.status_code == 422, r.text

        # 反证闸真的开着：无越权的普通卡，实现者自证 → 422
        t2 = (await c.post("/api/tasks", json={"title": "gate2", "project_id": proj["id"]})).json()
        r = await c.post(f"/api/tasks/{t2['id']}/done", json={
            "note": "实现者自证", "by": "agent:demo-owner",
            "checked_by": "agent:demo-owner", "check_method": "probe"})
        assert r.status_code == 422, r.text
        print("D3-OVERRIDE-NOT-SELF-CERTIFIED-OK")
        """
    )
    expect_ok(proc, "D3-OVERRIDE-NOT-SELF-CERTIFIED-OK")


# ---------------------------------------------------------------------------
# 口径③：释放 / 状态回退不回退归属
# ---------------------------------------------------------------------------

def test_release_does_not_rollback_owner():
    """③ 释放（→inbox/planned）不回退归属；归属再成闸门；清空只能显式 PATCH owner_hint=null。"""
    proc = run_http_script(
        WATCH_OWNER_HINT + """
        t = (await c.post("/api/tasks", json={"title": "release"})).json()
        tid = t["id"]
        r = await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": "agent:demo-peer"})
        assert r.status_code == 200 and r.json()["owner_hint"] == "agent:demo-peer", r.text
        assert flushed[-1]["changed"] is True and flushed[-1]["added"] == ["agent:demo-peer"], flushed

        # 释放 → inbox：归属不回退
        r = await c.patch(f"/api/tasks/{tid}", json={"status": "inbox", "by": "agent:demo-peer"})
        assert r.status_code == 200 and r.json()["owner_hint"] == "agent:demo-peer", r.text
        # 回退 → planned：归属仍不回退
        r = await c.patch(f"/api/tasks/{tid}", json={"status": "planned", "by": "agent:demo-peer"})
        assert r.status_code == 200 and r.json()["owner_hint"] == "agent:demo-peer", r.text
        # ORM 旁证：领取那次带 owner_hint，释放/回退两次 UPDATE 都没带（列值原封不动）
        assert [f["changed"] for f in flushed] == [True, False, False], flushed

        # 归属没被释放清掉：另一个 agent 再领取仍须 override_reason
        r = await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": "agent:c"})
        assert r.status_code == 422, r.text
        cur = (await c.get(f"/api/tasks/{tid}")).json()
        assert cur["status"] == "planned" and cur["owner_hint"] == "agent:demo-peer", cur
        r = await c.patch(f"/api/tasks/{tid}", json={
            "status": "doing", "by": "agent:c", "override_reason": "b 已离线"})
        assert r.status_code == 200 and r.json()["owner_hint"] == "agent:demo-peer", r.text
        assert flushed[-1]["changed"] is False, flushed  # 越权领取同样不带 owner_hint 列

        # 唯一回退通道：显式置空
        r = await c.patch(f"/api/tasks/{tid}", json={"owner_hint": None})
        assert r.status_code == 200 and r.json()["owner_hint"] is None, r.text
        assert flushed[-1]["changed"] is True and "agent:demo-peer" in flushed[-1]["deleted"], flushed
        print("D3-RELEASE-NO-ROLLBACK-OK")
        """
    )
    expect_ok(proc, "D3-RELEASE-NO-ROLLBACK-OK")


# ---------------------------------------------------------------------------
# 口径④：与 PROJECT_OWNER_HINTS 项目级默认的优先级
# ---------------------------------------------------------------------------

def test_project_default_vs_claim_precedence():
    """④ 领取写入 > 项目级推断：推断只在建卡读一次（作闸门与种子），不被 PATCH 重新施加。"""
    proc = run_http_script(
        WATCH_OWNER_HINT + """
        proj = (await c.post("/api/projects", json={"name": "demo-alpha"})).json()

        # (a) 防御面：项目级默认仍是领取闸门（非归属且无理由 → 422）
        t1 = (await c.post("/api/tasks", json={"title": "gate", "project_id": proj["id"]})).json()
        assert t1["owner_hint"] == "agent:demo-owner", t1
        r = await c.patch(f"/api/tasks/{t1['id']}", json={"status": "doing", "by": "agent:demo-peer"})
        assert r.status_code == 422, r.text

        # (b) 冲突场景：human 领取推断卡 → 归属落 human（显式动作赢；若推断赢这里会仍是 agent:demo-owner）
        t2 = (await c.post("/api/tasks", json={"title": "human-wins", "project_id": proj["id"]})).json()
        r = await c.patch(f"/api/tasks/{t2['id']}", json={"status": "doing"})
        assert r.status_code == 200, r.text
        assert r.json()["owner_hint"] == "human", r.text
        assert flushed[-1]["changed"] is True and flushed[-1]["added"] == ["human"], flushed

        # (c) 推断不在 PATCH 时重新施加：先显式清空，再由无归属约束的 agent 领取 → 归属=领取者
        t3 = (await c.post("/api/tasks", json={"title": "no-reapply", "project_id": proj["id"]})).json()
        r = await c.patch(f"/api/tasks/{t3['id']}", json={"owner_hint": None})
        assert r.status_code == 200 and r.json()["owner_hint"] is None, r.text
        r = await c.patch(f"/api/tasks/{t3['id']}", json={"status": "doing", "by": "agent:z"})
        assert r.status_code == 200, r.text
        assert r.json()["owner_hint"] == "agent:z", r.text
        assert flushed[-1]["changed"] is True and flushed[-1]["added"] == ["agent:z"], flushed
        print("D3-PRECEDENCE-OK")
        """
    )
    expect_ok(proc, "D3-PRECEDENCE-OK")


# ---------------------------------------------------------------------------
# 负向：非法 actor
# ---------------------------------------------------------------------------

def test_invalid_claim_actor_rejected_without_write():
    """负向：非法 actor 领取 → 422 且状态/归属/activity 全不动；非领取 PATCH 不受此校验影响。"""
    proc = run_http_script(
        """
        t = (await c.post("/api/tasks", json={"title": "bad-actor"})).json()
        tid = t["id"]

        for bad in ["robot", "agent:", "env:", "human:boss", "agent:x\\r\\ny"]:
            r = await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": bad})
            assert r.status_code == 422, (bad, r.status_code, r.text)
            assert "agent:<name>" in r.json()["detail"], (bad, r.text)

        cur = (await c.get(f"/api/tasks/{tid}")).json()
        assert cur["status"] == "inbox", cur
        assert cur["owner_hint"] is None, cur
        for action in ("update", "claim_override"):
            log = (await c.get("/api/activity", params={"task_id": tid, "action": action})).json()
            assert log["total"] == 0, (action, log)

        # 非法 actor + 有 override_reason → 仍 422（形态校验先于软闸）
        r = await c.patch(f"/api/tasks/{tid}", json={
            "status": "doing", "by": "robot", "override_reason": "随便编"})
        assert r.status_code == 422, r.text

        # 合法形态放行并写入
        r = await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": "agent:ok"})
        assert r.status_code == 200 and r.json()["owner_hint"] == "agent:ok", r.text

        # 归一化：首尾空白去掉（"  agent:v  " → "agent:v"）。
        # 内部空白**不拒绝**：判据与 schemas.insight.is_valid_actor(^(human|agent:.+)$) 同严格度，
        # 否则同一个 actor 在 done（checked_by）合法、在 claim 非法 = 两端判据打架。
        t3 = (await c.post("/api/tasks", json={"title": "trim"})).json()
        r = await c.patch(f"/api/tasks/{t3['id']}", json={"status": "doing", "by": "  agent:v  "})
        assert r.status_code == 200, r.text
        assert r.json()["owner_hint"] == "agent:v", r.text

        # 非法 actor 的 422 也不落状态（缓存未写回时的兜底复核）
        cur2 = (await c.get(f"/api/tasks/{tid}")).json()
        assert cur2["owner_hint"] == "agent:ok" and cur2["status"] == "doing", cur2

        # ⚠️ **本条在 E86 被有意改过：非领取 PATCH 的 by 现在也要过判据。**
        #
        # 修前这里断言的是 "200（不引入新校验门，历史行为不变）" —— 那是 D3 时代的取舍，
        # 目标是"别把**领取语义**（owner_hint 软闸）混进非领取路径"。
        # 但它的副作用是：`by="robot"` 这类脏值会被**原样写进 `activity_log.actor`**
        # （第四轮独立复核实测：`hermes` / `agent:x;DROP--` / `agent:o'brien` 全 200 并落库），
        # 而同族其它通道（note / done / 建卡 source / steps）**都是 422** —— 唯独这条漏。
        #
        # ⇒ E86 收紧的是**字符集判据**（不是领取语义）：非领取路径**仍然不写 owner_hint、
        #    仍然不触发软闸**（下面两条断言继续守住这一点），只是不再接受垃圾身份。
        #    这是**有意的对外行为变更**，已在卡与交付报告里登记。
        t2 = (await c.post("/api/tasks", json={"title": "non-claim"})).json()
        r = await c.patch(f"/api/tasks/{t2['id']}", json={"priority": 1, "by": "robot"})
        assert r.status_code == 422, ("脏 by 在非领取路径也必须被拒", r.status_code, r.text)
        assert "agent:<name>" in r.json()["detail"], r.text

        # 非领取路径**不写归属、不触发领取软闸**（D3 的原意照旧成立）
        r = await c.patch(f"/api/tasks/{t2['id']}", json={"priority": 1})
        assert r.status_code == 200, r.text
        assert r.json()["owner_hint"] is None, r.text
        assert r.json()["priority"] == 1, r.text
        # 合法 by 在非领取路径照旧放行（且仍不写归属）
        r = await c.patch(f"/api/tasks/{t2['id']}", json={"priority": 2, "by": "agent:ok"})
        assert r.status_code == 200, r.text
        assert r.json()["owner_hint"] is None, r.text
        print("D3-BAD-ACTOR-OK")
        """
    )
    expect_ok(proc, "D3-BAD-ACTOR-OK")


# ---------------------------------------------------------------------------
# 机读契约：policy 文案与实现一致（防漂移）
# ---------------------------------------------------------------------------

def test_policy_text_matches_claim_behavior():
    """policy.states.tasks.rules 的归属口径文案与实现同进程实测对齐；T-54 actors 段零改动。"""
    proc = run_http_script(
        """
        pol = (await c.get("/api/agent/policy")).json()
        rules = "\\n".join((x.get("rule") if isinstance(x, dict) else x) or "" for x in pol["states"]["tasks"]["rules"])
        for phrase in ["归属由领取动作写入", "env:<machine>", "非法形态 → 422",
                       "不改写", "不回退归属", "显式值优先"]:
            assert phrase in rules, (phrase, rules)

        # 文案逐条对应行为（同进程实测，防「文档说 A 实现做 B」）
        t = (await c.post("/api/tasks", json={"title": "parity"})).json()
        r = await c.patch(f"/api/tasks/{t['id']}", json={"status": "doing", "by": "agent:p"})
        assert r.status_code == 200 and r.json()["owner_hint"] == "agent:p", r.text  # 「谁领谁的」
        r = await c.patch(f"/api/tasks/{t['id']}", json={"status": "planned"})
        assert r.json()["owner_hint"] == "agent:p", r.text                            # 「不回退归属」
        r = await c.patch(f"/api/tasks/{t['id']}", json={"status": "doing", "by": "agent:q"})
        assert r.status_code == 422, r.text                                          # 「软闸」
        r = await c.patch(f"/api/tasks/{t['id']}", json={"status": "doing", "by": "robot"})
        assert r.status_code == 422, r.text                                          # 「非法形态 → 422」

        # 本卡未动 T-54 的 actors 段（valid_forms 不变，parity 不漂移）
        assert pol["actors"]["valid_forms"] == ["human", "agent:<name>"], pol["actors"]
        print("D3-POLICY-TEXT-PARITY-OK")
        """
    )
    expect_ok(proc, "D3-POLICY-TEXT-PARITY-OK")
