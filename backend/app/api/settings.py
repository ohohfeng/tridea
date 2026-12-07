import logging
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.query_guard import reject_unknown_query
from app.api.tasks_ext import _expected_token, current_actor_binding, require_write_token
from app.config import set_enabled_search_engines
from app.constants import UNATTRIBUTED_ACTOR
from app.database import get_db, is_sqlite_busy_error
# 敏感隔离阶段 2（总卡 267e64a4）：用量按 actor 聚合自 activity_log ⇒ 与审计流同一收窄。
from app.sensitivity import is_privileged_request, visible_activity_clause
from app.models.activity import ActivityLog
from app.models.settings import ScheduleConfig
from app.schemas.settings import ScheduleConfigResponse, ScheduleConfigUpdate

logger = logging.getLogger("tridea.settings")


class _SettingsRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        if "PUT" not in (self.methods or ()):
            return handler

        async def put(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                # FastAPI 的默认错误含 input，可能回显提交的 Key 或 URL。
                detail = [{k: error[k] for k in ("loc", "msg", "type")} for error in exc.errors()]
                raise HTTPException(status_code=422, detail=detail) from None

        return put


router = APIRouter(prefix="/api/settings", tags=["settings"], route_class=_SettingsRoute)


def _key_hint(key: str) -> str:
    """v4 P1: 凭据安全 —— 只暴露尾 4 位掩码，绝不回传原文。"""
    if not key:
        return ""
    if len(key) <= 4:
        return "****"
    return f"****{key[-4:]}"


def _to_response(config: ScheduleConfig) -> ScheduleConfigResponse:
    """把 DB 模型转成响应对象；key 原文替换为 '' + hint + has_ 布尔。"""
    return ScheduleConfigResponse(
        id=config.id,
        enabled=config.enabled,
        auto_fanout_enabled=config.auto_fanout_enabled,
        interval_value=config.interval_value,
        interval_unit=config.interval_unit,
        chat_base_url=config.chat_base_url,
        chat_api_key="",
        chat_api_key_hint=_key_hint(config.chat_api_key),
        has_chat_api_key=bool(config.chat_api_key),
        chat_model=config.chat_model,
        embed_base_url=config.embed_base_url,
        embed_api_key="",
        embed_api_key_hint=_key_hint(config.embed_api_key),
        has_embed_api_key=bool(config.embed_api_key),
        embed_model=config.embed_model,
        combo_threshold=config.combo_threshold,
        merge_threshold=config.merge_threshold,
        max_combos=config.max_combos,
        auto_combo_top_k=config.auto_combo_top_k,
        auto_combo_value_threshold=config.auto_combo_value_threshold,
        auto_combo_max_per_note=config.auto_combo_max_per_note,
        last_run_at=config.last_run_at,
        file_scan_enabled=config.file_scan_enabled,
        file_scan_interval_hours=config.file_scan_interval_hours,
        file_scan_last_run_at=config.file_scan_last_run_at,
        created_at=config.created_at,
        updated_at=config.updated_at,
        search_engines=config.search_engines or ["github"],
    )


def _default_config() -> ScheduleConfig:
    # SQLAlchemy 的列默认值在 INSERT 才生效。GET 只返回同口径的暂态配置。
    defaults = ScheduleConfigUpdate(enabled=False, search_engines=["github"]).model_dump()
    return ScheduleConfig(**defaults)


def _audit_actor(actor_from_token: str) -> str:
    # 依赖的 human 可能只是开放模式或未绑定令牌的占位，不是身份。
    if not isinstance(actor_from_token, str) or not _expected_token():
        return UNATTRIBUTED_ACTOR
    binding = current_actor_binding()
    if binding.enabled and binding.token_actor == actor_from_token:
        return actor_from_token
    return UNATTRIBUTED_ACTOR


def _apply_update(config: ScheduleConfig, data: ScheduleConfigUpdate) -> list[str]:
    changed = []
    for field, value in data.model_dump().items():
        if field in {"chat_api_key", "embed_api_key"} and not value.strip():
            continue  # Key 留空表示保留，不写空值，也不计入修改清单。
        if field == "search_engines" and value is None:
            continue
        if value != getattr(config, field):
            setattr(config, field, value)
            changed.append(field)
    return sorted(changed)


#: 各只读端点接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
_SCHEDULE_GET_PARAMS: frozenset[str] = frozenset()
_USAGE_GET_PARAMS = frozenset({"days"})


@router.get("/schedule", response_model=ScheduleConfigResponse)
async def get_schedule_config(
    request: Request, db: AsyncSession = Depends(get_db)
):
    reject_unknown_query(request, _SCHEDULE_GET_PARAMS, endpoint="GET /api/settings/schedule")
    config = await db.scalar(select(ScheduleConfig).limit(1))
    return _to_response(config if config is not None else _default_config())


@router.put("/schedule", response_model=ScheduleConfigResponse)
async def update_schedule_config(
    data: ScheduleConfigUpdate,
    db: AsyncSession = Depends(get_db),
    actor_from_token: str = Depends(require_write_token),
):
    actor = _audit_actor(actor_from_token)
    try:
        config = await db.scalar(select(ScheduleConfig).limit(1))
        if config is None:
            config = _default_config()
            db.add(config)
        changed_keys = _apply_update(config, data)
        db.add(ActivityLog(
            actor=actor,
            action="settings_schedule_update",
            detail={"changed_keys": changed_keys},
        ))
        await db.flush()
        response = _to_response(config)
        await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        if is_sqlite_busy_error(exc):
            raise
        # SQLAlchemy 异常可包含原 SQL 参数，不能向客户端或日志输出。
        logger.error("Schedule settings transaction failed")
        raise HTTPException(status_code=500, detail="Schedule settings could not be saved") from None

    if data.search_engines is not None:
        set_enabled_search_engines(data.search_engines)
    return response


@router.get("/usage")
async def get_usage_summary(
    request: Request, days: int = 7, db: AsyncSession = Depends(get_db)
):
    """用量与归因（v4 §5.6.3「tridea 出钱，agent 背账」）。

    按 actor 聚合 activity_log，回答"谁在本周动了多少"。

    ⚠️ 诚实边界（不要在前端假装有数据）：`ActivityLog` 目前**没有 token 字段**——
    token 只记在 `AppSpec.total_input/output_tokens` 上，且与 writer 无关联。
    所以本端点**只能出调用次数与最后活跃**，token 列恒为 null，
    前端须显式标注"待接入"而不是填 0 冒充真实数据。
    """
    reject_unknown_query(request, _USAGE_GET_PARAMS, endpoint="GET /api/settings/usage")
    since = datetime.utcnow() - timedelta(days=max(1, min(days, 90)))
    usage_conds = [ActivityLog.created_at >= since]
    # 敏感隔离阶段 2：普通身份的用量聚合不能把敏感项目的活动计入 —— 调用次数/最后活跃
    # 时间本身就是"敏感项目最近有没有在动"的信息。与 /api/activity 同源条件。
    if not is_privileged_request(request):
        usage_conds.append(visible_activity_clause())
    rows = await db.execute(
        select(
            ActivityLog.actor,
            func.count().label("calls"),
            func.max(ActivityLog.created_at).label("last_active"),
        )
        .where(*usage_conds)
        .group_by(ActivityLog.actor)
        .order_by(func.count().desc())
    )
    items = [
        {
            "actor": actor or "unknown",
            "calls": calls or 0,
            "tokens": None,  # 见 docstring：字段待接入，勿伪造
            "last_active": last.isoformat() if last else None,
        }
        for actor, calls, last in rows.all()
    ]
    return {
        "window_days": days,
        "since": since.isoformat(),
        "token_attribution": False,  # 前端据此显示"token 待接入"提示
        "items": items,
    }
