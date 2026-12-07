"""
v2.5 迁移: 为 app_specs 表新增用户输入持久化 + 会话续写字段

新增列:
  - user_prompt      TEXT         DEFAULT ''
  - thread_id        VARCHAR(36)  DEFAULT ''
  - parent_spec_id   VARCHAR(36)  NULL

幂等: 重复运行不会报错(先 PRAGMA 检查列是否存在)。

用法:
    cd backend && python -m migrations.add_app_spec_thread_fields
"""
import sqlite3
import sys
from pathlib import Path

DB_PATHS = ["tridea.db", "backend/tridea.db"]  # 覆盖不同启动目录


def migrate(db_path: str) -> None:
    if not Path(db_path).exists():
        print(f"[skip] {db_path} 不存在")
        return

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("PRAGMA table_info(app_specs)")
    existing = {row[1] for row in cursor.fetchall()}

    # DDL 不支持参数绑定，列名/类型是本文件常量 → 逐列字面量 SQL
    if "user_prompt" in existing:
        print(f"[ok] {db_path}: user_prompt 已存在")
    else:
        cursor.execute("ALTER TABLE app_specs ADD COLUMN user_prompt TEXT DEFAULT ''")
        print(f"[add] {db_path}: + user_prompt")

    if "thread_id" in existing:
        print(f"[ok] {db_path}: thread_id 已存在")
    else:
        cursor.execute("ALTER TABLE app_specs ADD COLUMN thread_id VARCHAR(36) DEFAULT ''")
        print(f"[add] {db_path}: + thread_id")

    if "parent_spec_id" in existing:
        print(f"[ok] {db_path}: parent_spec_id 已存在")
    else:
        cursor.execute("ALTER TABLE app_specs ADD COLUMN parent_spec_id VARCHAR(36)")
        print(f"[add] {db_path}: + parent_spec_id")

    conn.commit()
    conn.close()
    print(f"[done] {db_path}")


if __name__ == "__main__":
    for p in DB_PATHS:
        try:
            migrate(p)
        except Exception as e:
            print(f"[err] {p}: {e}", file=sys.stderr)
