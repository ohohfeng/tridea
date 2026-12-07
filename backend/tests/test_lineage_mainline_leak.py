"""D1：is_mainline 继承泄漏（「被否」不传染）回归测试。

病灶（真库实测，2026-09-23 只读快照 /data/tridea.db）：
`record_lineage` 曾无条件 `node.is_mainline = parent.is_mainline`，配合「reject 自身
置 False」，使**被否这一事实沿链向下传染** —— 最大谱系树（root 7b6eb542，49 节点）
里有 20 个 complete（depth 29→48 连续一条链）被继承成 is_mainline=False，
画布按子节点判边样式（`lineageLayout.ts:126-160`）把它们画成 mint 细线死支。

新规则（`services/lineage.py::_inherited_is_mainline`，单一判据来源）：
1) 父非主线且父 node_type=='reject' → 子**回落主线 True**（被否不传染）；
2) 父是分支形体（fork；revive 产出的 promote 由 API 显式置 False）→ 子继承 False
   **不回落**（分支内推进留在分支上，不许被吸回主干）。

覆盖（全部走 `TRIDEA_DB_PATH` 临时库，不碰真库；子进程隔离 harness 同
test_lineage_revive_merge_fork.py / test_t49_decision_reason.py）：
- 四种链：reject→done / reject→fork→done / revive→done / fork→done
- 回落范围（D1 决策）：非分支形体都回落（adopt / revise 同样回落），
  fork 豁免（`reject → fork` 不得被翻成主线 —— 与旧 bug 同构的反向反转）
- 回归：被否节点自身永远非主线（连续 3 条 reject，复刻真库 d26-28）
- 两条真实写入路径：`api/insights.py` dismiss 后 done、`services/upstream_jobs.py`
  supersede（旧上游卡被新版本接管）后 done —— 二者都是「自动串链挂到 reject 之后」
"""  # noqa: D400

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


def run_script(script_body: str) -> subprocess.CompletedProcess[str]:
    """子进程内：init_db（TRIDEA_DB_PATH 临时库）→ ASGITransport 起 app → 执行脚本。"""
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "lineage-mainline-leak.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)  # 写 token 校验关闭（与既有测试同例）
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


# 公共 helper：注入每个脚本头部（真实写入路径 = 服务层 record_lineage + HTTP 端点）
COMMON = """
from app.database import async_session
from app.services.lineage import record_lineage

async def new_project(name):
    r = await c.post("/api/projects", json={"name": name})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]

async def add_node(**kw):
    async with async_session() as db:
        n = await record_lineage(db, **kw)
        await db.commit()
        return n.id, n.is_mainline, n.depth

async def tree_of(root_id):
    r = await c.get("/api/lineage/tree", params={"root_id": root_id})
    assert r.status_code == 200, r.text
    return r.json()

def by_id(tree):
    return {n["id"]: n for n in tree["nodes"]}

def ml(tree):
    return {n["id"]: n["is_mainline"] for n in tree["nodes"]}

async def mainline_chain(pid):
    root_id = (await add_node(node_type="complete", project_id=pid,
                              note="立项决策", actor="human", title="立项"))[0]
    return root_id
"""


def wrap(script_body: str) -> str:
    return COMMON + textwrap.dedent(script_body).strip()


# ---------------------------------------------------------------------------
# 链 1：reject → done  —— 本卡要修的正例：被否之后主干继续，done 必须回主线
# ---------------------------------------------------------------------------
def test_chain_reject_then_done_falls_back_to_mainline():
    proc = run_script(
        wrap(
            """
            pid = await new_project("Repo D1-a")
            root_id, root_ml, root_d = await add_node(
                node_type="complete", project_id=pid, note="立项", actor="human")
            assert root_ml is True and root_d == 0, (root_ml, root_d)

            rej_id, rej_ml, rej_d = await add_node(
                node_type="reject", project_id=pid, parent_id=root_id,
                note="方案A被否", actor="human")
            assert rej_ml is False, "被否节点自身必须非主线（T-49b M4 不回退）"
            assert rej_d == 1, rej_d

            # 链 1：reject → done（显式父）
            done_id, done_ml, done_d = await add_node(
                node_type="complete", project_id=pid, parent_id=rej_id,
                note="被否之后继续推进的完成", actor="human")
            assert done_ml is True, (
                "被否不传染：reject 之子应回落主线，实际仍被画成死支"
            )
            assert done_d == 2, done_d

            tree = await tree_of(root_id)
            variant = ml(tree)
            assert variant[rej_id] is False and variant[done_id] is True, variant
            """
        )
    )
    expect_ok(proc)


