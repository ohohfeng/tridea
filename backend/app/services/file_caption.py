"""图注生成（P2）：图片 -> 文字描述，供 AI 检索。

## 用户对图注的定位（2026-11-05 原话）

> 「图注就是简单的图片描述是吗？我觉得这个可以有，但是不能成为『唯一真源』，
>  图注可以提供搜索，帮助 ai 能够搜索到这个相关的图片，
>  但是图片的真实内容，还是需要 ai 自己过目一次。」

⇒ 图注是**索引**，不是**真源**。所以：

    · caption 只进 FTS，帮 AI 找到图
    · 任何 delete/archive 建议必须另有 `file:<id>@<sha256>` 的「AI 看过」记录
    · caption_input_sha256 != 当前 sha ⇒ 标 stale，不参与排序

## 为什么要过「脱敏闸」（多角色 2026-11-05）

design-b 的定性比「外发」更准：**caption 是新增的可检索副本**。
图片原本 content_text 为 NULL = 不可搜；caption 一入库，密钥截图里的 token
就进了 FTS，任何 agent 搜 `sk-` 都能捞到。而且不可撤。

破循环依赖（要先看懂图才知道图里有没有密钥）的办法：**不判断图片内容，只判断元数据**。

    ① 路径黑名单：.git/ 、node_modules/ 、目录段含 secret|key|token|credential
    ② 入库前过 activity.py 已有的两层脱敏（字段名 + 值模式）
    ③ 命中脱敏 ⇒ 只存 caption_redacted，且**不建 FTS 行**
    ④ egress_log 必记（不可撤回，至少要可审计）

## 敏感隔离闸（task-18，2026-11-22）

图注是**外发**（视觉模型）+ **新增可检索副本**，而 `caption_pass` 是身份无关的后台作业
（扫描 run / 定时 job / `scripts/caption_worker.py` 都没有调用者身份）⇒ 按统一规则
**不可见内容一律不处理**：候选取数阶段就按敏感项目 `repo_path` 前缀排除
（`sensitivity.file_path_hidden()`，与 `/api/files/**` 文件域读过滤同源），跳过数走
`SENSITIVE_SKIP job=file_caption reason=hidden_repo_prefix count=N` 结构化日志
（数量 + 原因；**不进 `CaptionStats`** —— 那个返回契约被既有测试钉住九字段）。
**不是**在视觉调用前才过滤 —— 那种写法仍会读盘、仍会留下"处理过"的痕迹。

## 后台慢跑（用户 2026-11-05）

> 「和配额没有关系是同一时间 太多请求了导致上游限制了，等一会就好了。可以让他在后台慢慢跑。」

⇒ 单批小、批间有间隔、可中断、幂等续跑。不追求一次跑完。

## 事务纪律（卡 task-6 B，2026-11-22 生产实测）

原实现把「候选查询 → 逐条 LLM 调用 → 写 FileNote」放在同一条 session 事务里：
候选查询会 autoflush 调用方残留的写 ⇒ 写事务可能横跨整段 LLM 调用；而图注要到
函数返回才 flush、由调用方最后 commit ⇒ `flush → 调用方 commit` 之间（还夹着
`rebuild_search_src` 全表读）写锁一直不放开，其他写者 `database is locked`。

现在拆成三段，**网络调用期间不持有任何事务**：

    ① 只读：一次性取候选元数据，session 立即关闭；
    ② 网络：逐条读文件 / 调 LLM / 脱敏，完全不碰数据库；
    ③ 短事务写：每攒 N 条或 T 秒，用一个独立短事务写 FileNote/vision_status 并 commit。

`session` 参数仅为调用点兼容保留（`run_scan_worker` / `caption_worker` / 冻结签名）。
    ⚠️ F1（2026-11-22 独立复核）：本函数**不写调用方 session 的业务数据**，但进入时
    会先结束调用方事务（`_end_caller_transaction`）——调用方已 flush 未提交时它持
    SQLite RESERVED 写锁，本函数的独立短事务会被单写锁挡到 busy_timeout 后失败。
    契约：调用方的未提交写被**提交**（不丢弃）；提交失败则回滚并上抛。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session
from app.models.file_scan import FileEntry, FileLocation, FileNote
from app.config import to_host_path
from app.sensitivity import file_path_hidden, hidden_repo_path_prefixes
from app.services import loop_lag

logger = logging.getLogger("tridea.file_caption")

#: 支持视觉的图片扩展名。**SVG 不在内** —— 同源内联 SVG 可执行脚本，
#: 本仓 CORS 是 allow_origins=['*']，给它预览等于开一个 XSS 口子。
VISION_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}

#: 单张图大小上限（字节）。实测库里最大 3.6MB；超过的不送模型，标 skip。
MAX_IMAGE_BYTES = 4 * 1024 * 1024

#: 单批张数（后台慢跑，不追求一次跑完）
BATCH_SIZE = int(os.environ.get("TRIDEA_FILE_CAPTION_BATCH", "20"))

#: 批间间隔（秒）
BATCH_GAP_SECONDS = float(os.environ.get("TRIDEA_FILE_CAPTION_GAP", "30"))

#: 写批让锁的**条数**阈值（卡 task-6 B）：攒够 N 条 LLM 结果就用一个短事务写库并提交。
#: 不设成 1 是因为每条一提交在 7.7 万候选的补历史场景里会放大提交开销；
#: 不设大是因为网络调用之间不允许持写事务（写批只发生在两次网络调用之间）。
CAPTION_COMMIT_N = int(os.environ.get("TRIDEA_FILE_CAPTION_COMMIT_N", "5"))

#: 写批让锁的**时间**阈值（秒）：距上次提交超过它就提交（LLM 慢时按时间让锁）。
CAPTION_COMMIT_SECONDS = float(os.environ.get("TRIDEA_FILE_CAPTION_COMMIT_SECONDS", "2"))

#: 候选元数据的读页大小（卡 task-11）。生产 10 万文件稳态实测这段一次 `.all()`
#: 会物化全部 location×entry 行（14,070 个图注候选之外，还要把全部行拉一遍）；
#: 按 `FileLocation.id` / `FileNote.id` keyset 分页后单段事件循环占用 ≤ 一页。
CAPTION_LOAD_BATCH_ENV = "TRIDEA_FILE_CAPTION_LOAD_BATCH"
DEFAULT_CAPTION_LOAD_BATCH = 1000


def caption_load_batch_size() -> int:
    """本批候选加载的页大小（每次现读 env —— 测试要在调用之间改它）。"""
    raw = (os.environ.get(CAPTION_LOAD_BATCH_ENV) or "").strip()
    if not raw:
        return DEFAULT_CAPTION_LOAD_BATCH
    try:
        n = int(raw)
    except ValueError:
        logger.warning("%s=%r 不是整数，回退默认 %d",
                       CAPTION_LOAD_BATCH_ENV, raw, DEFAULT_CAPTION_LOAD_BATCH)
        return DEFAULT_CAPTION_LOAD_BATCH
    if n <= 0:
        logger.warning("%s=%r 必须 > 0，回退默认 %d",
                       CAPTION_LOAD_BATCH_ENV, raw, DEFAULT_CAPTION_LOAD_BATCH)
        return DEFAULT_CAPTION_LOAD_BATCH
    return n


#: 路径黑名单：命中即**不自动送**（纯元数据判定，不需要看图）
PATH_DENY_PATTERNS = [
    r"(?i)(^|/)\.git(/|$)",
    r"(?i)(^|/)node_modules(/|$)",
    r"(?i)(^|/)[^/]*(secret|credential|password|passwd|api[_-]?key|token)[^/]*(/|$)",
]

#: 值模式脱敏（与 app/services/activity.py 同源思路，这里用于 caption 文本）
REDACT_PATTERNS = [
    (r"(Bearer\s+)\S+", r"\1[REDACTED]"),
    (r"((?:api[_-]?key|token|secret|password)[=:]\s*)\S+", r"\1[REDACTED]"),
    (r"(sk-[A-Za-z0-9]{8,})", "[REDACTED]"),
]

SYSTEM_PROMPT = (
    "你在为文件归档系统写图片图注。用一句中文说清这张图是什么、能看出什么关键信息，"
    "不超过 60 字。不要客套、不要 Markdown。看不出就回「无法识别」。"
)


@dataclass
class CaptionStats:
    scanned: int = 0
    created: int = 0
    refreshed: int = 0
    skipped: int = 0
    denied_path: int = 0
    too_large: int = 0
    redacted: int = 0
    failed: int = 0
    llm_calls: int = 0
    # ⚠️ 敏感隔离（task-18）的跳过数**刻意不加成 dataclass 字段**：
    # `test_caption_lock_window.py::test_03_caption_semantics_unchanged` 用
    # `set(stats.__dict__) == {...九字段...}` 钉住这个返回契约（task-6 的 B 组语义），
    # 加字段会改动既有契约。跳过数量走**结构化日志**
    # `SENSITIVE_SKIP job=file_caption reason=hidden_repo_prefix count=N`（可审计、可断言）。


def is_path_denied(host_path: str) -> bool:
    """路径黑名单：命中即不自动送模型（不需要看图，纯字符串）。"""
    norm = (host_path or "").replace("\\", "/")
    return any(re.search(p, norm) for p in PATH_DENY_PATTERNS)


def redact_caption(text: str) -> tuple[str, bool]:
    """对图注文本做值模式脱敏。返回 (脱敏后文本, 是否命中)。

    ⚠️ 这是**兜底**，不是主防线。主防线是路径黑名单 —— 因为模型可能把
    密钥从图里读出来写进 caption，光看路径挡不住。两层都要有。
    """
    if not text:
        return text, False
    out = text
    hit = False
    for pattern, repl in REDACT_PATTERNS:
        new = re.sub(pattern, repl, out)
        if new != out:
            hit = True
            out = new
    return out, hit


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class _LocView:
    """候选位置的最小只读视图（不带 ORM 身份、不带 FileEntry.content_text）。"""

    id: str
    host_path: str


async def _end_caller_transaction(session: AsyncSession | None) -> None:
    """结束调用方 session 上的事务（卡 task-6 F1，2026-11-22）。

    调用方若**已 flush 未提交**（典型形态：`run_scan_worker` 的 summary pass 末尾
    只 `await session.flush()`，见 file_summary.py:224），它已持 SQLite 写锁（RESERVED）。
    本函数的短事务用独立连接 ⇒ 单写锁会把它挡到 busy_timeout（默认 5s）后
    `database is locked`，整批图注失败。

    契约：进入 `caption_pass` 时，调用方事务里的**未提交写先被提交**（不是丢弃）；
    `session` 干净/为空时是 no-op。提交失败（例如调用方事务已被 DB 级错误弄坏）则
    回滚并上抛 —— 不把坏事务留给调用方。
    """
    if session is None:
        return
    if not (session.new or session.dirty or session.deleted or session.in_transaction()):
        return
    try:
        await session.commit()
    except Exception:  # noqa: BLE001
        logger.warning("caption: caller session commit failed; rolling back", exc_info=True)
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001
            logger.warning("caption: caller session rollback failed", exc_info=True)
        raise


@dataclass(frozen=True)
class _EntryView:
    """候选文件的最小元数据视图（图注判定只需要 ext/sha/size）。"""

    size: int | None


@dataclass(frozen=True)
class _NoteView:
    """已有图注的最小视图（写批按 id 回查，避免把 ORM 对象跨 session 传递）。"""

    id: str
    caption_input_sha256: str | None


async def _caption_paginate(read_session: AsyncSession, stmt, cursor_col, page_size: int):
    """按 `cursor_col` 升序做 keyset 分页，每页之间 `await asyncio.sleep(0)`。

    ## 为什么（卡 task-11）

    生产 10 万文件稳态：`_load_caption_candidates` 原先一条
    `select(FileLocation.id, host_path, ext, sha256, size).join(FileEntry).all()`
    把**全部** location 行一次物化（图注候选 14,070 只是过滤后的子集，读的是全表），
    另一条把全部 `FileNote` 一次物化。这是扫描日志里
    `ready max 2538ms / 写 p95 1005ms` 的候选来源之一。

    与 `file_scan._paginate` 同一套契约：keyset（`WHERE cursor > last`）而不是
    OFFSET；每页独立短查询；**结果第一列必须就是 cursor_col**。

    ## 语义

    分页只改变「一次读多少」，不改变「读到哪些行」：遍历完成后拿到的仍是全表，
    因此 `stats.scanned` / `stats.skipped` / `total_candidates` 与改造前逐项相同。
    """
    if page_size <= 0:      # 防御：调用方传坏值时退回默认，不让死循环
        page_size = DEFAULT_CAPTION_LOAD_BATCH
    last = None
    while True:
        page_stmt = stmt if last is None else stmt.where(cursor_col > last)
        rows = (await read_session.execute(
            page_stmt.order_by(cursor_col).limit(page_size))).all()
        if not rows:
            return
        yield rows
        if len(rows) < page_size:
            return
        last = rows[-1][0]
        await asyncio.sleep(0)


async def _load_caption_candidates(
    batch_size: int,
) -> tuple[CaptionStats, list[tuple], int]:
    """阶段 ①：只读取候选元数据，session 用完即关（不持任何事务）。

    ⚠️ 只 select 元数据列，**不**载入 `FileEntry.content_text`：7.7 万行正文
    （≤64KB/行）在图注判定里用不到，全量载入只是白占内存。

    卡 task-11：两条全表读都改成 keyset 分页 + 列式（`_caption_paginate`），
    每页之间让出事件循环；**判定语义与返回契约逐项不变**：
      · `stats.scanned` 仍是「读到的 location 行数」；
      · `stats.skipped` 仍是「已有同 sha 且非空 caption」的图注候选数；
      · `todo` 仍按原判据顺序给出**前 batch_size 个**候选，第三返回值仍是
        候选总数（不是行数）。
    额外收益：不再把「全部候选」攒进内存（原来 `todo` 会随候选数线性涨），
    现在只保留要处理的那一批，其余只计数。分页的代价是总时长略增
    （10 万行合成库：一次 `.all()` 0.52s → 页 1000 分页 1.74s，事件循环单段
    占用从 ~0.5s 降到 ~16-20ms）—— 这是本卡用「总时长」换「不卡顿」的取舍。
    """
    stats = CaptionStats()
    page_size = caption_load_batch_size()
    todo: list[tuple] = []
    total_candidates = 0
    # 敏感隔离（task-18）：本轮在取数阶段被排除的隐藏前缀图片数（只进日志，不进
    # CaptionStats —— 那个 dataclass 的字段集被既有契约钉住，见类注释）。
    hidden_path = 0
    async with async_session() as read_session:
        # 敏感隔离（task-18）：本轮的隐藏文件前缀集（敏感项目 `repo_path`）。
        # **在候选取数阶段**排除，而不是在视觉调用前过滤：隐藏前缀下的图片既不读盘、
        # 也不进模型、更不会写出一份新的可检索图注副本。
        hidden_prefixes = await hidden_repo_path_prefixes(read_session)
        # ── 已有图注：列式分页（id / file_location_id / caption / sha）──────
        notes: dict[str, tuple] = {}
        note_stmt = select(
            FileNote.id, FileNote.file_location_id,
            FileNote.caption, FileNote.caption_input_sha256,
        )
        async for page in _caption_paginate(read_session, note_stmt, FileNote.id, page_size):
            for nid, fid, caption, sha in page:
                notes[fid] = (nid, caption, sha)

        # ── location×entry 元数据：列式分页 + 逐行判定 ──────────────────
        # ⚠️ 不在 SQL 里按 ext 过滤：`lower(coalesce(ext,'')) IN (...)` 没有索引可用，
        #    keyset 每页都会全表重扫（10 万行合成库实测 2 页 1.30s，比不分页还慢）。
        #    保持「顺序翻全表 + Python 侧判 ext」—— 与改造前判据同源，代价可预测。
        rows_stmt = (
            select(FileLocation.id, FileLocation.host_path,
                   FileEntry.ext, FileEntry.sha256, FileEntry.size)
            .join(FileEntry, FileEntry.id == FileLocation.file_entry_id)
        )
        async for page in _caption_paginate(
            read_session, rows_stmt, FileLocation.id, page_size,
        ):
            for loc_id, host_path, ext, want_sha, size in page:
                stats.scanned += 1
                if (ext or "").lower() not in VISION_EXTS:
                    continue
                # 敏感隔离（task-18）：隐藏项目 repo_path 前缀下的图片不进候选。
                # 判据与 `/api/files/**` 的文件域读过滤**同源**（同一个归一化 + 段落边界，
                # 不做内容/关键词匹配）。
                if hidden_prefixes and file_path_hidden(host_path, hidden_prefixes):
                    hidden_path += 1
                    continue
                note_row = notes.get(loc_id)
                if note_row is not None and note_row[2] == want_sha and note_row[1]:
                    stats.skipped += 1
                    continue
                total_candidates += 1
                if len(todo) < batch_size:
                    note = (_NoteView(note_row[0], note_row[2])
                            if note_row is not None else None)
                    todo.append((_LocView(loc_id, host_path), _EntryView(size),
                                 note, want_sha))
    if hidden_path:
        # 结构化跳过日志（数量 + 原因）—— 不静默跳过，便于复核"过滤真的生效"。
        logger.info(
            "SENSITIVE_SKIP job=file_caption stage=select_candidates "
            "reason=hidden_repo_prefix count=%d", hidden_path,
        )
    return stats, todo, total_candidates


async def _persist_caption_batch(pending: list[dict], stats: CaptionStats) -> float:
    """阶段 ③：短事务写一批图注/状态，写完立刻 commit 让出写锁。返回事务耗时（秒）。

    用**独立 session**：调用方残留的未提交写既不替它提交、也不会被卷进本函数
    （这正是「网络期间不持写事务」的保证之一）。单批 ≤ CAPTION_COMMIT_N 条 ⇒ 锁窗毫秒级。
    """
    started = time.monotonic()
    async with async_session() as write_session:
        for item in pending:
            if item["kind"] == "status":
                if not item["note_id"]:
                    continue
                note = await write_session.get(FileNote, item["note_id"])
                if note is not None:
                    note.vision_status = item["status"]
                continue

            note = None
            if item["note_id"]:
                note = await write_session.get(FileNote, item["note_id"])
            if note is None:
                note = FileNote(file_location_id=item["loc_id"])
                write_session.add(note)
                stats.created += 1
            else:
                stats.refreshed += 1
            note.caption = item["caption"]
            note.caption_model = item["model"]
            note.caption_at = datetime.utcnow()
            note.caption_input_sha256 = item["want_sha"]
            # 命中脱敏的**不进 FTS**（否则等于把可疑内容放进可搜索引）
            note.vision_status = "redacted_no_fts" if item["redacted"] else "ok"
        await write_session.commit()
    return time.monotonic() - started


async def caption_pass(
    session: AsyncSession,
    llm_client,
    host_prefix: str | None = None,   # None => 读 settings.HOST_PREFIX（原生模式为空串）
    batch_size: int | None = None,
) -> CaptionStats:
    """给缺图注/图注过期的图片生成 caption。**增量 + 单批上限 + 可续跑**。

    返回统计（不是只回一个数字 —— 要能分辨「跳过」与「没扫到」）。

    事务纪律见模块头：结束调用方事务 → 只读 → 网络（不碰 DB）→ 短事务写。
    `session` 仅为调用点兼容；唯一副作用是进入时提交/清理调用方残留事务（F1）。
    """
    # F1：调用方已 flush 未提交 ⇒ 它持 RESERVED 写锁，本函数的独立连接写不进去
    await _end_caller_transaction(session)
    loop_lag.set_phase("caption_load")
    stats, batch, total_candidates = await _load_caption_candidates(
        BATCH_SIZE if batch_size is None else batch_size)
    if not batch:
        return stats

    logger.info("caption pass: %d candidates, processing %d this batch",
                total_candidates, len(batch))
    model = getattr(llm_client, "chat_model", "") or "llm"

    pending: list[dict] = []
    network_s = 0.0     # 网络（LLM）耗时
    write_s = 0.0       # 事务（短事务写批）耗时
    last_write = time.monotonic()

    # 卡 task-11：网络阶段本身是 `await`（AsyncOpenAI + httpx.AsyncClient），
    # 不阻塞事件循环；phase 标签用于让看门狗**证明**这一点（而不是靠读代码相信）。
    loop_lag.set_phase("caption_network")
    for loc, entry, note, want_sha in batch:
        # 闸 1：路径黑名单（元数据判定）
        if is_path_denied(loc.host_path):
            stats.denied_path += 1
            pending.append({"kind": "status", "note_id": note.id if note else None,
                            "status": "denied_path"})
            continue
        # 闸 2：体积
        if entry.size and entry.size > MAX_IMAGE_BYTES:
            stats.too_large += 1
            pending.append({"kind": "status", "note_id": note.id if note else None,
                            "status": "too_large"})
            continue

        rel = (loc.host_path or "")
        real = to_host_path(rel, host_prefix)
        try:
            with open(real, "rb") as f:
                raw = f.read()
        except OSError as exc:
            logger.debug("caption skip unreadable %s: %s", rel, exc)
            stats.failed += 1
            continue

        b64 = base64.b64encode(raw).decode()
        cap = None
        call_started = time.monotonic()
        try:
            resp = await llm_client.chat_client.chat.completions.create(
                model=getattr(llm_client, "chat_model", ""),
                max_tokens=200,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": [
                        {"type": "text", "text": "给这张图写图注。"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
                    ]},
                ],
            )
            cap = (resp.choices[0].message.content or "").strip()
            stats.llm_calls += 1
        except Exception as exc:  # noqa: BLE001
            network_s += time.monotonic() - call_started
            logger.warning("caption LLM failed for %s: %s", rel, str(exc)[:200])
            stats.failed += 1
            pending.append({"kind": "status", "note_id": note.id if note else None,
                            "status": "failed"})
            continue
        network_s += time.monotonic() - call_started

        if not cap or len(cap) > 400:
            stats.failed += 1
            pending.append({"kind": "status", "note_id": note.id if note else None,
                            "status": "empty"})
            continue

        # 闸 3：入库前脱敏
        cap_clean, was_redacted = redact_caption(cap)
        if was_redacted:
            stats.redacted += 1

        pending.append({
            "kind": "caption", "loc_id": loc.id,
            "note_id": note.id if note else None, "caption": cap_clean,
            "model": model, "want_sha": want_sha, "redacted": was_redacted,
        })
        # 阶段 ③：N 条或 T 秒 ⇒ 短事务写批并 commit；两次网络调用之间不持写事务
        if len(pending) >= CAPTION_COMMIT_N or \
                (time.monotonic() - last_write) >= CAPTION_COMMIT_SECONDS:
            write_s += await _persist_caption_batch(pending, stats)
            pending.clear()
            last_write = time.monotonic()

    if pending:
        write_s += await _persist_caption_batch(pending, stats)

    # 卡 task-6 要求：网络耗时与事务耗时**分开记**，便于以后定位锁窗来源
    logger.info(
        "caption batch done: candidates=%d batch=%d created=%d refreshed=%d "
        "network_ms=%.0f write_ms=%.0f llm_calls=%d",
        total_candidates, len(batch), stats.created, stats.refreshed,
        network_s * 1000.0, write_s * 1000.0, stats.llm_calls,
    )
    return stats
