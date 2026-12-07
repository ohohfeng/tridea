"""req-ledger 需求真源台账 API（卡 40175b4c / 规格 `docs/req-ledger-module-design.md` §3）。

四个端点，写通道**只有两个**（INSERT 与 status 变更）：
- POST /api/projects/{pid}/requirements        追加一条（INSERT-only，无 UPDATE/DELETE 语义）
- GET  /api/projects/{pid}/requirements        查询：status / q(FTS5) / since / after_id 游标 / limit
- GET  /api/projects/{pid}/requirements/view   「当前有效需求」视图：仅 active，时间倒序，
                                               budget_chars 整条装箱 + 游标续读；format=md
- PATCH /api/requirements/{id}/status          **唯一**可变端点：只改 status+status_note，
                                               每次变更落一行 req_status_log

双层防改写：请求体里连 verbatim/r_id/source/project_id 的字段都没有（想改无从发起）；
数据库触发器再兜底（迁移 340）—— 直连库也改不动（规格 §5.1）。
verbatim 字节级往返一致是验收项（规格 A2）：序列化只透传字符串，不 strip、不规整、不转义。
"""

import json
import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import Select, and_, func, or_, select, text as sa_text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.query_guard import reject_unknown_query
from app.api.tasks_ext import require_write_token
from app.constants import PAGE_SIZE_MAX, REQ_SOURCES, REQ_STATUSES
from app.database import get_db
# 敏感隔离阶段 2（总卡 267e64a4）：需求读路径过滤（requirement_entries / derivation 有
# project_id 列）。**写路径不动** —— 子行写入规则属阶段 3。
from app.sensitivity import (
    WRITE_FORBIDDEN_DETAIL,
    get_visible_project_or_404,
    is_privileged_request,
    require_write_visible,
    visible_child_clause,
)
from app.models.project import Project
from app.models.requirement import ReqStatusLog, RequirementEntry
from app.models.requirement_derivation import (
    RequirementDerivation,
    RequirementDerivationMember,
    RequirementDerivationProjectState,
    RequirementDerivationRun,
)
from app.schemas.requirement import RequirementCreate, RequirementStatusUpdate
from app.services.activity import record_activity

logger = logging.getLogger("tridea.req")

router = APIRouter(tags=["requirements"])


def _serialize(entry: RequirementEntry) -> dict:
    """AI 可读 JSON。字段与存储逐字一致；时间列 isoformat（occurred_at 原样透传）。"""
    return {
        "id": entry.id,
        "project_id": entry.project_id,
        "r_id": entry.r_id,
        "verbatim": entry.verbatim,
        "context": entry.context,
        "source": entry.source,
        "supersedes_id": entry.supersedes_id,
        "status": entry.status,
        "status_note": entry.status_note,
        "occurred_at": entry.occurred_at,
        "created_at": entry.created_at.isoformat() if entry.created_at else None,
        "updated_at": entry.updated_at.isoformat() if entry.updated_at else None,
    }


async def _project_or_404(db: AsyncSession, pid: str) -> Project:
    project = await db.get(Project, pid)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


# ---------------------------------------------------------------------------
# POST —— 追加（INSERT-only）
# ---------------------------------------------------------------------------


