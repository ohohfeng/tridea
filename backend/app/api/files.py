"""文件巡检 API（P1 只读）。

端点：
- POST /api/files/scan        触发一次扫描（写；单飞锁；返回 run_id，不阻塞）
- GET  /api/files/runs        扫描历史
- GET  /api/files             列表（按状态/分类过滤；默认不显示 disposed）
- GET  /api/files/tree        文件树（按 category/年月 分组）
- GET  /api/files/{id}        详情（含正文片段 + 只读原文预览）
- GET  /api/files/{id}/raw    原文（从 /host-ai 只读读取，P1 用于预览）
- GET  /api/files/search      内容搜索（trigram；<3 字符回落 LIKE）

## 三条不许省的行为（设计稿 §17/§15）

1. **单飞**：已有 running 的 run ⇒ 409 `scan_in_progress`（带 run_id）。
   并发扫描会插重复 entry。
2. **扫描在后台**：POST 立即返回，扫描跑在 `asyncio.to_thread`，不卡 8010。
3. **搜索新鲜度靠 token 往返**，不靠行数比对（`count(file_fts)` 恒等于源表行数）。
"""

from __future__ import annotations

import asyncio
from functools import wraps
import hashlib
import logging
import os
import re
import stat
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import and_, bindparam, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.query_guard import reject_unknown_query
# 卡 755e5202 方案 A：写端点挂 `require_write_token`（不配 TRIDEA_TOKEN ⇒ 开放模式逐字不变；
# 配了 ⇒ 无/错 `X-Tridea-Token` 一律 401）。GET 一律不挂 —— 「读免 token」是铁律。
# 写端点清单以 `grep -n "@router"` 为准；`decide-batch` 内部复用 decide，不重复挂闸。
from app.api.tasks_ext import _actor_or_fallback, require_write_token
from app.config import default_data_dir, settings, to_host_path
from app.database import get_db
# 敏感隔离阶段 2（总卡 267e64a4）：文件域按敏感项目 `repo_path` 前缀隐藏。
# 判据、归一化与边界说明见 `app/sensitivity.py` 的「文件域」段（不是内容/关键词匹配）。
from app.sensitivity import (
    WRITE_FORBIDDEN_DETAIL,
    file_path_hidden,
    file_path_visible_clause,
    hidden_file_path_sql,
    hidden_file_ref,
    hidden_prefixes_param,
    hidden_repo_path_prefixes,
    is_privileged_request,
)
from app.models.file_scan import (
    DisposeApprovalBatch,
    DisposeApprovalBatchItem,
    FileEntry,
    FileLocation,
    FileNote,
    FileScanRun,
    GitRepo,
    PathRule,
    ScanRoot,
)
from app.database import async_session
from app.services import file_dispose
from app.services import file_external_review
from app.services import file_scan as fs_service
from app.services import file_index_paths
from app.services import file_caption, file_summary, loop_lag
from app.services.file_read_budget import file_read_budget

logger = logging.getLogger("tridea.files")

router = APIRouter(prefix="/api/files", tags=["files"])

# 防长 SELECT 占满连接的保守护栏，不是生产性能测量得出的响应时限。
# 每语句 VM 期限，不覆盖默认 pool checkout 等待、busy wait、磁盘 IO 或 Python UDF。
FILE_READ_VM_BUDGET_SECONDS = 5.0


async def _guard_file_read_query(request: Request):
    # FastAPI 路由级依赖在 endpoint 参数校验前运行；只做纯参数校验，绝不取连接。
    if request.url.path == "/api/files":
        reject_unknown_query(request, {"status", "category", "limit", "offset", "host_path"})
        paths = request.query_params.getlist("host_path")
        if len(paths) > file_index_paths.MAX_PATHS:
            raise HTTPException(422, detail={"error": "too_many_paths", "max": file_index_paths.MAX_PATHS})
        for path in paths:
            file_index_paths.canonical_path(path)
    elif request.url.path == "/api/files/queue":
        reject_unknown_query(request, {"limit"})


def _with_file_read_budget(endpoint):
    """Endpoint parameter validation completes before its body checks out SQLite."""
    @wraps(endpoint)
    async def wrapped(*args, **kwargs):
        db = kwargs["db"]
        async with file_read_budget(db, seconds=FILE_READ_VM_BUDGET_SECONDS) as bounded_db:
            kwargs["db"] = bounded_db
            return await endpoint(*args, **kwargs)

    return wrapped

#: P1 唯一的扫描根（用户 2026-11-04 拍板：首批只 X:/Workspace/temp）
DEFAULT_ROOT = os.environ.get("TRIDEA_SCAN_ROOT") or str(default_data_dir() / "inbox")


#: R4 只读图片预览：与批量图注共享白名单/体积上限，不另造第二套阈值。
PREVIEW_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
PREVIEW_MAX_IMAGE_BYTES = file_caption.MAX_IMAGE_BYTES
_RE_RANGE = re.compile(r"^bytes=(\d+)-(\d*)$")


def _preview_error(status_code: int, error: str, **extra):
    return HTTPException(status_code=status_code, detail={"error": error, **extra})


def _preview_metadata(entry: FileEntry | None, loc: FileLocation) -> dict:
    """详情响应层派生，不读盘；最终可用性仍由 GET /preview 的六闸判定。"""
    if entry is None:
        return {"has_preview": False, "preview_url": None}
    ext = (entry.ext or "").lower()
    ok = (
        ext in PREVIEW_MIME
        and (entry.size or 0) <= PREVIEW_MAX_IMAGE_BYTES
        and not file_caption.is_path_denied(loc.host_path)
    )
    return {
        "has_preview": bool(ok),
        "preview_url": f"/api/files/{loc.id}/preview" if ok else None,
    }


def file_caption_enabled() -> bool:
    """图注总开关（默认开 —— 用户 2026-11-05：「可以让他在后台慢慢跑」）。"""
    return os.environ.get("TRIDEA_FILE_CAPTION_ENABLED", "1") == "1"


async def _vision_client():
    """视觉模型客户端。目前复用 chat 模型（agnes-3.0-flash 实测支持视觉）。"""
    return await _llm_client()


async def _llm_client():
    """按 settings 表当前配置构造 LLM 客户端（P2 摘要用）。

    为什么每次现取而不是模块级单例：设置页可以改 chat_model / base_url，
    单例会把旧配置钉死（本仓同类坑见过）。取不到就返回 None ⇒ 摘要自动降级。
    """
    try:
        from app.ai.llm import LLMClient
        from app.models.settings import ScheduleConfig
        async with async_session() as s:
            cfg = (await s.execute(select(ScheduleConfig).limit(1))).scalar_one_or_none()
        if cfg is None or not cfg.chat_api_key:
            return None
        return LLMClient(
            chat_base_url=cfg.chat_base_url,
            chat_api_key=cfg.chat_api_key,
            chat_model=cfg.chat_model,
        )
    except Exception:  # noqa: BLE001
        logger.warning("LLM client unavailable, summaries will fall back", exc_info=True)
        return None
#: 宿主路径映射前缀。**空前缀 = 原样返回**（原生模式）。
#: 2026-11-05 独立软件化：从硬编码改成读 settings，Docker 与原生共用一套代码。
HOST_PREFIX = settings.HOST_PREFIX

#: ⚠️ 必须持有后台 task 的强引用 —— 实测坑（2026-11-04）：
#:    `asyncio.create_task(...)` 的返回值没人引用 ⇒ 任务可能在两次 await 之间被 GC 回收，
#:    表现为「run 永远停在 running、scanned_count=0、日志无异常」。这不是理论风险，就发生过。
_scan_tasks: set[asyncio.Task] = set()

#: 单飞锁 / stale 判据 / 默认扫描根已上移服务层（批次 2，API 与定时 job 共用）；
#: 这里 re-export 保持 `files_api.STALE_RUN_SECONDS == 1800` 的既有断言与引用不断链。
from app.services.file_scan import STALE_RUN_SECONDS  # noqa: E402, F401


@router.post("/scan")
async def trigger_scan(db: AsyncSession = Depends(get_db),
                       _token: str = Depends(require_write_token)):
    """触发一次扫描。已有 running ⇒ 409。（单飞/stale 恢复/run 创建在服务层 begin_scan_run）"""
    started = await fs_service.begin_scan_run(db)
    if not started["ok"]:
        raise HTTPException(status_code=409, detail={
            "error": started["reason"],
            "run_id": started.get("run_id"),
            "started_at": started.get("started_at"),
        })
    run_id = started["run_id"]
    # 执行体 = 本模块 run_scan_worker（批次 2 起与定时 job 共用同一实现；
    # job 侧经懒导入调用，本文件保持 r16/r20/r25 冻结源码断言与 monkeypatch 目标不变）。
    task = asyncio.create_task(run_scan_worker(run_id))
    _scan_tasks.add(task)                                  # ← 强引用，防 GC
    task.add_done_callback(_scan_tasks.discard)
    return {"run_id": run_id, "status": "running"}


async def run_scan_worker(run_id: int) -> dict:
    """扫描执行体的**公开入口**：包一层事件循环滞后看门狗（诊断设施，卡 task-11）。

    看门狗只做诊断（每 100ms 一次 `call_later` + `monotonic`，开销可忽略），
    默认开启、`TRIDEA_SCAN_LAG_WATCHDOG=0` 可关；它不改变扫描行为 —— 真正的
    执行体仍是下面的 `_run_scan_worker_body`（冻结的 r16/r20/r25 源码锚都在那里，
    一行没挪）。放在入口层是为了让 phase 覆盖「多根扫描 + 摘要 + 图注 + 收尾
    FTS 同步」的**整个 run**，而不是只覆盖单根 `scan_root`。
    """
    loop_lag.start()
    try:
        return await _run_scan_worker_body(run_id)
    finally:
        # 扫描结束（含异常/取消）打一行 top3：phase、ms、次数
        loop_lag.stop()


