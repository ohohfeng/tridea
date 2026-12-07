"""E1 验收测试 —— 谱系写端点的**参数形态**与**列宽**（卡 6978de3d + 71b4779c）。

两个缺陷（修前实测证据见本文件对应用例的"修前"注释）：

**缺陷 1｜静默无写入**（`PATCH /api/lineage/{id}`，同类形态在 `fork` 的可选字段上）：
- `PATCH ... -d '{"branch_label":"X"}'` → **HTTP 200 但库里什么都没变**（body 被完全忽略）；
- `PATCH ... -d '{"branch_lable":"TYPO"}'`（字段名拼错）→ 也是 200 静默无写入；
- `POST .../fork?note=..&actor=..` + body `{"title":"X"}` → **200，但 title 退化成自动派生值**
  （可选字段被静默丢弃 —— 比 PATCH 更隐蔽，因为端点确实"成功"了）。
两类坑一起堵：**JSON body 与 query 双通道（body 优先）+ 未知字段 422**。

**缺陷 2｜列宽绕过**：`PATCH` / `fork` 的 `branch_label` 无长度约束（SQLite 的 `VARCHAR(20)`
既不截断也不报错，实测 30 → 30），且不过唯一化（同 root 可造重名 → 前端按 label 分泳道时
坍缩成一条 = 契约文档点名的 L3 雷1）。`title`（VARCHAR(200)）同款。

测试策略：子进程隔离 harness + `TRIDEA_DB_PATH` 临时库（同 `test_lineage_branches.py`）；
**每条修复都配可证伪的负向用例**（断言的行为在修前必然为红）；既有用例不改。
实测输出：`TRIDEA_E1_VERBOSE=1 pytest -q -s tests/test_lineage_patch_param_and_label.py`。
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
VERBOSE = os.environ.get("TRIDEA_E1_VERBOSE") == "1"

sys.path.insert(0, str(BACKEND_ROOT))


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"  # noqa: F401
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "e1-patch.db")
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


COMMON = '''
from app.database import async_session
from app.services.lineage import record_lineage

BRANCH_LABEL_MAX = 20
TITLE_MAX = 200


async def mk(node_type, note, *, actor="human", parent_id=None, title=""):
    async with async_session() as db:
        n = await record_lineage(db, node_type=node_type, note=note, actor=actor,
                                 parent_id=parent_id, title=title)
        await db.commit()
        return n.id


async def seed():
    """root(主线) → rej(分支根)；另加两支同 root 的后续节点。"""
    root = await mk("complete", "立项", title="立项")
    rej = await mk("reject", "否A", parent_id=root, title="被否A")
    return root, rej


async def nodes():
    return (await c.get("/api/lineage/tree")).json()["nodes"]


async def node(nid):
    return [n for n in await nodes() if n["id"] == nid][0]


def field(n, key):
    return n[key]
'''


# ---------------------------------------------------------------------------
# 缺陷 1：PATCH 的 body 通道（修前：200 但零写入）
# ---------------------------------------------------------------------------

def test_patch_json_body_actually_writes():
    """修前实测：`PATCH ... -d '{"branch_label":"JSONBODY","title":"JSON标题"}'` →
    **HTTP 200，响应里 branch_label 仍是 ''，回读也是 ''**（body 被完全忽略）。
    修后：body 真写入，响应回的就是落库值。"""
    proc = run_http_script(
        wrap(
            """
            root, rej = await seed()
            before = await node(rej)
            assert before["branch_label"] == "" and before["title"] == "被否A", before

            r = await c.patch(f"/api/lineage/{rej}", json={"branch_label": "JSONBODY", "title": "JSON标题"})
            assert r.status_code == 200, r.text
            assert r.json()["branch_label"] == "JSONBODY", r.json()
            assert r.json()["title"] == "JSON标题", r.json()
            after = await node(rej)
            assert after["branch_label"] == "JSONBODY" and after["title"] == "JSON标题", after
            print("① PATCH JSON body 真写入：", {"branch_label": after["branch_label"], "title": after["title"]})

            # status 也走 body（白名单内）
            r = await c.patch(f"/api/lineage/{rej}", json={"status": "parked"})
            assert r.status_code == 200 and r.json()["status"] == "parked", r.json()
            assert (await node(rej))["status"] == "parked"
            print("① status 走 body ok")
            """
        )
    )
    expect_ok(proc)


def test_patch_unknown_body_field_422_and_no_write():
    """**负向（可证伪）**：修前 `{"branch_lable":"TYPO"}`（拼错）→ 200 静默无写入；
    修后必须 **422**（extra=forbid），且**不得留下任何写入**（状态/标签/title 全不变）。"""
    proc = run_http_script(
        wrap(
            """
            root, rej = await seed()
            r = await c.patch(f"/api/lineage/{rej}", json={"branch_lable": "TYPO"})
            assert r.status_code == 422, (r.status_code, r.text)
            after = await node(rej)
            assert (after["branch_label"], after["title"], after["status"]) == ("", "被否A", "rejected"), after
            print("② 拼错字段 -> 422 且零写入：", r.status_code)

            # 合法字段 + 一个非法字段混在一起 → 整体 422（不允许"部分生效"）
            r = await c.patch(f"/api/lineage/{rej}", json={"branch_label": "OK", "nope": 1})
            assert r.status_code == 422, (r.status_code, r.text)
            assert (await node(rej))["branch_label"] == "", "部分生效必须不发生"
            print("② 混入未知字段 -> 整体 422，合法字段也不落库")
            """
        )
    )
    expect_ok(proc)


def test_patch_body_wins_over_query_and_query_still_works():
    """双通道优先级：同名字段 **body 优先**；只给 query（前端 `api.patch(url, null, {params})`
    与既有测试的形态）行为不变 —— 修前唯一可用的通道不许被改红。"""
    proc = run_http_script(
        wrap(
            """
            root, rej = await seed()
            r = await c.patch(f"/api/lineage/{rej}",
                              params={"branch_label": "FROM_QUERY", "title": "query标题"},
                              json={"title": "BODY标题"})
            assert r.status_code == 200, r.text
            assert r.json()["branch_label"] == "FROM_QUERY", r.json()   # body 没给 → 用 query
            assert r.json()["title"] == "BODY标题", r.json()            # body 给了 → body 赢
            print("③ body 优先 / query 回退：", {"branch_label": r.json()["branch_label"], "title": r.json()["title"]})

            r = await c.patch(f"/api/lineage/{rej}", params={"branch_label": "QUERY_ONLY"})
            assert r.status_code == 200 and r.json()["branch_label"] == "QUERY_ONLY", r.json()
            assert (await node(rej))["branch_label"] == "QUERY_ONLY"
            print("③ 纯 query 通道仍生效")
            """
        )
    )
    expect_ok(proc)


def test_patch_no_params_is_noop_200():
    """无任何参数 → 200 且零变化（保持既有宽松语义；如实锁定，避免以后被误当缺陷）。"""
    proc = run_http_script(
        wrap(
            """
            root, rej = await seed()
            r = await c.patch(f"/api/lineage/{rej}")
            assert r.status_code == 200, r.text
            after = await node(rej)
            assert (after["branch_label"], after["title"], after["status"]) == ("", "被否A", "rejected"), after
            print("④ 空 PATCH -> 200 幂等无变化")
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 缺陷 2：列宽 + 重名（PATCH）
# ---------------------------------------------------------------------------

