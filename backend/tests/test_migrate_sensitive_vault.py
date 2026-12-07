"""``scripts/migrate_sensitive_to_vault.py`` 的隔离测试（只碰 tmp_path 里的临时库）。

卡片 task-3 的验收口径：
1. 主库放 2 个敏感项目（名字含 ``2api``）+ 2 个普通项目，各带
   tasks/notes/requirement_entries/activity 行；vault 预置为一个合法的空 schema 库；
2. dry-run 不修改任何库（文件 sha256 前后一致）、报告计数正确；
3. apply：主库敏感项目与其子树归零、普通项目行数逐表不变；vault 里只有敏感项目；
   报告公式（迁移前总数 − 敏感行数 = 迁移后总数）成立；
4. 重复 apply：``nothing to migrate``、退出 0、两库不变；
5. 不传 ``--apply`` 时绝不写库（只读文件属性 + sha256 双重证明）；
6. 备份文件存在、能打开、``PRAGMA integrity_check`` 为 ok、页数与源库一致。

⚠️ 真库路径（``X:\\Workspace\\tridea-data`` / ``X:\\Workspace\\tridea-vault-data``）**绝不出现**
在本文件里；所有库都在 ``tmp_path`` 下现造，跑完即删。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = BACKEND_ROOT / "scripts" / "migrate_sensitive_to_vault.py"

SENSITIVE = [
    ("p-sens-1", "alpha2api", "alpha2api"),
    ("p-sens-2", "beta-2API-tool", "beta-2api-tool"),
]
NORMAL = [
    ("p-norm-1", "normal-one", "normal-one"),
    ("p-norm-2", "normal-two", "normal-two"),
]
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
# 装置：用真实应用的 init_db 造一个合法 schema 模板，再复制成两份临时库
# ──────────────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def schema_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    template = tmp_path_factory.mktemp("vault-schema") / "template.db"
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


def _populate_main(main: Path) -> dict[str, object]:
    """造 2 敏感 + 2 普通项目，各带任务/纸条/需求/活动；外加未绑定行与派生引用。"""
    conn = sqlite3.connect(main, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN")
    try:
        for pid, name, slug in SENSITIVE + NORMAL:
            _insert(
                conn,
                "INSERT INTO projects (id,name,slug,status,completion,tech_stack,tags,is_locked,"
                "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (pid, name, slug, "active", 0.0, "[]", "[]", 0, NOW, NOW),
            )

        task_ids: dict[str, str | None] = {}
        for idx, (pid, _name, _slug) in enumerate(SENSITIVE + NORMAL):
            for i in (1, 2):
                tid = f"task-{idx}-{i}"
                task_ids[tid] = pid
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

        note_ids: dict[str, str] = {}
        for idx, (pid, name, _slug) in enumerate(SENSITIVE + NORMAL):
            nid = f"note-{idx}"
            note_ids[nid] = pid
            _insert(
                conn,
                "INSERT INTO notes (id,content,author,tags,is_active,kind,created_at,updated_at,"
                "project_id,embedding_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (nid, f"secret note for {name}", "agent", "[]", 1, "note", NOW, NOW, pid, "missing"),
            )
        _insert(
            conn,
            "INSERT INTO notes (id,content,author,tags,is_active,kind,created_at,updated_at,"
            "project_id,embedding_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("note-unbound", "unbound note", "agent", "[]", 1, "note", NOW, NOW, None, "missing"),
        )

        entry_ids: dict[str, int] = {}
        for pid, name, _slug in SENSITIVE + NORMAL:
            cur = _insert(
                conn,
                "INSERT INTO requirement_entries (project_id,r_id,verbatim,source,status,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (pid, f"R-{pid}", f"verbatim for {name}", "user", "active", NOW),
            )
            entry_ids[pid] = int(cur.lastrowid)

        for tid, _pid in task_ids.items():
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

        # 声明式外键子行（task_id → tasks.id）
        for tid in ("task-0-1", "task-0-2", "task-2-1"):
            _insert(
                conn,
                "INSERT INTO task_steps (id,task_id,seq,title,status,created_at) VALUES (?,?,?,?,?,?)",
                (f"step-{tid}", tid, 1, "step", "pending", NOW),
            )

        # 建议 + 修订：insight_revisions.insight_id 没有声明式外键，靠 *_id 命名闭包
        for iid, pid in (("insight-sens", "p-sens-1"), ("insight-norm", "p-norm-1")):
            _insert(
                conn,
                "INSERT INTO insights (id,kind,target_project_id,related_project_ids,title,rationale,"
                "evidence,risk,risk_level,effort,state,writer,model,computed_at,created_at,revision) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (iid, "idea", pid, "[]", f"insight {iid}", "", "[]", "", "low", "", "open", "agent", "m", NOW, NOW, 1),
            )
            _insert(
                conn,
                "INSERT INTO insight_revisions (id,insight_id,revision,title,rationale,risk,evidence,"
                "model,writer,note,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (f"rev-{iid}", iid, 1, f"insight {iid}", "", "", "[]", "m", "agent", "", NOW),
            )

        # combos.parent_ids（JSON id 数组）引用纸条 id
        for cid, note in (("combo-sens", "note-0"), ("combo-norm", "note-2")):
            _insert(
                conn,
                "INSERT INTO combos (id,content,content_en,parent_ids,combo_level,value_score,"
                "combo_type,source,is_active,created_at,category,practicality_score,tags,"
                "score_breakdown,score_version,rescore_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cid, "combo", "", f'["{note}"]', 1, 0.5, "auto", "hybrid", 1, NOW, "practical", 0.5, "[]", "{}", 1, "pending"),
            )

        # req_status_log（整数主键的声明式外键）
        for pid in ("p-sens-1", "p-norm-1"):
            _insert(
                conn,
                "INSERT INTO req_status_log (entry_id,old_status,new_status,actor,created_at) "
                "VALUES (?,?,?,?,?)",
                (entry_ids[pid], "active", "active", "agent", NOW),
            )

        # 派生运行：run 没有项目归属（vault 需要父行闭包复制），derivation 绑敏感项目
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
        _insert(
            conn,
            "INSERT INTO requirement_derivation_project_state (project_id,project,last_run_id,"
            "last_max_entry_id) VALUES (?,?,?,?)",
            ("p-sens-1", "alpha2api", "run-1", entry_ids["p-sens-1"]),
        )

        # 本机文件索引（不迁表）：主库里放一行，apply 后必须原样还在；vault 里为 0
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
    return {"task_ids": task_ids, "note_ids": note_ids, "entry_ids": entry_ids}


class Dbs:
    def __init__(self, main: Path, vault: Path, backup_root: Path) -> None:
        self.main = main
        self.vault = vault
        self.backup_root = backup_root

    def run(self, *extra: str) -> subprocess.CompletedProcess[str]:
        assert self.main.parent == self.vault.parent  # 都在 tmp_path 下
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
    return Dbs(main, vault, tmp_path / "backup")


# ──────────────────────────────────────────────────────────────────────────────
# 小工具
# ──────────────────────────────────────────────────────────────────────────────


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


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


# ──────────────────────────────────────────────────────────────────────────────
# 1) + 5) dry-run 只读、报告计数正确
# ──────────────────────────────────────────────────────────────────────────────


def test_dry_run_is_read_only_and_reports_counts(dbs: Dbs) -> None:
    main_hash, vault_hash = sha256(dbs.main), sha256(dbs.vault)

    code, report, proc = dbs.run_json()

    assert code == 0, proc.stderr
    assert report["status"] == "dry_run_ok"
    assert report["mode"] == "dry-run"
    assert {p["name"] for p in report["sensitive_projects"]} == {"alpha2api", "beta-2API-tool"}
    assert report["sensitive_project_count"] == 2
    assert report["non_sensitive_project_count"] == 2

    tasks = table_report(report, "tasks")
    assert tasks["total_rows"] == 9
    assert tasks["sensitive_rows"] == 4
    assert tasks["unbound_rows"] == 1
    assert tasks["non_sensitive_bound_rows"] == 4
    assert tasks["vault_copy_rows"] == 4

    notes = table_report(report, "notes")
    assert (notes["total_rows"], notes["sensitive_rows"], notes["unbound_rows"]) == (5, 2, 1)
    assert notes["non_sensitive_bound_rows"] == 2

    entries = table_report(report, "requirement_entries")
    assert (entries["total_rows"], entries["sensitive_rows"]) == (4, 2)

    activity = table_report(report, "activity_log")
    assert activity["category"] == "reference"
    assert activity["sensitive_rows"] == 4
    assert activity["unlinked_rows"] == 5

    # 旧式派生引用（无声明式外键）也要靠 *_id / JSON *_ids 闭包被选中
    assert table_report(report, "insight_revisions")["sensitive_rows"] == 1
    assert table_report(report, "combos")["sensitive_rows"] == 1
    assert table_report(report, "task_steps")["sensitive_rows"] == 2
    # run 没有项目归属，但被敏感 derivation 外键引用 → vault 多复制 1 行（父行闭包）
    runs = table_report(report, "requirement_derivation_runs")
    assert (runs["sensitive_rows"], runs["vault_copy_rows"], runs["vault_copy_extra_rows"]) == (0, 1, 1)
    assert report["totals"]["vault_copy_rows"] == report["totals"]["selected_rows"] + 1

    assert report["blockers"] == []
    assert report["vault"]["sensitive_projects_present"] == []
    assert report["vault"]["non_sensitive_projects"] == 0

    # 绝对只读：两库字节级不变；dry-run 不建备份目录
    assert sha256(dbs.main) == main_hash
    assert sha256(dbs.vault) == vault_hash
    assert backup_dirs(dbs.backup_root) == []
    assert not (dbs.main.parent / "main.db-journal").exists()
    assert not (dbs.vault.parent / "vault.db-wal").exists()

    # 人读摘要也要有（默认模式）
    human = dbs.run()
    assert human.returncode == 0, human.stderr
    assert "dry-run 完成，未写入任何数据库" in human.stdout
    assert "合计：主库删除 22 行" in human.stdout
    assert sha256(dbs.main) == main_hash
    assert sha256(dbs.vault) == vault_hash


def test_without_apply_flag_never_writes_even_with_readonly_files(dbs: Dbs) -> None:
    """卡片 5：把库文件设成只读属性后再跑默认 dry-run，仍必须成功且零写入。"""
    main_hash, vault_hash = sha256(dbs.main), sha256(dbs.vault)
    os.chmod(dbs.main, stat.S_IREAD)
    os.chmod(dbs.vault, stat.S_IREAD)
    try:
        code, report, proc = dbs.run_json("--dry-run")
        assert code == 0, proc.stderr
        assert report["status"] == "dry_run_ok"
    finally:
        os.chmod(dbs.main, stat.S_IWRITE | stat.S_IREAD)
        os.chmod(dbs.vault, stat.S_IWRITE | stat.S_IREAD)
    assert sha256(dbs.main) == main_hash
    assert sha256(dbs.vault) == vault_hash
    assert backup_dirs(dbs.backup_root) == []


# ──────────────────────────────────────────────────────────────────────────────
# 3) apply：主库敏感子树归零、普通行不变、vault 只有敏感、公式成立、备份可用
# ──────────────────────────────────────────────────────────────────────────────


def test_apply_moves_sensitive_subtree(dbs: Dbs) -> None:
    before_counts = table_map(_conn(dbs.main))
    before_main_pages = _page_count(dbs.main)
    before_triggers = triggers(_conn(dbs.main))
    main_hash_before = sha256(dbs.main)
    vault_hash_before = sha256(dbs.vault)

    code, report, proc = dbs.run_json("--apply")

    assert code == 0, f"stdout={proc.stdout[-2000:]}\nstderr={proc.stderr[-3000:]}"
    assert report["status"] == "applied"
    assert report["error"] is None
    assert report["blockers"] == []
    assert sha256(dbs.main) != main_hash_before
    assert sha256(dbs.vault) != vault_hash_before

    # ── 主库：敏感项目/子树归零，普通数据逐表不变 ─────────────────────
    main = _conn(dbs.main)
    vault = _conn(dbs.vault)
    try:
        projects = main.execute("SELECT id, name, slug FROM projects ORDER BY id").fetchall()
        assert projects == [("p-norm-1", "normal-one", "normal-one"),
                            ("p-norm-2", "normal-two", "normal-two")]
        assert not main.execute(
            "SELECT 1 FROM projects WHERE lower(name) LIKE '%2api%' OR lower(slug) LIKE '%2api%'"
        ).fetchall()

        after_counts = table_map(main)
        for table, info in report["delete"]["tables"].items():
            deleted = int(info["deleted_rows"])
            assert after_counts[table] == before_counts[table] - deleted, table

        # 普通项目的行：任务/纸条/需求/活动里非敏感的那些一行不少
        assert after_counts["tasks"] == 5
        assert after_counts["notes"] == 3
        assert after_counts["requirement_entries"] == 2
        assert after_counts["activity_log"] == 5
        assert after_counts["task_steps"] == 1
        assert after_counts["insights"] == 1
        assert after_counts["insight_revisions"] == 1
        assert after_counts["combos"] == 1
        assert after_counts["req_status_log"] == 1
        assert after_counts["requirement_derivations"] == 0
        assert after_counts["requirement_derivation_project_state"] == 0
        assert after_counts["requirement_derivation_runs"] == 1  # 无项目归属的父行留在主库

        # 普通项目/未绑定行还在
        assert main.execute("SELECT id FROM tasks WHERE id IN ('task-2-1','task-3-1','task-unbound')").fetchall()
        assert main.execute("SELECT id FROM notes WHERE id IN ('note-2','note-3','note-unbound')").fetchall()

        # 逐表公式：迁移前总数 − 敏感行数 = 迁移后总数
        for table, formula in report["delete"]["table_formulas"].items():
            assert formula["formula_ok"] is True, table
            assert formula["formula"] == (
                f"{formula['before']} - {formula['sensitive_rows']} = {formula['after']}"
            )
            assert formula["after"] == after_counts[table]
            assert after_counts[table] == before_counts[table] - formula["sensitive_rows"]

        # 主库不再有任何指向敏感项目的外键绑定
        assert not main.execute("SELECT 1 FROM tasks WHERE project_id IN ('p-sens-1','p-sens-2')").fetchall()
        assert not main.execute(
            "SELECT 1 FROM requirement_entries WHERE project_id IN ('p-sens-1','p-sens-2')"
        ).fetchall()

        # append-only 触发器：事务内摘除后必须原样恢复
        assert triggers(main) == before_triggers

        # FTS 索引不残留敏感正文；普通正文仍可检索
        assert not main.execute(
            "SELECT rowid FROM requirement_entries_fts WHERE requirement_entries_fts MATCH ?",
            ('"alpha2api"',),
        ).fetchall()
        assert not main.execute(
            "SELECT rowid FROM requirement_entries_fts WHERE requirement_entries_fts MATCH ?",
            ('"beta-2API-tool"',),
        ).fetchall()
        assert main.execute(
            "SELECT rowid FROM requirement_entries_fts WHERE requirement_entries_fts MATCH ?",
            ('"normal-one"',),
        ).fetchall()

        # 不迁表（本机文件索引）：apply 前后主库原样保留，vault 里不出现
        assert count(main, "file_entries") == 1
        assert count(main, "file_locations") == 1
        assert main.execute("SELECT id FROM file_entries").fetchall() == [("fx-entry-1",)]
        assert main.execute("SELECT id FROM file_locations").fetchall() == [("fx-loc-1",)]
        assert count(vault, "file_entries") == 0
        assert count(vault, "file_locations") == 0

        # 主库 FK 干净 / schema 未变
        assert main.execute("PRAGMA foreign_key_check").fetchall() == []
        assert report["checks"]["main_schema_unchanged"] is True
        assert report["checks"]["main_sensitive_projects_remaining"] == 0
        assert report["checks"]["main_new_fk_violations"] == 0

        # ── vault：只有敏感项目；敏感子树计数 = 迁移前敏感行数（+ 父行闭包） ──
        assert vault.execute("SELECT id, name FROM projects ORDER BY id").fetchall() == [
            ("p-sens-1", "alpha2api"),
            ("p-sens-2", "beta-2API-tool"),
        ]
        assert count(vault, "tasks") == 4
        assert count(vault, "notes") == 2
        assert count(vault, "requirement_entries") == 2
        assert count(vault, "activity_log") == 4
        assert count(vault, "task_steps") == 2
        assert count(vault, "insights") == 1
        assert count(vault, "insight_revisions") == 1
        assert count(vault, "combos") == 1
        assert count(vault, "req_status_log") == 1
        assert count(vault, "requirement_derivations") == 1
        assert count(vault, "requirement_derivation_project_state") == 1
        assert count(vault, "requirement_derivation_runs") == 1  # 父行闭包带过去的
        assert vault.execute("PRAGMA foreign_key_check").fetchall() == []
        assert vault.execute(
            "SELECT rowid FROM requirement_entries_fts WHERE requirement_entries_fts MATCH ?",
            ('"alpha2api"',),
        ).fetchall()
        assert not vault.execute(
            "SELECT rowid FROM requirement_entries_fts WHERE requirement_entries_fts MATCH ?",
            ('"normal-one"',),
        ).fetchall()
    finally:
        main.close()
        vault.close()

    # ── 报告里的 vault 计数复核全 PASS ────────────────────────────────
    assert report["copy"]["copied_rows"] == 23
    assert report["copy"]["skipped_existing_rows"] == 0
    assert all(info["ok"] for info in report["checks"]["vault_copy_counts"].values())
    assert report["checks"]["vault_project_count"] == 2
    assert report["checks"]["vault_non_sensitive_projects"] == 0
    assert report["checks"]["vault_non_sensitive_rows_in_project_tables"] == 0
    assert report["checks"]["vault_sensitive_projects_present"] == 2
    assert report["checks"]["vault_schema_unchanged_vs_before"] is True

    # ── 备份：存在、能打开、integrity ok、页数与源库一致 ──────────────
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
    # 报告 JSON 也落盘了
    assert (backup_dir / "migration-report.json").is_file()

    # 已做/未做清单齐全
    step_names = [step["name"] for step in report["steps"]]
    assert step_names == ["preflight", "backup", "plan", "quiescence_check",
                          "copy_to_vault", "delete_from_main", "verify"]
    assert all(step["status"] == "done" for step in report["steps"])


# ──────────────────────────────────────────────────────────────────────────────
# 4) 重复 apply：nothing to migrate、退出 0、两库不变
# ──────────────────────────────────────────────────────────────────────────────


def test_repeat_apply_is_idempotent(dbs: Dbs) -> None:
    code, first, _ = dbs.run_json("--apply")
    assert code == 0
    assert first["status"] == "applied"
    assert len(backup_dirs(dbs.backup_root)) == 1

    main_hash, vault_hash = sha256(dbs.main), sha256(dbs.vault)

    code, second, proc = dbs.run_json("--apply")
    assert code == 0, proc.stderr
    assert second["status"] == "nothing_to_migrate"
    assert second["sensitive_project_count"] == 0
    assert second["sensitive_projects"] == []

    assert sha256(dbs.main) == main_hash
    assert sha256(dbs.vault) == vault_hash
    assert len(backup_dirs(dbs.backup_root)) == 1  # 没有新建备份目录


def test_human_output_says_nothing_to_migrate(dbs: Dbs) -> None:
    assert dbs.run("--apply").returncode == 0
    proc = dbs.run("--apply")
    assert proc.returncode == 0
    assert "nothing to migrate" in proc.stdout


def test_apply_skips_rows_already_present_in_vault(dbs: Dbs) -> None:
    """vault 已有同 id 的敏感行（上次中断/部分迁移）⇒ 跳过不重复插入，其余照常。"""
    main = _conn(dbs.main)
    vault = _conn(dbs.vault)
    try:
        columns = [row[1] for row in main.execute("PRAGMA table_info(projects)")]
        values = main.execute("SELECT * FROM projects WHERE id='p-sens-1'").fetchone()
        vault.execute(
            f'INSERT INTO projects ({",".join(columns)}) VALUES ({",".join("?" * len(columns))})',
            values,
        )
        vault.commit()
    finally:
        main.close()
        vault.close()

    code, report, proc = dbs.run_json("--apply")
    assert code == 0, proc.stdout[-1500:] + " / " + proc.stderr[-2000:]
    assert report["status"] == "applied"
    projects = report["copy"]["tables"]["projects"]
    assert projects["planned_rows"] == 2
    assert projects["copied_rows"] == 1
    assert projects["skipped_existing_rows"] == 1
    assert report["copy"]["skipped_existing_rows"] == 1
    assert report["checks"]["vault_project_count"] == 2

    vault = _conn(dbs.vault)
    try:
        assert count(vault, "projects") == 2
        assert count(vault, "tasks") == 4  # 缺失的子树行被补齐，已存在的没有重复
        assert vault.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        vault.close()


# ──────────────────────────────────────────────────────────────────────────────
# 额外防护：vault 已有非敏感数据 ⇒ apply fail-closed（不写任何库）
# ──────────────────────────────────────────────────────────────────────────────


def test_apply_blocks_when_vault_has_non_sensitive_data(dbs: Dbs) -> None:
    vault = _conn(dbs.vault)
    try:
        columns = [row[1] for row in vault.execute("PRAGMA table_info(projects)")]
        main = _conn(dbs.main)
        try:
            row = main.execute("SELECT * FROM projects WHERE id='p-norm-1'").fetchone()
        finally:
            main.close()
        vault.execute(
            f'INSERT INTO projects ({",".join(columns)}) VALUES ({",".join("?" * len(columns))})',
            row,
        )
        vault.commit()
    finally:
        vault.close()

    main_hash, vault_hash = sha256(dbs.main), sha256(dbs.vault)
    code, report, proc = dbs.run_json("--apply")
    assert code == 1, proc.stderr
    assert report["status"] == "blocked"
    assert any("非敏感项目" in blocker for blocker in report["blockers"])
    assert sha256(dbs.main) == main_hash
    assert sha256(dbs.vault) == vault_hash
    assert report["copy"] == {} and report["delete"] == {}


# ──────────────────────────────────────────────────────────────────────────────
# 辅助
# ──────────────────────────────────────────────────────────────────────────────


def _conn(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path)


def _page_count(path: Path) -> int:
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        return int(conn.execute("PRAGMA page_count").fetchone()[0])
    finally:
        conn.close()
