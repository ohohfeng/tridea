from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.sensitivity import job_has_determinable_attribution

#: 普通身份对"无可判定归属"作业的 `result` 占位标记（见 `JobResponse.from_job`）。
#:
#: 用显式标记而不是空 `{}`：调用方/测试能机械区分"作业本来没有结果"与"结果被隐藏"，
#: 同时保持 `result` 的 `dict` 类型不变（前端/CLI 既有消费面不因 None 崩）。
REDACTED_JOB_RESULT: dict = {"redacted": True}


class JobResponse(BaseModel):
    id: str
    job_type: str
    status: str
    progress: float
    stage: str
    result: dict = Field(default_factory=dict)
    result_type: str | None = None
    result_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    attempt: int
    max_attempts: int
    cancel_requested_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def from_job(cls, job, *, privileged: bool) -> "JobResponse":
        """**作业响应装配唯一入口**：普通身份隐藏无可判定归属作业的内容面。

        `result`（作业自由 JSON / 跨项目聚合）与 `error_message`（异常原文截断）不在
        `visible_job_clause()` 的约束里；归属是否可判定由
        `job_has_determinable_attribution()` 用**与过滤条件同一组**归属键判断：

        · 无可判定归属（`req_derivation_sync` / `file_scan` / `embedding_backfill` 等）
          ⇒ 普通身份只拿 `{"redacted": true}` + `error_message=None`（列表/详情/取消/
          重试**同口径**，否则写路径响应会变成读侧隐藏的旁路）；
        · 有可判定归属 ⇒ 沿用既有可见性：归属隐藏的作业整行不可见（列表不出现、
          详情 404，由端点过滤负责），可见的作业原样返回（含 `result` / `error_message`）。

        特权身份不筛（它本来就看得见全部）。**所有**返回 `JobResponse` 的端点都必须
        走这里，避免"逐端点散落"再漏一个。
        """
        response = cls.model_validate(job)
        if not privileged and not job_has_determinable_attribution(job):
            response.result = dict(REDACTED_JOB_RESULT)
            response.error_message = None
        return response


class JobList(BaseModel):
    items: list[JobResponse]
    total: int

    @classmethod
    def from_jobs(cls, jobs, *, total: int, privileged: bool) -> "JobList":
        """列表装配入口：与 `JobResponse.from_job` 同一口径（total 语义不变）。"""
        return cls(
            items=[JobResponse.from_job(job, privileged=privileged) for job in jobs],
            total=total,
        )