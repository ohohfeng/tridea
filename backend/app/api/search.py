"""T-45：AI 搜索工具 —— 跨库检索端点（note/task/combo/spec/insight）。

定位（老板 2026-09-11 立项）：给 **AI** 的搜索工具，不是给人的搜索框。
AI 接到新任务时能模糊搜到旧沉淀，知道「曾经有过这件事、结果是什么、完成/搁置/忽略了」。

- GET /api/search?q=<关键词>&type=<note|task|combo|spec|insight|all>&limit=20
- LIKE 检索起步（个人库数据量小，够用）；embedding 语义检索为二期（响应已留 score 字段）。
- 消费状态（T-44 的 consumed_at）**只透出、不参与过滤** —— 搜到已沉淀的纸条正是需求本意。
- 只搜 is_active==True（软删的不出）；app_specs 用 status != 'deleted' 语义（该表无 is_active，全搜）。
"""

import logging

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.query_guard import reject_unknown_query
from app.constants import PAGE_SIZE_MAX
from app.database import get_db
# 敏感隔离阶段 2（总卡 267e64a4）：五路检索**每一路**都要条件（卡面硬要求）。
from app.sensitivity import (
    is_privileged_request,
    visible_child_clause,
    visible_combo_clause,
    visible_insight_clause,
)
from app.models.app_spec import AppSpec
from app.models.combo import Combo
from app.models.insight import Insight
from app.models.note import Note
from app.models.task import Task

logger = logging.getLogger("tridea.search")
router = APIRouter(prefix="/api/search", tags=["search"])

SNIPPET_CONTEXT = 60  # 命中词前后各取多少字


def _snippet(text: str | None, q: str) -> str:
    """取首个命中位置前后各 SNIPPET_CONTEXT 字；未命中返回开头截断。"""
    if not text:
        return ""
    low, qlow = text.lower(), q.lower()
    pos = low.find(qlow)
    if pos < 0:
        return text[: SNIPPET_CONTEXT * 2]
    start = max(0, pos - SNIPPET_CONTEXT)
    end = min(len(text), pos + len(q) + SNIPPET_CONTEXT)
    return (("…" if start > 0 else "") + text[start:end] + ("…" if end < len(text) else ""))


def _match(text: str | None, q: str) -> bool:
    return bool(text) and q.lower() in text.lower()


async def _search_notes(db: AsyncSession, q: str, limit: int, privileged: bool = False) -> list[dict]:
    # 敏感隔离阶段 2：普通身份检索不到敏感项目的纸条（未归属纸条仍可见）。
    result = await db.execute(
        select(Note)
        .where(Note.is_active == True)  # noqa: E712
        .where(visible_child_clause(Note, privileged=privileged))
    )
    out = []
    for n in result.scalars().all():
        if _match(n.content, q) or any(_match(t, q) for t in (n.tags or [])):
            out.append({
                "type": "note", "id": n.id, "snippet": _snippet(n.content, q), "score": 1.0,
                "created_at": n.created_at,
                "state": {"is_active": n.is_active, "consumed_at": n.consumed_at, "consumed_reason": n.consumed_reason},
                "links": {},
            })
    return out[:limit]


async def _search_tasks(db: AsyncSession, q: str, limit: int, privileged: bool = False) -> list[dict]:
    result = await db.execute(
        select(Task).where(visible_child_clause(Task, privileged=privileged))
    )
    out = []
    for t in result.scalars().all():
        if _match(t.title, q) or _match(t.detail, q) or _match(t.completed_note, q):
            out.append({
                "type": "task", "id": t.id, "snippet": _snippet(t.title or t.detail, q), "score": 1.0,
                "created_at": t.created_at,
                # completed_note 就是「结果是什么」（T-35 就地副本）；dropped/done 都是终态
                "state": {"status": t.status, "completed_at": t.completed_at, "done_by": t.done_by,
                          "result": t.completed_note or ""},
                "links": {"source": t.source, "evidence": t.evidence or []},
            })
    return out[:limit]


