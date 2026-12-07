"""T-52：纸条归属（note attribution）—— 迁移 + 判题端点 + PATCH 守护 + 回归护栏。

子进程隔离 harness（同 test_p3_insights.py / test_p1_taskboard.py 模式）：
database.py 在 import 时绑定进程级 engine，进程内复用会撞库锁；因此每个测试都在
子进程里跑，TRIDEA_DB_PATH 指向临时库 —— 绝不碰真实库 backend/tridea.db。

覆盖验收（规格 §5.2）：
1. 迁移 335 幂等（连跑两次 init_db 版本行数不变）+ notes 5 列存在；
2. POST /api/notes/judge 混合请求 → updated / skipped 各原因逐条对上；
3. items 空 / 超 200 → 422；非法 by → 422；
4. 成功写入后回读 5 个归属字段；
5. PATCH 已归属纸条：无 force → 409、force+非 human → 422、force+human → 200；
6. PATCH 归属不影响 embedding（embedding/status/content_hash 前后一致，回归护栏）；
7. GET /api/notes?unjudged=true 的 total 与库里 judged_by IS NULL 条数一致 + size 夹取到 200
   （判据是「判断过没有」而不是「有没有项目」—— 判为独立想法的纸条有 judged_by、无 project_id，
   不该再算未判，否则计数归不了零）。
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
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "t52.db")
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
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "t52.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str], marker: str):
    assert_ok(proc)
    assert marker in proc.stdout, f"missing {marker} in stdout:\n{proc.stdout}"


def test_migration_335_is_idempotent_and_adds_attribution_columns():
    """迁移 335：notes 补 5 列；连跑两次 init_db 不重复登记（幂等）。"""
    proc = run_script(
        """
        import sqlite3
        from app.database import DB_PATH

        T52_COLUMNS = {"project_id", "priority", "judge_confidence", "judged_by", "judged_at"}

        def snapshot():
            with sqlite3.connect(DB_PATH) as conn:
                rows = [r[0] for r in conn.execute(
                    "SELECT version FROM schema_migrations ORDER BY version")]
                cols = {r[1] for r in conn.execute("PRAGMA table_info(notes)")}
                idx = {r[1] for r in conn.execute("PRAGMA index_list(notes)")}
            return rows, cols, idx

        rows1, cols1, idx1 = snapshot()
        assert T52_COLUMNS <= cols1, sorted(cols1)
        # 只断言 335 已落库：精确版本列表由 test_database_migrations.py 统一断言
        # （此处写死“最新版 == 335”会在任何新迁移后误红 —— T-53 已踩过一次）
        assert 335 in rows1, rows1
        assert len(rows1) == len(set(rows1)), rows1  # 版本号无重复
        # 不加索引：新库/老库必须一致（迁移只能加列）
        assert not any("project_id" in name for name in idx1), idx1

        # 再跑一次 → 版本行数不变、列集合不变（幂等）
        await init_db()
        rows2, cols2, idx2 = snapshot()
        assert rows2 == rows1, (rows1, rows2)
        assert cols2 == cols1
        assert 335 in rows2

        # 老表 notes 走的是迁移而非 create_all：5 列确实由 ADD COLUMN 落库
        async with async_session() as db:
            from sqlalchemy import text
            got = await db.execute(text("SELECT COUNT(*) FROM notes"))
            assert got.scalar() == 0
        print("T52-MIGRATION-OK")
        """
    )
    expect_ok(proc, "T52-MIGRATION-OK")


def test_judge_batch_updated_and_skipped_reasons():
    """POST /api/notes/judge 混合请求：updated 与 skipped 五种原因逐条对上。"""
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "T52 Repo"})).json()
        pid = proj["id"]

        async def new_note(text):
            r = await c.post("/api/notes", json={"content": text})
            assert r.status_code == 201, r.text
            return r.json()["id"]

        ok_id = await new_note("待归属 A")
        inactive_id = await new_note("已软删 B")
        no_project_id = await new_note("项目不存在 C")
        low_conf_id = await new_note("低置信 D")
        assigned_id = await new_note("已归属 E")

        # 先给 E 落一次归属（judged_by 记 agent，供 already_assigned / 409 文案断言）
        r = await c.post("/api/notes/judge", json={
            "items": [{"note_id": assigned_id, "project_id": pid, "confidence": 0.9}],
            "by": "agent:hermes-patrol"})
        assert r.status_code == 200, r.text
        assert r.json()["updated"] == [assigned_id], r.text

        # 软删 B（DELETE = is_active False）
        r = await c.delete(f"/api/notes/{inactive_id}")
        assert r.status_code == 204, r.text

        r = await c.post("/api/notes/judge", json={"items": [
            {"note_id": ok_id, "project_id": pid, "priority": 1, "confidence": 0.9},
            {"note_id": "no-such-note-id", "project_id": pid, "confidence": 0.9},
            {"note_id": inactive_id, "project_id": pid, "confidence": 0.9},
            {"note_id": no_project_id, "project_id": "no-such-project", "confidence": 0.9},
            {"note_id": low_conf_id, "project_id": pid, "confidence": 0.5},
            {"note_id": assigned_id, "project_id": pid, "confidence": 0.9},
        ], "by": "agent:hermes-patrol"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["total"] == 6, body
        assert body["updated"] == [ok_id], body
        reasons = {s["note_id"]: s["reason"] for s in body["skipped"]}
        assert reasons == {
            "no-such-note-id": "not_found",
            inactive_id: "inactive",
            no_project_id: "project_not_found",
            low_conf_id: "low_confidence",
            assigned_id: "already_assigned",
        }, reasons
        assert len(body["skipped"]) == 5, body

        # 被跳过的纸条不得留下任何归属痕迹
        for nid in (inactive_id, no_project_id, low_conf_id):
            d = (await c.get(f"/api/notes/{nid}")).json()
            assert d["project_id"] is None and d["judged_by"] is None and d["judged_at"] is None, d
        # 已归属那条保持原结论不变
        d = (await c.get(f"/api/notes/{assigned_id}")).json()
        assert d["project_id"] == pid and d["judged_by"] == "agent:hermes-patrol", d
        print("T52-JUDGE-MIX-OK")
        """
    )
    expect_ok(proc, "T52-JUDGE-MIX-OK")


