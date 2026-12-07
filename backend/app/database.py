import logging
import os
import sqlite3
from pathlib import Path

from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import default_data_dir, settings

logger = logging.getLogger("tridea")


DB_FILE_NAME = "tridea.db"


def _resolve_db_path() -> Path:
    override = os.environ.get("TRIDEA_DB_PATH")
    if override:
        return Path(override).expanduser().resolve()
    return (default_data_dir() / DB_FILE_NAME).resolve()


DB_PATH = _resolve_db_path()
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
DB_URL = f"sqlite+aiosqlite:///{DB_PATH.as_posix()}"
engine = create_async_engine(DB_URL, echo=False)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@event.listens_for(engine.sync_engine, "reset")
def _rollback_sqlite_on_pool_reset(dbapi_connection, _connection_record, reset_state):
    # COMMIT 返回 BUSY 时 SQLite 仍保留事务，但 SQLAlchemy 的事务可能已失活；
    # transaction_was_reset 不能证明底层已回滚。使用公开 DBAPI 适配器清理，
    # 失败则让连接池按 reset 异常路径作废连接，绝不归还脏事务。
    if reset_state.terminate_only or not reset_state.asyncio_safe:
        return
    dbapi_connection.rollback()


def is_sqlite_busy_error(exc: BaseException) -> bool:
    """仅识别 SQLite 结构化 BUSY/LOCKED（含扩展码），不靠错误文案猜测。"""
    if not isinstance(exc, OperationalError) or not isinstance(exc.orig, sqlite3.Error):
        return False
    code = getattr(exc.orig, "sqlite_errorcode", None)
    return isinstance(code, int) and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


class Base(DeclarativeBase):
    pass


def get_async_session():
    return async_session


async def get_db():
    async with async_session() as session:
        try:
            yield session
        finally:
            await session.close()


async def _column_names(conn, table: str) -> set[str]:
    rows = await conn.execute(text(f"PRAGMA table_info({table})"))
    return {row[1] for row in rows.fetchall()}


async def _ensure_columns(conn, table: str, definitions: dict[str, str]) -> None:
    existing = await _column_names(conn, table)
    for name, definition in definitions.items():
        if name not in existing:
            await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {definition}"))
            logger.info("Migration: added %s.%s", table, name)


