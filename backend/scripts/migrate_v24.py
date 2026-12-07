"""v2.4 DB migration: add iteration optimization fields."""
import sqlite3
import sys

def migrate(db_path: str):
    print(f"Migrating {db_path}...")
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    # app_specs 新字段
    cursor.execute("PRAGMA table_info(app_specs)")
    columns = [row[1] for row in cursor.fetchall()]

    # DDL 不支持参数绑定，列名/类型是常量 → 逐列字面量 SQL
    if "attempt_count" not in columns:
        cursor.execute("ALTER TABLE app_specs ADD COLUMN attempt_count INTEGER DEFAULT 1")
        print("  + attempt_count")
    else:
        print("  = attempt_count (exists)")

    if "attempt_history" not in columns:
        cursor.execute("ALTER TABLE app_specs ADD COLUMN attempt_history TEXT DEFAULT '[]'")
        print("  + attempt_history")
    else:
        print("  = attempt_history (exists)")

    if "search_engine_used" not in columns:
        cursor.execute("ALTER TABLE app_specs ADD COLUMN search_engine_used VARCHAR(20) DEFAULT 'github'")
        print("  + search_engine_used")
    else:
        print("  = search_engine_used (exists)")

    if "improvement_notes" not in columns:
        cursor.execute("ALTER TABLE app_specs ADD COLUMN improvement_notes TEXT DEFAULT ''")
        print("  + improvement_notes")
    else:
        print("  = improvement_notes (exists)")

    # schedule_config 新字段
    cursor.execute("PRAGMA table_info(schedule_config)")
    sc_columns = [row[1] for row in cursor.fetchall()]

    if "search_engines" not in sc_columns:
        cursor.execute("ALTER TABLE schedule_config ADD COLUMN search_engines TEXT DEFAULT '[]'")
        print("  + search_engines")
    else:
        print("  = search_engines (exists)")

    conn.commit()
    conn.close()
    print(f"Done: {db_path}")


if __name__ == "__main__":
    dbs = sys.argv[1:] if len(sys.argv) > 1 else ["backend/tridea.db", "tridea.db"]
    for db in dbs:
        try:
            migrate(db)
        except Exception as e:
            print(f"  ERROR: {e}")
