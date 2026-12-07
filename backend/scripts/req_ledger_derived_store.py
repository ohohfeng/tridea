"""派生视图持久库（方案 A 的常驻数据面）。

只写 `X:\\Workspace\\tridea-data\\derived\\`，**绝不写生产台账** `tridea.db`。
用途：把「归并结果 / kind-flags / 修订链」从一次性 temp 产物变成持续积累的数据面，
让未来接 tridea（B-mini 或 UI/API）只需搬这张库的行，不必重跑历史 LLM。

表：
- dv_runs(run_id PK, ...)                 每次运行审计
- dv_run_projects(run_id, project_id)     本次覆盖了哪些项目
- dv_entries(entry_id PK, ...)            源台账条目的只读副本（快照，便于离线核对）
- dv_groups(group_key PK, run_id, project_id, claim, state, relation, flags, ...)
- dv_members(group_key, entry_id)
- dv_project_state(project_id PK, last_max_entry_id, last_run_id, updated_at)

增量语义：
- `project_state.last_max_entry_id` = 该项目已归并到的最大 entry id
- 某项目出现 > 该值的新条目 ⇒ 该项目需要重算（整项目重算，保证组内一致性）
- 未变化的项目沿用上一次的行，不重算、不花钱
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
import os
from pathlib import Path
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import default_data_dir
from typing import Any, Iterable, Mapping, Sequence

STORE_DIR = Path(os.environ.get("TRIDEA_REQ_STORE_DIR") or default_data_dir() / "derived")
STORE_DB = STORE_DIR / "derived_view.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS dv_runs (
  run_id TEXT PRIMARY KEY, started_at TEXT, finished_at TEXT, mode TEXT, model TEXT,
  db_path TEXT, db_rows INTEGER, db_digest TEXT, sends INTEGER, status TEXT,
  char_saving_fraction REAL, payload_json TEXT);
CREATE TABLE IF NOT EXISTS dv_run_projects (
  run_id TEXT, project_id TEXT, project TEXT, n_entries INTEGER, n_batches INTEGER,
  sends INTEGER, reconciled INTEGER, computed_at TEXT,
  PRIMARY KEY (run_id, project_id));
CREATE TABLE IF NOT EXISTS dv_entries (
  entry_id INTEGER PRIMARY KEY, project_id TEXT, project TEXT, text TEXT, context TEXT,
  source TEXT, occurred_at TEXT, created_at TEXT, status TEXT, supersedes_id TEXT);
CREATE TABLE IF NOT EXISTS dv_groups (
  group_key TEXT PRIMARY KEY, run_id TEXT, project_id TEXT, project TEXT, claim TEXT,
  state TEXT, relation TEXT, flags TEXT, flag_reason TEXT, quote TEXT, quote_literal INTEGER,
  confidence TEXT, n_members INTEGER);
CREATE TABLE IF NOT EXISTS dv_members (
  group_key TEXT, entry_id INTEGER, PRIMARY KEY (group_key, entry_id));
CREATE TABLE IF NOT EXISTS dv_project_state (
  project_id TEXT PRIMARY KEY, project TEXT, last_max_entry_id INTEGER,
  last_run_id TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS ix_dv_groups_project ON dv_groups(project_id);
CREATE INDEX IF NOT EXISTS ix_dv_members_entry ON dv_members(entry_id);
"""


def open_store(path: Path | str = STORE_DB) -> sqlite3.Connection:
    p = Path(path)
    if p.suffix.lower() not in (".sqlite3", ".sqlite", ".db"):
        p = p / "derived_view.sqlite3"
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p)
    con.executescript(SCHEMA)
    con.commit()
    return con


def project_last_max(con: sqlite3.Connection) -> dict[str, int]:
    return {pid: int(v or 0) for pid, v in
            con.execute("SELECT project_id, last_max_entry_id FROM dv_project_state")}