@router.post("/api/projects/{pid}/requirements", status_code=201, dependencies=[Depends(require_write_token)])
async def append_requirement(
    pid: str,
    data: RequirementCreate,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    # ⚠️ 本端点不挂 query 守卫（显式登记于 test_query_param_contract._NO_QUERY_ENDPOINTS）：
    # 守卫在函数体内，FastAPI 的 body 校验先于它 —— body 缺失时 query 错误根本轮不到报。
    # 与 POST /api/notes 等既有 body 写端点同一形态；query 恒被静默忽略（本端点不消费 query）。
    await _project_or_404(db, pid)
    # 敏感隔离阶段 3 写闸：往隐藏项目追加需求条目 ⇒ 403（读侧 404 / 写侧 403 的既定不对称）。
    await require_write_visible(db, request, project_id=pid)

    superseded_target: RequirementEntry | None = None
    if data.supersedes_r_id:
        # 同项目内按 r_id 找被取代者。r_id 导入期可能不唯一 ⇒ 取最新一条（id 最大）。
        result = await db.execute(
            select(RequirementEntry)
            .where(RequirementEntry.project_id == pid)
            .where(RequirementEntry.r_id == data.supersedes_r_id)
            .order_by(RequirementEntry.id.desc())
            .limit(1)
        )
        superseded_target = result.scalar_one_or_none()
        if superseded_target is None:
            raise HTTPException(
                status_code=422,
                detail=f"supersedes_r_id {data.supersedes_r_id!r} 在该项目下不存在",
            )

    entry = RequirementEntry(
        project_id=pid,
        r_id=data.r_id,
        verbatim=data.verbatim,
        context=data.context,
        source=data.source,
        supersedes_id=superseded_target.id if superseded_target else None,
        status="active",
        occurred_at=data.occurred_at,
    )
    db.add(entry)
    await db.flush()  # 取自增 id（下方取代留痕要引用它）

    if superseded_target is not None:
        # 取代语义闭环（规格 §2 "superseded 状态写入时必须带 supersedes_id"）：
        # 新条目带 supersedes_id 指向旧条目；旧条目同步置 superseded 并落一行留痕。
        # 卡 533dd6bd：旧条 status_note **保留原值并追加** "superseded by entry:N"
        # （与 PATCH 侧 log note 同一拼法，分隔符「；」；原值为空/NULL ⇒ 只有后缀）。
        # 修前整串赋值，旧条既有备注被覆盖丢失。
        old_status = superseded_target.status
        prior_note = superseded_target.status_note
        superseded_target.status = "superseded"
        superseded_target.status_note = (
            ((prior_note + "；") if prior_note else "") + f"superseded by entry:{entry.id}"
        )
        superseded_target.updated_at = datetime.utcnow()
        db.add(ReqStatusLog(
            entry_id=superseded_target.id,
            old_status=old_status,
            new_status="superseded",
            actor=data.by,
            note=f"superseded by entry:{entry.id}（POST supersedes_r_id={data.supersedes_r_id}）",
        ))

    await record_activity(
        db,
        actor=data.by,
        action="req_append",
        note=f"req entry:{entry.id} appended",
        detail={
            "entry_id": entry.id,
            "project_id": pid,
            "r_id": data.r_id,
            "source": data.source,
            "supersedes_id": entry.supersedes_id,
            "superseded_entry_id": superseded_target.id if superseded_target else None,
        },
    )
    await db.commit()
    await db.refresh(entry)
    return _serialize(entry)


# ---------------------------------------------------------------------------
# GET —— 查询（FTS5 命中 + 游标分页）
# ---------------------------------------------------------------------------

async def _fts_rowids(db: AsyncSession, q: str) -> tuple[list[int], str]:
    """FTS5 检索：先按调用方原样 MATCH（保留 FTS5 高级语法），语法错误时降级为
    **短语引号包裹**再试一次 —— 自然语言输入（含 `-`/`:` 等标点）不会被 FTS 操作符炸掉
    （实测 `A7-alpha` 原样进 MATCH ⇒ "no such column: alpha"）。

    返回 (rowids, mode)：mode = raw | phrase（响应里透出 `fts_mode`，降级**可见不静默**）。
    两种形态都语法错误 ⇒ 422（fail-loud；phrase 形态在常规输入下几乎总能成立）。
    """
    variants = (
        ("raw", q),
        ("phrase", '"' + q.replace('"', " ") + '"'),
    )
    last_err: Exception | None = None
    for mode, query in variants:
        try:
            rows = (await db.execute(
                sa_text("SELECT rowid FROM requirement_entries_fts "
                        "WHERE requirement_entries_fts MATCH :q"),
                {"q": query},
            )).fetchall()
            return [r[0] for r in rows], mode
        except OperationalError as exc:
            last_err = exc
    raise HTTPException(
        status_code=422,
        detail=f"q 不是合法 FTS5 查询（raw 与 phrase 两种形态均语法错误）：{q!r}（{last_err}）",
    )


_LIST_PARAMS: frozenset[str] = frozenset({"status", "q", "since", "after_id", "limit"})


@router.get("/api/projects/{pid}/requirements")
async def list_requirements(
    request: Request,
    pid: str,
    status: Optional[str] = Query(None, description="active|superseded|sunk|all；缺省=全部"),
    q: Optional[str] = Query(None, description="FTS5 全文检索（verbatim+context）"),
    since: Optional[str] = Query(None, description="ISO 时间下界（created_at >=）"),
    after_id: Optional[int] = Query(None, ge=0, description="游标：只返回 id 更大的行"),
    limit: int = Query(50, ge=1, le=PAGE_SIZE_MAX),
    db: AsyncSession = Depends(get_db),
):
    reject_unknown_query(request, _LIST_PARAMS, endpoint="GET /api/projects/{pid}/requirements")
    # 敏感隔离阶段 2：普通身份读敏感项目的需求台账 ⇒ 404（与项目不存在逐字相同）。
    await get_visible_project_or_404(db, pid, request)
    if status is not None and status != "all" and status not in REQ_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"status 必须是 {' | '.join(REQ_STATUSES)} | all 之一，got {status!r}",
        )

    stmt: Select = select(RequirementEntry).where(RequirementEntry.project_id == pid)
    filters = [RequirementEntry.project_id == pid]
    if status and status != "all":
        filters.append(RequirementEntry.status == status)
    if after_id is not None:
        filters.append(RequirementEntry.id > after_id)
    if since is not None:
        try:
            since_dt = datetime.fromisoformat(since)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"since 不是合法 ISO 时间: {since!r}")
        filters.append(RequirementEntry.created_at >= since_dt)
    stmt = stmt.where(*filters)
    count_stmt = select(func.count()).select_from(RequirementEntry).where(*filters)

    if q is not None:
        # FTS5 external-content 虚表：MATCH 只出 rowid，再回主表取行（raw→phrase 降级见 helper）。
        fts_ids, fts_mode = await _fts_rowids(db, q)
        if not fts_ids:
            return {"items": [], "total": 0, "count": 0, "next_after_id": None,
                    "limit": limit, "fts_mode": fts_mode}
        fts_filter = RequirementEntry.id.in_(fts_ids)
        stmt = stmt.where(fts_filter)
        count_stmt = count_stmt.where(fts_filter)
    else:
        fts_mode = None

    total = (await db.execute(count_stmt)).scalar_one()
    rows = (await db.execute(
        stmt.order_by(RequirementEntry.id.asc()).limit(limit + 1)
    )).scalars().all()
    has_more = len(rows) > limit
    items = [_serialize(e) for e in rows[:limit]]
    return {
        "items": items,
        "total": total,          # 满足全部过滤条件的总行数（不受本页截断）
        "count": len(items),     # 本页行数
        "next_after_id": items[-1]["id"] if has_more else None,  # 传回 after_id= 续读
        "limit": limit,
        "fts_mode": fts_mode,    # raw=原样 MATCH；phrase=语法错降级短语匹配（可见不静默）
    }