async def run_migrations() -> None:
    """Run idempotent schema migrations against the single resolved database."""
    async with engine.begin() as conn:
        await conn.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
        ))
        rows = await conn.execute(text("SELECT version FROM schema_migrations"))
        applied = {row[0] for row in rows.fetchall()}

        migrations = [
            (250, "app_spec_thread_fields", "app_specs", {
                "user_prompt": "TEXT DEFAULT ''",
                "thread_id": "VARCHAR(36) DEFAULT ''",
                "parent_spec_id": "VARCHAR(36)",
            }),
            (260, "app_spec_role", "app_specs", {
                "role": "VARCHAR(50) DEFAULT 'architect'",
            }),
            (300, "combo_content_and_score_v2", "combos", {
                "content_en": "TEXT DEFAULT ''",
                "score_version": "INTEGER DEFAULT 1",
                "rescore_status": "VARCHAR(20) DEFAULT 'pending'",
                "rescored_at": "DATETIME",
            }),
            (301, "app_spec_open_fusion_usage", "app_specs", {
                "open_fusion_used": "BOOLEAN DEFAULT 0",
                "external_concepts": "TEXT DEFAULT '[]'",
                "total_input_tokens": "INTEGER DEFAULT 0",
                "total_output_tokens": "INTEGER DEFAULT 0",
                "estimated_cost_usd": "FLOAT",
            }),
            (310, "derived_data_lifecycle", "notes", {
                "embedding_status": "VARCHAR(20) DEFAULT 'missing'",
                "embedding_content_hash": "VARCHAR(64)",
                "embedding_error": "TEXT",
            }),
            (311, "combo_stale_reason", "combos", {
                "stale_reason": "VARCHAR(40)",
            }),
            (320, "persistent_jobs", "jobs", {
                "dedup_key": "VARCHAR(100)",
            }),
            (321, "app_spec_source_job", "app_specs", {
                "source_job_id": "VARCHAR(36)",
            }),
            (322, "combo_source_job", "combos", {
                "source_job_id": "VARCHAR(36)",
            }),
            (323, "app_spec_truncated", "app_specs", {
                "truncated": "BOOLEAN DEFAULT 0",
            }),
            (324, "persistent_provider_settings", "schedule_config", {
                "embed_base_url": "TEXT DEFAULT ''",
                "embed_api_key": "TEXT DEFAULT ''",
                "embed_model": "VARCHAR(200) DEFAULT ''",
                "combo_threshold": "FLOAT DEFAULT 0.6",
                "merge_threshold": "FLOAT DEFAULT 0.85",
                "max_combos": "INTEGER DEFAULT 10",
                "auto_combo_top_k": "INTEGER DEFAULT 5",
                "auto_combo_value_threshold": "FLOAT DEFAULT 0.35",
                "auto_combo_max_per_note": "INTEGER DEFAULT 9999",
            }),
            # v4 §0 决策 5：auto-combo/backfill 自动扇出默认关闭。
            # 存量为 0 而非 1 —— 老库升级后即处于"关"的状态，
            # 与方案要求的默认关闭一致（不让升级动作悄悄打开扇出）。
            (325, "auto_fanout_disabled", "schedule_config", {
                "auto_fanout_enabled": "BOOLEAN DEFAULT 0",
            }),
            # T-33：项目锁 + 上游跟踪。
            # is_locked 是唯一的「是否接受建议」总闸，与来源（自有/开源）正交：
            # 加锁后卡片零提示，且后台连上游检查都不做（调度侧过滤 + handler 二次防护）。
            # upstream_has_update 刻意不建列 —— 它是 latest != known 的派生结果，
            # 物化成第三份状态会在比对逻辑变更时产生不一致，故只存事实、读取时现算。
            (326, "project_lock_and_upstream", "projects", {
                "is_locked": "BOOLEAN DEFAULT 0",
                "upstream_url": "TEXT",
                "upstream_latest_version": "TEXT",
                "upstream_known_version": "TEXT",
                "upstream_checked_at": "DATETIME",
            }),
            # 上游检查开关与频率（默认 6 小时；与 auto_combo 的 24h 语义不同，故独立字段）
            (327, "upstream_check_schedule", "schedule_config", {
                "upstream_check_enabled": "BOOLEAN DEFAULT 1",
                "upstream_check_interval_hours": "INTEGER DEFAULT 6",
                "upstream_last_run_at": "DATETIME",
            }),
            # T-34：lineage 树结构（方案 §2.1）。老数据回填为"全主线"：
            # is_mainline=1、depth=0、root_id=id、status 按 node_type 映射
            # （promote→suggested、adopt→adopted、complete→active、reject→rejected），
            # 保证历史节点在新树视图里语义正确而不是一片 active。
            (328, "lineage_tree_structure", "lineage_nodes", {
                "root_id": "VARCHAR(36)",
                "parent_id": "VARCHAR(36)",
                "title": "VARCHAR(200) DEFAULT ''",
                "branch_label": "VARCHAR(20) DEFAULT ''",
                "depth": "INTEGER DEFAULT 0",
                "is_mainline": "BOOLEAN DEFAULT 1",
                "status": "VARCHAR(20) DEFAULT 'active'",
                "merged_from": "TEXT",
            }),
            # T-35：任务完成备注（原型铁律：完成必须带 note，空标记被拒绝）。
            # done_by 记完成者（human / agent:xxx），与 lineage 的 actor 语义对齐。
            (329, "task_completion_note", "tasks", {
                "completed_note": "TEXT DEFAULT ''",
                "done_by": "VARCHAR(100)",
            }),
            # T-44 消费闭环：纸条被「消费」的结算时间与原因。consumed_reason 记触发路径
            # （如 "task:<id> done" / "insight:<id> dismissed"），NULL = 未消费。
            (330, "note_consumption", "notes", {
                "consumed_at": "DATETIME",
                "consumed_reason": "TEXT",
            }),
            # T-48（P4-1）：Spec 归属项目。可空、无默认值、不加外键
            # （与 parent_spec_id/source_job_id 同风格）。加锁项目不得被归属，
            # 409 由 API 入口 + 落库前双层拦截（生成是异步 job，需防 TOCTOU）。
            (331, "app_spec_project_binding", "app_specs", {
                "project_id": "VARCHAR(36)",
            }),
            # T-49：建议「忽略/采纳」时的人的理由 —— 列表回显/幂等补写/审计快照。
            # 谱系节点仍是决策账单一事实源，这三列只读；可空、无默认、无外键。
            (332, "insight_decision_note", "insights", {
                "decision_note": "VARCHAR(1000)",
                "decided_by": "VARCHAR(100)",
                "decided_at": "DATETIME",
            }),
            # T-51：task_steps 表由 create_all 建表 + 索引特判。
            # 迁移记录仅用于版本号落地；create_all 已建全列 → 防御性 no-op。
            (333, "task_steps_table", "task_steps", {}),
            # 3090cc04：任务卡归属软限制 + 写作用域（advisory，非锁）。
            # owner_hint 可空无默认（null = 未指定，行为完全不变）；write_scopes 存 JSON 文本（JsonValue）。
            (334, "task_owner_hint_and_scopes", "tasks", {
                "owner_hint": "VARCHAR(100)",
                "write_scopes": "TEXT",
            }),
            # T-52：纸条归属（agent 在既有轮次里判断后写回）。全可空、无外键
            # （ALTER TABLE ADD COLUMN 加 FK 有方言坑；与 app_specs.project_id(331) 同风格）。
            # 归属不是决策 ⇒ 不写谱系；留痕靠 judged_by/judged_at。
            (335, "note_attribution", "notes", {
                "project_id": "VARCHAR(36)",
                "priority": "INTEGER",
                "judge_confidence": "FLOAT",
                "judged_by": "VARCHAR(100)",
                "judged_at": "DATETIME",
            }),
            # T-53：建议原地迭代 —— 当前版本号 + 最近修订者/时间（只读指针）。
            # 全文历史在 insight_revisions（337 记录），本表只留「当前版」。
            # 老库已有建议行 → revision 由 DEFAULT 1 补齐（不是 NULL）。
            (336, "insight_revision", "insights", {
                "revision": "INTEGER DEFAULT 1",
                "revised_by": "VARCHAR(100)",
                "revised_at": "DATETIME",
            }),
            # T-53：insight_revisions 表由 create_all 建表 + 索引特判（T-51 同例）。
            # 迁移记录仅用于版本号落地；create_all 已建全列 → 防御性 no-op。
            (337, "insight_revisions_table", "insight_revisions", {}),
            # T-54：完成凭据结构化 —— 谁复核（checked_by）/ 用什么方法（check_method）/ 何时（checked_at）。
            # 全可空、无索引：老库只能加列，且「无复核」= 没有记录（NULL），不是「复核没过」。
            # 三列**只允许经 POST /api/tasks/{id}/done 落库**，PATCH 传它们一律 422（防绕过闸门）。
            (338, "task_completion_check", "tasks", {
                "checked_by": "VARCHAR(100)",
                "check_method": "VARCHAR(20)",
                "checked_at": "DATETIME",
            }),
            # 卡 2a942477 / 老板 2026-10-01 裁决 R-20261001-14 ①（零流量能力「下车」）：
            # `merges` 是**死表** —— 全库 **0 行**、**零代码引用**（唯一引用者 models/merge.py
            # 与 engine/merger.py 本批一并删除）。
            # 留着"永远为空"的对象比"没有这个能力"更糟：它给读者**虚假的存在感**。
            # DDL 属授权动作（delete_data），老板已授权；执行前留库快照
            # （X:/Workspace/_audit/tridea-r14-zero-traffic/tridea-pre-drop-merges.db）。
            # 幂等：`IF EXISTS` ⇒ 重复跑（或新库本来就没这张表）都不报错。
            (339, "drop_zero_traffic_merges", "merges", {}),
            # 卡 40175b4c / 规格 docs/req-ledger-module-design.md §2：需求真源台账。
            # ⚠️ 编号 340（规格草案写 339 —— 实测 339 已被零流量下车占用，顺延）。
            # 两张表本体由 create_all 建（新表惯例，见 models/requirement.py 注释）；
            # 本迁移建 create_all 做不了的三样：append-only 触发器、FTS5 虚表、FTS 同步触发器。
            # 表还不存在时不许建触发器（337 同款教训：no such table 会中断整轮迁移）。
            (340, "req_ledger_append_only", "requirement_entries", {}),
            # 批次 2（2026-11-14 用户拍板"上线后默认开 24h"）：文件巡检定时。
            # ⚠️ DDL DEFAULT 必须写死（add_note_kind_status 纪律 1）：ORM default 只护新 INSERT，
            #    存量行靠 DDL DEFAULT。enabled 的 DDL 默认 0 = 升级不自动开扫描；
            #    生产实例的"开 24h"走设置 API 显式落值（授权动作，可审计、可关）。
            (341, "file_scan_schedule", "schedule_config", {
                "file_scan_enabled": "BOOLEAN DEFAULT 0",
                "file_scan_interval_hours": "INTEGER DEFAULT 24",
                "file_scan_last_run_at": "DATETIME",
            }),
            # 卡 08bf3206 / 政策 A（老板 2026-11-14 拍板，req 台账 581）：处置预批准批次。
            # 两张表本体由 create_all 建（新表惯例，见 models/file_scan.py 注释）；
            # 本迁移只做版本号落地（333/337 同例）。⚠️ 生产迁移部署需单独授权。
            (342, "dispose_approval_batches", "dispose_approval_batches", {}),
            # MAW task-1（ready 消费面）：waiting_on —— 本卡当前被什么挡住（human=等人拍板 /
            # condition=等外部条件）。可空、**无 DDL 默认**（NULL = 无等待，存量不回填）；
            # 值域 human|condition 由 schema 层校验（迁移层只管列存在，不查值域）。
            # 新库路径由 create_all 建全列（models/task.py 已加列）⇒ 本迁移仅做版本落地 +
            # 防御性 ensure_columns（333/337 同例）。ready 视图（GET /api/tasks?ready=1）
            # 只收 waiting_on IS NULL 的卡。降级：downgrade_343（删列 + 删行，幂等）。
            (343, "task_waiting_on", "tasks", {"waiting_on": "VARCHAR(20)"}),
            # 敏感隔离阶段 1（总卡 267e64a4；用户裁决 R-20261122-06/07：A/B 槽共用同一实例
            # ⇒ 隔离必须在同一实例内按身份做）。`projects.sensitive` = 项目级敏感标记：
            # 普通身份（无特权令牌）读不到/改不了/不能置 True；特权身份（TRIDEA_SENSITIVE_TOKEN）
            # 可创建、可读取、可修改。身份判定见 app/sensitivity.py（fail-closed）。
            # ⚠️ DDL 必须写死 **NOT NULL DEFAULT 0**（add_note_kind_status 纪律 1：ORM default
            #    只护新 INSERT，存量行靠 DDL DEFAULT）：老库 30+ 个项目升级后全部为普通，
            #    阶段 1 的「未配令牌 + 无敏感行 ⇒ 行为逐字不变」回归契约依赖这一点。
            #    新库路径由 create_all 建列（models/project.py 的 server_default="0" 使两边 DDL 同义）。
            # 降级：downgrade_344（删列 + 删版本行，幂等；仅允许在隔离实例上调用）。
            (344, "project_sensitive_flag", "projects", {
                "sensitive": "BOOLEAN NOT NULL DEFAULT 0",
            }),
        ]

        for version, name, table, definitions in migrations:
            if version in applied:
                continue
            await _ensure_columns(conn, table, definitions)
            if version == 310:
                await conn.execute(text(
                    "UPDATE notes SET embedding_status = 'ready' "
                    "WHERE embedding IS NOT NULL AND embedding_status = 'missing'"
                ))
                await conn.execute(text(
                    "UPDATE notes SET embedding_status = 'inactive' "
                    "WHERE is_active = 0"
                ))
            if version == 322:
                await conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_combos_source_job_id "
                    "ON combos (source_job_id)"
                ))
            if version == 331:
                await conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_app_specs_project_id "
                    "ON app_specs (project_id)"
                ))
            if version == 328:
                # 老数据回填为"全主线"：root 指向自身（单节点自成一棵树），
                # status 按 node_type 语义映射（方案 §2.1 status 枚举）
                await conn.execute(text(
                    "UPDATE lineage_nodes SET root_id = id WHERE root_id IS NULL"
                ))
                await conn.execute(text(
                    "UPDATE lineage_nodes SET status = CASE node_type "
                    "WHEN 'promote' THEN 'suggested' "
                    "WHEN 'adopt' THEN 'adopted' "
                    "WHEN 'reject' THEN 'rejected' "
                    "WHEN 'complete' THEN 'active' "
                    "ELSE 'active' END"
                ))
            if version == 333:
                await conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_task_steps_task_id "
                    "ON task_steps (task_id)"
                ))
            if version == 339:
                # 零流量「下车」：删死表（幂等；新库本就没有它）
                await conn.execute(text("DROP TABLE IF EXISTS merges"))
            if version == 340:
                # req-ledger（卡 40175b4c）：触发器 + FTS5。表本体由 create_all 建，
                # 但触发器/虚表 create_all 做不了 ⇒ 这里补（表不存在时跳过，337 同款）。
                req_tbl = await conn.scalar(text(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='requirement_entries'"
                ))
                if req_tbl:
                    await conn.execute(text(
                        "CREATE VIRTUAL TABLE IF NOT EXISTS requirement_entries_fts "
                        "USING fts5(verbatim, context, "
                        "content='requirement_entries', content_rowid='id')"
                    ))
                    # FTS 同步触发器（external content 表不会自动跟随主表；DELETE 路径
                    # 不需要 —— append-only 触发器拒绝一切删除）
                    await conn.execute(text(
                        "CREATE TRIGGER IF NOT EXISTS req_entries_fts_insert "
                        "AFTER INSERT ON requirement_entries BEGIN "
                        "INSERT INTO requirement_entries_fts(rowid, verbatim, context) "
                        "VALUES (new.id, new.verbatim, new.context); END"
                    ))
                    await conn.execute(text(
                        "CREATE TRIGGER IF NOT EXISTS req_entries_fts_update "
                        "AFTER UPDATE ON requirement_entries BEGIN "
                        "INSERT INTO requirement_entries_fts(requirement_entries_fts, rowid, verbatim, context) "
                        "VALUES ('delete', old.id, old.verbatim, old.context); "
                        "INSERT INTO requirement_entries_fts(rowid, verbatim, context) "
                        "VALUES (new.id, new.verbatim, new.context); END"
                    ))
                    # 逐字铁律 schema 化（规格 §5.1）：改四保护列之一 → ABORT；一切 DELETE → ABORT。
                    # ⚠️ 比较用 `IS NOT` 而非 `<>`（规格草案 DDL 用 `<>`，实测有洞）：
                    #    r_id 可空，NULL→'R-x' 时 `NULL <> 'R-x'` 结果为 NULL（非 true），
                    #    WHEN 不成立 ⇒ **改 r_id 逃过触发器**（本会话冒烟实测抓到）。
                    #    `IS NOT` 是 NULL 感知比较，四列（含可空的 r_id）全覆盖。
                    await conn.execute(text(
                        "CREATE TRIGGER IF NOT EXISTS req_entries_no_update_verbatim "
                        "BEFORE UPDATE ON requirement_entries "
                        "WHEN OLD.verbatim IS NOT NEW.verbatim OR OLD.r_id IS NOT NEW.r_id "
                        "OR OLD.source IS NOT NEW.source OR OLD.project_id IS NOT NEW.project_id "
                        "BEGIN SELECT RAISE(ABORT, 'requirement_entries is append-only: "
                        "verbatim/r_id/source/project_id immutable'); END"
                    ))
                    await conn.execute(text(
                        "CREATE TRIGGER IF NOT EXISTS req_entries_no_delete "
                        "BEFORE DELETE ON requirement_entries BEGIN "
                        "SELECT RAISE(ABORT, 'requirement_entries is append-only: delete forbidden'); END"
                    ))
                    # 防御性全量重建（新表为空 = no-op；降级再升级等路径有行时保证索引一致）
                    await conn.execute(text(
                        "INSERT INTO requirement_entries_fts(requirement_entries_fts) VALUES('rebuild')"
                    ))
            if version == 337:
                # 新表通常由 create_all 建（含该索引）；本块覆盖「老库 / 手工迁移 /
                # 只跑 run_migrations 而未先 create_all」的路径。**表还不存在时不许建索引** ——
                # 否则 `no such table` 会中断整轮迁移，连 335/336 都落不了库（T-53 验收夹具实测到）。
                tbl = await conn.scalar(text(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='insight_revisions'"
                ))
                if tbl:
                    await conn.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_insight_revisions_insight_id "
                        "ON insight_revisions (insight_id)"
                    ))
            await conn.execute(
                text("INSERT INTO schema_migrations(version, name) VALUES (:version, :name)"),
                {"version": version, "name": name},
            )
            logger.info("Migration complete: %s (%s)", name, version)


