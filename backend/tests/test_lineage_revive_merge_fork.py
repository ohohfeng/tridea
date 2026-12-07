"""cf3755bc：谱系 revive / merge / fork 端点级测试（此前零覆盖）。

Preflight 定稿：docs/taskboard/cf3755bc-preflight.md §4 验收标准 2。

测试策略（同 test_p2_lineage.py / test_t51_task_steps.py 范式）：
- 子进程隔离 harness，TRIDEA_DB_PATH 指向临时库，不碰真实库；
- 播种走服务层 record_lineage（同事务写 activity_log 的真实路径），
  非主线分支用 node_type='reject'（唯一显式 is_mainline=False 的类型）
  或 HTTP fork 端点产出（is_mainline 强制 False）；
- 断言覆盖：字段落库、branch_label 树内唯一化（L3 雷1 泳道坍缩回归）、
  merge 最深主线锚点、merged_from 反推数据基础（分支自标记 + adopt 跨线来源）、
  422/404 错误路径、activity_log 写库副作用。

不改后端语义（「无 status 前置」是 agent 契约，preflight §4 风险 2）。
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "lineage-rmf.db")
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
    assert_ok(proc)


# 播种 + 查树 helper：注入到每个脚本公共头部
COMMON = """
from app.database import async_session
from app.services.lineage import record_lineage

async def seed_tree():
    # root(d0 主线) → m1(d1 主线) + rej(d1 rejected 分支，branch_label=None)
    async with async_session() as db:
        root = await record_lineage(db, node_type="complete", note="立项决策",
                                    actor="human", title="立项")
        m1 = await record_lineage(db, node_type="complete", note="主线推进",
                                  actor="human", parent_id=root.id, title="主线第二步")
        rej = await record_lineage(db, node_type="reject", note="方案A被否",
                                   actor="human", parent_id=root.id, title="被否方案A")
        await db.commit()
        return root.id, m1.id, rej.id

def by_id(tree):
    return {n["id"]: n for n in tree["nodes"]}

async def tree_of(root_id):
    return (await c.get("/api/lineage/tree", params={"root_id": root_id})).json()
"""


def wrap(script_body: str) -> str:
    return COMMON + textwrap.dedent(script_body).strip()


# ---------------------------------------------------------------------------
# revive
# ---------------------------------------------------------------------------

def test_revive_creates_branch_node():
    """revive：新节点 promote/active/非主线/父=被复活节点/label=R，activity 联动落库。"""
    proc = run_http_script(
        wrap(
            """
            root_id, m1_id, rej_id = await seed_tree()

            r = await c.post(f"/api/lineage/{rej_id}/revive",
                             params={"note": "前置条件已满足，重启方案A", "actor": "agent:hermes"})
            assert r.status_code == 200, r.text
            n = r.json()

            # 字段断言（preflight 验收标准 2）
            assert n["node_type"] == "promote", n
            assert n["status"] == "active", n
            assert n["is_mainline"] is False, n
            assert n["parent_id"] == rej_id, n
            assert n["root_id"] == root_id, n
            assert n["depth"] == 2, n  # rej depth=1 → +1
            assert n["branch_label"] == "R", n  # 父 label=None → 兜底 base 'R'
            assert n["title"].startswith("复活自"), n
            assert n["note"] == "前置条件已满足，重启方案A", n
            assert n["actor"] == "agent:hermes", n

            # 写库副作用：tree 端点可见新节点
            tree = await tree_of(root_id)
            assert n["id"] in by_id(tree), tree

            # activity_log 联动（record_lineage 同事务写入）
            log = (await c.get("/api/activity", params={"action": "lineage_promote", "size": 50})).json()
            assert log["total"] == 1, log
            assert log["items"][0]["note"] == "前置条件已满足，重启方案A", log
            assert log["items"][0]["detail"]["node_type"] == "promote", log
            assert log["items"][0]["actor"] == "agent:hermes", log
            """
        )
    )
    expect_ok(proc)


def test_revive_twice_branch_label_unique():
    """同 root 两次 revive：branch_label 唯一化 R / R2（L3 雷1 泳道坍缩回归）。"""
    proc = run_http_script(
        wrap(
            """
            root_id, m1_id, rej_id = await seed_tree()

            r1 = await c.post(f"/api/lineage/{rej_id}/revive",
                              params={"note": "第一次复活", "actor": "human"})
            assert r1.status_code == 200, r1.text
            r2 = await c.post(f"/api/lineage/{rej_id}/revive",
                              params={"note": "第二次复活", "actor": "human"})
            assert r2.status_code == 200, r2.text
            n1, n2 = r1.json(), r2.json()

            assert n1["id"] != n2["id"]
            assert n1["branch_label"] == "R", n1
            assert n2["branch_label"] == "R2", n2  # 同 root 已占用 → 追加序号

            # 树内非主线节点 label 两两不同（防泳道坍缩的不变量；播种的 rej 本身
            # label=None 不产泳道，只校验 revive/fork 产出的非空 label）
            tree = await tree_of(root_id)
            labels = [x["branch_label"] for x in tree["nodes"] if not x["is_mainline"] and x["branch_label"]]
            assert len(labels) == len(set(labels)), labels

            # 两次 revive 各写一条 activity
            log = (await c.get("/api/activity", params={"action": "lineage_promote", "size": 50})).json()
            assert log["total"] == 2, log
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# merge
# ---------------------------------------------------------------------------