def latest_groups(con: sqlite3.Connection) -> dict[str, list[dict]]:
    """按项目取当前生效的派生组（项目状态里记录的 last_run_id 那次的组）。"""
    out: dict[str, list[dict]] = {}
    rows = con.execute(
        "SELECT g.project_id, g.group_key, g.claim, g.state, g.relation, g.flags, "
        "g.flag_reason, g.quote, g.quote_literal, g.confidence FROM dv_groups g "
        "JOIN dv_project_state s ON s.project_id=g.project_id AND s.last_run_id=g.run_id "
        "ORDER BY g.project_id, g.group_key").fetchall()
    for r in rows:
        out.setdefault(r[0], []).append({
            "group_key": r[1], "claim": r[2], "state": r[3], "relation": r[4],
            "flags": json.loads(r[5] or "[]"), "flag_reason": r[6], "quote": r[7],
            "quote_literal": None if r[8] is None else bool(r[8]),
            "confidence": r[9], "ids": []})
    ids = con.execute(
        "SELECT m.group_key, m.entry_id FROM dv_members m "
        "JOIN dv_groups g ON g.group_key=m.group_key "
        "JOIN dv_project_state s ON s.project_id=g.project_id AND s.last_run_id=g.run_id "
        "ORDER BY m.entry_id").fetchall()
    by_key = {g["group_key"]: g for gs in out.values() for g in gs}
    for gk, eid in ids:
        if gk in by_key:
            by_key[gk]["ids"].append(eid)
    return out


def store_summary(con: sqlite3.Connection) -> dict:
    q = lambda sql: con.execute(sql).fetchone()[0]  # noqa: E731
    return {
        "runs": q("SELECT COUNT(*) FROM dv_runs"),
        "projects": q("SELECT COUNT(*) FROM dv_project_state"),
        "groups": q("SELECT COUNT(*) FROM dv_groups"),
        "members": q("SELECT COUNT(*) FROM dv_members"),
        "entries": q("SELECT COUNT(*) FROM dv_entries"),
        "latest_run": con.execute("SELECT run_id FROM dv_runs ORDER BY finished_at DESC LIMIT 1")
                       .fetchone(),
        "last_max_by_project": project_last_max(con),
    }


def record_run(con: sqlite3.Connection, report: Mapping[str, Any]) -> None:
    con.execute(
        "INSERT OR REPLACE INTO dv_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (report["run_id"], report["started_at"], report["finished_at"], report["mode"],
         report["model"], report["source"]["path"], report["source"]["rows_before"],
         report["integrity"]["source_digest_before"], report["sends_total"], report["status"],
         report["census"]["totals"].get("char_saving_fraction"),
         json.dumps({"config": report.get("config"), "usage": report.get("usage"),
                     "integrity": report.get("integrity")}, ensure_ascii=False)))


def upsert_entries(con: sqlite3.Connection, entries_by_project: Mapping[str, Sequence[Any]]) -> None:
    for rows in entries_by_project.values():
        for e in rows:
            con.execute(
                "INSERT OR IGNORE INTO dv_entries VALUES (?,?,?,?,?,?,?,?,?,?)",
                (e["id"], e["project_id"], e["project"], e["text"], e["context"],
                 e["source"], e["occurred_at"], e["created_at"], e["status"],
                 e["supersedes_id"]))
    con.commit()


def replace_project_groups(con: sqlite3.Connection, run_id: str, project_id: str,
                           project: str, groups: Sequence[Mapping[str, Any]]) -> int:
    old = [r[0] for r in con.execute(
        "SELECT group_key FROM dv_groups WHERE project_id=?", (project_id,))]
    if old:
        con.executemany("DELETE FROM dv_members WHERE group_key=?", [(k,) for k in old])
        con.executemany("DELETE FROM dv_groups WHERE group_key=?", [(k,) for k in old])
    for i, g in enumerate(groups):
        key = f"{run_id}:{project_id[:8]}-g{i:04d}"
        con.execute(
            "INSERT INTO dv_groups VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (key, run_id, project_id, project, g["claim"], g["state"], g["relation"],
             json.dumps(g["flags"], ensure_ascii=False), g.get("flag_reason"), g.get("quote"),
             None if g.get("quote_literal") is None else int(bool(g["quote_literal"])),
             g["confidence"], len(g["ids"])))
        con.executemany("INSERT INTO dv_members VALUES (?,?)",
                        [(key, eid) for eid in g["ids"]])
    return len(groups)


