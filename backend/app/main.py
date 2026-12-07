import logging
import os
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy.exc import OperationalError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
# 卡 e9b6ccc7 / 审计 S5·F6：进程级日志配置**必须在任何 app 模块被使用之前**生效
# （放在这里而不是 lifespan 里：uvicorn 先跑自己的 dictConfig、**再** import 本模块，
#  所以这一步既不会被 uvicorn 覆盖，也不会覆盖 uvicorn 自己的 logger 配置；
#  放进 lifespan 的话，import 期就发生的日志仍然会丢）。
from app.logging_setup import setup_logging

setup_logging()

from app.config import settings
from app.database import init_db, is_sqlite_busy_error
from app.api import note as notes, combos, ai, jobs, settings as settings_api
from app.api import projects as projects_api, tasks as tasks_api
from app.api.tasks_ext import activity_router
from app.api.lineage import router as lineage_router
from app.api import spec_ingest as spec_ingest_api
from app.api.insights import router as insights_router
from app.api.search import router as search_router
from app.api.issues import router as issues_router
from app.api.work import work_router, agent_router
from app.api.requirements import router as requirements_router
from app.api.files import router as files_router
from app.engine.scheduler import scheduler_loop
from app.services.derived_jobs import register_derived_job_handlers
from app.services.jobs import job_worker_loop
from app.services.health_probe import HealthProbe, base_db_state
from app.services.spec_jobs import register_spec_job_handlers
from app.services.upstream_jobs import register_upstream_job_handlers
# 卡 task-2 / 方案 B：读侧令牌开关（默认关闭；普通实例零行为变化）。
from app.read_auth import ReadTokenMiddleware

