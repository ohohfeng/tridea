"""D2 分支契约落地测试 —— NODE_TYPE_STATUS 六值 / 分支根写入契约 / `GET /api/lineage/branches`。

契约依据：`docs/plans/lineage-branch-contract.md`（老板 2026-09-22 接受其口径）。
本文件覆盖该文档：
- §6.1 可核对断言 **A1-A9**（对 `GET /api/lineage/branches` 的实测）；
- §6.2 反向用例 **R1 / R2 / R3 / R4 / R6 / R7 / R8**（R5 的"绕过服务层直写库"由 R1 的
  `display_label` 唯一化断言覆盖）；
- §2 写入契约：dismiss / upstream supersede 两个**分支根产出方**必须填
  `branch_label` + `title`，且**幂等分支也要补写**（否则存量永远填不上）；
- §3.1 六值映射（`adopt→adopted`、`fork→suggested`）的写入侧实测。

测试策略（同 `test_lineage_revive_merge_fork.py` / `test_p3_insights.py` 范式）：
- HTTP 场景走**子进程隔离 harness**：`TRIDEA_DB_PATH` 指向临时库，绝不碰生产库；
- 播种走服务层 `record_lineage`（真实写入路径），树形用显式 `parent_id` 固定
  （避免服务层的"自动串链"把形状改掉）；
- **N2 泄漏形态手工复现**（`is_mainline=False` 直接赋值）：`is_mainline` 继承泄漏修不修
  （task-6 / D1）都不影响本文件的断言 —— 修好后写入侧产不出泄漏，用例仍要能验证
  **聚合层**的哨兵与归属口径。

实测输出：`TRIDEA_D2_VERBOSE=1 pytest -q -s tests/test_lineage_branches.py`（子进程 stdout 会打印）。
"""

import asyncio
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
VERBOSE = os.environ.get("TRIDEA_D2_VERBOSE") == "1"

sys.path.insert(0, str(BACKEND_ROOT))


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "lineage-branches.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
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
    if VERBOSE and proc.stdout:
        print(proc.stdout)
    assert_ok(proc)


def wrap(body: str) -> str:
    return COMMON + textwrap.dedent(body).strip()


# 所有脚本共用的播种/断言工具
COMMON = '''
from app.database import async_session
from app.models.lineage import LineageNode
from app.models.task import Task
from app.services.lineage import record_lineage


async def mk(node_type, note, *, actor="human", parent_id=None, source_ref=None,
             title="", project_id=None, is_mainline=None):
    """播种一个谱系节点（显式 parent_id，绕开自动串链以保证形状确定）。

    is_mainline 显式给了就**直接覆盖**（服务层只认自己的继承规则）—— 用于手工复现
    §0.2 N2 的 is_mainline 继承泄漏，使聚合层断言不依赖写入侧是否已修 D1。
    """
    async with async_session() as db:
        n = await record_lineage(db, node_type=node_type, note=note, actor=actor,
                                 parent_id=parent_id, source_ref=source_ref,
                                 title=title, project_id=project_id)
        if is_mainline is not None:
            n.is_mainline = is_mainline
        await db.commit()
        return n.id


async def mk_task(title, status):
    async with async_session() as db:
        t = Task(title=title, status=status)
        db.add(t)
        await db.commit()
        return t.id


async def node_count_db():
    from sqlalchemy import func, select
    async with async_session() as db:
        return await db.scalar(select(func.count()).select_from(LineageNode))


async def get_branches(**params):
    r = await c.get("/api/lineage/branches", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def by_key(payload):
    return {b["key"]: b for b in payload["branches"]}


async def seed_realish():
    """与生产形态同构的树：主线链 + **9 个 reject 分支根**（3 挂主线链、6 独立 depth0）
    + 一条被 N2 泄漏污染的 reject 子树（2 reject + 2 complete）。

    对齐 §0.1/§0.2 的实测：9 个分支根全是 reject、覆盖全部非主线节点、零遗漏。
    节点总数 15，其中非主线 12（Σ node_count）、主线 3（unassigned）。
    """
    main = await mk("complete", "主线根", title="主线根")
    m2 = await mk("complete", "主线推进1", parent_id=main, title="主线1")
    m3 = await mk("complete", "主线推进2", parent_id=m2, title="主线2")
    # 分支 A：reject 根 + 后代，末端两个 complete 被泄漏标成非主线
    a1 = await mk("reject", "否A", parent_id=m3, title="被否方案A")
    a2 = await mk("reject", "否A-2", parent_id=a1, title="被否方案A-2")
    lk1 = await mk("complete", "泄漏完成1", parent_id=a2, title="泄漏1", is_mainline=False)
    lk2 = await mk("complete", "泄漏完成2", parent_id=lk1, title="泄漏2", is_mainline=False)
    # 分支 B / C：另外两个挂主线链的 reject 根
    b1 = await mk("reject", "否B", parent_id=m3, title="被否方案B")
    c1 = await mk("reject", "否C", parent_id=m2, title="被否方案C")
    # 6 个 depth0 独立 reject 根（R7）
    singles = [await mk("reject", f"独立否{i}", title=f"独立否{i}") for i in range(6)]
    return dict(main=main, m2=m2, m3=m3, a1=a1, a2=a2, lk1=lk1, lk2=lk2,
                b1=b1, c1=c1, singles=singles)
'''


