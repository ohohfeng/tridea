"""整理工作队列 + 写者租约 API —— v4.0 P3（§5.3.4 / §5.3.5）。

work 队列（领取制，不自建运行时）：
- POST /api/work/enqueue     只入队不执行 LLM（幂等合并）
- GET  /api/work             按 status / type 过滤
- POST /api/work/{id}/claim  领取（body 带 by=agent:<name>，写入租约）
- POST /api/work/{id}/complete 完成（body 带 result，可选 tokens_used；CAS：须 running 且 lease_by 匹配）
- POST /api/work/{id}/fail   失败（body 带 error；<3 回 pending，≥3 转 dead_letter）

写者全局租约（外部 agent 互斥，§5.3.4）：
- POST /api/agent/acquire   抢占（body name/ttl），被占用返回 409 + holder + 剩余 TTL
- POST /api/agent/release   释放（仅持有人）
- GET  /api/agent/status    当前租约状态

响应不暴露内部敏感租约字段（lease_by / lease_expires_at），对齐 P1 jobs 风格。
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.query_guard import reject_unknown_query
from app.api.tasks_ext import (
    _expected_token,
    current_actor_binding,
    evaluate_actor_binding,
    require_write_token,
)
from app.constants import PAGE_SIZE_MAX, WORK_LEASE_TTL
from app.database import get_db
# 敏感隔离阶段 2（总卡 267e64a4）：工作队列读路径过滤。
from app.sensitivity import (
    WRITE_FORBIDDEN_DETAIL,
    hidden_repo_path_prefixes,
    hidden_work_ref,
    is_privileged_request,
    require_write_visible,
    visible_work_clause,
)
from app.models.work import WorkItem
from app.schemas.work import (
    AgentAcquireBody,
    AgentReleaseBody,
    AgentStatusResponse,
    WorkClaimBody,
    WorkCompleteBody,
    WorkEnqueueBody,
    WorkFailBody,
    WorkList,
    WorkResponse,
    WorkStats,
)
from app.services import work_queue as wq
from app.services import writer_lease as wl
from app.services.activity import record_activity
from app.services.work_queue import public_view
from app.policy import build_policy

work_router = APIRouter(prefix="/api/work", tags=["work"])
agent_router = APIRouter(prefix="/api/agent", tags=["agent"])
logger = logging.getLogger("tridea.work")


def _check_agent_name(name: str) -> None:
    """租约用 name 声明身份；复用共享 by 判据和 off/warn/enforce 语义。"""
    if not _expected_token():
        return  # 开放模式不绑定身份；不能把依赖返回的 human 当作认证凭据。
    cfg = current_actor_binding()
    if not cfg.enabled:
        return
    mismatch = evaluate_actor_binding(name, cfg)
    if mismatch is None:
        return
    if cfg.enforced:
        raise HTTPException(status_code=422, detail=mismatch)
    logger.warning(
        "[tridea] 租约 name 身份绑定不符（mode=%s，放行）：%s",
        cfg.mode, mismatch["message"],
    )


# ---------------------------------------------------------------------------
# work queue
# ---------------------------------------------------------------------------

@work_router.post("/enqueue", response_model=WorkResponse, status_code=201)
async def enqueue_work(
    data: WorkEnqueueBody,
    db: AsyncSession = Depends(get_db),
    _token: str = Depends(require_write_token),
    request: Request = None,
):
    item = await wq.enqueue(
        db,
        target_type=data.target_type,
        target_id=data.target_id,
        work_type=data.work_type,
        payload=data.payload,
    )
    # 敏感隔离阶段 3 写闸（卡面 B 组）：入队目标/`payload` 归属隐藏资源（含
    # `payload.host_path` 落在敏感项目前缀下）⇒ 403。必须在 commit **之前** ——
    # 否则 403 响应已成立而隐藏条目已入库（status 201 的 body 也会回显 payload）。
    # 幂等命中既有条目时同样要拦（既有条目可能正是隐藏的）。
    await require_write_visible(db, request, work=item)
    await db.commit()
    await db.refresh(item)
    return public_view(item)


#: 本端点接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
_WORK_LIST_PARAMS = frozenset({"status", "type", "limit"})


@work_router.get("/stats", response_model=WorkStats)
async def work_stats(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """全库统计，与 GET /api/work 历史上的有界 total 契约分开。

    ⚠️ 敏感隔离阶段 2：统计与列表同源收窄 —— 否则「总数 - 列表总数」就能看出
    敏感项目里有多少条工作项（数量本身是信息）。
    """
    reject_unknown_query(request, frozenset(), endpoint="GET /api/work/stats")
    conditions = None
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        conditions = [visible_work_clause(file_prefixes=prefixes)]
    return WorkStats(**await wq.stats(db, conditions=conditions))


@work_router.get("", response_model=WorkList)
async def list_work(
    request: Request,
    status: str | None = Query(default=None),
    type: str | None = Query(default=None, alias="type"),
    limit: int = Query(default=200, ge=1),
    db: AsyncSession = Depends(get_db),
):
    reject_unknown_query(request, _WORK_LIST_PARAMS, endpoint="GET /api/work")
    # 敏感隔离阶段 2：target_id / payload 归属 + 文件域 payload.host_path 前缀。
    conditions = None
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        conditions = [visible_work_clause(file_prefixes=prefixes)]
    items = await wq.list_items(
        db, status=status, work_type=type, limit=min(limit, PAGE_SIZE_MAX),
        conditions=conditions,
    )
    return WorkList(items=[WorkResponse.model_validate(i) for i in items], total=len(items))


@work_router.post("/{work_id}/claim", response_model=WorkResponse)
async def claim_work(
    work_id: str,
    body: WorkClaimBody,
    db: AsyncSession = Depends(get_db),
    _token: str = Depends(require_write_token),
    request: Request = None,
):
    item = await db.get(WorkItem, work_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work item not found")
    # 敏感隔离阶段 3 写闸（卡面 B 组）：隐藏工作项 ⇒ 403。响应 `public_view` 会回显
    # payload（含 host_path 等）—— 不拦就等于普通身份能借"领取"把隐藏内容读出来。
    if await hidden_work_ref(db, item, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)

    # 领取前先对单条执行懒回收（过期 running → pending）
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    lease_exp = item.lease_expires_at
    if lease_exp is not None and lease_exp.tzinfo is None:
        lease_exp = lease_exp.replace(tzinfo=timezone.utc)
    if item.status == "running" and lease_exp and lease_exp < now:
        item.status = "pending"
        item.lease_by = None
        item.lease_expires_at = None

    if item.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"work item not claimable: status={item.status}, holder={item.lease_by}",
        )

    item.status = "running"
    item.lease_by = body.by
    from datetime import timedelta
    item.lease_expires_at = now + timedelta(seconds=WORK_LEASE_TTL)
    item.updated_at = now
    await db.commit()
    await db.refresh(item)
    return public_view(item)


@work_router.post("/{work_id}/complete", response_model=WorkResponse)
async def complete_work(
    work_id: str,
    body: WorkCompleteBody,
    db: AsyncSession = Depends(get_db),
    _token: str = Depends(require_write_token),
    request: Request = None,
):
    # 敏感隔离阶段 3 写闸：隐藏工作项 ⇒ 403（响应 public_view 会回显 payload）。
    _existing = await db.get(WorkItem, work_id)
    if _existing is not None and await hidden_work_ref(db, _existing, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    try:
        item = await wq.complete(
            db,
            work_id=work_id,
            by=body.by,
            result=body.result,
            tokens_used=body.tokens_used,
        )
    except HTTPException as e:
        if e.status_code == 409:
            # conflict 态转移已 flush，提交以保留（§5.3.6③ 不后写赢，留痕给人复审）
            await db.commit()
        raise
    await db.commit()
    await db.refresh(item)
    return public_view(item)


@work_router.post("/{work_id}/fail", response_model=WorkResponse)
async def fail_work(
    work_id: str,
    body: WorkFailBody,
    db: AsyncSession = Depends(get_db),
    _token: str = Depends(require_write_token),
    request: Request = None,
):
    # 敏感隔离阶段 3 写闸：隐藏工作项 ⇒ 403（响应 public_view 会回显 payload）。
    _existing = await db.get(WorkItem, work_id)
    if _existing is not None and await hidden_work_ref(db, _existing, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    try:
        item = await wq.fail(db, work_id=work_id, error=body.error)
    except HTTPException:
        await db.rollback()
        raise
    await db.commit()
    await db.refresh(item)
    return public_view(item)


# ---------------------------------------------------------------------------
# writer lease（外部 agent 互斥）
# ---------------------------------------------------------------------------

@agent_router.post("/acquire")
async def agent_acquire(
    body: AgentAcquireBody,
    db: AsyncSession = Depends(get_db),
    _token: str = Depends(require_write_token),
):
    """抢占 / **续租** / **接管**写者租约（卡 9e5905e5 的 F-L2/L4 收口）。

    · 无租约或已过期 ⇒ 直接拿到；
    · **同一 holder** ⇒ **续租**（刷新 TTL；修前本人再 acquire 也 409，长任务只能「到期后重抢」）；
    · 被别人占着且未过期 + 给了 takeover_reason ⇒ **接管**，并落一条 activity 留痕
      （action=lease_takeover，带 from/to/reason）—— 从「全员停摆」变成「可接管且可审计」；
    · 被占且没给理由 ⇒ **409**（CLI 退出码非 0，退避不硬抢）。
    """
    _check_agent_name(body.name)
    # F-L8：传了 epoch ⇒ 先校验它仍然有效（防僵尸写入：拿着旧 epoch 的人不该续租成功）
    if body.epoch is not None and not await wl.validate_epoch(db, epoch=body.epoch):
        return JSONResponse(
            status_code=409,
            content={"acquired": False, "reason": "epoch_stale",
                     "detail": "传入的 epoch 已失效（租约已被他人接管或已过期）—— 请重新 acquire"},
        )
    result = await wl.acquire(
        db, holder=body.name, ttl=body.ttl, takeover_reason=body.takeover_reason,
    )
    if result.get("took_over_from"):
        # F-L3：接管**必须留痕**（修前接管前后 activity 0 → 0，谁抢了谁的完全不可查）
        await record_activity(
            db,
            actor=body.name,
            action="lease_takeover",
            note=(f"租约接管：{result['took_over_from']} → {body.name}"
                  f"（理由：{result.get('takeover_reason', '')}）"),
            detail={
                "endpoint": "POST /api/agent/acquire",
                "from_holder": result["took_over_from"],
                "to_holder": body.name,
                "reason": result.get("takeover_reason"),
            },
        )
    await db.commit()
    if result["acquired"]:
        return result
    # 被占用 → 409；body 平铺（不包 detail）便于 agent 解析
    return JSONResponse(status_code=409, content=result)


@agent_router.post("/release")
async def agent_release(
    body: AgentReleaseBody,
    db: AsyncSession = Depends(get_db),
    _token: str = Depends(require_write_token),
):
    """释放租约（仅持有人）。

    卡 9e5905e5 / F-L6：修前「没释放」返回 **200 {"released": false}** —— 与 acquire 用 409
    表达失败**口径不一致**，调用方（尤其脚本）会把「我没持有」误读成「释放成功」。
    现在统一：没释放 ⇒ **409**（与 acquire 的「被占用」同码同语义：你没拿到/没持有）。
    """
    _check_agent_name(body.name)
    released = await wl.release(db, holder=body.name)
    await db.commit()
    if not released:
        return JSONResponse(
            status_code=409,
            content={"released": False, "reason": "not_holder",
                     "detail": f"{body.name} 当前不持有写者租约（或租约已过期/已被他人接管）"},
        )
    return {"released": True}


#: 本端点接受的 query 参数名（守卫见 query_guard；卡 9e5905e5 加 raw 时**被守卫测试抓到漏挂**）。
_AGENT_STATUS_PARAMS = frozenset({"raw"})


@agent_router.get("/status", response_model=AgentStatusResponse)
async def agent_status(
    request: Request,
    db: AsyncSession = Depends(get_db),
    raw: bool = Query(default=False, description="true = 不过滤过期（含 is_expired/stale_seconds）"),
):
    """当前租约状态。

    卡 9e5905e5 / F-L5：**过期即视为无租约**（返回全 null）—— 修前只看 holder 非空 ⇒
    过期租约仍报 holder（本轮实测两次：`remaining_seconds: 0` 但 holder 有值），
    读 status 的 agent 会以为有人在值而**退避**（影响是反向的：看起来被占、其实可抢）。

    `?raw=true` 保留「看得见僵死行」的能力（`is_expired` / `stale_seconds`），供巡检/看板区分
    「无租约 / 正常持有 / **僵死持有**」三态。
    """
    reject_unknown_query(request, _AGENT_STATUS_PARAMS, endpoint="GET /api/agent/status")
    s = await wl.status_raw(db) if raw else await wl.status(db)
    if s is None:
        return AgentStatusResponse()
    # ★ **方案 B' 第 2 件（卡 d0a2513d，5/5 多角色通过）：不再广播 epoch**。
    #    修前它**无凭据可读**（本端点整组没有鉴权依赖）=> 等于把内部凭据贴在墙上。
    #    ⚠️ **不是「置 null」而是「移除」** —— 复核者实测：置 null 时键仍在，
    #      presence-only 变异会漏网（判据「键不存在」会红、判据「值为空」会绿）。
    #    语义：epoch 是 **fencing token**（调用方 acquire 时自己拿到、用来防僵尸写入），
    #    **不需要任何读端点回显它**。`acquire` 成功响应**保留**（那是唯一的合法交付点）。
    return AgentStatusResponse(
        holder=s["holder"],
        acquired_at=s["acquired_at"],
        expires_at=s["expires_at"],
        remaining_seconds=s["remaining_seconds"],
        # 只有 raw 视图会带这两个键（默认视图已把过期过滤掉）
        is_expired=s.get("is_expired"),
        stale_seconds=s.get("stale_seconds"),
    )


# ---------------------------------------------------------------------------
# T-54：机读操作契约
# ---------------------------------------------------------------------------

@agent_router.get("/policy")
async def agent_policy():
    """操作契约（只读、无副作用、免 token）—— 任何 agent 接入 tridea 的第一站。

    内容全部来自 app/constants.py，由 app/policy.py 组装（单一来源；文档不再复制一份）。
    tests/test_t54_policy.py 的 parity 断言守住「端点 == 常量」，防两处漂移。
    """
    return build_policy()
