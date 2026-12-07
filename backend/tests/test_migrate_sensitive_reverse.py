"""``scripts/migrate_sensitive_to_vault.py --reverse`` 的隔离测试（只碰 tmp_path 临时库）。

卡片 `task-21`（阶段 4 反向迁移：vault → 主库 + `projects.sensitive=1`）验收口径：

1. 默认 dry-run 只读：逐表报「vault 行数 / 待插入 / 主库已有（同主键且内容相同）/ 内容冲突」，
   报 vault 非敏感项目（应为 0）与两库 schema 版本；两库字节不变、不建备份目录；
2. apply 前自动备份主库 + vault（在线备份 API + `integrity_check` + `page_count` 校验）；
3. 单事务插入主库（父先子后、触发器摘除/原样恢复、FTS 重建、置 `projects.sensitive=1`）；
4. 逐表校验主库 `before + inserted = after`；插入行敏感归属正确；`sensitive=1` 计数 = 3；
5. 幂等：主库已有同主键 ⇒ 跳过并计数（内容相同的再跑一次 = 零写入）；
6. `--purge-vault`（默认关）：校验通过后删 vault 中已迁回行；不给则报告「vault 暂留作回滚」；
7. 不碰 `file_entries` / `file_locations`、不改 schema、不删本地文件。

⚠️ 真库路径（`X:\\Workspace\\tridea-data` / `X:\\Workspace\\tridea-vault-data`）**绝不出现**在本文件里；
所有库都在 ``tmp_path`` 下现造，跑完即删。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = BACKEND_ROOT / "scripts" / "migrate_sensitive_to_vault.py"

SENSITIVE = [
    ("p-sens-1", "alpha2api", "alpha2api"),
    ("p-sens-2", "beta-2API-tool", "beta-2api-tool"),
    ("p-sens-3", "gamma2api", "gamma2api"),
]
NORMAL = ("p-norm-1", "normal-one", "normal-one")
NOW = "2026-11-22 00:00:00"

_INIT_SNIPPET = """\
import asyncio
import app.models  # noqa: F401
from app.database import engine, init_db

async def main():
    await init_db()
    await engine.dispose()

