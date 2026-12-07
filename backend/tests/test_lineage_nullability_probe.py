'''E86/卡 01b5ba75：lineage 字段可空性的**可复现判据**（前端类型要对齐的是哪一侧）。

背景：前端 api.ts 的 LineageNode 有 4 个字段声明为 `| null`，后端 SQLAlchemy 模型写的是
nullable=False。但"后端实际"有两个来源，而它们**不一致**（本用例实测出来）：
  · **新建库**（`init_db()` 走 `Base.metadata.create_all`）⇒ 模型声明生效，那几列是 NOT NULL；
  · **既有生产库**（当年是 `ALTER TABLE ADD COLUMN` 补的列，见 `database.py:151` 的迁移表）
    ⇒ DDL 里那几列 **nullable**（`pragma table_info` 实测 notnull=0）。

⇒ 这条差异本身已按纪律另行立卡（schema 漂移），**本用例只钉新建库这一侧** ——
因为它是确定性的、可离线复跑的，而"生产库能不能塞进 NULL"取决于历史建表路径、
不该拿来做前端类型的判据。前端类型对齐**模型声明的契约**（= 新建库的真实约束）。
'''
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(BACKEND_ROOT))

# 模型声明 NOT NULL（前端**不该**写 `| null`）
EXPECTED_NOT_NULL = {
    "id", "node_type", "note", "actor", "created_at",
    "title", "branch_label", "depth", "is_mainline", "status",
}
# 真可空（前端**必须**写 `| null`，否则会掩盖"无关联"与"空串"的区别）
# ⚠️ `merged_from` 不在这两组里：新建库里它是 **NOT NULL**（模型 `mapped_column(JsonList, default=list)`
# 没写 nullable=False，但 SQLAlchemy 对带 default 的非 Optional 映射列默认建 NOT NULL），
# 而**生产库那个列是 ALTER TABLE 补的、可空**（`database.py:151`）⇒ 这条"新库 vs 老库"的差异
# 已按纪律另行立卡，不在本契约里假装统一（详见文件头注释）。
EXPECTED_NULLABLE = {"source_ref", "project_id", "root_id", "parent_id"}


def _fresh_db_pragma() -> dict[str, int]:
    """建一个全新库（走 init_db），读 lineage_nodes 的 notnull 标记。"""
    script = (
        "import asyncio, sys\n"
        "sys.path.insert(0, r'" + str(BACKEND_ROOT) + "')\n"
        "import app.models\n"
        "from app.database import init_db\n"
        "async def main():\n"
        "    await init_db()\n"
        "asyncio.run(main())\n"
        "print('__SUBPROC_OK__')\n"   # E83 哨兵：body 必须真跑完
    )
    with tempfile.TemporaryDirectory() as tmp:
        dbfile = Path(tmp) / "fresh.db"
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(dbfile)
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        proc = subprocess.run([PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
                              text=True, capture_output=True, check=False)
        assert_ok(proc)
        assert dbfile.exists(), f"init_db 没建出库：{dbfile}"
        con = sqlite3.connect(dbfile)
        try:
            return {name: notnull for _cid, name, _t, notnull, _d, _pk
                    in con.execute("pragma table_info(lineage_nodes)")}
        finally:
            con.close()


def test_fresh_schema_nullability_matches_model_declarations():
    '''新建库的 lineage_nodes 可空性 == 模型声明（前端类型的判据来源）。'''
    notnull = _fresh_db_pragma()
    assert notnull, "lineage_nodes 表不存在或没有列"

    wrong = sorted(c for c in EXPECTED_NOT_NULL if not notnull.get(c))
    assert not wrong, f"这些列在新建库里竟然是可空的：{wrong}（与模型 nullable=False 不符）"

    wrongly_not_null = sorted(c for c in EXPECTED_NULLABLE if notnull.get(c))
    assert not wrongly_not_null, (
        f"这些列在新建库里是 NOT NULL，但业务上必须可空（无关联 ≠ 空串）：{wrongly_not_null}"
    )


def test_frontend_lineage_node_types_match_that_contract():
    '''前端 LineageNode 的可空声明与上面的契约逐字段对齐（改单侧即红）。'''
    import re

    api_ts = (BACKEND_ROOT.parent / "frontend" / "src" / "services" / "api.ts").read_text(encoding="utf-8")
    m = re.search(r"export interface LineageNode \{([^}]*)\}", api_ts)
    assert m, "api.ts 里找不到 LineageNode 接口"
    body = m.group(1)

    declared: dict[str, str] = {}
    for line in body.splitlines():
        mm = re.match(r"\s*(\w+)\s*:\s*([^/]+?)\s*(?://.*)?$", line)
        if mm:
            declared[mm.group(1)] = mm.group(2).strip()

    missing = sorted(EXPECTED_NOT_NULL - set(declared))
    assert not missing, f"前端缺字段：{missing}"

    bad = []
    for f in sorted(EXPECTED_NOT_NULL):
        if "null" in declared[f]:
            bad.append(f"{f}: {declared[f]}  ← 该字段非空，写 | null 会让 `?? x` 变成死分支")
    assert not bad, "前端把非空字段声明成可空：\n  " + "\n  ".join(bad)

    for f in sorted(EXPECTED_NULLABLE & set(declared)):
        assert "null" in declared[f], (
            f"{f} 后端可空（无关联是真实状态），前端却声明成非空：{declared[f]} —— 会掩盖空值"
        )