def test_autochain_after_reject_falls_back_to_mainline():
    """An automatically chosen reject parent must not leak branch status onto the next mainline node."""
    proc = run_script(
        wrap(
            """
            pid = await new_project("Repo D1-a2")
            root_id, _, _ = await add_node(
                node_type="complete", project_id=pid, note="立项", actor="human")
            rej_id, rej_ml, _ = await add_node(
                node_type="reject", project_id=pid, note="方案A被否", actor="human")
            assert rej_ml is False, rej_ml

            # 不给 parent_id → 自动串链取「同项目最近节点」= 刚落库的 reject
            async with async_session() as db:
                n = await record_lineage(db, node_type="complete", project_id=pid,
                                         note="自动串链的完成", actor="agent:dsh-b")
                await db.commit()
                assert n.parent_id == rej_id, (n.parent_id, rej_id)
                assert n.is_mainline is True, (
                    "自动串链到 reject 之后必须回主线"
                )
                done_id = n.id
            tree = await tree_of(root_id)
            assert ml(tree) == {root_id: True, rej_id: False, done_id: True}, ml(tree)
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 链 2：reject → fork → done —— 分支形体传染：分支里的 done 留在分支
# ---------------------------------------------------------------------------
def test_chain_reject_fork_then_done_stays_on_branch():
    proc = run_script(
        wrap(
            """
            pid = await new_project("Repo D1-b")
            root_id, _, _ = await add_node(
                node_type="complete", project_id=pid, note="立项", actor="human")
            rej_id, rej_ml, _ = await add_node(
                node_type="reject", project_id=pid, parent_id=root_id,
                note="方案A被否", actor="human")
            assert rej_ml is False

            # 真实路径：HTTP fork 端点（fork 产物 is_mainline 强制 False）
            fr = await c.post(f"/api/lineage/{rej_id}/fork",
                              params={"note": "从被否方案里分叉出新候选", "actor": "human"})
            assert fr.status_code == 200, fr.text
            fork = fr.json()
            assert fork["is_mainline"] is False, (
                "分支形体不参与「父被否→回落」：reject→fork 的 fork 仍是分支"
            )

            # 链 2：fork → done（分支里继续推进的完成）
            done_id, done_ml, done_d = await add_node(
                node_type="complete", project_id=pid, parent_id=fork["id"],
                note="分支内推进完成", actor="human")
            assert done_ml is False, (
                "分支内 done 必须留在分支：拉回主线会抹掉分支推进"
            )
            assert done_d == fork["depth"] + 1, (done_d, fork["depth"])

            tree = await tree_of(root_id)
            variant = ml(tree)
            assert variant == {root_id: True, rej_id: False,
                               fork["id"]: False, done_id: False}, variant
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 链 3：revive → done —— revive 长出的是分支，其推进留在分支
# ---------------------------------------------------------------------------
def test_chain_revive_then_done_stays_on_branch():
    proc = run_script(
        wrap(
            """
            pid = await new_project("Repo D1-c")
            root_id, _, _ = await add_node(
                node_type="complete", project_id=pid, note="立项", actor="human")
            rej_id, rej_ml, _ = await add_node(
                node_type="reject", project_id=pid, parent_id=root_id,
                note="方案A被否", actor="human")
            assert rej_ml is False

            # 真实路径：HTTP revive 端点（复活长出的是分支，promote + 显式非主线）
            rv = await c.post(f"/api/lineage/{rej_id}/revive",
                              params={"note": "前置条件已满足，重启方案A", "actor": "human"})
            assert rv.status_code == 200, rv.text
            revived = rv.json()
            assert revived["node_type"] == "promote", revived
            assert revived["is_mainline"] is False, revived

            # 链 3：revive → done（复活分支里继续推进的完成）
            done_id, done_ml, _ = await add_node(
                node_type="complete", project_id=pid, parent_id=revived["id"],
                note="复活分支推进完成", actor="human")
            assert done_ml is False, (
                "父是 promote（revive 产物）不是 reject → 不回落，留在分支"
            )

            tree = await tree_of(root_id)
            variant = ml(tree)
            assert variant == {root_id: True, rej_id: False,
                               revived["id"]: False, done_id: False}, variant
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 链 4：fork → done —— 主干上分叉，分支推进同样不外泄回主干
# ---------------------------------------------------------------------------
def test_chain_fork_then_done_stays_on_branch():
    proc = run_script(
        wrap(
            """
            pid = await new_project("Repo D1-d")
            root_id, _, _ = await add_node(
                node_type="complete", project_id=pid, note="立项", actor="human")

            fr = await c.post(f"/api/lineage/{root_id}/fork",
                              params={"note": "另一种走法", "actor": "human"})
            assert fr.status_code == 200, fr.text
            fork = fr.json()
            assert fork["is_mainline"] is False, fork

            done_id, done_ml, _ = await add_node(
                node_type="complete", project_id=pid, parent_id=fork["id"],
                note="分支推进完成", actor="human")
            assert done_ml is False, done_ml

            # 负向对照：主干上（root 之下）的 done 仍必须是主线 —— 证明改动没有
            # 把「一切皆主线」当成修法
            main_done, main_ml, _ = await add_node(
                node_type="complete", project_id=pid, parent_id=root_id,
                note="主干推进完成", actor="human")
            assert main_ml is True, main_ml

            tree = await tree_of(root_id)
            variant = ml(tree)
            assert variant == {root_id: True, fork["id"]: False, done_id: False,
                               main_done: True}, variant
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 回落范围（D1 决策）：非分支形体都回落，fork 豁免
# ---------------------------------------------------------------------------
def test_fallback_scope_all_non_branch_types():
    """回落范围 = 所有非分支形体（complete / adopt / revise），不是只回落 complete。

    - 若只回落 complete：reject 之后 adopt/revise 仍被画成死支 —— 同源泄漏未清净；
    - 若「所有 node_type 一律回落」：reject→fork 的 fork 会被翻成主线 —— 分支形体
      被抹掉（与旧 bug 同构的反向反转）。
    本用例把两侧边界都钉住。
    """
    proc = run_script(
        wrap(
            """
            pid = await new_project("Repo D1-e")
            root_id, _, _ = await add_node(
                node_type="complete", project_id=pid, note="立项", actor="human")
            rej_id, rej_ml, _ = await add_node(
                node_type="reject", project_id=pid, parent_id=root_id,
                note="方案A被否", actor="human")
            assert rej_ml is False

            adopted, adopted_ml, _ = await add_node(
                node_type="adopt", project_id=pid, parent_id=rej_id,
                note="被否之后采纳另一条建议", actor="human")
            assert adopted_ml is True, "adopt 也在主干上：只回落 complete 会漏掉它"

            revised, revised_ml, _ = await add_node(
                node_type="revise", project_id=pid, parent_id=rej_id,
                note="被否之后原地迭代另一条建议", actor="human")
            assert revised_ml is True, "revise 同理"

            # 豁免侧：fork 即便挂在被否节点下，也不得被翻成主线
            async with async_session() as db:
                fk = await record_lineage(db, node_type="fork", project_id=pid,
                                          parent_id=rej_id, note="被否后分叉候选",
                                          actor="human")
                await db.commit()
                assert fk.is_mainline is False, "fork 是分支形体，不参与回落"
                fork_id = fk.id

            # reject 自身永不被回落逻辑翻成 True（连续被否，复刻真库 d26-28）
            r2, r2_ml, _ = await add_node(
                node_type="reject", project_id=pid, parent_id=rej_id,
                note="第二个被否", actor="human")
            r3, r3_ml, _ = await add_node(
                node_type="reject", project_id=pid, parent_id=r2,
                note="第三个被否", actor="human")
            assert (r2_ml, r3_ml) == (False, False), (r2_ml, r3_ml)

            tree = await tree_of(root_id)
            variant = ml(tree)
            assert variant == {root_id: True, rej_id: False, adopted: True,
                               revised: True, fork_id: False, r2: False,
                               r3: False}, variant
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 真实写入路径 ①：api/insights.py dismiss 后 done
# ---------------------------------------------------------------------------
def test_real_path_insight_dismiss_then_task_done():
    proc = run_script(
        wrap(
            """
            pid = await new_project("Repo D1-f")
            # 先立一条主线（adopt），让 reject 走「有父继承」分支而非自立根
            lead = (await c.post("/api/insights", json={
                "title": "先采纳立主线", "writer": "agent:h", "model": "m",
                "confidence": 0.5, "evidence": ["n:0"], "target_project_id": pid})).json()
            r = await c.post(f"/api/insights/{lead['id']}/adopt", json={})
            assert r.status_code == 200, r.text

            ins = (await c.post("/api/insights", json={
                "title": "随后被否", "writer": "agent:h", "model": "m",
                "confidence": 0.5, "evidence": ["n:1"], "target_project_id": pid})).json()
            r = await c.post(f"/api/insights/{ins['id']}/dismiss",
                             json={"state": "dismissed", "note": "不适合当前阶段",
                                   "by": "human"})
            assert r.status_code == 200, r.text

            task = (await c.post("/api/tasks", json={
                "title": "被否之后的新任务", "project_id": pid})).json()
            r = await c.post(f"/api/tasks/{task['id']}/done",
                             json={"note": "做完了", "by": "human"})
            assert r.status_code == 200, r.text

            tree = (await c.get("/api/lineage/tree", params={"project_id": pid})).json()
            nodes = by_id(tree)
            rej = [n for n in tree["nodes"] if n["node_type"] == "reject"]
            done = [n for n in tree["nodes"] if n["node_type"] == "complete"]
            assert len(rej) == 1 and len(done) == 1, tree["nodes"]
            assert rej[0]["is_mainline"] is False, rej[0]
            # 关键断言：done 节点自动串链挂在 reject 之后，但必须是主线
            assert done[0]["parent_id"] == rej[0]["id"], (done[0], rej[0])
            assert done[0]["is_mainline"] is True, (
                "dismiss → done 的真实路径上，完成节点被继承成死支（本卡要修的泄漏）"
            )
            assert done[0]["source_ref"] == task["id"], done[0]
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 真实写入路径 ②：services/upstream_jobs.py supersede 后 done
# ---------------------------------------------------------------------------
def test_real_path_upstream_supersede_then_task_done():
    proc = run_script(
        wrap(
            """
            from app.models.insight import Insight
            from app.models.project import Project
            from app.services import upstream_jobs

            # 造一个跟踪类项目 + 一张旧版本未处置上游卡（方案 A 的回收对象）
            async with async_session() as db:
                proj = Project(name="Repo D1-g", slug="repo-d1-g", tags=["开源"],
                               upstream_url="https://github.com/o/r",
                               upstream_known_version="v1.0.0")
                db.add(proj)
                await db.flush()
                pid = proj.id
                old = Insight(kind="optimize", target_project_id=pid,
                              title="上游有新版本 v1.0.0", rationale="只读信号",
                              evidence=[{"type": "upstream", "url": proj.upstream_url,
                                         "latest_version": "v1.0.0"}],
                              state="new", writer="agent:upstream-check",
                              model="github-releases-api", confidence=1.0)
                db.add(old)
                await db.flush()
                old_id = old.id
                # 真实写入路径：新版本 → _ensure_update_insight → _supersede_stale_*
                new_id = await upstream_jobs._ensure_update_insight(db, proj, "v2.0.0")
                await db.commit()
                assert new_id, "新版本应落一张新卡"
                old_state = old.state
                checksum = (old.decision_note or "")
            assert old_state == "dismissed", old_state
            assert "v2.0.0" in checksum, checksum  # 留痕写明被谁取代

            tree0 = (await c.get("/api/lineage/tree", params={"project_id": pid})).json()
            rej = [n for n in tree0["nodes"] if n["node_type"] == "reject"]
            assert len(rej) == 1, tree0["nodes"]
            assert rej[0]["source_ref"] == old_id, rej[0]
            assert rej[0]["is_mainline"] is False, rej[0]

            task = (await c.post("/api/tasks", json={
                "title": "上游接管之后的新任务", "project_id": pid})).json()
            r = await c.post(f"/api/tasks/{task['id']}/done",
                             json={"note": "做完了", "by": "human"})
            assert r.status_code == 200, r.text

            tree = (await c.get("/api/lineage/tree", params={"project_id": pid})).json()
            done = [n for n in tree["nodes"] if n["node_type"] == "complete"]
            assert len(done) == 1, tree["nodes"]
            assert done[0]["parent_id"] == rej[0]["id"], (done[0], rej[0])
            assert done[0]["is_mainline"] is True, (
                "supersede（自动忽略旧上游卡）→ done 的路径同样不得传染"
            )
            """
        )
    )
    expect_ok(proc)