# ---------------------------------------------------------------------------
# GET /view —— 「当前有效需求」视图（规格 §3）
# ---------------------------------------------------------------------------

_VIEW_PARAMS: frozenset[str] = frozenset({"budget_chars", "cursor", "format"})

_MD_SECTION_TEMPLATE = (
    "### entry:{id}  r_id:{r_id}  {source}  occurred_at:{occurred_at}\n"
    "{verbatim}\n"
)


@router.get("/api/projects/{pid}/requirements/view")
async def requirements_view(
    request: Request,
    pid: str,
    budget_chars: int = Query(5000, ge=1, description="预算字符数（整条装箱，条目边界截断）"),
    cursor: Optional[int] = Query(None, ge=1, description="上次响应的 next_cursor，续读"),
    format: str = Query("json", pattern="^(json|md)$"),
    db: AsyncSession = Depends(get_db),
):
    reject_unknown_query(request, _VIEW_PARAMS, endpoint="GET /api/projects/{pid}/requirements/view")
    # 敏感隔离阶段 2：同列表端点 —— 敏感项目对普通身份 = 不存在。
    await get_visible_project_or_404(db, pid, request)

    stmt = (
        select(RequirementEntry)
        .where(RequirementEntry.project_id == pid)
        .where(RequirementEntry.status == "active")
        .order_by(RequirementEntry.created_at.desc(), RequirementEntry.id.desc())
    )
    if cursor is not None:
        anchor = await db.get(RequirementEntry, cursor)
        if anchor is None or anchor.project_id != pid:
            raise HTTPException(status_code=422, detail=f"cursor {cursor} 不存在（本项目无此条目）")
        # 续读 = 排序位（created_at desc, id desc）严格在锚点之后
        stmt = stmt.where(
            (RequirementEntry.created_at < anchor.created_at)
            | ((RequirementEntry.created_at == anchor.created_at)
               & (RequirementEntry.id < anchor.id))
        )

    rows = (await db.execute(stmt)).scalars().all()
    remaining = len(rows)  # 游标之后还剩多少条 active（本轮可装箱的最大集合）
    total_active = (await db.execute(
        select(func.count()).select_from(RequirementEntry)
        .where(RequirementEntry.project_id == pid, RequirementEntry.status == "active")
    )).scalar_one()

    # 整条装箱：一条要么整个进、要么不进（截断点永远在条目边界，规格 A6）。
    # 例外：第一条就超预算时仍返回它 —— 视图绝不因单条超长而变空；
    # used_chars 如实报告超额（调用方据此自行处理），不静默截断 verbatim。
    packed: list[RequirementEntry] = []
    used = 0
    for row in rows:
        cost = len(_md_section_for(row)) if format == "md" else len(_json_cost_for(row))
        if packed and used + cost > budget_chars:
            break
        packed.append(row)
        used += cost

    # next_cursor 判据是「装箱之后还有剩余」，不是「有没有用满预算」——不撒谎。
    next_cursor = packed[-1].id if packed and remaining > len(packed) else None

    if format == "md":
        markdown = "".join(_md_section_for(r) for r in packed)
        return {
            "format": "md",
            "budget_chars": budget_chars,
            "used_chars": used,
            "next_cursor": next_cursor,
            "total_active": total_active,
            "count": len(packed),
            "markdown": markdown,
            "items": [_serialize(r) for r in packed],
        }
    return {
        "format": "json",
        "budget_chars": budget_chars,
        "used_chars": used,
        "next_cursor": next_cursor,
        "total_active": total_active,
        "count": len(packed),
        "items": [_serialize(r) for r in packed],
    }


