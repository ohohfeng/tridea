"""处置预批准批次闭环（政策 A · 老板 2026-11-14 拍板「预批准批次制」，req 台账 581）。

卡 08bf3206：闸 1 从「AI 没有 delete 权限」改为「AI delete 须 location ∈ 开放批次」。

## 这套测试防的是什么

闸 1 是**不可逆物理动作**的授权面。变异后的失败模式全是危险的：

  · 摘掉批次成员判定   → 批外文件也能被 AI 删（授权面失控）
  · 摘掉耗尽/关闭判断  → 已收回的授权还在生效（关了还能删）
  · 摘掉执行器批次引用 → 伪造 payload 的 agent delete 直达磁盘
  · 闸 4/5 被批次误覆盖 → 终态文件/硬链接组被批内授权穿透

批次创建只允许 human actor（agent 422）；重复入批 409；导出与库逐字段一致
（含 content_text 既有截断口径）；queue 三桶补 caption/summary/origin_kind
粗筛辅助键（只展示不自动批）。

只写临时 DB 与临时目录（TRIDEA_DB_PATH / TRIDEA_FILE_SCAN_BASE）；
执行器的 delete 暂存目录在测试内 patch 到临时目录，不碰 X:/Workspace/_archive。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
API_FILE = BACKEND_ROOT / "app" / "api" / "files.py"
DISPOSE_FILE = BACKEND_ROOT / "app" / "services" / "file_dispose.py"
EXECUTOR_FILE = BACKEND_ROOT / "app" / "services" / "file_executor.py"
FRONTEND_FILE = REPO_ROOT / "frontend" / "src" / "pages" / "FilesPage.tsx"
PYTHON = sys.executable

PRELUDE = r'''
import asyncio, os, pathlib, sys, time, uuid, json
from datetime import datetime, timedelta
sys.path.insert(0, r'@@BACKEND@@')
import app.models  # noqa: F401
from app.database import init_db, async_session
from app.models.file_scan import (
    FileEntry, FileLocation, FileNote,
    DisposeApprovalBatch, DisposeApprovalBatchItem,
)
from app.models.work import WorkItem
from app.api import files as files_api
from app.services import file_executor as ex
from sqlalchemy import select
import httpx

BASE = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])
SENTINEL = "__SUBPROC_OK__"
NOW = time.time()
FRESH = NOW - 1 * 86400
OLD = NOW - 30 * 86400


def make_client():
    from app.main import app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def seed(session, *, rel, status="indexed", mtime=OLD, content=None,
               ext=".txt", origin_kind="user_file", matched_rule_id="rule-fixture",
               hardlink_group=None, category="文档", truncated=False,
               content_bytes=None, caption=None, summary=None):
    """造一条可处置的 location + **真实物理文件**（执行器闸 3 要现场 sha256 对账）。

    content 缺省时用 f"seed:{rel}" —— 每行内容唯一，sha256 唯一约束不撞。
    """
    text = content if content is not None else f"seed:{rel}"
    raw = text.encode("utf-8")
    import hashlib as _h
    sha = _h.sha256(raw).hexdigest()
    entry = FileEntry(
        sha256=sha, size=len(raw), ext=ext,
        category=category, content_text=text,
        content_bytes=content_bytes if content_bytes is not None else len(raw),
        truncated=truncated, is_text=True,
    )
    session.add(entry)
    await session.flush()
    loc = FileLocation(
        file_entry_id=entry.id, host_path=str(BASE / rel), rel_path=rel,
        size=entry.size, mtime=mtime,
        first_seen=datetime.utcnow() - timedelta(days=1),
        last_seen=datetime.utcnow(), status=status,
        origin_kind=origin_kind, matched_rule_id=matched_rule_id,
        hardlink_group=hardlink_group,
    )
    session.add(loc)
    await session.flush()
    if caption is not None or summary is not None:
        session.add(FileNote(file_location_id=loc.id, caption=caption, summary=summary))
    await session.flush()
    # 物理文件（executor 闸 3：现场 sha256 == 库记录；不一致会被拒）
    p = BASE / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw)
    return loc, entry


async def make_batch(c, ids, note="test batch", by="human", expect=200):
    r = await c.post("/api/files/approval-batches",
                     json={"location_ids": ids, "note": note, "by": by})
    assert r.status_code == expect, (expect, r.status_code, r.text[:400])
    return r
'''.replace("@@BACKEND@@", str(BACKEND_ROOT))


def run_script(body: str, *, shadow: Path | None = None) -> subprocess.CompletedProcess[str]:
    prelude = PRELUDE
    root_prefix = ""
    if shadow is not None:
        prelude = prelude.replace("sys.path.insert(0, r'", "sys.path.insert(1, r'", 1)
        root_prefix = "sys.path.insert(0, r'" + str(shadow) + "')\n"
    script = (
        "import asyncio, os, sys\n" + root_prefix + prelude
        + "\nasync def main():\n"
        + "    await init_db()\n"
        + textwrap.indent(bodyscript(body, strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    script = finalize(script)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-batch-"))
    base = tmp / "scanroot"
    base.mkdir()
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "batch.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(base)
    env["TRIDEA_HOST_PREFIX"] = ""      # 原生模式路径映射：temp 目录原样返回（file_executor 同款）
    env["PYTHONPATH"] = str(shadow or BACKEND_ROOT) + os.pathsep + str(BACKEND_ROOT)
    env["PATH"] = env.get("PATH") or r"C:\Windows\System32;C:\Windows"
    env["USERPROFILE"] = env.get("USERPROFILE") or ('C:' + '\\Users\\example')
    env["LOCALAPPDATA"] = env.get("LOCALAPPDATA") or ('C:' + '\\Users\\example\\AppData\\Local')
    env.pop("TRIDEA_TOKEN", None)
    try:
        return subprocess.run(
            [PYTHON, "-c", script], capture_output=True, text=True, env=env,
            cwd=str(BACKEND_ROOT), timeout=300,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── 批次创建 / 列表 ───────────────────────────────────────────────────────

def test_01_create_batch_human_ok_records_approver_and_members():
    """① 人工建批：记录批准人/时间/文件集；列表带进度四数。"""
    body = r'''
async with async_session() as s:
    loc1, _ = await seed(s, rel="b1-a.txt")
    loc2, _ = await seed(s, rel="b1-b.txt")
    await s.commit()
async with make_client() as c:
    r = await make_batch(c, [loc1.id, loc2.id], note="清理临时日志")
    v = r.json()
    print("BATCH_VIEW", json.dumps(v, ensure_ascii=False))
    assert v["status"] == "open" and v["created_by"] == "human", v
    assert v["note"] == "清理临时日志", v
    assert v["created_at"], v
    assert v["total"] == 2 and v["remaining"] == 2, v
    assert v["approved"] == 0 and v["processed"] == 0, v
    lst = (await c.get("/api/files/approval-batches")).json()
    assert lst["total"] == 1 and lst["open_count"] == 1, lst
    assert lst["items"][0]["id"] == v["id"], lst
# 批准人/时间/文件集落库可查
async with async_session() as s:
    b = (await s.execute(select(DisposeApprovalBatch))).scalars().one()
    members = (await s.execute(select(DisposeApprovalBatchItem))).scalars().all()
    assert b.created_by == "human" and b.created_at is not None, b
    assert {m.location_id for m in members} == {loc1.id, loc2.id}, members
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="create batch human ok")


def test_02_agent_cannot_create_and_bad_inputs_rejected():
    """agent 建批 422；空 ids / unknown id / 请求内重复 / 硬终态成员 全部 422。"""
    body = r'''
async with async_session() as s:
    loc_ok, _ = await seed(s, rel="b2-ok.txt")
    loc_term, _ = await seed(s, rel="b2-term.txt", status="executed")
    await s.commit()
async with make_client() as c:
    r = await make_batch(c, [loc_ok.id], by="agent:sneaky", expect=422)
    assert r.json()["detail"]["error"] == "agent_forbidden", r.json()
    r = await make_batch(c, [], expect=422)
    assert r.json()["detail"]["error"] == "location_ids_required", r.json()
    r = await make_batch(c, ["nope-nope"], expect=422)
    assert r.json()["detail"]["error"] == "unknown_locations", r.json()
    r = await make_batch(c, [loc_ok.id, loc_ok.id], expect=422)
    assert r.json()["detail"]["error"] == "duplicate_ids", r.json()
    r = await make_batch(c, [loc_term.id], expect=422)
    assert r.json()["detail"]["error"] == "invalid_members", r.json()
    # 一条都没建成
    n = (await c.get("/api/files/approval-batches")).json()["total"]
    assert n == 0, n
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="agent create forbidden + input gates")


def test_03_duplicate_in_open_batch_is_409():
    """同一 location 同时只能在一个开放批次里：重复入批 409 + 批次引用。"""
    body = r'''
async with async_session() as s:
    l1, _ = await seed(s, rel="b3-a.txt")
    l2, _ = await seed(s, rel="b3-b.txt")
    await s.commit()
async with make_client() as c:
    b1 = (await make_batch(c, [l1.id], note="first")).json()
    r = await make_batch(c, [l2.id, l1.id], note="second", expect=409)
    d = r.json()["detail"]
    assert d["error"] == "already_in_open_batch", d
    assert d["location_id"] == l1.id and d["batch_id"] == b1["id"], d
    # 耗尽的旧批次不阻挡重新入批：单成员批删完即耗尽，再建新批成功
    b2 = (await make_batch(c, [l2.id], note="will exhaust")).json()
    r = await c.post(f"/api/files/{l2.id}/decide",
                     json={"action": "delete", "by": "agent:x", "reason": "d2"})
    assert r.status_code == 200, r.text
    lst = (await c.get("/api/files/approval-batches")).json()
    by_id = {x["id"]: x for x in lst["items"]}
    assert by_id[b2["id"]]["status"] == "exhausted", by_id
    r = await make_batch(c, [l2.id], note="re-batch after exhaust")
    assert r.status_code == 200, r.text
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="duplicate in open batch 409")


# ── 闸 1 新语义：批外 422 / 批内放行 + 执行器真执行 ───────────────────────

def test_04_agent_delete_outside_batch_422():
    """批外 agent delete 一律 422 not_in_approval_batch（闸 1 最先拦）。"""
    body = r'''
async with async_session() as s:
    l1, _ = await seed(s, rel="b4-known.txt")                       # 来源清楚、已逾期
    l2, _ = await seed(s, rel="b4-unknown.txt",
                       origin_kind="unknown", matched_rule_id=None,
                       mtime=FRESH)                                  # unknown + 未逾期
    await s.commit()
async with make_client() as c:
    r = await c.post(f"/api/files/{l1.id}/decide",
                     json={"action": "delete", "by": "agent:x", "reason": "no batch"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "not_in_approval_batch", r.json()
    # 闸 1 最先拦：unknown + 未期期的批外文件也先报「不在批次」，不再漏出旧错误码
    r = await c.post(f"/api/files/{l2.id}/decide",
                     json={"action": "delete", "by": "agent:x", "reason": "no batch"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "not_in_approval_batch", r.json()
    # 文件原封不动
    async with async_session() as s:
        for lid in (l1.id, l2.id):
            loc = (await s.execute(select(FileLocation).where(FileLocation.id == lid))).scalar_one()
            assert loc.status == "indexed" and loc.decision is None, loc
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="agent delete outside batch 422")


def test_05_agent_delete_in_batch_enqueues_and_executor_executes():
    """批内 agent delete 放行（闸 2/3 被人工预批准覆盖），执行器真的把文件挪进暂存区。"""
    body = r'''
async with async_session() as s:
    loc, entry = await seed(s, rel="exec-me.txt", mtime=FRESH,
                            origin_kind="unknown", matched_rule_id=None,
                            content="stage me for delete")
    fresh_known, _ = await seed(s, rel="fresh-member.txt", mtime=FRESH)  # 来源清楚、未逾期
    await s.commit()
    loc_id = loc.id
async with make_client() as c:
    b = (await make_batch(c, [loc_id, fresh_known.id], note="human pre-approved")).json()
    # 批次只授权 delete：批内成员的 agent archive/keep 仍被闸 2/3 拦（顺序：先闸 2 后闸 3）
    r = await c.post(f"/api/files/{loc_id}/decide",
                     json={"action": "archive", "by": "agent:x", "reason": "not delete"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "unknown_origin", r.text
    r = await c.post(f"/api/files/{loc_id}/decide",
                     json={"action": "keep", "by": "agent:x", "reason": "not delete"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "unknown_origin", r.text
    r = await c.post(f"/api/files/{fresh_known.id}/decide",
                     json={"action": "archive", "by": "agent:x", "reason": "not delete"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "awaiting_human", r.text
    # 批内 agent delete：unknown 来源 + 未逾期都放行 —— 依据是人工预批准
    r = await c.post(f"/api/files/{loc_id}/decide",
                     json={"action": "delete", "by": "agent:ext-ai", "reason": "外置 AI 逐文件分析后决定删"})
    assert r.status_code == 200, r.text
    v = r.json()
    assert v["status"] == "approved" and v["queued"] is True and v["work_id"], v
    wid = v["work_id"]
    lst = (await c.get("/api/files/approval-batches")).json()
    row = next(x for x in lst["items"] if x["id"] == b["id"])
    assert row["approved"] == 1 and row["remaining"] == 1 and row["status"] == "open", row
# work_item 必须带批次引用（执行器闸 6 的放行依据 + 审计）
async with async_session() as s:
    item = await s.get(WorkItem, wid)
    assert item.payload.get("approval_batch_id") == b["id"], item.payload
    assert item.payload.get("by") == "agent:ext-ai", item.payload
# 执行器（delete 暂存目录 patch 到临时目录，不碰 X:/Workspace/_archive）
stage = BASE / "_pending_stage"
ex.PENDING_DELETE_DIR = str(stage)
stats = await ex.run_once()
print("EXEC_STATS", stats)
assert stats["ok"] == 1 and stats["rejected"] == 0, stats
src = pathlib.Path(str(BASE / "exec-me.txt"))
assert not src.exists(), "source must be gone after staged delete"
staged = list(stage.glob("*"))
assert len(staged) == 1 and staged[0].name.startswith("exec-me"), staged
async with async_session() as s:
    loc = await s.get(FileLocation, loc_id)
    assert loc.status == "executed", loc
    item = await s.get(WorkItem, wid)
    assert item.status == "done", item
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="in-batch delete + executor executes")


def test_06_batch_exhausted_blocks_further_agent_delete():
    """批次耗尽：成员全部处理完 → exhausted；再删 ⇒ 422 batch_exhausted。"""
    body = r'''
async with async_session() as s:
    la, _ = await seed(s, rel="b6-a.txt")
    lb, _ = await seed(s, rel="b6-b.txt")
    await s.commit()
async with make_client() as c:
    b = (await make_batch(c, [la.id, lb.id])).json()
    r = await c.post(f"/api/files/{la.id}/decide",
                     json={"action": "delete", "by": "agent:x", "reason": "d1"})
    assert r.status_code == 200, r.text
    lst = (await c.get("/api/files/approval-batches")).json()
    row = next(x for x in lst["items"] if x["id"] == b["id"])
    assert row["status"] == "open" and row["approved"] == 1 and row["remaining"] == 1, row
    r = await c.post(f"/api/files/{lb.id}/decide",
                     json={"action": "delete", "by": "agent:x", "reason": "d2"})
    assert r.status_code == 200, r.text
    lst = (await c.get("/api/files/approval-batches")).json()
    row = next(x for x in lst["items"] if x["id"] == b["id"])
    assert row["status"] == "exhausted" and row["remaining"] == 0, row
    # 耗尽后：对成员再次 agent delete ⇒ 422 batch_exhausted（授权已收回）
    r = await c.post(f"/api/files/{la.id}/decide",
                     json={"action": "delete", "by": "agent:x", "reason": "again"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "batch_exhausted", r.json()
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="batch exhausted 422")


def test_07_human_close_blocks_remaining_but_not_inflight():
    """人工关闭：剩余成员立即 422 batch_closed；已批准在途 work_item 照常执行。"""
    body = r'''
async with async_session() as s:
    la, _ = await seed(s, rel="b7-a.txt")
    lb, _ = await seed(s, rel="b7-b.txt")
    await s.commit()
async with make_client() as c:
    b = (await make_batch(c, [la.id, lb.id])).json()
    r = await c.post(f"/api/files/{la.id}/decide",
                     json={"action": "delete", "by": "agent:x", "reason": "d1"})
    assert r.status_code == 200, r.text
    wid = r.json()["work_id"]
    # agent 关闭 → 422
    r = await c.post(f"/api/files/approval-batches/{b['id']}/close",
                     json={"by": "agent:x"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "agent_forbidden", r.text
    # human 关闭 → closed
    r = await c.post(f"/api/files/approval-batches/{b['id']}/close",
                     json={"by": "human", "note": "改主意了"})
    assert r.status_code == 200, r.text
    v = r.json()
    assert v["status"] == "closed" and v["closed_by"] == "human" and v["closed_at"], v
    # 重复关闭 → 409
    r = await c.post(f"/api/files/approval-batches/{b['id']}/close", json={"by": "human"})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "already_closed", r.text
    # 关闭后剩余成员的 agent delete ⇒ 422 batch_closed
    r = await c.post(f"/api/files/{lb.id}/decide",
                     json={"action": "delete", "by": "agent:x", "reason": "after close"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "batch_closed", r.json()
# 已批准在途的 work_item 不受关闭影响（关闭不撤回已批准授权）
async with async_session() as s:
    item = await s.get(WorkItem, wid)
    assert item.status == "pending", item
ex.PENDING_DELETE_DIR = str(BASE / "_stage7")
stats = await ex.run_once()
assert stats["ok"] == 1, stats
async with async_session() as s:
    item = await s.get(WorkItem, wid)
    assert item.status == "done", item
    loc = await s.get(FileLocation, la.id)
    assert loc.status == "executed", loc
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="human close semantics")


def test_08_human_delete_unchanged_everywhere():
    """human delete 全程不变：无批次可删、unknown 闸照拦、≤7d 不拦人工、payload 无批次引用。"""
    body = r'''
async with async_session() as s:
    h1, _ = await seed(s, rel="b8-known.txt")                       # 逾期 + 来源清楚
    h2, _ = await seed(s, rel="b8-unknown.txt",
                       origin_kind="unknown", matched_rule_id=None)  # unknown（人工也拦）
    h3, _ = await seed(s, rel="b8-fresh.txt", mtime=FRESH)          # 未逾期（闸 3 只拦 agent）
    await s.commit()
async with make_client() as c:
    b = (await make_batch(c, [h3.id])).json()
    r = await c.post(f"/api/files/{h1.id}/decide",
                     json={"action": "delete", "by": "human", "reason": "人工删"})
    assert r.status_code == 200 and r.json()["queued"] is True, r.text
    r = await c.post(f"/api/files/{h2.id}/decide",
                     json={"action": "delete", "by": "human", "reason": "人工删 unknown"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "unknown_origin", r.text
    r = await c.post(f"/api/files/{h3.id}/decide",
                     json={"action": "delete", "by": "human", "reason": "批内人工删"})
    assert r.status_code == 200, r.text
# human delete 的 payload 不带批次引用（旧语义逐字不变）
async with async_session() as s:
    items = (await s.execute(select(WorkItem).where(WorkItem.work_type == "file_delete"))).scalars().all()
    assert len(items) == 2, items
    for it in items:
        assert it.payload.get("by") == "human", it.payload
        assert "approval_batch_id" not in it.payload, it.payload
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="human delete unchanged")


def test_09_gates_4_and_5_still_block_inside_batch():
    """批次不覆盖闸 4（终态）/闸 5（硬链接组）：批内成员照样被拦。"""
    body = r'''
async with async_session() as s:
    l4, _ = await seed(s, rel="b9-terminal.txt")
    l5a, _ = await seed(s, rel="b9-h1.txt", hardlink_group="g1")
    l5b, _ = await seed(s, rel="b9-h2.txt", hardlink_group="g1")
    await s.commit()
async with make_client() as c:
    b = (await make_batch(c, [l4.id, l5a.id])).json()
    # 成员事后变终态（执行器已跑过）→ agent delete ⇒ 409 terminal_state（API 闸）
    async with async_session() as s:
        loc = await s.get(FileLocation, l4.id)
        loc.status = "executed"
        await s.commit()
    r = await c.post(f"/api/files/{l4.id}/decide",
                     json={"action": "delete", "by": "agent:x", "reason": "gate4"})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "terminal_state", r.text
    # 硬链接组内还有别的行 → 闸 5 拦（precheck_with_db，422 hardlink_group_shared）
    r = await c.post(f"/api/files/{l5a.id}/decide",
                     json={"action": "delete", "by": "agent:x", "reason": "gate5"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "hardlink_group_shared", r.json()
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="gates 4/5 still block in batch")


def test_10_export_matches_db_including_truncation():
    """导出上下文包与库一致（含既有 content_text 截断口径）；已处理完成员不出包。"""
    body = r'''
async with async_session() as s:
    l1, _ = await seed(s, rel="exp1.txt", content="hello world")            # 11B 不截断
    l2, _ = await seed(s, rel="exp2.png", ext=".png", category="图片",
                       content="A" * 100, truncated=True, content_bytes=999999,
                       caption="图注X", summary="摘要Y")
    l3, _ = await seed(s, rel="exp3.txt", content="to be kept")
    await s.commit()
async with make_client() as c:
    b = (await make_batch(c, [l1.id, l2.id, l3.id], note="export batch")).json()
    r = await c.post(f"/api/files/{l3.id}/decide",
                     json={"action": "keep", "by": "human", "reason": "留下"})
    assert r.status_code == 200, r.text
    r = await c.get(f"/api/files/approval-batches/{b['id']}/export")
    assert r.status_code == 200, r.text
    d = r.json()
    print("EXPORT_META", json.dumps(d["batch"], ensure_ascii=False))
    assert d["batch"]["status"] == "open" and d["batch"]["remaining"] == 2, d["batch"]
    ids = {it["location_id"] for it in d["items"]}
    assert ids == {l1.id, l2.id}, ids          # 已处理完（kept）成员不出包
    it2 = next(it for it in d["items"] if it["location_id"] == l2.id)
    assert it2["content_text"] == "A" * 100, len(it2["content_text"])
    assert it2["content_truncated"] is True and it2["content_bytes"] == 999999, it2
    assert it2["caption"] == "图注X" and it2["caption_model"] is None, it2
    assert it2["summary"] == "摘要Y", it2
    assert it2["origin_kind"] == "user_file" and it2["category"] == "图片", it2
    it1 = next(it for it in d["items"] if it["location_id"] == l1.id)
    assert it1["content_text"] == "hello world", it1
    assert it1["content_truncated"] is False and it1["content_bytes"] == 11, it1
    assert it1["caption"] is None and it1["summary"] is None, it1
    for it in d["items"]:
        assert it["external_decision"] == {"action": None, "reason": None, "decided_by": None}, it
        assert it["host_path"] and it["content_age_days"] is not None, it
    # 与库逐字段一致（两条独立路径验同一事实）
    async with async_session() as s:
        e2 = await s.get(FileEntry, l2.file_entry_id)
    assert it2["size"] == e2.size and it2["content_text"] == e2.content_text, it2
    # 未知批次 404
    r = await c.get("/api/files/approval-batches/nope/export")
    assert r.status_code == 404, r.text
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="export matches db")


def test_11_decide_with_explicit_batch_reference():
    """body 带 approval_batch_id：匹配放行；不存在 422 batch_not_found；不含本条 422 not_in_approval_batch。"""
    body = r'''
async with async_session() as s:
    l1, _ = await seed(s, rel="b11-in.txt")
    l2, _ = await seed(s, rel="b11-out.txt")
    await s.commit()
async with make_client() as c:
    b = (await make_batch(c, [l1.id])).json()
    r = await c.post(f"/api/files/{l2.id}/decide",
                     json={"action": "delete", "by": "agent:x",
                           "approval_batch_id": b["id"], "reason": "ref mismatch"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "not_in_approval_batch", r.json()
    r = await c.post(f"/api/files/{l1.id}/decide",
                     json={"action": "delete", "by": "agent:x",
                           "approval_batch_id": "no-such-batch", "reason": "bad ref"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "batch_not_found", r.json()
    r = await c.post(f"/api/files/{l1.id}/decide",
                     json={"action": "delete", "by": "agent:x",
                           "approval_batch_id": b["id"], "reason": "explicit ref"})
    assert r.status_code == 200, r.text
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="explicit batch reference")


def test_12_queue_rows_carry_screening_hints():
    """/queue 三桶样例行 additive 补 origin_kind/caption/summary（只展示不自动批）。"""
    body = r'''
async with async_session() as s:
    l1, _ = await seed(s, rel="hint1.txt", origin_kind="build_artifact",
                       caption="构建产物图注", summary="构建摘要")
    l2, _ = await seed(s, rel="hint2.txt")   # 无 note
    await s.commit()
async with make_client() as c:
    r = await c.get("/api/files/queue", params={"limit": 50})
    assert r.status_code == 200, r.text
    rows = [x for b in r.json()["buckets"].values() for x in b]
    by_id = {x["id"]: x for x in rows}
    assert by_id[l1.id]["origin_kind"] == "build_artifact", by_id[l1.id]
    assert by_id[l1.id]["caption"] == "构建产物图注", by_id[l1.id]
    assert by_id[l1.id]["summary"] == "构建摘要", by_id[l1.id]
    assert by_id[l2.id]["caption"] is None and by_id[l2.id]["summary"] is None, by_id[l2.id]
    assert by_id[l2.id]["origin_kind"] == "user_file", by_id[l2.id]
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="queue screening hints")


def test_13_frontend_wiring_and_no_autobatch():
    """前端接线（源码级，DOM 复跑由独立复核完成）：建批按钮/进度/导出/409 文案/tooltip。"""
    src = FRONTEND_FILE.read_text(encoding="utf-8")
    for needle in (
        "创建处置批次",                    # 建批按钮
        "导出上下文包",                    # 导出按钮
        "data-approval-batch-frame",       # 批次面板 DOM 钩子
        "data-batch-create",               # 建批按钮 DOM 钩子
        "data-batch-create-error",         # 409/422 错误就地显示钩子
        "already_in_open_batch",           # 409 文案判别
        "approval-batches",                # API 接线
        "data-batch-status",               # 进度徽标钩子
        "data-batch-remaining",            # 剩余数钩子
        "data-queue-batch-check",          # 行勾选框钩子
        "人工预批准是唯一授权面",           # tooltip 新口径（不再说「未经 LLM 分析」）
    ):
        assert needle in src, f"FilesPage.tsx missing {needle!r}"
    assert "未经 LLM 分析" not in src, "过时 tooltip 文案必须移除（卡 08bf3206 §5）"
    # 只展示不自动批：勾选视图直接消费 caption/summary，不新增 LLM 调用面
    # （"vision'" / "'vision" 是调用形态的字面量；既有文案里的 /vision 是说明文字，不算）
    assert "vision_one" not in src and "vision'" not in src and "'vision" not in src, \
        "勾选视图不得触发 LLM 调用"
    print("BATCH_UI_WIRING_OK (in-process)")


# ── 变异自检（≥2 锚点）：摘掉关键判定 ⇒ 对应断言必须红 ────────────────────

def _mutation(src_file: Path, old: str, new: str, *, label: str, body: str, expect: str) -> None:
    """把影子树里的实现改坏；对应断言必须红。活树零写入（test_file_queue_r2 同款机制）。"""
    shadow_root = Path(tempfile.mkdtemp(prefix="tridea-batch-mut-"))
    shadow = shadow_root / "shadow"
    shadow.mkdir()
    shutil.copytree(BACKEND_ROOT / "app", shadow / "app",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    target = shadow / src_file.relative_to(BACKEND_ROOT)
    src = target.read_text(encoding="utf-8")
    count = src.count(old)
    if count != 1:
        shutil.rmtree(shadow_root, ignore_errors=True)
        raise AssertionError(f"{label}: expected exactly 1 occurrence, got {count}")
    mutated = src.replace(old, new)
    compile(mutated, f"<mutation:{label}>", "exec")
    target.write_text(mutated, encoding="utf-8")
    try:
        proc = run_script(body, shadow=shadow)
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode == 0:
            raise AssertionError(f"{label}: mutation stayed GREEN (fake assertion)\n{out[-1800:]}")
        if expect not in out:
            raise AssertionError(f"{label}: expected marker {expect!r} not found\n{out[-1800:]}")
        print(f"MUTATION_RED[{label}] rc={proc.returncode} marker={expect!r}")
    finally:
        shutil.rmtree(shadow_root, ignore_errors=True)


def test_m1_remove_batch_membership_gate_must_fail():
    """变异锚 1（闸 1 成员判定）：反查不再按 location 过滤 → 批外文件蹭到别人的批次 ⇒ 422 断言红。

    （注：只摘 API 层判定会被服务层 precheck 的二值复判兜住 —— 纵深防御生效，
    所以变异锚选在成员关系判定的单一真源 resolve_agent_delete_batch 上。）
    """
    _mutation(
        DISPOSE_FILE,
        "        .where(DisposeApprovalBatchItem.location_id == location_id)\n"
        "        .order_by(DisposeApprovalBatch.created_at.desc(), DisposeApprovalBatch.id)",
        "        .order_by(DisposeApprovalBatch.created_at.desc(), DisposeApprovalBatch.id)",
        label="decide_membership_gate_off",
        body=r'''
async with async_session() as s:
    l1, _ = await seed(s, rel="m1-outside.txt")   # 不在任何批次里
    l2, _ = await seed(s, rel="m1-inside.txt")
    await s.commit()
async with make_client() as c:
    await make_batch(c, [l2.id], note="someone else's batch")
    r = await c.post(f"/api/files/{l1.id}/decide",
                     json={"action": "delete", "by": "agent:x", "reason": "no batch"})
    print("M1_STATUS", r.status_code)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "not_in_approval_batch", r.json()
print(SENTINEL)
''',
        expect="M1_STATUS 200",   # 变异后批外 agent delete 蹭到批次变 200 —— 这就是红态本身
    )


def test_m2_remove_exhausted_status_judgment_must_fail():
    """变异锚 2（耗尽判断）：批次状态不再参与判定 → 耗尽批次继续放行 ⇒ 422 断言红。"""
    _mutation(
        DISPOSE_FILE,
        "    for batch in rows:\n"
        "        if batch.status != BATCH_OPEN:",
        "    for batch in rows:\n"
        "        if False:  # mutation: exhausted/closed judgment removed",
        label="exhausted_judgment_off",
        body=r'''
async with async_session() as s:
    la, _ = await seed(s, rel="m2-a.txt")
    lb, _ = await seed(s, rel="m2-b.txt")
    await s.commit()
async with make_client() as c:
    b = (await make_batch(c, [la.id, lb.id])).json()
    await c.post(f"/api/files/{la.id}/decide",
                 json={"action": "delete", "by": "agent:x", "reason": "d1"})
    await c.post(f"/api/files/{lb.id}/decide",
                 json={"action": "delete", "by": "agent:x", "reason": "d2"})   # → exhausted
    r = await c.post(f"/api/files/{la.id}/decide",
                     json={"action": "delete", "by": "agent:x", "reason": "again"})
    print("M2_STATUS", r.status_code)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "batch_exhausted", r.json()
print(SENTINEL)
''',
        expect="M2_STATUS 200",   # 变异后耗尽批次继续放行 —— 红态本身
    )


def test_m3_remove_executor_batch_ref_gate_must_fail():
    """变异锚 3（执行器闸 6）：payload 批次引用不再校验 → 伪造 agent delete 直达磁盘 ⇒ 红锚。"""
    _mutation(
        EXECUTOR_FILE,
        "        if by.startswith(\"agent:\"):\n"
        "            if not agent_delete_batch_ok:",
        "        if by.startswith(\"agent:\"):\n"
        "            if False:  # mutation: executor batch ref gate removed",
        label="executor_batch_ref_off",
        body=r'''
async with async_session() as s:
    loc, _ = await seed(s, rel="m3.txt")
    await s.commit()
    item = WorkItem(
        work_type="file_delete", target_type="file_location", target_id=loc.id,
        status="pending",
        payload={"action": "delete", "host_path": loc.host_path, "by": "agent:sneaky"},
    )
    s.add(item); await s.commit()
ex.PENDING_DELETE_DIR = str(BASE / "_m3stage")
stats = await ex.run_once()
print("M3_STATS", stats)
assert stats["ok"] == 0 and "delete_requires_human" in stats["reasons"], stats
assert pathlib.Path(str(BASE / "m3.txt")).exists(), "file must survive"
print(SENTINEL)
''',
        expect="M3_STATS",
    )