def test_patch_branch_label_truncated_to_20():
    """**负向（可证伪）**：修前 30 字符 → 落库 30（SQLite 不拦）。
    修后截到 `BRANCH_LABEL_MAX`=20；边界：19 原样、20 原样、21 → 20。"""
    proc = run_http_script(
        wrap(
            """
            root, rej = await seed()
            for n_chars, expect in ((19, 19), (20, 20), (21, 20), (30, 20), (64, 20)):
                raw = "L" * n_chars
                r = await c.patch(f"/api/lineage/{rej}", json={"branch_label": raw})
                assert r.status_code == 200, r.text
                stored = (await node(rej))["branch_label"]
                assert len(stored) == expect, (n_chars, len(stored), stored)
                assert stored == raw[:expect], (n_chars, stored)
                assert r.json()["branch_label"] == stored, "响应必须回真值"
                print(f"   输入 {n_chars} 字符 -> 落库 {len(stored)} 字符", end="")
            print()
            print("⑤ branch_label 截断（19/20 原样，21/30/64 → 20）ok")
            """
        )
    )
    expect_ok(proc)


def test_patch_title_truncated_to_200():
    """同款列宽坑（`title` VARCHAR(200)）：修前 300 → 落库 300，修后 → 200。"""
    proc = run_http_script(
        wrap(
            """
            root, rej = await seed()
            r = await c.patch(f"/api/lineage/{rej}", json={"title": "T" * 300})
            assert r.status_code == 200, r.text
            stored = (await node(rej))["title"]
            assert len(stored) == 200, len(stored)
            r = await c.patch(f"/api/lineage/{rej}", json={"title": "T" * 200})
            assert len((await node(rej))["title"]) == 200, "恰好 200 不许被改"
            print("⑥ title 截断（300 -> 200；恰好 200 原样）ok")
            """
        )
    )
    expect_ok(proc)


