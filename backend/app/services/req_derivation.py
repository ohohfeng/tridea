"""需求台账派生数据同步服务（批次 1）—— 派生库 → 生产库 4 张派生表的唯一实现。

数据流：外部 warm-start 归并（`scripts/req_ledger_derived_view.py`，LLM 在 tridea 进程外）
       → 派生库 `X:\\Workspace\\tridea-data\\derived\\derived_view.sqlite3`
       → 本服务把「当前生效视图」搬进生产库 4 张派生表 → UI / `req derive` 读取。

三条纪律（与 B-mini 交付一致）：
1. **零 LLM**：本模块只做 SQLite 行搬运，不发起任何模型调用。
2. **只写 4 张派生表**：`requirement_entries` 等源表一个字节都不碰（同步前后行数自证）。
3. **幂等 + freshness 驱动**：派生库没有比生产更新的 run ⇒ `needs_sync=False`，零写入；
   同一 run 已同步过 ⇒ 跳过（`applied=0`）。

调度接入：`scheduler_loop` 节流调用 `enqueue_req_derivation_sync_if_due`（freshness 检查通过才
入队 `req_derivation_sync` job，dedup_key 防堆叠），`job_worker` 消费时执行 `handle_req_derivation_sync`。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.requirement_derivation import (
    RequirementDerivation,
    RequirementDerivationMember,
    RequirementDerivationProjectState,
    RequirementDerivationRun,
)
from app.models.requirement import RequirementEntry
from app.services.jobs import JobContext, create_job, register_job_handler

logger = logging.getLogger("tridea.req_derivation")

from app.config import default_data_dir
STORE_DIR = Path(os.environ.get("TRIDEA_REQ_STORE_DIR") or default_data_dir() / "derived")
STORE_DB_NAME = "derived_view.sqlite3"
DERIVATION_TABLES = (
    "requirement_derivation_runs",
    "requirement_derivations",
    "requirement_derivation_members",
    "requirement_derivation_project_state",
)


class SyncError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# 外部派生库只读装载
# ---------------------------------------------------------------------------


def _ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    con.execute("PRAGMA query_only=1")
    return con


def entry_digest(db_path: str | Path) -> tuple[str, int]:
    """源台账逐行 sha256（12 列，按 id 序）。只读；用于「同步不碰源表」自证。"""
    con = _ro(Path(db_path))
    h = hashlib.sha256()
    n = 0
    try:
        for row in con.execute(
            "SELECT id,project_id,r_id,verbatim,context,source,supersedes_id,status,"
            "status_note,occurred_at,created_at,updated_at FROM requirement_entries ORDER BY id"
        ):
            h.update(hashlib.sha256(repr(tuple(row)).encode()).hexdigest().encode())
            h.update(b"\n")
            n += 1
    finally:
        con.close()
    return h.hexdigest(), n


def store_db_path(store_dir: str | Path) -> Path:
    p = Path(store_dir)
    return p / STORE_DB_NAME if p.is_dir() else p


def load_store(store_dir: str | Path = STORE_DIR) -> dict[str, Any]:
    path = store_db_path(store_dir)
    if not path.exists():
        raise SyncError(f"派生库不存在：{path}")
    con = _ro(path)
    try:
        runs = {r[0]: dict(zip(("run_id", "started_at", "finished_at", "mode", "model", "db_rows",
                                "db_digest", "sends", "status", "payload_json"), r))
                for r in con.execute(
                    "SELECT run_id, started_at, finished_at, mode, model, db_rows, db_digest, "
                    "sends, status, payload_json FROM dv_runs")}
        states = [dict(zip(("project_id", "project", "last_max_entry_id", "last_run_id",
                            "updated_at"), r))
                  for r in con.execute(
                      "SELECT project_id, project, last_max_entry_id, last_run_id, updated_at "
                      "FROM dv_project_state")]
        groups: dict[tuple[str, str], list[dict]] = {}
        for r in con.execute(
                "SELECT group_key, run_id, project_id, project, claim, state, relation, flags, "
                "flag_reason, quote, quote_literal, confidence, n_members FROM dv_groups"):
            g = dict(zip(("group_key", "run_id", "project_id", "project", "claim", "state",
                          "relation", "flags", "flag_reason", "quote", "quote_literal",
                          "confidence", "n_members"), r))
            g["member_ids"] = sorted(m[0] for m in con.execute(
                "SELECT entry_id FROM dv_members WHERE group_key=? ORDER BY entry_id",
                (g["group_key"],)))
            groups.setdefault((g["run_id"], g["project_id"]), []).append(g)
        return {"path": str(path), "runs": runs, "states": states, "groups": groups}
    finally:
        con.close()


# ---------------------------------------------------------------------------
# freshness / 校验 / 同步（session 注入，引擎无关）
# ---------------------------------------------------------------------------


async def _check_membership(session: AsyncSession, state: dict,
                            groups: list[dict]) -> list[str]:
    errors: list[str] = []
    for g in groups:
        if g["n_members"] != len(g["member_ids"]):
            errors.append(f"{g['group_key']}: n_members={g['n_members']} "
                          f"!= ids={len(g['member_ids'])}")
        for eid in g["member_ids"]:
            row = (await session.execute(
                select(RequirementEntry.project_id)
                .where(RequirementEntry.id == eid))).scalar_one_or_none()
            if row is None:
                errors.append(f"{g['group_key']}: entry {eid} 不存在")
            elif row != state["project_id"]:
                errors.append(f"{g['group_key']}: entry {eid} 属于 {row}，"
                              f"不是 {state['project_id']}")
    return errors


async def needs_sync(session: AsyncSession, store_data: dict) -> tuple[bool, str]:
    """派生库是否比生产派生表新（或两边不一致）。纯读，不写。"""
    prod_states = {r[0]: (r[1], r[2]) for r in (await session.execute(
        select(RequirementDerivationProjectState.project_id,
               RequirementDerivationProjectState.last_run_id,
               RequirementDerivationProjectState.last_max_entry_id))).all()}
    prod_runs = {r[0] for r in (await session.execute(
        select(RequirementDerivationRun.run_id))).all()}
    for st in store_data["states"]:
        pid = st["project_id"]
        run_id = st["last_run_id"]
        if run_id and run_id not in prod_runs:
            return True, f"{st['project']}: 新 run {run_id} 未导入"
        cur = prod_states.get(pid)
        if cur is None:
            return True, f"{st['project']}: 生产无项目状态"
        if cur[0] != run_id or cur[1] != st["last_max_entry_id"]:
            return True, f"{st['project']}: 状态指针不一致（生产 {cur} / 派生库 " \
                          f"{(run_id, st['last_max_entry_id'])}）"
    if not store_data["states"]:
        return False, "派生库为空"
    return False, "up-to-date"


async def sync_from_store(session: AsyncSession, store_data: dict,
                          *, apply: bool = False) -> dict:
    """把派生库「当前生效视图」同步进 4 张派生表。apply=False 只出计划。"""
    errors: list[str] = []
    for state in store_data["states"]:
        groups = store_data["groups"].get((state["last_run_id"], state["project_id"]), [])
        errors.extend(await _check_membership(session, state, groups))
    if errors:
        raise SyncError("源派生数据不自洽：\n  " + "\n  ".join(errors[:20]))

    entries_before = (await session.execute(
        select(func.count(RequirementEntry.id)))).scalar_one()

    plan = []
    for state in store_data["states"]:
        run = store_data["runs"].get(state["last_run_id"])
        if run is None:
            raise SyncError(f"state {state['project_id']} 指向不存在的 run "
                            f"{state['last_run_id']}")
        groups = store_data["groups"].get((state["last_run_id"], state["project_id"]), [])
        have = (await session.execute(
            select(func.count(RequirementDerivation.id))
            .where(RequirementDerivation.project_id == state["project_id"])
            .where(RequirementDerivation.run_id == state["last_run_id"]))).scalar_one()
        plan.append({"project_id": state["project_id"], "project": state["project"],
                     "run_id": state["last_run_id"], "groups": len(groups),
                     "members": sum(len(g["member_ids"]) for g in groups),
                     "already": have == len(groups)})

    if not apply:
        return {"mode": "dry-run", "store": store_data["path"], "projects": plan,
                "source_rows": entries_before,
                "totals": {"projects": len(plan),
                           "groups": sum(p["groups"] for p in plan),
                           "members": sum(p["members"] for p in plan),
                           "already_applied": sum(1 for p in plan if p["already"])}}

    now = datetime.now(timezone.utc)  # updated_at 列是 DateTime，必须给对象而非字符串
    applied = 0
    for state, item in zip(store_data["states"], plan):
        if item["already"]:
            continue
        run = store_data["runs"][state["last_run_id"]]
        usage: dict = {}
        try:
            usage = (json.loads(run.get("payload_json") or "{}") or {}).get("usage") or {}
        except json.JSONDecodeError:
            usage = {}
        # 同一个 run 可覆盖多个项目（全量 run 的常态）：只在首次见到时插入，之后原地更新，
        # 否则第二项目 flush 撞 requirement_derivation_runs 主键（复核 2026-11-14 抓到）。
        run_row = await session.get(RequirementDerivationRun, run["run_id"])
        if run_row is None:
            session.add(RequirementDerivationRun(
                run_id=run["run_id"], started_at=run["started_at"],
                finished_at=run["finished_at"], mode=run["mode"] or "live",
                model=run["model"] or "", source_rows=int(run["db_rows"] or 0),
                source_digest=run["db_digest"] or "", sends=int(run["sends"] or 0),
                usage_json=json.dumps(usage, ensure_ascii=False),
                status=run["status"] or "COMPLETE"))
        else:
            run_row.sends = int(run["sends"] or 0)
            run_row.usage_json = json.dumps(usage, ensure_ascii=False)
            run_row.status = run["status"] or "COMPLETE"
        # 先删成员再删组（不依赖 SQLite PRAGMA foreign_keys 的 CASCADE 是否开启）
        old_ids = (await session.execute(
            select(RequirementDerivation.id)
            .where(RequirementDerivation.project_id == state["project_id"]))).scalars().all()
        if old_ids:
            await session.execute(delete(RequirementDerivationMember)
                                  .where(RequirementDerivationMember.derivation_id.in_(old_ids)))
            await session.execute(delete(RequirementDerivation)
                                  .where(RequirementDerivation.id.in_(old_ids)))
        for g in store_data["groups"][(state["last_run_id"], state["project_id"])]:
            row = RequirementDerivation(
                run_id=run["run_id"], project_id=state["project_id"],
                group_key=g["group_key"], claim=g["claim"] or "",
                state=g["state"] or "current", relation=g["relation"] or "standalone",
                flags=g["flags"] or "[]", flag_reason=g["flag_reason"], quote=g["quote"],
                quote_literal=g["quote_literal"], confidence=g["confidence"] or "certain",
                n_members=len(g["member_ids"]))
            session.add(row)
            await session.flush()
            for eid in g["member_ids"]:
                session.add(RequirementDerivationMember(derivation_id=row.id, entry_id=eid))
        st_row = await session.get(RequirementDerivationProjectState, state["project_id"])
        if st_row is None:
            st_row = RequirementDerivationProjectState(project_id=state["project_id"])
            session.add(st_row)
        st_row.project = state["project"]
        st_row.last_max_entry_id = int(state["last_max_entry_id"])
        st_row.last_run_id = state["last_run_id"]
        st_row.updated_at = now
        applied += 1
    # 项目被删除时的孤儿清理（SQLite 应用侧 FK 不默认启用，靠这里兜底）
    all_states = (await session.execute(
        select(RequirementDerivationProjectState))).scalars().all()
    proj_ids = {r[0] for r in (await session.execute(
        select(RequirementEntry.project_id).distinct())).all()}
    for st_row in all_states:
        if st_row.project_id not in proj_ids:
            await session.delete(st_row)
    stale_group_ids = (await session.execute(
        select(RequirementDerivation.id, RequirementDerivation.project_id))).all()
    orphan_ids = [gid for gid, pid in stale_group_ids if pid not in proj_ids]
    if orphan_ids:
        await session.execute(delete(RequirementDerivationMember)
                              .where(RequirementDerivationMember.derivation_id.in_(orphan_ids)))
        await session.execute(delete(RequirementDerivation)
                              .where(RequirementDerivation.id.in_(orphan_ids)))
    await session.commit()

    entries_after = (await session.execute(
        select(func.count(RequirementEntry.id)))).scalar_one()
    if entries_before != entries_after:
        raise SyncError("源台账行数在同步期间发生变化（requirement_entries 不该被本服务触碰）")
    return {"mode": "apply", "store": store_data["path"], "applied": applied,
            "source_rows": entries_after, "projects": plan,
            "totals": {"projects": len(plan),
                       "groups": sum(p["groups"] for p in plan),
                       "members": sum(p["members"] for p in plan)}}


async def verify_sync(session: AsyncSession, store_data: dict) -> dict:
    """只核对生产派生表与派生库是否一致（不写）。"""
    problems: list[str] = []
    summary = []
    for state in store_data["states"]:
        pid = state["project_id"]
        n_groups = (await session.execute(
            select(func.count(RequirementDerivation.id))
            .where(RequirementDerivation.project_id == pid))).scalar_one()
        expect = store_data["groups"].get((state["last_run_id"], pid), [])
        if n_groups != len(expect):
            problems.append(f"{pid}: 派生组 {n_groups} != 源 {len(expect)}")
        members = (await session.execute(
            select(func.count(func.distinct(RequirementDerivationMember.entry_id)))
            .select_from(RequirementDerivationMember)
            .join(RequirementDerivation,
                  RequirementDerivation.id == RequirementDerivationMember.derivation_id)
            .where(RequirementDerivation.project_id == pid))).scalar_one()
        expect_members = sum(len(g["member_ids"]) for g in expect)
        if members != expect_members:
            problems.append(f"{pid}: 成员 {members} != 源 {expect_members}")
        summary.append({"project": state["project"], "groups": n_groups, "members": members})
    return {"mode": "verify", "ok": not problems, "problems": problems,
            "store": store_data["path"], "projects": summary}


# ---------------------------------------------------------------------------
# job handler + 调度挂钩
# ---------------------------------------------------------------------------


async def handle_req_derivation_sync(ctx: JobContext, payload: dict) -> dict:
    """job_worker 消费入口：freshness 通过才真正同步；store 缺失 ⇒ 干净跳过（不进重试）。"""
    store_dir = payload.get("store_dir") or STORE_DIR
    path = store_db_path(store_dir)
    if not path.exists():
        return {"status": "skipped", "reason": f"store missing: {path}"}
    store_data = await asyncio.to_thread(load_store, store_dir)
    async with ctx.session_factory() as session:
        need, reason = await needs_sync(session, store_data)
        if not need:
            return {"status": "up-to-date", "reason": reason}
        result = await sync_from_store(session, store_data, apply=True)
        return {"status": "synced", "applied": result["applied"],
                "groups": result["totals"]["groups"],
                "members": result["totals"]["members"]}


def register_req_derivation_job_handlers() -> None:
    register_job_handler("req_derivation_sync", handle_req_derivation_sync)


# 调度节流状态（进程内；:120s 做一次 freshness 检查已足够实时）
_REQ_SYNC_CHECK_INTERVAL = 120.0
_req_sync_next_check = 0.0


def _req_derivation_sync_enabled() -> bool:
    flag = (os.environ.get("TRIDEA_REQ_DERIVATION_SYNC") or "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    if flag in ("1", "true", "yes", "on"):
        return True
    return False  # Public installs require an explicit opt-in before reading an external store.


async def enqueue_req_derivation_sync_if_due(db: AsyncSession) -> bool:
    """scheduler_loop 每 tick 调用；节流 + freshness 通过才入队。返回是否入队了 job。"""
    global _req_sync_next_check
    if not _req_derivation_sync_enabled():
        return False
    now = time.monotonic()
    if now < _req_sync_next_check:
        return False
    _req_sync_next_check = now + _REQ_SYNC_CHECK_INTERVAL
    if not store_db_path(STORE_DIR).exists():
        return False
    try:
        store_data = await asyncio.to_thread(load_store, STORE_DIR)
        need, reason = await needs_sync(db, store_data)
        if not need:
            return False
    except SyncError as exc:
        logger.warning("req derivation freshness check failed: %s", exc)
        return False
    await create_job(db, job_type="req_derivation_sync", payload={},
                     dedup_key="req_derivation_sync")
    logger.info("Scheduled req derivation sync queued (reason=%s)", reason)
    return True