def update_project_state(con: sqlite3.Connection, project_id: str, project: str,
                         last_max_entry_id: int, run_id: str) -> None:
    con.execute(
        "INSERT INTO dv_project_state VALUES (?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
        "project=excluded.project, last_max_entry_id=excluded.last_max_entry_id, "
        "last_run_id=excluded.last_run_id, updated_at=excluded.updated_at",
        (project_id, project, int(last_max_entry_id), run_id,
         datetime.now().isoformat(timespec="seconds")))


def persist_report(con: sqlite3.Connection, report: Mapping[str, Any],
                   entries_by_project: Mapping[str, Sequence[Any]]) -> dict:
    """把一次 run 的结果写入持久库（单事务内替换各项目旧组）。"""
    run_id = report["run_id"]
    record_run(con, report)
    upsert_entries(con, entries_by_project)
    written = 0
    for pid, rows in entries_by_project.items():
        if pid not in report["_project_groups"]:
            continue
        project = rows[0]["project"]
        n = replace_project_groups(con, run_id, pid, project, report["_project_groups"][pid])
        update_project_state(con, pid, project, max(int(e["id"]) for e in rows), run_id)
        con.execute(
            "INSERT OR REPLACE INTO dv_run_projects VALUES (?,?,?,?,?,?,?,?)",
            (run_id, pid, project, len(rows), int(report.get("projects", {}).get(pid, {})
                                                  .get("n_batches", 0) or 0),
             int(report.get("projects", {}).get(pid, {}).get("sends", 0) or 0),
             1 if report.get("projects", {}).get(pid, {}).get("reconciled") else 0,
             datetime.now().isoformat(timespec="seconds")))
        written += n
    con.commit()
    return {"run_id": run_id, "projects_written": len(entries_by_project),
            "groups_written": written}


def import_run_dir(con: sqlite3.Connection, run_dir: Path) -> dict:
    """把一次已完成 run 的 temp 派生库搬进持久库（不再调用模型）。"""
    run_dir = Path(run_dir)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    src_path = run_dir / "derived_view.sqlite3"
    src = sqlite3.connect(f"file:{src_path.as_posix()}?mode=ro", uri=True)
    src.execute("PRAGMA query_only=1")
    src.row_factory = sqlite3.Row
    entries: dict[str, list[dict]] = {}
    for r in src.execute("SELECT * FROM dv_entries ORDER BY entry_id"):
        entries.setdefault(r["project_id"], []).append({
            "id": r["entry_id"], "project_id": r["project_id"], "project": r["project"],
            "text": r["text"], "context": r["context"], "source": r["source"],
            "occurred_at": r["occurred_at"], "created_at": r["created_at"],
            "status": r["status"], "supersedes_id": r["supersedes_id"]})
    groups: dict[str, list[dict]] = {}
    for r in src.execute("SELECT * FROM dv_groups ORDER BY group_key"):
        groups.setdefault(r["project_id"], []).append({
            "claim": r["claim"], "state": r["state"], "relation": r["relation"],
            "flags": json.loads(r["flags"] or "[]"), "flag_reason": r["flag_reason"],
            "quote": r["quote"],
            "quote_literal": None if r["quote_literal"] is None else bool(r["quote_literal"]),
            "confidence": r["confidence"],
            "ids": [m[0] for m in src.execute(
                "SELECT entry_id FROM dv_members WHERE group_key=? ORDER BY entry_id",
                (r["group_key"],))]})
    src.close()
    report = {
        "run_id": manifest["run_id"], "started_at": manifest["started_at"],
        "finished_at": manifest["finished_at"], "mode": manifest["mode"],
        "model": manifest["model"], "sends_total": manifest["sends_total"],
        "status": manifest["status"], "source": manifest["source"],
        "integrity": manifest["integrity"], "census": manifest["census"],
        "projects": manifest.get("projects", {}), "_project_groups": groups,
    }
    out = persist_report(con, report, entries)
    out["imported_from"] = str(run_dir)
    return out