# ---------------------------------------------------------------------------
# A1-A9：§6.1 可核对断言
# ---------------------------------------------------------------------------

def test_a1_to_a8_realish_shape():
    """A1 覆盖守恒 / A2 根判据 / A3 零重复 / A4 计数自洽 / A5 收敛自洽 /
    A6 今日快照形状（9 根全 reject）/ A7 complete 派生 / A8 空 label 不退化。"""
    proc = run_http_script(
        wrap(
            """
            ids = await seed_realish()
            payload = await get_branches()
            print("A1..A8 payload totals:", payload["totals"])

            # ── A6：分支根数 = 9，且 9 个 key 的 node_type 全为 reject（§0.2 N5 形态）──
            keys = [b["key"] for b in payload["branches"]]
            assert payload["totals"]["branches"] == 9, payload["totals"]
            assert sorted(keys) == sorted([ids["a1"], ids["b1"], ids["c1"]] + ids["singles"]), keys
            assert all(b["kind"] == "rejected" for b in payload["branches"]), payload["branches"]
            print("A6 ok: branches =", payload["totals"]["branches"], "keys all reject-kind")

            # ── A1：Σ node_count + 主线节点数 + 未归属哨兵 == /tree 的 nodes 总数 ──
            # （口径经 lead 2026-09-22 拍板：守恒用 mainline_count，哨兵用
            #   unassigned_mainline_count = 非主线却归不进任何分支的节点数）
            tree = (await c.get("/api/lineage/tree")).json()
            node_count = len(tree["nodes"])
            total_branch = sum(b["node_count"] for b in payload["branches"])
            t = payload["totals"]
            assert total_branch + t["mainline_count"] + t["unassigned_mainline_count"] == node_count, (
                total_branch, t, node_count)
            assert t["nodes"] == node_count, (t, node_count)
            assert t["mainline_count"] == 3 and t["unassigned_mainline_count"] == 0, t
            # A1b（不变量断言）：分类漏洞哨兵常态必须为 0，>0 即聚合漏算，不是"正常波动"
            print("A1 ok: sigma(node_count)=", total_branch,
                  "+ mainline=", t["mainline_count"],
                  "+ unassigned=", t["unassigned_mainline_count"],
                  "== nodes", node_count)
            print("A1b ok: unassigned_mainline_count =", t["unassigned_mainline_count"], "(恒 0)")

            # ── A2：每个 key 满足分支根判据（is_mainline=false 且 parent 空或 parent 主线）──
            nodes = {n["id"]: n for n in tree["nodes"]}
            for b in payload["branches"]:
                n = nodes[b["key"]]
                assert n["is_mainline"] is False, n
                pid = n["parent_id"]
                assert pid is None or nodes[pid]["is_mainline"] is True, (b["key"], pid)
            print("A2 ok:", len(payload["branches"]), "roots satisfy branch-root criterion")

            # ── A3：所有 node_ids 两两不相交（38 个非主线节点各属恰好 1 支）──
            seen = set()
            for b in payload["branches"]:
                s = set(b["node_ids"])
                assert not (s & seen), ("overlap", b["key"])
                seen |= s
            nonmain = {n["id"] for n in tree["nodes"] if not n["is_mainline"]}
            assert seen == nonmain, (len(seen), len(nonmain))
            print("A3 ok: disjoint, covers all", len(nonmain), "non-mainline nodes")

            # ── A4：Σ status_counts 值 == node_count ──
            for b in payload["branches"]:
                assert sum(b["status_counts"].values()) == b["node_count"], b
            print("A4 ok: status_counts sums match node_count for all branches")

            # ── A5：converged == (len(unconverged_reason) == 0) ──
            for b in payload["branches"]:
                assert b["converged"] == (len(b["unconverged_reason"]) == 0), b
            print("A5 ok: converged <-> empty unconverged_reason")

            # ── A8：label 全空时 branches == 分支根数（不是 1 条匿名巨分支）──
            assert all(b["label"] == "" for b in payload["branches"]), "本用例标签应全空"
            assert payload["totals"]["branches"] == len({b["key"] for b in payload["branches"]}) == 9
            print("A8 ok: 9 empty-label branches (not collapsed into 1)")

            # ── A7：complete 节点的 terminal 判定与其源任务 status 严格一致 ──
            t_done = await mk_task("已完成任务", "done")
            t_doing = await mk_task("进行中任务", "doing")
            t_done2 = await mk_task("已完成任务2", "done")
            t_doing2 = await mk_task("进行中任务2", "doing")
            root = await mk("complete", "任务完成落账", source_ref=t_done, title="done 节点")
            await mk("complete", "进行中的执行", parent_id=root, source_ref=t_doing, title="doing 节点")
            branch_root = await mk("reject", "否D", parent_id=root, title="被否D")
            # 三个 complete 显式钉成非主线（复现"执行节点挂在分支下"的形态）——
            # 不依赖写入侧是否已修 D1 的继承泄漏，计数断言才稳定。
            comp_done = await mk("complete", "分支里的完成", parent_id=branch_root,
                                 source_ref=t_done, title="分支内 done", is_mainline=False)
            comp_done2 = await mk("complete", "分支里的完成2", parent_id=comp_done,
                                  source_ref=t_done2, title="分支内 done2", is_mainline=False)
            await mk("complete", "分支里的进行", parent_id=comp_done2,
                     source_ref=t_doing2, title="分支内 doing", is_mainline=False)
            payload2 = await get_branches()
            d = by_key(payload2)[branch_root]
            assert d["node_count"] == 4, d
            assert d["terminal_count"] == 3, d          # reject + 2 个 done 的 complete
            assert d["open_count"] == 1, d              # doing 的 complete 落 open
            assert d["converged"] is False and "open_task" in d["unconverged_reason"], d
            print("A7 ok: complete terminal follows tasks.status — terminal",
                  d["terminal_count"], "open", d["open_count"], "reasons", d["unconverged_reason"])
            """
        )
    )
    expect_ok(proc)