async def downgrade_340() -> None:
    """req-ledger 迁移 340 的**显式降级**（规格 A1「迁移可升可降」；本仓此前无 downgrade 机制）。

    顺序：先摘 FTS 同步/守卫触发器，再摘 FTS 虚表，再摘两张表，最后摘 schema_migrations
    记录 —— 之后重跑 init_db（upgrade）即可完整重建。全部 IF EXISTS，幂等。
    ⚠️ 仅允许在隔离实例（TRIDEA_DB_PATH=<临时文件>）上调用；真实库的结构性变更是授权动作。
    """
    async with engine.begin() as conn:
        await conn.execute(text("DROP TRIGGER IF EXISTS req_entries_fts_update"))
        await conn.execute(text("DROP TRIGGER IF EXISTS req_entries_fts_insert"))
        await conn.execute(text("DROP TRIGGER IF EXISTS req_entries_no_update_verbatim"))
        await conn.execute(text("DROP TRIGGER IF EXISTS req_entries_no_delete"))
        await conn.execute(text("DROP TABLE IF EXISTS requirement_entries_fts"))
        await conn.execute(text("DROP TABLE IF EXISTS req_status_log"))
        await conn.execute(text("DROP TABLE IF EXISTS requirement_entries"))
        await conn.execute(text("DELETE FROM schema_migrations WHERE version = 340"))
        logger.info("Downgrade complete: req_ledger_append_only reversed (340)")


