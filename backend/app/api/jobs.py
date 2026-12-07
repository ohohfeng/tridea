from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.query_guard import reject_unknown_query
from app.api.tasks_ext import require_write_token
from app.database import get_db
# 敏感隔离阶段 2（总卡 267e64a4）：作业读路径过滤（payload/result 的常量归属键）。
from app.sensitivity import (
    WRITE_FORBIDDEN_DETAIL,
    hidden_job_ref,
    is_privileged_request,
    visible_job_clause,
)
from app.models.job import Job
from app.schemas.job import JobList, JobResponse
from app.services.jobs import request_cancel, retry_job

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


#: 本端点接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
_JOBS_LIST_PARAMS = frozenset({"page", "size", "status", "job_type"})


@router.get("", response_model=JobList)
async def list_jobs(
    request: Request,
    page: int = 1,
    size: int = 20,
    status: str | None = None,
    job_type: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    reject_unknown_query(request, _JOBS_LIST_PARAMS, endpoint="GET /api/jobs")
    # 身份只判一次：过滤条件与响应装配共用同一个 privileged 值（避免两处判断漂移）。
    privileged = is_privileged_request(request)
    query = select(Job)
    # 敏感隔离阶段 2：普通身份看不到归属敏感项目的作业（payload 的 project_id/note_id/
    # task_id/spec_id + result 的 result_id/combo_ids/note_id）。条件加在 total 之前 ⇒
    # total 与 items 同口径（总数差会泄漏敏感作业条数）。
    if not privileged:
        query = query.where(visible_job_clause())
    if status:
        query = query.where(Job.status == status)
    if job_type:
        query = query.where(Job.job_type == job_type)
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    result = await db.execute(
        query.order_by(Job.created_at.desc()).offset((page - 1) * size).limit(size)
    )
    # 响应装配唯一入口：普通身份对"无可判定归属"的作业隐藏 result / error_message
    # （task-20；列表与详情同口径）。
    return JobList.from_jobs(
        list(result.scalars().all()), total=total or 0, privileged=privileged
    )


@router.get("/{job_id}", response_model=JobResponse)
async def get_job(job_id: str, db: AsyncSession = Depends(get_db), request: Request = None):
    privileged = is_privileged_request(request)
    job = await db.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    # 敏感隔离阶段 2：不可见 ⇒ 404（与"作业不存在"逐字相同）。
    # 逐个复核可见性（用与列表**同一个**条件，避免"列表隐藏、详情直取"的旁路）：
    # 这里用单行查询带上条件，命中 = 可见。
    if not privileged:
        visible = await db.scalar(
            select(Job.id).where(Job.id == job_id, visible_job_clause())
        )
        if not visible:
            raise HTTPException(status_code=404, detail="Job not found")
    return JobResponse.from_job(job, privileged=privileged)


@router.post("/{job_id}/cancel", response_model=JobResponse, dependencies=[Depends(require_write_token)])
async def cancel_job(job_id: str, db: AsyncSession = Depends(get_db), request: Request = None):
    privileged = is_privileged_request(request)
    job = await db.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    # 敏感隔离阶段 3 写闸：隐藏作业 ⇒ 403（读侧 404；取消会改作业状态）。
    if await hidden_job_ref(db, job, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    job = await request_cancel(db, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    # 与读端点**同一**装配口径：取消响应不得成为 result/error_message 的旁路。
    return JobResponse.from_job(job, privileged=privileged)


@router.post("/{job_id}/retry", response_model=JobResponse, dependencies=[Depends(require_write_token)])
async def retry_failed_job(job_id: str, db: AsyncSession = Depends(get_db), request: Request = None):
    privileged = is_privileged_request(request)
    existing = await db.get(Job, job_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Job not found")
    # 敏感隔离阶段 3 写闸：隐藏作业 ⇒ 403（读侧 404；重试会让隐藏 payload 再跑一次）。
    if await hidden_job_ref(db, existing, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    if existing.status not in ("failed", "cancelled"):
        raise HTTPException(status_code=409, detail="Only failed or cancelled jobs can be retried")
    job = await retry_job(db, job_id)
    # 与读端点**同一**装配口径（重试会清空 result，但口径必须一致，防后续改动开旁路）。
    return JobResponse.from_job(job, privileged=privileged)