def _md_section_for(entry: RequirementEntry) -> str:
    return _MD_SECTION_TEMPLATE.format(
        id=entry.id,
        r_id=entry.r_id or "-",
        source=entry.source,
        occurred_at=entry.occurred_at or "-",
        verbatim=entry.verbatim,
    )


def _json_cost_for(entry: RequirementEntry) -> str:
    import json as _json

    return _json.dumps(_serialize(entry), ensure_ascii=False)


# ---------------------------------------------------------------------------
# 派生视图（B-mini，只读）—— 方案 A 结果的持久化读取口
# ---------------------------------------------------------------------------


@router.get("/api/projects/{pid}/requirements/derived")
async def derived_view(pid: str, db: AsyncSession = Depends(get_db), request: Request = None):
    """当前派生视图（只读）：组 + flags + 成员 id。

    数据面：`requirement_derivation_*` 四张表（由回填脚本从派生库搬入）。
    claim 只是索引，详情必须回 `member_ids` → `GET /requirements` / 原始 verbatim。

    ⚠️ 敏感隔离阶段 2：普通身份读敏感项目的派生视图 ⇒ 404（与项目不存在逐字相同）。
    """
    project = await get_visible_project_or_404(db, pid, request)
    state = await db.get(RequirementDerivationProjectState, project.id)
    empty = {
        "project": {"id": project.id, "name": project.name},
        "run": None,
        "state": None,
        "groups": [],
        "totals": {"groups": 0, "entries": 0, "flagged_groups": 0},
    }
    if state is None or not state.last_run_id:
        return empty
    run = await db.get(RequirementDerivationRun, state.last_run_id)
    rows = (await db.execute(
        select(RequirementDerivation)
        .where(RequirementDerivation.run_id == state.last_run_id)
        .where(RequirementDerivation.project_id == project.id)
        .order_by(RequirementDerivation.id)
    )).scalars().all()
    members_by_group: dict[int, list[int]] = {}
    if rows:
        member_rows = (await db.execute(
            select(RequirementDerivationMember)
            .where(RequirementDerivationMember.derivation_id.in_([r.id for r in rows]))
            .order_by(RequirementDerivationMember.entry_id)
        )).scalars().all()
        for m in member_rows:
            members_by_group.setdefault(m.derivation_id, []).append(m.entry_id)
    # 成员原文随组下发（页面一次请求自足；claim 是索引，详情必须可回源）
    member_ids_all = sorted({i for ids in members_by_group.values() for i in ids})
    entries_by_id: dict[int, RequirementEntry] = {}
    if member_ids_all:
        entry_rows = (await db.execute(
            select(RequirementEntry)
            .where(RequirementEntry.id.in_(member_ids_all)))).scalars().all()
        entries_by_id = {e.id: e for e in entry_rows}
    groups = [{
        "id": r.id,
        "group_key": r.group_key,
        "claim": r.claim,
        "state": r.state,
        "relation": r.relation,
        "flags": json.loads(r.flags or "[]"),
        "flag_reason": r.flag_reason,
        "quote": r.quote,
        "quote_literal": r.quote_literal,
        "confidence": r.confidence,
        "member_ids": members_by_group.get(r.id, []),
        "members": [{
            "id": eid,
            "verbatim": entries_by_id[eid].verbatim if eid in entries_by_id else None,
            "occurred_at": entries_by_id[eid].occurred_at if eid in entries_by_id else None,
            "created_at": (entries_by_id[eid].created_at.isoformat()
                           if eid in entries_by_id and entries_by_id[eid].created_at else None),
            "status": entries_by_id[eid].status if eid in entries_by_id else None,
        } for eid in members_by_group.get(r.id, [])],
    } for r in rows]
    return {
        "project": {"id": project.id, "name": project.name},
        "run": {
            "run_id": run.run_id, "mode": run.mode, "model": run.model,
            "started_at": run.started_at, "finished_at": run.finished_at,
            "source_rows": run.source_rows, "sends": run.sends,
            "status": run.status, "imported_at":
                run.imported_at.isoformat() if run.imported_at else None,
        } if run else None,
        "state": {
            "last_max_entry_id": state.last_max_entry_id,
            "last_run_id": state.last_run_id,
            "updated_at": state.updated_at.isoformat() if state.updated_at else None,
        },
        "groups": groups,
        "totals": {
            "groups": len(groups),
            "entries": sum(len(v) for v in members_by_group.values()),
            "flagged_groups": sum(1 for g in groups if g["flags"]),
        },
    }


