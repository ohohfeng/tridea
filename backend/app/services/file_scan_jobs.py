"""文件巡检定时 job（批次 2，2026-11-14 用户拍板"上线后默认开 24h"）。

调度链：`scheduler_loop`（interval 闸，仿 upstream_check）→ 入队 `file_scan` job
（dedup_key 防堆叠）→ `job_worker` 消费 → 本 handler。

**执行体与手动 /scan 共用同一实现**（`app.api.files.run_scan_worker`，懒导入防环）。
单飞冲突（已有 running）⇒ 返回 skipped（不是失败，不进重试）。

⚠️ handler 是 **fire-and-forget**（2026-11-14 真机教训）：不要在 job 里 `await` 整个扫描——
首扫 X:/Workspace/temp 是分钟级长写事务，会占住 SQLite 单写锁，把 job 自己的心跳写（jobs 表）
也锁死 → `database is locked` → job 假失败 + shielded task 继续跑完（实测双跑一遍）。
job 只负责触发，完成状态看 `file_scan_runs`（扫描的既有真源，UI 已展示）。
"""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy.exc import OperationalError

from app.services.file_scan import begin_scan_run
from app.services.jobs import JobContext, register_job_handler

logger = logging.getLogger("tridea.file_scan_jobs")

#: 后台扫描 task 的强引用（防 GC —— api/files.py 同款实测坑）
_scan_tasks: set[asyncio.Task] = set()


async def handle_file_scan(ctx: JobContext, payload: dict) -> dict:
    try:
        async with ctx.session_factory() as db:
            started = await begin_scan_run(db)
    except OperationalError as exc:
        # 卡 25984fb2 P1：撞 SQLite 写锁**不算「需要重试的业务失败」**。
        # 原行为：异常上抛 ⇒ _retry_or_fail 走重试 ⇒ 60s 后再撞锁 ⇒ 重试风暴
        # （实测把 attempt 顶到超过 max_attempts，job 转了 16.5 小时）。
        # 正确语义：本轮扫描本就不该跑（库正忙），**推迟到下一轮调度**即可 ——
        # 返回 deferred 让 job 正常结束，不进重试队列。
        logger.warning(
            "file scan skipped: database busy (%s) — deferring to next schedule, not retrying",
            exc,
        )
        return {"status": "deferred", "reason": "database_busy"}
    if not started["ok"]:
        return {"status": "skipped", "reason": started["reason"],
                "run_id": started.get("run_id")}
    run_id = started["run_id"]

    # 懒导入：api 层持有执行体与 r16/r20/r25 冻结断言的 monkeypatch 目标；
    # api.files 不 import 本模块 ⇒ 无循环。
    from app.api.files import run_scan_worker

    task = asyncio.create_task(run_scan_worker(run_id))
    _scan_tasks.add(task)
    task.add_done_callback(_scan_tasks.discard)
    logger.info("scheduled file scan started in background: run_id=%s", run_id)
    return {"status": "queued", "run_id": run_id}


def register_file_scan_job_handlers() -> None:
    register_job_handler("file_scan", handle_file_scan)
