"""v1.0 迁移: 为 notes 表新增 kind / status 两列（WS-T1 · 候选 G「issues 由 tridea 自己管」）

## 为什么需要这两列

候选 G（不改 schema）的第七轮实测反例：note 的 tags 空数组率 **67/81**、
带 `issue` 标签 1 条 ⇒ 「记得打 tag」这个纪律在本机执行率 13.6%，
issue 的**身份与状态**因此大面积丢失。老板 2026-10-21 拍板：
**issues 由 tridea 自己管**（一次 `note add` 搞定，不需要额外的系统调用）。

于是把两件事从「正文约定」搬进**列**：
  · `kind`   —— 这条 note 是不是 issue（`note` | `issue`）。让 issue 从"
                  猜正文/撞 tag"变成**等值筛选**。
  · `status` —— issue 的生命周期（`open` | `working` | `fixed` | `wontfix`）。
                 让状态从"藏在正文里的状态行"变成**可枚举字段**。
                 普通 note 恒为 NULL（它没有生命周期）。

## 三条硬纪律（Lead task-9 点名，别改）

1. **DEFAULT 必须写进 DDL** —— SQLAlchemy 的 `default=` 只对**新 INSERT** 生效，
   不进 schema；存量行永远 NULL。所以 DDL 里显式写 `DEFAULT 'note'`
   （`add_app_spec_thread_fields.py:47` 那种无 DEFAULT 的写法就是反例：
    加完列、存量全 NULL、列静默空转）。
2. **路径用绝对形态，不照抄 `DB_PATHS=["tridea.db","backend/tridea.db"]`
   的 CWD 相对写法** —— 那会在"本地 8 月旧库（26 行）"上验证通过，
   而**生产库是容器 `/data/tridea.db`（81 行 / 8.4MB）** ⇒ 假绿。
   本脚本默认打**容器库**；要迁本地库必须显式给路径（no accidental default）。
3. **不用触发器** —— `INSERT OR IGNORE` 会把 `RAISE(ABORT)` 变成**静默丢数据**；
   约束走应用层（`schemas/note.py`）+ 守卫查询（见 `--verify`）。

## 语义

· `status` 非空 ⇒ `kind` 必须是 `issue`（普通 note 没有生命周期）：
  应用层 422 + 守卫查询 `SELECT COUNT(*) FROM notes WHERE status IS NOT NULL AND kind<>'issue'` = 0。
· `kind=issue` ⇒ `project_id` 必填（否则「按项目回看累计」永远不成立 —— 老板原始诉求）。
· **不回填存量**：存量 note 全部吃 `kind='note'` / `status=NULL` 默认值
  （软删行同样吃默认值 —— ALTER TABLE ADD COLUMN 对全表统一生效，不区分 is_active）。

## 用法

    # 容器库（默认，生产）
    docker exec -i tridea python - < backend/migrations/add_note_kind_status.py
    # 或显式指定（本地/任意库）
    python -m migrations.add_note_kind_status --db X:/Workspace/tridea/backend/tridea.db
    # dry-run：只打印将执行的 DDL，**不写库**
    python -m migrations.add_note_kind_status --db <path> --dry-run

幂等：先 `PRAGMA table_info` 判列是否存在；重复运行只打印 [ok] 不 ALTER。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

#: 容器内生产库（Lead 指定：本地 backend/tridea.db 是 8 月旧库，默认不许打它）
DEFAULT_CONTAINER_DB = "/data/tridea.db"
TABLE = "notes"

#: 新增列（顺序即 DDL 顺序）。⚠️ type/default 必须与 `app/models/note.py` 逐字一致 ——
#: 两处漂移的形态：模型说 default 而 DDL 没有 ⇒ 存量 NULL、列静默空转。
COLUMNS: tuple[tuple[str, str], ...] = (
    ("kind", "VARCHAR(16) DEFAULT 'note'"),
    ("status", "VARCHAR(16)"),
)


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """表的列名集合（pragma 表值函数，参数绑定 ⇒ 不拼 SQL）。"""
    cur = conn.execute("SELECT name FROM pragma_table_info(?)", (table,))
    return {row[0] for row in cur.fetchall()}


def migrate(db_path: str, *, dry_run: bool = False) -> int:
    """跑迁移。返回退出码（0 = 已就绪 / 无需改动）。"""
    p = Path(db_path)
    if not p.exists():
        print(f"[err] 库文件不存在：{db_path}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(str(p))
    try:
        before_cols = table_columns(conn, TABLE)
        before_rows = conn.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        missing = [(name, ddl) for name, ddl in COLUMNS if name not in before_cols]
        print(f"[db] {db_path}｜{TABLE} 现有 {len(before_cols)} 列 / {before_rows} 行")

        if not missing:
            print(f"[ok] {db_path}: kind/status 已存在，无需迁移（幂等）")
        else:
            for name, ddl in missing:
                sql = f"ALTER TABLE {TABLE} ADD COLUMN {name} {ddl}"
                if dry_run:
                    print(f"[dry-run] 将执行：{sql}")
                else:
                    conn.execute(sql)
                    print(f"[add] {db_path}: + {sql}")
            if not dry_run:
                conn.commit()

        after_cols = table_columns(conn, TABLE)
        after_rows = conn.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        print(f"[after] {db_path}｜{TABLE} 现有 {len(after_cols)} 列 / {after_rows} 行")
        if after_rows != before_rows:
            print(f"[err] 行数变了（{before_rows} → {after_rows}）：迁移不许动数据", file=sys.stderr)
            return 1
        for name, _ddl in COLUMNS:
            if name not in after_cols:
                print(f"[err] 列 {name} 仍未就绪", file=sys.stderr)
                return 1
        print(f"[done] {db_path}（{'dry-run，未写库' if dry_run else '已写库'}）")
        return 0
    finally:
        conn.close()


def verify(db_path: str) -> int:
    """守卫查询（不写库）：违反契约的行必须为 0。"""
    conn = sqlite3.connect(str(db_path))
    try:
        cols = table_columns(conn, TABLE)
        for name, _ddl in COLUMNS:
            if name not in cols:
                print(f"[err] 列 {name} 不存在，先跑迁移", file=sys.stderr)
                return 2
        bad_status = conn.execute(
            "SELECT COUNT(*) FROM notes WHERE status IS NOT NULL AND kind<>'issue'"
        ).fetchone()[0]
        bad_issue = conn.execute(
            "SELECT COUNT(*) FROM notes WHERE kind='issue' AND project_id IS NULL"
        ).fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
        by_kind = dict(conn.execute(
            "SELECT kind, COUNT(*) FROM notes GROUP BY kind").fetchall())
        by_status = dict(conn.execute(
            "SELECT status, COUNT(*) FROM notes GROUP BY status").fetchall())
        print(f"[verify] {db_path}")
        print(f"  ① status 非空但 kind<>'issue' 的行数 = {bad_status}（契约要求 0）")
        print(f"  ② kind='issue' 但 project_id 为空的行数 = {bad_issue}（契约要求 0）")
        print(f"  ③ kind 分布 = {by_kind}")
        print(f"  ④ status 分布 = {by_status}")
        print(f"  ⑤ notes 总行数 = {total}")
        ok = bad_status == 0 and bad_issue == 0
        print(f"[verify] 结论：{'PASS ✓' if ok else 'FAIL ✗'}")
        return 0 if ok else 1
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="notes 表加 kind/status 两列（幂等；默认容器库）")
    ap.add_argument("--db", default=DEFAULT_CONTAINER_DB,
                    help=f"库路径（默认 {DEFAULT_CONTAINER_DB} = 容器生产库）")
    ap.add_argument("--dry-run", action="store_true", help="只打印将执行的 DDL，不写库")
    ap.add_argument("--verify", action="store_true", help="只跑守卫查询，不迁移")
    args = ap.parse_args(argv)

    if args.verify:
        return verify(args.db)
    return migrate(args.db, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