logger = logging.getLogger("tridea")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _ENGINE_DB_IDENTITIES
    # ── 启动期配置校验（复核反例 2，task-11 / 2026-11-17）────────────────────────
    # **必须在任何业务初始化之前**跑，且**不许 try 住**（异常就是要让进程起不来）。
    #
    # 缺陷回顾（复核员独立复现）：`parse_actor_binding()` 修前是**懒求值** —— 只在第一次
    # 用到它时（`policy` 端点 / 写端点的 `require_write_token`）才解析 ⇒ 配错
    # `TRIDEA_ACTOR_BINDING_MODE=typo` 时 uvicorn **照常启动**、`/api/health` 200，
    # 但 `/api/agent/policy` 与所有写端点 **500**。这正是本仓反复禁止的
    # 「非法配置静默降级」的变种：症状从"闸门没开"变成"服务半死、且看起来健康"。
    #
    # 为什么放 lifespan 而不是模块顶层：顶层 import 期抛错会在 uvicorn 的
    # `--reload`/多 worker 下变成难以定位的循环退出，且 `/api/health` 之前的
    # ASGI 起始阶段不可见；lifespan 里抛 ⇒ uvicorn 打 **"Application startup failed."**
    # + 完整 ValueError 栈，运维一眼能照修。
    #
    # 影响面：**只读 env、无 I/O**（纯函数），默认配置下开销 ~0。
    from app.api.tasks_ext import current_actor_binding
    _binding_cfg = current_actor_binding()
    logger.info(
        "actor binding config loaded: mode=%s allowlist_size=%d token_actor=%s",
        _binding_cfg.mode, len(_binding_cfg.allowlist),
        "configured" if _binding_cfg.token_actor else "absent",
    )

    try:
        await init_db()
        logger.info("Database connected and tables created")

        # v2.4: 从 DB 加载搜索引擎配置到运行时缓存
        try:
            from app.database import async_session
            from app.models.settings import ScheduleConfig
            from app.config import set_enabled_search_engines
            from sqlalchemy import select
            async with async_session() as session:
                result = await session.execute(select(ScheduleConfig).limit(1))
                config = result.scalar_one_or_none()
                if config and config.search_engines:
                    set_enabled_search_engines(config.search_engines)
                    logger.info(f"Loaded search engines from DB: {config.search_engines}")
        except Exception as e:
            logger.warning(f"Failed to load search engines config: {e}")

    except Exception as e:
        logger.exception("Database initialization or migration failed")
        raise

    register_spec_job_handlers()
    register_derived_job_handlers()
    register_upstream_job_handlers()
    from app.services.req_derivation import register_req_derivation_job_handlers
    register_req_derivation_job_handlers()
    from app.services.file_scan_jobs import register_file_scan_job_handlers
    register_file_scan_job_handlers()

    # ── 单实例锁（卡 636dca28 P0，2026-11-16）──────────────────────────────
    # 背景：venv 的 python.exe 是 uv shim，会 fork 真解释器当子进程；杀父不杀子
    # ⇒ 僵尸实例继续跑 scheduler/job worker ⇒ 两实例抢 SQLite 单写锁 ⇒
    # `database is locked` 每分钟 7-10 次（实证见卡 25984fb2 与 services/instance_lock.py）。
    #
    # 拿到锁 ⇒ 跑三个后台循环（正常形态）；
    # 拿不到 ⇒ **仍服务 HTTP**，但不起后台循环（降级，不罢工）。
    # 之所以选择「降级」而不是「直接退出」：本仓的读写请求全都走 HTTP，后台循环只负责
    # 定时/异步作业。让第二个实例只读不跑后台，比让它崩掉对用户更友好；而锁竞争
    # 恰恰只发生在后台循环（scheduler 每秒写 last_run_at、job worker 轮询领任务）。
    from app.services.instance_lock import acquire_instance_lock, release_instance_lock

    # 用 try/finally 包住 yield 之后的全部清理（复核反例②，2026-11-16）：
    # ASGI lifespan 的 yield 之后如果抛异常，**不放在 finally 里**的清理会被跳过 ⇒
    # 锁泄漏（该进程还持着锁，后续实例永远起不了后台循环）+ 三个 background task
    # 不被 cancel。uvicorn 的两条真实路径都不向 yield 抛异常，但这属于「靠上游行为
    # 兜底」，不是本模块的正确性保证 —— 自己兜住成本只有一层缩进。
    _instance_lock_handle = acquire_instance_lock()
    background_tasks: list[asyncio.Task] = []
    try:
        # 捕获 init_db 的池连接证据；检查线程稍后打开的新 fd 不能替旧连接作证。
        _ENGINE_DB_IDENTITIES = _linux_held_identities(_db_path()) if (DB_LIVENESS_PLATFORM or _db_platform()) == "linux" else None
        _health_probe.start()
        if os.environ.get("TRIDEA_BACKGROUND_TASKS", "0").strip().lower() not in {"1", "true", "yes", "on"}:
            logger.info("Background tasks disabled; set TRIDEA_BACKGROUND_TASKS=1 to opt in")
        elif _instance_lock_handle is None:
            logger.warning(
                "Another backend instance holds the lock — this process serves HTTP only, "
                "background loops (scheduler/job worker/file executor) will NOT start. "
                "This is normal for a second instance and prevents SQLite write-lock races."
            )
        else:
            scheduler_task = asyncio.create_task(scheduler_loop())
            job_worker_task = asyncio.create_task(job_worker_loop())

            # P3（2026-11-05）：文件处置执行器 —— 后端进程内，不再是 Windows 计划任务。
            # 用户原话：「难道做成tridea软件的内置功能也需要Windows计划任务吗」⇒ 不需要。
            # Docker 模式下只读挂载会让它每次预检失败（readonly_mount），干净拒绝，不会半截操作。
            from app.services.file_executor import executor_loop
            executor_task = asyncio.create_task(executor_loop())

            background_tasks = [scheduler_task, job_worker_task, executor_task]
            logger.info("Background scheduler, job worker, and file executor started")

        yield

    finally:
        await asyncio.to_thread(_health_probe.stop)
        _ENGINE_DB_IDENTITIES = None
        for task in background_tasks:
            task.cancel()
        for task in background_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        release_instance_lock()

    from app.ai.llm import close_http_client
    from app.ai.searcher import close_search_http_client
    await close_http_client()
    await close_search_http_client()
    logger.info("Background scheduler, job worker, file executor, and shared HTTP clients stopped")


