"""文件页三条只读路由的 SQLite VM 护栏；不改变全局 engine 或写者。

每条 SELECT 独立计时，默认值由调用方给定。progress handler 只能在 SQLite
执行 VM 指令时检查期限，不覆盖 pool checkout、磁盘 IO、busy wait 或 Python UDF。
"""
from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import asynccontextmanager

import anyio
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession


class _FileReadSession:
    """仅转发本三路由使用的会话接口，并在取消到达 SQLAlchemy 前中断 VM。"""
    def __init__(self, db, driver, cancel_vm):
        self._db = db
        self._driver = driver
        self._cancel_vm = cancel_vm

    async def connection(self):
        return await self._db.connection()

    async def execute(self, *args, **kwargs):
        # 不直接取消 SQLAlchemy 的 execute：其作废路径可能先停止 aiosqlite worker，
        # 而已入队的 SQLite VM 仍在执行。先 interrupt，再等 SQL 真正停止才可回池。
        operation = asyncio.create_task(self._db.execute(*args, **kwargs))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            self._cancel_vm()

            async def stop_query():
                await self._driver.interrupt()
                try:
                    await operation
                except Exception:
                    # 真正的 VM interrupt 结果由原取消覆盖；调用方仍收到取消。
                    pass

            await _finish_before_checkin(stop_query)
            raise


async def _finish_before_checkin(cleanup):
    """取消也必须等连接清理完毕；不把仍带 handler 的 checkout 交回池。"""
    cancelled = None
    with anyio.CancelScope(shield=True):
        task = asyncio.create_task(cleanup())
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                cancelled = exc
        task.result()
    if cancelled is not None:
        raise cancelled


@asynccontextmanager
async def file_read_budget(db: AsyncSession, *, seconds: float):
    """约束当前 checkout 上每条 SELECT；finally 清 handler 后回滚或作废。"""
    try:
        connection = await db.connection()
    except PoolTimeoutError as exc:
        raise HTTPException(503, detail={"error": "file_read_pool_timeout"}) from exc

    raw = await connection.get_raw_connection()
    driver = raw.driver_connection
    sync_connection = connection.sync_connection
    deadline = None
    budget_expired = False
    cancellation_requested = False

    def cancel_vm():
        nonlocal cancellation_requested
        cancellation_requested = True

    def before_select(_conn, _cursor, statement, _params, _context, _many):
        nonlocal deadline, budget_expired
        # 只有本 checkout 的 SELECT 计时，不为 PRAGMA/ROLLBACK/任何写 SQL 装预算。
        is_select = statement.lstrip().upper().startswith(("SELECT", "WITH"))
        deadline = time.monotonic() + seconds if is_select else None
        budget_expired = False

    def progress():
        nonlocal budget_expired
        if cancellation_requested:
            return 1
        if deadline is not None and time.monotonic() >= deadline:
            budget_expired = True
            return 1
        return 0

    async def cleanup():
        try:
            # 必须在 rollback（可能回池）之前物理移除 handler 与实例级 listener。
            # SQLAlchemy 在 SQL await 被取消时可能已作废并关闭物理连接。
            # 该连接不会复用，不能再对已经关闭的 driver 调 set_progress_handler。
            if not connection.invalidated:
                await driver.set_progress_handler(None, 0)
            event.remove(sync_connection, "before_cursor_execute", before_select)
            await db.rollback()
        except BaseException:
            if event.contains(sync_connection, "before_cursor_execute", before_select):
                event.remove(sync_connection, "before_cursor_execute", before_select)
            # 无法确认 handler/事务已清洁 ⇒ 丢弃，绝不回池复用。
            await db.invalidate()
            raise

    event.listen(sync_connection, "before_cursor_execute", before_select)
    try:
        await driver.set_progress_handler(progress, 1000)
        try:
            yield _FileReadSession(db, driver, cancel_vm)
        except asyncio.CancelledError:
            # aiosqlite exposes interrupt() specifically to stop work running in
            # its worker thread; setting the flag also guards the next VM step.
            cancellation_requested = True
            with anyio.CancelScope(shield=True):
                try:
                    await driver.interrupt()
                except Exception:
                    # Cleanup will invalidate the checkout if it cannot be made safe.
                    pass
            raise
        except OperationalError as exc:
            code = getattr(exc.orig, "sqlite_errorcode", None)
            if (budget_expired and isinstance(exc.orig, sqlite3.Error)
                    and isinstance(code, int) and (code & 0xFF) == sqlite3.SQLITE_INTERRUPT):
                raise HTTPException(504, detail={"error": "file_read_timeout"}) from exc
            raise
    finally:
        await _finish_before_checkin(cleanup)
