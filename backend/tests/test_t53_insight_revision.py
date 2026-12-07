"""T-53：建议的原地迭代链（revise + revisions）—— 迁移 + 端点 + 守护 + 回归护栏。

子进程隔离 harness（同 test_t52_note_attribution.py 模式）：
database.py 在 import 时绑定进程级 engine，进程内复用会撞库锁；因此每个测试都在
子进程里跑，TRIDEA_DB_PATH 指向临时库 —— 绝不碰真实库 backend/tridea.db。

覆盖验收（规格 §4）：
1. 迁移 336/337 幂等（连跑两次 init_db 版本/列/索引全不变）+ insights 3 列 + 新表存在；
   老库（有 insights 数据）由 336 的 DEFAULT 1 补齐 revision=1；
2. revise 正常路径：revision 1→2、历史 1 条（存的是**改前**那一版全文）、
   revised_by/at 有值、谱系多一条 revise 节点；
3. 无 note / note 空白 → 422；未知 id → 404；adopted / dismissed → 409；
   空 evidence → 422；非法 actor → 422；
4. 幂等：同内容重复提交 → changed=false、revision / 历史条数 / 谱系节点数全不变，
   revised_at 不被重放刷新；
5. 状态不变：snoozed 修订后仍 snoozed；resurface=true + by=agent:x → 422；
   by=human → 回到 new；
6. 历史倒序 + 每版内容与当时一致（改过 title 后，历史里存的是改前的 title）；
7. 回归护栏：加锁项目 → 409；已消费纸条不得作为新依据 → 422；失败请求不半途改库。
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


def _run(script: str, db_name: str) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / db_name)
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


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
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
    return _run(script, "t53.db")


def run_script(script_body: str) -> subprocess.CompletedProcess[str]:
    """在子进程里直接调 ORM / 读 sqlite（无 HTTP，用于迁移与落库断言）。"""
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import async_session, engine, init_db\n"
        "async def main():\n"
        "    await init_db()\n"
        + textwrap.indent(bodyscript(script_body), "    ")
        + "\n"
        "    await engine.dispose()\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    return _run(script, "t53.db")


def run_legacy_script(build_body: str, after_body: str) -> subprocess.CompletedProcess[str]:
    """先用 sqlite3 造老库（init_db 之前），再跑 init_db —— 验迁移对存量数据的补齐。"""
    script = (
        "import asyncio, os, sqlite3, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import DB_PATH, engine, init_db\n"
        "def build_legacy():\n"
        + textwrap.indent(bodyscript(build_body), "    ")
        + "\n"
        "async def main():\n"
        "    build_legacy()\n"
        "    await init_db()\n"
        + textwrap.indent(bodyscript(after_body), "    ")
        + "\n"
        "    await engine.dispose()\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    return _run(script, "t53-legacy.db")


def expect_ok(proc: subprocess.CompletedProcess[str], marker: str):
    assert_ok(proc)
    assert marker in proc.stdout, f"missing {marker} in stdout:\n{proc.stdout}"


def test_migration_336_337_is_idempotent_and_creates_revision_table():
    """迁移 336（insights 三列）/ 337（insight_revisions 标记 + 索引）：幂等且真建出来。"""
    proc = run_script(
        """
        import sqlite3
        from app.database import DB_PATH

        INSIGHT_COLUMNS = {"revision", "revised_by", "revised_at"}
        REVISION_COLUMNS = {
            "id", "insight_id", "revision", "title", "rationale", "risk",
            "evidence", "confidence", "model", "writer", "note", "created_at",
        }

        def snapshot():
            with sqlite3.connect(DB_PATH) as conn:
                versions = [r[0] for r in conn.execute(
                    "SELECT version FROM schema_migrations ORDER BY version")]
                ins_cols = {r[1] for r in conn.execute("PRAGMA table_info(insights)")}
                ins_idx = {r[1] for r in conn.execute("PRAGMA index_list(insights)")}
                rev_cols = {r[1] for r in conn.execute("PRAGMA table_info(insight_revisions)")}
                rev_idx = {r[1] for r in conn.execute("PRAGMA index_list(insight_revisions)")}
            return versions, ins_cols, ins_idx, rev_cols, rev_idx

        v1, ins1, insi1, rev1, revi1 = snapshot()
        assert INSIGHT_COLUMNS <= ins1, sorted(ins1)
        assert REVISION_COLUMNS <= rev1, sorted(rev1)
        # 只断言 336/337 已落库：写死"最后两版 == 336,337"会在任何新迁移后误红
        # （T-52 已踩过 —— 精确版本列表由 test_database_migrations.py 统一断言）
        assert 336 in v1 and 337 in v1, v1
        assert len(v1) == len(set(v1)), v1  # 版本号无重复
        # 新表索引（按 insight_id 拉历史）真的建出来了 —— create_all 登记缺失时这里会空
        assert any("insight_id" in n for n in revi1), revi1
        # revision 三列刻意不加索引（老库只能加列；查询入口是历史表的 insight_id）
        assert not any("revision" in n for n in insi1), insi1

        # 再跑一次 → 版本、列、索引全不变（幂等）
        await init_db()
        v2, ins2, insi2, rev2, revi2 = snapshot()
        assert v2 == v1 and ins2 == ins1 and rev2 == rev1, (v1, v2)
        assert insi2 == insi1 and revi2 == revi1
        assert 336 in v2 and 337 in v2

        # 新表是真表：能写入并回读（create_all 建表，不是只有迁移版本号）
        async with async_session() as db:
            from sqlalchemy import select, func
            from app.models.insight_revision import InsightRevision
            db.add(InsightRevision(insight_id="i-1", revision=1, title="t", note="理由"))
            await db.commit()
            n = await db.scalar(select(func.count()).select_from(InsightRevision))
            assert n == 1, n
            row = (await db.execute(select(InsightRevision))).scalars().one()
            assert row.insight_id == "i-1" and row.note == "理由" and row.revision == 1, row
        print("T53-MIGRATION-OK")
        """
    )
    expect_ok(proc, "T53-MIGRATION-OK")


def test_legacy_insight_row_gets_revision_one_from_migration():
    """老库已有建议行：迁移 336 的 DEFAULT 1 必须把它补成 revision=1（不是 NULL）。"""
    proc = run_legacy_script(
        build_body="""
        conn = sqlite3.connect(DB_PATH)
        conn.executescript('''
            CREATE TABLE insights (
                id VARCHAR(36) PRIMARY KEY,
                kind VARCHAR(20) DEFAULT 'optimize',
                title VARCHAR(200) NOT NULL,
                state VARCHAR(20) DEFAULT 'new',
                writer VARCHAR(100) DEFAULT 'human',
                model VARCHAR(100) DEFAULT '',
                created_at DATETIME
            );
            INSERT INTO insights(id, kind, title, state, writer, model)
            VALUES ('legacy-insight', 'optimize', '老建议', 'new', 'human', 'm');
        ''')
        conn.commit()
        conn.close()
        """,
        after_body="""
        conn = sqlite3.connect(DB_PATH)
        rows = [tuple(r) for r in conn.execute(
            "SELECT id, revision, revised_by, revised_at FROM insights")]
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        conn.close()
        assert rows == [("legacy-insight", 1, None, None)], rows
        assert "insight_revisions" in tables, tables
        print("T53-LEGACY-BACKFILL-OK")
        """,
    )
    expect_ok(proc, "T53-LEGACY-BACKFILL-OK")


def test_revise_bumps_revision_archives_old_content_and_writes_lineage():
    """正常路径：revision 1→2、历史 1 条（改前全文）、revised_by/at、谱系 revise 节点。"""
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "T53 项目"})).json()
        pid = proj["id"]
        nid = (await c.post("/api/notes", json={"content": "T53 依据纸条"})).json()["id"]
        ins = (await c.post("/api/insights", json={
            "title": "旧标题", "rationale": "旧理由", "risk": "旧风险",
            "evidence": [nid], "writer": "agent:hermes-patrol", "model": "deepseek-v3",
            "confidence": 0.6, "target_project_id": pid})).json()
        iid = ins["id"]
        assert ins["revision"] == 1, ins
        assert ins["revised_by"] is None and ins["revised_at"] is None, ins

        r = await c.post(f"/api/insights/{iid}/revise", json={
            "note": "上游接口换了，方向要跟着改", "title": "新标题", "by": "agent:hermes-patrol"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["changed"] is True, body
        cur = body["insight"]
        assert cur["revision"] == 2, cur
        assert cur["title"] == "新标题", cur
        assert cur["rationale"] == "旧理由" and cur["risk"] == "旧风险", cur  # 未给的字段不动
        assert cur["state"] == "new", cur
        assert cur["revised_by"] == "agent:hermes-patrol" and cur["revised_at"] is not None, cur

        # 正表回读（不是只在响应里）
        row = [x for x in (await c.get("/api/insights")).json()["items"] if x["id"] == iid][0]
        assert row["revision"] == 2 and row["title"] == "新标题", row
        assert row["revised_by"] == "agent:hermes-patrol", row

        # 历史：一条，版本号 1 = 被本次取代的那一版（全文 + 本次理由）
        h = (await c.get(f"/api/insights/{iid}/revisions")).json()
        assert h["total"] == 1 and len(h["items"]) == 1, h
        v1 = h["items"][0]
        assert v1["insight_id"] == iid and v1["revision"] == 1, v1
        assert v1["title"] == "旧标题" and v1["rationale"] == "旧理由", v1
        assert v1["risk"] == "旧风险" and v1["evidence"] == [nid], v1
        assert v1["writer"] == "agent:hermes-patrol" and v1["model"] == "deepseek-v3", v1
        assert abs(v1["confidence"] - 0.6) < 1e-9, v1
        assert v1["note"] == "上游接口换了，方向要跟着改", v1
        assert v1["created_at"] is not None and v1["id"], v1

        # 谱系：多一条 revise 节点（理由 = 修订理由，actor = 调用方，绑目标项目）
        lin = (await c.get("/api/lineage", params={"source_ref": iid})).json()
        assert lin["total"] == 1, lin
        node = lin["items"][0]
        assert node["node_type"] == "revise", node
        assert node["actor"] == "agent:hermes-patrol", node
        assert node["note"] == "上游接口换了，方向要跟着改", node
        assert node["project_id"] == pid, node
        print("T53-REVISE-HAPPY-OK")
        """
    )
    expect_ok(proc, "T53-REVISE-HAPPY-OK")


