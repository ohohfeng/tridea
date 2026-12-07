"""T-49：决策理由闭环 —— 忽略/采纳记录「人的理由」。

多入口矩阵（UI 经 Playwright 另测；本文件覆盖 HTTP API + CLI + 落库断言）：
1. dismiss + 填理由 → reject 谱系节点（actor=human、note 含理由、status=rejected、source_ref/快照）
2. dismiss + 空白 → 兜底文案、decision_note 为空、不得 422
3. snoozed → 不写谱系节点、纸条不结算
4. adopt + 填理由 → task.detail 含【采纳引导】、project/evidence/risk 继承、adopt 节点 actor=human
5. adopt + 空白 → detail 不出现空引导、lineage note 回退 rationale/title
6. 幂等重复采纳 → 同一 task、仅 1 个 adopt 节点、引导仅追加一次；空白→带理由补写
7. CLI --by agent:x 落库 actor 正确；--by robot 退出码 2；--note 透传
8. --by 白名单：robot→422、agent:x→通过（HTTP 路径，pydantic 校验）

T-49b 返修新增（9-14）：
9.  M5 dismiss 幂等：重复忽略不写第二个 reject 节点（可补写理由）
10. M6 终态互斥：adopt↔dismiss 互改 → 409；snoozed→dismissed → 200
11. M3 `GET /api/lineage` 的 items 含 status（reject 节点 = rejected）
12. M4 reject 节点 is_mainline=False（不会被画成主线延续）
13. M8 超长理由：谱系 note 与快照同值同长（1000）
14. M7b CLI 经真实实例：actor 真落谱系（非只验请求体）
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
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "t49.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
        )


def expect_ok(proc: subprocess.CompletedProcess[str]):
    assert_ok(proc)


# ---------------------------------------------------------------------------
# 1. HTTP · 忽略 + 填理由
# ---------------------------------------------------------------------------
def test_http_dismiss_with_note_writes_reject_node_and_snapshot():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "Repo D"})).json()
        pid = proj["id"]
        note_id = (await c.post("/api/notes", json={"content": "依据纸条", "tags": []})).json()["id"]
        ins = (await c.post("/api/insights", json={
            "title": "sub2api 暂时不用", "writer": "agent:hermes-advisor", "model": "m",
            "confidence": 0.8, "evidence": [note_id], "kind": "optimize",
            "rationale": "当前用 new-api 即可", "target_project_id": pid})).json()
        iid = ins["id"]

        r = await c.post(f"/api/insights/{iid}/dismiss",
                         json={"state": "dismissed", "note": "主要使用 new-api，sub2api 暂时不用", "by": "human"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["state"] == "dismissed"
        assert body["decision_note"] == "主要使用 new-api，sub2api 暂时不用", body
        assert body["decided_by"] == "human"
        assert body["decided_at"] is not None

        # 谱系 tree（含 status）查 reject 节点
        tree = (await c.get("/api/lineage/tree", params={"project_id": pid})).json()
        rej = [n for n in tree["nodes"] if n["node_type"] == "reject"]
        assert len(rej) == 1, tree["nodes"]
        assert rej[0]["actor"] == "human", rej[0]
        assert "主要使用 new-api，sub2api 暂时不用" in rej[0]["note"], rej[0]
        assert rej[0]["status"] == "rejected", rej[0]          # T-49 §4 status 最小映射
        assert rej[0]["source_ref"] == iid, rej[0]
        assert rej[0]["project_id"] == pid, rej[0]

        # 纸条已结算（dismissed 终态）
        nr = (await c.get(f"/api/notes/{note_id}")).json()
        assert nr["consumed_at"] is not None, nr
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 2. HTTP · 忽略 + 空白（不得 422）
# ---------------------------------------------------------------------------
def test_http_dismiss_blank_note_uses_fallback_and_no_422():
    proc = run_http_script(
        """
        ins = (await c.post("/api/insights", json={
            "title": "忽略这条标题", "writer": "agent:h", "model": "m",
            "confidence": 0.3, "evidence": ["n:1"]})).json()
        iid = ins["id"]
        r = await c.post(f"/api/insights/{iid}/dismiss", json={})   # 无 note
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["decision_note"] == "", body                    # 空理由不写快照
        assert body["decided_by"] == "human"
        tree = (await c.get("/api/lineage/tree")).json()
        rej = [n for n in tree["nodes"] if n["node_type"] == "reject"]
        assert len(rej) == 1, tree["nodes"]
        assert rej[0]["note"], rej[0]                               # 兜底文案非空
        assert "忽略这条标题" in rej[0]["note"], rej[0]              # 含建议标题
        assert rej[0]["status"] == "rejected"
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 3. HTTP · snoozed 不写节点、纸条不结算
# ---------------------------------------------------------------------------
def test_http_snoozed_writes_no_node_and_no_settle():
    proc = run_http_script(
        """
        note_id = (await c.post("/api/notes", json={"content": "稍后依据", "tags": []})).json()["id"]
        ins = (await c.post("/api/insights", json={
            "title": "稍后处理这条", "writer": "human", "model": "m",
            "confidence": 0.3, "evidence": [note_id]})).json()
        iid = ins["id"]
        r = await c.post(f"/api/insights/{iid}/dismiss", json={"state": "snoozed"})
        assert r.status_code == 200, r.text
        assert r.json()["state"] == "snoozed"
        tree = (await c.get("/api/lineage/tree")).json()
        assert all(n["node_type"] != "reject" for n in tree["nodes"]), tree["nodes"]
        nr = (await c.get(f"/api/notes/{note_id}")).json()
        assert nr["consumed_at"] is None, nr                        # 纸条不结算
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 4. HTTP · 采纳 + 填理由
# ---------------------------------------------------------------------------
def test_http_adopt_with_note_appends_guidance_and_writes_adopt_node():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "Repo A"})).json()
        pid = proj["id"]
        ins = (await c.post("/api/insights", json={
            "title": "采纳这条", "writer": "agent:hermes", "model": "m", "confidence": 0.9,
            "evidence": ["note:99"], "kind": "optimize", "rationale": "原理由",
            "risk": "低风险", "risk_level": "low", "target_project_id": pid})).json()
        iid = ins["id"]
        # ⚠️ **契约在 2026-10-06 变了**（老板：建议页停在「建议阶段」，落卡才开始「计划」）：
        #    `adopt` 只记决策**不建卡**；要拿卡得再走 `to_task`。
        #    本用例的原意（「采纳引导」文案要落到卡上）**完全保留** —— 只是多了这一步。
        r = await c.post(f"/api/insights/{iid}/adopt",
                         json={"note": "官方版本更新链接：https://example.test/demo-upstream/releases", "by": "human"})
        assert r.status_code in (200, 201), r.text
        r = await c.post(f"/api/insights/{iid}/to_task", json={"by": "human"})
        assert r.status_code in (200, 201), r.text
        task = r.json()
        assert "【采纳引导】官方版本更新链接：" in task["detail"], task
        assert task["project_id"] == pid
        assert task["evidence"] == ["note:99"]
        assert task["risk"] == "低风险" and task["risk_level"] == "low"

        tree = (await c.get("/api/lineage/tree", params={"project_id": pid})).json()
        ad = [n for n in tree["nodes"] if n["node_type"] == "adopt"]
        assert len(ad) == 1, tree["nodes"]
        assert ad[0]["actor"] == "human", ad[0]
        assert "官方版本更新链接：" in ad[0]["note"], ad[0]
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 5. HTTP · 采纳 + 空白（不退化）
# ---------------------------------------------------------------------------
def test_http_adopt_blank_note_no_guidance_and_fallback_note():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "Repo B"})).json()
        pid = proj["id"]
        ins = (await c.post("/api/insights", json={
            "title": "采纳空白", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:1"], "rationale": "回退理由", "target_project_id": pid})).json()
        iid = ins["id"]
        # ⚠️ 2026-10-06 契约变更：adopt 不建卡 ⇒ 拿 task 要再走 to_task。
        #    本用例原意（空白理由时**不追加引导**、且谱系 note 回退 rationale）完全保留。
        r = await c.post(f"/api/insights/{iid}/adopt", json={})
        assert r.status_code in (200, 201), r.text
        r = await c.post(f"/api/insights/{iid}/to_task", json={})
        assert r.status_code in (200, 201), r.text
        task = r.json()
        assert "【采纳引导】" not in task["detail"], task
        assert task["detail"] == "回退理由", task
        tree = (await c.get("/api/lineage/tree", params={"project_id": pid})).json()
        ad = [n for n in tree["nodes"] if n["node_type"] == "adopt"]
        assert len(ad) == 1
        assert ad[0]["note"] == "回退理由", ad[0]    # 回退 rationale（不退化）
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 6. 幂等重复采纳
# ---------------------------------------------------------------------------
def test_http_adopt_idempotent_only_one_node_and_guidance_once():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "Repo C"})).json()
        pid = proj["id"]
        ins = (await c.post("/api/insights", json={
            "title": "幂等", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:1"], "rationale": "r", "target_project_id": pid})).json()
        iid = ins["id"]
        # ⚠️ **2026-10-06 契约变更**（老板：建议页停在「建议阶段」）：
        #    adopt 只记决策**不建卡**；卡由 `to_task` 建。
        #    本用例原意（**幂等**：重复操作不重复追加引导、谱系只 1 个节点）完全保留 ——
        #    分两层验：采纳层幂等（谱系节点唯一）+ 转任务层幂等（卡唯一、引导只 1 次）。
        await c.post(f"/api/insights/{iid}/adopt", json={"note": "理由一"})
        await c.post(f"/api/insights/{iid}/adopt", json={"note": "理由二"})
        t1 = (await c.post(f"/api/insights/{iid}/to_task", json={})).json()
        t2 = (await c.post(f"/api/insights/{iid}/to_task", json={})).json()
        assert t1["id"] == t2["id"], (t1, t2)
        # T-49b M7：断言必须落在 **t2**（第二次响应）上。
        # 原写法断言 t1 —— t1 是第一次 adopt 返回的快照，第二次不可能改到它，
        # 于是「第二次不重复追加引导」这条核心幂等语义从未被真正验证（恒真断言）。
        assert t2["detail"].count("【采纳引导】") == 1, t2["detail"]   # 引导只追加一次
        # 引导里是**首次采纳的理由**（理由一）—— 第二次采纳命中幂等分支、不覆盖已记的决策。
        # （这与我一开始写的"用最后一次"相反；实测是**首次为准**，与"决策一旦记下不被静默改写"一致。）
        assert "理由一" in t2["detail"], t2["detail"]
        tree = (await c.get("/api/lineage/tree", params={"project_id": pid})).json()
        ad = [n for n in tree["nodes"] if n["node_type"] == "adopt"]
        assert len(ad) == 1, tree["nodes"]                            # 仅 1 个谱系节点

        # 空白 → 带理由补写：仍是同一 task，第 2 次带理由只补一次引导
        ins2 = (await c.post("/api/insights", json={
            "title": "补写", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:2"], "rationale": "r2", "target_project_id": pid})).json()
        iid2 = ins2["id"]
        await c.post(f"/api/insights/{iid2}/adopt", json={})
        await c.post(f"/api/insights/{iid2}/adopt", json={"note": "补写理由"})
        a1 = (await c.post(f"/api/insights/{iid2}/to_task", json={})).json()
        a2 = (await c.post(f"/api/insights/{iid2}/to_task", json={})).json()
        assert a1["id"] == a2["id"]
        assert a2["detail"].count("【采纳引导】") == 1, a2["detail"]
        # 快照补写：经列表接口回显（无单条 GET，列表 InsightResponse 含 decision_note）
        lst = (await c.get("/api/insights?state=adopted")).json()
        ins2b = next(x for x in lst["items"] if x["id"] == iid2)
        assert ins2b["decision_note"] == "补写理由", ins2b                     # 快照补写
        # T-49b M9：补写快照必须 **同步补写谱系 note**（谱系才是事实源），
        # 否则「冲突时以谱系为准」会变成「以过期值为准」。
        tree2 = (await c.get("/api/lineage/tree", params={"project_id": pid})).json()
        ad2 = [n for n in tree2["nodes"] if n["node_type"] == "adopt" and n["source_ref"] == iid2]
        assert len(ad2) == 1, tree2["nodes"]                          # 补写不新增节点
        assert ad2[0]["note"] == "补写理由", ad2[0]                    # 谱系 note 同步为理由
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 9. T-49b M5 · dismiss 幂等：重复忽略不写第二个 reject 节点
# ---------------------------------------------------------------------------
def test_http_dismiss_twice_writes_only_one_reject_node():
    proc = run_http_script(
        """
        ins = (await c.post("/api/insights", json={
            "title": "重复忽略", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:1"]})).json()
        iid = ins["id"]
        # 第 1 次：无理由 → 兜底文案
        r1 = await c.post(f"/api/insights/{iid}/dismiss", json={"state": "dismissed"})
        assert r1.status_code == 200, r1.text
        n1 = [n for n in (await c.get("/api/lineage/tree")).json()["nodes"] if n["node_type"] == "reject"]
        assert len(n1) == 1, n1
        fallback = n1[0]["note"]
        # 第 2 次 / 第 3 次：带理由 + 再带别的理由
        r2 = await c.post(f"/api/insights/{iid}/dismiss", json={"state": "dismissed", "note": "第一版理由"})
        assert r2.status_code == 200, r2.text
        r3 = await c.post(f"/api/insights/{iid}/dismiss", json={"state": "dismissed", "note": "第二版理由"})
        assert r3.status_code == 200, r3.text
        n3 = [n for n in (await c.get("/api/lineage/tree")).json()["nodes"] if n["node_type"] == "reject"]
        assert len(n3) == 1, n3                              # M5：节点数恒为 1
        assert n3[0]["id"] == n1[0]["id"], (n1, n3)          # 同一个节点，不是新写的
        assert n3[0]["note"] == "第一版理由", n3[0]           # M9：补写同步进谱系（事实源）
        assert "第二版理由" not in n3[0]["note"], n3[0]       # 已有理由不再被覆盖
        lst = (await c.get("/api/insights?state=dismissed")).json()
        row = next(x for x in lst["items"] if x["id"] == iid)
        assert row["decision_note"] == "第一版理由", row      # 快照停在第一次补写的值
        assert fallback != n3[0]["note"]                      # 兜底文案确实被补写覆盖
        """
    )
    expect_ok(proc)


def test_http_dismiss_repeated_blank_keeps_single_node():
    proc = run_http_script(
        """
        ins = (await c.post("/api/insights", json={
            "title": "重复忽略空", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:1"]})).json()
        iid = ins["id"]
        for _ in range(3):
            r = await c.post(f"/api/insights/{iid}/dismiss", json={})
            assert r.status_code == 200, r.text
        nodes = [n for n in (await c.get("/api/lineage/tree")).json()["nodes"] if n["node_type"] == "reject"]
        assert len(nodes) == 1, nodes
        assert "重复忽略空" in nodes[0]["note"], nodes[0]     # 仍是兜底文案
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 10. T-49b M6 · adopt / dismiss 终态互斥
# ---------------------------------------------------------------------------
def test_http_terminal_states_are_mutually_exclusive():
    proc = run_http_script(
        """
        a = (await c.post("/api/insights", json={
            "title": "先采纳后忽略", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:1"]})).json()
        await c.post(f"/api/insights/{a['id']}/adopt", json={})
        r = await c.post(f"/api/insights/{a['id']}/dismiss", json={"state": "dismissed"})
        assert r.status_code == 409, (r.status_code, r.text)
        assert "已采纳" in r.json()["detail"], r.json()

        b = (await c.post("/api/insights", json={
            "title": "先忽略后采纳", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:2"]})).json()
        await c.post(f"/api/insights/{b['id']}/dismiss", json={"state": "dismissed"})
        r2 = await c.post(f"/api/insights/{b['id']}/adopt", json={})
        assert r2.status_code == 409, (r2.status_code, r2.text)
        assert "已忽略" in r2.json()["detail"], r2.json()

        # snoozed 是中间态 → 可正常转终态 dismissed
        d = (await c.post("/api/insights", json={
            "title": "稍后转忽略", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:3"]})).json()
        rs = await c.post(f"/api/insights/{d['id']}/dismiss", json={"state": "snoozed"})
        assert rs.status_code == 200, rs.text
        r3 = await c.post(f"/api/insights/{d['id']}/dismiss", json={"state": "dismissed", "note": "想清楚了"})
        assert r3.status_code == 200, r3.text
        assert r3.json()["decision_note"] == "想清楚了", r3.json()
        nodes = [n for n in (await c.get("/api/lineage/tree")).json()["nodes"]
                 if n["node_type"] == "reject" and n["source_ref"] == d["id"]]
        assert len(nodes) == 1, nodes
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 11. T-49b M3 · GET /api/lineage 的 items 含 status（与 /tree 一致）
# ---------------------------------------------------------------------------
def test_http_lineage_list_exposes_status():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "Repo E"})).json()
        pid = proj["id"]
        ins = (await c.post("/api/insights", json={
            "title": "带状态的", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:1"], "target_project_id": pid})).json()
        await c.post(f"/api/insights/{ins['id']}/dismiss",
                     json={"state": "dismissed", "note": "历史否决理由"})
        lst = (await c.get("/api/lineage", params={"project_id": pid})).json()
        assert lst["total"] >= 1, lst
        for it in lst["items"]:
            assert "status" in it, it                 # M3：字段必须存在
        rej = [x for x in lst["items"] if x["node_type"] == "reject"]
        assert len(rej) == 1, lst["items"]
        # M2：契约两种判据都能命中同一条（node_type=reject ↔ status=rejected）
        by_status = [x for x in lst["items"] if x["status"] == "rejected"]
        assert len(by_status) == 1, lst["items"]
        assert by_status[0]["id"] == rej[0]["id"]
        assert rej[0]["note"] == "历史否决理由", rej[0]
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 12. T-49b M4 · reject 节点 is_mainline=False（画成分支而非主线）
# ---------------------------------------------------------------------------
def test_http_reject_node_is_not_mainline():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "Repo F"})).json()
        pid = proj["id"]
        # 先造一条主线节点（adopt），让 reject 走「有父继承」分支，这才是脏值的来源
        lead = (await c.post("/api/insights", json={
            "title": "先采纳立主线", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:0"], "target_project_id": pid})).json()
        await c.post(f"/api/insights/{lead['id']}/adopt", json={})
        ins = (await c.post("/api/insights", json={
            "title": "随后被否", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:1"], "target_project_id": pid})).json()
        await c.post(f"/api/insights/{ins['id']}/dismiss",
                     json={"state": "dismissed", "note": "不适合当前阶段"})
        tree = (await c.get("/api/lineage/tree", params={"project_id": pid})).json()
        rej = [n for n in tree["nodes"] if n["node_type"] == "reject"]
        assert len(rej) == 1, tree["nodes"]
        assert rej[0]["is_mainline"] is False, rej[0]   # M4a：写入侧显式置 False
        assert rej[0]["status"] == "rejected", rej[0]
        # 无父自立根的情况同样必须是 False（自动串链不到项目时）
        lone = (await c.post("/api/insights", json={
            "title": "无项目被否", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:2"]})).json()
        await c.post(f"/api/insights/{lone['id']}/dismiss", json={"state": "dismissed", "note": "x"})
        tree2 = (await c.get("/api/lineage/tree")).json()
        rej2 = [n for n in tree2["nodes"] if n["node_type"] == "reject"]
        assert all(n["is_mainline"] is False for n in rej2), rej2
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 13. T-49b M8 · 超长理由：谱系 note 与快照同值同长，且不报错
# ---------------------------------------------------------------------------
def test_http_overlong_note_is_truncated_consistently():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "Repo G"})).json()
        pid = proj["id"]
        long_note = "长" * 1500
        ins = (await c.post("/api/insights", json={
            "title": "超长理由", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:1"], "target_project_id": pid})).json()
        r = await c.post(f"/api/insights/{ins['id']}/dismiss",
                         json={"state": "dismissed", "note": long_note})
        assert r.status_code == 200, r.text         # 不报错
        body = r.json()
        tree = (await c.get("/api/lineage/tree", params={"project_id": pid})).json()
        rej = [n for n in tree["nodes"] if n["node_type"] == "reject"]
        assert len(rej) == 1, tree["nodes"]
        # M8：两处同值同长（快照列 VARCHAR(1000) 是较小的那个上限）
        assert len(rej[0]["note"]) == 1000, len(rej[0]["note"])
        assert len(body["decision_note"]) == 1000, len(body["decision_note"])
        assert rej[0]["note"] == body["decision_note"], (rej[0]["note"][:20], body["decision_note"][:20])
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 7. HTTP · actor 白名单（robot → 422，agent:x → 200）
# ---------------------------------------------------------------------------
def test_http_by_whitelist_rejects_bad_value():
    proc = run_http_script(
        """
        ins = (await c.post("/api/insights", json={
            "title": "白名单", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:1"]})).json()
        iid = ins["id"]
        # robot 非法 → 422
        r = await c.post(f"/api/insights/{iid}/dismiss", json={"state": "dismissed", "by": "robot"})
        assert r.status_code == 422, r.text
        # agent:x 合法 → 200
        r2 = await c.post(f"/api/insights/{iid}/dismiss", json={"state": "dismissed", "by": "agent:hermes-admin"})
        assert r2.status_code == 200, r2.text
        tree = (await c.get("/api/lineage/tree")).json()
        rej = [n for n in tree["nodes"] if n["node_type"] == "reject"]
        assert rej[-1]["actor"] == "agent:hermes-admin", rej
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 8. CLI · --by / --note 本地校验（MockTransport，不发真实请求）
# ---------------------------------------------------------------------------
def test_cli_insight_dismiss_adopt_note_and_by():
    import io
    import contextlib
    import json as _json
    import httpx
    import app.cli as cli_module

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        captured["req"] = (request.method, str(request.url), request.content.decode())
        return httpx.Response(200, json={"id": "x1", "state": "dismissed", "status": "inbox", "title": "t"})

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            cli_module.main(["insight", "dismiss", "i1", "--note", "人审否决", "--by", "agent:hermes-admin"],
                            transport=httpx.MockTransport(handler))
        except SystemExit as e:
            assert e.code == 0, e
    assert "dismiss" in captured["req"][1]
    body = _json.loads(captured["req"][2])
    # state 未传时不进 body（后端默认 dismissed，向后兼容旧 CLI 发 {}）；note/by 透传
    assert body == {"note": "人审否决", "by": "agent:hermes-admin"}, body

    # --by 非法 → 退出码 2，不发请求
    captured.clear()
    err = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        try:
            cli_module.main(["insight", "adopt", "i2", "--by", "robot"],
                            transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
        except SystemExit as e:
            code = e.code
    assert code == 2, code
    assert "by" in (err.getvalue() or "")
    # T-49b M7：非法 --by 时必须在**发出请求之前**就被 CLI 挡掉（原用例 captured.clear()
    # 之后没有断言，等于没验）。用法错 = 退出码 2 且不产生任何请求。
    assert not captured, captured


# ---------------------------------------------------------------------------
# 14. T-49b M7 · CLI 经**真实链路**（ASGI app + 临时库）→ actor 真的落进谱系
#     （上面第 8 条只验了请求体 this one 验的是落库结果，§7.7「谁用就谁记」）
# ---------------------------------------------------------------------------
def test_cli_insight_dismiss_actor_persisted_to_lineage():
    proc = run_http_script(
        """
        # 别名导入：本段代码是被塞进 async 函数体的，`import httpx` 会变成局部变量
        # 与外层 `import httpx` 冲突（UnboundLocalError）
        import asyncio as _asyncio
        import httpx as _httpx
        import app.cli as _cli
        from sqlalchemy import select as _select
        from app.database import async_session as _async_session
        from app.models.lineage import LineageNode as _LineageNode

        # CLI 是同步 httpx.Client，而 ASGITransport 只有 async 接口 —— 加一层同步桥。
        # 桥只在**传输层**，请求照样完整穿过 FastAPI 路由 → service → 同进程 DB commit，
        # 所以断言的是真实落库结果，不是发没发请求。
        class _SyncAsgi(_httpx.BaseTransport):
            def __init__(self, app):
                self._inner = _httpx.ASGITransport(app=app)

            def handle_request(self, request):
                async def _round_trip():
                    r = await self._inner.handle_async_request(request)
                    await r.aread()  # 读进内存后再回同步侧（ASGI stream 是 async 的）
                    return r.status_code, dict(r.headers), r.content

                status, headers, content = _asyncio.run(_round_trip())
                return _httpx.Response(status_code=status, headers=headers, content=content)

            def close(self):
                pass

        ins = (await c.post("/api/insights", json={
            "title": "CLI 落库", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:1"]})).json()
        iid = ins["id"]

        # 真实链路（同进程 FastAPI app + 同一临时库），在线程里跑 CLI 以便桥内起事件循环
        code = await _asyncio.to_thread(
            _cli.main,
            ["insight", "dismiss", iid, "--note", "人审否决", "--by", "agent:hermes-admin"],
            _SyncAsgi(app),
        )
        assert code == 0, code

        async with _async_session() as s:
            rows = (await s.execute(
                _select(_LineageNode).where(
                    _LineageNode.source_ref == iid, _LineageNode.node_type == "reject"
                )
            )).scalars().all()
        assert len(rows) == 1, [r.id for r in rows]
        n = rows[0]
        assert n.actor == "agent:hermes-admin", n.actor     # 谁用就谁记
        assert n.note == "人审否决", n.note
        assert n.status == "rejected", n.status
        assert n.is_mainline is False, n.is_mainline        # T-49b M4

        # adopt 同路径也要记到具体 agent
        ins2 = (await c.post("/api/insights", json={
            "title": "CLI 采纳落库", "writer": "agent:h", "model": "m", "confidence": 0.5,
            "evidence": ["n:2"]})).json()
        code2 = await _asyncio.to_thread(
            _cli.main,
            ["insight", "adopt", ins2["id"], "--note", "采纳理由X", "--by", "agent:hermes-admin"],
            _SyncAsgi(app),
        )
        assert code2 == 0, code2
        async with _async_session() as s2:
            rows2 = (await s2.execute(
                _select(_LineageNode).where(
                    _LineageNode.source_ref == ins2["id"], _LineageNode.node_type == "adopt"
                )
            )).scalars().all()
        assert len(rows2) == 1, [r.id for r in rows2]
        assert rows2[0].actor == "agent:hermes-admin", rows2[0].actor
        assert rows2[0].note == "采纳理由X", rows2[0].note
        """
    )
    expect_ok(proc)


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