def test_judge_rejects_empty_oversized_and_bad_actor():
    """入口校验：items 空 / >200 → 422；by 非白名单 → 422；恰好 200 条放行。"""
    proc = run_http_script(
        """
        r = await c.post("/api/notes/judge", json={"items": [], "by": "human"})
        assert r.status_code == 422, r.text

        big = [{"note_id": f"ghost-{i}"} for i in range(201)]
        r = await c.post("/api/notes/judge", json={"items": big, "by": "human"})
        assert r.status_code == 422, r.text

        # 恰好 200 = 上限内：不因长度被拒，逐条 not_found 跳过
        r = await c.post("/api/notes/judge", json={"items": big[:200], "by": "human"})
        assert r.status_code == 200, r.text
        assert r.json()["total"] == 200 and r.json()["updated"] == [], r.text
        assert len(r.json()["skipped"]) == 200, r.text

        for bad in ("agent", "robot:1", "", "agent: "):
            r = await c.post("/api/notes/judge", json={"items": [{"note_id": "x"}], "by": bad})
            assert r.status_code == 422, (bad, r.text)

        # only_unassigned=False 时不因"已归属"跳过（其余判据仍生效）
        proj = (await c.post("/api/projects", json={"name": "覆盖"})).json()
        nid = (await c.post("/api/notes", json={"content": "可覆盖"})).json()["id"]
        r = await c.post("/api/notes/judge", json={"items": [
            {"note_id": nid, "project_id": proj["id"], "confidence": 0.9}], "by": "agent:a"})
        assert r.json()["updated"] == [nid], r.text
        r = await c.post("/api/notes/judge", json={"items": [
            {"note_id": nid, "project_id": proj["id"], "confidence": 0.9}],
            "by": "agent:a", "only_unassigned": False})
        assert r.json()["updated"] == [nid], r.text
        print("T52-JUDGE-VALIDATION-OK")
        """
    )
    expect_ok(proc, "T52-JUDGE-VALIDATION-OK")