async def _search_combos(db: AsyncSession, q: str, limit: int, privileged: bool = False) -> list[dict]:
    # 敏感隔离阶段 2：组合按 parent_ids → 父纸条的项目归属过滤（与 /api/combos 同源条件）。
    result = await db.execute(
        select(Combo)
        .where(Combo.is_active == True)  # noqa: E712
        .where(visible_combo_clause(privileged=privileged))
    )
    out = []
    for c in result.scalars().all():
        if _match(c.content, q) or any(_match(t, q) for t in (c.tags or [])):
            out.append({
                "type": "combo", "id": c.id, "snippet": _snippet(c.content, q), "score": 1.0,
                "created_at": c.created_at,
                "state": {"is_active": c.is_active, "combo_type": c.combo_type, "value_score": c.value_score},
                "links": {"parent_ids": c.parent_ids or []},
            })
    return out[:limit]


async def _search_specs(db: AsyncSession, q: str, limit: int, privileged: bool = False) -> list[dict]:
    result = await db.execute(
        select(AppSpec).where(visible_child_clause(AppSpec, privileged=privileged))
    )
    out = []
    for s in result.scalars().all():
        if _match(s.name, q) or _match(s.user_prompt, q) or _match(s.spec_markdown, q):
            out.append({
                "type": "spec", "id": s.id, "snippet": _snippet(s.name or s.user_prompt, q), "score": 1.0,
                "created_at": s.created_at,
                "state": {"status": s.status, "feasibility_score": s.feasibility_score},
                "links": {"combo_id": s.combo_id},
            })
    return out[:limit]


async def _search_insights(db: AsyncSession, q: str, limit: int, privileged: bool = False) -> list[dict]:
    # 敏感隔离阶段 2：目标项目 + related_project_ids 双条件（与列表端点同源）。
    result = await db.execute(
        select(Insight).where(visible_insight_clause(privileged=privileged))
    )
    out = []
    for i in result.scalars().all():
        if _match(i.title, q) or _match(i.rationale, q) or _match(i.risk, q):
            out.append({
                "type": "insight", "id": i.id, "snippet": _snippet(i.title, q), "score": 1.0,
                "created_at": i.created_at,
                # state: new/adopted/snoozed/dismissed —— dismissed 即「被忽略了」
                "state": {"state": i.state, "writer": i.writer},
                "links": {"evidence": i.evidence or []},
            })
    return out[:limit]


_SEARCHERS = {
    "note": _search_notes,
    "task": _search_tasks,
    "combo": _search_combos,
    "spec": _search_specs,
    "insight": _search_insights,
}


#: 本端点接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
_SEARCH_PARAMS = frozenset({"q", "type", "limit"})


@router.get("")
async def search_all(
    request: Request,
    q: str = Query(..., min_length=1, description="关键词（大小写不敏感的包含匹配）"),
    type: str = Query("all", description="note|task|combo|spec|insight|all"),
    limit: int = Query(20, ge=1, le=PAGE_SIZE_MAX),
    db: AsyncSession = Depends(get_db),
):
    reject_unknown_query(request, _SEARCH_PARAMS, endpoint="GET /api/search")
    q = q.strip()
    if not q:
        return {"items": [], "total": 0, "q": q}
    types = list(_SEARCHERS.keys()) if type == "all" else [type]
    if any(t not in _SEARCHERS for t in types):
        return {"items": [], "total": 0, "q": q, "error": f"unknown type {type!r}"}

    items: list[dict] = []
    privileged = is_privileged_request(request)
    for t in types:
        items.extend(await _SEARCHERS[t](db, q, limit, privileged))
    # 新的在前（各 searcher 已按库序，跨类型按 created_at 排）
    items.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
    return {"items": items[:limit], "total": len(items), "q": q, "types": types}