def test_merge_branch_into_mainline():
    """正常合并：分支置 merged+自标记，新 adopt 节点挂最深主线锚点、merged_from 反推来源。"""
    proc = run_http_script(
        wrap(
            """
            root_id, m1_id, rej_id = await seed_tree()

            # 用 HTTP fork 造一个非主线活跃候选（fork 强制 is_mainline=False）
            fr = await c.post(f"/api/lineage/{root_id}/fork",
                              params={"note": "激进方案候选", "actor": "human"})
            assert fr.status_code == 200, fr.text
            b1 = fr.json()

            r = await c.post(f"/api/lineage/{b1['id']}/merge",
                             params={"note": "方案收敛，结论回归主线", "actor": "agent:hermes"})
            assert r.status_code == 200, r.text
            new = r.json()

            # 新 adopt 节点：挂最深主线锚点 m1（root d0 vs m1 d1 → 取 d1）
            assert new["node_type"] == "adopt", new
            assert new["parent_id"] == m1_id, new
            assert new["is_mainline"] is True, new
            assert new["root_id"] == root_id, new
            assert new["depth"] == 2, new
            assert new["merged_from"] == [b1["id"]], new  # 跨线来源（前端反推绿虚线的数据基础）
            assert new["title"].startswith("合并自分支"), new

            # 被合并分支：status='merged' + merged_from=[自身]（自标记）
            tree = await tree_of(root_id)
            nodes = by_id(tree)
            assert nodes[b1["id"]]["status"] == "merged", nodes[b1["id"]]
            assert nodes[b1["id"]]["merged_from"] == [b1["id"]], nodes[b1["id"]]
            assert nodes[b1["id"]]["is_mainline"] is False

            # 写库副作用：activity_log 联动
            log = (await c.get("/api/activity", params={"action": "lineage_adopt", "size": 50})).json()
            assert log["total"] == 1, log
            assert log["items"][0]["note"] == "方案收敛，结论回归主线", log
            assert log["items"][0]["detail"]["node_type"] == "adopt", log
            """
        )
    )
    expect_ok(proc)