def test_a9_leak_sentinel_long_chain():
    """A9 + R3：48 节点长链形态（3 reject + 19 泄漏 complete）。

    §6.1 A9 原文要求「修 N2 前 `af3c44b9` 必须带 `mainline_leak_suspect` 且 `node_count == 22`；
    修 N2 后必须 `== 3` 且无该 reason」。本用例把两种形态**都构造出来**分别断言：
    - 泄漏形态：19 个 complete 显式 `is_mainline=False` → node_count == 22 + 哨兵命中；
    - 修好后形态：同样的树把 19 个标回主线（= D1/task-6 修好继承泄漏后的等价状态）
      → node_count == 3、无哨兵、converged。

    ⚠️ **前提（勿误读为断言错误）**：这里断言的是**聚合层在新写入路径下的行为**，
    不是真库现状。D1 只改了**写入侧**的继承规则（`services/lineage.py` 的
    `_inherited_is_mainline`），**真库存量那 19/20 行 `is_mainline=false` 尚未回填**
    （回填=写生产数据，需老板授权，本卡不做）。故：
    - 泄漏形态用**显式赋值**复现（D1 修好后写入侧已产不出这种数据），断言聚合层能认出；
    - 修好后形态断言"若存量回填/或新数据下"的正确值 == 3，与 A9 后半句一致。
    两种形态都在同一个用例里跑，所以断言**既不依赖 D1 是否已落地，也不依赖存量是否回填**。
    """
    proc = run_http_script(
        wrap(
            """
            async def seed_chain(leaked):
                main = await mk("complete", "主线根", title="主线根")
                r1 = await mk("reject", "否1", parent_id=main, title="否1")
                r2 = await mk("reject", "否2", parent_id=r1, title="否2")
                r3 = await mk("reject", "否3", parent_id=r2, title="否3")
                prev = r3
                for i in range(19):
                    prev = await mk("complete", f"泄漏完成{i}", parent_id=prev,
                                    title=f"泄漏{i}", is_mainline=(False if leaked else True))
                return r1, main

            # ── 泄漏形态（今日生产 af3c44b9 的等价体）──
            r1, tree1 = await seed_chain(leaked=True)
            payload = await get_branches(root_id=tree1)
            assert payload["totals"]["branches"] == 1, payload["totals"]
            b = by_key(payload)[r1]
            assert b["node_count"] == 22, b["node_count"]
            assert "mainline_leak_suspect" in b["unconverged_reason"], b
            assert b["converged"] is False, b
            print("A9(泄漏期) ok: node_count=22, reasons =", b["unconverged_reason"])

            # ── 修好 D1 后的形态：19 个 complete 回到主线 ──
            r1b, tree2 = await seed_chain(leaked=False)
            payload2 = await get_branches(root_id=tree2)
            assert payload2["totals"]["branches"] == 1, payload2["totals"]
            b2 = payload2["branches"][0]
            assert b2["key"] == r1b, (b2["key"], r1b)
            assert b2["node_count"] == 3, b2["node_count"]   # 只含 3 个 reject
            assert b2["unconverged_reason"] == [], b2
            assert b2["converged"] is True, b2
            print("A9(修好后) ok: node_count=3, reasons = []  (D1 修好后的期望值)")
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# R 系列：§6.2 反向用例
# ---------------------------------------------------------------------------

def test_r1_empty_label_display_labels_distinct():
    """R1：空 label（今日真实形态 87/87）下，9 条分支的 `display_label` 必须互不相同。

    否则前端仍按泳道名分组 → 坍缩回 1 条泳道（§0.3 C3，实测代价）。
    """
    proc = run_http_script(
        wrap(
            """
            await seed_realish()
            payload = await get_branches()
            labels = [b["display_label"] for b in payload["branches"]]
            assert len(labels) == 9, labels
            assert len(set(labels)) == 9, labels
            assert all(b["label"] == "" and b["label_source"] == "derived"
                       for b in payload["branches"])
            print("R1 ok: 9 distinct derived display_labels =", labels)
            """
        )
    )
    expect_ok(proc)


def test_r2_single_node_fork_branch():
    """R2：单节点分支（fork 后未推进）→ node_count=1 / converged=false / [no_terminal_node]。

    ⚠️ 与文档的偏差（已报 lead）：§6.2 R2 的"说明"列说今日 3 个单节点根
    （`5d4751be`/`8dfa87b3`/`6111d23f`）就是此形状 —— 但 §0.2 N5 说这 9 个根**全是 reject**，
    而 `rejected` 本身就是终态 → 它们应为 `converged=true`、理由为空。故本用例按
    **场景列**（fork 后未推进）构造，不按"说明"列的存量根名断言。
    """
    proc = run_http_script(
        wrap(
            """
            main = await mk("complete", "主线根", title="主线根")
            r = await c.post(f"/api/lineage/{main}/fork",
                             params={"note": "试试另一条路", "actor": "human"})
            assert r.status_code == 200, r.text
            fork_id = r.json()["id"]
            # §3.1 六值映射：fork → suggested（不再靠 api/lineage.py 的单点赋值）
            assert r.json()["status"] == "suggested", r.json()
            assert r.json()["node_type"] == "fork", r.json()

            payload = await get_branches()
            b = by_key(payload)[fork_id]
            assert b["node_count"] == 1, b
            assert b["converged"] is False, b
            assert b["unconverged_reason"] == ["no_terminal_node"], b
            assert b["kind"] == "fork", b
            assert b["depth_min"] == b["depth_max"] == 1, b
            print("R2 ok: single fork branch =", {k: b[k] for k in
                  ("node_count", "converged", "unconverged_reason", "kind", "status_counts")})
            """
        )
    )
    expect_ok(proc)


def test_r4_all_mainline_tree_has_no_branch():
    """R4：全主线树（无分支）→ `branches == []`，且不产"主线泳道孤儿标签"。"""
    proc = run_http_script(
        wrap(
            """
            a = await mk("complete", "第一步", title="一")
            b = await mk("complete", "第二步", parent_id=a, title="二")
            d = await mk("complete", "第三步", parent_id=b, title="三")
            payload = await get_branches()
            assert payload["branches"] == [], payload["branches"]
            assert payload["totals"]["branches"] == 0, payload["totals"]
            assert payload["totals"]["converged"] == 0, payload["totals"]
            assert payload["totals"]["unsettled"] == 0, payload["totals"]
            assert payload["totals"]["mainline_count"] == 3, payload["totals"]
            assert payload["totals"]["unassigned_mainline_count"] == 0, payload["totals"]
            print("R4 ok: no branch out of an all-mainline tree; totals =", payload["totals"])
            """
        )
    )
    expect_ok(proc)


def test_r6_merged_branch_reports_return_to_mainline():
    """R6：已合并分支 → `converged=true` / `has_mainline_return=true` / `merged_into != null`。

    今日生产 0 例（`merged_from` 0/87，§0.1）→ 用例**构造**（走真实 merge 端点）。
    """
    proc = run_http_script(
        wrap(
            """
            main = await mk("complete", "主线根", title="主线根")
            m2 = await mk("complete", "主线推进", parent_id=main, title="主线1")
            rej = await mk("reject", "否A", parent_id=m2, title="被否方案A")

            r = await c.post(f"/api/lineage/{rej}/merge",
                             params={"note": "分支结论并回主线", "actor": "human"})
            assert r.status_code == 200, r.text
            merge_node = r.json()

            payload = await get_branches()
            b = by_key(payload)[rej]
            assert b["converged"] is True, b
            assert b["unconverged_reason"] == [], b
            assert b["has_mainline_return"] is True, b
            assert b["merged_into"] == merge_node["id"], (b["merged_into"], merge_node["id"])
            assert b["status_counts"]["merged"] == 1, b
            print("R6 ok: merged_into =", b["merged_into"], "converged =", b["converged"])
            """
        )
    )
    expect_ok(proc)


def test_r7_six_isolated_reject_roots_stay_separate():
    """R7：6 个 depth0 孤立 reject 根各自成支，**不得**被并进同项目的其他分支。"""
    proc = run_http_script(
        wrap(
            """
            ids = await seed_realish()
            payload = await get_branches()
            bmap = by_key(payload)
            for sid in ids["singles"]:
                b = bmap[sid]
                assert b["node_count"] == 1, b
                assert b["node_ids"] == [sid], b
                assert b["kind"] == "rejected", b
                assert b["converged"] is True, b          # rejected 本身即终态（§3.3）
                assert b["unconverged_reason"] == [], b
            # 反向：这 6 个 id 不得出现在任何别的分支成员里
            for b in payload["branches"]:
                if b["key"] in ids["singles"]:
                    continue
                assert not (set(b["node_ids"]) & set(ids["singles"])), b
            print("R7 ok: 6 isolated depth0 roots each own branch (node_count=1); totals =",
                  payload["totals"])
            """
        )
    )
    expect_ok(proc)


def test_r8_explicit_label_shows_up_as_label_source():
    """R8：手工 `PATCH branch_label='A'` → `label_source=explicit`、`display_label='A'`。"""
    proc = run_http_script(
        wrap(
            """
            main = await mk("complete", "主线根", title="主线根")
            rej = await mk("reject", "否A", parent_id=main, title="被否方案A")

            r = await c.patch(f"/api/lineage/{rej}", params={"branch_label": "A"})
            assert r.status_code == 200, r.text
            assert r.json()["branch_label"] == "A", r.json()

            payload = await get_branches()
            b = by_key(payload)[rej]
            assert b["label"] == "A", b
            assert b["label_source"] == "explicit", b
            assert b["display_label"] == "A", b
            print("R8 ok: explicit label A ->", {k: b[k] for k in ("label", "label_source", "display_label")})
            """
        )
    )
    expect_ok(proc)


def test_unassigned_sentinel_fires_when_classification_leaks():
    """`unassigned_mainline_count` 是**分类漏洞哨兵**（§4.2 裁决块 / §6.1 A1b 不变量，
    lead 2026-09-22 确认）：口径 = 「**非主线却归不进任何分支**」的节点数，
    **不是**主线节点数（主线数看 `totals.mainline_count`）。

    A1b 的常态是 **0**（生产快照实测 0）；本用例**故意构造**两种分类漏洞形态，
    证明哨兵会响而不是把节点静默漏算（A1 三项式在两种形态下都不许破）：

    ① 悬空 `parent_id`（父不存在）→ 既不是合法分支根，也到不了任何分支根；
    ② 父被 `project_id` 视图切在视图外（父属另一个项目）→ 根判据在本次视图内
       无法判定，**不许**被悄悄当成根（那会造出一个根判据不成立的假分支）。
    """
    proc = run_http_script(
        wrap(
            """
            # ① 悬空 parent：直接置一个不存在的 parent_id（服务层产不出这种数据，
            #    属 DB 直写 / 历史脏数据形态）
            orphan1 = await mk("complete", "父不存在的节点", title="孤儿1", is_mainline=False)
            async with async_session() as db:
                n = await db.get(LineageNode, orphan1)
                n.parent_id = "00000000-0000-4000-8000-000000000000"
                await db.commit()

            view = await get_branches()
            t = view["totals"]
            assert view["branches"] == [], view["branches"]
            assert t["unassigned_mainline_count"] == 1, t        # 哨兵命中
            assert t["mainline_count"] == 0 and t["nodes"] == 1, t
            assert 0 + t["mainline_count"] + t["unassigned_mainline_count"] == t["nodes"], t
            print("哨兵 ① ok（悬空 parent_id）：unassigned =", t["unassigned_mainline_count"])

            # ② 父在另一个项目 → 按 project_id 过滤时父不在视图内
            mom = await mk("reject", "否P2", title="被否（P2）", project_id="proj-P2")
            await mk("complete", "归属P1却父在P2", parent_id=mom,
                     project_id="proj-P1", title="孤儿2", is_mainline=False)
            v2 = await get_branches(project_id="proj-P1")
            t2 = v2["totals"]
            assert v2["branches"] == [], v2["branches"]
            assert t2["nodes"] == 1 and t2["unassigned_mainline_count"] == 1, t2
            assert 0 + t2["mainline_count"] + t2["unassigned_mainline_count"] == t2["nodes"], t2
            print("哨兵 ② ok（父在视图外）：unassigned =", t2["unassigned_mainline_count"])

            # 常态反证：正常形态（父都在视图内）→ 哨兵恒为 0（A1b 不变量）。
            # 按 root_id 取这棵新树的视图，避免被上面两个**故意的**漏洞形态污染。
            main = await mk("complete", "主线根", title="主线根")
            await mk("reject", "否A", parent_id=main, title="被否A")
            normal = await get_branches(root_id=main)
            assert normal["totals"]["unassigned_mainline_count"] == 0, normal["totals"]
            assert normal["totals"]["mainline_count"] == 1, normal["totals"]
            assert normal["totals"]["branches"] == 1, normal["totals"]
            print("A1b ok（常态）：unassigned = 0，mainline_count = 1，branches = 1")
            """
        )
    )
    expect_ok(proc)


def test_endpoint_404_and_param_validation_and_zero_write():
    """端点负向路径：未知 root_id → 404；空 root_id → 422；project_id 过滤器 → 200 空聚合；
    且**聚合端点零写入**（跑完比对谱系行数不变，§6.3 复核纪律）。"""
    proc = run_http_script(
        wrap(
            """
            main = await mk("complete", "主线根", title="主线根")
            rej = await mk("reject", "否A", parent_id=main, title="被否方案A")
            before = await node_count_db()

            r = await c.get("/api/lineage/branches", params={"root_id": "no-such-tree"})
            assert r.status_code == 404, (r.status_code, r.text)
            print("404 ok:", r.json())

            r = await c.get("/api/lineage/branches", params={"root_id": ""})
            assert r.status_code == 422, (r.status_code, r.text)
            print("422 ok (empty root_id):", r.status_code)

            r = await c.get("/api/lineage/branches", params={"project_id": "no-such-project"})
            assert r.status_code == 200, r.text
            assert r.json()["branches"] == [] and r.json()["totals"]["nodes"] == 0, r.json()
            print("200 empty-project ok:", r.json()["totals"])

            sub = await get_branches(root_id=main)
            assert [b["key"] for b in sub["branches"]] == [rej], sub
            assert sub["totals"]["nodes"] == 2, sub["totals"]
            print("root_id filter ok:", sub["totals"])

            for _ in range(3):
                await get_branches()
            after = await node_count_db()
            assert before == after == 2, (before, after)
            print("zero-write ok: lineage_nodes count", before, "->", after)
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# §3.1 六值映射（写入侧）
# ---------------------------------------------------------------------------

def test_node_type_status_mapping_six_values():
    """§3.1：promote→active / complete→active / adopt→**adopted** / reject→rejected /
    fork→**suggested** / revise→active。

    - `adopt→adopted`：由 insights adopt 与 lineage merge 两条真实路径实测；
    - `fork→suggested`：**删掉 api/lineage.py 的单点赋值后**仍为 suggested（映射表驱动）；
    - 绕过端点直调 `record_lineage(node_type='fork')` 也必须是 suggested（这就是删单点
      赋值的意义：脚本直写过去会静默落成 active）。
    """
    proc = run_http_script(
        wrap(
            """
            from app.services.lineage import NODE_TYPE_STATUS
            print("NODE_TYPE_STATUS =", NODE_TYPE_STATUS)
            assert NODE_TYPE_STATUS == {
                "promote": "active", "complete": "active", "adopt": "adopted",
                "reject": "rejected", "fork": "suggested", "revise": "active",
            }, NODE_TYPE_STATUS

            # 绕过端点直调服务层：fork 也必须拿到 suggested（无单点赋值可依赖）。
            # 注意映射表只管 **status**：is_mainline 仍由集成规则决定 ——
            # 直调路径无父 → 自立根（True），只有 fork 端点会把它强制置 False
            # （端点还负责 branch_label 派生）。这正是"同一语义两处定义"被消掉后的边界。
            direct = await mk("fork", "脚本直写 fork")
            assert direct, direct
            async with async_session() as db:
                node = await db.get(LineageNode, direct)
                assert node.status == "suggested", node.status

            # adopt → adopted：insight 采纳的真实路径
            ins = await c.post("/api/insights", json={
                "title": "统一重试工具", "writer": "agent:hermes-advisor", "model": "gpt-4o",
                "confidence": 0.8, "evidence": ["note:abc"], "kind": "optimize",
                "rationale": "两个项目各写了一份重试", "target_project_id": None})
            assert ins.status_code == 201, ins.text   # POST /api/insights = 201 Created
            ins_id = ins.json()["id"]
            r = await c.post(f"/api/insights/{ins_id}/adopt", json={"by": "human", "note": "采纳，进主线"})
            assert r.status_code == 200, r.text
            lst = (await c.get("/api/lineage", params={"source_ref": ins_id})).json()
            adopt_node = [x for x in lst["items"] if x["node_type"] == "adopt"]
            assert len(adopt_node) == 1, lst
            assert adopt_node[0]["status"] == "adopted", adopt_node
            # adopted 是终态 → 再 revise 应 409（顺带确认终态互斥没被本卡碰坏）
            r409 = await c.post(f"/api/insights/{ins_id}/revise", json={
                "by": "human", "note": "换个方向", "rationale": "改成抽公共库"})
            assert r409.status_code == 409, r409.text

            # revise → active：另起一条仍在演进的建议，原地迭代写 revise 节点
            ins2 = await c.post("/api/insights", json={
                "title": "拆分大模块", "writer": "agent:hermes-advisor", "model": "gpt-4o",
                "confidence": 0.7, "evidence": ["note:def"], "kind": "optimize",
                "rationale": "单文件太长", "target_project_id": None})
            ins2_id = ins2.json()["id"]
            r = await c.post(f"/api/insights/{ins2_id}/revise", json={
                "by": "human", "note": "改成分步拆", "rationale": "一步步来，先拆 I/O"})
            assert r.status_code == 200, r.text
            lst2 = (await c.get("/api/lineage", params={"source_ref": ins2_id})).json()
            rev = [x for x in lst2["items"] if x["node_type"] == "revise"]
            assert len(rev) == 1 and rev[0]["status"] == "active", lst2

            # promote（revive 端点）→ active，且分支根写入契约不变（label 派生自父）
            rej = await mk("reject", "否X", title="被否X")
            rv = await c.post(f"/api/lineage/{rej}/revive",
                              params={"note": "条件已满足", "actor": "human"})
            assert rv.status_code == 200, rv.text
            assert rv.json()["node_type"] == "promote" and rv.json()["status"] == "active", rv.json()

            # complete → active（保持不动：执行轴不写进决策账，§3.2）
            comp = await mk("complete", "任务完成")
            async with async_session() as db:
                cn = await db.get(LineageNode, comp)
                assert cn.status == "active", cn.status
            print("六值实测 ok: adopt=", adopt_node[0]["status"], "revise=", rev[0]["status"],
                  "fork=", "suggested", "promote=", rv.json()["status"], "complete=", cn.status)
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# §2 写入契约：分支根产出方必须填 branch_label + title（含幂等分支补写）
# ---------------------------------------------------------------------------

def test_dismiss_writes_branch_label_and_title():
    """dismiss = 分支根产出方（§2 #3）：新建节点必须带 `建议#<id8>` + title；
    重复 dismiss（幂等分支）**同样要补写** —— 存量节点在契约上线前是空的。"""
    proc = run_http_script(
        wrap(
            """
            ins = await c.post("/api/insights", json={
                "title": "把重复的部署脚本抽成一份", "writer": "agent:hermes-cron",
                "model": "gpt-4o", "confidence": 0.6, "evidence": ["note:xyz"],
                "kind": "optimize", "rationale": "三处各有一份", "target_project_id": None})
            ins_id = ins.json()["id"]

            r = await c.post(f"/api/insights/{ins_id}/dismiss",
                             json={"by": "human", "note": "暂不做"})
            assert r.status_code == 200, r.text
            lst = (await c.get("/api/lineage", params={"source_ref": ins_id})).json()
            nodes = [x for x in lst["items"] if x["node_type"] == "reject"]
            assert len(nodes) == 1, nodes

            async with async_session() as db:
                n = await db.get(LineageNode, nodes[0]["id"])
                assert n.branch_label == f"建议#{ins_id[:8]}", n.branch_label
                assert n.title == "把重复的部署脚本抽成一份", n.title
                assert len(n.branch_label) <= 20 and len(n.title) <= 200
                first_note = n.note

            # 幂等：重复 dismiss 不新增节点；路径走"已存在节点"分支
            r2 = await c.post(f"/api/insights/{ins_id}/dismiss", json={"by": "human"})
            assert r2.status_code == 200, r2.text
            lst2 = (await c.get("/api/lineage", params={"source_ref": ins_id})).json()
            assert len([x for x in lst2["items"] if x["node_type"] == "reject"]) == 1, lst2
            async with async_session() as db:
                n2 = await db.get(LineageNode, nodes[0]["id"])
                assert n2.note == first_note, "无新理由时不得覆盖既有 note"
            print("dismiss new-node ok:", {"branch_label": f"建议#{ins_id[:8]}",
                                           "title": "把重复的部署脚本抽成一份"})
            """
        )
    )
    expect_ok(proc)


def test_dismiss_backfills_existing_node_without_label():
    """幂等义务（§2 末尾）：**先存在**的 reject 节点（契约上线前写的、label/title 全空）
    在重复 dismiss 时必须被补写 —— 否则"先重复 dismiss、后上线新契约"的存量永远填不上。"""
    proc = run_http_script(
        wrap(
            """
            ins = await c.post("/api/insights", json={
                "title": "旧建议：统一日志格式", "writer": "agent:hermes-cron",
                "model": "gpt-4o", "confidence": 0.6, "evidence": ["note:old"],
                "kind": "optimize", "rationale": "格式不一", "target_project_id": None})
            ins_id = ins.json()["id"]

            # 契约上线前的形态：节点已在，但 label/title 空、且已有"人的理由"
            legacy = await mk("reject", "人的既有理由", source_ref=ins_id, title="")
            async with async_session() as db:
                n = await db.get(LineageNode, legacy)
                assert n.branch_label == "" and n.title == "", (n.branch_label, n.title)

            r = await c.post(f"/api/insights/{ins_id}/dismiss", json={"by": "human"})
            assert r.status_code == 200, r.text
            lst = (await c.get("/api/lineage", params={"source_ref": ins_id})).json()
            assert len([x for x in lst["items"] if x["node_type"] == "reject"]) == 1, lst
            async with async_session() as db:
                n = await db.get(LineageNode, legacy)
                assert n.branch_label == f"建议#{ins_id[:8]}", n.branch_label
                assert n.title == "旧建议：统一日志格式", n.title
                assert n.note == "人的既有理由", n.note   # 人的理由不得被覆盖（无新理由）
            print("backfill ok: branch_label/title 补齐，note 未被覆盖")
            """
        )
    )
    expect_ok(proc)


def test_branch_label_column_does_not_truncate_sqlite():
    """`branch_label` 列宽实测（§9 未验证项 2 / §5.3 风险 6）：**SQLite 不截断也不报错**。

    这条不是"契约要求"，而是把"为什么必须在写入侧显式截断"变成可复跑的实测：
    `VARCHAR(20)` 在本库（`sqlite+aiosqlite`）上写入 30 字符会**原样存回 30 字符**，
    所以列宽不构成防线 —— 一旦有人把 insight.title 直接塞进 branch_label，库不会拦。
    """
    proc = run_http_script(
        wrap(
            """
            long = "x" * 30
            async with async_session() as db:
                n = LineageNode(node_type="reject", note="列宽探针", actor="human",
                                title="t", branch_label=long)
                db.add(n)
                await db.commit()
                nid = n.id
            async with async_session() as db:
                n = await db.get(LineageNode, nid)
                assert n.branch_label == long, (len(n.branch_label), n.branch_label)
                print("SQLite VARCHAR(20) 实测：写入", len(long), "字符 → 读回",
                      len(n.branch_label), "字符（不截断、不报错）")
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 上游自动取代：分支根产出方（in-process harness，同 test_upstream_insight.py）
# ---------------------------------------------------------------------------

def test_upstream_supersede_writes_and_backfills_branch_label(tmp_path, monkeypatch):
    """上游自动取代 = 另一个分支根产出方（§2 #4，实测贡献 3/9）。

    两条路径都要覆盖：
    - **新建节点**（reject_node is None）→ `branch_label='上游旧版'` + title=被忽略卡标题；
    - **幂等分支**（reject_node 已存在，契约上线前的存量）→ 同样补写 label/title，
      且**不覆盖**既有 note（谱系是人的账本）；
    - 同 root 内第二条自动取代分支 → `上游旧版2`（`unique_branch_label` 唯一化，
      避免前端把两条分支压进同一条泳道）。
    """
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.models  # noqa: F401
    from app.database import Base
    from app.models.insight import Insight
    from app.models.lineage import LineageNode
    from app.models.project import Project
    from app.services import upstream_jobs
    from app.services.lineage import record_lineage

    async def run():
        db_path = Path(tmp_path) / "upstream-branch.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        def _set_version(version):
            async def _fake(url):
                return version
            monkeypatch.setattr(upstream_jobs, "_resolve_latest_version", _fake)

        async def _new_project(slug):
            async with sessions() as db:
                proj = Project(name=slug, slug=slug, is_locked=False, tags=["开源"],
                               upstream_url="https://github.com/o/r",
                               upstream_known_version=None)
                db.add(proj)
                await db.commit()
                return proj.id

        async def _cards(pid):
            async with sessions() as db:
                return list((await db.execute(
                    select(Insight).where(Insight.target_project_id == pid)
                )).scalars().all())

        async def _reject_nodes(insight_id):
            async with sessions() as db:
                return list((await db.execute(
                    select(LineageNode).where(
                        LineageNode.source_ref == insight_id,
                        LineageNode.node_type == "reject",
                    )
                )).scalars().all())

        try:
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            # ── 场景 ①：无存量节点 → 新建路径 ──
            pid_new = await _new_project("up-branch-new")
            _set_version("v1.0.0")
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid_new})
            _set_version("v1.1.0")
            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid_new})
            assert r["insight_id"], r
            old = next(x for x in await _cards(pid_new) if x.id != r["insight_id"])
            nodes = await _reject_nodes(old.id)
            assert len(nodes) == 1 and nodes[0].node_type == "reject", nodes
            assert nodes[0].branch_label == "上游旧版", nodes[0].branch_label
            assert nodes[0].title == old.title, (nodes[0].title, old.title)
            assert len(nodes[0].branch_label) <= 20 and len(nodes[0].title) <= 200
            assert old.state == "dismissed" and old.decision_note == nodes[0].note

            # 再出一版 → 上一张新版卡也被取代，得到同 root 内第二条自动取代分支
            _set_version("v1.2.0")
            r2 = await upstream_jobs.handle_upstream_check(None, {"project_id": pid_new})
            assert r2["insight_id"], r2
            mid = next(x for x in await _cards(pid_new)
                       if x.id not in (old.id, r2["insight_id"]))
            mid_nodes = await _reject_nodes(mid.id)
            assert len(mid_nodes) == 1, mid_nodes
            assert mid_nodes[0].branch_label == "上游旧版2", mid_nodes[0].branch_label
            print("① 新建路径 ok: 上游旧版 / 上游旧版2（同 root 唯一化）")

            # ── 场景 ②：已有存量节点（label/title 空、带人的理由）→ 幂等补写 ──
            pid_legacy = await _new_project("up-branch-legacy")
            _set_version("v2.0.0")
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid_legacy})
            card_a = (await _cards(pid_legacy))[0]
            async with sessions() as db:
                legacy = await record_lineage(
                    db, node_type="reject", source_ref=card_a.id,
                    project_id=pid_legacy, note="人的既有理由", actor="human",
                )
                await db.commit()
                legacy_id = legacy.id
            async with sessions() as db:
                n = await db.get(LineageNode, legacy_id)
                assert n.branch_label == "" and n.title == "", (n.branch_label, n.title)

            _set_version("v2.1.0")
            r3 = await upstream_jobs.handle_upstream_check(None, {"project_id": pid_legacy})
            assert r3["insight_id"], r3
            nodes3 = await _reject_nodes(card_a.id)
            assert len(nodes3) == 1, "幂等分支不得新增节点"
            assert nodes3[0].id == legacy_id, nodes3
            assert nodes3[0].branch_label == "上游旧版", nodes3[0].branch_label
            assert nodes3[0].title == card_a.title, (nodes3[0].title, card_a.title)
            assert nodes3[0].note == "人的既有理由", "既有理由不得被覆盖"
            print("② 幂等补写 ok: 存量节点 branch_label/title 被补齐，note 未被覆盖")
        finally:
            await engine.dispose()

    asyncio.run(run())