# ---------------------------------------------------------------------------
# 派生视图（跨项目需复核聚合，只读）—— 卡 c0eec5ac「全部项目」队列的数据口
# ---------------------------------------------------------------------------

_NEEDS_REVIEW_PARAMS: frozenset[str] = frozenset({"flag", "page", "size"})
#: flagged = 任何非空 flags（与项目页「需复核」过滤同口径）；conflict/vague/noise 按旗标精确匹配
_NEEDS_REVIEW_FLAG_FILTERS: tuple[str, ...] = ("flagged", "conflict", "vague", "noise")


@router.get("/api/requirements/derived/needs-review")
async def derived_needs_review(
    request: Request,
    flag: str = Query(
        "flagged",
        description="flagged（默认，任何非空旗标）| conflict | vague | noise",
    ),
    page: int = Query(1, ge=1, description="页码（1 起）"),
    size: int = Query(50, ge=1, le=PAGE_SIZE_MAX, description="单页组数（默认 50，上限 200）"),
    db: AsyncSession = Depends(get_db),
):
    """跨项目「需复核」聚合队列（只读 SELECT）：conflict/vague/noise 旗标组按项目聚合。

    选组口径与单项目端点 `/api/projects/{pid}/requirements/derived` **逐字一致**
    （`run_id == project_state.last_run_id AND project_id == state.project_id`）⇒
    「聚合计数 == 各项目页过滤计数之和」是口径保证而非巧合（测试逐档断言）。
    零写路径：全部 SELECT，不 add / 不 flush / 不 commit —— 零写复核测试钉死。
    """
    reject_unknown_query(request, _NEEDS_REVIEW_PARAMS,
                         endpoint="GET /api/requirements/derived/needs-review")
    if flag not in _NEEDS_REVIEW_FLAG_FILTERS:
        raise HTTPException(
            status_code=422,
            detail=f"flag 必须是 {' | '.join(_NEEDS_REVIEW_FLAG_FILTERS)} 之一，got {flag!r}",
        )

    # 敏感隔离阶段 2：跨项目聚合必须剔除敏感项目 —— 否则这个「全部项目」队列
    # 就是敏感项目的旁路（连项目名都会带出来）。条件在 SQL 里 ⇒ `active_states` /
    # `projects` 计数与列表同口径；特权身份不加条件。
    _state_stmt = select(RequirementDerivationProjectState)
    if not is_privileged_request(request):
        _state_stmt = _state_stmt.where(
            visible_child_clause(RequirementDerivationProjectState)
        )
    states = (await db.execute(_state_stmt)).scalars().all()
    # 无 last_run_id 的项目 = 还没同步过派生结果 ⇒ 贡献 0 组（与单项目端点 empty 分支一致）
    active_states = [s for s in states if s.last_run_id]
    empty_counts = {"flagged": 0, "conflict": 0, "vague": 0, "noise": 0}
    if not active_states:
        return {
            "items": [], "total": 0, "count": 0, "page": page, "size": size,
            "has_more": False, "counts": dict(empty_counts),
            "projects": 0, "flag": flag,
        }

    rows = (await db.execute(
        select(RequirementDerivation).where(or_(*[
            and_(RequirementDerivation.project_id == s.project_id,
                 RequirementDerivation.run_id == s.last_run_id)
            for s in active_states
        ]))
    )).scalars().all()

    # 项目名以 projects 表为准（单项目端点同源）；state.project 作快照兜底
    project_names: dict[str, str] = {s.project_id: s.project for s in active_states}
    project_rows = (await db.execute(
        select(Project).where(Project.id.in_(list(project_names)))
    )).scalars().all()
    for p in project_rows:
        project_names[p.id] = p.name

    # flags 是 JSON 数组字符串；SQL 子串匹配不可靠 ⇒ Python 侧解析后精确分档
    parsed: list[tuple[RequirementDerivation, list[str]]] = [
        (r, json.loads(r.flags or "[]")) for r in rows
    ]
    counts = {
        "flagged": sum(1 for _, fl in parsed if fl),
        "conflict": sum(1 for _, fl in parsed if "conflict" in fl),
        "vague": sum(1 for _, fl in parsed if "vague" in fl),
        "noise": sum(1 for _, fl in parsed if "noise" in fl),
    }

    def _matches(fl: list[str]) -> bool:
        if flag == "flagged":
            return bool(fl)
        return flag in fl

    matched = [(r, fl) for r, fl in parsed if _matches(fl)]
    matched.sort(key=lambda rf: (project_names.get(rf[0].project_id, ""), rf[0].id))
    total = len(matched)
    start = (page - 1) * size
    page_rows = matched[start:start + size]

    # 成员原文随组下发（页面一次请求自足；claim 是索引，详情必须可回源）
    members_by_group: dict[int, list[int]] = {}
    if page_rows:
        member_rows = (await db.execute(
            select(RequirementDerivationMember)
            .where(RequirementDerivationMember.derivation_id.in_([r.id for r, _ in page_rows]))
            .order_by(RequirementDerivationMember.entry_id)
        )).scalars().all()
        for m in member_rows:
            members_by_group.setdefault(m.derivation_id, []).append(m.entry_id)
    member_ids_all = sorted({i for ids in members_by_group.values() for i in ids})
    entries_by_id: dict[int, RequirementEntry] = {}
    if member_ids_all:
        entry_rows = (await db.execute(
            select(RequirementEntry).where(RequirementEntry.id.in_(member_ids_all))
        )).scalars().all()
        entries_by_id = {e.id: e for e in entry_rows}

    items = [{
        "id": r.id,
        "run_id": r.run_id,
        "project_id": r.project_id,
        "project_name": project_names.get(r.project_id, ""),
        "group_key": r.group_key,
        "claim": r.claim,
        "state": r.state,
        "relation": r.relation,
        "flags": fl,
        "flag_reason": r.flag_reason,
        "quote": r.quote,
        "quote_literal": r.quote_literal,
        "confidence": r.confidence,
        "member_count": len(members_by_group.get(r.id, [])),
        "member_ids": members_by_group.get(r.id, []),
        "members": [{
            "id": eid,
            "verbatim": entries_by_id[eid].verbatim if eid in entries_by_id else None,
            "occurred_at": entries_by_id[eid].occurred_at if eid in entries_by_id else None,
            "created_at": (entries_by_id[eid].created_at.isoformat()
                           if eid in entries_by_id and entries_by_id[eid].created_at else None),
            "status": entries_by_id[eid].status if eid in entries_by_id else None,
        } for eid in members_by_group.get(r.id, [])],
    } for r, fl in page_rows]

    return {
        "items": items,
        "total": total,          # 满足 flag 过滤的总组数（全项目，不受本页截断）
        "count": len(items),     # 本页组数
        "page": page,
        "size": size,
        "has_more": start + len(items) < total,
        "counts": counts,        # 四档 facet（全项目口径 = 各项目页对应过滤计数之和）
        "projects": len(active_states),
        "flag": flag,
    }