async def _run_scan_worker_body(run_id: int) -> dict:
    """扫描执行体：锁 → 独立 session → 顺序扫全部 enabled 根 → 摘要/图注 → run 状态 → FTS rebuild。

    手动 /scan 后台跑（create_task）；定时 job 直接 await（job 完成时间 = 扫描完成时间）。

    多根（批次 4，2026-11-14）：顺序遍历 enabled=1 的扫描根 —— 排序 = 代表根
    （run.root_id，即 begin_scan_run 的默认根）优先，其余按 created_at,id 稳定序；
    **同一解析后 scan_base 在本 run 内只扫一遍**（同物理目录重复扫描只会互相改写
    root_id、还放大 FTS rebuild 次数）。每根的 first_scan_at/last_scan_at 基线在
    scan_root 内部各写各的（语义原样沿用），run 计数 = 各根之和。库里只有 1 根时
    遍历集就是那一根 —— 与旧实现行为逐字一致；全部根停用 ⇒ 计数全 0 的 complete
    run（建根仍由 begin_scan_run → ensure_default_root 保底，本函数不建根）。
    摘要/caption pass 与根数无关（全库每 run 恰一次）：caption_pass 跨根合计
    ≤ TRIDEA_FILE_CAPTION_BATCH（默认 20），多根不放大 LLM 预算。

    批次 2 完善（卡 2c50f95d，2026-11-14）：
    - 防线三（嵌套/别名根）：遍历构建时对 enabled 根做 resolve 后
      （os.path.normcase + os.path.realpath）包含/相等检测，被包含（父子）或
      相等（junction 别名）的根跳过，skipped_nested 计数进日志；
    - 缝守卫：TRIDEA_FILE_SCAN_BASE 生效且 enabled 根 >1 ⇒ 每 run 一条
      warning（「多根退化为只扫代表根」—— 缝契约注释见 resolve_scan_base）；
    - 每根的 include_glob/exclude_glob 由 scan_root 消费（按 rel_path 过滤）。
    """
    async with fs_service._scan_lock:
        from app.database import async_session as _mk
        async with _mk() as s:
            r = (await s.execute(select(FileScanRun).where(FileScanRun.id == run_id))).scalar_one()
            roots_all = (await s.execute(
                select(ScanRoot).where(ScanRoot.enabled == True)  # noqa: E712
            )).scalars().all()
            # 代表根（run.root_id）优先，其余按 created_at,id —— 稳定、可复现。
            rep = next((x for x in roots_all if x.id == r.root_id), None)
            rest = sorted((x for x in roots_all if x.id != r.root_id),
                          key=lambda x: (x.created_at or datetime.min, x.id))
            ordered_roots = ([rep] if rep is not None else []) + rest
            # ── 防线三：嵌套/别名根（批次 2 卡 2c50f95d）──────────────────────
            # 遍历构建时对每个 enabled 根做 resolve 后检测：os.path.realpath 把
            # junction / 符号链接别名归一到真实目标，os.path.normcase 把大小写与
            # 分隔符归一（Windows 不区分大小写、POSIX identity 保持区分）。
            # ① 相等（别名 / 同物理目录不同写法）：遍历序**先到先得** —— 与下方
            #    scan_base 去重同一取向，代表根优先语义不被翻盘；
            # ② 包含（父子嵌套）：被包含的子根跳过，父根的遍历天然覆盖它 ——
            #    对**全部** enabled 根做 look-ahead，代表根是子根时同样跳过。
            # 既有两道防线不动：排序（代表根优先）与 scan_base 字符串去重各司其职，
            # 本防线只接住"字符串不同但 resolve 后相等/包含"的情形（rev-mech-4 留档边界）。
            mapped_list: list[str] = []
            real_list: list[str] = []
            for rt in ordered_roots:
                mapped = fs_service.resolve_scan_base(
                    (rt.host_root or "").rstrip("/\\"), HOST_PREFIX)
                mapped_list.append(mapped)
                real_list.append(os.path.normcase(os.path.realpath(mapped)))
            # ── 缝守卫（批次 2 卡 2c50f95d）：TRIDEA_FILE_SCAN_BASE 生效时所有根
            # resolve 成同一目录，多根形态下除代表根全被去重跳过 —— 静默退化不可
            # 接受，每 run 恰一条 warning。
            if os.environ.get("TRIDEA_FILE_SCAN_BASE") and len(ordered_roots) > 1:
                logger.warning(
                    "file scan seam guard: TRIDEA_FILE_SCAN_BASE is set with %d enabled roots — "
                    "多根退化为只扫代表根（其余根被 scan_base 去重收敛；该 env 仅限隔离测试使用）",
                    len(ordered_roots),
                )
            # R-20261122-03：本 run 累计的 FTS 源表变更数（added+updated+removed）。
            # 0 ⇒ 收尾跳过 FTS 同步（一个字节都不写）。
            # 定义在 try 之前：异常路径的 finally 也要读到它。
            # 卡 task-5：另收一份**精确变更清单**（rid + 旧/新值），收尾用它逐行增量
            # 同步 file_fts —— 有变更也不再全量 rebuild（那是数分钟写锁窗的事故源）。
            fts_changes = 0
            fts_change_rows: list[dict] = []
            terminal_status: str | None = None

            try:
                # 顺序遍历 enabled 根、逐根累计。只累计既有消费面的 6 项 —— r16/r25
                # 冻结测试的 fake_scan_root 只造这 6 个属性，多读一个字段就 AttributeError。
                # （fts 用 getattr 兜底：fake 只造 6 个属性，真实 ScanResult 才有 fts。）
                res = fs_service.ScanResult()
                seen_bases: set[str] = set()
                accepted_reals: list[str] = []
                skipped_nested = 0
                for i, rt in enumerate(ordered_roots):
                    mapped = mapped_list[i]
                    base_key = mapped.replace("\\", "/").rstrip("/").casefold()
                    if base_key in seen_bases:
                        logger.info(
                            "scan root skipped (same resolved base already scanned this run): %s -> %s",
                            rt.host_root, base_key)
                        continue
                    seen_bases.add(base_key)
                    # 防线三判定（语义见上方注释块）：先到先得的相等 + 父子包含（look-ahead）。
                    real = real_list[i]
                    dup_real = next((a for a in accepted_reals
                                     if real == a or real.startswith(a + os.sep)), None)
                    parent_real = next((b for j, b in enumerate(real_list)
                                        if j != i and b != real and real.startswith(b + os.sep)),
                                       None)
                    if dup_real is not None or parent_real is not None:
                        skipped_nested += 1
                        logger.info(
                            "scan root skipped_nested (resolve 后与启用根相等/被其包含): %s -> %s",
                            rt.host_root, dup_real or parent_real)
                        continue
                    accepted_reals.append(real)
                    one = await fs_service.scan_root(s, rt, host_prefix=HOST_PREFIX)
                    res.scanned += one.scanned
                    res.new += one.new
                    res.updated += one.updated
                    res.skipped_links += one.skipped_links
                    res.skipped_size += one.skipped_size
                    res.incomplete = res.incomplete or one.incomplete
                    # 多根聚合：任一 root 有真实 src 变更 ⇒ 本 run 收尾要同步一次 FTS
                    _one_fts = getattr(one, "fts", None) or {}
                    fts_changes += sum(int(_one_fts.get(k, 0) or 0)
                                       for k in ("added", "updated", "removed"))
                    # 精确变更清单（task-5）：逐行增量同步的输入；fake ScanResult
                    # （r16/r25 只造 6 个字段）没有这个属性 ⇒ getattr 兜底。
                    fts_change_rows.extend(getattr(one, "fts_changes", None) or [])
                if skipped_nested:
                    logger.info("scan run skipped_nested=%d (resolve 后相等/嵌套的启用根已单遍历化)",
                                skipped_nested)
                # P2 内容层：LLM 摘要（增量、预算内、失败降级）
                # ⚠️ P1 默认关闭（SUMMARY_ENABLED）—— 实测会撞上游 429 限流，
                #    且限流期间扫描 run 空转、DB 被写锁占住。见 file_summary.py 顶部注释。
                if file_summary.SUMMARY_ENABLED:
                    try:
                        summ = await file_summary.rebuild_notes_incremental(s, llm_client=await _llm_client())
                        logger.info("file summary: %s", summ)
                    except Exception:  # noqa: BLE001
                        logger.warning("file summary pass failed", exc_info=True)
                else:
                    logger.info("file summary skipped (TRIDEA_FILE_SUMMARY_ENABLED=0)")

                # 卡 task-6 F1（独立复核反例）：summary 的写只在调用方 session 里 flush、
                # 不 commit（file_summary.py:224）⇒ 本 session 已持 SQLite RESERVED 写锁。
                # caption_pass 用**独立短事务**写图注，会被单写锁挡到 busy_timeout
                # （默认 5s）后 `database is locked` ⇒ 整批图注失败。这里先把这段事务
                # 结束（summary 成果落库）；失败（summary 已把事务弄坏）则回滚，让
                # caption/收尾各走各的连接，不把坏事务带下去。
                try:
                    await s.commit()
                except Exception:  # noqa: BLE001
                    logger.warning("commit after summary failed; rolling back", exc_info=True)
                    await s.rollback()

                # P2 图注（后台慢跑：单批 20 张，不追求一次跑完）
                if file_caption_enabled():
                    try:
                        cap = await file_caption.caption_pass(s, await _vision_client())
                        logger.info("caption pass: %s", cap)
                        # R16：caption_pass 在本轮 scan_root 之后才写图注，必须把
                        # 新/刷新过的 caption 同步进 file_search_src，再走收尾的
                        # INSERT file_fts(rebuild)。无变化不触发全表 SELECT；失败只降级。
                        if cap.created + cap.refreshed > 0:
                            try:
                                # R20: SAVEPOINT 把补调失败隔离在此，保住外层 scan/caption/run 事务。
                                async with s.begin_nested():
                                    await fs_service.rebuild_search_src(s)
                                # task-5：这次补调改了哪些 src 行，也要逐行增量同步进索引
                                #（否则同轮新图注搜不到 —— r16 ① 的语义不能退）。
                                fts_change_rows.extend(fs_service.take_fts_changes(s))
                                # 图注补调成功 ⇒ 本轮有 FTS 变更（收尾门控用）。
                                fts_changes += 1
                            except Exception as exc:  # noqa: BLE001
                                # R25：纯日志结构化，不改 SAVEPOINT / 降级 / run 状态。
                                logger.warning(
                                    "FTS_SYNC_FAILED event=caption_fts_source path=scan strategy=savepoint "
                                    f"error_type={type(exc).__name__} run_id={run_id} "
                                    f"created={cap.created} refreshed={cap.refreshed} "
                                    "caption FTS source rebuild failed",
                                    exc_info=True,
                                )
                    except Exception:  # noqa: BLE001
                        logger.warning("caption pass failed", exc_info=True)
                terminal_status = "incomplete" if res.incomplete else "complete"
                r.scanned_count = res.scanned
                r.new_count = res.new
                r.updated_count = res.updated
                r.skipped_links = res.skipped_links
                r.skipped_size = res.skipped_size
            except Exception as exc:  # noqa: BLE001
                logger.exception("file scan failed")
                terminal_status = "failed"
                r.error_message = str(exc)[:1000]
            finally:
                # FTS 使用独立连接写；先结束 scan/caption 的事务，但 run 在整个
                # 收尾完成前仍是 running。取消会继续向外传播，不提前宣称 complete。
                await s.commit()
                # FTS 同步（卡 task-5）。external content 表不会自动同步索引 ⇒ 有变更
                # 就必须显式同步；0 变更 ⇒ 一个 FTS 字节都不写（留痕日志被
                # test_file_scan_incremental 的 test_08 断言）。
                #
                # 有变更 ⇒ 逐行增量同步（每批 commit 让锁，锁窗毫秒级）；
                # 只有增量抛错 / 校验失败 / 缺精确清单才落到全量 rebuild 兜底
                #（SQL 字符串必须留在本文件 —— r16/r20/r25 冻结断言依赖它）。
                if fts_changes or fts_change_rows:
                    await _sync_file_fts_after_scan(fts_change_rows, fts_changes, run_id)
                else:
                    logger.info(
                        "file_fts rebuild skipped: no src changes this run "
                        "(added+updated+removed=0, run_id=%s)", run_id)
                if terminal_status is not None:
                    r.status = terminal_status
                    r.finished_at = datetime.utcnow()
                    await s.commit()
            return {"status": r.status, "scanned": r.scanned_count,
                    "new": r.new_count, "updated": r.updated_count}


# ---------------------------------------------------------------------------
# 扫描收尾的 FTS 同步（卡 task-5，2026-11-22）：逐行增量优先，全量 rebuild 只兜底。
#
# ⚠️ 这一段的函数**刻意定义在 run_scan_worker 之后**：r16 冻结断言要求
#    `INSERT INTO file_fts(file_fts) VALUES('rebuild')` 在源码里出现在
#    「图注补调 await fs_service.rebuild_search_src(s)」之后（`rb < fts`）。
#    挪到文件顶部（或任何 run_scan_worker 之前）会让 r16 变红 —— 别为了排版搬它。
# ---------------------------------------------------------------------------

#: 完整性校验频率开关（卡 task-5 裁决 B）。
#: dirty=只有「上轮同步被打断（脏标记存在）」或「本次走了兜底」才校验（默认）；
#: always=每次增量后都校验（运维强制；实测 7.7 万行 ~4.3s 写锁）；
#: off=不校验（脏标记也不再维护）。
FTS_INTEGRITY_ENV = "TRIDEA_FILE_FTS_INTEGRITY"

#: 增量同步「未收尾」脏标记（与 DB 同目录；不引 schema、不落仓库）。
FTS_DIRTY_MARKER_NAME = ".file-fts-dirty"

#: FTS5 external-content 的**完整**校验 SQL。⚠️ 必须带 rank=1：
#: 裸 `INSERT INTO file_fts(file_fts) VALUES('integrity-check')` 对 external content
#: 表只查索引内部一致性 —— 实测「内容表已更新但索引陈旧」「delete 传错旧值」两种坏态
#: 都返回 OK（假绿）；SQLite 文档 §6.7：external content 表只有 rank=1 才与内容表比对。
FTS_INTEGRITY_CHECK_SQL = "INSERT INTO file_fts(file_fts, rank) VALUES('integrity-check', 1)"


def _fts_integrity_mode() -> str:
    """校验频率：always | dirty（默认）| off；非法值 warning 后回退 dirty。"""
    raw = (os.environ.get(FTS_INTEGRITY_ENV) or "").strip().lower()
    if not raw:
        return "dirty"
    if raw not in ("always", "dirty", "off"):
        logger.warning("%s=%r 不是 always|dirty|off，回退默认 dirty", FTS_INTEGRITY_ENV, raw)
        return "dirty"
    return raw


def _fts_dirty_marker() -> Path:
    """脏标记路径：DB 同目录（不落 schema、不落仓库）。"""
    from app.database import DB_PATH
    return DB_PATH.parent / FTS_DIRTY_MARKER_NAME


def _fts_dirty_exists() -> bool:
    try:
        return _fts_dirty_marker().exists()
    except Exception:  # noqa: BLE001
        logger.warning("file_fts dirty marker probe failed", exc_info=True)
        return False


def _fts_mark_dirty() -> None:
    """同步开始前建标记：进程若在同步中途被强杀，下一轮据此强制跑一次 rank=1。"""
    try:
        p = _fts_dirty_marker()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(datetime.utcnow().isoformat(), encoding="utf-8")
    except Exception:  # noqa: BLE001
        logger.warning("file_fts dirty marker create failed", exc_info=True)


def _fts_clear_dirty() -> None:
    """同步成功后清标记 —— 标记只代表「有一次同步没收尾」，不代表索引永久有问题。"""
    try:
        _fts_dirty_marker().unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        logger.warning("file_fts dirty marker clear failed", exc_info=True)


async def _fts_integrity_check(run_id: int) -> str:
    """rank=1 完整性校验（索引 vs external content 表），返回 "ok" / "failed"。

    用一次性 session：校验是一条 INSERT，失败会把事务打成 DEACTIVE；隔离后
    绝不污染扫描主 session（R20 的 SAVEPOINT 契约不能退化）。
    """
    t0 = time.monotonic()
    try:
        async with async_session() as check_session:
            await check_session.execute(text(FTS_INTEGRITY_CHECK_SQL))
            await check_session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "FTS_SYNC_INTEGRITY event=file_scan check=rank1 result=failed "
            "error_type=%s elapsed_ms=%.1f run_id=%s",
            type(exc).__name__, (time.monotonic() - t0) * 1000.0, run_id,
            exc_info=True)
        return "failed"
    logger.info(
        "FTS_SYNC_INTEGRITY event=file_scan check=rank1 result=ok elapsed_ms=%.1f run_id=%s",
        (time.monotonic() - t0) * 1000.0, run_id)
    return "ok"


async def _fts_full_rebuild(run_id: int | None = None) -> bool:
    """全量重建 file_fts —— **唯一允许重建的兜底路径**（7.7 万行 / 数分钟写锁）。

    ⚠️ SQL 字面量必须留在本文件（r16/r20/r25 冻结断言）；本函数也必须定义在
    run_scan_worker 之后（见本节顶部注释）。成功返回 True；失败只记 warning
    返回 False（不把异常抛进 run 收尾）。
    """
    t0 = time.monotonic()
    try:
        async with async_session() as rebuild_session:
            await rebuild_session.execute(
                text("INSERT INTO file_fts(file_fts) VALUES('rebuild')"))
            await rebuild_session.commit()
    except Exception:  # noqa: BLE001
        logger.warning("file_fts rebuild failed", exc_info=True)
        return False
    logger.info("FTS_REBUILD event=file_scan mode=full rows=full elapsed_ms=%.1f run_id=%s",
                (time.monotonic() - t0) * 1000.0, run_id)
    return True