def test_revise_rejects_missing_note_unknown_id_and_terminal_states():
    """入口校验：404 / 422（无理由、非法 actor、空依据）/ 409（终态），且失败不改库。"""
    proc = run_http_script(
        """
        # 未知 id → 404（两个端点都是）
        r = await c.post("/api/insights/ghost/revise", json={"note": "理由", "by": "human"})
        assert r.status_code == 404, r.text
        r = await c.get("/api/insights/ghost/revisions")
        assert r.status_code == 404, r.text

        iid = (await c.post("/api/insights", json={
            "title": "校验用", "evidence": ["n1"], "writer": "human",
            "model": "m", "confidence": 0.5})).json()["id"]

        # note 缺失（键都不给）/ 空白 → 422
        r = await c.post(f"/api/insights/{iid}/revise", json={"by": "human"})
        assert r.status_code == 422, r.text
        for blank in ("", "   ", "\\n"):
            r = await c.post(f"/api/insights/{iid}/revise", json={"note": blank, "by": "human"})
            assert r.status_code == 422, (blank, r.text)

        # 非法 actor（复用 human | agent:<name> 白名单）→ 422
        for bad in ("robot:1", "agent", "agent: "):
            r = await c.post(f"/api/insights/{iid}/revise", json={"note": "理由", "by": bad})
            assert r.status_code == 422, (bad, r.text)

        # 空依据 → 422（§5.3.9：建议必须有依据）；title 空白 → 422
        r = await c.post(f"/api/insights/{iid}/revise", json={"note": "理由", "evidence": [], "by": "human"})
        assert r.status_code == 422, r.text
        r = await c.post(f"/api/insights/{iid}/revise", json={"note": "理由", "title": "  ", "by": "human"})
        assert r.status_code == 422, r.text

        # 以上失败请求不得半途改库（版本、历史、修订者都不动）
        d = [x for x in (await c.get("/api/insights")).json()["items"] if x["id"] == iid][0]
        assert d["revision"] == 1 and d["revised_by"] is None, d
        assert (await c.get(f"/api/insights/{iid}/revisions")).json()["total"] == 0

        # 终态 409：dismissed
        did = (await c.post("/api/insights", json={
            "title": "将被忽略", "evidence": ["n2"], "writer": "human",
            "model": "m", "confidence": 0.5})).json()["id"]
        r = await c.post(f"/api/insights/{did}/dismiss", json={"note": "不需做", "by": "human"})
        assert r.status_code == 200 and r.json()["state"] == "dismissed", r.text
        r = await c.post(f"/api/insights/{did}/revise", json={"note": "回心转意", "by": "human"})
        assert r.status_code == 409, r.text
        assert (await c.get(f"/api/insights/{did}/revisions")).json()["total"] == 0
        assert [x for x in (await c.get("/api/insights")).json()["items"] if x["id"] == did][0]["revision"] == 1

        # 终态 409：adopted
        aid = (await c.post("/api/insights", json={
            "title": "将被采纳", "evidence": ["n3"], "writer": "human",
            "model": "m", "confidence": 0.5})).json()["id"]
        r = await c.post(f"/api/insights/{aid}/adopt", json={"by": "human"})
        assert r.status_code == 200, r.text
        r = await c.post(f"/api/insights/{aid}/revise", json={"note": "再改改", "by": "human"})
        assert r.status_code == 409, r.text
        assert (await c.get(f"/api/insights/{aid}/revisions")).json()["total"] == 0
        print("T53-REVISE-VALIDATION-OK")
        """
    )
    expect_ok(proc, "T53-REVISE-VALIDATION-OK")


