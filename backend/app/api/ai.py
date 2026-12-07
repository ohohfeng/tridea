from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.llm import create_llm
from app.api.query_guard import reject_unknown_query
from app.api.tasks_ext import require_write_token
from app.database import get_db
# 敏感隔离阶段 2（总卡 267e64a4）：方案读路径过滤。
from app.sensitivity import (
    WRITE_FORBIDDEN_DETAIL,
    hidden_combo_ref,
    hidden_from_request,
    is_privileged_request,
    require_write_visible,
    visible_child_clause,
)
from app.models.app_spec import AppSpec
from app.schemas.app_spec import (
    AppSpecList,
    AppSpecListItem,
    AppSpecResponse,
    AppSpecThreadItem,
    AppSpecUpdateRequest,
    RecommendRequest,
    RecommendResponse,
    RegenerateRequest,
    RegenerateResponse,
)
from app.services.activity import record_activity
from app.services.jobs import create_job
from app.services.lease_gate import _actor_from, require_lease_for
from app.services.spec_generation import load_project_context

router = APIRouter(prefix="/api/ai", tags=["ai"])


class TestLLMRequest(BaseModel):
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o"
    target: str = "chat"


class TestLLMResponse(BaseModel):
    success: bool
    message: str
    model: Optional[str] = None


@router.post("/recommend", response_model=RecommendResponse, status_code=202,
             dependencies=[Depends(require_write_token)])
async def recommend_app(data: RecommendRequest, db: AsyncSession = Depends(get_db),
                        request: Request = None):
    # 敏感隔离阶段 3 写闸：归属隐藏项目 ⇒ 403（否则后台生成会把隐藏项目档案
    # direction/pain_points 注入 prompt —— 生成器是身份无关的，只有入口能拦）。
    await require_write_visible(db, request, project_id=data.project_id)
    # T-48（P4-1）主闸：加锁项目拒绝被归属 —— 立即 409，不入队、不浪费一次 LLM job。
    # 语义与位置对称参照 insights.py 的加锁校验（锁 = 唯一总闸，无 kind 例外）。
    # 服务层在落库前还有第二层 409（异步 job 的 TOCTOU 防护）。
    if data.project_id:
        await load_project_context(db, data.project_id)
    job = await create_job(
        db,
        job_type="spec_generate",
        payload=data.model_dump(mode="json"),
        max_attempts=2,
    )
    return RecommendResponse(job_id=job.id, status=job.status)


# 调用方提供的连接参数会用于真正的 chat/embedding 请求，须先过写令牌边界。
@router.post("/test-llm", response_model=TestLLMResponse, dependencies=[Depends(require_write_token)])
async def test_llm_connection(data: TestLLMRequest):
    if data.target == "embed":
        llm = create_llm(
            embed_base_url=data.base_url,
            embed_api_key=data.api_key,
            embed_model=data.model,
        )
    else:
        llm = create_llm(
            chat_base_url=data.base_url,
            chat_api_key=data.api_key,
            chat_model=data.model,
        )
    result = await llm.test_connection(model=data.model, target=data.target)
    return TestLLMResponse(
        success=result["success"],
        message=result["message"],
        model=result["model"],
    )