class _FtsIntegrityError(RuntimeError):
    """内部信号：校验失败 / 缺精确变更清单 ⇒ 走全量 rebuild 兜底（不进 run 错误）。"""


async def _sync_file_fts_after_scan(
    change_rows: list[dict], change_count: int, run_id: int,
) -> None:
    """扫描收尾的 FTS 同步：逐行增量优先，全量 rebuild 只兜底（卡 task-5）。

    ## 为什么必须拆掉全量 rebuild

    旧实现只要本轮有 ≥1 个变更就 `INSERT INTO file_fts(file_fts) VALUES('rebuild')`：
    7.7 万文档全量重建期间持 SQLite 单写锁**数分钟**，调度器 / 文件执行器 / job
    worker 全部 `database is locked`（2026-11-22 05:00 实测）。本函数改为把
    `change_rows` 逐行按 FTS5 协议同步（每批 commit 让锁），锁窗毫秒级。

    ## 兜底（唯一允许 rebuild 的三条路）

    ① 有变更数却没有精确清单（理论上不该发生 —— 宁可全量重建也不许静默漏同步）；
    ② 增量同步抛错（含 FTS5 协议报 `database disk image is malformed`）；
    ③ rank=1 校验失败（索引与内容表不一致）。
    兜底成功后还要再校验一次，通过才清脏标记 —— 宁可下一轮反复，不可静默陈旧。

    ## 校验降频（Lead 2026-11-22 裁决 B）

    rank=1 是**全索引**比对（实测 7.7 万行 4.3s ≈ 全量 rebuild 的 22%），每轮都跑
    等于把刚压下去的写锁窗又抬回来。改用与 DB 同目录的脏标记 `.file-fts-dirty`：
    增量**开始前**建标记、成功后删；只有「开始前标记已存在」（上轮同步被打断）或
    「本次走了兜底」才跑 rank=1。env `TRIDEA_FILE_FTS_INTEGRITY=always|dirty|off`。

    每次同步都打一条结构化日志：mode / rows / batches / integrity / integrity_trigger /
    fallback / elapsed_ms / started_at / finished_at / run_id。
    """
    started_at = datetime.utcnow()
    t0 = time.monotonic()
    loop_lag.set_phase("fts_sync")
    mode = _fts_integrity_mode()
    rows = len(change_rows)
    batches = 0
    fallback = 0
    reason = ""
    integrity = "off"
    dirty_before = False
    check_trigger = "no"

    if mode != "off":
        dirty_before = _fts_dirty_exists()
        # 先建标记再同步：同步中途被强杀时，这枚标记就是「下轮必须校验」的证据。
        _fts_mark_dirty()

    try:
        if not change_rows:
            reason = f"missing_change_rows(change_count={change_count})"
            raise _FtsIntegrityError(reason)
        # 专属 session：增量同步会按批 commit，不能把扫描主 session 的未决改动顺带提交。
        async with async_session() as fts_session:
            stats = await fs_service.sync_file_fts_incremental(fts_session, change_rows)
        batches = int(stats.get("batches", 0) or 0)
        if mode != "off":
            _fts_clear_dirty()          # 同步收尾成功 ⇒「未收尾」标记使命结束
        if mode == "always":
            check_trigger = "always"
        elif mode == "dirty" and dirty_before:
            check_trigger = "dirty"
        if check_trigger != "no":
            integrity = await _fts_integrity_check(run_id)
            if integrity != "ok":
                reason = "integrity_check_failed"
                raise _FtsIntegrityError(reason)
    except Exception as exc:  # noqa: BLE001
        fallback = 1
        if not reason:
            reason = "incremental_sync_error"
        logger.warning(
            "FTS_SYNC_FALLBACK event=file_scan path=quick_scan reason=%s error_type=%s "
            "run_id=%s rows=%d — fall back to full FTS rebuild（写锁窗为分钟量级）",
            reason, type(exc).__name__, run_id, rows, exc_info=True)
        if await _fts_full_rebuild(run_id):
            if mode != "off":
                # 兜底之后必须再校验一次：确认 rebuild 真把索引修好，才敢清脏标记；
                # 校验不过 ⇒ 标记留着，下一轮继续强制校验（宁可反复，不可静默陈旧）。
                integrity = await _fts_integrity_check(run_id)
                if integrity == "ok":
                    _fts_clear_dirty()
                if check_trigger == "no":
                    check_trigger = "fallback"
    finally:
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        logger.info(
            "FTS_SYNC event=file_scan path=quick_scan mode=%s rows=%s batches=%d "
            "integrity=%s integrity_trigger=%s fallback=%d elapsed_ms=%.1f "
            "started_at=%s finished_at=%s run_id=%s%s",
            "rebuild" if fallback else "incremental",
            "full" if fallback else str(rows),
            batches, integrity, check_trigger, fallback, elapsed_ms,
            started_at.isoformat(timespec="milliseconds"),
            datetime.utcnow().isoformat(timespec="milliseconds"),
            run_id,
            ("" if not reason else " reason=" + reason),
        )


def _run_age_seconds(run, now: datetime) -> float | None:
    """started_at 是 naive UTC；缺失返回 None（判不了，不猜）。"""
    if run.started_at is None:
        return None
    return (now - run.started_at).total_seconds()


def normalize_run_view(run, now: datetime, *, stale_seconds: int = STALE_RUN_SECONDS) -> dict:
    """只读响应视图：超时 running 展示为 failed，绝不写 ORM/setattr/commit。

    finished_at 保留库内原值；display_finished_at 是展示参考时刻。
    """
    base = {
        "id": run.id, "status": run.status,
        "scanned_count": run.scanned_count, "new_count": run.new_count,
        "updated_count": run.updated_count, "skipped_links": run.skipped_links,
        "error_message": run.error_message,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "normalized": False,
        "normalized_from": None,
        "normalized_reason": None,
        "display_finished_at": None,
        "stale_seconds": stale_seconds,
    }
    age = _run_age_seconds(run, now)
    is_stale = run.status == "running" and age is not None and age > stale_seconds
    if not is_stale:
        return base
    reason = f"stale: running > {stale_seconds}s (process restart?)"
    return {
        **base,
        "status": "failed",
        "error_message": reason,
        "normalized": True,
        "normalized_from": "running",
        "normalized_reason": reason,
        "display_finished_at": run.finished_at.isoformat() if run.finished_at else now.isoformat(),
    }


@router.get("/runs")
async def list_runs(request: Request, db: AsyncSession = Depends(get_db), limit: int = Query(20, ge=1, le=200)):
    reject_unknown_query(request, {"limit"})
    rows = (await db.execute(select(FileScanRun).order_by(FileScanRun.started_at.desc()).limit(limit))).scalars().all()
    now = datetime.utcnow()
    return {"items": [normalize_run_view(r, now) for r in rows]}


@router.post("/index-paths")
async def index_explicit_paths(body: dict, request: Request, db: AsyncSession = Depends(get_db),
                               _token: str = Depends(require_write_token)):
    """仅索引明确给出的 regular files；不扫描、不决定、不创建任何处置授权。"""
    paths = file_index_paths.validate_body(body)
    # 先整批词法规范化，再整批敏感检查，任何文件的磁盘读取之前就拒绝。
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        if any(file_path_hidden(path, prefixes) for path in paths):
            raise HTTPException(403, detail={"error": "forbidden", "message": WRITE_FORBIDDEN_DETAIL})
    await db.rollback()  # 不把敏感前缀 SELECT 的事务带入线程哈希阶段。
    rows = await file_index_paths.index_paths(db, paths)
    return {"items": [_as_item(loc, entry) for loc, entry in rows]}


@router.get("", dependencies=[Depends(_guard_file_read_query)])
@_with_file_read_budget
async def list_files(request: Request, db: AsyncSession = Depends(get_db),
                     status: str | None = Query(None), category: str | None = Query(None),
                     limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                     host_path: list[str] | None = Query(None)):
    reject_unknown_query(request, {"status", "category", "limit", "offset", "host_path"})
    paths = None
    if host_path is not None:
        if len(host_path) > file_index_paths.MAX_PATHS:
            raise HTTPException(422, detail={"error": "too_many_paths", "max": file_index_paths.MAX_PATHS})
        paths = [file_index_paths.canonical_path(path) for path in host_path]
    conditions = []
    if paths is not None:
        await file_index_paths.prepare_path_lookup(db)
        conditions.append(file_index_paths.path_clause(FileLocation.host_path, paths))
    # 敏感隔离阶段 2：普通身份看不到落在敏感项目 repo_path 前缀下的文件。
    # 条件加在 `total` 的 subquery 之前 ⇒ total 与 items 同口径。
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        conditions.append(file_path_visible_clause(FileLocation.host_path, prefixes))
    if status:
        conditions.append(FileLocation.status == status)
    elif paths is None:
        conditions.append(FileLocation.status != "disposed")
    if category:
        conditions.append(FileEntry.category == category)

    join_on_entry = FileEntry.id == FileLocation.file_entry_id
    # Exact count of the same location/entry join, but count only the location key:
    # the previous count(stmt.subquery()) made SQLite form a subquery containing
    # every ORM-selected column (including the potentially 64-KiB content_text).
    # Keep the inner join even without category filtering: pre-existing orphan
    # locations were excluded by the original list join and must stay excluded.
    count_stmt = (
        select(func.count(FileLocation.id))
        .select_from(FileLocation)
        .join(FileEntry, join_on_entry)
    )
    total = (await db.execute(count_stmt.where(*conditions))).scalar() or 0

    # First page by lightweight metadata only. In particular, do not select a
    # potentially 64-KiB body into SQLite's ORDER BY temporary records.
    has_text = FileEntry.content_text.is_not(None) & (FileEntry.content_text != "")
    rows = (await db.execute(
        select(
            FileLocation.id.label("id"),
            FileEntry.id.label("entry_id"),
            FileLocation.host_path.label("host_path"),
            FileLocation.rel_path.label("rel_path"),
            FileEntry.size.label("size"),
            FileEntry.ext.label("ext"),
            FileEntry.category.label("category"),
            FileLocation.status.label("status"),
            FileLocation.decision.label("decision"),
            FileEntry.truncated.label("truncated"),
            FileLocation.mtime.label("mtime"),
            FileLocation.first_seen.label("first_seen"),
            FileLocation.last_seen.label("last_seen"),
        )
        .select_from(FileLocation)
        .join(FileEntry, join_on_entry)
        .where(*conditions)
        .order_by(FileLocation.last_seen.desc())
        .limit(limit)
        .offset(offset)
    )).all()

    # Preserve bool(content_text) exactly, but evaluate it only for this page's
    # unique entry IDs. Returning a SQL boolean avoids materializing the body in
    # Python, and prevents text payloads from participating in the broad sort.
    has_text_by_entry = {}
    entry_ids = {row.entry_id for row in rows}
    if entry_ids:
        text_flags = (await db.execute(
            select(FileEntry.id, has_text)
            .where(FileEntry.id.in_(entry_ids))
        )).all()
        has_text_by_entry = {entry_id: bool(flag) for entry_id, flag in text_flags}
    now = datetime.utcnow()
    return {
        "total": total, "limit": limit, "offset": offset,
        "items": [
            _as_item_fields(
                {**dict(row._mapping), "has_text": has_text_by_entry.get(row.entry_id, False)},
                now=now,
            )
            for row in rows
        ],
    }


def _age_days(ts: float | datetime | None, now: datetime) -> float | None:
    """年龄算符（未 round）：ts 为 mtime(epoch 秒) 或 first_seen(naive UTC datetime)。

    缺失一律 None —— 禁止兜 0 / "" / 1970-01-01（冻结口径 §2.2）。
    只在响应出口 round(…, 2)：7 天闸仍消费未 round 的 _content_age_days(loc)。
    """
    if not ts:
        return None
    ref = datetime.utcfromtimestamp(ts) if isinstance(ts, (int, float)) else ts
    return (now - ref).total_seconds() / 86400.0


def _path_age_days(loc: FileLocation, now: datetime | None = None) -> float | None:
    """路径年龄 = now - first_seen（纯展示字段，不进任何闸 / WHERE / cutoff）。"""
    return _age_days(loc.first_seen, now or datetime.utcnow())


def _as_item_fields(fields: dict, *, now: datetime | None = None) -> dict:
    """从最小字段映射构造文件 item，供 ORM 与轻量列表 projection 共用。"""
    ref = now or datetime.utcnow()
    content_age = _age_days(fields["mtime"], ref)
    path_age = _age_days(fields["first_seen"], ref)
    return {
        "id": fields["id"], "host_path": fields["host_path"], "rel_path": fields["rel_path"],
        "size": fields["size"], "ext": fields["ext"], "category": fields["category"],
        "status": fields["status"], "decision": fields["decision"],
        "has_text": bool(fields["has_text"]), "truncated": fields["truncated"],
        "mtime": datetime.utcfromtimestamp(fields["mtime"]).isoformat() if fields["mtime"] else None,
        "first_seen": fields["first_seen"].isoformat() if fields["first_seen"] else None,
        "last_seen": fields["last_seen"].isoformat() if fields["last_seen"] else None,
        # 缺失 → JSON null；不复制 decide 响应里既有的 `age_days or 0` 兜底。
        "content_age_days": round(content_age, 2) if content_age is not None else None,
        "path_age_days": round(path_age, 2) if path_age is not None else None,
    }