asyncio.run(main())
print("__SCHEMA_READY__")
"""


# ──────────────────────────────────────────────────────────────────────────────
# 装置：真实应用 init_db 造 schema 模板 → 复制成「主库」「vault 库」两份
# ──────────────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def schema_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    template = tmp_path_factory.mktemp("reverse-schema") / "template.db"
    env = os.environ.copy()
    env["TRIDEA_DB_PATH"] = str(template)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env["TRIDEA_FILE_SCAN_DISABLED"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", _INIT_SNIPPET],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert proc.returncode == 0, f"init_db failed:\n{proc.stdout}\n{proc.stderr}"
    assert "__SCHEMA_READY__" in proc.stdout
    assert template.is_file() and template.stat().st_size > 0
    return template


def _insert(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> sqlite3.Cursor:
    return conn.execute(sql, params)


def _populate_main(main: Path) -> None:
    """主库 = 1 个普通项目子树 + 未绑定行 + 本机文件索引 + 正向迁移留在主库的父行。

    这是「正向迁移已执行完」的真实形态：普通项目行都在，`requirement_derivation_runs.run-1`
    这种无项目归属的父行正向迁移只复制进 vault、不删主库 ⇒ 反向时应「同主键跳过」。
    """
    conn = sqlite3.connect(main, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN")
    try:
        pid, name, slug = NORMAL
        _insert(
            conn,
            "INSERT INTO projects (id,name,slug,status,completion,tech_stack,tags,is_locked,"
            "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (pid, name, slug, "active", 0.0, "[]", "[]", 0, NOW, NOW),
        )
        for tid in ("task-norm-1", "task-norm-2"):
            _insert(
                conn,
                "INSERT INTO tasks (id,title,detail,project_id,status,priority,depends_on,"
                "source,evidence,risk,risk_level,completed_note,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, f"task {tid}", "detail", pid, "open", 0, "[]", "manual", "", "", "low", "", NOW, NOW),
            )
        _insert(
            conn,
            "INSERT INTO tasks (id,title,detail,project_id,status,priority,depends_on,source,"
            "evidence,risk,risk_level,completed_note,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("task-unbound", "unbound task", "detail", None, "open", 0, "[]", "manual", "", "", "low", "", NOW, NOW),
        )
        _insert(
            conn,
            "INSERT INTO task_steps (id,task_id,seq,title,status,created_at) VALUES (?,?,?,?,?,?)",
            ("step-norm", "task-norm-1", 1, "step", "pending", NOW),
        )
        for nid, content in (("note-norm", "normal note"), ("note-unbound", "unbound note")):
            _insert(
                conn,
                "INSERT INTO notes (id,content,author,tags,is_active,kind,created_at,updated_at,"
                "project_id,embedding_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (nid, content, "agent", "[]", 1, "note", NOW, NOW, pid if nid == "note-norm" else None, "missing"),
            )
        _insert(
            conn,
            "INSERT INTO requirement_entries (project_id,r_id,verbatim,source,status,created_at) "
            "VALUES (?,?,?,?,?,?)",
            (pid, "R-NORM-1", "verbatim for normal-one", "user", "active", NOW),
        )
        for tid in ("task-norm-1", "task-norm-2"):
            _insert(
                conn,
                "INSERT INTO activity_log (id,task_id,actor,action,note,created_at) VALUES (?,?,?,?,?,?)",
                (f"act-{tid}", tid, "agent", "create", "", NOW),
            )
        _insert(
            conn,
            "INSERT INTO activity_log (id,task_id,actor,action,note,created_at) VALUES (?,?,?,?,?,?)",
            ("act-unbound", None, "agent", "acquire", "", NOW),
        )
        # 正向迁移不删的无项目归属父行（反向时应同主键跳过）
        _insert(
            conn,
            "INSERT INTO requirement_derivation_runs (run_id,mode,model,source_rows,source_digest,"
            "sends,usage_json,status) VALUES (?,?,?,?,?,?,?,?)",
            ("run-1", "sync", "m", 1, "d", 0, "{}", "ok"),
        )
        # 本机文件索引（不迁表）：反向迁移后必须原样还在
        _insert(
            conn,
            "INSERT INTO file_entries (id,sha256,size,ext,category,content_text,is_text,"
            "content_bytes,truncated,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("fx-entry-1", "0" * 64, 12, ".txt", "doc", "local file", 1, 12, 0, NOW),
        )
        _insert(
            conn,
            "INSERT INTO file_locations (id,file_entry_id,host_path,origin_kind,rel_path,size,"
            "mtime,ctime,st_dev,st_ino,status,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("fx-loc-1", "fx-entry-1", r"X:\Workspace\fake\local.txt", "unknown", "local.txt",
             12, 0.0, 0.0, "1", "1", "present", NOW, NOW),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _insert_sensitive_records(
    conn: sqlite3.Connection,
    include_run: bool = True,
    include_runtime_activity: bool = True,
) -> None:
    """在给定库里造 3 个敏感项目子树（vault 夹具 / 往返夹具共用）。

    ``include_run``：是否插入无项目归属父行 ``requirement_derivation_runs.run-1``
    （主库往返夹具里它已由 ``_populate_main`` 插入）。
    """
    for pid, name, slug in SENSITIVE:
        _insert(
            conn,
            "INSERT INTO projects (id,name,slug,status,completion,tech_stack,tags,is_locked,"
            "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (pid, name, slug, "active", 0.0, "[]", "[]", 0, NOW, NOW),
        )

    task_owner = {
        "task-s1-a": "p-sens-1",
        "task-s1-b": "p-sens-1",
        "task-s2-a": "p-sens-2",
        "task-s3-a": "p-sens-3",
    }
    for tid, pid in task_owner.items():
        _insert(
            conn,
            "INSERT INTO tasks (id,title,detail,project_id,status,priority,depends_on,"
            "source,evidence,risk,risk_level,completed_note,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, f"task {tid}", "detail", pid, "open", 0, "[]", "manual", "", "", "low", "", NOW, NOW),
        )
    for tid in ("task-s1-a", "task-s1-b"):
        _insert(
            conn,
            "INSERT INTO task_steps (id,task_id,seq,title,status,created_at) VALUES (?,?,?,?,?,?)",
            (f"step-{tid}", tid, 1, "step", "pending", NOW),
        )
    for nid, pid, name in (
        ("note-s1", "p-sens-1", "alpha2api"),
        ("note-s2", "p-sens-2", "beta-2API-tool"),
        ("note-s3", "p-sens-3", "gamma2api"),
    ):
        _insert(
            conn,
            "INSERT INTO notes (id,content,author,tags,is_active,kind,created_at,updated_at,"
            "project_id,embedding_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (nid, f"secret note for {name}", "agent", "[]", 1, "note", NOW, NOW, pid, "missing"),
        )
    for entry_id, pid, name in (
        (11, "p-sens-1", "alpha2api"),
        (12, "p-sens-2", "beta-2API-tool"),
        (13, "p-sens-3", "gamma2api"),
    ):
        _insert(
            conn,
            "INSERT INTO requirement_entries (id,project_id,r_id,verbatim,source,status,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (entry_id, pid, f"R-SENS-{entry_id}", f"verbatim for {name}", "user", "active", NOW),
        )
    for tid in task_owner:
        _insert(
            conn,
            "INSERT INTO activity_log (id,task_id,actor,action,note,created_at) VALUES (?,?,?,?,?,?)",
            (f"act-{tid}", tid, "agent", "create", "", NOW),
        )
    if include_runtime_activity:
        # vault 实例自己产生的未绑定活动（反向迁移**不该**把它带回主库）
        _insert(
            conn,
            "INSERT INTO activity_log (id,task_id,actor,action,note,created_at) VALUES (?,?,?,?,?,?)",
            ("act-vault-runtime", None, "agent", "acquire", "", NOW),
        )
    for iid, pid, name in (
        ("insight-s1", "p-sens-1", "alpha2api"),
        ("insight-s2", "p-sens-2", "beta-2API-tool"),
    ):
        _insert(
            conn,
            "INSERT INTO insights (id,kind,target_project_id,related_project_ids,title,rationale,"
            "evidence,risk,risk_level,effort,state,writer,model,computed_at,created_at,revision) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (iid, "idea", pid, "[]", f"insight {name}", "", "[]", "", "low", "", "open",
             "agent", "m", NOW, NOW, 1),
        )
        _insert(
            conn,
            "INSERT INTO insight_revisions (id,insight_id,revision,title,rationale,risk,evidence,"
            "model,writer,note,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (f"rev-{iid}", iid, 1, f"insight {name}", "", "", "[]", "m", "agent", "", NOW),
        )
    if include_run:
        _insert(
            conn,
            "INSERT INTO requirement_derivation_runs (run_id,mode,model,source_rows,source_digest,"
            "sends,usage_json,status) VALUES (?,?,?,?,?,?,?,?)",
            ("run-1", "sync", "m", 1, "d", 0, "{}", "ok"),
        )
    _insert(
        conn,
        "INSERT INTO requirement_derivations (run_id,project_id,group_key,claim,state,relation,"
        "flags,quote,quote_literal,confidence,n_members) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("run-1", "p-sens-1", "g", "claim", "active", "new", "[]", "q", 1, 0.5, 1),
    )


def _populate_vault(vault: Path) -> None:
    """vault = 3 个敏感项目（各带任务/纸条/需求/建议/活动）+ 1 条 vault 实例自己的未绑定活动。

    需求条目用显式 id（11/12/13）—— 正向迁移是**按显式 id 复制**的，主库删行后
    剩余普通行 id 是 1，因此反向不会撞 id（真实场景同构）。
    """
    conn = sqlite3.connect(vault, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN")
    try:
        _insert_sensitive_records(conn)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _populate_sensitive_into_main(main: Path) -> None:
    """往返夹具：主库里也有敏感项目子树（模拟正向迁移**之前**的真实主库）。"""
    conn = sqlite3.connect(main, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN")
    try:
        _insert_sensitive_records(conn, include_run=False, include_runtime_activity=False)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


class Dbs:
    def __init__(self, main: Path, vault: Path, backup_root: Path) -> None:
        self.main = main
        self.vault = vault
        self.backup_root = backup_root

    def run(self, *extra: str) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k != "TRIDEA_DB_PATH"}
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--main-db", str(self.main),
                "--vault-db", str(self.vault),
                "--backup-root", str(self.backup_root),
                *extra,
            ],
            cwd=str(BACKEND_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=300,
            env=env,
        )

    def run_json(self, *extra: str) -> tuple[int, dict, subprocess.CompletedProcess[str]]:
        proc = self.run("--json", *extra)
        assert proc.stdout.strip(), f"没有 JSON 输出；stderr={proc.stderr[-3000:]}"
        report = json.loads(proc.stdout)
        return proc.returncode, report, proc


@pytest.fixture()
def dbs(tmp_path: Path, schema_template: Path) -> Dbs:
    main = tmp_path / "main.db"
    vault = tmp_path / "vault.db"
    shutil.copyfile(schema_template, main)
    shutil.copyfile(schema_template, vault)
    _populate_main(main)
    _populate_vault(vault)
    return Dbs(main, vault, tmp_path / "backup")


@pytest.fixture()
def roundtrip_dbs(tmp_path: Path, schema_template: Path) -> Dbs:
    """往返夹具：主库含「普通 + 敏感」全部数据（正向迁移**之前**的形态），vault 为空 schema 库。"""
    main = tmp_path / "rt-main.db"
    vault = tmp_path / "rt-vault.db"
    shutil.copyfile(schema_template, main)
    shutil.copyfile(schema_template, vault)
    _populate_main(main)
    _populate_sensitive_into_main(main)
    return Dbs(main, vault, tmp_path / "rt-backup")


# ──────────────────────────────────────────────────────────────────────────────
# 小工具
# ──────────────────────────────────────────────────────────────────────────────


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _conn(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path)


def count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0])


def table_map(conn: sqlite3.Connection) -> dict[str, int]:
    tables = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        if not row[0].startswith(("sqlite_", "file_fts"))
    ]
    return {table: count(conn, table) for table in tables}


def content_map(conn: sqlite3.Connection) -> dict[str, list[tuple]]:
    """逐表全行内容（用于「某库一行没变」的机械断言）。"""
    out: dict[str, list[tuple]] = {}
    for table in table_map(conn):
        rows = [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}"')]
        out[table] = sorted(rows, key=repr)
    return out


def triggers(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        str(name): str(sql)
        for name, sql in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name"
        )
    }


def table_report(report: dict, table: str) -> dict:
    for item in report["tables"]:
        if item["table"] == table:
            return item
    raise AssertionError(f"报告里没有表 {table}")


def backup_dirs(backup_root: Path) -> list[Path]:
    if not backup_root.exists():
        return []
    return sorted(p for p in backup_root.iterdir() if p.is_dir())


def _copy_row(src: sqlite3.Connection, dst: sqlite3.Connection, table: str, rowid: int) -> None:
    """把 src 表某行原样复制进 dst（模拟「上次迁移中断」的半成品状态）。"""
    columns = [row[1] for row in src.execute(f'PRAGMA table_info("{table}")')]
    values = src.execute(
        f'SELECT {",".join(chr(34) + c + chr(34) for c in columns)} FROM "{table}" WHERE rowid = ?',
        (rowid,),
    ).fetchone()
    dst.execute(
        f'INSERT INTO "{table}" ({",".join(chr(34) + c + chr(34) for c in columns)}) '
        f'VALUES ({",".join("?" * len(columns))})',
        values,
    )
    dst.commit()


# ──────────────────────────────────────────────────────────────────────────────
# 1) dry-run 只读 + 报告计数
# ──────────────────────────────────────────────────────────────────────────────


def test_reverse_dry_run_is_read_only_and_reports_counts(dbs: Dbs) -> None:
    main_hash, vault_hash = sha256(dbs.main), sha256(dbs.vault)

    code, report, proc = dbs.run_json("--reverse")

    assert code == 0, proc.stderr
    assert report["status"] == "dry_run_ok"
    assert report["direction"] == "reverse"
    assert report["mode"] == "dry-run"
    assert {p["name"] for p in report["vault_sensitive_projects"]} == {
        "alpha2api", "beta-2API-tool", "gamma2api",
    }
    assert report["vault_sensitive_project_count"] == 3
    assert report["vault_non_sensitive_project_count"] == 0
    assert report["schema"] == {"main_migration": 344, "vault_migration": 344}

    assert table_report(report, "projects")["planned_rows"] == 3
    assert table_report(report, "tasks")["planned_rows"] == 4
    assert table_report(report, "notes")["planned_rows"] == 3
    assert table_report(report, "requirement_entries")["planned_rows"] == 3
    assert table_report(report, "activity_log")["planned_rows"] == 4
    assert table_report(report, "task_steps")["planned_rows"] == 2
    assert table_report(report, "insights")["planned_rows"] == 2
    assert table_report(report, "insight_revisions")["planned_rows"] == 2
    assert table_report(report, "requirement_derivations")["planned_rows"] == 1
    # 正向迁移留在主库的无项目归属父行 ⇒ 同主键且内容相同 ⇒ 只跳过不插
    runs = table_report(report, "requirement_derivation_runs")
    assert (runs["planned_rows"], runs["conflict_identical_rows"], runs["insert_rows"]) == (1, 1, 0)

    totals = report["totals"]
    assert totals["planned_rows"] == 25
    assert totals["conflict_identical_rows"] == 1
    assert totals["conflict_divergent_rows"] == 0
    assert totals["insert_rows"] == 24
    assert report["blockers"] == []
    # vault 实例自己的未绑定活动行不进入迁移集合
    assert table_report(report, "activity_log")["vault_rows"] == 5

    # 绝对只读：两库字节不变、不建备份目录、不留 journal
    assert sha256(dbs.main) == main_hash
    assert sha256(dbs.vault) == vault_hash
    assert backup_dirs(dbs.backup_root) == []
    assert not (dbs.main.parent / "main.db-journal").exists()
    assert not (dbs.vault.parent / "vault.db-journal").exists()

    # 人读摘要（默认非 --json）
    human = dbs.run("--reverse")
    assert human.returncode == 0, human.stderr
    assert "反向迁移" in human.stdout
    assert "未写入任何数据库" in human.stdout
    assert "待插入 24" in human.stdout
    assert sha256(dbs.main) == main_hash
    assert sha256(dbs.vault) == vault_hash


# ──────────────────────────────────────────────────────────────────────────────
# 2) apply：主库插入 + sensitive=1、vault 暂留、备份可用、触发器不变、FTS 可搜
# ──────────────────────────────────────────────────────────────────────────────


def test_reverse_apply_inserts_rows_and_marks_sensitive(dbs: Dbs) -> None:
    before_main = table_map(_conn(dbs.main))
    before_main_content = content_map(_conn(dbs.main))
    before_vault = table_map(_conn(dbs.vault))
    before_vault_content = content_map(_conn(dbs.vault))
    before_triggers = triggers(_conn(dbs.main))
    before_main_pages = _page_count(dbs.main)
    vault_hash_before = sha256(dbs.vault)

    code, report, proc = dbs.run_json("--reverse", "--apply")

    assert code == 0, f"stdout={proc.stdout[-2000:]}\nstderr={proc.stderr[-4000:]}"
    assert report["status"] == "applied", report.get("error")
    assert report["error"] is None
    assert report["blockers"] == []

    # ── 主库行数：before + inserted = after；普通项目行一行不少 ──────────
    main = _conn(dbs.main)
    vault = _conn(dbs.vault)
    try:
        after_main = table_map(main)
        assert report["insert"]["inserted_rows"] == 24
        assert report["insert"]["skipped_identical_rows"] == 1
        for table, info in report["insert"]["tables"].items():
            assert after_main[table] == before_main.get(table, 0) + info["inserted_rows"], table
        assert after_main["projects"] == 4
        assert after_main["tasks"] == 7
        assert after_main["notes"] == 5
        assert after_main["requirement_entries"] == 4
        assert after_main["activity_log"] == 7
        assert after_main["task_steps"] == 3
        assert after_main["insights"] == 2
        assert after_main["insight_revisions"] == 2
        assert after_main["requirement_derivations"] == 1
        assert after_main["requirement_derivation_runs"] == 1
        # 未绑定行/普通项目行原样
        for table in ("tasks", "notes", "activity_log"):
            for row in before_main_content.get(table, []):
                if row[0] in ("task-norm-1", "task-norm-2", "task-unbound",
                              "note-norm", "note-unbound", "act-unbound",
                              "act-task-norm-1", "act-task-norm-2"):
                    assert row in content_map(main)[table]
        # vault 实例的未绑定活动**没有**被带回主库
        assert main.execute(
            "SELECT 1 FROM activity_log WHERE id='act-vault-runtime'"
        ).fetchall() == []

        # ── 敏感标记：3 个项目 sensitive=1，且恰好这 3 个 ────────────────
        rows = main.execute("SELECT id, sensitive FROM projects ORDER BY id").fetchall()
        marked = {pid for pid, sensitive in rows if int(sensitive or 0) == 1}
        assert marked == {"p-sens-1", "p-sens-2", "p-sens-3"}
        assert report["insert"]["sensitive_projects_marked"] == 3
        assert report["insert"]["sensitive_rows_marked"] == 3
        assert report["insert"]["sensitive_ids_marked_verified"] == 3
        assert report["checks"]["main_sensitive_flag_count"] == 3
        assert report["checks"]["sensitive_flag_count_matches"] is True

        # ── 逐表校验（before + inserted = after）全 PASS ─────────────────
        assert report["checks"]["count_formulas_ok"] is True
        assert all(info["ok"] for info in report["checks"]["table_formulas"].values())
        assert report["checks"]["vault_rows_all_present_in_main"] is True
        assert report["checks"]["divergent_conflicts_after_apply"] == 0
        # 插入行敏感归属：所有 vault 的敏感绑定行都已在主库
        assert report["checks"]["main_integrity_check"] == ["ok"]
        assert report["checks"]["main_new_fk_violations"] == 0
        assert report["checks"]["main_schema_unchanged"] is True
        assert report["checks"]["main_triggers_unchanged"] is True
        assert main.execute("PRAGMA foreign_key_check").fetchall() == []

        # ── 不迁表：本机文件索引原样 ─────────────────────────────────────
        assert count(main, "file_entries") == 1
        assert count(main, "file_locations") == 1
        assert report["checks"]["excluded_table_counts"]["file_entries"] == 1
        assert report["checks"]["excluded_table_counts"]["file_locations"] == 1
        assert report["checks"]["excluded_tables_unchanged"] is True
        assert count(vault, "file_entries") == 0

        # ── vault 暂留（未 purge）：行数/内容一行未动 ────────────────────
        assert table_map(vault) == before_vault
        assert content_map(vault) == before_vault_content
        assert sha256(dbs.vault) == vault_hash_before
        assert report["purge"]["performed"] is False
        assert "回滚" in report["purge"]["reason"]
        assert report["checks"]["vault_counts_unchanged_vs_before"] is True

        # ── 触发器：事务内摘除后必须逐字恢复 ─────────────────────────────
        assert triggers(main) == before_triggers
        assert report["insert"]["trigger_ddl"], "报告应记录被摘除/恢复的触发器 DDL"

        # ── FTS：迁回内容可检索；索引与内容表一致 ────────────────────────
        assert main.execute(
            "SELECT rowid FROM requirement_entries_fts WHERE requirement_entries_fts MATCH ?",
            ('"alpha2api"',),
        ).fetchall()
        assert main.execute(
            "SELECT rowid FROM requirement_entries_fts WHERE requirement_entries_fts MATCH ?",
            ('"gamma2api"',),
        ).fetchall()
        assert main.execute(
            "SELECT rowid FROM requirement_entries_fts WHERE requirement_entries_fts MATCH ?",
            ('"normal-one"',),
        ).fetchall()
        assert "requirement_entries_fts" in report["insert"]["fts_rebuilt"]
        assert report["checks"]["fts_integrity_ok"] is True
    finally:
        main.close()
        vault.close()

    # ── 备份：存在、能打开、integrity ok、页数与源库一致 ─────────────────
    dirs = backup_dirs(dbs.backup_root)
    assert len(dirs) == 1
    backup_dir = dirs[0]
    assert backup_dir.name.startswith("tridea-vault-migration-")
    for name in ("main-before.db", "vault-before.db"):
        path = backup_dir / name
        assert path.is_file() and path.stat().st_size > 0
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            assert [row[0] for row in conn.execute("PRAGMA integrity_check")] == ["ok"]
            assert conn.execute("PRAGMA page_count").fetchone()[0] > 0
        finally:
            conn.close()
    assert report["backup"]["main"]["integrity_check"] == "ok"
    assert report["backup"]["main"]["page_count"] == report["backup"]["main"]["source_page_count"]
    assert report["backup"]["main"]["source_page_count"] == before_main_pages
    assert report["backup"]["vault"]["page_count"] == report["backup"]["vault"]["source_page_count"]
    assert (backup_dir / "migration-report.json").is_file()

    # ── 步骤清单：已做/未做齐全 ──────────────────────────────────────────
    assert [step["name"] for step in report["steps"]] == [
        "preflight", "backup", "plan", "quiescence_check", "insert_into_main", "verify",
    ]
    assert all(step["status"] == "done" for step in report["steps"])
    assert "vault 暂留作回滚" in proc.stdout


# ──────────────────────────────────────────────────────────────────────────────
# 3) 幂等：重复 apply 零写入；主库已有同主键 ⇒ 跳过并计数
# ──────────────────────────────────────────────────────────────────────────────


def test_reverse_repeat_apply_is_idempotent(dbs: Dbs) -> None:
    code, first, proc = dbs.run_json("--reverse", "--apply")
    assert code == 0, proc.stdout[-1500:] + proc.stderr[-3000:]
    assert first["status"] == "applied"

    main_before = content_map(_conn(dbs.main))
    vault_before = content_map(_conn(dbs.vault))

    code, second, proc = dbs.run_json("--reverse", "--apply")
    assert code == 0, (
        f"status={second.get('status')} error={second.get('error')} "
        f"blockers={second.get('blockers')} steps={second.get('steps')} "
        f"stdout={proc.stdout[-2000:]} stderr={proc.stderr[-2000:]}"
    )
    assert second["status"] == "applied"
    assert second["insert"]["inserted_rows"] == 0
    assert second["insert"]["skipped_identical_rows"] == 25
    assert second["insert"]["sensitive_rows_marked"] == 0  # 已全部 =1 ⇒ 零写入
    assert second["checks"]["main_sensitive_flag_count"] == 3

    # 两库内容一行未变（第二次 apply 是纯 no-op）
    assert content_map(_conn(dbs.main)) == main_before
    assert content_map(_conn(dbs.vault)) == vault_before


def test_reverse_apply_skips_rows_already_present_in_main(dbs: Dbs) -> None:
    """主库已有同主键且内容相同的行（上次中断/部分迁移）⇒ 跳过并计数，其余照插。"""
    main = _conn(dbs.main)
    vault = _conn(dbs.vault)
    try:
        columns = [row[1] for row in vault.execute("PRAGMA table_info(projects)")]
        row = vault.execute("SELECT * FROM projects WHERE id='p-sens-1'").fetchone()
        main.execute(
            f'INSERT INTO projects ({",".join(columns)}) VALUES ({",".join("?" * len(columns))})',
            row,
        )
        main.commit()
    finally:
        main.close()
        vault.close()

    code, report, proc = dbs.run_json("--reverse", "--apply")
    assert code == 0, proc.stdout[-1500:] + proc.stderr[-2000:]
    assert report["status"] == "applied"
    projects = report["insert"]["tables"]["projects"]
    assert projects["planned_rows"] == 3
    assert projects["inserted_rows"] == 2
    assert projects["skipped_identical_rows"] == 1
    # 另一个同主键跳过来自 requirement_derivation_runs.run-1（正向留在主库的父行）
    assert report["insert"]["skipped_identical_rows"] == 2
    runs = report["insert"]["tables"]["requirement_derivation_runs"]
    assert runs["skipped_identical_rows"] == 1
    main = _conn(dbs.main)
    try:
        assert count(main, "projects") == 4
        assert main.execute(
            "SELECT count(*) FROM projects WHERE sensitive = 1"
        ).fetchone()[0] == 3
        # 半成品项目也被补上敏感标记
        assert main.execute("SELECT sensitive FROM projects WHERE id='p-sens-1'").fetchone()[0] == 1
        assert count(main, "tasks") == 7
        assert main.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        main.close()


# ──────────────────────────────────────────────────────────────────────────────
# 4) 内容冲突 ⇒ 阻断（不静默跳过、不写库、不丢数据）
# ──────────────────────────────────────────────────────────────────────────────


def test_reverse_apply_blocks_on_divergent_conflict(dbs: Dbs) -> None:
    main = _conn(dbs.main)
    vault = _conn(dbs.vault)
    try:
        rowid = vault.execute("SELECT rowid FROM notes WHERE id='note-s2'").fetchone()[0]
        _copy_row(vault, main, "notes", rowid)
        main.execute("UPDATE notes SET content='divergent local content' WHERE id='note-s2'")
        main.commit()
        main_before = table_map(main)
        vault_before = table_map(vault)
    finally:
        main.close()
        vault.close()

    code, report, proc = dbs.run_json("--reverse", "--apply")
    assert code == 1, proc.stderr
    assert report["status"] == "blocked"
    assert any("内容不同" in blocker for blocker in report["blockers"]), report["blockers"]
    assert report["insert"] == {}
    # 阻断在「计划」步之前完成（备份已做，属只读副本，无害且是证据）；两库一行未写
    assert table_map(_conn(dbs.main)) == main_before
    assert table_map(_conn(dbs.vault)) == vault_before


def test_reverse_apply_blocks_when_vault_has_non_sensitive_project(dbs: Dbs) -> None:
    vault = _conn(dbs.vault)
    try:
        vault.execute(
            "INSERT INTO projects (id,name,slug,status,completion,tech_stack,tags,is_locked,"
            "created_at,updated_at,sensitive) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("p-vault-normal", "vault-normal-one", "vault-normal-one", "active", 0.0,
             "[]", "[]", 0, NOW, NOW, 0),
        )
        vault.commit()
    finally:
        vault.close()

    main_hash, vault_hash = sha256(dbs.main), sha256(dbs.vault)
    code, report, proc = dbs.run_json("--reverse", "--apply")
    assert code == 1, proc.stderr
    assert report["status"] == "blocked"
    assert report["vault_non_sensitive_project_count"] == 1
    assert any("非敏感项目" in blocker for blocker in report["blockers"]), report["blockers"]
    assert sha256(dbs.main) == main_hash
    assert sha256(dbs.vault) == vault_hash


# ──────────────────────────────────────────────────────────────────────────────
# 4b) 静止性闸：预检之后库被外部写过 ⇒ 插入事务内拒绝写入（fail-closed）
# ──────────────────────────────────────────────────────────────────────────────


def test_reverse_insert_aborts_if_database_changed_after_preflight(dbs: Dbs) -> None:
    """`data_version` 基线不一致 ⇒ 在 BEGIN IMMEDIATE 之后、任何写入之前回滚。"""
    sys.path.insert(0, str(BACKEND_ROOT / "scripts"))
    import migrate_sensitive_to_vault as mod

    main_ro = mod._connect_ro(dbs.main)
    vault_ro = mod._connect_ro(dbs.vault)
    watch_main = mod._connect_ro(dbs.main)
    watch_vault = mod._connect_ro(dbs.vault)
    try:
        main_schema = mod.load_schema(main_ro)
        vault_schema = mod.load_schema(vault_ro)
        reverse = mod.build_reverse_plan(main_ro, vault_ro, main_schema, vault_schema)
        assert reverse.blockers == []
        vault_dv = int(watch_vault.execute("PRAGMA data_version").fetchone()[0])
        before = table_map(_conn(dbs.main))
        with pytest.raises(mod.MigrationError) as excinfo:
            mod.insert_into_main(
                dbs.main, dbs.vault, reverse,
                watch_main, watch_vault,
                main_data_version=10**9,  # 与真实 data_version 必然不一致 = 模拟外部写入
                vault_data_version=vault_dv,
            )
        assert "预检后数据库发生变化" in str(excinfo.value)
        assert table_map(_conn(dbs.main)) == before
    finally:
        watch_main.close()
        watch_vault.close()
        main_ro.close()
        vault_ro.close()


# ──────────────────────────────────────────────────────────────────────────────
# 5) --purge-vault：校验通过后删 vault 已迁回行（默认关）
# ──────────────────────────────────────────────────────────────────────────────


def test_reverse_purge_vault_removes_migrated_rows(dbs: Dbs) -> None:
    code, report, proc = dbs.run_json("--reverse", "--apply", "--purge-vault")

    assert code == 0, f"stdout={proc.stdout[-2000:]}\nstderr={proc.stderr[-4000:]}"
    assert report["status"] == "applied", report.get("error")
    assert report["purge"]["performed"] is True
    assert report["purge"]["deleted_rows"] == 25

    vault = _conn(dbs.vault)
    main = _conn(dbs.main)
    try:
        for table in (
            "projects", "tasks", "notes", "requirement_entries", "task_steps",
            "insights", "insight_revisions", "requirement_derivations",
            "requirement_derivation_runs",
        ):
            assert count(vault, table) == 0, table
        # vault 实例自己的未绑定活动行不属迁移集合 ⇒ 留着
        assert count(vault, "activity_log") == 1
        assert vault.execute("SELECT id FROM activity_log").fetchall() == [("act-vault-runtime",)]
        assert vault.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        # 主库数据完整保留
        assert count(main, "projects") == 4
        assert count(main, "tasks") == 7
        assert main.execute("SELECT count(*) FROM projects WHERE sensitive=1").fetchone()[0] == 3
        assert main.execute("PRAGMA foreign_key_check").fetchall() == []
        # 主库 append-only 触发器原样
        assert triggers_path(dbs.main)["req_entries_no_delete"].startswith("CREATE TRIGGER")
        # vault 的 append-only 触发器 purge 后也原样恢复（触发器未变即 schema 未变）
        assert report["purge"]["schema_unchanged"] is True
        assert report["purge"]["triggers_restored"] is True
    finally:
        main.close()
        vault.close()
    assert dbs.vault.is_file()

    # purge 之后：vault 里没有项目 ⇒ 再跑就是 nothing_to_migrate、两库零写入
    main_after = content_map(_conn(dbs.main))
    vault_after = content_map(_conn(dbs.vault))
    code, third, proc = dbs.run_json("--reverse", "--apply")
    assert code == 0, proc.stderr
    assert third["status"] == "nothing_to_migrate"
    assert third["vault_sensitive_project_count"] == 0
    assert content_map(_conn(dbs.main)) == main_after
    assert content_map(_conn(dbs.vault)) == vault_after


# ──────────────────────────────────────────────────────────────────────────────
# 7) 往返一致性：正向迁出再反向迁回，主库内容逐表还原（sensitive 标记除外）
# ──────────────────────────────────────────────────────────────────────────────


def _normalized_main_content(conn: sqlite3.Connection) -> dict[str, list[tuple]]:
    """全库内容，但：① projects.sensitive 归一为 0（反向迁移有意改成 1）；
    ② 跳过 FTS5 虚表与其影子表（`rebuild` 会重写索引内部 BLOB，索引内容不代表业务内容）。"""
    data: dict[str, list[tuple]] = {}
    for (table,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ):
        if table.startswith("sqlite_") or "fts" in table.lower():
            continue
        rows = [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}"')]
        data[table] = sorted(rows, key=repr)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(projects)")]
    sensitive_idx = columns.index("sensitive")
    normalized: list[tuple] = []
    for row in data["projects"]:
        values = list(row)
        values[sensitive_idx] = 0
        normalized.append(tuple(values))
    data["projects"] = sorted(normalized, key=repr)
    return data


def test_round_trip_forward_then_reverse_restores_main_content(roundtrip_dbs: Dbs) -> None:
    """正向把敏感子树搬去 vault，反向再搬回来 ⇒ 主库内容与迁移前逐表一致。

    这是对「反向选择集合 = 正向复制集合」的最强机械证明（方向对称性）。
    """
    before = _normalized_main_content(_conn(roundtrip_dbs.main))

    forward = roundtrip_dbs.run("--apply")
    assert forward.returncode == 0, forward.stdout[-2500:] + forward.stderr[-3000:]
    main = _conn(roundtrip_dbs.main)
    try:
        assert count(main, "projects") == 1  # 正向已把 3 个敏感项目迁走
    finally:
        main.close()

    code, report, proc = roundtrip_dbs.run_json("--reverse", "--apply")
    assert code == 0, (
        f"status={report.get('status')} error={report.get('error')} "
        f"blockers={report.get('blockers')} stderr={proc.stderr[-2500:]}"
    )
    assert report["status"] == "applied", report.get("error")
    assert report["insert"]["inserted_rows"] == report["totals"]["planned_rows"] - 1
    assert report["insert"]["skipped_identical_rows"] == 1  # run-1 正向留在主库

    after = _normalized_main_content(_conn(roundtrip_dbs.main))
    assert after == before

    # vault 未 purge：敏感行仍在 vault（可回滚）
    vault = _conn(roundtrip_dbs.vault)
    try:
        assert count(vault, "projects") == 3
        assert count(vault, "requirement_entries") == 3
        assert count(vault, "activity_log") == 4
    finally:
        vault.close()


# ──────────────────────────────────────────────────────────────────────────────
# 6) 反向 schema skew：vault 可能没有主库新列（如 projects.sensitive）
# ──────────────────────────────────────────────────────────────────────────────


def test_reverse_apply_handles_vault_missing_sensitive_column(dbs: Dbs) -> None:
    """真实 vault 可能建于迁移 344 之前 ⇒ 没有 projects.sensitive 列；反向仍必须成功。"""
    vault = _conn(dbs.vault)
    try:
        vault.execute("ALTER TABLE projects DROP COLUMN sensitive")
        vault.commit()
        columns = [row[1] for row in vault.execute("PRAGMA table_info(projects)")]
        assert "sensitive" not in columns
    finally:
        vault.close()

    code, report, proc = dbs.run_json("--reverse", "--apply")
    assert code == 0, f"stdout={proc.stdout[-2000:]}\nstderr={proc.stderr[-4000:]}"
    assert report["status"] == "applied", report.get("error")
    assert any("sensitive" in warning for warning in report["warnings"]), report["warnings"]
    main = _conn(dbs.main)
    try:
        assert main.execute("SELECT count(*) FROM projects WHERE sensitive=1").fetchone()[0] == 3
        assert count(main, "projects") == 4
    finally:
        main.close()


# ──────────────────────────────────────────────────────────────────────────────
# 辅助
# ──────────────────────────────────────────────────────────────────────────────


def _page_count(path: Path) -> int:
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        return int(conn.execute("PRAGMA page_count").fetchone()[0])
    finally:
        conn.close()


def triggers_path(path: Path) -> dict[str, str]:
    conn = _conn(path)
    try:
        return triggers(conn)
    finally:
        conn.close()