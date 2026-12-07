import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from _subproc_harness import MARKER_CLI, assert_cli_ok  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def run_init(db_path: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["TRIDEA_DB_PATH"] = str(db_path)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    return subprocess.run(
        [
            PYTHON,
            "-c",
            "import asyncio\nimport app.models\n"
            "from app.database import engine, init_db\n"
            "async def main():\n"
            "    await init_db()\n"
            "    await engine.dispose()\n"
            "asyncio.run(main())\n"
            "print('__CLI_DONE__')",
        ],
        cwd=BACKEND_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def table_columns(db_path: Path, table: str) -> set[str]:
    # pragma_table_info(?) 表值函数：真正的参数化查询（SQLite >= 3.16）
    with closing(sqlite3.connect(db_path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))}


def table_indexes(db_path: Path, table: str) -> set[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM pragma_index_list(?)", (table,))}


def test_fresh_database_init_is_idempotent():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "fresh.db"
        first = run_init(db_path)
        second = run_init(db_path)

        assert_cli_ok(first, contains=("__CLI_DONE__",), ctx="init#1")
        assert_cli_ok(second, contains=("__CLI_DONE__",), ctx="init#2 幂等")
        with closing(sqlite3.connect(db_path)) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        assert {"notes", "combos", "app_specs", "schedule_config", "jobs", "schema_migrations", "task_steps"} <= tables
        assert {
            "embedding_status",
            "embedding_content_hash",
            "embedding_error",
        } <= table_columns(db_path, "notes")
        # T-52：纸条归属 5 列（全可空、无索引 —— 老库只能加列）
        assert {
            "project_id", "priority", "judge_confidence", "judged_by", "judged_at",
        } <= table_columns(db_path, "notes")
        assert "stale_reason" in table_columns(db_path, "combos")
        assert "source_job_id" in table_columns(db_path, "combos")
        assert "ix_combos_source_job_id" in table_indexes(db_path, "combos")
        assert "source_job_id" in table_columns(db_path, "app_specs")
        assert "truncated" in table_columns(db_path, "app_specs")
        assert {
            "embed_base_url", "embed_api_key", "embed_model", "combo_threshold",
            "merge_threshold", "max_combos", "auto_combo_top_k",
            "auto_combo_value_threshold", "auto_combo_max_per_note",
        } <= table_columns(db_path, "schedule_config")
        assert {"job_type", "dedup_key", "status", "payload", "lease_expires_at"} <= table_columns(db_path, "jobs")
        # T-49：insights 决策快照三列（谱系为单一事实源，此三列只读）
        assert {"decision_note", "decided_by", "decided_at"} <= table_columns(db_path, "insights")
        # T-53：insights 版本指针三列（历史全文在 insight_revisions，迁移 336 补列）
        assert {"revision", "revised_by", "revised_at"} <= table_columns(db_path, "insights")
        # T-53：insight_revisions 表由 create_all 建（迁移 337 只记录版本号 + 防御性建索引）
        assert "insight_revisions" in tables
        assert {
            "id", "insight_id", "revision", "title", "rationale", "risk",
            "evidence", "confidence", "model", "writer", "note", "created_at",
        } <= table_columns(db_path, "insight_revisions")
        assert "ix_insight_revisions_insight_id" in table_indexes(db_path, "insight_revisions")
        # T-51：task_steps 表 + 索引
        assert "task_steps" in tables
        assert {"id", "task_id", "seq", "title", "status", "assignee", "started_at", "completed_at", "created_at"} <= table_columns(db_path, "task_steps")
        assert "ix_task_steps_task_id" in table_indexes(db_path, "task_steps")
        # 3090cc04：tasks 归属 + 写作用域两列
        assert {"owner_hint", "write_scopes"} <= table_columns(db_path, "tasks")
        # T-54：tasks 完成凭据三列（全可空、无索引 —— 老库只能加列）
        assert {"checked_by", "check_method", "checked_at"} <= table_columns(db_path, "tasks")
        # 卡 40175b4c：req-ledger 两张表（create_all 建）+ 触发器 + FTS5 虚表（迁移 340 建）
        assert "requirement_entries" in tables
        assert "req_status_log" in tables
        assert "requirement_entries_fts" in tables
        assert {
            "id", "project_id", "r_id", "verbatim", "context", "source", "supersedes_id",
            "status", "status_note", "occurred_at", "created_at", "updated_at",
        } <= table_columns(db_path, "requirement_entries")
        assert {"id", "entry_id", "old_status", "new_status", "actor", "note", "created_at"} \
            <= table_columns(db_path, "req_status_log")
        with closing(sqlite3.connect(db_path)) as conn:
            trig = {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
            }
        assert {
            "req_entries_no_update_verbatim", "req_entries_no_delete",
            "req_entries_fts_insert", "req_entries_fts_update",
        } <= trig

        with closing(sqlite3.connect(db_path)) as conn:
            versions = [row[0] for row in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )]
        assert versions == [250, 260, 300, 301, 310, 311, 320, 321, 322, 323, 324, 325, 326, 327, 328, 329, 330, 331, 332, 333, 334, 335, 336, 337, 338, 339, 340, 341, 342, 343, 344]  # 339 = R-20261001-14 ① 零流量下车；340 = req-ledger append-only（卡 40175b4c）；341 = 文件巡检定时（批次 2，2026-11-14）；342 = 处置预批准批次（政策 A，卡 08bf3206）；343 = ready 消费面 waiting_on（MAW task-1）；344 = projects.sensitive 敏感隔离阶段 1（总卡 267e64a4，R-20261122-06/07）


def test_legacy_database_is_upgraded_and_backfilled():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "legacy.db"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript(
                """
                CREATE TABLE notes (
                    id VARCHAR(36) PRIMARY KEY,
                    content TEXT NOT NULL,
                    embedding TEXT,
                    tags TEXT,
                    is_active BOOLEAN DEFAULT 1,
                    created_at DATETIME
                );
                CREATE TABLE combos (
                    id VARCHAR(36) PRIMARY KEY,
                    content TEXT NOT NULL,
                    parent_ids TEXT,
                    is_active BOOLEAN DEFAULT 1,
                    created_at DATETIME
                );
                CREATE TABLE app_specs (
                    id VARCHAR(36) PRIMARY KEY,
                    name VARCHAR(200) NOT NULL,
                    summary TEXT NOT NULL,
                    spec_markdown TEXT NOT NULL,
                    combo_ids TEXT,
                    search_sources TEXT,
                    tech_stack TEXT,
                    key_features TEXT,
                    feasibility_score FLOAT DEFAULT 0,
                    status VARCHAR(20) DEFAULT 'draft',
                    created_at DATETIME
                );
                INSERT INTO notes(id, content, embedding, tags, is_active)
                VALUES ('ready-note', 'ready', '[0.1, 0.2]', '[]', 1);
                INSERT INTO notes(id, content, embedding, tags, is_active)
                VALUES ('deleted-note', 'deleted', '[0.3, 0.4]', '[]', 0);
                """
            )

        result = run_init(db_path)
        assert result.returncode == 0, result.stderr

        with closing(sqlite3.connect(db_path)) as conn:
            statuses = dict(conn.execute(
                "SELECT id, embedding_status FROM notes ORDER BY id"
            ).fetchall())
            versions = [row[0] for row in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )]

        assert statuses == {
            "deleted-note": "inactive",
            "ready-note": "ready",
        }
        assert "source_job_id" in table_columns(db_path, "combos")
        assert "ix_combos_source_job_id" in table_indexes(db_path, "combos")
        assert "truncated" in table_columns(db_path, "app_specs")
        assert "project_id" in table_columns(db_path, "app_specs")
        assert "ix_app_specs_project_id" in table_indexes(db_path, "app_specs")
        assert "embed_api_key" in table_columns(db_path, "schedule_config")
        # T-52：老 notes 表由迁移 335 补列
        assert {
            "project_id", "priority", "judge_confidence", "judged_by", "judged_at",
        } <= table_columns(db_path, "notes")
        # T-51：task_steps 索引
        assert "ix_task_steps_task_id" in table_indexes(db_path, "task_steps")
        assert {"owner_hint", "write_scopes"} <= table_columns(db_path, "tasks")
        # T-54：老 tasks 表由迁移 338 补完成凭据三列
        assert {"checked_by", "check_method", "checked_at"} <= table_columns(db_path, "tasks")
        # T-53：老库由迁移 336 补 insights 版本指针列；insight_revisions 新表由 create_all 建
        assert {"revision", "revised_by", "revised_at"} <= table_columns(db_path, "insights")
        # 卡 40175b4c：老库升级路径同样要有 req-ledger 表 + 触发器 + FTS
        with closing(sqlite3.connect(db_path)) as conn:
            legacy_all_tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            legacy_trig = {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
            }
        assert "insight_revisions" in legacy_all_tables
        assert {"requirement_entries", "req_status_log", "requirement_entries_fts"} <= legacy_all_tables
        assert {"req_entries_no_update_verbatim", "req_entries_no_delete"} <= legacy_trig
        with closing(sqlite3.connect(db_path)) as conn:
            versions = [row[0] for row in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )]
        assert versions == [250, 260, 300, 301, 310, 311, 320, 321, 322, 323, 324, 325, 326, 327, 328, 329, 330, 331, 332, 333, 334, 335, 336, 337, 338, 339, 340, 341, 342, 343, 344]  # 339 = 零流量下车；340 = req-ledger append-only（卡 40175b4c）；341 = 文件巡检定时（批次 2，2026-11-14）；342 = 处置预批准批次（政策 A，卡 08bf3206）；343 = ready 消费面 waiting_on（MAW task-1）；344 = projects.sensitive 敏感隔离阶段 1（总卡 267e64a4，R-20261122-06/07）