def test_judge_writes_all_five_fields_and_reads_back():
    """成功写入后回读：project_id / priority / judge_confidence / judged_by / judged_at 全对。"""
    proc = run_http_script(
        """
        from datetime import datetime

        proj = (await c.post("/api/projects", json={"name": "回读"})).json()
        pid = proj["id"]
        nid = (await c.post("/api/notes", json={"content": "回读纸条"})).json()["id"]

        r = await c.post("/api/notes/judge", json={"items": [
            {"note_id": nid, "project_id": pid, "priority": 2, "confidence": 0.83}],
            "by": "agent:hermes-patrol"})
        assert r.status_code == 200, r.text
        assert r.json()["updated"] == [nid] and r.json()["skipped"] == [], r.text

        d = (await c.get(f"/api/notes/{nid}")).json()
        assert d["project_id"] == pid, d
        assert d["priority"] == 2, d
        assert abs(d["judge_confidence"] - 0.83) < 1e-9, d
        assert d["judged_by"] == "agent:hermes-patrol", d
        assert d["judged_at"] is not None, d
        delta = abs((datetime.utcnow() - datetime.fromisoformat(d["judged_at"])).total_seconds())
        assert delta < 300, d["judged_at"]  # 是本次写入（naive UTC）
        # 归属不碰 content / embedding 轨迹
        assert d["content"] == "回读纸条" and d["is_active"] is True, d

        # 列表端点同样回显归属字段
        listing = (await c.get("/api/notes")).json()
        row = [i for i in listing["items"] if i["id"] == nid][0]
        assert row["project_id"] == pid and row["judged_by"] == "agent:hermes-patrol", row

        # 各字段独立：只写 project_id 不自动补 priority / confidence
        nid2 = (await c.post("/api/notes", json={"content": "只归项目"})).json()["id"]
        r = await c.post("/api/notes/judge", json={"items": [
            {"note_id": nid2, "project_id": pid}], "by": "human"})
        assert r.json()["updated"] == [nid2], r.text
        d2 = (await c.get(f"/api/notes/{nid2}")).json()
        assert d2["project_id"] == pid, d2
        assert d2["priority"] is None and d2["judge_confidence"] is None, d2
        assert d2["judged_by"] == "human" and d2["judged_at"] is not None, d2

        # 只写 priority（人工、无置信度）：不被 0.75 阈值拦
        nid3 = (await c.post("/api/notes", json={"content": "只写优先级"})).json()["id"]
        r = await c.post("/api/notes/judge", json={"items": [
            {"note_id": nid3, "priority": 0}], "by": "human"})
        assert r.json()["updated"] == [nid3], r.text
        d3 = (await c.get(f"/api/notes/{nid3}")).json()
        assert d3["priority"] == 0 and d3["project_id"] is None, d3
        print("T52-JUDGE-FIELDS-OK")
        """
    )
    expect_ok(proc, "T52-JUDGE-FIELDS-OK")


def test_patch_attribution_requires_force_and_human():
    """PATCH 已归属纸条：无 force → 409；force+非 human → 422；force+human → 200。"""
    proc = run_http_script(
        """
        proj_a = (await c.post("/api/projects", json={"name": "A"})).json()
        proj_b = (await c.post("/api/projects", json={"name": "B"})).json()
        nid = (await c.post("/api/notes", json={"content": "已归属纸条"})).json()["id"]
        await c.post("/api/notes/judge", json={"items": [
            {"note_id": nid, "project_id": proj_a["id"], "priority": 1, "confidence": 0.9}],
            "by": "agent:hermes-patrol"})

        # 无 force 改 project_id → 409，detail 带现判定者
        r = await c.patch(f"/api/notes/{nid}", json={"project_id": proj_b["id"]})
        assert r.status_code == 409, r.text
        assert r.json()["detail"] == "纸条归属已由 agent:hermes-patrol 确定；改写需 force=true 且 judged_by=human", r.text

        # 无 force 改 priority → 同样 409
        r = await c.patch(f"/api/notes/{nid}", json={"priority": 3})
        assert r.status_code == 409, r.text

        # force + 非 human → 422
        r = await c.patch(f"/api/notes/{nid}", json={
            "project_id": proj_b["id"], "force": True, "judged_by": "agent:x"})
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == "force requires judged_by=human", r.text

        # force 但没带 judged_by → 422（force 必须配套 human）
        r = await c.patch(f"/api/notes/{nid}", json={
            "project_id": proj_b["id"], "force": True})
        assert r.status_code == 422, r.text

        # 校验全部前置：以上失败请求不得半途改库
        d = (await c.get(f"/api/notes/{nid}")).json()
        assert d["project_id"] == proj_a["id"] and d["priority"] == 1, d

        # force + human → 200 且值已改
        r = await c.patch(f"/api/notes/{nid}", json={
            "project_id": proj_b["id"], "priority": 0, "force": True, "judged_by": "human"})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["project_id"] == proj_b["id"] and d["priority"] == 0, d
        assert d["judged_by"] == "human" and d["judged_at"] is not None, d

        # 只写 judged_by（不改结论）→ 不触发 409
        r = await c.patch(f"/api/notes/{nid}", json={"judged_by": "human"})
        assert r.status_code == 200, r.text

        # 同一结论重复提交（值没变）不算改写 → 200（判据是值变而非键出现）
        r = await c.patch(f"/api/notes/{nid}", json={"project_id": proj_b["id"]})
        assert r.status_code == 200, r.text

        # 非法 priority / 非法 judged_by → 422
        r = await c.patch(f"/api/notes/{nid}", json={"priority": 9})
        assert r.status_code == 422, r.text
        r = await c.patch(f"/api/notes/{nid}", json={"judged_by": "nobody"})
        assert r.status_code == 422, r.text

        # 未归属纸条可以直接写归属（无需 force）
        plain = (await c.post("/api/notes", json={"content": "未归属纸条"})).json()["id"]
        r = await c.patch(f"/api/notes/{plain}", json={"project_id": proj_a["id"], "priority": 2})
        assert r.status_code == 200, r.text
        assert r.json()["project_id"] == proj_a["id"], r.text
        print("T52-PATCH-GUARD-OK")
        """
    )
    expect_ok(proc, "T52-PATCH-GUARD-OK")


