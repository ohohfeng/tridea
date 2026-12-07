"""
v2.6 迁移: 为 app_specs 表新增 role 字段

新增列:
  - role             VARCHAR(50)  DEFAULT 'architect'

幂等: 重复运行不会报错(先 PRAGMA 检查列是否存在)。
"""

import sqlite3
import os


DB_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "tridea.db")
TABLE = "app_specs"
COLUMN = "role"


def column_exists(cursor: sqlite3.Cursor, table: str, column: str) -> bool:
    # 表值 pragma 函数支持参数绑定，避免拼接 SQL（SQLite >= 3.16）
    cursor.execute("SELECT 1 FROM pragma_table_info(?) WHERE name = ?", (table, column))
    return cursor.fetchone() is not None


def migrate():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    if column_exists(cursor, TABLE, COLUMN):
        print(f"✅ 列 '{COLUMN}' 已存在,跳过迁移。")
    else:
        # 表名/列名是本文件常量，直接写字面量 SQL（DDL 不支持参数绑定）
        cursor.execute(
            "ALTER TABLE app_specs ADD COLUMN role VARCHAR(50) DEFAULT 'architect'"
        )
        conn.commit()
        print(f"✅ 迁移完成: 已添加列 '{COLUMN}'。")

    # 验证
    cursor.execute("SELECT name FROM pragma_table_info(?)", (TABLE,))
    cols = [row[0] for row in cursor.fetchall()]
    print(f"📋 {TABLE} 表字段: {cols}")

    conn.close()


if __name__ == "__main__":
    migrate()