def _as_item(loc: FileLocation, e: FileEntry, *, now: datetime | None = None) -> dict:
    """4 个端点的 ORM item 出口：search / queue / detail 仍需正文时使用。"""
    return _as_item_fields({
        "id": loc.id, "host_path": loc.host_path, "rel_path": loc.rel_path,
        "size": e.size, "ext": e.ext, "category": e.category,
        "status": loc.status, "decision": loc.decision,
        "has_text": bool(e.content_text), "truncated": e.truncated,
        "mtime": loc.mtime, "first_seen": loc.first_seen, "last_seen": loc.last_seen,
    }, now=now)



@router.get("/tree", dependencies=[Depends(_guard_file_read_query)])
@_with_file_read_budget
async def tree(db: AsyncSession = Depends(get_db), request: Request = None):
    # 本端点不接受任何 query（按分类聚合，无筛选面）⇒ 不挂守卫，
    # 显式登记在 tests/test_query_param_contract.py 的 _NO_QUERY_ENDPOINTS。
    # 敏感隔离阶段 2：分类计数必须与列表同源收窄（计数差会泄漏敏感文件数量）。
    stmt = (
        select(FileEntry.category, func.count()).select_from(FileLocation)
        .join(FileEntry, FileEntry.id == FileLocation.file_entry_id)
        .where(FileLocation.status != "disposed")
    )
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        stmt = stmt.where(file_path_visible_clause(FileLocation.host_path, prefixes))
    rows = (await db.execute(stmt.group_by(FileEntry.category))).all()
    return {"tree": [{"category": c or "其他", "count": n} for c, n in rows]}


@router.get("/search")
async def search(request: Request, q: str = Query(..., min_length=1), limit: int = Query(20, ge=1, le=100),
                 db: AsyncSession = Depends(get_db)):
    reject_unknown_query(request, {"q", "limit"})
    q = q.strip()
    if not q:
        raise HTTPException(status_code=422, detail={"error": "empty_query"})
    mode = "fts_trigram"
    ids: list[str] = []
    if len(q) < 3:
        # trigram 对 <3 字符零命中（实测）⇒ 回落 LIKE，并明示模式
        mode = "like_short"
        rows = (await db.execute(
            select(FileLocation.id).join(FileEntry, FileEntry.id == FileLocation.file_entry_id)
            .where(FileEntry.content_text.like(f"%{q}%")).limit(limit)
        )).all()
        ids = [r[0] for r in rows]
    else:
        # FTS5 里 - ( ) " 等是运算符：直接传 "node_modules" 没问题，但 "a-b" 会被解释成
        # a NOT b。包成短语（双引号，内部双引号转义）最稳。
        fts_q = '"' + q.replace('"', '""') + '"'
        try:
            # FTS 返回的是整数 rowid（= file_search_src.rid），必须 join 回业务主键。
            # ⚠️ 直接把 rowid 当 location_id 用 ⇒ 结果恒空，而且不报错（静默失败）。
            rows = (await db.execute(text(
                "SELECT s.location_id FROM file_fts f "
                "JOIN file_search_src s ON s.rid = f.rowid "
                "WHERE file_fts MATCH :q LIMIT :n"
            ), {"q": fts_q, "n": limit})).all()
            ids = [r[0] for r in rows]
        except Exception:  # noqa: BLE001
            mode = "like"
            rows = (await db.execute(
                select(FileLocation.id).join(FileEntry, FileEntry.id == FileLocation.file_entry_id)
                .where(FileEntry.content_text.like(f"%{q}%")).limit(limit)
            )).all()
            ids = [r[0] for r in rows]
    if not ids:
        return {"query": q, "search_mode": mode, "items": []}
    locs = (await db.execute(select(FileLocation).where(FileLocation.id.in_(ids)))).scalars().all()
    # 敏感隔离阶段 2：内容搜索是最容易绕过列表过滤的旁路（按正文命中直接给 path/snippet）
    # ⇒ 命中 id 回到 location 后，再用**同一前缀判据**剔一次（Python 侧用同一归一化函数）。
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        locs = [loc for loc in locs if not file_path_hidden(loc.host_path, prefixes)]
    items = []
    for loc in locs:
        entry = (await db.execute(select(FileEntry).where(FileEntry.id == loc.file_entry_id))).scalar_one_or_none()
        if entry is None:
            continue
        items.append({**_as_item(loc, entry), "snippet": _snippet(entry.content_text, q)})
    return {"query": q, "search_mode": mode, "items": items}


def _snippet(text_: str | None, q: str) -> str:
    if not text_:
        return ""
    low, ql = text_.lower(), q.lower()
    pos = low.find(ql)
    if pos < 0:
        return text_[:200]
    start = max(0, pos - 60)
    end = min(len(text_), pos + len(q) + 60)
    return ("…" if start > 0 else "") + text_[start:end] + ("…" if end < len(text_) else "")


#: 逾期阈值（与 services/file_scan.OVERDUE_DAYS 同源，用户第 4 条：≤7d 必须人工）
OVERDUE_DAYS = fs_service.OVERDUE_DAYS

#: AI 允许的决策（delete 永远不允许 AI 做）
AI_ALLOWED = {"keep", "archive"}
ALL_DECISIONS = {"keep", "archive", "delete"}

#: R2 设计 §12：/decide 的 409 终态集合保持原兼容面（7 天闸零改动）。
#: approved 是 enqueue_dispose 写的「已批准、等执行」，不是 /decide 的终态；
#: 但它与 executed/missing/disposed 一样都不该再出现在「待决策」队列里。
DECISION_TERMINAL_STATUSES = ("executed", "disposed", "missing")
QUEUE_EXCLUDED_STATUSES = ("approved", "executed", "missing", "disposed")
QUEUE_BUCKETS = ("needs_human", "agent_actionable", "awaiting_human")


@router.post("/{location_id}/decide")
async def decide(location_id: str, body: dict, db: AsyncSession = Depends(get_db),
                 _token: str = Depends(require_write_token),
                 request: Request = None):
    """给一条路径下决策。

    ## 硬闸（政策 A 与外置逐版本复核；写死在 API 层，不靠 UI 拦）

    - `content_age <= 7d`（未逾期）且 actor 是 `agent:*` ⇒ **422 必须人工授权**；
      （批内例外：人工预批准批次覆盖闸 2/3 —— 人建批时已逐个见过）
    - `delete` + `agent:*` ⇒ 必须 location ∈ **开放预批准批次**（政策 A，req 台账 581），
      否则 422：`not_in_approval_batch`（不在批次）/ `batch_exhausted`（耗尽）/
      `batch_closed`（人工关闭）。人工 delete 行为完全不变；
    - 状态必须是 `indexed` / `proposed` / `awaiting_human`（已执行/已处置的不能再改）；
      批内也拦（闸 4 不被批次覆盖）。

    ## 批次引用（外置 AI 的接入口）

    服务端**按 location 反查开放批次**（缺省，外置 AI 只需
    `{action: "delete", by: "agent:<name>"}`）；body 也可显式带
    `approval_batch_id` —— 给了就必须匹配（批次存在、含本条）。
    """

    loc = (await db.execute(select(FileLocation).where(FileLocation.id == location_id))).scalar_one_or_none()
    if loc is None:
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    # 敏感隔离阶段 3 写闸：隐藏前缀文件 ⇒ 403（读侧 404；写侧 403 是既定不对称）。
    # 必须在任何状态改写 / work_item 入队之前。
    if await hidden_file_ref(db, loc.host_path, request):
        raise HTTPException(status_code=403, detail={
            "error": "forbidden", "message": WRITE_FORBIDDEN_DETAIL})

    action = (body or {}).get("action")
    actor = (body or {}).get("by") or _actor_or_fallback(_token)
    reason = (body or {}).get("reason") or ""

    if action not in ALL_DECISIONS:
        raise HTTPException(status_code=422, detail={
            "error": "invalid_action", "allowed": sorted(ALL_DECISIONS), "got": action,
        })
    if loc.status in DECISION_TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail={"error": "terminal_state", "status": loc.status})

    is_agent = isinstance(actor, str) and actor.startswith("agent:")
    if action == "delete" and not is_agent:
        # 外置批准成员不能通过自报 human 绕开 manifest；仅收窄该类批次，
        # 人工 legacy 批外/旧批次的 delete、keep 否决与关闭语义不变。
        external_batch = select(DisposeApprovalBatch).join(
            DisposeApprovalBatchItem, DisposeApprovalBatchItem.batch_id == DisposeApprovalBatch.id
        ).where(DisposeApprovalBatchItem.location_id == loc.id,
                DisposeApprovalBatch.created_by.startswith("agent:"))
        # 即使调用方显式引用错误/不匹配的批次，也不能把查询范围缩窄后
        # 落回 human legacy 路径；同一 location 的任一开放 external batch 都受保护。
        external_batch = external_batch.where(DisposeApprovalBatch.status == "open")
        if await db.scalar(external_batch.limit(1)) is not None:
            raise HTTPException(422, detail={"error": "external_review_reviewer_mismatch"})

    # ── 闸 1（政策 A，2026-11-14）：agent delete 须 location ∈ 开放预批准批次 ──
    # 放行依据 = 人工预批准或固定版本外置复核，不是任意 agent 自主删除。
    # 外置批次另验来源证据与 >7d；人工 legacy 保留闸 2/3 覆盖；
    # 闸 4（终端状态）/ 闸 5（硬链接组）不被覆盖，human 行为完全不变。
    approval_batch_id: str | None = None
    if is_agent and action == "delete":
        _batch, _gate = await file_dispose.resolve_agent_delete_batch(
            db, loc.id, batch_id=(body or {}).get("approval_batch_id"))
        if _batch is None:
            _msgs = {
                "not_in_approval_batch":
                    "AI delete 必须先由人工创建预批准批次（POST /api/files/approval-batches）；"
                    "这条路径不在任何开放批次里",
                "batch_exhausted": "批次已耗尽（成员全部处理完），批内剩余授权已收回",
                "batch_closed": "批次已被人工关闭，批内剩余授权已收回",
                "batch_not_found": "显式引用的批次不存在",
            }
            raise HTTPException(status_code=422, detail={
                "error": _gate,
                "message": _msgs.get(_gate, "AI delete 未获预批准批次授权"),
            })
        approval_batch_id = _batch.id
        if _batch.created_by.startswith("agent:") and _batch.created_by != actor:
            raise HTTPException(status_code=422, detail={"error": "external_review_reviewer_mismatch"})

    # ── P1 硬闸（2026-11-05）：unknown 来源且无命中规则 ⇒ 不许处置 ──────
    # 理由：用户原话「不知道要不要删，不删就越积越多」。判不出「从哪来」的文件，
    # 让它进 decisions 只会把「不知道」变成一个假的「已决定」。
    # 判据：origin_kind='unknown' 且 matched_rule_id 为空 ⇒ 422（谁都不行，含人工）。
    # 批内 agent delete 例外：人工预批准已覆盖（见上方闸 1 注释）。
    _origin = (loc.origin_kind or "unknown")
    if approval_batch_id is None and _origin == "unknown" and not loc.matched_rule_id:
        raise HTTPException(status_code=422, detail={
            "error": "unknown_origin",
            "message": "这条文件判不出来源（unknown）。先建一条 path_rule 覆盖它所在目录，再来处置。",
            "hint": "POST /api/files/path-rules  {root_id, rel_dir_prefix, origin_kind, verdict}",
        })

    age_days = _content_age_days(loc)
    # 批内 agent delete 例外：≤7d 闸由人工预批准覆盖（闸 3，同上）。
    if (approval_batch_id is None and is_agent
            and age_days is not None and age_days <= OVERDUE_DAYS):
        raise HTTPException(status_code=422, detail={
            "error": "awaiting_human",
            "message": f"文件未逾期（content_age={age_days:.2f}d <= {OVERDUE_DAYS}d），必须人工授权",
            "content_age_days": round(age_days, 2),
        })

    # ── P3：落成 work_item（由本进程执行器领取）─────────────────────
    # work_item 带租约/attempts/留痕，崩了自动回 pending，不卡死。
    # Docker 只读挂载是历史形态；原生模式执行器在后端进程内。
    _entry = (await db.execute(
        select(FileEntry).where(FileEntry.id == loc.file_entry_id)
    )).scalar_one_or_none()

    # 执行前二次校验（API 层已拦过一次，这里再拦 —— 决策与执行可能隔几小时）
    _pre = await file_dispose.precheck_with_db(
        db, loc, _entry, actor, action,
        agent_delete_authorized=bool(approval_batch_id),
    )
    if not _pre.ok:
        raise HTTPException(status_code=422, detail={
            "error": _pre.reason,
            "message": "执行前置校验未通过",
            "detail": _pre.detail,
        })

    if action == "keep":
        loc.status = "kept"
        loc.decision = action
        loc.decided_by = actor
        loc.decided_at = datetime.utcnow()
        loc.decided_reason = reason
        await db.flush()
        # 成员处理完 ⇒ 所在开放批次立即耗尽（含人工 keep，决策落定即消耗授权面）。
        await file_dispose.settle_open_batches_for_location(db, loc.id)
        await db.commit()
        return {"id": loc.id, "decision": action, "status": loc.status,
                "content_age_days": round(age_days or 0, 2), "queued": False}

    work = await file_dispose.enqueue_dispose(db, loc, _entry, action, actor, reason,
                                              approval_batch_id=approval_batch_id)
    # 成员处理完 ⇒ 所在开放批次立即耗尽（decide 时刻翻转，不等下一次查询）。
    await file_dispose.settle_open_batches_for_location(db, loc.id)
    await db.commit()
    return {"id": loc.id, "decision": action, "status": loc.status,
            "content_age_days": round(age_days or 0, 2), "queued": True,
            "work_id": work.id, "target_path": loc.archived_to}


