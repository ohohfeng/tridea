"""T-54（后端 · 结算凭据）：迁移 338 + done 复核字段 + 软规则 + 硬闸 + PATCH 守护 + handoff。

规格 §3 第二个文件，覆盖十条：
① 迁移 338 幂等 + 老库既有卡三列为 NULL；
② done 带合法 checked_by + check_method → 200 且三列落库；
③ check_method="whatever" → 422；
④ checked_by="robot:1" → 422；
⑤ 缺复核字段（默认软）→ 200 且 activity 有 unchecked；
⑥ 同源复核 → 200 且 activity 有 same_source_check；
⑦ 开关打开（TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK=true）→ 无凭据 done 200/unchecked（完工待复核）、带凭据缺一/同源 422；
⑧ PATCH /api/tasks/{id} 传三个新键 → 422（三键都试，防只堵一个）；
⑨ handoff 响应含 policy 段且版本号与常量一致；
⑩ 已 done 再 done（重复）不因新字段报错。

harness 同 test_t52_note_attribution.py：子进程 + httpx.ASGITransport + TRIDEA_DB_PATH 临时库。
"""

import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
from contextlib import closing
from pathlib import Path
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))

T54_COLUMNS = {"checked_by", "check_method", "checked_at"}


def _env(db_path: Path, extra: dict | None = None) -> dict:
    env = os.environ.copy()
    env["TRIDEA_DB_PATH"] = str(db_path)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    env.pop("TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK", None)
    if extra:
        env.update(extra)
    return env


def run_http_script(script_body: str, extra_env: dict | None = None) -> subprocess.CompletedProcess[str]:
    """在子进程里以 httpx ASGITransport 打 app（临时库，HTTP 层语义）。"""
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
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
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=_env(Path(tmp) / "t54.db", extra_env),
            text=True,
            capture_output=True,
            check=False,
        )


def run_init(db_path: Path, times: int = 1) -> list[subprocess.CompletedProcess[str]]:
    """跑 init_db（可重复）—— 迁移幂等断言用（同 test_database_migrations.py 写法）。"""
    proc_script = (
        "import asyncio\nimport app.models\n"
        "from app.database import engine, init_db\n"
        "async def main():\n"
        "    await init_db()\n"
        "    await engine.dispose()\n"
        "asyncio.run(main())"
    )
    procs = []
    for _ in range(times):
        procs.append(
            subprocess.run(
                [PYTHON, "-c", proc_script],
                cwd=BACKEND_ROOT,
                env=_env(db_path),
                text=True,
                capture_output=True,
                check=False,
            )
        )
    return procs


def expect_ok(proc: subprocess.CompletedProcess[str], marker: str) -> None:
    assert_ok(proc)
    assert marker in proc.stdout, f"missing {marker} in stdout:\n{proc.stdout}"


# ---------------------------------------------------------------------------
# ① 迁移 338
# ---------------------------------------------------------------------------

