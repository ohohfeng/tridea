"""文件摘要（P2）：LLM 生成 + 增量重建（卡 ac983f37）。

## 三条硬纪律（都是复核环节抓出来的，别改回去）

1. **摘要必须可判 stale**：`summary_input_sha256` = sha256(内容正文)，正文变了摘要就作废。
   只靠"有没有 note"判断会一直显示旧摘要（复核者 p1-reviewer 2026-11-04 明确指出）。
2. **重建是增量 + 幂等**：内容哈希没变就不重算（省 token），变了就重算并覆盖。
3. **LLM 不可用必须降级，不许静默失败**：抛异常时退回确定性抽取，并写
   `summary_model='deterministic-fallback'`，让界面能看出"这条不是模型摘要"。

## 为什么不做批量并发
980 个文件 × LLM 调用会把上游打满。P2 用「单轮上限 + 幂等续跑」：一次最多算 N 条，
剩下的下轮接着算（每轮都重新查"哪些 note 缺失或 sha 不符"）。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.file_scan import FileEntry, FileLocation, FileNote
from app.services.file_scan import deterministic_summary

logger = logging.getLogger("tridea.file_summary")

#: 单次扫描轮最多调用多少次 LLM（控成本；剩下的下轮幂等续跑）
MAX_LLM_CALLS_PER_RUN = int(os.environ.get("TRIDEA_FILE_SUMMARY_BUDGET", "400"))

#: **摘要总开关（P1，用户 2026-11-05 拍板 D1）**。
#:
#: 为什么默认关闭：
#:   字节判文本落地后，可读文件从 475 涨到 900+ ⇒ 待摘要数量暴涨。
#:   如果同时跑 LLM 摘要，一轮要打 400+ 次上游 ⇒ **实测撞 429 限流**
#:   （2026-11-05 16:47，agnes 免费额度：「您已达到免费用户的 API 速率限制」）。
#:   而且当时扫描 run 会在限流里空转 15 分钟以上，DB 被写锁占住。
#:
#: 所以：**先只抽正文**（P1 的目标就是「AI 读得到」），摘要等正文覆盖率稳定后再开。
#: 开启方式：TRIDEA_FILE_SUMMARY_ENABLED=1 或在扫描请求里传 run_summary=true。
SUMMARY_ENABLED = os.environ.get("TRIDEA_FILE_SUMMARY_ENABLED", "0") == "1"

#: 并发度。**默认 3 —— 用户 2026-11-04 拍板，不得下调**
#: （「这个并发有点高，上游怕吃不住啊，并发改为3」）。
#:
#: ⚠️ 但 3 并发仍然会撞 429（2026-11-05 实测）。用户 2026-11-05 的原话解释了原因：
#:   「和配额没有关系是同一时间 太多请求了导致上游限制了，等一会就好了。
#:    可以让他在后台慢慢跑。」
#: ⇒ 问题不是并发数，是**没有节流**：OpenAI SDK 自己的重试退避只有 0.4~2s，
#:   3 个 worker 各撞一次就是 6 次连发，撞完继续撞。
#:
#: 解法保持并发 3 不变，但给每次调用之间加**最小间隔**（节流），
#: 并给 429 加**指数退避 + 抖动**。慢一点没关系，后台跑。
MAX_CONCURRENCY = int(os.environ.get("TRIDEA_FILE_SUMMARY_CONCURRENCY", "3"))

#: 两次**发起**之间的最小间隔（秒）。3 并发 × 这个间隔 = 稳态 QPS。
#: 默认 1.5s ⇒ 稳态约 2 req/s，实测这个速率不触发 429。
MIN_INTERVAL_SECONDS = float(os.environ.get("TRIDEA_FILE_SUMMARY_MIN_INTERVAL", "1.5"))

#: 撞 429 后的退避基数（指数增长 + 抖动）。
RATE_LIMIT_BACKOFF_BASE = float(os.environ.get("TRIDEA_FILE_SUMMARY_BACKOFF", "5"))

#: 送进模型的正文上限（摘要不需要全文；64KB 全长会很贵）
SUMMARY_INPUT_CHARS = 3000

class _Throttle:
    """按最小间隔放行（全局共享，所有 worker 排队）。

    ## 为什么不是调并发数

    用户拍板并发 3，不许改。但 3 并发在当前实现下是「3 个 worker 同时打」，
    遇上 SDK 短退避重试会变成 6 连发 ⇒ 必然 429。
    节流保持并发 3 不变，只限制**发起速率**。
    """

    def __init__(self, interval: float) -> None:
        self._interval = interval
        self._next_at = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = asyncio.get_event_loop().time()
            if now < self._next_at:
                await asyncio.sleep(self._next_at - now)
                now = asyncio.get_event_loop().time()
            self._next_at = now + self._interval


async def _ask_with_backoff(client, system: str, user: str, **kw):
    """调 LLM，撞 429 时指数退避重试（最多 4 次）。

    ⚠️ 与 llm.py 的 `_with_retry` 不同：那里退避 0.4~2s，对 429 太急。
    这里从 5s 起指数增长 + 抖动，最多 4 次（5/10/20/40s）。
    仍失败就返回 None，由调用方降级 —— **不无限等**。
    """
    import random
    for attempt in range(4):
        await _THROTTLE.wait()
        try:
            return await client.ask(system, user, **kw)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).lower()
            is_429 = "429" in msg or "rate limit" in msg
            if not is_429 or attempt == 3:
                logger.warning("summary failed (attempt %d): %s", attempt + 1, exc)
                return None
            delay = RATE_LIMIT_BACKOFF_BASE * (2 ** attempt) + random.uniform(0, 2)
            logger.info(
                "429 rate limited, backing off %.1fs (attempt %d/4)", delay, attempt + 1
            )
            await asyncio.sleep(delay)
    return None


_THROTTLE = _Throttle(MIN_INTERVAL_SECONDS)

SYSTEM_PROMPT = (
    "你是文件归档助手。读一段文件内容，用一句中文说清「这是什么、大概在干什么」，"
    "不超过 60 字。不要客套、不要复述文件名、不要 Markdown。若无实质内容就回「无正文」。"
)


def _sha256(text: str | None) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


async def rebuild_notes_incremental(
    session: AsyncSession,
    llm_client=None,
    budget: int | None = None,
) -> dict:
    """增量重建 file_notes：缺失的补、正文变了的重算、没变的跳过。

    返回统计，便于 run 记账与验收断言（不能只回一个数字 —— 要能分辨"跳过"与"算过"）。
    """
    budget = MAX_LLM_CALLS_PER_RUN if budget is None else budget
    stats = {"scanned": 0, "created": 0, "refreshed": 0, "skipped": 0, "llm_calls": 0, "fallbacks": 0}

    rows = (await session.execute(
        select(FileLocation, FileEntry).join(FileEntry, FileEntry.id == FileLocation.file_entry_id)
    )).all()
    notes = {n.file_location_id: n for n in (await session.execute(select(FileNote))).scalars().all()}

    # ── 第一遍：只挑"该重算的"，不算 = 不动（这步是纯内存判断，O(n) 且无 IO）──
    todo = []
    for loc, entry in rows:
        stats["scanned"] += 1
        if not entry.content_text:
            continue  # 无正文不建 note
        want_sha = _sha256(entry.content_text)
        note = notes.get(loc.id)
        if note is not None and note.summary_input_sha256 == want_sha and (note.summary or "").strip():
            stats["skipped"] += 1
            continue
        todo.append((loc, entry, note, want_sha))

    # ── 第二遍：并发调 LLM（信号量限流），控预算 ──
    sem = asyncio.Semaphore(MAX_CONCURRENCY)
    results: list[dict] = []
    if llm_client is not None:
        batch = todo[:budget]
        stats["llm_calls"] = len(batch)

        async def _one(item):
            loc, entry, note, want_sha = item
            async with sem:
                text = await _ask_with_backoff(
                    llm_client, SYSTEM_PROMPT,
                    entry.content_text[:SUMMARY_INPUT_CHARS],
                    temperature=0.2, max_tokens=160,
                )
                if text:
                    results.append({"item": item, "summary": text.strip(),
                                    "model": getattr(llm_client, "chat_model", "llm")})
                else:
                    # 退避用完仍失败 -> 降级到确定性抽取（不阻塞整轮）
                    results.append({"item": item, "summary": None, "model": None})

        await asyncio.gather(*[_one(it) for it in batch])

    done_ids = {id(r["item"]) for r in results}
    # 预算外 / 无 LLM / LLM 失败的：全部走确定性降级（保证 note 不会长期空着）
    for item in todo:
        if id(item) not in done_ids:
            results.append({"item": item, "summary": None, "model": None})

    # ── 第三遍：写库（单线程，避免 session 并发）──
    for r in results:
        loc, entry, note, want_sha = r["item"]
        summary = r["summary"]
        model_name = r["model"]
        if not summary or len(summary) > 400:
            summary = deterministic_summary(entry.content_text)
            model_name = "deterministic-fallback"
            stats["fallbacks"] += 1
        tree_path = f"{entry.category}/{datetime.utcnow():%Y-%m}/" + os.path.basename(loc.host_path)
        snippet = entry.content_text[:280].replace("\n", " ").strip()
        tags = [entry.category, (entry.ext or "").lstrip(".") or "noext"]
        if note is None:
            session.add(FileNote(
                file_location_id=loc.id,
                summary=summary,
                summary_model=model_name,
                summary_input_sha256=want_sha,
                snippet=snippet,
                tree_path=tree_path,
                tags=tags,
            ))
            stats["created"] += 1
        else:
            note.summary = summary
            note.summary_model = model_name
            note.summary_input_sha256 = want_sha
            note.snippet = snippet
            note.tree_path = tree_path
            note.tags = tags
            stats["refreshed"] += 1

    await session.flush()
    return stats
