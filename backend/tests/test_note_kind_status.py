"""notes `kind` / `status` 契约（2026-10-21 · 老板拍板「issues 归 tridea 自管」）。

**要守住的三件事**（都是实测踩过的坑）：

1. **DDL DEFAULT 真的进了 schema** —— SQLAlchemy 的 `default=` 只对**新 INSERT** 生效，
   不进 schema；照抄无 DEFAULT 的迁移写法会让存量行永远 NULL、列静默空转
   （`add_app_spec_thread_fields.py:47` 就是那个反例）。
2. **迁移幂等** —— 重跑不报错、不改列数、不动数据。
3. **跨字段契约** —— `status` 只在 `kind='issue'` 下有意义；`kind='issue'` 必须归属项目
   （否则「按项目回看累计」永远不成立，这正是老板的原始诉求）。

迁移用临时 sqlite（不碰生产库）；schema 用例直接构造 pydantic 模型。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from migrations.add_note_kind_status import migrate, verify  # noqa: E402
from app.schemas.note import NoteCreate  # noqa: E402


def _make_db(tmp_path: Path, rows: int = 3) -> Path:
    """造一个最小 notes 表（列足够跑迁移与守卫查询）。"""
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE notes (id TEXT PRIMARY KEY, content TEXT, is_active INTEGER DEFAULT 1, "
        "project_id TEXT, tags TEXT)"
    )
    for i in range(rows):
        conn.execute(
            "INSERT INTO notes (id, content, is_active, project_id, tags) VALUES (?,?,?,?,?)",
            (f"n{i}", f"c{i}", 1, None, "[]"),
        )
    conn.commit()
    conn.close()
    return db


def _cols(db: Path) -> dict[str, tuple]:
    conn = sqlite3.connect(db)
    try:
        return {r[1]: (r[2], r[4]) for r in conn.execute("PRAGMA table_info(notes)")}
    finally:
        conn.close()


# ── 1. 迁移 ──────────────────────────────────────────────────────────────

def test_migration_adds_columns_and_ddl_default_is_in_schema(tmp_path):
    db = _make_db(tmp_path)
    assert migrate(str(db)) == 0
    cols = _cols(db)
    assert "kind" in cols and "status" in cols
    # ⚠️ 核心判据：DEFAULT 必须在 schema 里（dflt_value），不是只写在 ORM 上
    assert cols["kind"][1] == "'note'", f"kind 的 DDL 默认值没进 schema：{cols['kind']}"
    assert cols["status"][1] is None, f"status 不该有默认值：{cols['status']}"


def test_existing_rows_consume_the_default_without_backfill(tmp_path):
    db = _make_db(tmp_path, rows=4)
    migrate(str(db))
    conn = sqlite3.connect(db)
    try:
        kinds = {r[0] for r in conn.execute("SELECT kind FROM notes")}
        statuses = {r[0] for r in conn.execute("SELECT status FROM notes")}
        total = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    finally:
        conn.close()
    assert kinds == {"note"}, "存量行应统一吃 DDL 默认值 'note'（不回填是刻意的）"
    assert statuses == {None}
    assert total == 4, "迁移不得增删行"


def test_migration_is_idempotent(tmp_path):
    db = _make_db(tmp_path)
    migrate(str(db))
    before = _cols(db)
    assert migrate(str(db)) == 0, "重跑必须成功（幂等），不能抛错"
    assert _cols(db) == before, "重跑不得改列定义"


# ── 2. 守卫查询 ───────────────────────────────────────────────────────────

def test_verify_passes_on_clean_db(tmp_path):
    db = _make_db(tmp_path)
    migrate(str(db))
    assert verify(str(db)) == 0


def test_verify_fails_when_plain_note_carries_status(tmp_path):
    """守卫必须**能红**：一条普通 note 带 status ⇒ verify 返回 1。

    （这条是「永不失败的检查」的对照：若守卫恒 0，它就等于没有。）
    """
    db = _make_db(tmp_path)
    migrate(str(db))
    conn = sqlite3.connect(db)
    conn.execute("UPDATE notes SET status='open' WHERE id='n0'")  # kind 仍是 note
    conn.commit()
    conn.close()
    assert verify(str(db)) == 1, "脏数据存在时守卫必须变红"


def test_verify_fails_when_issue_has_no_project(tmp_path):
    db = _make_db(tmp_path)
    migrate(str(db))
    conn = sqlite3.connect(db)
    conn.execute("UPDATE notes SET kind='issue', status='open' WHERE id='n0'")  # project_id 仍 NULL
    conn.commit()
    conn.close()
    assert verify(str(db)) == 1


# ── 3. schema 跨字段契约 ──────────────────────────────────────────────────

def test_plain_note_cannot_carry_status():
    with pytest.raises(Exception):
        NoteCreate(content="x", kind="note", status="open")


def test_issue_requires_project_id():
    with pytest.raises(Exception):
        NoteCreate(content="x", kind="issue")


def test_valid_issue_is_accepted():
    n = NoteCreate(content="x", kind="issue", status="open", project_id="p1")
    assert n.kind == "issue" and n.status == "open" and n.project_id == "p1"


def test_unknown_kind_is_rejected():
    with pytest.raises(Exception):
        NoteCreate(content="x", kind="bug")


def test_issue_with_unknown_status_is_rejected():
    with pytest.raises(Exception):
        NoteCreate(content="x", kind="issue", status="in-progress", project_id="p1")