def test_revise_is_idempotent_on_identical_payload():
    """幂等：同内容重放 → changed=false，版本/历史/谱系/修订时间全不变。"""
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "幂等"})).json()
        pid = proj["id"]
        nid = (await c.post("/api/notes", json={"content": "幂等依据"})).json()["id"]
        iid = (await c.post("/api/insights", json={
            "title": "初版", "evidence": [nid], "writer": "agent:x", "model": "m",
            "confidence": 0.5, "target_project_id": pid})).json()["id"]

        payload = {"note": "新方向更省事", "title": "第二版", "confidence": 0.8, "by": "agent:x"}
        r = await c.post(f"/api/insights/{iid}/revise", json=payload)
        assert r.status_code == 200 and r.json()["changed"] is True, r.text
        first = r.json()["insight"]
        assert first["revision"] == 2, first

        r = await c.post(f"/api/insights/{iid}/revise", json=payload)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["changed"] is False, body
        assert body["insight"]["revision"] == 2, body
        # 无变化 ≠ 一次修订：修订者/时间不被重放刷新
        assert body["insight"]["revised_by"] == first["revised_by"], body
        assert body["insight"]["revised_at"] == first["revised_at"], (first, body)
        assert (await c.get(f"/api/insights/{iid}/revisions")).json()["total"] == 1
        assert (await c.get("/api/lineage", params={"source_ref": iid})).json()["total"] == 1

        # 只换理由（内容不动）→ **不算**一次迭代：方案 §3.3 第 4 条「内容未变则不新增版本」。
        # 理由本身不能成为版本噪声源，否则谱系会被无变化的节点淹没。
        r = await c.post(f"/api/insights/{iid}/revise", json={**payload, "note": "再补一条理由"})
        assert r.status_code == 200 and r.json()["changed"] is False, r.text
        assert r.json()["insight"]["revision"] == 2, r.text
        h = (await c.get(f"/api/insights/{iid}/revisions")).json()
        assert h["total"] == 1, h
        assert (await c.get("/api/lineage", params={"source_ref": iid})).json()["total"] == 1

        # 内容真变了才算一次迭代（理由随之入账）
        r = await c.post(f"/api/insights/{iid}/revise", json={
            "note": "第三次：换依据", "rationale": "换成更省 token 的依据", "by": "agent:x"})
        assert r.status_code == 200 and r.json()["changed"] is True, r.text
        assert r.json()["insight"]["revision"] == 3, r.text
        h = (await c.get(f"/api/insights/{iid}/revisions")).json()
        assert h["total"] == 2 and [x["revision"] for x in h["items"]] == [2, 1], h
        assert h["items"][0]["note"] == "第三次：换依据", h
        assert (await c.get("/api/lineage", params={"source_ref": iid})).json()["total"] == 2
        print("T53-REVISE-IDEMPOTENT-OK")
        """
    )
    expect_ok(proc, "T53-REVISE-IDEMPOTENT-OK")


def test_revise_keeps_state_and_only_human_can_resurface():
    """状态不变（snoozed 保持 snoozed）；agent resurface → 422；human → 回 new。"""
    proc = run_http_script(
        """
        iid = (await c.post("/api/insights", json={
            "title": "稍后再说", "evidence": ["n"], "writer": "agent:x",
            "model": "m", "confidence": 0.5})).json()["id"]
        r = await c.post(f"/api/insights/{iid}/dismiss", json={"state": "snoozed", "by": "human"})
        assert r.status_code == 200 and r.json()["state"] == "snoozed", r.text

        # 修订不自动复活打扰：snoozed 保持 snoozed
        r = await c.post(f"/api/insights/{iid}/revise", json={
            "note": "方向微调", "title": "稍后 2", "by": "agent:x"})
        assert r.status_code == 200, r.text
        assert r.json()["changed"] is True, r.text
        assert r.json()["insight"]["state"] == "snoozed", r.text
        assert r.json()["insight"]["revision"] == 2, r.text

        # agent 显式 resurface → 422（不得自动复活打扰）
        r = await c.post(f"/api/insights/{iid}/revise", json={
            "note": "复活", "resurface": True, "by": "agent:x"})
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == "resurface requires by=human", r.text
        d = [x for x in (await c.get("/api/insights")).json()["items"] if x["id"] == iid][0]
        assert d["state"] == "snoozed" and d["revision"] == 2, d

        # human 显式 resurface → snoozed → new
        r = await c.post(f"/api/insights/{iid}/revise", json={
            "note": "值得现在做", "resurface": True, "by": "human"})
        assert r.status_code == 200, r.text
        assert r.json()["insight"]["state"] == "new", r.text
        assert r.json()["insight"]["revision"] == 3, r.text

        # new 保持 new（resurface 对非 snoozed 无副作用）
        iid2 = (await c.post("/api/insights", json={
            "title": "新建议", "evidence": ["n"], "writer": "agent:x",
            "model": "m", "confidence": 0.5})).json()["id"]
        r = await c.post(f"/api/insights/{iid2}/revise", json={
            "note": "改一版", "resurface": True, "by": "human"})
        assert r.status_code == 200 and r.json()["insight"]["state"] == "new", r.text
        print("T53-REVISE-STATE-OK")
        """
    )
    expect_ok(proc, "T53-REVISE-STATE-OK")


def test_revisions_are_newest_first_and_keep_content_at_the_time():
    """历史倒序（revision 倒序）+ 每版存的是**当时**那一版全文（含当时的依据）。"""
    proc = run_http_script(
        """
        iid = (await c.post("/api/insights", json={
            "title": "v1", "rationale": "r1", "evidence": ["n1"], "writer": "agent:x",
            "model": "m", "confidence": 0.5})).json()["id"]
        r = await c.post(f"/api/insights/{iid}/revise", json={
            "note": "一改", "title": "v2", "rationale": "r2", "confidence": 0.7, "by": "agent:x"})
        assert r.status_code == 200 and r.json()["insight"]["revision"] == 2, r.text
        r = await c.post(f"/api/insights/{iid}/revise", json={
            "note": "二改", "title": "v3", "evidence": ["n2"], "by": "human"})
        assert r.status_code == 200 and r.json()["insight"]["revision"] == 3, r.text

        h = (await c.get(f"/api/insights/{iid}/revisions")).json()
        assert h["total"] == 2, h
        assert [x["revision"] for x in h["items"]] == [2, 1], h  # 倒序：最近的在前
        v2, v1 = h["items"]
        assert v2["title"] == "v2" and v2["rationale"] == "r2", v2
        assert abs(v2["confidence"] - 0.7) < 1e-9, v2
        # 第二版存的是第二次修订前的内容：依据还是 n1，理由记的是"二改"
        assert v2["evidence"] == ["n1"] and v2["note"] == "二改", v2
        assert v1["title"] == "v1" and v1["rationale"] == "r1", v1
        assert v1["evidence"] == ["n1"] and abs(v1["confidence"] - 0.5) < 1e-9, v1
        assert v1["note"] == "一改", v1
        assert v1["writer"] == "agent:x", v1

        # 正表 = 当前版（改过 title 后，历史里存的仍是改前的 title）
        cur = [x for x in (await c.get("/api/insights")).json()["items"] if x["id"] == iid][0]
        assert cur["title"] == "v3" and cur["revision"] == 3, cur
        assert cur["revised_by"] == "human", cur

        # 谱系：两次迭代各一条 revise 节点，理由逐条可查
        lin = (await c.get("/api/lineage", params={"source_ref": iid})).json()
        assert lin["total"] == 2, lin
        assert sorted(n["note"] for n in lin["items"]) == ["一改", "二改"], lin
        assert {n["node_type"] for n in lin["items"]} == {"revise"}, lin

        # 别人的历史不混进来
        other = (await c.post("/api/insights", json={
            "title": "另一条", "evidence": ["n1"], "writer": "human",
            "model": "m", "confidence": 0.5})).json()["id"]
        await c.post(f"/api/insights/{other}/revise", json={
            "note": "另一条的理由", "title": "另一条 v2", "by": "human"})
        assert (await c.get(f"/api/insights/{other}/revisions")).json()["total"] == 1
        assert (await c.get(f"/api/insights/{iid}/revisions")).json()["total"] == 2
        print("T53-REVISIONS-ORDER-OK")
        """
    )
    expect_ok(proc, "T53-REVISIONS-ORDER-OK")


def test_revise_rejects_locked_project_and_consumed_evidence():
    """回归护栏：加锁项目 → 409（解锁后恢复）；已消费纸条不得作为新依据 → 422。"""
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "T53 上锁"})).json()
        pid = proj["id"]
        nid = (await c.post("/api/notes", json={"content": "上锁前依据"})).json()["id"]
        iid = (await c.post("/api/insights", json={
            "title": "上锁项目建议", "evidence": [nid], "writer": "agent:x", "model": "m",
            "confidence": 0.5, "target_project_id": pid})).json()["id"]

        r = await c.patch(f"/api/projects/{pid}", json={"is_locked": True})
        assert r.status_code == 200 and r.json()["is_locked"] is True, r.text
        r = await c.post(f"/api/insights/{iid}/revise", json={
            "note": "改方向", "title": "新方向", "by": "human"})
        assert r.status_code == 409, r.text
        assert (await c.get(f"/api/insights/{iid}/revisions")).json()["total"] == 0

        # 解锁后恢复正常（锁是唯一总闸，不是永久禁令）
        r = await c.patch(f"/api/projects/{pid}", json={"is_locked": False})
        assert r.status_code == 200, r.text
        r = await c.post(f"/api/insights/{iid}/revise", json={
            "note": "可做了", "title": "新方向", "by": "human"})
        assert r.status_code == 200 and r.json()["changed"] is True, r.text
        assert r.json()["insight"]["revision"] == 2, r.text

        # 已消费纸条（被 dismissed 的建议独占引用 → 结算消费）不得再作新依据
        n2 = (await c.post("/api/notes", json={"content": "将被消费"})).json()["id"]
        tmp = (await c.post("/api/insights", json={
            "title": "独占该纸条", "evidence": [n2], "writer": "agent:x",
            "model": "m", "confidence": 0.5})).json()["id"]
        r = await c.post(f"/api/insights/{tmp}/dismiss", json={"by": "human"})
        assert r.status_code == 200, r.text
        d = (await c.get(f"/api/notes/{n2}")).json()
        assert d["consumed_at"] is not None, d

        before = (await c.get(f"/api/insights/{iid}/revisions")).json()["total"]
        r = await c.post(f"/api/insights/{iid}/revise", json={
            "note": "换依据", "evidence": [n2], "by": "human"})
        assert r.status_code == 422, r.text
        assert "note already consumed" in r.json()["detail"], r.text
        # note: 前缀形态同样拦得住（与 create 同一判据）
        r = await c.post(f"/api/insights/{iid}/revise", json={
            "note": "换依据", "evidence": ["note:" + n2], "by": "human"})
        assert r.status_code == 422, r.text
        assert (await c.get(f"/api/insights/{iid}/revisions")).json()["total"] == before
        print("T53-REVISE-GUARDS-OK")
        """
    )
    expect_ok(proc, "T53-REVISE-GUARDS-OK")
