"""整理工作队列服务 —— v4.0 P3（方案 §5.3.5 领取制队列）。

设计要点：
- enqueue 幂等：同一 (target_type, target_id, work_type) 存在未完成项（pending/running）
  时重复入队合并，不堆积（§5.3.5）；
- claim 前先执行懒回收 reap：过期 running → pending（单进程单用户，懒回收够用，
  不引入后台巡检线程——已批准简化）；
- complete 走 CAS：须 running 且 lease_by 匹配；不匹配 → 转 conflict 态 + 返回非零语义
  （对齐 §5.3.6③ 不后写赢）；
- fail：attempts+1，<3 回 pending，≥3 转 dead_letter；
- list：按 status / work_type 过滤，返回脱敏视图（不暴露内部租约字段，对齐 P1 jobs 风格）。

时间契约（铁律 #9）：一律 aware UTC（datetime.now(timezone.utc)）。
"""

from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import (
    MAX_ATTEMPTS_DEAD_LETTER,
    WORK_LEASE_TTL,
    WORK_STATUSES,
)
from app.models.work import WorkItem


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime | None) -> datetime | None:
    """SQLite 回读会丢失 tzinfo（naive）。我们写入的始终是 aware UTC，故 naive 视为 UTC。"""
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _validate_work_status(status: str) -> None:
    if status not in WORK_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"work status must be one of {WORK_STATUSES}",
        )


async def enqueue(
    db: AsyncSession,
    *,
    target_type: str,
    target_id: str,
    work_type: str,
    payload: dict | None = None,
) -> WorkItem:
    """幂等入队：未完成项已存在则合并返回，否则新建 pending 项。"""
    existing = await db.scalar(
        select(WorkItem).where(
            WorkItem.target_type == target_type,
            WorkItem.target_id == target_id,
            WorkItem.work_type == work_type,
            WorkItem.status.in_(["pending", "running"]),
        )
    )
    if existing is not None:
        return existing

    item = WorkItem(
        target_type=target_type,
        target_id=target_id,
        work_type=work_type,
        status="pending",
        attempts=0,
        payload=payload or {},
    )
    db.add(item)
    await db.flush()
    return item


async def _reap_expired(db: AsyncSession) -> int:
    """懒回收：过期 running（lease 已过期）回 pending，不新增后台线程。

    返回回收数量。
    """
    now = _now()
    rows = (
        await db.execute(
            select(WorkItem).where(
                WorkItem.status == "running",
                WorkItem.lease_expires_at.is_not(None),
            )
        )
    ).scalars().all()
    # SQLite 回读租约时间会丢失 tzinfo（naive）→ 统一按 UTC 比较
    expired = [it for it in rows if it.lease_expires_at is not None and _as_utc(it.lease_expires_at) < now]
    for item in expired:
        item.status = "pending"
        item.lease_by = None
        item.lease_expires_at = None
    if expired:
        await db.flush()
    return len(expired)


async def reap_expired(db: AsyncSession) -> int:
    """对外公开：执行懒回收并 commit（供测试 / 显式巡检调用）。"""
    count = await _reap_expired(db)
    if count:
        await db.commit()
    return count


async def claim(
    db: AsyncSession,
    *,
    work_type: str | None = None,
    by: str,
) -> WorkItem | None:
    """领取一条 pending 工作项，写入租约（running + lease_by + lease_expires_at）。

    领取前先 reap 过期项。无可用项返回 None（agent 应退避重试，不硬抢）。
    """
    await _reap_expired(db)

    q = select(WorkItem).where(WorkItem.status == "pending")
    if work_type:
        q = q.where(WorkItem.work_type == work_type)
    q = q.order_by(WorkItem.created_at.asc())
    item = (await db.execute(q)).scalars().first()
    if item is None:
        return None

    now = _now()
    item.status = "running"
    item.lease_by = by
    item.lease_expires_at = now + timedelta(seconds=WORK_LEASE_TTL)
    item.updated_at = now
    await db.flush()
    return item