def test_patch_same_root_duplicate_label_gets_suffix():
    """**负向（可证伪）**：修前同 root 两支可各自拿到同名 20 字符 label（实测重名 → 泳道坍缩）；
    修后第二支必须唯一化，且**唯一化后仍 ≤20**（这是 E1 的新边界：`unique_branch_label`
    本身会产出 21 字符）。"""
    proc = run_http_script(
        wrap(
            """
            root, rej = await seed()
            other = await mk("reject", "否B", parent_id=root, title="被否B")
            label20 = "A" * 20
            r1 = await c.patch(f"/api/lineage/{rej}", json={"branch_label": label20})
            r2 = await c.patch(f"/api/lineage/{other}", json={"branch_label": label20})
            l1 = (await node(rej))["branch_label"]
            l2 = (await node(other))["branch_label"]
            assert l1 == label20, l1
            assert l2 != l1, (l1, l2)
            assert len(l2) <= BRANCH_LABEL_MAX, (len(l2), l2)
            assert l2.endswith("2"), l2     # 保留可辨识的序号，而不是把末位悄悄吃掉
            print("⑦ 同 root 重名 -> 唯一化且 ≤20：", {"第一支": l1, "第二支": l2})

            # 第三支：继续唯一化，且仍 ≤20（不许因序号累积而超限）
            third = await mk("reject", "否C", parent_id=root, title="被否C")
            await c.patch(f"/api/lineage/{third}", json={"branch_label": label20})
            l3 = (await node(third))["branch_label"]
            assert len({l1, l2, l3}) == 3 and all(len(x) <= BRANCH_LABEL_MAX for x in (l1, l2, l3)), (l1, l2, l3)
            print("⑦ 第三支：", l3)
            """
        )
    )
    expect_ok(proc)