def test_migration_338_is_idempotent_and_legacy_cards_are_null():
    """老库（tasks 无这三列）+ 一张既有卡 → 迁移只加列、老卡三列为 NULL、版本号不重复。"""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "legacy.db"
        # 老 tasks 表：只有 338 之前就存在的列（create_all 不会改已存在的表）
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript(
                """
                CREATE TABLE tasks (
                    id VARCHAR(36) PRIMARY KEY,
                    title VARCHAR(200) NOT NULL,
                    detail TEXT,
                    status VARCHAR(20),
                    priority INTEGER,
                    created_at DATETIME,
                    updated_at DATETIME
                );
                INSERT INTO tasks(id, title, detail, status, priority)
                VALUES ('legacy-card-1', '老库既有卡', '', 'doing', 3);
                """
            )

        for proc in run_init(db_path, times=2):
            assert proc.returncode == 0, proc.stderr

        with closing(sqlite3.connect(db_path)) as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
            idx = {row[1] for row in conn.execute("PRAGMA index_list(tasks)")}
            versions = [r[0] for r in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version")]
            rows_338 = conn.execute(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = 338").fetchone()[0]
            legacy = conn.execute(
                "SELECT checked_by, check_method, checked_at FROM tasks WHERE id = 'legacy-card-1'"
            ).fetchone()

        assert T54_COLUMNS <= cols, sorted(cols)
        # 老卡三列必须为 NULL —— NULL = 没记录（不是"复核没过"，也不能被默认值伪造成已复核）
        assert legacy == (None, None, None), legacy
        # 迁移幂等：连跑两次 init_db，338 只登记一行、版本号无重复
        assert rows_338 == 1, rows_338
        assert versions == sorted(set(versions)), versions
        # 「最后一笔迁移」随最新迁移更新：338 = T-54；339 = R-20261001-14 ① 零流量下车（drop merges）。
        # 340 = 卡 40175b4c（req-ledger append-only 触发器 + FTS）
        # 344 = projects.sensitive 敏感隔离阶段 1（总卡 267e64a4）—— 阶段 1 提交漏改了这处
        # 旧 pin（只改了 test_database_migrations.py 的同款断言），阶段 2 顺手补上；
        # 338 的语义断言本身一字未动。
        assert versions[-1] == 344, versions  # 342 = 处置预批准批次（政策 A，卡 08bf3206）；343 = ready 消费面 waiting_on（MAW task-1）；344 = 敏感隔离阶段 1 projects.sensitive
        # 不建索引（新库/老库必须一致：迁移只能加列）
        assert not any("checked" in name for name in idx), idx


# ---------------------------------------------------------------------------
# ② 合法凭据落库（+ check_evidence 并入 evidence）
# ---------------------------------------------------------------------------

def test_done_legal_credentials_are_persisted():
    """② done 带合法 checked_by + check_method → 200；三列落库；check_evidence 按既有前缀并入。"""
    proc = run_http_script(
        """
        import sqlite3
        from app.database import DB_PATH

        t = (await c.post("/api/tasks", json={"title": "T54 凭据卡", "source": "manual"})).json()
        tid = t["id"]

        r = await c.post(f"/api/tasks/{tid}/done", json={
            "note": "实现完成，附二次检测证据",
            "by": "agent:impl",
            "checked_by": "agent:verifier",
            "check_method": "test",
            "check_evidence": ["doc:docs/taskboard/t54.md", "file:backend/tests/test_t54_policy.py"],
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "done", body
        assert body["checked_by"] == "agent:verifier", body
        assert body["check_method"] == "test", body
        assert body["checked_at"] is not None, body

        # 真落库（不是只回显）：直接读 sqlite 三列
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT checked_by, check_method, checked_at FROM tasks WHERE id = ?", (tid,)
            ).fetchone()
        assert row[0] == "agent:verifier", row
        assert row[1] == "test", row
        assert row[2], row

        # check_evidence 按既有 evidence 前缀约定并入（不新增第四套语法）
        card = (await c.get(f"/api/tasks/{tid}")).json()
        assert "doc:docs/taskboard/t54.md" in card["evidence"], card["evidence"]
        assert "file:backend/tests/test_t54_policy.py" in card["evidence"], card["evidence"]
        handoff = (await c.get(f"/api/tasks/{tid}/handoff")).json()
        assert "doc:docs/taskboard/t54.md" in handoff["evidence"]["doc"], handoff["evidence"]
        assert "file:backend/tests/test_t54_policy.py" in handoff["evidence"]["file"], handoff["evidence"]

        # 合法值全覆盖：六个方法都放行（白名单不许有笔误）
        for i, method in enumerate(["test", "probe", "dom", "pixel", "readback", "manual"]):
            t2 = (await c.post("/api/tasks", json={"title": f"方法 {method}"})).json()
            r2 = await c.post(f"/api/tasks/{t2['id']}/done", json={
                "note": "ok", "by": "agent:impl",
                "checked_by": "agent:verifier", "check_method": method})
            assert r2.status_code == 200, (method, r2.text)
        print("T54-CREDENTIALS-OK")
        """
    )
    expect_ok(proc, "T54-CREDENTIALS-OK")


# ---------------------------------------------------------------------------
# ③④ 非法值 → 422
# ---------------------------------------------------------------------------

def test_done_rejects_bad_check_method_and_bad_actor():
    """③ check_method 不在白名单 → 422；④ checked_by 非法 actor → 422；且不落库不改状态。"""
    proc = run_http_script(
        """
        t = (await c.post("/api/tasks", json={"title": "T54 拒绝卡"})).json()
        tid = t["id"]

        # ③ 白名单外的方法 → 422
        r = await c.post(f"/api/tasks/{tid}/done", json={
            "note": "n", "by": "agent:impl", "checked_by": "agent:verifier",
            "check_method": "whatever"})
        assert r.status_code == 422, r.text
        assert "check_method" in r.text, r.text

        # ④ 非法 actor（与纸条/建议侧同一判据）→ 422
        for bad in ("robot:1", "agent", "agent: "):
            r = await c.post(f"/api/tasks/{tid}/done", json={
                "note": "n", "by": "agent:impl", "checked_by": bad, "check_method": "test"})
            assert r.status_code == 422, (bad, r.text)
            assert "checked_by" in r.text, (bad, r.text)

        # 校验全部前置：以上失败请求不得半途改库（状态未动、三列仍 NULL）
        card = (await c.get(f"/api/tasks/{tid}")).json()
        assert card["status"] != "done", card
        assert card["checked_by"] is None and card["check_method"] is None and card["checked_at"] is None, card
        acts = (await c.get("/api/activity", params={"task_id": tid, "action": "done"})).json()
        assert acts["total"] == 0, acts

        # 空白串 = 未提供（软路径，不是非法值）→ 200，按「未复核」留痕
        t2 = (await c.post("/api/tasks", json={"title": "T54 空白复核者卡"})).json()
        r = await c.post(f"/api/tasks/{t2['id']}/done", json={
            "note": "n", "by": "agent:impl", "checked_by": "", "check_method": ""})
        assert r.status_code == 200, r.text
        assert r.json()["checked_by"] is None and r.json()["check_method"] is None, r.json()
        d = (await c.get("/api/activity", params={"task_id": t2["id"], "action": "done"})).json()["items"][0]["detail"]
        assert d.get("unchecked") is True, d
        print("T54-REJECT-OK")
        """
    )
    expect_ok(proc, "T54-REJECT-OK")


# ---------------------------------------------------------------------------
# ⑤⑥ 软规则（默认永不阻塞）
# ---------------------------------------------------------------------------

def test_done_without_check_records_unchecked_softly():
    """⑤ 缺复核字段（开关默认关）→ 200、三列 NULL、activity detail 有 unchecked。"""
    proc = run_http_script(
        """
        import sqlite3
        from app.database import DB_PATH

        t = (await c.post("/api/tasks", json={"title": "T54 软规则卡"})).json()
        tid = t["id"]
        r = await c.post(f"/api/tasks/{tid}/done", json={"note": "未复核直接完成", "by": "agent:impl"})
        assert r.status_code == 200, r.text
        card = r.json()
        assert card["status"] == "done", card
        assert card["checked_by"] is None and card["check_method"] is None, card
        assert card["checked_at"] is None, card

        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT checked_by, check_method, checked_at FROM tasks WHERE id = ?", (tid,)
            ).fetchone()
        assert row == (None, None, None), row

        acts = (await c.get("/api/activity", params={"task_id": tid, "action": "done"})).json()
        assert acts["total"] == 1, acts
        detail = acts["items"][0]["detail"]
        assert isinstance(detail, dict), detail
        assert detail.get("unchecked") is True, detail
        assert "same_source_check" not in detail, detail
        print("T54-UNCHECKED-SOFT-OK")
        """
    )
    expect_ok(proc, "T54-UNCHECKED-SOFT-OK")


def test_done_same_source_check_is_flagged_but_allowed():
    """⑥ 同源复核 → 200 + activity same_source_check；owner_hint 为空时按 by 判同源。"""
    proc = run_http_script(
        """
        # (a) owner_hint 显式 = 实现者；checked_by 与 owner_hint 同源
        t = (await c.post("/api/tasks", json={"title": "T54 同源卡", "owner_hint": "agent:impl"})).json()
        tid = t["id"]
        r = await c.post(f"/api/tasks/{tid}/done", json={
            "note": "自己检自己", "by": "agent:impl",
            "checked_by": "agent:impl", "check_method": "readback"})
        assert r.status_code == 200, r.text
        assert r.json()["checked_by"] == "agent:impl", r.json()

        acts = (await c.get("/api/activity", params={"task_id": tid, "action": "done"})).json()
        detail = acts["items"][0]["detail"]
        assert detail.get("same_source_check") is True, detail
        assert "unchecked" not in detail, detail

        # (b) ★ **本段在 2026-10-07 改过**（自审角度 C 的 CR-1）：
        #
        # 原文逐字写「owner_hint 为空 → 同源判据**回落本次 by**」，断言 `same_source_check is True`。
        # 而「把 `by` 当实现者」**正是 CR-3 判为错的那条规则**：
        #   `by` 是**本次的结算者**，不是实现者 —— 把它并进实现者集合，
        #   会让**标准结算形态**（复核者自己走 done 端点，即 `by == checked_by`）**恒被误判同源**。
        #   ⇒ 本段钉的是一个**已被推翻的口径**，必须按新口径重写。
        #
        # 新口径（与闸门、与卡面**同源**）：实现者集合 = {账本锚点, owner_hint, 开卡人}。
        #   ⇒ 要让「同源」成立，必须让 checked_by **命中其中一个锚点**。
        #   本段改用**开卡人**锚点：建卡时带 `source=agent:x`（它进 activity 的 create 记录）。
        t2 = (await c.post("/api/tasks", json={"title": "T54 同源卡2", "source": "agent:x"})).json()
        r2 = await c.post(f"/api/tasks/{t2['id']}/done", json={
            "note": "无 owner_hint 也判同源（靠开卡人锚点）", "by": "agent:other", "checked_by": "agent:x",
            "check_method": "probe"})
        assert r2.status_code == 200, r2.text
        d2 = (await c.get("/api/activity", params={"task_id": t2["id"], "action": "done"})).json()["items"][0]["detail"]
        assert d2.get("same_source_check") is True, d2
        # ★ **成对**：`by == checked_by`（结算者==复核者）**不得**被判同源 ——
        #    这正是 CR-3 的教训（旧判据会把它误判）。
        t2b = (await c.post("/api/tasks", json={"title": "T54 结算者当复核者", "source": "agent:creator"})).json()
        r2b = await c.post(f"/api/tasks/{t2b['id']}/done", json={
            "note": "复核者自己结算（标准形态）", "by": "agent:rev", "checked_by": "agent:rev",
            "check_method": "probe"})
        assert r2b.status_code == 200, r2b.text
        d2b = (await c.get("/api/activity", params={"task_id": t2b["id"], "action": "done"})).json()["items"][0]["detail"]
        assert d2b.get("same_source_check") is not True, (
            "★ 结算者 == 复核者 不得判同源（CR-3：by 不是实现者）", d2b)

        # (c) 非同源 → 两个标记都不出现（软规则不得误报）
        t3 = (await c.post("/api/tasks", json={"title": "T54 非同源卡", "owner_hint": "agent:impl"})).json()
        r3 = await c.post(f"/api/tasks/{t3['id']}/done", json={
            "note": "独立复核", "by": "agent:impl",
            "checked_by": "agent:other", "check_method": "test"})
        assert r3.status_code == 200, r3.text
        d3 = (await c.get("/api/activity", params={"task_id": t3["id"], "action": "done"})).json()["items"][0]["detail"]
        assert "same_source_check" not in d3 and "unchecked" not in d3, d3
        print("T54-SAME-SOURCE-OK")
        """
    )
    expect_ok(proc, "T54-SAME-SOURCE-OK")


# ---------------------------------------------------------------------------
# ⑦ 开关打开 → 硬闸
# ---------------------------------------------------------------------------

def test_second_check_gate_enforced_when_enabled():
    """⑦ 开关打开：无凭据 done 200/unchecked（待复核）；带凭据缺一/同源 422；合格 200。"""
    proc = run_http_script(
        """
        # 无凭据 → 200 且 unchecked（完工待复核；不再是 422）
        t = (await c.post("/api/tasks", json={"title": "T54 硬闸-完工待复核"})).json()
        r = await c.post(f"/api/tasks/{t['id']}/done", json={"note": "n", "by": "agent:impl"})
        assert r.status_code == 200, r.text
        assert r.json()["checked_by"] is None and r.json()["review_state"] == "unchecked", r.json()

        # 只给 checked_by 不给 check_method → 422（带凭据结算仍必须齐）
        t1 = (await c.post("/api/tasks", json={"title": "T54 硬闸-缺一"})).json()
        r1 = await c.post(f"/api/tasks/{t1['id']}/done", json={
            "note": "n", "by": "agent:impl", "checked_by": "agent:verifier"})
        assert r1.status_code == 422, r1.text

        # 同源 → 422
        t2 = (await c.post("/api/tasks", json={"title": "T54 硬闸-同源", "owner_hint": "agent:impl"})).json()
        r = await c.post(f"/api/tasks/{t2['id']}/done", json={
            "note": "n", "by": "agent:impl", "checked_by": "agent:impl", "check_method": "test"})
        assert r.status_code == 422, r.text
        assert "同源" in r.text, r.text
        assert (await c.get(f"/api/tasks/{t2['id']}")).json()["status"] != "done"

        # 合格复核（非实现者 + 合法方法）→ 200，三列落库
        r = await c.post(f"/api/tasks/{t2['id']}/done", json={
            "note": "独立复核通过", "by": "agent:impl",
            "checked_by": "agent:verifier", "check_method": "test"})
        assert r.status_code == 200, r.text
        assert r.json()["checked_by"] == "agent:verifier", r.json()
        assert r.json()["checked_at"] is not None, r.json()
        print("T54-GATE-OK")
        """,
        extra_env={"TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK": "true"},
    )
    expect_ok(proc, "T54-GATE-OK")


def test_second_check_gate_defaults_off():
    """反向哨兵：环境变量存在但值非真（"false"/"0"）时不拦 —— 默认关是硬要求。"""
    proc = run_http_script(
        """
        t = (await c.post("/api/tasks", json={"title": "T54 开关关"})).json()
        r = await c.post(f"/api/tasks/{t['id']}/done", json={"note": "n", "by": "agent:impl"})
        assert r.status_code == 200, r.text
        assert r.json()["checked_by"] is None, r.json()
        print("T54-GATE-OFF-OK")
        """,
        extra_env={"TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK": "false"},
    )
    expect_ok(proc, "T54-GATE-OFF-OK")


# ---------------------------------------------------------------------------
# ⑧ PATCH 守护
# ---------------------------------------------------------------------------

def test_patch_cannot_write_completion_check_fields():
    """⑧ PATCH /api/tasks/{id} 传三个新键 → 422（三键都要堵，且既有字段仍可改）。"""
    proc = run_http_script(
        """
        t = (await c.post("/api/tasks", json={"title": "T54 PATCH 守护卡"})).json()
        tid = t["id"]

        for payload in (
            {"checked_by": "agent:verifier"},
            {"check_method": "test"},
            {"checked_at": "2026-09-21T00:00:00"},
            {"checked_by": "agent:verifier", "check_method": "test", "checked_at": None},
        ):
            r = await c.patch(f"/api/tasks/{tid}", json=payload)
            assert r.status_code == 422, (payload, r.text)
            assert "done" in r.text, (payload, r.text)

        # 未受影响：既有字段照旧可改，且三列仍为 NULL（没被半途写进去）
        r = await c.patch(f"/api/tasks/{tid}", json={"priority": 1, "detail": "改一下"})
        assert r.status_code == 200, r.text
        card = r.json()
        assert card["priority"] == 1 and card["detail"] == "改一下", card
        assert card["checked_by"] is None and card["check_method"] is None and card["checked_at"] is None, card

        # 既有放行字段继续放行（completed_note / done_by 是既有行为，不许被顺手收紧）
        r = await c.patch(f"/api/tasks/{tid}", json={"completed_note": "手写备注", "done_by": "human"})
        assert r.status_code == 200, r.text
        print("T54-PATCH-GUARD-OK")
        """
    )
    expect_ok(proc, "T54-PATCH-GUARD-OK")


# ---------------------------------------------------------------------------
# ⑨ handoff policy 段
# ---------------------------------------------------------------------------

def test_handoff_includes_policy_segment():
    """⑨ handoff 响应含 policy 段（version/authorized_actions/settlement），既有五键结构不变。"""
    proc = run_http_script(
        """
        from app.constants import AUTHORIZED_ACTIONS, POLICY_VERSION, SETTLEMENT_POLICY

        t = (await c.post("/api/tasks", json={"title": "T54 handoff 卡"})).json()
        r = await c.get(f"/api/tasks/{t['id']}/handoff")
        assert r.status_code == 200, r.text
        body = r.json()

        # 既有五键结构不变（纯新增 policy 段）
        for key in ("card", "steps", "activity", "evidence", "docs"):
            assert key in body, sorted(body.keys())
        assert body["docs"] is None, body["docs"]

        pol = body["policy"]
        assert set(pol.keys()) == {"version", "authorized_actions", "settlement"}, sorted(pol.keys())
        assert pol["version"] == POLICY_VERSION, pol["version"]
        assert pol["authorized_actions"] == AUTHORIZED_ACTIONS, pol["authorized_actions"]
        assert pol["settlement"] == SETTLEMENT_POLICY, pol["settlement"]

        # 与独立端点同版本（两处必须一致，否则接手者看到两套口径）
        agent_pol = (await c.get("/api/agent/policy")).json()
        assert agent_pol["version"] == pol["version"], (agent_pol["version"], pol["version"])
        assert agent_pol["authorized_actions"] == pol["authorized_actions"]
        print("T54-HANDOFF-POLICY-OK")
        """
    )
    expect_ok(proc, "T54-HANDOFF-POLICY-OK")


# ---------------------------------------------------------------------------
# ⑩ 重复 done
# ---------------------------------------------------------------------------

def test_duplicate_done_unaffected_by_new_fields():
    """⑩ 已 done 再 done：带/不带新字段都 200（action=duplicate_complete），不因新字段报错。"""
    proc = run_http_script(
        """
        t = (await c.post("/api/tasks", json={"title": "T54 重复 done 卡"})).json()
        tid = t["id"]

        r = await c.post(f"/api/tasks/{tid}/done", json={
            "note": "首次完成", "by": "agent:impl", "checked_by": "agent:verifier",
            "check_method": "test"})
        assert r.status_code == 200, r.text
        assert r.json()["checked_by"] == "agent:verifier", r.json()

        # 重复 done，带新字段 → 200；不带新字段也 200
        for payload in (
            {"note": "重复一次", "by": "agent:impl", "checked_by": "agent:verifier", "check_method": "test"},
            {"note": "重复两次", "by": "agent:impl"},
        ):
            r2 = await c.post(f"/api/tasks/{tid}/done", json=payload)
            assert r2.status_code == 200, (payload, r2.text)
            assert r2.json()["status"] == "done", r2.json()

        # 重复不改凭据（首次那次的复核者仍是它）
        card = (await c.get(f"/api/tasks/{tid}")).json()
        assert card["checked_by"] == "agent:verifier", card

        acts = (await c.get("/api/activity", params={"task_id": tid})).json()
        actions = [i["action"] for i in acts["items"]]
        assert actions.count("duplicate_complete") == 2, actions
        print("T54-DUPLICATE-OK")
        """
    )
    expect_ok(proc, "T54-DUPLICATE-OK")