async def complete(
    db: AsyncSession,
    *,
    work_id: str,
    by: str,
    result: str,
    tokens_used: int | None = None,
) -> WorkItem:
    """完成一条工作项（CAS）。

    - 已是 done → 幂等成功（duplicate_complete 语义），返回该项；
    - running 且 lease_by 匹配 → 置 done，记录 result + tokens_used；
    - 其他（running 但 lease_by 不符 / 未领取 / 已死信等）→ 转 conflict 态，抛 409，
      由人或 agent 复审后重新收敛（§5.3.6③ 不后写赢）。
    """
    item = await db.get(WorkItem, work_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work item not found")

    if item.status == "done":
        return item

    if item.status != "running" or item.lease_by != by:
        item.status = "conflict"
        item.updated_at = _now()
        await db.flush()
        raise HTTPException(
            status_code=409,
            detail=f"work item conflict: status={item.status}, holder={item.lease_by}",
        )

    item.status = "done"
    item.result = result or ""
    item.tokens_used = tokens_used
    item.updated_at = _now()
    await db.flush()
    return item


async def fail(
    db: AsyncSession,
    *,
    work_id: str,
    error: str,
) -> WorkItem:
    """标记失败：attempts+1；<3 回 pending（释放租约），≥3 转 dead_letter。"""
    item = await db.get(WorkItem, work_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work item not found")
    if item.status == "dead_letter":
        return item

    item.attempts += 1
    item.result = error or item.result
    item.updated_at = _now()
    if item.attempts >= MAX_ATTEMPTS_DEAD_LETTER:
        item.status = "dead_letter"
        item.lease_by = None
        item.lease_expires_at = None
    else:
        item.status = "pending"
        item.lease_by = None
        item.lease_expires_at = None
    await db.flush()
    return item


async def list_items(
    db: AsyncSession,
    *,
    status: str | None = None,
    work_type: str | None = None,
    limit: int = 200,
    conditions: list | None = None,
) -> list[WorkItem]:
    """列出工作项（status / work_type 过滤）。

    `conditions`（敏感隔离阶段 2）：额外 where 条件的**注入点** —— 让可见性判据留在
    `api/work.py`（身份在那一层），本服务只负责拼查询，不 import 敏感模块（避免服务层
    反向依赖 API 语义）。`None` = 不额外筛（默认部署逐字不变）。
    """
    if status is not None:
        _validate_work_status(status)
    q = select(WorkItem)
    for cond in conditions or []:
        q = q.where(cond)
    if status:
        q = q.where(WorkItem.status == status)
    if work_type:
        q = q.where(WorkItem.work_type == work_type)
    q = q.order_by(WorkItem.created_at.desc()).limit(min(limit, 200))
    return list((await db.execute(q)).scalars().all())


def public_view(item: WorkItem) -> dict:
    """脱敏视图：不暴露 lease_by / lease_expires_at 等内部租约字段。"""
    return {
        "id": item.id,
        "work_type": item.work_type,
        "target_type": item.target_type,
        "target_id": item.target_id,
        "status": item.status,
        "attempts": item.attempts,
        "result": item.result,
        "tokens_used": item.tokens_used,
        "payload": item.payload,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


async def stats(db: AsyncSession, conditions: list | None = None) -> dict:
    """只读聚合：不加载工作项正文、不受列表上限影响，也不回收租约。

    合法状态补零；未知存量状态保留，total 始终包含全表。
    `conditions`（敏感隔离阶段 2）：可见性条件的注入点，语义同 `list_items`。
    """
    q = select(WorkItem.status, func.count())
    for cond in conditions or []:
        q = q.where(cond)
    rows = await db.execute(q.group_by(WorkItem.status))
    by_status = {status: 0 for status in WORK_STATUSES}
    by_status.update({status: count for status, count in rows})
    return {"by_status": by_status, "total": sum(by_status.values())}


async def count_pending(db: AsyncSession) -> int:
    return await db.scalar(
        select(func.count()).select_from(WorkItem).where(WorkItem.status == "pending")
    ) or 0