async def downgrade_343() -> None:
    """MAW task-1：迁移 343（tasks.waiting_on）的**显式降级**（downgrade_340 同款：先删列、再删行）。

    全部幂等：列已不存在（新库本就有 create_all 建的列、或已降级过）⇒ 跳过 DROP；
    343 版本行已不在 ⇒ DELETE 空跑。之后重跑 init_db（upgrade）即完整恢复。
    ⚠️ 仅允许在隔离实例（TRIDEA_DB_PATH=<临时文件>）上调用；真实库的结构性变更是授权动作。
    """
    async with engine.begin() as conn:
        cols = await _column_names(conn, "tasks")
        if "waiting_on" in cols:
            await conn.execute(text("ALTER TABLE tasks DROP COLUMN waiting_on"))
            logger.info("Downgrade: dropped tasks.waiting_on")
        await conn.execute(text("DELETE FROM schema_migrations WHERE version = 343"))
        logger.info("Downgrade complete: task_waiting_on reversed (343)")


async def downgrade_344() -> None:
    """敏感隔离阶段 1：迁移 344（`projects.sensitive`）的**显式降级**（downgrade_343 同款）。

    顺序：先删列、再删 schema_migrations 行；之后重跑 init_db（upgrade）即完整恢复
    （新列回到 NOT NULL DEFAULT 0，存量行全部重新为普通 —— 该列不承载任何非默认值以外的
    业务事实，删列不丢敏感判定以外的数据）。

    全部幂等：列已不存在（新库/已降级过）⇒ 跳过 DROP；版本行已不在 ⇒ DELETE 空跑。
    ⚠️ 仅允许在隔离实例（TRIDEA_DB_PATH=<临时文件>）上调用；真实库的结构性变更是授权动作。
    ⚠️ 若库中**已有 sensitive=1 的行**，删列会让"哪些项目是敏感的"这个事实消失 ——
    降级前必须先导出这些行（`SELECT id, slug FROM projects WHERE sensitive = 1`）留档。
    """
    async with engine.begin() as conn:
        cols = await _column_names(conn, "projects")
        if "sensitive" in cols:
            await conn.execute(text("ALTER TABLE projects DROP COLUMN sensitive"))
            logger.info("Downgrade: dropped projects.sensitive")
        await conn.execute(text("DELETE FROM schema_migrations WHERE version = 344"))
        logger.info("Downgrade complete: project_sensitive_flag reversed (344)")