def _content_age_days(loc: FileLocation, now: datetime | None = None) -> float | None:
    """内容年龄 = now - mtime（**不是 first_seen**：首扫会把所有文件的 first_seen 洗成今天）。

    7 天闸唯一消费点，数值口径与改前逐字一致（未 round）；单参数旧签名保留兼容
    test_file_scan_p1.py:280。新增的 now 只供 _as_item / 测试注入固定时钟。
    """
    return _age_days(loc.mtime, now or datetime.utcnow())



def _queue_scope():
    """GET /queue 的单一状态作用域：排除四类终态；其余状态（含 kept）保持可读。"""
    return FileLocation.status.notin_(QUEUE_EXCLUDED_STATUSES)


async def _attach_screening_hints(db: AsyncSession, buckets: dict[str, list[dict]]) -> None:
    """/queue 三桶样例行 additive 补 origin_kind / caption / summary（缺失一律 null）。

    为什么不改 _as_item：它是 list / search / queue / detail 四个端点的单一出口，
    在出口加键会波及全部端点契约；本辅助只服务决策队列的勾选视图
    （批次创建的 LLM 粗筛辅助展示，卡 08bf3206 §4：只展示不自动批）。
    """
    ids = [it["id"] for rows in buckets.values() for it in rows]
    if not ids:
        return
    origins = dict((await db.execute(
        select(FileLocation.id, FileLocation.origin_kind)
        .where(FileLocation.id.in_(ids))
    )).all())
    notes = (await db.execute(
        select(FileNote).where(FileNote.file_location_id.in_(ids))
    )).scalars().all()
    note_map = {n.file_location_id: n for n in notes}
    for rows in buckets.values():
        for it in rows:
            it["origin_kind"] = origins.get(it["id"]) or "unknown"
            n = note_map.get(it["id"])
            it["caption"] = (n.caption if n and n.caption else None)
            it["summary"] = (n.summary if n and n.summary else None)


def _bucket_where(kind: str, cutoff: float):
    """三个桶共用同一状态作用域；只追加 content_text / mtime 判据。"""
    common = _queue_scope()
    if kind == "needs_human":
        return common & FileEntry.content_text.is_(None)
    if kind == "agent_actionable":
        return common & FileEntry.content_text.is_not(None) & (FileLocation.mtime < cutoff)
    if kind == "awaiting_human":
        return common & FileEntry.content_text.is_not(None) & (FileLocation.mtime >= cutoff)
    raise ValueError(f"unknown queue bucket: {kind}")


@router.get("/queue", dependencies=[Depends(_guard_file_read_query)])
@_with_file_read_budget
async def decision_queue(request: Request, db: AsyncSession = Depends(get_db),
                         limit: int = Query(100, ge=1, le=500)):
    """决策队列：counts 全量聚合，三个桶各自取最老 limit 条。

    R2：旧实现把「全表最老 limit 行」取回来再分桶，未逾期的 awaiting_human
    永远排在后面，出现「计数 176、展开 0 行」。现在每桶独立 WHERE + 同一 cutoff
    + ORDER BY mtime ASC LIMIT limit；终态由 QUEUE_EXCLUDED_STATUSES 统一排除。
    """
    reject_unknown_query(request, {"limit"})
    import time as _time
    now = _time.time()
    now_dt = datetime.utcfromtimestamp(now)
    cutoff = now - OVERDUE_DAYS * 86400
    excluded = list(QUEUE_EXCLUDED_STATUSES)

    # 敏感隔离阶段 2：普通身份的三桶计数/样例/终态排除数全部按同一前缀判据收窄
    # （计数差 → 敏感文件数量，本身就是泄漏）。裸 SQL 用 json_each 单参片段，
    # ORM 查询用同一个 `file_path_visible_clause`（判据唯一）。
    privileged = is_privileged_request(request)
    prefixes: list[str] = []
    hidden_sql = ""
    hidden_params: dict = {}
    if not privileged:
        prefixes = await hidden_repo_path_prefixes(db)
        hidden_sql = hidden_file_path_sql("l.host_path")
        hidden_params = {"hidden_prefixes": hidden_prefixes_param(prefixes)}

    # ── 全量计数：scope = status NOT IN 四类终态；不带 limit ───────────────
    counts = {key: 0 for key in QUEUE_BUCKETS}
    agg = (await db.execute(text(
        "SELECT "
        "  SUM(CASE WHEN e.content_text IS NULL THEN 1 ELSE 0 END) AS needs_human, "
        "  SUM(CASE WHEN e.content_text IS NOT NULL AND l.mtime < :cut THEN 1 ELSE 0 END) AS agent_actionable, "
        "  SUM(CASE WHEN e.content_text IS NOT NULL AND l.mtime >= :cut THEN 1 ELSE 0 END) AS awaiting_human "
        "FROM file_locations l JOIN file_entries e ON e.id = l.file_entry_id "
        "WHERE l.status NOT IN :excluded" + hidden_sql
    ).bindparams(bindparam("excluded", expanding=True)),
        {"cut": cutoff, "excluded": excluded, **hidden_params})).fetchone()
    if agg is not None:
        counts = {
            "needs_human": int(agg[0] or 0),
            "agent_actionable": int(agg[1] or 0),
            "awaiting_human": int(agg[2] or 0),
        }

    # ── 排除数：全表按终态统计，不套 bucket/cutoff scope ───────────────────
    excluded_row = (await db.execute(text(
        "SELECT COUNT(*) FROM file_locations l WHERE l.status IN :excluded" + hidden_sql
    ).bindparams(bindparam("excluded", expanding=True)),
        {"excluded": excluded, **hidden_params})).scalar_one()
    excluded_terminal_count_all = int(excluded_row or 0)
    disposed_count = int((await db.execute(text(
        "SELECT COUNT(*) FROM file_locations l WHERE l.status = 'disposed'" + hidden_sql
    ), dict(hidden_params))).scalar_one() or 0)
    # design §2.2 / lead 11:40：excluded_terminal_count 是全表四态排除数，不套 scope。
    # 另给 *_all 同值审计键与 non_disposed_terminal_count，避免两种口径混用。
    excluded_terminal_count = excluded_terminal_count_all
    non_disposed_terminal_count = excluded_terminal_count_all - disposed_count

    # ── 样例：每桶独立 WHERE + LIMIT，不再是一把全表最老 N ─────────────────
    buckets: dict[str, list[dict]] = {}
    sample_meta: dict[str, dict] = {}
    predicates = {
        "needs_human": _bucket_where("needs_human", cutoff),
        "agent_actionable": _bucket_where("agent_actionable", cutoff),
        "awaiting_human": _bucket_where("awaiting_human", cutoff),
    }
    # 敏感隔离阶段 2：样例行与 counts 同一前缀判据（否则"计数里有、展开里没有"）。
    # 条件并入 predicates（而不是在下面的既有循环里再加一段）——保持既有变异测试
    # （tests/test_file_queue_r2.py 的 global_oldest_sample 锚点）逐字可匹配。
    if not privileged:
        _file_visible = file_path_visible_clause(FileLocation.host_path, prefixes)
        predicates = {key: and_(cond, _file_visible) for key, cond in predicates.items()}
    for bucket in QUEUE_BUCKETS:
        rows = (await db.execute(
            select(FileLocation, FileEntry)
            .join(FileEntry, FileEntry.id == FileLocation.file_entry_id)
            .where(_queue_scope())
            .where(predicates[bucket])
            .order_by(FileLocation.mtime.asc()).limit(limit)
        )).all()
        buckets[bucket] = [_as_item(loc, entry, now=now_dt) for loc, entry in rows]
        total = counts[bucket]
        returned = len(rows)
        sample_meta[bucket] = {
            "returned": returned,
            "total": total,
            "truncated": returned < total,
            "covered": total == 0 or returned > 0,
        }

    # ── LLM 粗筛辅助（政策 A 批次制 · 卡 08bf3206）：给样例行 additive 补三键 ──
    # origin_kind / caption / summary 只读展示，帮人决定把谁圈进预批准批次；
    # 不新增任何 LLM 调用（老板口径：内置 LLM 只能粗略不能全信 ——
    # 人工预批准是唯一授权面）。不改 _as_item：它是 4 个端点的单一出口。
    await _attach_screening_hints(db, buckets)

    total_locations = sum(counts.values())
    return {
        "buckets": buckets,
        "counts": counts,
        "sample_size": sum(sample_meta[k]["returned"] for k in QUEUE_BUCKETS),
        "sample_size_by_bucket": {k: sample_meta[k]["returned"] for k in QUEUE_BUCKETS},
        "sample_meta": sample_meta,
        "sample_policy": "oldest_per_bucket",
        "sample_limit_per_bucket": limit,
        "total_locations": total_locations,
        "excluded_terminal_count": excluded_terminal_count,
        "excluded_terminal_count_all": excluded_terminal_count_all,
        "disposed_count": disposed_count,
        "non_disposed_terminal_count": non_disposed_terminal_count,
        "scanned_locations": total_locations + excluded_terminal_count_all,
        "non_disposed_locations": total_locations + non_disposed_terminal_count,
        "queue_excluded_statuses": excluded,
        "overdue_days": OVERDUE_DAYS,
    }


@router.post("/decide-batch")
async def decide_batch(body: dict, db: AsyncSession = Depends(get_db),
                       _token: str = Depends(require_write_token),
                       request: Request = None):
    """批量决策。逐条走与单条相同的闸（不因为批量就放行）。

    返回每条的结果；只要有 1 条被拒就整体 207（多状态），不让界面以为全成了。
    """
    ids = (body or {}).get("ids") or []
    action = (body or {}).get("action")
    actor = (body or {}).get("by") or _actor_or_fallback(_token)
    reason = (body or {}).get("reason") or ""
    if not isinstance(ids, list) or not ids:
        raise HTTPException(status_code=422, detail={"error": "ids_required"})
    if len(ids) > 200:
        raise HTTPException(status_code=422, detail={"error": "too_many_ids", "max": 200})
    # 敏感隔离阶段 3 写闸：批量里出现隐藏前缀文件 ⇒ **整请求 403**（写闸语义；
    # 不落到 207 的逐条 detail —— 逐条码会把"哪一条被拒"变成可探测信号）。
    # 逐条 `decide()` 内仍有同一判据（防单条入口绕过），这里是批量的统一前置。
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        hidden_rows = (
            await db.execute(select(FileLocation.host_path).where(FileLocation.id.in_(ids)))
        ).scalars().all()
        if any(file_path_hidden(h, prefixes) for h in hidden_rows):
            raise HTTPException(status_code=403, detail={
                "error": "forbidden", "message": WRITE_FORBIDDEN_DETAIL})

    results = []
    ok = 0
    for lid in ids:
        try:
            r = await decide(lid, {"action": action, "by": actor, "reason": reason}, db,
                            request=request)
            results.append({"id": lid, "ok": True, "status": r.get("status")})
            ok += 1
        except HTTPException as exc:
            results.append({"id": lid, "ok": False, "code": exc.status_code, "detail": exc.detail})
    return JSONResponse(
        status_code=200 if ok == len(ids) else 207,
        content={"ok_count": ok, "fail_count": len(ids) - ok, "results": results},
    )


@router.get("/repos")
async def list_repos(db: AsyncSession = Depends(get_db), request: Request = None):
    """git 仓库聚合列表（来源记录，不是删除授权）。

    ⚠️ 敏感隔离阶段 2：`repo_root` 落在敏感项目 `repo_path` 前缀下的仓库行对普通身份
    隐藏（`repo_root` 就是项目目录本身 —— 这条最容易直接泄漏敏感项目路径）。

    ## 为什么要有这个端点

    用户原话：「这些文件在被创造的时候 和被遗留的时候，都没有人去记录」。
    把 .git/** 完全排除会让「越积越多」重新变成黑盒 —— 要的是**来源记录**，不是看不见。

    ## remote_kind 只描述形态

    https_public 不代表远端存在（github.com/foo/bar 实测 404）。
    本端点**不联网**，不回答「能不能重建」。
    """
    stmt = select(GitRepo).order_by(GitRepo.size_bytes.desc())
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        stmt = stmt.where(file_path_visible_clause(GitRepo.repo_root, prefixes))
    rows = (await db.execute(stmt)).scalars().all()
    return {"items": [{
        "id": r.id, "repo_root": r.repo_root, "remote_url": r.remote_url,
        "remote_kind": r.remote_kind, "has_sync_trace": None,
        "last_commit_at": r.last_commit_at.isoformat() if r.last_commit_at else None,
        "last_commit_sha": r.last_commit_sha, "worktree_clean": r.worktree_clean,
        "size_bytes": r.size_bytes, "pack_bytes": r.pack_bytes, "file_count": r.file_count,
    } for r in rows]}


@router.get("/path-rules")
async def list_path_rules(db: AsyncSession = Depends(get_db)):
    """列出全部处置规则。"""
    rows = (await db.execute(select(PathRule).order_by(PathRule.decided_at.desc()))).scalars().all()
    return {"items": [{
        "id": r.id, "root_id": r.root_id, "rel_dir_prefix": r.rel_dir_prefix,
        "name_pattern": r.name_pattern, "origin_kind": r.origin_kind,
        "verdict": r.verdict,
        "expires_at": r.expires_at.isoformat() if r.expires_at else None,
        "decided_by": r.decided_by, "note": r.note,
    } for r in rows]}


