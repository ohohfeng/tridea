import logging

from app.database import get_async_session
from app.models.app_spec import AppSpec
from app.schemas.app_spec import RecommendRequest, RegenerateRequest
from app.sensitivity import hidden_project_ref
from app.services.jobs import JobContext, register_job_handler
from app.services.spec_generation import (
    SensitiveResourceError,
    generate_spec,
    regenerate_spec,
)

logger = logging.getLogger("tridea.spec_jobs")


def _result_payload(result) -> dict:
    payload = {
        "result_type": "app_spec",
        "result_id": result.app_spec.id,
        "summary": result.summary,
        "rounds_used": result.rounds_used,
        "truncated": result.truncated,
    }
    if result.comparison is not None:
        payload["comparison"] = result.comparison
    return payload


def _skipped_payload(reason: str) -> dict:
    """跳过结果（不落方案、不调 LLM）：结构化 reasons 便于审计与客户端区分。

    `result_type` 保持 app_spec（改类型会让既有 job 结果消费面误判），
    `status="skipped"` + `reason` 是新增键 —— 既有读取方只认 result_id/summary 等键，
    对 skipped 结果本来就没有 result_id（没有产出新方案）。
    """
    return {
        "result_type": "app_spec",
        "status": "skipped",
        "reason": reason,
        "result_id": None,
        "summary": "",
        "rounds_used": 0,
        "truncated": False,
    }


async def handle_spec_generate(context: JobContext, payload: dict) -> dict:
    await context.update(progress=0.05, stage="selecting_combos")
    session_factory = get_async_session()
    async with session_factory() as db:
        data = RecommendRequest.model_validate(payload)
        # ── 敏感隔离（task-18）：spec job 的 TOCTOU 第一层 ────────────────────────
        # 入队时项目可能还是普通的，执行时已敏感 ⇒ 身份无关 job 直接跳过：
        # 不进 `_select_combos`、不注入项目档案、不调 LLM、不落新方案。
        if await hidden_project_ref(db, data.project_id):
            logger.info(
                "SENSITIVE_SKIP job=spec_generate stage=precheck reason=hidden_project "
                "project_id=%s", (data.project_id or "")[:8],
            )
            return _skipped_payload("hidden_project")
        try:
            result = await generate_spec(
                db,
                data,
                progress_callback=lambda progress, stage: context.update(progress=progress, stage=stage),
                cancel_callback=context.check_cancelled,
                source_job_id=context.job_id,
            )
        except SensitiveResourceError:
            # 第二层（服务层 `_ensure_project_visible`）在取数期间发现归属隐藏。
            logger.info(
                "SENSITIVE_SKIP job=spec_generate stage=service_guard reason=hidden_project "
                "project_id=%s", (data.project_id or "")[:8],
            )
            return _skipped_payload("hidden_project")
    return _result_payload(result)


async def handle_spec_regenerate(context: JobContext, payload: dict) -> dict:
    spec_id = str(payload.pop("spec_id"))
    await context.update(progress=0.05, stage="loading_previous_spec")
    session_factory = get_async_session()
    async with session_factory() as db:
        # ── 敏感隔离（task-18）：spec regenerate 的 TOCTOU 第一层 ──────────────────
        # 旧方案正文会作为 previous_spec 原样进 prompt ⇒ 归属隐藏项目的旧方案
        # 一个字节都不能发给 LLM，也不落新方案。
        previous = await db.get(AppSpec, spec_id)
        if previous is not None and await hidden_project_ref(db, previous.project_id):
            logger.info(
                "SENSITIVE_SKIP job=spec_regenerate stage=precheck reason=hidden_project "
                "spec_id=%s", spec_id[:8],
            )
            return _skipped_payload("hidden_project")
        try:
            result = await regenerate_spec(
                db,
                spec_id,
                RegenerateRequest.model_validate(payload),
                progress_callback=lambda progress, stage: context.update(progress=progress, stage=stage),
                cancel_callback=context.check_cancelled,
                source_job_id=context.job_id,
            )
        except SensitiveResourceError:
            logger.info(
                "SENSITIVE_SKIP job=spec_regenerate stage=service_guard reason=hidden_project "
                "spec_id=%s", spec_id[:8],
            )
            return _skipped_payload("hidden_project")
    return _result_payload(result)


def register_spec_job_handlers() -> None:
    register_job_handler("spec_generate", handle_spec_generate)
    register_job_handler("spec_regenerate", handle_spec_regenerate)