def test_patch_attribution_does_not_touch_embedding():
    """回归护栏：PATCH 归属不得清 embedding / 派 embedding job。"""
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "护栏"})).json()
        pid = proj["id"]
        nid = (await c.post("/api/notes", json={"content": "embedding 护栏纸条"})).json()["id"]

        # 造一个"已算完"的 embedding 状态（走 API 需要外部 provider，直接落库等价）
        from app.database import async_session
        from app.models.note import Note
        from app.models.job import Job
        from sqlalchemy import select, func
        async with async_session() as db:
            note = await db.get(Note, nid)
            note.embedding = [0.1, 0.2, 0.3]
            note.embedding_status = "ready"
            note.embedding_content_hash = "hash-before-t52"
            await db.commit()

        before = (await c.get(f"/api/notes/{nid}")).json()
        r = await c.patch(f"/api/notes/{nid}", json={
            "project_id": pid, "priority": 2, "judge_confidence": 0.9, "judged_by": "agent:x"})
        assert r.status_code == 200, r.text
        after = (await c.get(f"/api/notes/{nid}")).json()

        assert before["embedding"] == [0.1, 0.2, 0.3], before
        assert after["embedding"] == before["embedding"], (before, after)
        assert after["embedding_status"] == "ready", after
        assert after["embedding_content_hash"] == "hash-before-t52", after
        assert after["embedding_error"] is None and after["embedding_error"] == before["embedding_error"], after
        # 归属确实写进去了（证明这次 PATCH 有效，不是被静默丢弃）
        assert after["project_id"] == pid and after["priority"] == 2, after

        # 没有新增 note_embedding job
        async with async_session() as db:
            n_jobs = await db.scalar(select(func.count()).select_from(Job)
                                     .where(Job.job_type == "note_embedding"))
        assert n_jobs == 0, n_jobs
        print("T52-EMBEDDING-GUARD-OK")
        """
    )
    expect_ok(proc, "T52-EMBEDDING-GUARD-OK")


def test_list_unjudged_total_and_size_clamped():
    """GET /api/notes?unjudged=true：total 与库里 project_id IS NULL 一致；size 夹取到 200。"""
    proc = run_http_script(
        """
        from datetime import datetime, timedelta
        from sqlalchemy import select, func
        from app.database import async_session
        from app.models.note import Note

        proj = (await c.post("/api/projects", json={"name": "分页"})).json()
        pid = proj["id"]

        base = datetime(2020, 1, 1)
        async with async_session() as db:
            # created_at 递增 → 分页顺序确定（避免同秒并列导致的跨页重复）
            db.add_all([Note(content=f"未归属 {i}", tags=[],
                             created_at=base + timedelta(minutes=i)) for i in range(205)])
            db.add_all([Note(content=f"已归属 {i}", tags=[], project_id=pid,
                             judged_by="agent:x", created_at=base) for i in range(5)])
            await db.commit()

        async with async_session() as db:
            actual = await db.scalar(select(func.count()).select_from(Note)
                                     .where(Note.project_id.is_(None)))

        r = await c.get("/api/notes", params={"unjudged": "true"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["total"] == 205, body["total"]
        assert body["total"] == actual, (body["total"], actual)
        assert len(body["items"]) == 50, len(body["items"])  # 默认 size
        assert all(i["project_id"] is None for i in body["items"]), body["items"][:1]

        # size 夹取：100000 → 200（此前不封顶，会一次返回全表）
        r = await c.get("/api/notes", params={"unjudged": "true", "size": 100000})
        assert r.status_code == 200, r.text
        assert len(r.json()["items"]) == 200, len(r.json()["items"])
        assert r.json()["total"] == 205, r.json()["total"]

        # project 过滤：total 与条目同条件（否则会出空页）
        r = await c.get("/api/notes", params={"project": pid})
        assert r.json()["total"] == 5 and len(r.json()["items"]) == 5, r.json()

        # 分页不重不漏
        pages = []
        for page in (1, 2, 3):
            r = await c.get("/api/notes", params={"unjudged": "true", "size": 100, "page": page})
            assert r.status_code == 200, r.text
            pages += [i["id"] for i in r.json()["items"]]
        assert len(pages) == 205 and len(set(pages)) == 205, (len(pages), len(set(pages)))

        # 全部归属后 unjudged total 归零（与库里一致）
        async with async_session() as db:
            for nid in pages:
                note = await db.get(Note, nid)
                note.project_id = pid
                note.judged_by = "human"
            await db.commit()
        r = await c.get("/api/notes", params={"unjudged": "true"})
        assert r.json()["total"] == 0, r.json()["total"]
        r = await c.get("/api/notes", params={"project": pid})
        assert r.json()["total"] == 210, r.json()["total"]
        print("T52-LIST-FILTER-OK")
        """
    )
    expect_ok(proc, "T52-LIST-FILTER-OK")

def test_judge_standalone_idea_without_project():
    """「判为独立想法」：不给项目也要能落库，落库后不再算未判，且受写入保护。

    动机：纸条里有一类是纯灵感（游戏点子、AI 方法论），根本不属于任何现有项目线。
    旧判据「有没有 project_id」会把它们永远留在未判里，NOTES_UNJUDGED 归不了零。
    """
    proc = run_http_script(
        """
        r = await c.post("/api/notes", json={"content": "独立想法：一个会自己长大的 agent"})
        nid = r.json()["id"]

        # 1) 缺省 project_id、只给 priority + confidence = 有效结论
        r = await c.post("/api/notes/judge", json={
            "items": [{"note_id": nid, "priority": 2, "confidence": 0.9}],
            "by": "agent:hermes-patrol"})
        assert r.status_code == 200 and r.json()["updated"] == [nid], r.text
        d = (await c.get(f"/api/notes/{nid}")).json()
        assert d["project_id"] is None, d
        assert d["priority"] == 2 and d["judged_by"] == "agent:hermes-patrol", d
        assert d["judged_at"] is not None, d

        # 2) 判过就不再算未判（判据 = judged_by，而不是 project_id）
        all_notes = (await c.get("/api/notes?size=200")).json()
        expect = sum(1 for x in all_notes["items"] if x.get("judged_by") is None)
        u = (await c.get("/api/notes?unjudged=true&size=200")).json()
        assert all(x["id"] != nid for x in u["items"]), u
        assert u["total"] == expect, (u["total"], expect)

        # 3) 重复判 → already_assigned，结论不被覆盖
        r = await c.post("/api/notes/judge", json={
            "items": [{"note_id": nid, "priority": 0, "confidence": 0.99}], "by": "agent:other"})
        assert r.json()["updated"] == [], r.text
        assert [s["reason"] for s in r.json()["skipped"]] == ["already_assigned"], r.text
        assert (await c.get(f"/api/notes/{nid}")).json()["priority"] == 2

        # 4) PATCH 守护：没有 project_id 的既有结论同样受保护（否则 agent 能反复改写）
        r = await c.patch(f"/api/notes/{nid}", json={"priority": 0})
        assert r.status_code == 409, r.text
        r = await c.patch(f"/api/notes/{nid}", json={"priority": 0, "force": True, "judged_by": "human"})
        assert r.status_code == 200 and r.json()["priority"] == 0, r.text

        # 5) 无项目也无优先级 = 没落下任何结论 → nothing_to_write，不写库
        nid2 = (await c.post("/api/notes", json={"content": "空结论"})).json()["id"]
        r = await c.post("/api/notes/judge", json={
            "items": [{"note_id": nid2, "confidence": 0.9}], "by": "agent:hermes-patrol"})
        assert r.json()["updated"] == [], r.text
        assert [s["reason"] for s in r.json()["skipped"]] == ["nothing_to_write"], r.text
        assert (await c.get(f"/api/notes/{nid2}")).json()["judged_by"] is None
        print("T52-STANDALONE-OK")
        """
    )
    expect_ok(proc, "T52-STANDALONE-OK")