@router.post("/path-rules")
async def create_path_rule(body: dict, db: AsyncSession = Depends(get_db),
                           _token: str = Depends(require_write_token),
                           request: Request = None):
    """建一条处置规则。**三条防误伤闸全部强制**（多角色 2026-11-05 裁决）。

    ## 闸 1：dry-run 必须回显命中条数
    ## 闸 2：命中 > 全库 20% ⇒ 只能存 verdict=ask
    ## 闸 3：命中 0 条 ⇒ 拒绝（写错的规则和没用的规则长得一样）

    ## 为什么 scope 不是通配符

    自由 glob（如 X:/Workspace/temp/*）一条就能命中全库。所以拆成三段：
    root_id + rel_dir_prefix + name_pattern，name_pattern 只匹配最后一段、不做通配。
    「所有 node_modules」= name_pattern="node_modules" + 空 prefix。
    """
    scope_prefix = (body.get("rel_dir_prefix") or "").strip("/")
    name_pattern = body.get("name_pattern") or None
    origin_kind = body.get("origin_kind") or "unknown"
    verdict = body.get("verdict") or "ask"
    root_id = body.get("root_id") or None
    by = body.get("by") or _actor_or_fallback(_token)
    note = body.get("note") or ""

    # ── 闸 0：不许通配 ───────────────────────────────────────────────
    if "*" in scope_prefix or "?" in scope_prefix or "**" in scope_prefix:
        raise HTTPException(status_code=422, detail={"error": "wildcard_forbidden",
            "message": "rel_dir_prefix 不允许通配符。要表达「所有 node_modules」请用 name_pattern。"})
    if name_pattern and ("/" in name_pattern or "*" in name_pattern or "**" in name_pattern):
        raise HTTPException(status_code=422, detail={"error": "wildcard_forbidden",
            "message": "name_pattern 只匹配最后一段，不允许 / 或通配符。"})
    if verdict not in ("keep", "delete_after", "ask"):
        raise HTTPException(status_code=422, detail={"error": "invalid_verdict",
            "allowed": ["keep", "delete_after", "ask"]})

    # ── 闸 1：dry-run 算命中 ────────────────────────────────────────
    # 敏感隔离阶段 3（卡面 B 组）：本端点用写方法做读（dry-run 回显 matched/total/sample）
    # ⇒ 必须按**读规则**处理：隐藏前缀行不得进入 matched / total / sample
    # （数量差本身就是信息；sample 会直接回显 host_path）。privileged 看全量。
    visible_conditions = []
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        visible_conditions.append(file_path_visible_clause(FileLocation.host_path, prefixes))
    total = (
        await db.execute(
            select(func.count()).select_from(FileLocation).where(*visible_conditions)
        )
    ).scalar() or 0
    rows = (
        await db.execute(
            select(FileLocation.rel_path, FileLocation.host_path).where(*visible_conditions)
        )
    ).all()
    hits = []
    for rel, host in rows:
        rel_norm = (rel or "").replace("\\", "/")
        name = rel_norm.rsplit("/", 1)[-1]
        dir_part = rel_norm.rsplit("/", 1)[0] if "/" in rel_norm else ""
        if scope_prefix and not (dir_part == scope_prefix or dir_part.startswith(scope_prefix + "/")):
            continue
        if name_pattern and name != name_pattern:
            continue
        hits.append(host)

    # ── 闸 3：0 命中拒绝 ────────────────────────────────────────────
    if not hits:
        raise HTTPException(status_code=422, detail={"error": "no_matches",
            "message": "这条规则命中 0 个文件。写错的规则和没用的规则长得一样，拒绝保存。"})

    # ── 闸 2：>20% 只能 ask ─────────────────────────────────────────
    ratio = (len(hits) / total) if total else 0
    if ratio > 0.20 and verdict != "ask":
        raise HTTPException(status_code=422, detail={"error": "too_broad",
            "message": f"这条规则命中 {len(hits)}/{total} ({ratio:.0%})，超过 20% 上限。只能存成 verdict=ask。",
            "matched": len(hits), "total": total})

    # ── verdict=keep 必须带 expires_at（否则 keep 一次 = 永久） ──────
    expires_at = None
    if verdict == "keep":
        raw_exp = body.get("expires_at")
        if not raw_exp:
            from datetime import timedelta as _td
            expires_at = datetime.utcnow() + _td(days=90)   # 默认 90 天
        else:
            try:
                expires_at = datetime.fromisoformat(str(raw_exp).replace("Z", "+00:00")).replace(tzinfo=None)
            except ValueError:
                raise HTTPException(status_code=422, detail={"error": "invalid_expires_at"})

    rule = PathRule(
        root_id=root_id, rel_dir_prefix=scope_prefix, name_pattern=name_pattern,
        origin_kind=origin_kind, verdict=verdict, expires_at=expires_at,
        decided_by=by, note=note,
    )
    db.add(rule)
    await db.commit()
    await db.refresh(rule)
    return {"id": rule.id, "matched": len(hits), "total": total,
            "sample": hits[:5], "verdict": verdict,
            "expires_at": expires_at.isoformat() if expires_at else None}


# ---------------------------------------------------------------------------
# 扫描根管理（批次 4 · 多扫描根）：列出 / 新增 / 启停（glob 可选改） / 删除。
#
# 边界（任务卡 2026-11-14，逐条对应）：
# 1. 新增**不自动触发扫描** —— 只插一行；触发仍只走 POST /scan 与定时 job。
# 2. ensure_default_root 语义不动：无根时 begin_scan_run 仍保底建默认根 X:/Workspace/temp。
# 3. host_prefix 沿既有模式：库里只存宿主形态路径；扫描时才经 resolve_scan_base
#    （HOST_PREFIX / TRIDEA_FILE_SCAN_BASE）映射，本模块不做任何路径改写。
# 4. 单根不变量：这些端点是**新增面**，既有端点的响应一字不改 —— 库里只有默认根时
#    各既有端点行为与多根无关（负向对照见 tests/test_file_scan_multiroot.py）。
# ---------------------------------------------------------------------------

#: 绝对路径判据（入库前已归一成 / 形态）：
#:   [A-Za-z]:/… = Windows 盘符   //… = UNC   /… = POSIX
_ABSOLUTE_PATH_RE = re.compile(r"^(?:[A-Za-z]:/|//|/)")


def _normalize_host_root(raw: str) -> str:
    """入库形态与既有默认根 X:/Workspace/temp 一致：反斜杠 → 正斜杠、去尾部分隔符。"""
    return (raw if isinstance(raw, str) else "").strip().replace("\\", "/").rstrip("/")


def _validate_host_root(raw) -> tuple[str, str | None]:
    """绝对路径校验。返回 (规范化路径, None) 或 ("", 错误原因)。

    三判据：非空 / 绝对（盘符、UNC、POSIX）/ 无通配符（通配属于 glob 字段）。
    相对路径一律拒：扫描器按进程 cwd 解析相对路径，换启动目录就静默扫别处 ——
    报错比错扫便宜。盘符根（"E:/" 归一后只剩 "E:"）也拒：全盘扫描几乎必是手误。
    """
    norm = _normalize_host_root(raw)
    if not norm:
        return "", "路径为空"
    if not _ABSOLUTE_PATH_RE.match(norm):
        return "", f"必须是绝对路径（Windows 盘符 / UNC / POSIX），收到：{norm}"
    if "*" in norm or "?" in norm:
        return "", "根路径不允许通配符（通配属于 include_glob / exclude_glob）"
    return norm, None


