import asyncio
import logging
import os
import random
import time
from datetime import UTC, datetime
from sqlalchemy import select, func
from app.database import get_async_session
from app.config import settings
from app.engine.derived_data import content_hash
from app.models.combo import Combo
from app.models.job import Job
from app.models.project import Project
from app.models.settings import ScheduleConfig
from app.models.note import Note
from app.services.jobs import ACTIVE_STATUSES, create_job
from app.services.issue_index import maybe_refresh_index
from app.sensitivity import hidden_project_ids, visible_child_clause

logger = logging.getLogger("tridea.scheduler")

CHECK_INTERVAL = 30

# ── issue 索引 6h 刷新（卡 8896068f，2026-10-26 迁入 tridea）────────────────
# 生成器在 app/services/issue_index.py；这里只负责"到期才跑 + 失败退避"。
# 刷新是网络 I/O，放线程跑，不阻塞调度循环；失败不会写坏文件（服务层原子写）。
ISSUE_INDEX_RETRY_SECONDS = 600
_issue_index_next_attempt = 0.0


def _issue_index_refresh_enabled() -> bool:
    """刷新只在容器内默认开启；宿主机直跑默认关闭（测试/本地不抓 Hindsight）。

    显式 env TRIDEA_ISSUE_INDEX_REFRESH=1/0 可覆盖（容器里也能关）。
    """
    flag = (os.environ.get("TRIDEA_ISSUE_INDEX_REFRESH") or "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    if flag in ("1", "true", "yes", "on"):
        return True
    return False  # External memory-service refresh requires explicit configuration.


async def _refresh_issue_index_if_due() -> None:
    """到期（或索引缺失/损坏）才刷新；新鲜时零网络请求。

    失败退避 10 分钟，不刷屏、不拖垮调度循环；文件保持旧值（前端按 stale_seconds 显示过期）。
    """
    global _issue_index_next_attempt
    if not _issue_index_refresh_enabled():
        return
    now = time.monotonic()
    if now < _issue_index_next_attempt:
        return
    try:
        payload = await asyncio.to_thread(maybe_refresh_index)
    except Exception as e:
        _issue_index_next_attempt = now + ISSUE_INDEX_RETRY_SECONDS
        logger.warning(
            "Issue index refresh failed (retry in %ss): %s",
            ISSUE_INDEX_RETRY_SECONDS, e,
        )
        return
    if payload:
        _issue_index_next_attempt = 0.0
        logger.info(
            "Issue index refreshed: %s ISS / %s memories",
            payload.get("iss_total"), payload.get("memories"),
        )


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _interval_to_seconds(value: int, unit: str) -> int:
    if unit == "minutes":
        return value * 60
    elif unit == "days":
        return value * 86400
    return value * 3600


async def enqueue_scheduled_combo(db, config: ScheduleConfig, now: datetime | None = None) -> Job | None:
    """Queue one scheduled auto-combo without executing the LLM in the scheduler."""
    now = now or utcnow()
    interval_sec = _interval_to_seconds(config.interval_value, config.interval_unit)
    if config.last_run_at is not None and (now - config.last_run_at).total_seconds() < interval_sec:
        return None

    total = await db.scalar(
        select(func.count()).select_from(Note).where(
            Note.is_active == True,
            Note.embedding_status == "ready",
            Note.embedding.isnot(None),
            # 敏感隔离（task-18）：自动融合是**身份无关**的后台作业 ⇒ 隐藏项目的纸条
            # 连候选集都不进（取数阶段排除，不是在发 LLM 前过滤）。随机 offset 的池子
            # 与 total 必须同一口径，否则会抽到隐藏纸条。
            visible_child_clause(Note),
        )
    )
    if not total:
        hidden_ready = int(
            await db.scalar(
                select(func.count()).select_from(Note).where(
                    Note.is_active == True,
                    Note.embedding_status == "ready",
                    Note.embedding.isnot(None),
                    Note.project_id.in_(hidden_project_ids()),
                )
            )
            or 0
        )
        if hidden_ready:
            logger.info(
                "SENSITIVE_SKIP job=auto_combo stage=select_source reason=hidden_project "
                "count=%s", hidden_ready,
            )
        logger.info("Scheduler: no notes with ready embeddings")
        return None

    # ── 每日闸（task-8 B）：今天读得完了就不再排新的一轮 ────────────────────────
    # 与 auto_combiner 内的每日闸**同口径**（都数今天产出的 combo）。放在调度侧的意义是：
    # 连 job 都不建，也就不会再有「跑了 165 秒、产 0 条」的空转。
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    created_today = int(
        await db.scalar(
            select(func.count()).select_from(Combo).where(Combo.created_at >= day_start)
        )
        or 0
    )
    day_limit = int(getattr(settings, "AUTO_COMBO_MAX_PER_DAY", 0) or 0)
    if day_limit > 0 and created_today >= day_limit:
        logger.info(
            "Scheduler: 今日已产出 %s 条，达到每日上限 %s，本轮不排 auto-combo",
            created_today,
            day_limit,
        )
        config.last_run_at = now
        await db.commit()
        return None

    offset = random.randint(0, total - 1)
    note = await db.scalar(
        select(Note).where(
            Note.is_active == True,
            Note.embedding_status == "ready",
            Note.embedding.isnot(None),
            visible_child_clause(Note),
        ).offset(offset).limit(1)
    )
    if not note:
        return None

    expected_hash = note.embedding_content_hash or content_hash(note.content)
    dedup_key = f"combo:{note.id}:{expected_hash[:32]}"

    # ── 空转治理（task-8 B / 2026-09-26）────────────────────────────────────────
    # 症状：notes 最后一条是 09-20，但 auto_combo 每 4 小时照跑、每轮 ~165 秒、产 5 条。
    # 根因**不在 dedup_key**：它只挡「同名 job 同时在飞」，job 跑完变 succeeded 就不再挡，
    # 下一轮窗口一到又建一条新 job，把同一份输入再融一次。
    # 机械判据：**这份输入已经产过、且产出仍活着 ⇒ 不再产**。
    #   · 「这份输入」= (note_id, embedding_content_hash)，正是 dedup_key 用的那对；
    #   · 「产出仍活着」= 存在 is_active 的 combo，其 source_job_id 指向本 dedup_key 的
    #     任一历史 auto_combo job（用既有 combos.source_job_id 反查，**不需要新增列**）。
    # 为什么是「产出仍活着」而不是「有没有跑过」：combo 被上游改动级联软删（is_active=0）后
    # 输入确实需要重算，那时必须放行 —— 否则真产出会被这条闸永久锁死。
    produced_ever = list(
        (
            await db.execute(
                select(Job.id).where(
                    Job.job_type == "auto_combo",
                    Job.dedup_key == dedup_key,
                    Job.status == "succeeded",
                )
            )
        ).scalars().all()
    )
    if produced_ever:
        alive = await db.scalar(
            select(func.count())
            .select_from(Combo)
            .where(
                Combo.is_active == True,  # noqa: E712
                Combo.source_job_id.in_(produced_ever),
            )
        )
        if alive:
            logger.info(
                "Scheduler: auto-combo 跳过 —— 该输入(%s/%s)已产出 %s 条活 combo，输入未变不再重跑",
                note.id[:8],
                expected_hash[:8],
                alive,
            )
            config.last_run_at = now
            await db.commit()
            return None

    job = await db.scalar(
        select(Job).where(
            Job.job_type == "auto_combo",
            Job.dedup_key == dedup_key,
            Job.status.in_(ACTIVE_STATUSES),
        ).order_by(Job.created_at.desc()).limit(1)
    )
    if not job:
        job = await create_job(
            db,
            job_type="auto_combo",
            payload={
                "note_id": note.id,
                "expected_hash": expected_hash,
                "chat_base_url": config.chat_base_url or "",
                "chat_api_key": config.chat_api_key or "",
                "chat_model": config.chat_model or "",
                "auto_combo_similarity_threshold": None,
                "auto_combo_dedup_threshold": None,
                "auto_combo_top_k": None,
                "auto_combo_value_threshold": None,
                "auto_combo_max_per_note": None,
            },
            dedup_key=dedup_key,
            max_attempts=2,
        )
    config.last_run_at = now
    await db.commit()
    logger.info("Scheduled auto-combo queued for note %s as job %s", note.id[:8], job.id[:8])
    return job


async def enqueue_scheduled_upstream_check(db, config: ScheduleConfig, now: datetime | None = None) -> int:
    """T-33：每 6 小时对「未加锁 且 跟踪类」项目入队上游检查。

    返回入队数量。加锁项目在此处即被排除（第一层防护）——不进队、不搜索、不比对。
    """
    from app.services.upstream_jobs import select_upstream_candidates

    interval_hours = getattr(config, "upstream_check_interval_hours", 6) or 6
    now = now or utcnow()
    last = getattr(config, "upstream_last_run_at", None)
    window_elapsed = last is None or (now - last).total_seconds() >= interval_hours * 3600

    projects = (await db.scalars(select(Project))).all()
    candidates = select_upstream_candidates(list(projects))

    # 老板 2026-09-18：新登记的项目不该等满一个 6h 窗口才被看见 ——
    # 窗口没到时只放行「从未检查过 且 已有 upstream_url」的项目。
    #
    # ⚠️ 两个约束缺一不可：
    # 1) **不得**推进 upstream_last_run_at —— 否则每有新项目登记就把 6h 周期往后推。
    # 2) 必须带 upstream_url 条件：无 url 的项目走 _try_search_fill（真网络搜索），
    #    而 handler 在搜不到时会**提前 return、不写 upstream_checked_at** ——
    #    若放行它们，调度循环每 CHECK_INTERVAL 就会重新入队一次搜索，
    #    正是本模块开头要防的"重试风暴"。有 url 的项目首轮必写 upstream_checked_at，
    #    所以放行一次后自然收敛。
    # 重复入队另有 create_job 的 dedup_key 兜底（活跃 job 存在时返回既有 job）。
    pending = candidates if window_elapsed else [
        p for p in candidates if p.upstream_checked_at is None and p.upstream_url
    ]
    if not pending:
        if window_elapsed:
            config.upstream_last_run_at = now
            await db.commit()
        return 0

    # 去重交给 create_job 的 dedup_key（按项目粒度），
    # 不要自己写"有没有活跃 upstream_check"的查询——那会让一个 job 活跃时
    # 其余所有项目都被误跳过。
    queued = 0
    for project in pending:
        # create_job 是 keyword-only 签名（services/jobs.py:71 的 `*`），位置传参
        # 会 TypeError——曾导致调度循环每 30s 报错、上游检查从未入队（2026-09-11 修）
        job = await create_job(
            db,
            job_type="upstream_check",
            payload={"project_id": project.id},
            dedup_key=f"upstream:{project.id}",
        )
        if job:
            queued += 1

    if window_elapsed:
        config.upstream_last_run_at = now
    await db.commit()
    if queued:
        logger.info("Scheduled upstream check queued %s job(s)", queued)
    return queued


async def enqueue_scheduled_file_scan(db, config: ScheduleConfig, now: datetime | None = None) -> bool:
    """批次 2：文件巡检定时（2026-11-14 用户拍板"上线后默认开 24h"）。

    与 upstream_check 同款语义：interval 闸 + 入队即推进 last_run（扫描失败也等下一轮，
    不在本循环里连打）+ dedup_key 防堆叠；已有活跃 file_scan job ⇒ 本轮跳过。
    enabled=0 时零动作。

    额度外开关 `TRIDEA_FILE_SCAN_DISABLED`（2026-11-22）：置 1/true/on 时**不入队**。
    用途：旧版全量扫描会长时间独占写锁（实测 46k 文件、7–21 分钟，期间写 503、读超时、
    /api/health/ready 变 false），在增量版本上线前用它临时停机，避免每次重启又触发一次。
    这是**临时刹车**，不是配置项；增量版验证通过后应移除该 env。
    """
    if (os.environ.get("TRIDEA_FILE_SCAN_DISABLED") or "").strip().lower() in ("1", "true", "yes", "on"):
        logger.warning("Scheduled file scan skipped: TRIDEA_FILE_SCAN_DISABLED is set")
        return False
    now = now or utcnow()
    if not getattr(config, "file_scan_enabled", False):
        return False
    interval_hours = getattr(config, "file_scan_interval_hours", 24) or 24
    last = getattr(config, "file_scan_last_run_at", None)
    if last is not None and (now - last).total_seconds() < interval_hours * 3600:
        return False
    running_job = (await db.execute(
        select(Job.id).where(Job.job_type == "file_scan",
                             Job.status.in_(ACTIVE_STATUSES)).limit(1))).scalar_one_or_none()
    if running_job is not None:
        return False
    await create_job(db, job_type="file_scan", payload={}, dedup_key="file_scan")
    config.file_scan_last_run_at = now
    await db.commit()
    logger.info("Scheduled file scan queued (every %sh)", interval_hours)
    return True


async def scheduler_loop():
    logger.info("Scheduler loop started")
    while True:
        # issue 索引刷新独立于 DB 调度：DB 会话拿不到也照样能刷新（文件快照不需要 DB）。
        try:
            await _refresh_issue_index_if_due()
        except Exception as e:
            logger.warning(f"Issue index tick error: {e}")
        try:
            session_maker = get_async_session()
            if not session_maker:
                await asyncio.sleep(CHECK_INTERVAL)
                continue
            async with session_maker() as db:
                config = await db.scalar(select(ScheduleConfig).limit(1))
                if config and config.enabled:
                    await enqueue_scheduled_combo(db, config)
                # T-33：上游检查独立开关，加锁项目由 select_upstream_candidates 排除
                if config and getattr(config, "upstream_check_enabled", False):
                    await enqueue_scheduled_upstream_check(db, config)
                # 批次 2：文件巡检定时（enabled/interval 在 schedule_config；running 跳过）
                if config and getattr(config, "file_scan_enabled", False):
                    await enqueue_scheduled_file_scan(db, config)
                # 批次1：req 派生同步 —— freshness 驱动（派生库没有新 run 零写入），
                # store 目录缺失时安静跳过；节流在 enqueue_* 内部（120s 一次检查）。
                try:
                    from app.services.req_derivation import enqueue_req_derivation_sync_if_due
                    await enqueue_req_derivation_sync_if_due(db)
                except Exception as e:
                    logger.warning(f"Req derivation sync enqueue error: {e}")
        except Exception as e:
            logger.warning(f"Scheduler error: {e}")
        await asyncio.sleep(CHECK_INTERVAL)