def _spec_summary(md: str, limit: int = 120) -> str:
    """列表摘要（确定性产出，与前端旧口径同源）：剥掉 markdown 标记取纯文本前 N 字。"""
    import re

    text = re.sub(r"[#*`>\-\[\]()]", "", md or "").replace("\n", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


#: 本端点接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
_SPECS_LIST_PARAMS = frozenset({"page", "size"})


@router.get("/specs", response_model=AppSpecList)
async def list_specs(
    request: Request, page: int = 1, size: int = 20, db: AsyncSession = Depends(get_db)
):
    reject_unknown_query(request, _SPECS_LIST_PARAMS, endpoint="GET /api/ai/specs")
    query = select(AppSpec)
    # 敏感隔离阶段 2：普通身份看不到敏感项目的方案（未归属方案仍可见）。
    # 条件加在 total 的子查询之前 ⇒ total 与 items 同口径。
    if not is_privileged_request(request):
        query = query.where(visible_child_clause(AppSpec))
    query = query.order_by(AppSpec.created_at.desc())
    total_q = select(func.count()).select_from(query.subquery())
    total = await db.scalar(total_q)
    offset = (page - 1) * size
    query = query.offset(offset).limit(size)
    result = await db.execute(query)
    items = result.scalars().all()
    # S7 残留修复：列表响应不再携带 spec_markdown 全文（详情接口已有），
    # 每条由后端产出 summary 纯文本摘要，前端列表卡只做映射。
    out = []
    for s in items:
        item = AppSpecListItem.model_validate(s)
        item.summary = _spec_summary(s.spec_markdown)
        out.append(item)
    return AppSpecList(items=out, total=total or 0)


@router.get("/specs/{spec_id}", response_model=AppSpecResponse)
async def get_spec(spec_id: str, db: AsyncSession = Depends(get_db), request: Request = None):
    """单个方案详情

    ⚠️ 敏感隔离阶段 2：普通身份读敏感项目的方案 ⇒ 404，与"方案不存在"逐字相同。
    """
    spec = await db.get(AppSpec, spec_id)
    if not spec:
        raise HTTPException(status_code=404, detail="Spec not found")
    if await hidden_from_request(db, spec.project_id, request):
        raise HTTPException(status_code=404, detail="Spec not found")
    return AppSpecResponse.model_validate(spec)


@router.patch("/specs/{spec_id}", response_model=AppSpecResponse, dependencies=[Depends(require_write_token)])
async def update_spec(
    spec_id: str, data: AppSpecUpdateRequest, db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    """修改方案的用户输入描述(持久化用户编辑)"""
    spec = await db.get(AppSpec, spec_id)
    if not spec:
        raise HTTPException(status_code=404, detail="Spec not found")
    # 敏感隔离阶段 3 写闸：隐藏方案 ⇒ 403（读侧 404 / 写侧 403 的既定不对称）。
    if await hidden_from_request(db, spec.project_id, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    if data.user_prompt is not None:
        spec.user_prompt = data.user_prompt
    await db.commit()
    await db.refresh(spec)
    return AppSpecResponse.model_validate(spec)


@router.delete("/specs/{spec_id}", dependencies=[Depends(require_write_token)])
async def delete_spec(
    spec_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """删除方案。

    同时清理:
    1. DB 记录(硬删除)
    2. 关联的 docs/generated/*.md 文件(若存在)

    注意:只删当前这一条,不影响同 thread 的其他版本。

    卡 67ba210c（老板 2026-10-04 裁决「只拦高风险写」）：**删数据属高风险** ⇒
    当有人当值时要求持租约；**无活跃租约时零行为变化**（不拦）。
    """
    await require_lease_for(db, actor=_actor_from(request), action="delete_spec")
    spec = await db.get(AppSpec, spec_id)
    if not spec:
        raise HTTPException(status_code=404, detail="Spec not found")
    # 敏感隔离阶段 3 写闸：隐藏方案 ⇒ 403（读侧 404）。
    if await hidden_from_request(db, spec.project_id, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)

    doc_path = spec.doc_path
    await db.delete(spec)
    # ★ **卡 81438d85（2026-10-08）：删方案必须留痕**（修前 `ai.py` 的 `record_activity` 命中 0）。
    #    ⚠️ **必须在 `db.delete(spec)` 之后、`commit()` 之前** ——
    #      `record_activity` 自己不 commit，与业务变更同事务提交才原子一致。
    await record_activity(
        db,
        actor=_actor_from(request) or "unattributed",
        action="delete_spec",
        note="删除方案（硬删）",
        detail={"spec_id": spec_id, "doc_path": doc_path},
    )
    await db.commit()

    # 删除关联的 md 文件(失败不阻断删除流程,只记录)
    deleted_file = False
    if doc_path:
        try:
            import os
            if os.path.exists(doc_path):
                os.remove(doc_path)
                deleted_file = True
        except OSError:
            pass  # 文件删除失败不报错,DB 已删,文件可后续手动清理

    return {"success": True, "deleted_file": deleted_file}


#: 本端点接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
_SPEC_THREAD_PARAMS: frozenset[str] = frozenset()


@router.get("/specs/{spec_id}/thread", response_model=list[AppSpecThreadItem])
async def get_spec_thread(
    request: Request, spec_id: str, db: AsyncSession = Depends(get_db)
):
    """获取该方案所属会话的全部版本(按时间正序)"""
    reject_unknown_query(request, _SPEC_THREAD_PARAMS, endpoint="GET /api/ai/specs/{id}/thread")
    spec = await db.get(AppSpec, spec_id)
    if not spec:
        raise HTTPException(status_code=404, detail="Spec not found")
    # 敏感隔离阶段 2：入口方案不可见 ⇒ 404；会话内其它版本也只回可见的
    # （同一会话理论上同项目，但 session 数据不由本端点保证，收窄一次更稳）。
    privileged = is_privileged_request(request)
    if await hidden_from_request(db, spec.project_id, request):
        raise HTTPException(status_code=404, detail="Spec not found")
    if not spec.thread_id:
        # 旧数据没有 thread_id,视为单版本会话
        return [AppSpecThreadItem(
            id=spec.id, name=spec.name,
            feasibility_score=spec.feasibility_score,
            status=spec.status, created_at=spec.created_at,
            user_prompt=spec.user_prompt, parent_spec_id=spec.parent_spec_id,
            is_current=True,
        )]
    q = (
        select(AppSpec)
        .where(AppSpec.thread_id == spec.thread_id)
        .where(visible_child_clause(AppSpec, privileged=privileged))
        .order_by(AppSpec.created_at.asc())
    )
    result = await db.execute(q)
    versions = result.scalars().all()
    # 会话内最新一条视为 current
    latest_id = versions[-1].id if versions else None
    return [
        AppSpecThreadItem(
            id=v.id, name=v.name,
            feasibility_score=v.feasibility_score,
            status=v.status, created_at=v.created_at,
            user_prompt=v.user_prompt, parent_spec_id=v.parent_spec_id,
            is_current=(v.id == latest_id),
        )
        for v in versions
    ]


@router.post("/specs/{spec_id}/regenerate", response_model=RegenerateResponse, status_code=202,
             dependencies=[Depends(require_write_token)])
async def regenerate_spec(
    spec_id: str, data: RegenerateRequest, db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    """创建基于历史版本重新生成的持久化任务。"""
    spec = await db.get(AppSpec, spec_id)
    if not spec:
        raise HTTPException(status_code=404, detail="Spec not found")
    # 敏感隔离阶段 3（卡面 B 组点名）：隐藏方案 ⇒ **404 而不是 403/202** —— 本端点
    # 语义是"读旧方案再派生新方案"，属读式 POST；读规则是"不可见 = 不存在"，
    # 且必须在**入队之前**返回（202 会让调用方以为任务已创建）。
    if await hidden_from_request(db, spec.project_id, request):
        raise HTTPException(status_code=404, detail="Spec not found")
    # T-48b R1：regenerate 继承 previous 归属，必须与 recommend 入口对称地过锁闸门。
    # 入队前校验 → 加锁立即 409（不把 409 藏在 job 里，前端能拿到文案）。
    # 服务层 regenerate_spec 还有第二层（异步 job 的 TOCTOU 防护）。
    if spec.project_id:
        await load_project_context(db, spec.project_id)
    payload = data.model_dump(mode="json")
    payload["spec_id"] = spec_id
    job = await create_job(
        db,
        job_type="spec_regenerate",
        payload=payload,
        max_attempts=2,
        dedup_key=spec_id,
    )
    return RegenerateResponse(job_id=job.id, status=job.status)