async def _ensure_file_fts() -> None:
    """建文件巡检的 FTS5 虚表（2026-11-04，卡 d8a8d7c7）。

    为什么单独一步：`create_all` 建不了虚表，而 `run_migrations` 的迁移列表是
    版本号驱动的 —— 往里面塞一条新版本号会污染 `schema_migrations` 的既有断言
    （tests 里有精确版本列表的测试）。所以用幂等的 `CREATE VIRTUAL TABLE IF NOT EXISTS`。

    external content 指向 `file_search_src`（按 location 维护）⇒「文件名(location 级)」
    与「正文(entry 级)」能落在同一行 FTS 记录里。

    ⚠️ 三条实测教训（别改回去）：
    1. contentless 表（content=''）**不支持 rebuild**，直接 OperationalError；
    2. external content 表的 `count(file_fts)` **恒等于源表行数**（索引空时也是）
       ⇒ 行数比对不是新鲜度判据，必须用 token 往返；
    3. trigram 对 **<3 字符**查询零命中 ⇒ API 层回落 LIKE 并标 search_mode。
    """
    try:
        async with engine.begin() as conn:
            # ⚠️ create_all **不改老表**（本仓铁律）：file_search_src 首版没有 rid 列，
            #    只加模型不会长出来 ⇒ 必须显式 ALTER。表不存在时跳过。
            # ── P1 新增列（2026-11-05）────────────────────────────────────
            # create_all **不改老表**（本仓铁律）。下面这些列都是在 1142 行真实数据
            # 产生之后才加的，必须显式 ALTER + 回填，否则模型改了也不生效。
            loc_cols = {r[1] for r in (await conn.execute(text("PRAGMA table_info(file_locations)"))).fetchall()}
            for col, ddl in (
                ("root_id", "VARCHAR(36)"),
                ("origin_kind", "VARCHAR(24) DEFAULT 'unknown'"),
                ("matched_rule_id", "VARCHAR(36)"),
            ):
                if loc_cols and col not in loc_cols:
                    await conn.execute(text(f"ALTER TABLE file_locations ADD COLUMN {col} {ddl}"))
                    logger.info("Migration: added file_locations.%s", col)

            entry_cols = {r[1] for r in (await conn.execute(text("PRAGMA table_info(file_entries)"))).fetchall()}
            if entry_cols and "is_text" not in entry_cols:
                await conn.execute(text("ALTER TABLE file_entries ADD COLUMN is_text BOOLEAN"))
                logger.info("Migration: added file_entries.is_text")

            note_cols = {r[1] for r in (await conn.execute(text("PRAGMA table_info(file_notes)"))).fetchall()}
            for col, ddl in (
                ("caption", "TEXT"),
                ("caption_model", "VARCHAR(100)"),
                ("caption_at", "DATETIME"),
                ("caption_input_sha256", "VARCHAR(64)"),
                ("vision_status", "VARCHAR(16)"),
            ):
                if note_cols and col not in note_cols:
                    await conn.execute(text(f"ALTER TABLE file_notes ADD COLUMN {col} {ddl}"))
                    logger.info("Migration: added file_notes.%s", col)


            # ⚠️ ALTER ADD COLUMN 加不了主键/自增（SQLite 限制），所以不能"加一列 rid"了事 ——
            #    那样 rid 恒为 NULL，SQLAlchemy 插入时报 "has a NULL identity key"（实测）。
            #    file_search_src 是**纯派生表**（每轮扫描从 file_entries 重建，无业务数据），
            #    因此正确做法是整表重建。
            info = (await conn.execute(text("PRAGMA table_info(file_search_src)"))).fetchall()
            if info:
                rid_pk = any(r[1] == "rid" and r[5] == 1 for r in info)
                if not rid_pk:
                    await conn.execute(text("DROP TABLE file_search_src"))
                    logger.warning("file_search_src rebuilt (rid must be INTEGER PRIMARY KEY AUTOINCREMENT)")
                    info = []
            if not info:
                await conn.execute(text(
                    "CREATE TABLE file_search_src ("
                    "rid INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "location_id VARCHAR(36) NOT NULL, "
                    "filename TEXT, content_text TEXT)"
                ))
                await conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_file_search_src_location_id ON file_search_src(location_id)"
                ))
            # 先看现有定义是否用对了 content_rowid（必须是整数列 rid）。
            # 早期版本写的是 location_id（UUID 字符串）⇒ 静默错，必须重建。
            row = (await conn.execute(text(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='file_fts'"
            ))).fetchone()
            if row and "content_rowid='rid'" not in (row[0] or ""):
                await conn.execute(text("DROP TABLE IF EXISTS file_fts"))
                logger.warning("file_fts recreated: content_rowid must be integer 'rid'")
            await conn.execute(text(
                "CREATE VIRTUAL TABLE IF NOT EXISTS file_fts USING fts5("
                "filename, content_text, "
                "content='file_search_src', content_rowid='rid', "
                "tokenize='trigram')"
            ))
    except Exception as exc:  # noqa: BLE001
        logger.warning("file_fts unavailable (falling back to LIKE): %s", exc)