def test_patch_same_label_replay_is_idempotent():
    """**反向哨兵**：唯一化最容易误伤自身 —— 把同一个值重复 PATCH 两次，
    第二次必须仍是原值（不能因为"自己占了名字"而变成 `A2`）。"""
    proc = run_http_script(
        wrap(
            """
            root, rej = await seed()
            await c.patch(f"/api/lineage/{rej}", json={"branch_label": "A"})
            await c.patch(f"/api/lineage/{rej}", json={"branch_label": "A"})
            again = await c.patch(f"/api/lineage/{rej}", params={"branch_label": "A"})
            assert again.json()["branch_label"] == "A", again.json()
            assert (await node(rej))["branch_label"] == "A"
            print("⑧ 同值重放幂等（未被自己的旧值顶成 A2）ok")

            # 显式清空：空串是"清空"而不是"重名候选"
            r = await c.patch(f"/api/lineage/{rej}", json={"branch_label": ""})
            assert r.status_code == 200 and r.json()["branch_label"] == "", r.json()
            print("⑧ 空串 = 清空 label ok")
            """
        )
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 缺陷 1/2 在 fork / revive 上的同款形态
# ---------------------------------------------------------------------------

def test_fork_accepts_json_body_for_all_fields():
    """**负向（可证伪）**：修前 `?note=&actor=` + body `{"title":"BODY标题","branch_label":"BODYLABEL"}`
    → 200 但 title 退化成 `候选：…`、label 退化成 `新`（body 被静默丢弃）。
    修后 body 全字段真写入。"""
    proc = run_http_script(
        wrap(
            """
            root, rej = await seed()
            r = await c.post(f"/api/lineage/{root}/fork",
                             json={"note": "试试另一条路", "actor": "agent:e1",
                                   "title": "BODY标题", "branch_label": "BODYLABEL"})
            assert r.status_code == 200, r.text
            j = r.json()
            assert j["title"] == "BODY标题", j
            assert j["branch_label"] == "BODYLABEL", j
            assert j["note"] == "试试另一条路" and j["actor"] == "agent:e1", j
            print("⑨ fork JSON body 全字段落库：", {"title": j["title"], "branch_label": j["branch_label"]})

            # 纯 query 通道（前端形态）保持
            r2 = await c.post(f"/api/lineage/{root}/fork",
                              params={"note": "query 通道", "actor": "human"})
            assert r2.status_code == 200 and r2.json()["branch_label"] == "新", r2.json()
            print("⑨ fork 纯 query 通道保持 ok")
            """
        )
    )
    expect_ok(proc)


def test_fork_label_truncation_and_limit_after_unique():
    """fork 路径同样不许绕过列宽（修前 30 字符原样存 30）；且父 label 已是 20 字符时，
    revive 的唯一化结果必须仍 ≤20（旧实现会产出 21 字符）。"""
    proc = run_http_script(
        wrap(
            """
            root, rej = await seed()
            r = await c.post(f"/api/lineage/{root}/fork",
                             json={"note": "长 label 分支", "actor": "human", "branch_label": "F" * 30})
            lf = r.json()["branch_label"]
            assert len(lf) == BRANCH_LABEL_MAX, (len(lf), lf)
            print("⑩ fork 30 字符 -> ", len(lf))

            r = await c.post(f"/api/lineage/{root}/fork",
                             json={"note": "长 title", "actor": "human", "title": "T" * 300})
            assert len(r.json()["title"]) == TITLE_MAX, len(r.json()["title"])
            print("⑩ fork 300 字符 title -> ", len(r.json()["title"]))

            # 父 label 顶到 20 字符 → revive 的 base 也会顶格，唯一化后必须仍 ≤20
            await c.patch(f"/api/lineage/{rej}", json={"branch_label": "P" * 20})
            for i in range(3):
                rv = await c.post(f"/api/lineage/{rej}/revive",
                                  json={"note": f"复活{i}", "actor": "human"})
                assert rv.status_code == 200, rv.text
                lb = rv.json()["branch_label"]
                assert len(lb) <= BRANCH_LABEL_MAX, (i, len(lb), lb)
            labels = [n["branch_label"] for n in await nodes()
                      if n["node_type"] == "promote" and n["branch_label"]]
            assert len(labels) == len(set(labels)), labels
            print("⑩ revive×3 顶格 label 唯一且 ≤20：", labels)
            """
        )
    )
    expect_ok(proc)


def test_revive_and_merge_accept_json_body():
    """`revive` / `merge` 的 `note` / `actor` 走 JSON body 也能用（修前 422）。"""
    proc = run_http_script(
        wrap(
            """
            root, rej = await seed()

            rv = await c.post(f"/api/lineage/{rej}/revive", json={"note": "条件已满足", "actor": "human"})
            assert rv.status_code == 200, rv.text
            assert rv.json()["node_type"] == "promote" and rv.json()["note"] == "条件已满足", rv.json()
            print("⑪ revive: JSON body ok")

            other = await mk("reject", "否B", parent_id=root, title="被否B")
            mg = await c.post(f"/api/lineage/{other}/merge", json={"note": "并回主线", "actor": "human"})
            assert mg.status_code == 200, mg.text
            assert mg.json()["node_type"] == "adopt" and mg.json()["merged_from"] == [other], mg.json()
            assert (await node(other))["status"] == "merged", (await node(other))
            print("⑪ merge: JSON body ok")

            # 双通道混用：note 在 query、actor 在 body
            third = await mk("reject", "否C", parent_id=root, title="被否C")
            mix = await c.post(f"/api/lineage/{third}/revive",
                               params={"note": "query 的 note"}, json={"actor": "agent:mix"})
            assert mix.status_code == 200, mix.text
            assert mix.json()["actor"] == "agent:mix" and mix.json()["note"] == "query 的 note", mix.json()
            print("⑪ 混合通道（note=query / actor=body）ok")
            """
        )
    )
    expect_ok(proc)


def test_action_endpoints_negative_paths_zero_write():
    """**负向**：三个动作端点的 ①缺 note ②缺 actor ③未知 body 字段 → 全部 **422 且零写入**。
    修前：①② 是 FastAPI 的 422（同码，不许改红），③ 是 200 静默 —— ③ 是本用例的可证伪点。"""
    proc = run_http_script(
        wrap(
            """
            root, rej = await seed()
            before = len(await nodes())
            cases = []
            for action in ("revive", "fork", "merge"):
                cases.append((action, "缺 note（body 给 actor）",
                              await c.post(f"/api/lineage/{rej}/{action}", json={"actor": "human"})))
                cases.append((action, "缺 actor（body 给 note）",
                              await c.post(f"/api/lineage/{rej}/{action}", json={"note": "x"})))
                cases.append((action, "query 与 body 都没给 note/actor",
                              await c.post(f"/api/lineage/{rej}/{action}")))
                cases.append((action, "未知 body 字段",
                              await c.post(f"/api/lineage/{rej}/{action}",
                                           params={"note": "x", "actor": "human"},
                                           json={"whoops": 1})))
            for action, desc, resp in cases:
                assert resp.status_code == 422, (action, desc, resp.status_code, resp.text)
            after = len(await nodes())
            assert after == before, (before, after, "422 路径不许留下任何节点")
            print("⑫ 12 条 422 负向路径零写入（", len(cases), "cases / nodes", before, "->", after, "）")

            # 非法 status 走 body 也是 422（白名单对 body 通道同样生效）
            r = await c.patch(f"/api/lineage/{rej}", json={"status": "nonsense"})
            assert r.status_code == 422, (r.status_code, r.text)
            print("⑫ 非法 status（body）-> 422")

            # revive / merge **不接受** title / branch_label（派生字段）：传了必须 422，
            # 而不是"收了但不用" —— 后者正是本卡要消灭的"看着 200 其实没生效"
            for action in ("revive", "merge"):
                r = await c.post(f"/api/lineage/{rej}/{action}",
                                 json={"note": "x", "actor": "human", "branch_label": "不该被接受"})
                assert r.status_code == 422, (action, r.status_code, r.text)
            assert len(await nodes()) == before, "被拒的派生字段不许留下任何写入"
            print("⑫ revive/merge 传派生字段（title/branch_label）-> 422 且零写入")
            """
        )
    )
    expect_ok(proc)


def test_policy_declared_limits_match_enforced_limits():
    """**文档 vs 实现**逐条对照（E1 补，task-14）：policy 里声明的谱系写入口径必须与
    端点**实际行为**一致 —— 不是"看起来对"，而是拿声明的上限去跑真实写入再看落库长度。

    覆盖三点：① 双通道（body 优先 / query 回退）；② 超长**静默截断到声明上限**（不 422）；
    ③ 同 root 唯一化且结果 ≤ 声明上限。任何一条"文档说 A、代码做 B"都会让本用例红。
    """
    proc = run_http_script(
        wrap(
            """
            wc = (await c.get("/api/agent/policy")).json()["states"]["lineage"]["write_contract"]
            lim_label = wc["limits"]["branch_label"]
            lim_title = wc["limits"]["title"]
            print("policy 声明：branch_label <=", lim_label, "| title <=", lim_title,
                  "| 参数形态 =", wc["param_forms"]["accepted"], "优先", wc["param_forms"]["precedence"])

            root, rej = await seed()

            # ② 超长：声明 behavior=truncate / status_code=200 → 实测必须 200 且落库 == 声明上限
            assert wc["on_over_limit"]["behavior"] == "truncate", wc["on_over_limit"]
            r = await c.patch(f"/api/lineage/{rej}", json={"branch_label": "Z" * (lim_label + 12),
                                                           "title": "Y" * (lim_title + 50)})
            assert r.status_code == wc["on_over_limit"]["status_code"] == 200, r.status_code
            n = await node(rej)
            assert len(n["branch_label"]) == lim_label, (len(n["branch_label"]), lim_label)
            assert len(n["title"]) == lim_title, (len(n["title"]), lim_title)
            print("② 超长实测：落库 label", len(n["branch_label"]), "/ title", len(n["title"]),
                  "== 声明上限，HTTP", r.status_code, "（不 422）")

            # ③ 唯一化：声明 scope=root_id + result_within_limit → 实测同 root 第二支必须唯一且 ≤上限
            other = await mk("reject", "否B", parent_id=root, title="被否B")
            full = "Q" * lim_label
            await c.patch(f"/api/lineage/{rej}", json={"branch_label": full})
            await c.patch(f"/api/lineage/{other}", json={"branch_label": full})
            l1 = (await node(rej))["branch_label"]
            l2 = (await node(other))["branch_label"]
            assert l1 != l2, (l1, l2)
            assert len(l2) <= lim_label, (len(l2), lim_label)
            assert wc["uniqueness"]["result_within_limit"] is True, wc["uniqueness"]
            print("③ 唯一化实测：同 root 两支 =", l1, "/", l2, f"（≤{lim_label}，不重名）")

            # ① 参数形态：声明 accepted=[json_body, query] + precedence=json_body
            assert set(wc["param_forms"]["accepted"]) == {"json_body", "query"}, wc["param_forms"]
            r = await c.patch(f"/api/lineage/{rej}", params={"title": "query值"}, json={"title": "body值"})
            assert r.json()["title"] == "body值", r.json()
            print("① 参数形态实测：body 优先（title =", r.json()["title"], "）")

            # 未知字段声明 422 → 实测 422
            assert wc["param_forms"]["unknown_body_field"] == "422", wc["param_forms"]
            r = await c.patch(f"/api/lineage/{rej}", json={"typo_field": 1})
            assert r.status_code == 422, r.status_code
            print("① 未知字段实测：422")

            # 派生字段拒绝：声明里列的两个端点必须真的 422
            for ep, path in (("revive", f"/api/lineage/{rej}/revive"),
                             ("merge", f"/api/lineage/{rej}/merge")):
                r = await c.post(path, json={"note": "x", "actor": "human", "branch_label": "不该收"})
                assert r.status_code == 422, (ep, r.status_code)
            print("① 派生字段（revive/merge 传 branch_label）实测：422")
            """
        )
    )
    expect_ok(proc)


def test_openapi_documents_body_contract():
    """契约面：`/openapi.json` 必须把 body 形态写成机读契约（`additionalProperties: false`）。

    修前这些端点在 OpenAPI 里**只有 query 参数、没有 requestBody** —— 接入方照着文档
    发 body 就会踩静默无写入。修后 OpenAPI 自动带上 body 模型，等于把"参数形态"这件事
    交给生成器而非散文说明（卡 6978de3d 的第 ③ 条要求）。
    """
    proc = run_http_script(
        wrap(
            """
            spec = (await c.get("/openapi.json")).json()
            paths = spec["paths"]

            def body_schema(op):
                # body 形参是 `X | None`（可空），OpenAPI 会包一层 anyOf[ref, null]
                sch = op["requestBody"]["content"]["application/json"]["schema"]
                refs = [sch["$ref"]] if "$ref" in sch else []
                refs += [sub["$ref"] for sub in sch.get("anyOf", []) if "$ref" in sub]
                assert refs, sch
                name = refs[0].rsplit("/", 1)[-1]
                return name, spec["components"]["schemas"][name]

            patch = paths["/api/lineage/{node_id}"]["patch"]
            name, schema = body_schema(patch)
            assert name == "LineageNodePatchBody", name
            assert schema.get("additionalProperties") is False, schema
            assert set(schema["properties"]) == {"status", "branch_label", "title"}, schema

            fork = paths["/api/lineage/{node_id}/fork"]["post"]
            name, schema = body_schema(fork)
            assert name == "LineageForkBody", name
            assert set(schema["properties"]) == {"note", "actor", "title", "branch_label"}, schema

            for action in ("revive", "merge"):
                op = paths[f"/api/lineage/{{node_id}}/{action}"]["post"]
                name, schema = body_schema(op)
                assert name == "LineageActionBody", (action, name)
                assert set(schema["properties"]) == {"note", "actor"}, (action, schema)
            print("⑮ OpenAPI 已描述 body 契约（Patch/Fork/Action 三个模型，additionalProperties=false）")
            """
        )
    )
    expect_ok(proc)


def test_axios_null_body_shape_still_works():
    """前端形态回归：`frontend/src/services/api.ts` 走 `api.patch(url, null, {params})` /
    `api.post(url, null, {params})` —— **null body + `Content-Type: application/json`**。
    引入 `Body(...)` 后必须仍然 200（空 body 视为未提供），否则等于把唯一的仓内调用方打红。"""
    proc = run_http_script(
        wrap(
            """
            root, rej = await seed()
            H = {"Content-Type": "application/json"}
            r = await c.patch(f"/api/lineage/{rej}", content=b"", headers=H,
                              params={"branch_label": "AXIOS"})
            assert r.status_code == 200 and r.json()["branch_label"] == "AXIOS", (r.status_code, r.text)
            r = await c.post(f"/api/lineage/{root}/fork", content=b"", headers=H,
                             params={"note": "axios fork", "actor": "human"})
            assert r.status_code == 200, r.text
            r = await c.post(f"/api/lineage/{rej}/revive", content=b"", headers=H,
                             params={"note": "axios revive", "actor": "human"})
            assert r.status_code == 200, r.text
            r = await c.post(f"/api/lineage/{rej}/merge", content=b"", headers=H,
                             params={"note": "axios merge", "actor": "human"})
            assert r.status_code == 200, r.text
            print("⑭ 前端 null-body + json header 形态：PATCH/fork/revive/merge 全 200")
            """
        )
    )
    expect_ok(proc)


def test_patch_404_paths():
    """未知节点 → 404（body 与 query 两条通道都试；顺序必须是"先 422 校验 status、
    再 404"，与修前一致 —— 既有用例 test_lineage_revive_merge_fork 依赖同款 404）。"""
    proc = run_http_script(
        wrap(
            """
            r = await c.patch("/api/lineage/no-such-node", json={"branch_label": "X"})
            assert r.status_code == 404, (r.status_code, r.text)
            r = await c.patch("/api/lineage/no-such-node", params={"title": "X"})
            assert r.status_code == 404, (r.status_code, r.text)
            print("⑬ PATCH 未知节点 -> 404（body / query 两通道）")
            """
        )
    )
    expect_ok(proc)