app = FastAPI(
    title=settings.APP_NAME,
    version="0.1.0",
    lifespan=lifespan,
)


@app.exception_handler(OperationalError)
async def sqlite_busy_response(_request: Request, exc: OperationalError):
    if not is_sqlite_busy_error(exc):
        raise exc
    # refresh 等提交后读取也可能繁忙；不承诺未保存，不自动重放写请求。
    return JSONResponse(
        status_code=503,
        content={
            "detail": "数据库繁忙，请先核对本次操作结果，再稍后重试",
            "code": "database_busy",
        },
        headers={"Retry-After": "1"},
    )


# 卡 task-2 / 方案 B（敏感独立空间）：`TRIDEA_REQUIRE_READ_TOKEN=1/true/on` 时，
# `/api/**` 的 GET/HEAD 也要求 `X-Tridea-Token`（默认关闭 ⇒ 普通实例行为逐字不变；
# 独立模块与契约见 app/read_auth.py）。**必须先于 CORS 注册**：Starlette 的
# `add_middleware` 是"后加的更外层" ⇒ 让 CORSMiddleware 在外层，401/503 也带 CORS 头
# （Electron file:// 与 vite dev 跨源调用才读得到错误体）。
app.add_middleware(ReadTokenMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# spec_ingest 必须在 ai 之前注册：GET /api/ai/specs/reqpack 是固定路径，
# 若 ai 的 /specs/{spec_id} 先注册会把 "reqpack" 当成 spec_id 吃掉（路由遮蔽）
app.include_router(notes.router)
app.include_router(combos.router)
app.include_router(spec_ingest_api.router)
app.include_router(ai.router)
app.include_router(jobs.router)
app.include_router(settings_api.router)
app.include_router(projects_api.router)
app.include_router(tasks_api.router)
app.include_router(activity_router)
app.include_router(lineage_router)
# P3 自优化建议卡 + 工作队列 + 写者租约（§5.3）
app.include_router(insights_router)
app.include_router(search_router)
# WS-F（卡 task-17 / 8896068f）：issue 索引只读端点 —— 数据源是 tridea 容器内
# app/services/issue_index.py 生成的文件快照（/data，6h 自动刷新），不连 Hindsight；
# 文件缺失/坏 JSON 一律 503（不假装 200 空列表）。
app.include_router(issues_router)
app.include_router(work_router)
app.include_router(agent_router)
# req-ledger 需求真源台账（卡 40175b4c）：INSERT-only 追加 / 查询 / 有效需求视图 / status 唯一可变
app.include_router(requirements_router)
app.include_router(files_router)


def _db_platform() -> str:
    """OS branch seam; tests inject this without touching the real platform."""
    import sys as _sys
    return _sys.platform


def _db_path():
    from app.database import DB_PATH
    return DB_PATH


def _proc_fd_paths() -> list[str]:
    import glob
    return glob.glob("/proc/self/task/*/fd/*") or glob.glob("/proc/self/fd/*")


DB_LIVENESS_PLATFORM = os.environ.get("TRIDEA_DB_LIVENESS_PLATFORM", "")
_base_db_state = base_db_state
_health_probe = HealthProbe(lambda: _db_path())
_ENGINE_DB_IDENTITIES: set[tuple[int, int]] | None = None


def _linux_held_identities(db_path) -> set[tuple[int, int]]:
    held = set()
    for fd in _proc_fd_paths():
        try:
            link = os.readlink(fd)
            if db_path.name not in link and not link.endswith("(deleted)"):
                continue
            stat = os.stat(fd)
            held.add((stat.st_dev, stat.st_ino))
        except OSError:
            continue
    return held


def _linux_liveness(db_path) -> dict:
    """Linux 的 fd/路径身份与截断判据；checker 自己的 fd 不能掩盖池连接替换。"""
    result = _base_db_state(db_path, "linux")
    stat = os.stat(db_path)
    identity = (stat.st_dev, stat.st_ino)
    held = _linux_held_identities(db_path)
    result["size_bytes"] = stat.st_size
    if stat.st_size == 0:
        result.update(state="truncated", why="库文件是 0 字节（被原地截断）—— 写入必然失败")
    elif _ENGINE_DB_IDENTITIES == set():
        result["why"] = "初始化后未能确认数据库连接 fd"
    elif _ENGINE_DB_IDENTITIES is not None and identity not in _ENGINE_DB_IDENTITIES:
        result.update(state="replaced", why="路径身份与初始化时数据库连接持有的不一致 —— 库文件已替换")
    elif not held:
        result["why"] = "进程尚未持有 db fd"
    elif identity in held:
        result.update(state="ok", why="ok")
    else:
        result.update(state="replaced", why="路径 inode 与进程持有的不一致 —— 库文件被替换/截断过，写入会失败")
    return result


def _db_liveness() -> dict:
    """请求只读完整性快照；Linux 仍即时比对持有 fd、路径 inode 与大小。"""
    try:
        platform = DB_LIVENESS_PLATFORM or _db_platform()
        db_path = _db_path()
        linux = _linux_liveness(db_path) if platform == "linux" else None
        return _health_probe.diagnostics(db_path, platform, linux)
    except Exception as exc:
        result = _base_db_state(_db_path(), DB_LIVENESS_PLATFORM or _db_platform())
        result["why"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        return result


@app.get("/api/health/live")
async def health_live():
    """进程身份与存活，不访问库、文件或后台完整性线程。"""
    return {"status": "ok", "app": settings.APP_NAME, "alive": True}


@app.get("/api/health/ready")
async def health_ready():
    """最近成功的真实 SQL 读取证明就绪；损坏/未知/过期均不返回 ready。"""
    try:
        platform = DB_LIVENESS_PLATFORM or _db_platform()
        db_path = _db_path()
        linux = _linux_liveness(db_path) if platform == "linux" else None
        db = _health_probe.readiness(db_path, platform, linux)
    except Exception as exc:
        db = {"state": "unknown", "why": f"{type(exc).__name__}: {str(exc)[:160]}"}
    ready = db["state"] == "ok"
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": _derive_health_status(db), "app": settings.APP_NAME, "ready": ready, "db": db},
    )


_DB_STATUS = {
    "ok": "ok", "degraded": "degraded", "unknown": "unknown",
    "replaced": "replaced", "truncated": "truncated",
}


def _derive_health_status(db: dict) -> str:
    return _DB_STATUS.get((db or {}).get("state"), "unknown")


@app.get("/api/health")
async def health():
    # E19：**只暴露布尔**（不暴露任何值）—— 便于外部巡察/一条 curl 就确认"是否在匿名模式"。
    # 顶层 status 由 db.state 派生；HTTP 200、app / db / github_token_configured 兼容键不动。
    from app.services.upstream_jobs import _github_headers
    db = _db_liveness()
    return {
        "status": _derive_health_status(db),
        "app": settings.APP_NAME,
        "db": db,
        "github_token_configured": bool(_github_headers()),
    }

frontend_dist = os.environ.get("TRIDEA_FRONTEND_DIST")
if frontend_dist and Path(frontend_dist).is_dir():
    _dist = Path(frontend_dist).resolve()
    _index = _dist / "index.html"
    _assets = _dist / "assets"
    if _assets.is_dir():
        app.mount("/assets", StaticFiles(directory=str(_assets)), name="frontend-assets")

    if _index.is_file():

        @app.api_route("/{full_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
        async def spa_fallback(full_path: str):
            """前端路由回退：/inbox /tasks 等子页刷新或直链不再 404。

            注册在全部 API 路由之后 ⇒ 真实 /api/* 先命中；只有未匹配的 /api/* 才落到这里，
            仍回 JSON 404（不吞 API 的错误语义）。命中仓内真实文件（如 app-icon.png）直接回文件，
            其余一律回 index.html 交给前端路由。
            """
            if full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="Not Found")
            if full_path:
                candidate = (_dist / full_path).resolve()
                if candidate.is_file() and _dist in candidate.parents:
                    return FileResponse(str(candidate))
            return FileResponse(str(_index))

    logger.info("Frontend served from %s (SPA fallback to index.html)", frontend_dist)