def test_merge_mainline_422():
    """主线节点 merge → 422（mainline node cannot merge into itself）。"""
    proc = run_http_script(
        wrap(
            """
            root_id, m1_id, rej_id = await seed_tree()

            for mid in (root_id, m1_id):
                r = await c.post(f"/api/lineage/{mid}/merge",
                                 params={"note": "试图合并主线", "actor": "human"})
                assert r.status_code == 422, (mid, r.text)
                assert "mainline node cannot merge into itself" in r.text, r.text

            # 主线未被改动（无写库副作用）
            tree = await tree_of(root_id)
            nodes = by_id(tree)
            assert nodes[root_id]["status"] == "active", nodes[root_id]
            assert nodes[m1_id]["status"] == "active", nodes[m1_id]
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# fork
# ---------------------------------------------------------------------------

def test_fork_creates_candidate():
    """fork：候选节点 fork/suggested/非主线/label 唯一化；自定义 title/branch_label 生效。"""
    proc = run_http_script(
        wrap(
            """
            root_id, m1_id, rej_id = await seed_tree()

            r = await c.post(f"/api/lineage/{root_id}/fork",
                             params={"note": "另一种走法", "actor": "human"})
            assert r.status_code == 200, r.text
            n = r.json()
            assert n["node_type"] == "fork", n
            assert n["status"] == "suggested", n
            assert n["is_mainline"] is False, n
            assert n["parent_id"] == root_id, n
            assert n["root_id"] == root_id, n
            assert n["depth"] == 1, n
            assert n["branch_label"] == "新", n  # 父 label=None → 兜底 '新'
            assert n["title"].startswith("候选："), n

            # 自定义 title / branch_label
            r2 = await c.post(f"/api/lineage/{root_id}/fork",
                              params={"note": "自定义标签", "actor": "human",
                                      "title": "自定义标题", "branch_label": "X"})
            assert r2.status_code == 200, r2.text
            assert r2.json()["branch_label"] == "X", r2.json()
            assert r2.json()["title"] == "自定义标题", r2.json()

            # 同父同 label 再 fork → 唯一化 X2
            r3 = await c.post(f"/api/lineage/{root_id}/fork",
                              params={"note": "再次自定义标签", "actor": "human",
                                      "branch_label": "X"})
            assert r3.status_code == 200, r3.text
            assert r3.json()["branch_label"] == "X2", r3.json()

            # 即便父是主线，fork 产物也非主线；activity 联动
            log = (await c.get("/api/activity", params={"action": "lineage_fork", "size": 50})).json()
            assert log["total"] == 3, log
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 错误路径：404 / 422
# ---------------------------------------------------------------------------

def test_unknown_node_404():
    """revive / merge / fork 对未知 node_id → 404。"""
    proc = run_http_script(
        wrap(
            """
            for action in ("revive", "merge", "fork"):
                r = await c.post(f"/api/lineage/no-such-node/{action}",
                                 params={"note": "x", "actor": "human"})
                assert r.status_code == 404, (action, r.status_code, r.text)
            """
        )
    )
    expect_ok(proc)


def test_empty_note_422():
    """空 note（record_lineage 决策理由必填铁律）→ 422，且不落库。"""
    proc = run_http_script(
        wrap(
            """
            root_id, m1_id, rej_id = await seed_tree()

            for action, nid in (("revive", rej_id), ("merge", rej_id), ("fork", root_id)):
                for bad in ("", "   "):
                    r = await c.post(f"/api/lineage/{nid}/{action}",
                                     params={"note": bad, "actor": "human"})
                    assert r.status_code == 422, (action, repr(bad), r.text)

            # 无任何写库副作用：树仍只有播种的 3 个节点
            tree = await tree_of(root_id)
            assert len(tree["nodes"]) == 3, tree
            log = (await c.get("/api/activity", params={"size": 50})).json()
            lineage_actions = [i for i in log["items"] if str(i.get("action", "")).startswith("lineage_")]
            assert len(lineage_actions) == 3, lineage_actions  # 仅播种的 3 条（complete/complete/reject）
            """
        )
    )
    expect_ok(proc)
