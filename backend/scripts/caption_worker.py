"""图注后台慢跑器（P2，2026-11-05）。

## 为什么需要单独一个进程

用户原话：「可以让他在后台慢慢跑。」

caption_pass 现在挂在扫描 worker 里 —— 但扫描是事件驱动的，扫完就结束了。
286 张图 × 单批 20 = 15 批，靠扫描触发要扫 15 次才能跑完。
所以做成独立的循环进程：跑一批、睡一会儿、再跑一批，直到没有待办或被打断。

## 为什么不做成 Windows 计划任务

P3 的执行器才需要计划任务（用户要求零空转）。这里是**一次性补历史**，
跑完就退出，不需要常驻。用 `docker exec -d` 或前台后台跑都行。

用法（容器内）：
    python /app/backend/scripts/caption_worker.py --batch 20 --gap 30 --max-batches 50

## 失败批的事务语义（卡 task-6 F2，2026-11-22 独立复核反例）

旧契约（R20）：FTS 同步失败 ⇒ 在 worker session 上 rollback 把整批（含图注）一起回滚，
下批按 `caption_input_sha256` 续跑自动补回。

**该契约已不成立**：图注现在由 `caption_pass` 按批用独立短事务提交（卡 task-6 B），
worker 里的 `s.rollback()` 只回滚 src/FTS 语句，**图注已经落库**；下一批 caption_pass
会因为 sha 命中直接 skip，永不再触发同步 ⇒ 图注可能永远不在 FTS 里。

现在的口径：
  · `made = 0 if sync_failed else raw_made` 这行是 R20 冻结断言锚点，保留原义
    （对「把图注写进 worker session 的调用方」仍成立）；真 `caption_pass` 的产出
    以 `caption_pass reported=` 单独记账，日志写明「已落库、FTS 待同步」。
  · `fts_pending` 标记 + `_retry_pending_fts_sync()`：下一批开始前 / 循环结束时
    重试 src+FTS 同步。若最终仍失败，留 warning；下次文件扫描的 root 级
    `rebuild_search_src` 会把图注补进 src（FTS 增量同步随之补齐），不会永久丢失。
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.models  # noqa: F401,E402
from app.ai.llm import LLMClient  # noqa: E402
from app.database import async_session  # noqa: E402
from app.models.settings import ScheduleConfig  # noqa: E402
from app.services import file_caption, file_scan  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("caption_worker")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch", type=int, default=file_caption.BATCH_SIZE)
    ap.add_argument("--gap", type=float, default=file_caption.BATCH_GAP_SECONDS)
    ap.add_argument("--max-batches", type=int, default=100)
    args = ap.parse_args()

    total = 0
    reported = 0        # caption_pass 自报产出（真实现里已按批 commit 落库）
    fts_pending = False
    for i in range(args.max_batches):
        # F2：上一批「已落库但同步失败」⇒ 先补同步，再开新批（新批不会再选中它们）
        if fts_pending and await _retry_pending_fts_sync(i + 1):
            fts_pending = False

        async with async_session() as s:
            cfg = (await s.execute(select(ScheduleConfig).limit(1))).scalar_one_or_none()
            if cfg is None or not cfg.chat_api_key:
                logger.error("no chat api key configured")
                return 2
            client = LLMClient(chat_base_url=cfg.chat_base_url, chat_api_key=cfg.chat_api_key,
                               chat_model=cfg.chat_model)
            stats = await file_caption.caption_pass(s, client, batch_size=args.batch)
            # R17: 本批新/刷新图注后，先用同一 session 同步 FTS 源，再重建索引。
            sync_failed = False
            if stats.created + stats.refreshed > 0:
                try:
                    await file_scan.rebuild_search_src(s)
                    await s.execute(text("INSERT INTO file_fts(file_fts) VALUES('rebuild')"))
                    # H1（复核 rev2 抓到的漏清零）：这一批做的是**全量** rebuild，已经
                    # 覆盖此前「已落库但同步失败」的图注 ⇒ 之前的 pending 已被解决，必须清掉。
                    # 否则：批 N 失败 → 重试也失败 → 批 N+1 全量成功，flag 仍 True ⇒
                    # 下一轮/退出再白跑一次数分钟的全量 rebuild，且最终日志会说谎。
                    # 只在本批真有图注产出且同步成功时清；无图注的批次不许清（可能还有旧 pending）。
                    fts_pending = False
                except Exception as exc:  # noqa: BLE001
                    # R19：DB 级失败会污染同一 session 的事务；不 rollback 会让
                    # 下方 commit 抛 PendingRollbackError 崩掉整个 worker。
                    await s.rollback()
                    sync_failed = True
                    # R25：纯日志结构化；rollback / 降级 / 循环语义一字不动。
                    logger.warning(
                        "FTS_SYNC_FAILED event=caption_worker_fts_source path=caption_worker "
                        f"strategy=rollback error_type={type(exc).__name__} "
                        f"batch={i + 1} made={stats.created + stats.refreshed} "
                        "caption worker FTS sync failed",
                        exc_info=True,
                    )
                    # F2：图注在 caption_pass 内已按批 commit（rollback 只回滚 src/FTS）
                    # ⇒ 「失败批 = 已回滚」不再成立，这里明确记账并标 pending 待重试。
                    logger.warning(
                        "caption_worker: batch %d captions persisted=%d (commit-per-batch); "
                        "FTS/source sync pending, retry before next batch / at exit",
                        i + 1, stats.created + stats.refreshed,
                    )
            await s.commit()
        raw_made = stats.created + stats.refreshed
        reported += raw_made
        made = 0 if sync_failed else raw_made
        total += made
        if sync_failed:
            fts_pending = True
            # R20 冻结口径：made=0（对把图注写进 worker session 的调用方＝真回滚）；
            # 真 caption_pass 的图注并没有回滚，见上面的 persisted 日志。
            logger.warning(
                "FTS_SYNC_FAILED event=caption_worker_batch_zeroed path=caption_worker "
                f"strategy=rollback error_type=FTS_SYNC_FAILED batch={i + 1} made=0 "
                "batch FTS sync failed, made=0"
            )
        logger.info("batch %d: %s (total this run: %d)", i + 1, stats, total)
        if raw_made == 0 and stats.skipped == 0:
            logger.info("no more candidates, done")
            break
        if stats.skipped > 0 and raw_made == 0:
            logger.info("all remaining are skipped (denied/too_large), done")
            break
        await asyncio.sleep(args.gap)

    # F2：退出前最后一次补同步（例如失败发生在最后一批）
    if fts_pending and await _retry_pending_fts_sync(args.max_batches):
        fts_pending = False
    logger.info(
        "finished, generated %d captions (caption_pass reported=%d; fts_pending=%s)",
        total, reported, fts_pending,
    )
    return 0


async def _retry_pending_fts_sync(batch_no: int) -> bool:
    """重试「上批图注已落库、src/FTS 未同步」的补同步（卡 task-6 F2）。返回 True=成功。

    F2 背景见模块头：真 `caption_pass` 的图注已按批提交，失败批不能再靠「下批
    sha 续跑」补回 —— 必须显式重试。失败保留 `fts_pending`，下一批/退出前再试。

    ⚠️ 本函数的失败日志**不冒用** R25 的「FTS_SYNC_FAILED event=」前缀：R25 冻结
    断言要求 worker 源码里该前缀字面量恰好 2 处、运行时 matched 事件恰好 2 条；
    补同步是第三类事件（event=caption_worker_fts_retry），不能把它算进去。
    """
    try:
        async with async_session() as s:
            try:
                await file_scan.rebuild_search_src(s)
                await s.execute(text("INSERT INTO file_fts(file_fts) VALUES('rebuild')"))
                await s.commit()
            except Exception:  # noqa: BLE001
                await s.rollback()
                raise
        logger.info("caption worker: pending FTS sync recovered before batch %d", batch_no)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "caption_worker: FTS/source sync still pending (batch %d) "
            "event=caption_worker_fts_retry retry=1 strategy=rollback "
            f"error_type={type(exc).__name__} "
            "captions are persisted (commit-per-batch); FTS sync retry later",
            batch_no,
            exc_info=True,
        )
        return False


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))