def _root_view(r: ScanRoot) -> dict:
    return {
        "id": r.id, "host_root": r.host_root,
        "include_glob": r.include_glob, "exclude_glob": r.exclude_glob,
        "enabled": bool(r.enabled),
        "first_scan_at": r.first_scan_at.isoformat() if r.first_scan_at else None,
        "last_scan_at": r.last_scan_at.isoformat() if r.last_scan_at else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


async def _find_duplicate_root(db: AsyncSession, norm: str) -> ScanRoot | None:
    """同根判定：斜杠形态 + 大小写归一（Windows 路径不区分大小写）。"""
    key = norm.casefold()
    rows = (await db.execute(select(ScanRoot))).scalars().all()
    for r0 in rows:
        if _normalize_host_root(r0.host_root).casefold() == key:
            return r0
    return None


@router.get("/roots")
async def list_scan_roots(db: AsyncSession = Depends(get_db)):
    """列出全部扫描根。排序 = created_at,id（run_scan_worker 的遍历序 = 代表根优先 + 此序）。"""
    rows = (await db.execute(
        select(ScanRoot).order_by(ScanRoot.created_at, ScanRoot.id)
    )).scalars().all()
    items = [_root_view(r) for r in rows]
    return {"items": items, "total": len(items),
            "enabled_count": sum(1 for x in items if x["enabled"])}


@router.post("/roots")
async def create_scan_root(body: dict, db: AsyncSession = Depends(get_db),
                           _token: str = Depends(require_write_token)):
    """新增扫描根（**不自动触发扫描**）。同根重复 ⇒ 409。"""
    raw = (body or {}).get("host_root")
    if not isinstance(raw, str):
        raise HTTPException(status_code=422, detail={
            "error": "invalid_path", "message": "host_root 必须是字符串（绝对路径）"})
    norm, err = _validate_host_root(raw)
    if err:
        raise HTTPException(status_code=422, detail={
            "error": "invalid_path", "message": err, "host_root": raw})
    dup = await _find_duplicate_root(db, norm)
    if dup is not None:
        raise HTTPException(status_code=409, detail={
            "error": "duplicate_root",
            "message": "该扫描根已存在（路径按斜杠/大小写归一后重复）",
            "root_id": dup.id, "host_root": dup.host_root})
    include_glob = (body or {}).get("include_glob")
    exclude_glob = (body or {}).get("exclude_glob")
    enabled = (body or {}).get("enabled")
    for name, val in (("include_glob", include_glob), ("exclude_glob", exclude_glob)):
        if val is not None and not isinstance(val, str):
            raise HTTPException(status_code=422, detail={
                "error": "invalid_glob", "message": f"{name} 必须是字符串"})
    if enabled is not None and not isinstance(enabled, bool):
        raise HTTPException(status_code=422, detail={
            "error": "invalid_enabled", "message": "enabled 必须是布尔"})
    # glob 两列由 scan_root 消费（批次 2 卡 2c50f95d：按 rel_path 过滤，空 include_glob 视为 "**/*"）。
    root = ScanRoot(
        host_root=norm,
        include_glob=include_glob if include_glob is not None else "**/*",
        exclude_glob=exclude_glob if exclude_glob is not None else "",
        enabled=True if enabled is None else enabled,
    )
    db.add(root)
    await db.commit()
    await db.refresh(root)
    return _root_view(root)


@router.patch("/roots/{root_id}")
async def update_scan_root(root_id: str, body: dict, db: AsyncSession = Depends(get_db),
                           _token: str = Depends(require_write_token)):
    """启停 / 改 glob（均可选，只改出现过的键）。停用后该根不再被 run_scan_worker 遍历。"""
    root = await db.get(ScanRoot, root_id)
    if root is None:
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    payload = body or {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=422, detail={
                "error": "invalid_enabled", "message": "enabled 必须是布尔"})
        root.enabled = payload["enabled"]
    for name in ("include_glob", "exclude_glob"):
        if name in payload:
            if not isinstance(payload[name], str):
                raise HTTPException(status_code=422, detail={
                    "error": "invalid_glob", "message": f"{name} 必须是字符串"})
            setattr(root, name, payload[name])
    await db.commit()
    await db.refresh(root)
    return _root_view(root)


@router.delete("/roots/{root_id}")
async def delete_scan_root(root_id: str, db: AsyncSession = Depends(get_db),
                           _token: str = Depends(require_write_token)):
    """删除扫描根。仍有 file_locations / git_repos 挂在该根 ⇒ 409 root_in_use（防悬空）。

    默认根删掉后由 begin_scan_run → ensure_default_root 保底重建（既有语义，非本端点职责）。
    """
    root = await db.get(ScanRoot, root_id)
    if root is None:
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    loc_n = (await db.execute(
        select(func.count()).select_from(FileLocation).where(FileLocation.root_id == root_id)
    )).scalar() or 0
    repo_n = (await db.execute(
        select(func.count()).select_from(GitRepo).where(GitRepo.root_id == root_id)
    )).scalar() or 0
    if loc_n or repo_n:
        raise HTTPException(status_code=409, detail={
            "error": "root_in_use",
            "message": "该根仍有文件位置 / git 仓库记录，先处置或另删（防决策队列悬空）",
            "file_locations": int(loc_n), "git_repos": int(repo_n)})
    await db.delete(root)
    await db.commit()
    return {"ok": True, "id": root_id}


@router.post("/{location_id}/vision")
async def vision_one(location_id: str, body: dict | None = None, db: AsyncSession = Depends(get_db),
                     _token: str = Depends(require_write_token),
                     request: Request = None):
    """让 AI「过目」一张图（P2）。返回 caption + 落库记录。

    ## 为什么这是独立端点

    用户原话：「图注不能成为唯一真源，图片的真实内容还是需要 ai 自己过目一次」。
    所以除了入库时的批量图注，AI 还需要一条**主动看某一张**的路。

    ## 与批量图注的区别

    · 批量：后台慢跑，受路径黑名单/体积/脱敏三闸约束
    · 本端点：**用户/agent 显式指名**那一张，是「过目」不是「批量外发」
      因此不受路径黑名单拦截，但仍过脱敏 + 仍记 egress

    ⚠️ **敏感隔离阶段 3 修正上面那句"不受路径黑名单拦截"**（卡面 B 组点名）：
    批量图注的"路径黑名单"与**敏感项目前缀**不是同一道闸。敏感项目 `repo_path` 前缀下的
    文件对普通身份**不可见** ⇒ 本端点按读规则返回 **404（与文件不存在逐字相同）**，
    且必须在 `_vision_client()` / 读盘 / 外发 LLM **之前**返回（否则先把敏感图片
    发给模型再报错，等于泄漏已经发生）。特权身份不受影响。

    ## 返回

    caption + model + egress 记录 id。上层据此写 evidence `file:<id>@<sha256>`。
    """
    loc = (await db.execute(select(FileLocation).where(FileLocation.id == location_id))).scalar_one_or_none()
    if loc is None:
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    # 敏感隔离阶段 3（卡面 B 组）：隐藏前缀文件 ⇒ 404，与"不存在"逐字相同。
    # 必须在读盘 / `_vision_client()` / 外发之前（泄漏一旦发出就收不回）。
    if await hidden_file_ref(db, loc.host_path, request):
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    entry = (await db.execute(select(FileEntry).where(FileEntry.id == loc.file_entry_id))).scalar_one_or_none()
    if entry is None or (entry.ext or "").lower() not in file_caption.VISION_EXTS:
        raise HTTPException(status_code=415, detail={
            "error": "not_an_image", "ext": (entry.ext if entry else ""),
            "allowed": sorted(file_caption.VISION_EXTS),
        })

    real = to_host_path(loc.host_path)
    try:
        with open(real, "rb") as f:
            raw = f.read()
    except OSError:
        raise HTTPException(status_code=404, detail={"error": "file_missing", "path": loc.host_path})
    raw_sha = hashlib.sha256(raw).hexdigest()
    if len(raw) != entry.size or raw_sha != entry.sha256:
        raise HTTPException(status_code=409, detail={"error": "sha_mismatch"})
    client = await _vision_client()
    if client is None:
        raise HTTPException(status_code=503, detail={"error": "no_llm_client"})

    import base64 as _b64
    b64 = _b64.b64encode(raw).decode()
    try:
        resp = await client.chat_client.chat.completions.create(
            model=getattr(client, "chat_model", ""),
            max_tokens=300,
            messages=[
                {"role": "system", "content": file_caption.SYSTEM_PROMPT},
                {"role": "user", "content": [
                    {"type": "text", "text": "给这张图写图注。"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
                ]},
            ],
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail={"error": "vision_failed", "message": str(exc)[:300]})

    caption = (resp.choices[0].message.content or "").strip()
    clean, redacted = file_caption.redact_caption(caption)

    note = (await db.execute(select(FileNote).where(FileNote.file_location_id == loc.id))).scalar_one_or_none()
    if note is None:
        note = FileNote(file_location_id=loc.id)
        db.add(note)
    note.caption = clean
    note.caption_model = getattr(client, "chat_model", "llm")
    note.caption_at = datetime.utcnow()
    note.caption_input_sha256 = raw_sha
    note.vision_status = "redacted" if redacted else "ok"
    await db.commit()

    return {
        "id": loc.id, "sha256": raw_sha, "caption": clean,
        "model": note.caption_model, "redacted": redacted,
        "evidence": f"file:{loc.id}@{raw_sha}",
        "note": "真的判定内容请以原图为准；caption 只是检索辅助。",
    }


@router.get("/dispose-queue")
async def dispose_queue(request: Request, db: AsyncSession = Depends(get_db),
                        limit: int = Query(100, ge=1, le=500)):
    """处置队列（P3）：已决策、等本进程执行器领取的任务。

    ## 为什么单独一个端点

    决策（/decide）与执行（本进程执行器）是**两个时刻**。界面要能看出
    「哪些已经批了但还没落地」，否则用户以为点了就生效。
    """
    reject_unknown_query(request, {"limit"})
    from app.models.work import WorkItem
    # 敏感隔离阶段 2：处置队列的 payload 直接带 host_path、target_id 是 location id ⇒
    # 两条归属链都收窄（location 行可能已被清理，所以不能只靠 join）。
    stmt = (
        select(WorkItem).where(WorkItem.work_type.like("file_%"))
        .order_by(WorkItem.created_at.desc()).limit(limit)
    )
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        hidden_loc_ids = select(FileLocation.id).where(
            ~file_path_visible_clause(FileLocation.host_path, prefixes)
        )
        stmt = stmt.where(
            WorkItem.target_id.notin_(hidden_loc_ids),
            or_(
                func.json_extract(WorkItem.payload, '$."host_path"').is_(None),
                file_path_visible_clause(
                    func.json_extract(WorkItem.payload, '$."host_path"'), prefixes
                ),
            ),
        )
    rows = (await db.execute(stmt)).scalars().all()
    return {"items": [{
        "id": r.id, "work_type": r.work_type, "status": r.status,
        "target_id": r.target_id, "payload": r.payload,
        "attempts": r.attempts, "lease_by": r.lease_by,
        "result": r.result,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows], "total": len(rows)}


# ---------------------------------------------------------------------------
# 处置预批准批次（政策 A · 老板 2026-11-14 拍板「预批准批次制」，req 台账 581；
# 卡 08bf3206）。批次是闸 1 的唯一授权面：
#   人工建批（记录批准人/时间/文件集）→ 批内文件允许 agent actor 的 delete
#   （闸 2/3 由批次批准覆盖 —— 依据是人工预批准，不是 AI 自主）→ 外置 AI 逐文件
#   decide → 执行器执行 → 批次耗尽/人工关闭 → 剩余文件回到 422。
# 人工请求兼容；agent 建批必须 external_review v1，关闭仍只允许 human。
# ⚠️ 路由注册必须位于 GET /{location_id} 之前，否则列表/导出会被详情路由吞掉。
# ---------------------------------------------------------------------------

async def _batch_view(db: AsyncSession, b: DisposeApprovalBatch) -> dict:
    """批次响应视图（列表/创建/关闭共用）：元数据 + 进度四数。"""
    counts = await file_dispose.batch_member_counts(db, b.id)
    return {
        "id": b.id, "status": b.status,
        "created_by": b.created_by,
        "created_at": b.created_at.isoformat() if b.created_at else None,
        "note": b.note,
        "closed_at": b.closed_at.isoformat() if b.closed_at else None,
        "closed_by": b.closed_by,
        **counts,
    }


@router.post("/approval-batches")
async def create_approval_batch(body: dict, db: AsyncSession = Depends(get_db),
                                _token: str = Depends(require_write_token),
                                request: Request = None):
    """人工预批准兼容旧请求；agent 须显式提交逐成员、逐版本的 external_review v1。

    actor 兜底仍来自写鉴权依赖；已绑定 agent 不能在 warn 模式冒签 human。
    外置复核是审计声明，不是模型真实性认证；缺复核仍为 agent_forbidden。
    成员非空且≤200、不重复/未知/终态/隐藏，不得重复进入开放批次。
    """
    ids = (body or {}).get("location_ids")
    # ★ `_token` 是 `require_write_token` 的返回值：可能是 token 身份、也可能仍是 "human"
    by = (body or {}).get("by") or _token or "human"
    note = (body or {}).get("note") or ""
    external = (body or {}).get("external_review")
    bound = _actor_or_fallback(_token)
    is_agent = isinstance(by, str) and by.startswith("agent:")
    # 已有 agent 绑定不可代签；off/未绑定返回的 human 只是兼容占位，
    # 此时保留显式 agent 自报身份，并不把共享 token 当模型真实性认证。
    if bound.startswith("agent:") and by != bound:
        raise HTTPException(422, detail={"error": "actor_mismatch"})
    if not isinstance(by, str) or not by or (is_agent and external is None):
        raise HTTPException(status_code=422, detail={
            "error": "agent_forbidden",
            "message": "agent 建批必须有完整 external_review v1；不能冒充 human",
        })
    if is_agent:
        if (set(body) - {"location_ids", "by", "note", "external_review"}
                or body.get("by") != by):
            raise HTTPException(422, detail={"error": "invalid_external_review"})
    elif "external_review" in body:
        raise HTTPException(422, detail={"error": "external_review_requires_agent"})
    if not isinstance(ids, list) or not ids:
        raise HTTPException(status_code=422, detail={"error": "location_ids_required"})
    if len(ids) > 200:
        raise HTTPException(status_code=422, detail={"error": "too_many_ids", "max": 200})
    if not all(isinstance(x, str) and x for x in ids):
        raise HTTPException(status_code=422, detail={"error": "invalid_ids"})
    if len(set(ids)) != len(ids):
        raise HTTPException(status_code=422, detail={"error": "duplicate_ids"})
    if is_agent:
        # SQLite 写事务必须在成员/冲突读取之前开始；同 location 的两个外置
        # 请求不会同时读到空 overlap 集合。human 旧流程不增加锁策略。
        await db.execute(text("BEGIN IMMEDIATE"))
    rows = (await db.execute(
        select(FileLocation).where(FileLocation.id.in_(ids))
    )).scalars().all()
    found = {r.id: r for r in rows}
    missing = [i for i in ids if i not in found]
    if missing:
        raise HTTPException(status_code=422, detail={
            "error": "unknown_locations", "missing": missing[:20]})
    terminal = [i for i in ids if found[i].status in DECISION_TERMINAL_STATUSES]
    if terminal:
        raise HTTPException(status_code=422, detail={
            "error": "invalid_members",
            "message": "已执行/已处置/missing 的文件不能再预批准（闸 4 不被批次覆盖）",
            "locations": terminal[:20]})
    # 敏感隔离阶段 3 写闸：把隐藏前缀文件纳入预批准批次 ⇒ 403（批次是 delete 的授权面，
    # 普通身份不该为看不见的文件造授权；进度数字也会成为数量旁路）。
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        hidden_ids = [i for i in ids if file_path_hidden(found[i].host_path, prefixes)]
        if hidden_ids:
            raise HTTPException(status_code=403, detail={
                "error": "forbidden", "message": WRITE_FORBIDDEN_DETAIL})
    dup_rows = (await db.execute(
        select(DisposeApprovalBatchItem, DisposeApprovalBatch)
        .join(DisposeApprovalBatch,
              DisposeApprovalBatch.id == DisposeApprovalBatchItem.batch_id)
        .where(DisposeApprovalBatchItem.location_id.in_(ids))
        .where(DisposeApprovalBatch.status == "open")
    )).all()
    if dup_rows:
        item0, batch0 = dup_rows[0]
        raise HTTPException(status_code=409, detail={
            "error": "already_in_open_batch",
            "message": "同一文件同时只能在一个开放批次里（重复入批）",
            "location_id": item0.location_id, "batch_id": batch0.id,
            "conflicts": [{"location_id": it.location_id, "batch_id": b.id}
                          for it, b in dup_rows[:20]],
        })
    if is_agent:
        batch_id, note = await file_external_review.create_manifest(db, external, ids, found, by, note)
        batch = DisposeApprovalBatch(id=batch_id, created_by=by, note=note)
    else:
        batch = DisposeApprovalBatch(created_by=by, note=note)
    db.add(batch)
    await db.flush()
    for lid in ids:
        db.add(DisposeApprovalBatchItem(batch_id=batch.id, location_id=lid))
    await db.flush()
    # 全部成员都已在「已处理完」状态（如 kept）⇒ 建批即耗尽，不发空授权面。
    await file_dispose.settle_batch_if_exhausted(db, batch)
    await db.commit()
    await db.refresh(batch)
    return await _batch_view(db, batch)


@router.get("/approval-batches")
async def list_approval_batches(db: AsyncSession = Depends(get_db), request: Request = None):
    """批次列表 + 每批进度（approved/processed/remaining）。

    只读端点，不做耗尽翻转（写状态只发生在 decide / 建批时刻）——
    状态短暂滞后的耗尽判定由 decide 路径的惰性 resolve 兜底（422 照样拦）。

    ⚠️ 敏感隔离阶段 2：批次含敏感目录成员 ⇒ **整批对普通身份隐藏**（进度数字也是
    敏感文件的数量信息；而且导出端点会带全文，批次级隐藏是唯一不矛盾的口径）。
    """
    stmt = select(DisposeApprovalBatch).order_by(
        DisposeApprovalBatch.created_at.desc(), DisposeApprovalBatch.id
    )
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        hidden_loc_ids = select(FileLocation.id).where(
            ~file_path_visible_clause(FileLocation.host_path, prefixes)
        )
        hidden_batch_ids = select(DisposeApprovalBatchItem.batch_id).where(
            DisposeApprovalBatchItem.location_id.in_(hidden_loc_ids)
        )
        stmt = stmt.where(DisposeApprovalBatch.id.notin_(hidden_batch_ids))
    rows = (await db.execute(stmt)).scalars().all()
    items = [await _batch_view(db, b) for b in rows]
    return {"items": items, "total": len(items),
            "open_count": sum(1 for x in items if x["status"] == "open")}


@router.post("/approval-batches/{batch_id}/close")
async def close_approval_batch(batch_id: str, body: dict | None = None,
                               db: AsyncSession = Depends(get_db),
                               _token: str = Depends(require_write_token),
                               request: Request = None):
    """人工关闭批次。关闭后批内**剩余**文件的 agent delete 立即 422 batch_closed。

    已批准在途的 work_item 照常执行 —— 关闭不撤回已批准的授权
    （与「approved = 已批准等执行」同一口径；执行器按 payload 批次引用放行）。
    """
    by = (body or {}).get("by") or _actor_or_fallback(_token)
    if not isinstance(by, str) or not by or by.startswith("agent:"):
        raise HTTPException(status_code=422, detail={
            "error": "agent_forbidden",
            "message": "批次关闭只允许 human actor",
        })
    batch = await db.get(DisposeApprovalBatch, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    # 敏感隔离阶段 3 写闸：批次若含隐藏前缀成员 ⇒ 对普通身份视为不可见 ⇒ 403
    # （与 GET 批次列表/导出的"整批隐藏"同一口径；关批也是写）。
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        hidden_loc_ids = select(FileLocation.id).where(
            ~file_path_visible_clause(FileLocation.host_path, prefixes)
        )
        hidden_member = await db.scalar(
            select(DisposeApprovalBatchItem.id)
            .where(
                DisposeApprovalBatchItem.batch_id == batch.id,
                DisposeApprovalBatchItem.location_id.in_(hidden_loc_ids),
            )
            .limit(1)
        )
        if hidden_member is not None:
            raise HTTPException(status_code=403, detail={
                "error": "forbidden", "message": WRITE_FORBIDDEN_DETAIL})
    if batch.status == "closed":
        raise HTTPException(status_code=409, detail={
            "error": "already_closed", "batch_id": batch.id})
    batch.status = "closed"
    batch.closed_at = datetime.utcnow()
    batch.closed_by = by
    await db.commit()
    await db.refresh(batch)
    return await _batch_view(db, batch)


@router.get("/approval-batches/{batch_id}/export")
async def export_approval_batch(
    batch_id: str, db: AsyncSession = Depends(get_db), request: Request = None
):
    """外置交接面：批次上下文包（JSON），给外置 AI 逐文件分析用。

    只导 **remaining**（还在等决策）的成员 —— 已处理完的成员由 decide/执行器
    留痕，再进上下文包只会浪费外置 AI 的预算。字段：
    location_id / host_path / origin_kind / content_age_days / size / category /
    caption / summary / 正文（**既有 content_text 截断口径**：扫描时已截到 64KB，
    这里原样透传不二次截断，truncated/content_bytes 说明截断事实）/
    external_decision 留空（外置 AI 逐文件分析后自行回填并调 decide）。

    caption/summary 是内置 LLM 的粗筛产物，**仅供参考不是唯一真源**
    （老板口径：内置 LLM 只能粗略不能全信）；本端点不新增任何 LLM 调用。
    """
    batch = await db.get(DisposeApprovalBatch, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    # 敏感隔离阶段 2：批次在普通身份下不可见（含敏感目录成员）⇒ 与"批次不存在"同款 404。
    # 这一步是**必须**的：导出会原样带 content_text（全文），是文件域最大的泄漏面。
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        hidden_loc_ids = select(FileLocation.id).where(
            ~file_path_visible_clause(FileLocation.host_path, prefixes)
        )
        hidden_member = await db.scalar(
            select(DisposeApprovalBatchItem.id)
            .where(
                DisposeApprovalBatchItem.batch_id == batch.id,
                DisposeApprovalBatchItem.location_id.in_(hidden_loc_ids),
            )
            .limit(1)
        )
        if hidden_member is not None:
            raise HTTPException(status_code=404, detail={"error": "not_found"})
    counts = await file_dispose.batch_member_counts(db, batch.id)
    rows = (await db.execute(
        select(FileLocation, FileEntry, FileNote)
        .join(DisposeApprovalBatchItem,
              DisposeApprovalBatchItem.location_id == FileLocation.id)
        .join(FileEntry, FileEntry.id == FileLocation.file_entry_id)
        .outerjoin(FileNote, FileNote.file_location_id == FileLocation.id)
        .where(DisposeApprovalBatchItem.batch_id == batch.id)
        .where(FileLocation.status.notin_(file_dispose.BATCH_SETTLED_STATUSES))
        .where(FileLocation.decision.is_(None))
        .order_by(FileLocation.mtime.desc())
    )).all()
    items = []
    for loc, entry, note in rows:
        age = _content_age_days(loc)
        items.append({
            "location_id": loc.id,
            "host_path": loc.host_path,
            "rel_path": loc.rel_path,
            "origin_kind": loc.origin_kind or "unknown",
            "matched_rule_id": loc.matched_rule_id,
            "status": loc.status,
            "size": entry.size,
            "sha256": entry.sha256,
            "file_entry_id": entry.id,
            "is_text": entry.is_text,
            "ext": entry.ext,
            "category": entry.category,
            "content_age_days": round(age, 2) if age is not None else None,
            "caption": (note.caption if note and note.caption else None),
            "caption_model": (note.caption_model if note and note.caption else None),
            "summary": (note.summary if note and note.summary else None),
            "internal_analysis": file_external_review.screening_basis(entry, note),
            "content_text": entry.content_text,
            "content_truncated": bool(entry.truncated),
            "content_bytes": entry.content_bytes,
            "external_decision": {"action": None, "reason": None, "decided_by": None},
        })
    return {
        "batch": {
            "id": batch.id, "status": batch.status,
            "created_by": batch.created_by,
            "created_at": batch.created_at.isoformat() if batch.created_at else None,
            "note": batch.note,
            **counts,
        },
        "items": items,
        "contract": {
            "decide": "POST /api/files/{location_id}/decide  "
                      "{action:'delete', by:'agent:<name>', reason:'…'}",
            "progress": "GET /api/files/approval-batches",
            "note": "批内文件经人工或外置逐版本复核批准；外置复核不放宽七天过期条件；"
                    "闸 4（终态）/闸 5（硬链接组）仍然生效；"
                    "caption/summary 仅供参考，不是唯一真源，外置 AI 决策前仍须自己过目原文/原图",
        },
    }


@router.get("/{location_id}")
async def detail(location_id: str, db: AsyncSession = Depends(get_db), request: Request = None):
    loc = (await db.execute(select(FileLocation).where(FileLocation.id == location_id))).scalar_one_or_none()
    if loc is None:
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    # 敏感隔离阶段 2：普通身份读敏感目录下的文件 ⇒ 与"不存在"逐字相同的 404
    # （详情带 host_path / content_preview ⇒ 不隐藏就等于绕过列表）。
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        if file_path_hidden(loc.host_path, prefixes):
            raise HTTPException(status_code=404, detail={"error": "not_found"})
    entry = (await db.execute(select(FileEntry).where(FileEntry.id == loc.file_entry_id))).scalar_one_or_none()
    note = (await db.execute(select(FileNote).where(FileNote.file_location_id == loc.id))).scalar_one_or_none()
    # entry 缺失时前端也必须拿到 null，而不是 undefined（冻结口径 §2.2 规则 5）。
    base = _as_item(loc, entry) if entry else {
        "id": loc.id, "host_path": loc.host_path,
        "content_age_days": None, "path_age_days": None, "first_seen": None,
    }
    return {
        **base,
        "content_preview": (entry.content_text or "")[:2000] if entry else "",
        "summary": note.summary if note else None,
        "snippet": note.snippet if note else None,
        "tree_path": note.tree_path if note else None,
        "summary_stale": _summary_stale(note, entry),
        "internal_analysis": file_external_review.screening_basis(entry, note) if entry else {"basis": "unavailable"},
        # R15：图注是已落库的前置索引，只在详情暴露；不重跑 LLM、不调 /vision。
        # note 缺失 / caption 为空 ⇒ 四键一律 JSON null（不省略、不兜 "" 或 0）。
        "caption": note.caption if note and note.caption else None,
        "caption_model": note.caption_model if note and note.caption else None,
        "caption_at": note.caption_at.isoformat() if note and note.caption and note.caption_at else None,
        "vision_status": note.vision_status if note and note.caption else None,
        **_preview_metadata(entry, loc),
    }


def _summary_stale(note: FileNote | None, entry: FileEntry | None) -> bool:
    """摘要是否已过时：摘要所依据的正文哈希 ≠ 当前正文哈希。

    这是设计稿 §5 里「摘要与正文不符」那条 silent failure 的判据 —— 没有它，
    正文更新后界面会继续显示旧摘要，而且不报错。
    """
    if note is None or entry is None or not note.summary_input_sha256:
        return False
    return note.summary_input_sha256 != hashlib.sha256((entry.content_text or "").encode("utf-8")).hexdigest()



@router.get("/{location_id}/preview")
async def preview(location_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    """只读返回图片字节；A/B 前端方案共用，不写库、不写盘、不读任意路径参数。

    六道闸顺序：路径黑名单 → 体积 → MIME 白名单 → 链接/普通文件 →
    现场 lstat/只读打开 → 现读 bytes sha256 与库内一致。
    """
    reject_unknown_query(request, set())
    loc = (await db.execute(select(FileLocation).where(FileLocation.id == location_id))).scalar_one_or_none()
    if loc is None:
        raise _preview_error(404, "not_found")
    # 敏感隔离阶段 2：敏感目录下的图片不返回字节（与"文件不存在"同款 404；不要 403 ——
    # 403 会确认"这个 id 存在且属于敏感项目"）。
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        if file_path_hidden(loc.host_path, prefixes):
            raise _preview_error(404, "not_found")
    entry = (await db.execute(select(FileEntry).where(FileEntry.id == loc.file_entry_id))).scalar_one_or_none()
    if entry is None:
        raise _preview_error(404, "not_found")
    # 闸 1：路径黑名单（纯字符串，不读盘）
    if file_caption.is_path_denied(loc.host_path):
        raise _preview_error(403, "path_denied")
    # 闸 2：体积（库内元数据 + 现场 stat 双读）
    if (entry.size or 0) > PREVIEW_MAX_IMAGE_BYTES:
        raise _preview_error(413, "too_large")
    # 闸 3：显式 MIME 白名单，SVG 不在内
    ext = (entry.ext or "").lower()
    mime = PREVIEW_MIME.get(ext)
    if mime is None:
        raise _preview_error(415, "not_an_image", allowed=sorted(PREVIEW_MIME))
    real = to_host_path(loc.host_path)
    # 闸 4：链接/junction/非普通文件
    try:
        st = os.lstat(real)
    except OSError:
        raise _preview_error(404, "file_missing")
    if fs_service.is_link(real) or not stat.S_ISREG(st.st_mode):
        raise _preview_error(409, "junction_or_link")
    if st.st_size > PREVIEW_MAX_IMAGE_BYTES:
        raise _preview_error(413, "too_large")
    # 闸 5：只读打开 + 现读字节与库内 sha256/尺寸逐字校验
    try:
        with open(real, "rb") as f:
            raw = f.read()
    except OSError:
        raise _preview_error(404, "file_missing")
    if len(raw) != (entry.size or 0) or file_caption._sha256_bytes(raw) != entry.sha256:
        raise _preview_error(409, "sha_mismatch")
    etag = '"' + entry.sha256 + '"'
    headers = {
        "Cache-Control": "private, max-age=300",
        "ETag": etag,
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": "inline",
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    total = len(raw)
    range_header = request.headers.get("range")
    if range_header:
        match = _RE_RANGE.match(range_header.strip())
        if not match:
            raise _preview_error(416, "range_not_satisfiable", total=total)
        start = int(match.group(1))
        end_text = match.group(2)
        end = int(end_text) if end_text else total - 1
        if start > end or start >= total or end >= total:
            headers = dict(headers, **{"Content-Range": f"bytes */{total}"})
            raise HTTPException(status_code=416, detail={"error": "range_not_satisfiable"}, headers=headers)
        part = raw[start:end + 1]
        headers = dict(headers, **{
            "Content-Range": f"bytes {start}-{end}/{total}",
            "Content-Length": str(len(part)),
        })
        return Response(content=part, status_code=206, media_type=mime, headers=headers)
    return Response(content=raw, media_type=mime, headers=headers)


@router.get("/{location_id}/raw")
async def raw(location_id: str, db: AsyncSession = Depends(get_db), request: Request = None):
    """取文件的**文本正文**。无正文的（图片/二进制）返回 415，不返回空串。

    ## 为什么 415 而不是 200 + content:""

    这是「不能成为唯一真源」的底线（用户 2026-11-05：「图注不能成为唯一真源，
    图片的真实内容还是需要 ai 自己过目一次」）。

    实测问题：145KB 的 png 与 0 字节的 txt，在旧实现里**响应完全无法区分**
    （都是 `200 + content:""`）。一个按 content 长度判空的 agent 会把 3.6MB 截图
    记成「空文件，可删」—— 那不是「读不到」，是会诱发误删的错觉。

    现在：
      · 无正文 -> 415 {readable: false, kind: "binary", ext, size}
      · 有正文 -> 200 {path, content}          （原契约不变）
      · 真空文件（0 字节 txt）-> 200 content=""（与二进制可区分）
    """
    loc = (await db.execute(select(FileLocation).where(FileLocation.id == location_id))).scalar_one_or_none()
    if loc is None:
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    # 敏感隔离阶段 2：敏感目录下的正文不返回（与"文件不存在"同款 404）。
    if not is_privileged_request(request):
        prefixes = await hidden_repo_path_prefixes(db)
        if file_path_hidden(loc.host_path, prefixes):
            raise HTTPException(status_code=404, detail={"error": "not_found"})
    entry = (await db.execute(select(FileEntry).where(FileEntry.id == loc.file_entry_id))).scalar_one_or_none()
    text = (entry.content_text if entry else None) or ""
    if not text and entry is not None and entry.size > 0:
        # 有大小但没正文 => 二进制（不是空文件）
        raise HTTPException(status_code=415, detail={
            "readable": False,
            "kind": "binary",
            "ext": entry.ext or "",
            "size": entry.size,
            "message": "该文件没有文本正文（图片/二进制）。可用 GET /api/files/{id}/preview 查看原图字节；预览与图注都是检索辅助，不是唯一真源；外接 AI 决策前仍须自己过目原图。",
        })
    return {"path": loc.host_path, "content": text}