async def _backfill_file_root_id() -> None:
    """把 file_locations.root_id 回填到唯一/最长的 scan_root。

    ## 为什么单独一步

    root_id 是 2026-11-05 新加的列（原表 22 列没有它）。多角色 3/3 判定 P1 必修：
    scope 规则、执行器路径上界、missing reaper 三处都靠它，
    只靠 host_path 前缀猜，多根目录时必错且**静默**。

    现在只有 1 个 root ⇒ 回填是常量；将来多根时用最长前缀匹配。
    判据：回填后 `SELECT count(*) FROM file_locations WHERE root_id IS NULL` == 0。
    """
    try:
        async with engine.begin() as conn:
            roots = (await conn.execute(text("SELECT id, host_root FROM file_scan_roots"))).fetchall()
            if not roots:
                return
            # 最长前缀优先
            roots = sorted(roots, key=lambda r: len(r[1] or ""), reverse=True)
            resid = (await conn.execute(text("SELECT count(*) FROM file_locations WHERE root_id IS NULL"))).fetchone()[0]
            if not resid:
                return
            for rid, host_root in roots:
                like = (host_root or "").replace("\\", "/") + "/%"
                await conn.execute(
                    text("UPDATE file_locations SET root_id = :rid WHERE root_id IS NULL AND replace(host_path,'\\','/') LIKE :like"),
                    {"rid": rid, "like": like},
                )
            left = (await conn.execute(text("SELECT count(*) FROM file_locations WHERE root_id IS NULL"))).fetchone()[0]
            logger.info("Backfill file_locations.root_id: %d rows left NULL", left)
    except Exception as exc:  # noqa: BLE001
        logger.warning("root_id backfill failed: %s", exc)


async def init_db():
    try:
        # create_all 只认「已 import 的模型」：先确保 app.models 已加载，否则单独调用
        # init_db（运维/验收脚本不经 app.main）时新表会被静默漏建（T-53 夹具实测到）。
        import app.models  # noqa: F401

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await run_migrations()
        await _ensure_file_fts()
        await _backfill_file_root_id()
        logger.info("Database ready: %s", DB_PATH)
    except Exception as e:
        logger.error(f"Database init failed: {e}")
        raise