# ---------------------------------------------------------------------------
# PATCH —— status 唯一可变端点（规格 §5.2）
# ---------------------------------------------------------------------------


@router.patch("/api/requirements/{entry_id}/status", dependencies=[Depends(require_write_token)])
async def update_requirement_status(
    entry_id: int,
    data: RequirementStatusUpdate,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    # ⚠️ 不挂 query 守卫（同 append：body 校验先于函数内守卫；已显式登记豁免表）。
    entry = await db.get(RequirementEntry, entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Requirement entry not found")
    # 敏感隔离阶段 3 写闸：隐藏项目的需求条目 ⇒ 403（读侧 404）。
    await require_write_visible(db, request, project_id=entry.project_id)
    if data.status == entry.status:
        raise HTTPException(
            status_code=422,
            detail=f"status 未变化（{entry.status} → {data.status}）——同值不落账，需变更才调用",
        )
    if data.supersedes_id is not None and data.status != "superseded":
        raise HTTPException(
            status_code=422, detail="supersedes_id 只在 status=superseded 时接受"
        )

    replacer: RequirementEntry | None = None
    if data.status == "superseded":
        # 规格 §2：superseded 写入必须带 supersedes_id（取代者必须存在、非自己、同项目）
        if data.supersedes_id is None:
            raise HTTPException(
                status_code=422,
                detail="status=superseded 必须带 supersedes_id（取代者条目 id）",
            )
        if data.supersedes_id == entry.id:
            raise HTTPException(status_code=422, detail="supersedes_id 不能指向自己")
        replacer = await db.get(RequirementEntry, data.supersedes_id)
        if replacer is None:
            raise HTTPException(
                status_code=422, detail=f"supersedes_id {data.supersedes_id} 指向的条目不存在"
            )
        if replacer.project_id != entry.project_id:
            raise HTTPException(
                status_code=422, detail="supersedes_id 指向的条目与目标条目不在同一项目"
            )

    old_status = entry.status
    entry.status = data.status
    # status_note 语义（修复轮 ②，复核缺陷）：**未传 = 保留原值；显式传 null = 清空**。
    # 修复前缺省会把既有 note 盲写成 NULL。model_fields_set 区分「没传」与「传了 null」。
    if "status_note" in data.model_fields_set:
        entry.status_note = data.status_note
    entry.updated_at = datetime.utcnow()

    # 取代关系必须可查询（修复轮 ①，复核缺陷）。与 POST supersedes_r_id 的既有语义对齐：
    # **取代者持有 supersedes_id → 被取代条目**（POST 是新条目指向旧条目，PATCH 让既有取代者
    # 补上指向）。取代者已指向其他条目 ⇒ 422（一个取代者只取代一条，与单列语义一致）。
    # 被取代条目的变更留痕 note 追加 "superseded by entry:N"（LIKE 可查）。
    log_note = data.status_note
    if replacer is not None:
        if replacer.supersedes_id is not None and replacer.supersedes_id != entry.id:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"取代者 entry:{replacer.id} 已取代 entry:{replacer.supersedes_id}，"
                    f"不能再取代 entry:{entry.id}"
                ),
            )
        if replacer.supersedes_id != entry.id:
            replacer.supersedes_id = entry.id
            replacer.updated_at = datetime.utcnow()
        log_note = ((log_note + "；") if log_note else "") + f"superseded by entry:{replacer.id}"

    db.add(ReqStatusLog(
        entry_id=entry.id,
        old_status=old_status,
        new_status=data.status,
        actor=data.by,
        note=log_note,
    ))
    await record_activity(
        db,
        actor=data.by,
        action="req_status",
        from_status=old_status,
        to_status=data.status,
        note=f"req entry:{entry.id} status {old_status} -> {data.status}",
        detail={"entry_id": entry.id, "note": log_note,
                "supersedes_id": replacer.id if replacer else None},
    )
    await db.commit()
    await db.refresh(entry)
    return _serialize(entry)
