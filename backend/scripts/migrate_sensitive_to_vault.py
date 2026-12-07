"""敏感项目数据迁移：主库 ↔ 独立 vault 库（项目级规则：name/slug 含 ``2api``）。

需求来源
--------
R-20261122-04（用户原话：「迁移应该只是迁移tridea上面的数据吧，不是搬本地软件吧，
别导致容器不能用就行。执行吧。」）+ 方案 B 设计文档
``docs/plans/2026-11-22_tridea-sensitive-vault.md``。任务卡 `task-3`。

**阶段 4 反向迁移**（用户裁决 R-20261122-06/07 把隔离改为「同一实例内按身份隔离」后）：
vault 不再需要独立实例，数据要迁回主库并标记 `projects.sensitive=1`；见 ``--reverse``。
任务卡 `task-21`。

两种方向
--------
- **正向（默认）**：主库 → vault。把「敏感项目」整棵子树（projects / tasks / notes /
  requirement_entries / insights / lineage / activity …）从主库**复制进 vault 库**，
  再**从主库删除**这些行；普通项目的数据逐表一行不动；本机文件索引（file_entries /
  file_locations / file_fts*）既不迁也不删。
- **反向（``--reverse``）**：vault → 主库。把 vault 中的敏感项目子树**插入主库**
  （单事务、父先子后、主键相同则跳过），然后把迁回项目 **`projects.sensitive` 置 1**；
  全部校验通过后可选 ``--purge-vault`` 删除 vault 中已迁回的行（默认关 = vault 暂留作回滚）。
  反向不碰 file_entries/file_locations、不改 schema、不删本地文件。

安全契约（这是删数据的脚本，改之前先读完）
------------------------------------------
1. **默认 dry-run，绝对只读**：两个库都用 ``file:...?mode=ro`` 打开并叠加
   ``PRAGMA query_only=ON``；不建目录、不写文件、不碰库。``--apply`` 必须显式给。
2. **apply 前先备份**：用 ``sqlite3.Connection.backup()``（在线备份 API）把主库
   整库备份到 ``<backup-root>\\tridea-vault-migration-<UTC ts>\\main-before.db``，
   并校验「备份能打开 + ``PRAGMA integrity_check`` == ok + ``page_count`` 与源库
   一致」；任何一项不满足 ⇒ 中止，**不做任何删除**。vault 同时留
   ``vault-before.db``（回滚用），失败也保留。
3. **先 vault 后主库**：先把敏感子树写进 vault（单事务），确认提交成功后，
   才在主库里删。顺序：备份 → 静止性校验 → 写 vault → 删主库 → 复核。
4. **结构来自库**：表清单取 ``PRAGMA table_list``；外键依赖取
   ``PRAGMA foreign_key_list``；删除顺序按 FK 依赖**反序（叶子先删）**，不硬编码
   表名顺序。唯一硬编码的是「不迁表」名单（见 ``EXCLUDED_TABLE_NAMES`` /
   ``EXCLUDED_TABLE_PREFIXES``）。
5. **引用选择也是结构化的**（不按表名写死）：
   - 种子：任何表里列名形如 ``project_id`` / ``*_project_id`` /
     ``*_project_ids``（JSON 数组）且命中敏感项目 id 的行；
   - 向下闭包：任何字符串 ``*_id`` 列或 JSON ``*_ids`` 数组引用了已选中行 id 的行
     （id 是 UUID，跨表唯一，所以「全局 id 集合」匹配是安全的）；声明式外键
     另外补一遍（整数主键的引用只走外键）。
   - vault 复制再做**父行闭包**：选中行声明式外键指向的父行若不在选中集合（例如
     ``requirement_derivation_runs`` 这种无项目归属的父行），一并复制，保证 vault
     里的引用完整性；这类「非项目绑定的父行」会单独计数上报。
6. **触发器**：``requirement_entries`` 有 append-only 触发器（DELETE 一律 ABORT）。
   删主库时在**同一个事务**里临时 DROP 这些触发器，删完按 ``sqlite_master`` 里
   捕获的原 DDL 原样重建；事务提交后 schema 指纹（sqlite_master 全量 SQL）与备份
   逐字相同，脚本内断言。这不是改 schema；失败即整体回滚。
7. **FTS 不残留敏感词**：``requirement_entries_fts`` 是 external-content FTS5 表，
   删除业务行后对其执行 FTS5 ``rebuild``，再跑 FTS5 ``integrity-check`` 断言索引
   与内容表一致；触发器随后恢复。不对主库做 VACUUM / REINDEX。
8. **不迁表**：``file_entries`` / ``file_locations`` / ``file_fts*`` /
   ``sqlite_*`` / ``schema_migrations`` —— 这两张表/虚表**不读不写**（vault 保持
   自己的现状），不改列、不删本地文件、不移动任何仓库/软件。
9. **幂等**：主库已无敏感项目 ⇒ 输出 ``nothing to migrate``、退出码 0、两库零写；
   vault 里同主键行已存在 ⇒ 跳过并计入 ``skipped_existing``，绝不重复插入。
10. **失败处理**：每一步各自事务；失败回滚该步、保留备份、非零退出，并打印
    「已做 / 未做」步骤清单。

为何选「把敏感子树写进空 vault」而不是「整库复制主库快照再删掉非敏感行」
----------------------------------------------------------------------
两个选项都符合卡片，选前者（更安全且可解释）：

- 整库复制会把主库的 ``file_entries`` / ``file_locations`` / ``schedule_config`` /
  ``jobs`` / ``writer_lease`` 等**全局/本机状态**一起带进 vault，既违反「本机
  文件索引不迁」，也可能让 vault 继承主库的运行时状态（例如未完成的 job），弄坏
  实例；
- 「只 INSERT 选中行」不覆盖 vault 自己的库文件，vault 的 schema_migrations、
  空文件索引、默认设置全部保持原样；且天然幂等（按主键跳过已存在行），失败回滚
  只影响本批 INSERT；
- 不迁表（file_entries 等）因此天然「不碰」——脚本只对**选中行**做 SELECT/
  INSERT/DELETE，从未打开这些表的行。

已知残余（会写进报告的 ``residuals``，不假装不存在）
---------------------------------------------------
- 只做**项目级**规则。未被项目绑定（``project_id IS NULL``）的纸条/任务/活动行
  不迁、不删，留在主库；内容级敏感需要后续人工点名（见设计 §8.1 第 2 层）。
- 无声明式外键、也不符合 ``*_id`` 命名约定的自由文本引用（例如
  ``tasks.depends_on``）不参与选择；跨项目共享的 activity 行（``task_id IS NULL``）
  无法归属，留在主库。
- activity 行只在 ``activity_log.task_id`` 指向被迁移任务时才随迁（名字约定 +
  索引匹配），项目级无 task 的 activity 行不迁。

## 反向模式安全契约（``--reverse``，阶段 4；改之前先读完）
- 默认 dry-run 只读：两库都 ``mode=ro`` + ``PRAGMA query_only=ON``；不建目录、不写文件。
  报告逐表「vault 行数 / 待插入 / 主库已有同主键（内容相同）/ 内容冲突」、vault 非敏感
  项目数（应为 0）、两库 ``schema_migrations`` 版本。
- **冲突分两类**：同主键且**内容逐列相同** ⇒ 跳过并计数（幂等）；同主键但**内容不同** ⇒
  **阻断**（不静默跳过）。理由：静默跳过 + ``--purge-vault`` = 把 vault 里那份差异数据删掉。
- ``--apply`` 前先备份**主库 + vault**（在线备份 API + ``integrity_check`` + ``page_count``
  校验），失败即中止；备份目录与正向共用 ``tridea-vault-migration-<UTC ts>`` 命名。
- 插入主库**单事务**：父行先插、子行后插（复用 FK 拓扑，方向反过来）；插入前后摘除/原样
  恢复触发器；``requirement_entries_fts`` 等 external-content FTS 做 ``rebuild`` +
  ``integrity-check``；同一事务内把迁回项目 ``projects.sensitive`` 置 1。
- 插入**不打开** ``PRAGMA foreign_keys``（与正向复制同理：源库可能存在迁移前就有的悬空
  引用），改为「父先子后 + ``foreign_key_check`` 增量为 0」机械校验；任何新增违规即回滚。
- 静止性：备份前开一条常驻只读连接，用 ``PRAGMA data_version`` + 逐表 ``count(*)`` 双路径，
  在 ``BEGIN IMMEDIATE`` 之后、任何写入之前复核；检测到外部提交即回滚（不写入任何行）。
- 复核：逐表 ``主库 before + inserted = after``；vault 每一行都已在主库且内容一致；
  ``sensitive=1`` 计数 = 迁回项目数；``integrity_check`` ok；schema/触发器指纹与备份逐字相同；
  ``file_entries`` / ``file_locations`` 计数与 id 指纹不变。
- ``--purge-vault``（默认关）只在**全部复核通过后**执行；删除前逐行用「主库存在同主键」兜底，
  不满足则留在 vault 并计数（``not_deleted_missing_in_main``）。purge 也是单事务 +
  触发器摘除/恢复 + FTS rebuild；**不删 vault 库文件**。
- 反向的 ``nothing to migrate`` = vault 里没有项目（或没有命中规则的项目且无非敏感项目）。

运行环境
--------
- 脚本只用 Python 标准库（sqlite3 / argparse / json），可直跑，也可
  ``python -m scripts.migrate_sensitive_to_vault``（backend 目录下）。
- 需要 **SQLite ≥ 3.37**（用 ``PRAGMA table_list`` 区分普通表 / 虚拟表 / 影子表；
  本机 Python 3.13 自带 3.50）与 **Python ≥ 3.10**（``X | None`` 类型语法）。
- **真正对生产库执行**：必须在「两个实例都停止」的窗口内跑（8010 / 8012 停掉，
  避免写入竞争与半读状态；脚本会做静止性校验并在检测到主库变化时中止）。先跑
  默认 dry-run，把 ``--json`` 报告交给 Lead/用户确认，再跑 ``--apply``。

用法 / 退出码
-------------
    # 默认 dry-run（只读），输出人读摘要
    python scripts/migrate_sensitive_to_vault.py

    # 机器可读报告（stdout 纯 JSON，进度走 stderr）
    python scripts/migrate_sensitive_to_vault.py --json --json-out plan.json

    # 显式 apply（默认路径就是生产主库/vault 库）
    python scripts/migrate_sensitive_to_vault.py --apply

    # 任意路径（测试/演练）
    python scripts/migrate_sensitive_to_vault.py --main-db X.db --vault-db Y.db \
        --backup-root Z --apply

    # 阶段 4 反向（vault → 主库 + projects.sensitive=1；默认 dry-run 只读）
    python scripts/migrate_sensitive_to_vault.py --reverse
    python scripts/migrate_sensitive_to_vault.py --reverse --apply
    # 复核全过后删掉 vault 里已迁回的行（默认关 = vault 暂留作回滚）
    python scripts/migrate_sensitive_to_vault.py --reverse --apply --purge-vault

退出码：``0`` 成功（含 nothing-to-migrate / dry-run 完成）｜``1`` apply 失败或
被阻断（已回滚，备份保留）｜``2`` 用法/IO/schema 错误。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import default_data_dir
from typing import Any, Iterable, Iterator, Sequence

# ── 默认值（真实库；测试只会用 --main-db/--vault-db/--backup-root 指向临时路径）──
DEFAULT_MAIN_DB = Path(os.environ.get("TRIDEA_DB_PATH") or default_data_dir() / "tridea.db")
DEFAULT_VAULT_DB = default_data_dir() / "vault" / "tridea.db"
DEFAULT_BACKUP_ROOT = default_data_dir() / "backups"

# 项目级敏感规则：projects.name / projects.slug 含该子串（不区分大小写）
SENSITIVE_PROJECT_PATTERN = "2api"

# 「不迁表」名单 —— 卡片明确允许的唯一硬编码表清单（别再加别的表名）。
EXCLUDED_TABLE_NAMES = frozenset({"file_entries", "file_locations", "schema_migrations"})
EXCLUDED_TABLE_PREFIXES = ("file_fts", "sqlite_")

CHUNK_SIZE = 400          # SQL IN (...) 参数上限内的一批
MAX_CLOSURE_ROUNDS = 64   # 闭包轮次保险丝（正常 3~6 轮；超过说明数据/代码异常）

# 反向迁移**有意改写**的列：vault 里是 0、迁回主库后置 1。内容冲突比较时忽略它们，
# 否则「重复 apply」会把上一次自己的写入判成冲突（阻断项）。
MANAGED_COLUMNS = frozenset({"sensitive"})

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2


class MigrationError(RuntimeError):
    """可预期的失败：带退出码，main() 会转成「失败报告 + 非零退出」。"""

    def __init__(self, message: str, exit_code: int = EXIT_FAILED) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class UsageError(MigrationError):
    def __init__(self, message: str) -> None:
        super().__init__(message, EXIT_USAGE)


# ══════════════════════════════════════════════════════════════════════════════
# 小工具
# ══════════════════════════════════════════════════════════════════════════════

def _qi(name: str) -> str:
    """SQL 标识符引用。"""
    return '"' + str(name).replace('"', '""') + '"'


def _placeholders(n: int) -> str:
    return ",".join("?" * n)


def _chunked(items: Sequence[Any], size: int = CHUNK_SIZE) -> Iterator[Sequence[Any]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _sorted_values(values: Iterable[Any]) -> list[Any]:
    """稳定顺序（混合类型也不会 TypeError）。"""
    return sorted(values, key=lambda v: (type(v).__name__, v))


def _db_uri(path: Path, mode: str) -> str:
    """Windows 绝对路径 → SQLite URI（pathlib.as_uri() 的 file:/// 形态可用）。"""
    return f"{path.resolve().as_uri()}?mode={mode}"


def _connect_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(_db_uri(path, "ro"), uri=True)
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _connect_rw(path: Path) -> sqlite3.Connection:
    """必须已存在（mode=rw），且由调用方负责 BEGIN/COMMIT/ROLLBACK。"""
    conn = sqlite3.connect(_db_uri(path, "rw"), uri=True, isolation_level=None)
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _require_existing(path: Path, label: str) -> Path:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise UsageError(f"{label} 不存在或不是文件：{resolved}")
    return resolved


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _fingerprint_schema(conn: sqlite3.Connection) -> str:
    """schema 指纹：sqlite_master 全量 DDL 的 sha256（用来机械断言「schema 没改」）。"""
    h = hashlib.sha256()
    rows = conn.execute(
        "SELECT type, name, tbl_name, COALESCE(sql, '') FROM sqlite_master "
        "ORDER BY type, name, tbl_name"
    ).fetchall()
    for row in rows:
        h.update(repr(tuple(row)).encode("utf-8", "surrogatepass"))
    return h.hexdigest()


def _count_rows(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT count(*) FROM {_qi(table)}").fetchone()[0])


# ══════════════════════════════════════════════════════════════════════════════
# 库结构（表 / 列 / 主键 / 外键 —— 全部来自 PRAGMA，不猜）
# ══════════════════════════════════════════════════════════════════════════════

_TEXT_TYPE_TOKENS = ("CHAR", "TEXT", "CLOB", "UUID", "STRING", "VARCHAR")


def _is_text_type(decl_type: str | None) -> bool:
    d = (decl_type or "").upper()
    if not d:
        return True  # 未声明类型按文本处理（本库所有 *_id 列都有声明类型）
    if "INT" in d:
        return False
    return any(tok in d for tok in _TEXT_TYPE_TOKENS)


@dataclass
class Column:
    name: str
    decl_type: str
    notnull: bool
    pk_index: int  # 0 = 非主键；1..N = 主键顺序
    default_value: str | None = None  # PRAGMA table_info 的 dflt_value（反向 schema skew 检查用）


@dataclass
class ForeignKey:
    parent_table: str
    child_column: str
    parent_column: str


@dataclass
class Table:
    name: str
    columns: list[Column]
    pk_columns: list[str]
    rowid_ok: bool
    fks: list[ForeignKey] = field(default_factory=list)
    # 分类（load 完成后再填）
    project_columns: list[str] = field(default_factory=list)
    json_project_columns: list[str] = field(default_factory=list)
    ref_columns: list[str] = field(default_factory=list)       # 字符串 *_id（全局 id 匹配）
    json_ref_columns: list[str] = field(default_factory=list)  # JSON *_ids 数组
    string_key: str | None = None  # 单列、文本型主键 → 可作为「被引用 id」

    @property
    def column_names(self) -> list[str]:
        return [c.name for c in self.columns]

    @property
    def has_project_binding(self) -> bool:
        return bool(self.project_columns or self.json_project_columns)


@dataclass
class Schema:
    tables: dict[str, Table]
    # 表名 → {"reason": 不迁原因, "kind": "not_migrated" | "fts_index" | "internal"}
    excluded: dict[str, dict[str, str]]


def _load_table_columns(conn: sqlite3.Connection, name: str) -> list[Column]:
    cols: list[Column] = []
    for cid, cname, ctype, notnull, dflt, pk in conn.execute(
        f"PRAGMA table_info({_qi(name)})"
    ):
        cols.append(
            Column(
                name=cname,
                decl_type=ctype or "",
                notnull=bool(notnull),
                pk_index=int(pk),
                default_value=None if dflt is None else str(dflt),
            )
        )
    return cols


def load_schema(conn: sqlite3.Connection) -> Schema:
    """从库结构加载「可迁表」清单，并排除不迁表 / 虚拟表 / FTS 影子表。"""
    listed: list[tuple[str, str, int]] = []
    for schema_name, name, ttype, _ncol, without_rowid, _strict in conn.execute("PRAGMA table_list"):
        if schema_name != "main":
            continue
        listed.append((str(name), str(ttype), int(without_rowid)))

    tables: dict[str, Table] = {}
    excluded: dict[str, dict[str, str]] = {}
    raw_fks: dict[str, list[tuple[str, str, str]]] = {}

    for name, ttype, without_rowid in listed:
        lowered = name.lower()
        if ttype != "table":
            excluded[name] = {"reason": f"非普通表（{ttype}；FTS/影子表，不参与迁移）", "kind": "fts_index"}
            continue
        if name in EXCLUDED_TABLE_NAMES:
            excluded[name] = {"reason": "不迁表（卡片点名：本机文件索引/库自身记账，不读不写）", "kind": "not_migrated"}
            continue
        if lowered.startswith("file_fts"):
            excluded[name] = {"reason": "不迁表（前缀 file_fts*）", "kind": "fts_index"}
            continue
        if lowered.startswith("sqlite_"):
            excluded[name] = {"reason": "SQLite 内部表（sqlite_*）", "kind": "internal"}
            continue
        if without_rowid:
            # 本库当前没有；真出现就 fail-closed（脚本的 id 集合算法依赖 rowid）
            raise MigrationError(
                f"表 {name} 是 WITHOUT ROWID 表，当前迁移算法未覆盖；请人工处理后再跑。",
                EXIT_USAGE,
            )
        columns = _load_table_columns(conn, name)
        pk_columns = [c.name for c in sorted(columns, key=lambda c: c.pk_index) if c.pk_index > 0]
        table = Table(name=name, columns=columns, pk_columns=pk_columns, rowid_ok=True)
        raw_fks[name] = [
            (str(parent), str(from_col), str(to_col or ""))
            for _fkid, _seq, parent, from_col, to_col, *_rest in conn.execute(
                f"PRAGMA foreign_key_list({_qi(name)})"
            )
        ]
        tables[name] = table

    # 解析外键父列（PRAGMA 在父键为隐式主键时 to 列为空 → 用父表单列主键补）
    for name, table in tables.items():
        for parent, from_col, to_col in raw_fks.get(name, []):
            if not to_col:
                parent_table = tables.get(parent)
                if parent_table is None or len(parent_table.pk_columns) != 1:
                    raise MigrationError(
                        f"无法解析外键 {name}.{from_col} → {parent}：父表不在可迁表内或主键不唯一。",
                        EXIT_USAGE,
                    )
                to_col = parent_table.pk_columns[0]
            table.fks.append(ForeignKey(parent_table=parent, child_column=from_col, parent_column=to_col))

    for table in tables.values():
        _classify_table_columns(table)
    return Schema(tables=tables, excluded=excluded)


def _classify_table_columns(table: Table) -> None:
    """列语义：项目绑定列 / 字符串 id 引用列 / JSON ids 引用列。"""
    pk_names = set(table.pk_columns)
    project_scalar: list[str] = []
    project_json: list[str] = []
    ref_scalar: list[str] = []
    ref_json: list[str] = []
    string_key: str | None = None
    if len(table.pk_columns) == 1:
        pk_col = next(c for c in table.columns if c.name == table.pk_columns[0])
        if _is_text_type(pk_col.decl_type):
            string_key = pk_col.name

    for col in table.columns:
        lowered = col.name.lower()
        is_pk = col.name in pk_names
        if lowered.endswith("_project_ids"):
            # JSON 数组形式的项目绑定（例如 insights.related_project_ids）
            if not is_pk:
                project_json.append(col.name)
        elif lowered == "project_id" or lowered.endswith("_project_id"):
            # 主键列也可以是项目绑定（例如 requirement_derivation_project_state.project_id）
            project_scalar.append(col.name)
        elif lowered.endswith("_ids"):
            if not is_pk:
                ref_json.append(col.name)
        elif lowered.endswith("_id") and lowered != "id" and _is_text_type(col.decl_type):
            if not is_pk:
                ref_scalar.append(col.name)
    table.project_columns = project_scalar
    table.json_project_columns = project_json
    table.ref_columns = ref_scalar
    table.json_ref_columns = ref_json
    table.string_key = string_key


def _declared_edges(schema: Schema) -> list[tuple[str, str, str, str]]:
    """(child_table, parent_table, child_column, parent_column)，两端都在可迁表内。"""
    edges: list[tuple[str, str, str, str]] = []
    for table in schema.tables.values():
        for fk in table.fks:
            if fk.parent_table in schema.tables:
                edges.append((table.name, fk.parent_table, fk.child_column, fk.parent_column))
    return edges


# ══════════════════════════════════════════════════════════════════════════════
# 计划：命中项目 + 每表选中行 + 未绑定统计 + vault 复制集合
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class TablePlan:
    name: str
    total: int = 0
    selected: set[int] = field(default_factory=set)
    sensitive_bound: set[int] = field(default_factory=set)
    non_sensitive_bound: set[int] = field(default_factory=set)
    unbound_count: int = 0
    mixed_count: int = 0
    copy_rows: set[int] = field(default_factory=set)
    protected_hits: int = 0

    @property
    def copy_extra(self) -> set[int]:
        return self.copy_rows - self.selected


@dataclass
class Plan:
    schema: Schema
    sensitive: list[dict[str, str]]
    non_sensitive_project_count: int
    tables: dict[str, TablePlan]
    sensitive_ids: set[str]
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    reference_dependencies: list[dict[str, Any]] = field(default_factory=list)
    dangling_references: list[dict[str, Any]] = field(default_factory=list)

    @property
    def selected_total(self) -> int:
        return sum(len(t.selected) for t in self.tables.values())

    @property
    def copy_total(self) -> int:
        return sum(len(t.copy_rows) for t in self.tables.values())

    def table_report(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for name in sorted(self.tables):
            tp = self.tables[name]
            table = self.schema.tables[name]
            if name == "projects":
                category = "project_root"
            elif table.has_project_binding:
                category = "project_bound"
            elif tp.selected or tp.copy_rows:
                category = "reference"
            else:
                category = "global"
            item: dict[str, Any] = {
                "table": name,
                "category": category,
                "total_rows": tp.total,
                "sensitive_rows": len(tp.selected),
                "vault_copy_rows": len(tp.copy_rows),
                "vault_copy_extra_rows": len(tp.copy_extra),
            }
            if table.has_project_binding:
                item["non_sensitive_bound_rows"] = len(tp.non_sensitive_bound)
                item["unbound_rows"] = tp.unbound_count
                item["mixed_bound_rows"] = tp.mixed_count
            else:
                item["unlinked_rows"] = tp.total - len(tp.selected)
            rows.append(item)
        return rows

    @property
    def project_unbound_total(self) -> int:
        return sum(tp.unbound_count for tp in self.tables.values())


def find_sensitive_projects(conn: sqlite3.Connection) -> tuple[list[dict[str, str]], int]:
    """返回 (命中项目, 非命中项目数)。规则：name/slug 含 2api（不区分大小写）。"""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='projects'"
    ).fetchone():
        raise MigrationError("库中没有 projects 表，无法按项目规则迁移。", EXIT_USAGE)
    sensitive: list[dict[str, str]] = []
    others = 0
    needle = SENSITIVE_PROJECT_PATTERN.lower()
    for pid, name, slug in conn.execute("SELECT id, name, slug FROM projects"):
        name_s = "" if name is None else str(name)
        slug_s = "" if slug is None else str(slug)
        if needle in name_s.lower() or needle in slug_s.lower():
            sensitive.append({"id": str(pid), "name": name_s, "slug": slug_s})
        else:
            others += 1
    sensitive.sort(key=lambda p: (p["name"].lower(), p["id"]))
    return sensitive, others


def _selected_column_values(
    conn: sqlite3.Connection, table: Table, column: str, rowids: set[int]
) -> set[Any]:
    out: set[Any] = set()
    if not rowids:
        return out
    for chunk in _chunked(_sorted_values(rowids)):
        sql = (
            f"SELECT DISTINCT {_qi(column)} FROM {_qi(table.name)} "
            f"WHERE rowid IN ({_placeholders(len(chunk))})"
        )
        for (value,) in conn.execute(sql, chunk):
            if value is None or value == "":
                continue
            out.add(value)
    return out


def _rowids_in(conn: sqlite3.Connection, table: str, column: str, values: Iterable[Any]) -> set[int]:
    out: set[int] = set()
    values = [v for v in values if v is not None and v != ""]
    if not values:
        return out
    for chunk in _chunked(_sorted_values(values)):
        sql = f"SELECT rowid FROM {_qi(table)} WHERE {_qi(column)} IN ({_placeholders(len(chunk))})"
        out.update(int(r[0]) for r in conn.execute(sql, chunk))
    return out


def _json_contains_any(
    conn: sqlite3.Connection, table: str, column: str, values: Iterable[Any]
) -> set[int]:
    out: set[int] = set()
    values = [v for v in values if v is not None and v != ""]
    if not values:
        return out
    for chunk in _chunked(_sorted_values(values)):
        sql = (
            f"SELECT rowid FROM {_qi(table)} WHERE CASE WHEN json_valid({_qi(column)}) "
            f"THEN EXISTS (SELECT 1 FROM json_each({_qi(column)}) AS j "
            f"WHERE j.value IN ({_placeholders(len(chunk))})) ELSE 0 END"
        )
        out.update(int(r[0]) for r in conn.execute(sql, chunk))
    return out


def _parse_json_ids(raw: Any) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        return [str(v) for v in raw if v is not None and v != ""]
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if isinstance(parsed, list):
        return [str(v) for v in parsed if v is not None and v != ""]
    if isinstance(parsed, str) and parsed:
        return [parsed]
    return []


def _classify_project_rows(
    conn: sqlite3.Connection, table: Table, sensitive_ids: set[str], tp: TablePlan
) -> None:
    cols = table.project_columns + table.json_project_columns
    select_cols = ", ".join(_qi(c) for c in cols)
    sql = f"SELECT rowid, {select_cols} FROM {_qi(table.name)}"
    scalar_n = len(table.project_columns)
    for row in conn.execute(sql):
        rid = int(row[0])
        values: list[str] = []
        for idx, col in enumerate(cols, start=1):
            raw = row[idx]
            if idx <= scalar_n:
                if raw is not None and raw != "":
                    values.append(str(raw))
            else:
                values.extend(_parse_json_ids(raw))
        if not values:
            tp.unbound_count += 1
            continue
        matched = [v for v in values if v in sensitive_ids]
        if matched:
            tp.sensitive_bound.add(rid)
            if len(matched) != len(values):
                tp.mixed_count += 1
        else:
            tp.non_sensitive_bound.add(rid)


class _ValueCache:
    """按 (表, 列) 缓存「已选中行的列值」，随选中集合增长增量补齐。"""

    def __init__(self, conn: sqlite3.Connection, schema: Schema) -> None:
        self.conn = conn
        self.schema = schema
        self.values: dict[tuple[str, str], set[Any]] = {}
        self.fetched: dict[tuple[str, str], set[int]] = {}

    def update(self, table_name: str, column: str, rowids: set[int]) -> None:
        key = (table_name, column)
        fetched = self.fetched.setdefault(key, set())
        new_rows = rowids - fetched
        if not new_rows:
            return
        table = self.schema.tables[table_name]
        self.values.setdefault(key, set()).update(
            _selected_column_values(self.conn, table, column, new_rows)
        )
        fetched.update(new_rows)

    def get(self, table_name: str, column: str) -> set[Any]:
        return self.values.get((table_name, column), set())


def _expand_selection(
    conn: sqlite3.Connection, schema: Schema, plan_tables: dict[str, TablePlan]
) -> list[str]:
    """从敏感项目种子出发做向下闭包；返回 protected（明确非敏感绑定）命中描述。"""
    cache = _ValueCache(conn, schema)
    edges = _declared_edges(schema)
    protected = {name: tp.non_sensitive_bound for name, tp in plan_tables.items()}
    protected_hits: list[str] = []

    for _round in range(MAX_CLOSURE_ROUNDS):
        added: dict[str, set[int]] = {}
        dirty = {name for name, tp in plan_tables.items() if tp.selected}
        for name in dirty:
            tp = plan_tables[name]
            table = schema.tables[name]
            for col in table.pk_columns:
                cache.update(name, col, tp.selected)
            for col in table.ref_columns + table.project_columns + table.json_project_columns:
                cache.update(name, col, tp.selected)
            for fk in table.fks:
                cache.update(name, fk.child_column, tp.selected)

        # A) 声明式外键：父行选中 → 子行引用它
        for child_name, parent_name, child_col, parent_col in edges:
            if parent_name not in dirty:
                continue
            parent_values = cache.get(parent_name, parent_col)
            if not parent_values:
                continue
            added.setdefault(child_name, set()).update(
                _rowids_in(conn, child_name, child_col, parent_values)
            )

        # B) 全局字符串 id 引用（含 JSON *_ids；UUID 跨表唯一，安全）
        all_ids: set[Any] = set()
        for name, tp in plan_tables.items():
            key = schema.tables[name].string_key
            if key and tp.selected:
                all_ids |= cache.get(name, key)
        if all_ids:
            for name, table in schema.tables.items():
                if table.ref_columns:
                    for col in table.ref_columns:
                        added.setdefault(name, set()).update(
                            _rowids_in(conn, name, col, all_ids)
                        )
                if table.json_ref_columns:
                    for col in table.json_ref_columns:
                        added.setdefault(name, set()).update(
                            _json_contains_any(conn, name, col, all_ids)
                        )

        progressed = False
        for name, candidates in added.items():
            tp = plan_tables[name]
            candidates = candidates - tp.selected
            if not candidates:
                continue
            blocked = candidates & protected.get(name, set())
            if blocked:
                tp.protected_hits += len(blocked)
                candidates = candidates - blocked
            if candidates:
                tp.selected |= candidates
                progressed = True

        if not progressed:
            return protected_hits

    raise MigrationError(
        f"引用闭包超过 {MAX_CLOSURE_ROUNDS} 轮仍未收敛，拒绝继续（疑似数据异常或算法失效）。",
        EXIT_USAGE,
    )


def _fk_consistency_blockers(
    conn: sqlite3.Connection, schema: Schema, plan_tables: dict[str, TablePlan]
) -> list[str]:
    """删除前预检：被删除父行是否还有「不跟着删」的子行引用（外键会挡住删除）。"""
    blockers: list[str] = []
    for table in schema.tables.values():
        for fk in table.fks:
            parent_tp = plan_tables.get(fk.parent_table)
            if parent_tp is None or not parent_tp.selected:
                continue
            parent_values = _selected_column_values(
                conn, schema.tables[fk.parent_table], fk.parent_column, parent_tp.selected
            )
            if not parent_values:
                continue
            child_rows = _rowids_in(conn, table.name, fk.child_column, parent_values)
            if not child_rows:
                continue
            unselected = child_rows - plan_tables[table.name].selected
            if unselected:
                blockers.append(
                    f"{table.name}.{fk.child_column} 有 {len(unselected)} 行引用将被删除的 "
                    f"{fk.parent_table}.{fk.parent_column} 行，但它们不在迁移集合里"
                    f"（外键会阻止删除；需人工裁决）"
                )
    # 说明：指向「不迁表」的外键不会被删除影响 —— 不迁表本身从不进入删除集合。
    return blockers


def _compute_copy_rows(
    conn: sqlite3.Connection, schema: Schema, plan: Plan
) -> None:
    """vault 复制集合 = 主库删除集合 + 其声明式外键的父行闭包（保证 vault 引用完整）。"""
    tables = plan.tables
    edges = _declared_edges(schema)
    for tp in tables.values():
        tp.copy_rows = set(tp.selected)

    for _round in range(MAX_CLOSURE_ROUNDS):
        progressed = False
        for child_name, parent_name, child_col, parent_col in edges:
            child_tp = tables[child_name]
            parent_tp = tables[parent_name]
            if not child_tp.copy_rows:
                continue
            child_values = _selected_column_values(
                conn, schema.tables[child_name], child_col, child_tp.copy_rows
            )
            if not child_values:
                continue
            parent_values = _selected_column_values(
                conn, schema.tables[parent_name], parent_col, parent_tp.copy_rows
            )
            missing = child_values - parent_values
            for value in missing:
                rows = _rowids_in(conn, parent_name, parent_col, [value])
                if not rows:
                    if len(plan.dangling_references) < 200:
                        plan.dangling_references.append(
                            {
                                "child_table": child_name,
                                "child_column": child_col,
                                "parent_table": parent_name,
                                "parent_column": parent_col,
                                "value": str(value),
                                "note": "源库里就是悬空引用；vault 会原样保留该状态",
                            }
                        )
                    continue
                for rid in rows:
                    if rid in parent_tp.copy_rows:
                        continue
                    parent_tp.copy_rows.add(rid)
                    progressed = True
                    if rid in parent_tp.non_sensitive_bound:
                        plan.reference_dependencies.append(
                            {
                                "table": parent_name,
                                "rowid": rid,
                                "reason": "被敏感行的外键引用，必须复制到 vault 才能保持引用完整性；"
                                          "该行本身绑定在非敏感项目上，主库不会删除它",
                            }
                        )
        if not progressed:
            return
    raise MigrationError("vault 复制的父行闭包未收敛，拒绝继续。", EXIT_USAGE)


def _select_sensitive_subtree(
    conn: sqlite3.Connection,
    schema: Schema,
    sensitive: list[dict[str, str]],
    non_sensitive_project_count: int,
) -> tuple[Plan, list[str]]:
    """在**给定库**里选出敏感项目子树（方向无关：正向用于主库，反向用于 vault）。

    返回 ``(plan, protected_hits)``。``protected_hits`` 是「明确归属非敏感项目却引用了敏感
    行」的命中描述 —— 正向把它当阻断项（删父行会被外键挡住），反向只用来报告口径破坏。
    与方向相关的外键删除检查 / reference_dependencies 阻断由调用方决定。
    """
    sensitive_ids = {p["id"] for p in sensitive}
    tables: dict[str, TablePlan] = {}
    for name in sorted(schema.tables):
        table = schema.tables[name]
        tp = TablePlan(name=name, total=_count_rows(conn, name))
        if table.has_project_binding:
            _classify_project_rows(conn, table, sensitive_ids, tp)
            tp.selected = set(tp.sensitive_bound)
        tables[name] = tp

    # 敏感项目行本身进入选中集合
    projects_tp = tables.get("projects")
    if projects_tp is not None and sensitive_ids:
        rows = _rowids_in(conn, "projects", "id", sensitive_ids)
        projects_tp.selected |= rows
        projects_tp.sensitive_bound |= rows

    plan = Plan(
        schema=schema,
        sensitive=sensitive,
        non_sensitive_project_count=non_sensitive_project_count,
        tables=tables,
        sensitive_ids=sensitive_ids,
    )
    if projects_tp is not None:
        # 用 projects.id 作为全局种子的第一跳（其余 id 由闭包传播）
        for table in schema.tables.values():
            if table.ref_columns:
                for col in table.ref_columns:
                    tables[table.name].selected |= _rowids_in(conn, table.name, col, sensitive_ids)
            if table.json_ref_columns:
                for col in table.json_ref_columns:
                    tables[table.name].selected |= _json_contains_any(
                        conn, table.name, col, sensitive_ids
                    )

    protected_hits = _expand_selection(conn, schema, tables)

    # 主键是复制/幂等跳过的依据：没有主键又有选中行 ⇒ fail-closed
    for name, tp in tables.items():
        if tp.selected and not schema.tables[name].pk_columns:
            plan.blockers.append(
                f"{name} 没有主键但有 {len(tp.selected)} 行需要迁移，无法安全去重/复制；请人工处理"
            )

    # 指向「不迁表」的外键：不迁表不碰，vault 里对应引用会悬空 —— 只报告，不阻断
    for name, table in schema.tables.items():
        if not tables[name].selected:
            continue
        for fk in table.fks:
            if fk.parent_table in schema.tables:
                continue
            values = _selected_column_values(conn, table, fk.child_column, tables[name].selected)
            if values:
                plan.warnings.append(
                    f"{name}.{fk.child_column} 有 {len(values)} 个值指向不迁表 "
                    f"{fk.parent_table}；vault 中该引用会悬空（不迁表不碰）"
                )

    _compute_copy_rows(conn, schema, plan)

    if plan.dangling_references:
        plan.warnings.append(
            f"源库存在 {len(plan.dangling_references)} 处悬空外键引用（迁移前就存在，"
            f"vault 会原样保留）；详见报告 dangling_references"
        )
    return plan, protected_hits


def build_plan(conn: sqlite3.Connection, schema: Schema) -> Plan:
    """正向（主库 → vault）计划：敏感子树选中 + 删除/复制安全性阻断项。"""
    sensitive, others = find_sensitive_projects(conn)
    plan, protected_hits = _select_sensitive_subtree(conn, schema, sensitive, others)

    if protected_hits:
        plan.blockers.append(
            f"有 {sum(protected_hits)} 行「明确归属非敏感项目」的数据引用了敏感行，"
            f"按规则不迁也不删，但外键可能阻止删除；请先人工裁决"
        )

    plan.blockers.extend(_fk_consistency_blockers(conn, schema, plan.tables))

    # 复制父行闭包可能把「非敏感绑定」行带进 vault：这是引用完整性需要，但会破坏
    # 「vault 只有敏感数据」的口径 ⇒ 作为阻断项交给人工决定（不静默复制）。
    if plan.reference_dependencies:
        plan.blockers.append(
            f"有 {len(plan.reference_dependencies)} 行非敏感项目数据被敏感行外键引用，"
            f"复制进 vault 会破坏「vault 仅含敏感数据」的口径；请先人工裁决"
        )
    return plan


# ══════════════════════════════════════════════════════════════════════════════
# vault 预检 / schema 兼容
# ══════════════════════════════════════════════════════════════════════════════

def inspect_vault(conn: sqlite3.Connection, schema: Schema, sensitive_ids: set[str]) -> dict[str, Any]:
    projects_exists = "projects" in schema.tables
    sensitive_present: list[str] = []
    non_sensitive_projects = 0
    if projects_exists:
        for pid, _name, _slug in conn.execute("SELECT id, name, slug FROM projects"):
            pid_s = str(pid)
            if pid_s in sensitive_ids:
                sensitive_present.append(pid_s)
            else:
                non_sensitive_projects += 1

    other_rows = 0
    for name, table in schema.tables.items():
        if name == "projects" or not table.has_project_binding:
            continue
        tp = TablePlan(name=name)
        _classify_project_rows(conn, table, sensitive_ids, tp)
        other_rows += len(tp.non_sensitive_bound) + tp.unbound_count

    fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    counts: dict[str, int] = {}
    for name in sorted(schema.tables):
        value = _count_rows(conn, name)
        if value:
            counts[name] = value
    return {
        "sensitive_projects_present": sorted(sensitive_present),
        "non_sensitive_projects": non_sensitive_projects,
        "non_sensitive_rows_in_project_tables": other_rows,
        "foreign_key_violations": len(fk_violations),
        "counts": counts,
    }


def check_schema_compat(
    main_schema: Schema,
    vault_schema: Schema,
    plan_tables: dict[str, TablePlan],
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    tables_with_rows = {name for name, tp in plan_tables.items() if tp.copy_rows}
    for name, table in main_schema.tables.items():
        vault_table = vault_schema.tables.get(name)
        if vault_table is None:
            message = f"vault 缺少表 {name}"
            if name in tables_with_rows:
                errors.append(message + "（本次需要写入该表，无法继续）")
            else:
                warnings.append(message + "（本次无数据写入，不阻塞）")
            continue
        main_cols = table.column_names
        vault_cols = set(vault_table.column_names)
        missing = [c for c in main_cols if c not in vault_cols]
        if missing:
            text = f"vault 表 {name} 缺少列 {missing}"
            if name in tables_with_rows:
                errors.append(text)
            else:
                warnings.append(text)
        if table.pk_columns != vault_table.pk_columns and name in tables_with_rows:
            errors.append(
                f"vault 表 {name} 主键 {vault_table.pk_columns} 与主库 {table.pk_columns} 不一致"
            )
    for name in vault_schema.tables:
        if name not in main_schema.tables:
            warnings.append(f"vault 独有表 {name}（本次不写入，保持 vault 原状）")
    return errors, warnings


def _schema_version(conn: sqlite3.Connection) -> int | None:
    try:
        row = conn.execute("SELECT max(version) FROM schema_migrations").fetchone()
        return int(row[0]) if row and row[0] is not None else None
    except sqlite3.Error:
        return None


# ══════════════════════════════════════════════════════════════════════════════
# 备份
# ══════════════════════════════════════════════════════════════════════════════

def _create_backup_dir(root: Path) -> Path:
    root = root.expanduser().resolve()
    stamp = _utc_stamp()
    candidate = root / f"tridea-vault-migration-{stamp}"
    suffix = 0
    while candidate.exists():
        suffix += 1
        candidate = root / f"tridea-vault-migration-{stamp}-{suffix}"
    candidate.mkdir(parents=True, exist_ok=False)
    return candidate


def backup_database(source: Path, destination: Path, label: str) -> dict[str, Any]:
    """用 sqlite3 在线备份 API 做一致性整库备份，并校验可用性。"""
    src = _connect_ro(source)
    try:
        source_pages = int(src.execute("PRAGMA page_count").fetchone()[0])
        if destination.exists():
            raise MigrationError(f"备份目标已存在，拒绝覆盖：{destination}", EXIT_USAGE)
        dest = sqlite3.connect(str(destination))
        try:
            src.backup(dest)
            dest.commit()
        finally:
            dest.close()
    finally:
        src.close()

    check = _connect_ro(destination)
    try:
        integrity = [str(row[0]) for row in check.execute("PRAGMA integrity_check")]
        pages = int(check.execute("PRAGMA page_count").fetchone()[0])
    finally:
        check.close()
    if integrity != ["ok"]:
        raise MigrationError(f"{label} 备份 integrity_check 失败：{integrity[:3]}")
    if pages != source_pages:
        raise MigrationError(
            f"{label} 备份页数 {pages} ≠ 源库 {source_pages}（源库可能仍在写入/WAL 活跃）；"
            f"请停实例后重跑"
        )
    return {
        "path": str(destination),
        "size_bytes": destination.stat().st_size,
        "page_count": pages,
        "source_page_count": source_pages,
        "integrity_check": "ok",
        "source": str(source),
        "label": label,
    }


# ══════════════════════════════════════════════════════════════════════════════
# 静止性 / 内容指纹
# ══════════════════════════════════════════════════════════════════════════════

def compute_fingerprint(
    conn: sqlite3.Connection, schema: Schema, selected: dict[str, set[int]]
) -> dict[str, Any]:
    """每个可迁表：总行数 + 选中行内容 sha256（用于「备份后主库没变」的机械校验）。"""
    out: dict[str, Any] = {}
    for name in sorted(schema.tables):
        table = schema.tables[name]
        count = _count_rows(conn, name)
        rowids = selected.get(name) or set()
        digest = hashlib.sha256()
        cols = ", ".join(_qi(c.name) for c in table.columns)
        fetched = 0
        for chunk in _chunked(_sorted_values(rowids)):
            sql = (
                f"SELECT {cols} FROM {_qi(name)} WHERE rowid IN "
                f"({_placeholders(len(chunk))}) ORDER BY rowid"
            )
            for row in conn.execute(sql, chunk):
                digest.update(repr(tuple(row)).encode("utf-8", "surrogatepass"))
                fetched += 1
        out[name] = {
            "rows": count,
            "selected_rows": len(rowids),
            "selected_sha256": digest.hexdigest(),
            "selected_hashed": fetched,
        }
    return out


def diff_fingerprints(
    before: dict[str, Any], after: dict[str, Any]
) -> list[str]:
    problems: list[str] = []
    for name in sorted(set(before) | set(after)):
        a = before.get(name)
        b = after.get(name)
        if a is None or b is None:
            problems.append(f"{name}: 表在某个指纹里缺失")
            continue
        if a["rows"] != b["rows"]:
            problems.append(f"{name}: 总行数 {a['rows']} → {b['rows']}")
        elif a["selected_sha256"] != b["selected_sha256"]:
            problems.append(f"{name}: 选中行内容发生变化")
    return problems


# ══════════════════════════════════════════════════════════════════════════════
# 拓扑排序（删除：叶子先；复制：父行先）
# ══════════════════════════════════════════════════════════════════════════════

def _topo_parent_first(
    nodes: set[str], edges: Iterable[tuple[str, str]]
) -> list[str]:
    """edges = (parent, child)；返回「父先子后」顺序。有环则报错。"""
    children: dict[str, set[str]] = {n: set() for n in nodes}
    indegree: dict[str, int] = {n: 0 for n in nodes}
    for parent, child in edges:
        if parent == child or parent not in nodes or child not in nodes:
            continue
        if child not in children[parent]:
            children[parent].add(child)
            indegree[child] += 1
    ready = sorted(n for n in nodes if indegree[n] == 0)
    order: list[str] = []
    while ready:
        node = ready.pop(0)
        order.append(node)
        for child in sorted(children[node]):
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
        ready.sort()
    if len(order) != len(nodes):
        remaining = sorted(nodes - set(order))
        raise MigrationError(
            f"外键依赖存在环（{remaining}），无法确定删除顺序；拒绝继续。", EXIT_USAGE
        )
    return order


# ══════════════════════════════════════════════════════════════════════════════
# 写 vault（单事务；逐行按主键跳过已存在）
# ══════════════════════════════════════════════════════════════════════════════

def _fts_tables(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """[(fts 表名, external content 主表名)] —— 从 DDL 解析，不按名字猜。"""
    out: list[tuple[str, str]] = []
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='table' AND sql LIKE 'CREATE VIRTUAL TABLE%'"
    ).fetchall()
    for name, sql in rows:
        text = sql or ""
        match = re.search(r"content\s*=\s*'([^']+)'", text, re.IGNORECASE) or re.search(
            r'content\s*=\s*"([^"]+)"', text, re.IGNORECASE
        )
        if match:
            out.append((str(name), str(match.group(1))))
    return out


def fk_violation_counts(conn: sqlite3.Connection) -> dict[tuple[str, str, int], int]:
    """``PRAGMA foreign_key_check`` 的 (子表, 父表, fkid) 计数 —— 用于区分「原有」与「新增」。"""
    counts: dict[tuple[str, str, int], int] = {}
    for table, _rowid, parent, fkid in conn.execute("PRAGMA foreign_key_check"):
        key = (str(table), str(parent), int(fkid) if fkid is not None else -1)
        counts[key] = counts.get(key, 0) + 1
    return counts


def new_fk_violations(
    before: dict[tuple[str, str, int], int], after: dict[tuple[str, str, int], int]
) -> dict[tuple[str, str, int], int]:
    new: dict[tuple[str, str, int], int] = {}
    for key, count in after.items():
        delta = count - before.get(key, 0)
        if delta > 0:
            new[key] = delta
    return new


def copy_to_vault(
    snapshot: Path,
    vault: Path,
    schema: Schema,
    plan: Plan,
    vault_schema: Schema,
    snapshot_fk_counts: dict[tuple[str, str, int], int] | None = None,
) -> dict[str, Any]:
    copy_tables = {name for name, tp in plan.tables.items() if tp.copy_rows}
    edges = [(parent, child) for child, parent, _c, _p in _declared_edges(schema)]
    order = _topo_parent_first(copy_tables, edges)

    conn = _connect_rw(vault)
    stats: dict[str, Any] = {"tables": {}, "copied_rows": 0, "skipped_existing_rows": 0}
    try:
        conn.execute("ATTACH DATABASE ? AS src", (_db_uri(snapshot, "ro"),))
        # 注意：vault 写入**不打开 PRAGMA foreign_keys**。原因：源库可能存在
        # 迁移前就有的悬空外键（本仓应用从不显式开 FK 强制），若在这里强制，
        # 会因「源库本来就悬空」而无法迁移其实无关的敏感数据。这里改为：
        # 插入前做父行闭包（保证引用完整）、插入后**机械对比** foreign_key_check
        # 计数，只允许「原有」/「更少」，出现任何**新增**违规立即回滚。
        # 「删主库」那一步按卡片要求照常 PRAGMA foreign_keys=ON。
        conn.execute("BEGIN IMMEDIATE")
        try:
            for name in order:
                table = schema.tables[name]
                vault_table = vault_schema.tables[name]
                cols = [c for c in table.column_names if c in set(vault_table.column_names)]
                if len(cols) != len(table.column_names):
                    raise MigrationError(f"vault 表 {name} 列不完整，拒绝写入。")
                col_sql = ", ".join(_qi(c) for c in cols)
                pk = table.pk_columns
                rowids = _sorted_values(plan.tables[name].copy_rows)
                inserted = 0
                for chunk in _chunked(rowids):
                    params: list[Any] = list(chunk)
                    not_exists = ""
                    if pk and all(col in table.column_names for col in pk):
                        conditions = " AND ".join(
                            f"d.{_qi(col)} = s.{_qi(col)}" for col in pk
                        )
                        not_exists = (
                            f" AND NOT EXISTS (SELECT 1 FROM main.{_qi(name)} AS d "
                            f"WHERE {conditions})"
                        )
                    sql = (
                        f"INSERT INTO main.{_qi(name)} ({col_sql}) "
                        f"SELECT {col_sql} FROM src.{_qi(name)} AS s "
                        f"WHERE s.rowid IN ({_placeholders(len(chunk))}){not_exists}"
                    )
                    inserted += int(conn.execute(sql, params).rowcount)
                copied = inserted
                skipped = len(rowids) - copied
                stats["tables"][name] = {
                    "planned_rows": len(rowids),
                    "copied_rows": copied,
                    "skipped_existing_rows": skipped,
                    "vault_total_after": _count_rows(conn, name),
                }
                stats["copied_rows"] += copied
                stats["skipped_existing_rows"] += skipped

            # vault 中受影响的 FTS：rebuild + integrity-check（不依赖触发器是否在场，索引必与内容一致）
            fts_checked: list[str] = []
            affected = set(order)
            for fts_name, content_table in _fts_tables(conn):
                if content_table in affected:
                    conn.execute(
                        f"INSERT INTO {_qi(fts_name)}({_qi(fts_name)}) VALUES('rebuild')"
                    )
                    conn.execute(
                        f"INSERT INTO {_qi(fts_name)}({_qi(fts_name)}) VALUES('integrity-check')"
                    )
                    fts_checked.append(fts_name)
            stats["fts_integrity_checked"] = fts_checked

            violations_after = fk_violation_counts(conn)
            new_violations = new_fk_violations(
                snapshot_fk_counts or {}, violations_after
            )
            stats["preexisting_fk_violations"] = sum((snapshot_fk_counts or {}).values())
            stats["foreign_key_violations"] = sum(violations_after.values())
            stats["new_foreign_key_violations"] = sum(new_violations.values())
            if new_violations:
                raise MigrationError(
                    f"vault 写入后出现 {sum(new_violations.values())} 处**新增**外键违规"
                    f"（样例 {list(new_violations.items())[:5]}）；已回滚 vault，主库未动。"
                )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        try:
            conn.execute("DETACH DATABASE src")
        except sqlite3.Error:
            pass
        conn.close()
    return stats


# ══════════════════════════════════════════════════════════════════════════════
# 删主库（单事务；触发器事务内摘除/原样恢复；FTS rebuild；FK ON）
# ══════════════════════════════════════════════════════════════════════════════

def delete_from_main(
    main_db: Path,
    schema: Schema,
    plan: Plan,
    snapshot_fingerprint: dict[str, Any],
) -> dict[str, Any]:
    delete_tables = {name for name, tp in plan.tables.items() if tp.selected}
    edges = [(parent, child) for child, parent, _c, _p in _declared_edges(schema)]
    order = list(reversed(_topo_parent_first(delete_tables, edges)))

    conn = _connect_rw(main_db)
    stats: dict[str, Any] = {
        "tables": {},
        "deleted_rows": 0,
        "trigger_ddl": {},
        "fts_rebuilt": [],
        "fk_violations": 0,
    }
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("PRAGMA defer_foreign_keys=ON")

            # 0) 静止性复核：备份之后主库必须没有任何变化（否则快照 ≠ 现状）
            live_fp = compute_fingerprint(conn, schema, {k: set(v.selected) for k, v in plan.tables.items()})
            drift = diff_fingerprints(snapshot_fingerprint, live_fp)
            if drift:
                raise MigrationError(
                    "主库在备份后发生变化（疑似实例仍在写）：" + "；".join(drift[:5]) +
                    "。请在停实例窗口内重跑；vault 可能已写入，主库未删除。"
                )

            # 1) schema 指纹（事务提交前对比，证明「没改 schema」）+ 外键基线
            schema_before = _fingerprint_schema(conn)
            before_counts = {name: _count_rows(conn, name) for name in sorted(delete_tables)}
            fk_before = fk_violation_counts(conn)

            # 2) 捕获并临时摘除受影响表上的触发器（append-only 的 DELETE 拦截器）
            triggers = conn.execute(
                "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger' "
                f"AND tbl_name IN ({_placeholders(len(delete_tables))}) ORDER BY name",
                _sorted_values(delete_tables),
            ).fetchall()
            captured = [(str(n), str(t), str(s)) for n, t, s in triggers]
            stats["trigger_ddl"] = {n: s for n, _t, s in captured}
            for name, _tbl, _sql in captured:
                conn.execute(f"DROP TRIGGER {_qi(name)}")

            # 3) 叶子先删
            for name in order:
                rowids = _sorted_values(plan.tables[name].selected)
                deleted = 0
                for chunk in _chunked(rowids):
                    sql = (
                        f"DELETE FROM {_qi(name)} WHERE rowid IN ({_placeholders(len(chunk))})"
                    )
                    deleted += int(conn.execute(sql, chunk).rowcount)
                stats["deleted_rows"] += deleted
                stats["tables"][name] = {"planned_rows": len(rowids), "deleted_rows": deleted}

            # 4) 受影响 FTS 重建 + 一致性自检（external-content 表不会随 DELETE 自动清索引）
            affected = set(delete_tables)
            for fts_name, content_table in _fts_tables(conn):
                if content_table in affected:
                    conn.execute(f"INSERT INTO {_qi(fts_name)}({_qi(fts_name)}) VALUES('rebuild')")
                    conn.execute(
                        f"INSERT INTO {_qi(fts_name)}({_qi(fts_name)}) VALUES('integrity-check')"
                    )
                    stats["fts_rebuilt"].append(fts_name)

            # 5) 原样重建触发器
            for name, _tbl, sql in captured:
                conn.execute(sql)
            restored = {
                str(row[0]): str(row[1])
                for row in conn.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type='trigger'"
                )
            }
            for name, _tbl, sql in captured:
                if restored.get(name) != sql:
                    raise MigrationError(f"触发器 {name} 未能按原 DDL 恢复，回滚。")

            # 6) 复核：外键 / schema 指纹 / 逐表公式
            fk_after = fk_violation_counts(conn)
            fk_new = new_fk_violations(fk_before, fk_after)
            stats["fk_violations"] = sum(fk_after.values())
            stats["fk_new_violations"] = sum(fk_new.values())
            stats["fk_preexisting_violations"] = sum(fk_before.values())
            if fk_new:
                raise MigrationError(
                    f"删除后出现 {sum(fk_new.values())} 处**新增**外键违规"
                    f"（样例 {list(fk_new.items())[:5]}），回滚。"
                )
            schema_after = _fingerprint_schema(conn)
            stats["schema_unchanged"] = schema_after == schema_before
            if not stats["schema_unchanged"]:
                raise MigrationError("删除前后 schema 指纹不一致（触发器未完全恢复），回滚。")

            formulas: dict[str, Any] = {}
            for name in sorted(delete_tables):
                after = _count_rows(conn, name)
                deleted = stats["tables"][name]["deleted_rows"]
                planned = len(plan.tables[name].selected)
                ok = (deleted == planned) and (before_counts[name] - deleted == after)
                formulas[name] = {
                    "before": before_counts[name],
                    "sensitive_rows": deleted,
                    "after": after,
                    "formula": f"{before_counts[name]} - {deleted} = {after}",
                    "formula_ok": bool(ok),
                    "planned_rows": planned,
                }
                if not ok:
                    raise MigrationError(
                        f"{name} 计数公式不成立（before {before_counts[name]} - deleted "
                        f"{deleted} ≠ after {after}；planned {planned}），回滚。"
                    )
            stats["table_formulas"] = formulas
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()
    return stats


# ══════════════════════════════════════════════════════════════════════════════
# 复核（只读）
# ══════════════════════════════════════════════════════════════════════════════

def _sensitive_rows_in(conn: sqlite3.Connection, table: Table, sensitive_ids: set[str]) -> int:
    tp = TablePlan(name=table.name)
    _classify_project_rows(conn, table, sensitive_ids, tp)
    return len(tp.sensitive_bound)


def verify_after_apply(
    main_db: Path,
    vault_db: Path,
    schema: Schema,
    vault_schema: Schema,
    plan: Plan,
    delete_stats: dict[str, Any],
    copy_stats: dict[str, Any],
    vault_before: Path,
    main_before: Path,
) -> dict[str, Any]:
    checks: dict[str, Any] = {}
    # ── 主库 ─────────────────────────────────────────────────────────────
    main = _connect_ro(main_db)
    main_before_conn = _connect_ro(main_before)
    try:
        remaining, _others = find_sensitive_projects(main)
        checks["main_sensitive_projects_remaining"] = len(remaining)
        sensitive_refs: dict[str, int] = {}
        for name, table in schema.tables.items():
            if table.has_project_binding:
                left = _sensitive_rows_in(main, table, plan.sensitive_ids)
                if left:
                    sensitive_refs[name] = left
        checks["main_sensitive_rows_remaining"] = sensitive_refs
        checks["main_integrity_check"] = [
            str(r[0]) for r in main.execute("PRAGMA integrity_check")
        ]
        checks["main_fk_violations_total"] = sum(fk_violation_counts(main).values())
        checks["main_new_fk_violations"] = delete_stats.get("fk_new_violations", 0)
        checks["main_schema_unchanged"] = (
            _fingerprint_schema(main) == _fingerprint_schema(main_before_conn)
        )
        mismatches: list[dict[str, Any]] = []
        for name, formula in sorted((delete_stats.get("table_formulas") or {}).items()):
            after = _count_rows(main, name)
            if after != formula["after"]:
                mismatches.append(
                    {"table": name, "expected": formula["after"], "actual": after}
                )
        checks["count_mismatches"] = mismatches
    finally:
        main.close()
        main_before_conn.close()

    # ── vault ────────────────────────────────────────────────────────────
    vault = _connect_ro(vault_db)
    vault_before_conn = _connect_ro(vault_before)
    try:
        rows = vault.execute("SELECT id, name, slug FROM projects").fetchall()
        present = {str(r[0]) for r in rows}
        checks["vault_project_count"] = len(rows)
        checks["vault_sensitive_projects_present"] = len(present & plan.sensitive_ids)
        checks["vault_non_sensitive_projects"] = len(present - plan.sensitive_ids)
        other_rows = 0
        for name, table in vault_schema.tables.items():
            if name == "projects" or not table.has_project_binding:
                continue
            tp = TablePlan(name=name)
            _classify_project_rows(vault, table, plan.sensitive_ids, tp)
            other_rows += len(tp.non_sensitive_bound) + tp.unbound_count
        checks["vault_non_sensitive_rows_in_project_tables"] = other_rows
        checks["vault_integrity_check"] = [
            str(r[0]) for r in vault.execute("PRAGMA integrity_check")
        ]
        checks["vault_fk_violations_total"] = sum(fk_violation_counts(vault).values())
        checks["vault_new_fk_violations"] = copy_stats.get("new_foreign_key_violations", 0)
        counts: dict[str, Any] = {}
        for name, info in copy_stats.get("tables", {}).items():
            total = _count_rows(vault, name)
            before_count = _count_rows(vault_before_conn, name)
            expected = before_count + info["copied_rows"]
            counts[name] = {
                "vault_before": before_count,
                "copied": info["copied_rows"],
                "vault_after": total,
                "expected": expected,
                "ok": total == expected,
            }
        checks["vault_copy_counts"] = counts
        checks["vault_schema_unchanged_vs_before"] = (
            _fingerprint_schema(vault) == _fingerprint_schema(vault_before_conn)
        )
    finally:
        vault.close()
        vault_before_conn.close()
    return checks


# ══════════════════════════════════════════════════════════════════════════════
# 报告 / 输出
# ══════════════════════════════════════════════════════════════════════════════

def _base_report(
    mode: str,
    main_db: Path,
    vault_db: Path,
    backup_root: Path,
    direction: str = "forward",
) -> dict[str, Any]:
    return {
        "tool": "migrate_sensitive_to_vault",
        "report_version": 1,
        "direction": direction,
        "mode": mode,
        "status": "started",
        "main_db": str(main_db),
        "vault_db": str(vault_db),
        "backup_root": str(backup_root),
        "rule": {
            "scope": "project",
            "fields": ["projects.name", "projects.slug"],
            "contains": SENSITIVE_PROJECT_PATTERN,
            "case_insensitive": True,
        },
        "sensitive_projects": [],
        "sensitive_project_count": 0,
        "non_sensitive_project_count": 0,
        "vault_sensitive_projects": [],
        "vault_sensitive_project_count": 0,
        "vault_non_sensitive_project_count": 0,
        "tables": [],
        "excluded_tables": [],
        "totals": {},
        "vault": {},
        "schema": {},
        "warnings": [],
        "blockers": [],
        "residuals": [],
        "reference_dependencies": [],
        "dangling_references": [],
        "conflicts": {},
        "steps": [],
        "backup": {},
        "copy": {},
        "delete": {},
        "insert": {},
        "purge": {},
        "checks": {},
        "error": None,
        "reports": {},
        "exit_code": None,
    }


def _fill_plan_report(report: dict[str, Any], plan: Plan) -> None:
    report["sensitive_projects"] = plan.sensitive
    report["sensitive_project_count"] = len(plan.sensitive)
    report["non_sensitive_project_count"] = plan.non_sensitive_project_count
    report["tables"] = plan.table_report()
    report["excluded_tables"] = [
        {"table": name, "reason": info.get("reason", ""), "kind": info.get("kind", "")}
        for name, info in sorted(plan.schema.excluded.items())
    ]
    reference_unlinked = sum(
        int(item.get("unlinked_rows") or 0)
        for item in report["tables"]
        if item["category"] == "reference"
    )
    report["totals"] = {
        "selected_rows": plan.selected_total,
        "vault_copy_rows": plan.copy_total,
        "project_unbound_rows": plan.project_unbound_total,
        "reference_unlinked_rows": reference_unlinked,
        "tables_with_selected_rows": sum(1 for t in plan.tables.values() if t.selected),
    }
    report["warnings"].extend(plan.warnings)
    report["blockers"].extend(plan.blockers)
    report["reference_dependencies"] = plan.reference_dependencies
    report["dangling_references"] = plan.dangling_references
    report["residuals"] = [
        "项目级规则之外的未绑定数据（project_id IS NULL 的纸条/任务等）不迁不删，留在主库",
        "内容级敏感（正文关键词/凭据形态）不在本卡范围，需人工点名后另行处理",
        "无外键且不符合 *_id 命名约定的自由文本引用（如 tasks.depends_on）不参与选择",
        "不迁表（file_entries/file_locations/file_fts*/sqlite_*/schema_migrations）未读取、未写入；"
        "requirement_entries_fts 等 FTS 索引不复制，主库删除后只做 rebuild + integrity-check",
        "备份目录里的 main-before.db 是含敏感数据的全量副本（仅供回滚）；确认迁移无误后"
        "应删除该目录或加密保管 —— 否则敏感数据只是搬了个位置",
    ]


def _record_step(report: dict[str, Any], name: str, status: str, **extra: Any) -> None:
    for step in report["steps"]:
        if step.get("name") == name and step.get("status") == "running":
            step["status"] = status
            step.update(extra)
            return
    report["steps"].append({"name": name, "status": status, **extra})


def _start_step(report: dict[str, Any], name: str) -> None:
    report["steps"].append({"name": name, "status": "running"})


def _progress(message: str) -> None:
    """apply 进度走 stderr（stdout 只留人读摘要 / JSON）。"""
    print(f"[migrate-sensitive] {message}", file=sys.stderr, flush=True)


# apply 的正常步骤（打印「已做/未做」时用；人类可顺着看哪一步没跑）
_APPLY_STEPS = (
    "preflight", "backup", "plan", "quiescence_check",
    "copy_to_vault", "delete_from_main", "verify",
)

# 反向 apply 的步骤（purge 只在 --purge-vault 时才有 done/failed）
_REVERSE_APPLY_STEPS = (
    "preflight", "backup", "plan", "quiescence_check",
    "insert_into_main", "verify", "purge_vault",
)


def _fill_missing_steps(report: dict[str, Any], steps: Sequence[str] = _APPLY_STEPS) -> None:
    existing = {step["name"] for step in report["steps"]}
    for name in steps:
        if name not in existing:
            report["steps"].append({"name": name, "status": "not_started"})


def _format_int(n: int) -> str:
    return f"{n:,}"


def render_human(report: dict[str, Any]) -> str:
    if report.get("direction") == "reverse":
        return _render_human_reverse(report)
    lines: list[str] = []
    mode = report["mode"]
    title = "dry-run（只读）" if mode == "dry-run" else "apply（先备份，后迁移）"
    lines.append(f"=== Tridea 敏感项目迁移 — {title} ===")
    lines.append(f"主库  : {report['main_db']}")
    lines.append(f"vault : {report['vault_db']}")
    rule = report["rule"]
    lines.append(
        f"规则  : {' / '.join(rule['fields'])} 含 \"{rule['contains']}\"（不区分大小写）"
    )

    if report["status"] == "nothing_to_migrate":
        lines.append("")
        lines.append("nothing to migrate：主库中没有命中规则的敏感项目；两库均未写入。")
        if report.get("error"):
            lines.append(f"error : {report['error']}")
        return "\n".join(lines)

    count = report["sensitive_project_count"]
    lines.append("")
    lines.append(
        f"命中  : {count} 个敏感项目（非敏感 {report['non_sensitive_project_count']} 个）"
    )
    for project in report["sensitive_projects"][:50]:
        lines.append(f"  - {project['id']}  {project['name']}  ({project['slug']})")
    if count > 50:
        lines.append(f"  … 其余 {count - 50} 个见 JSON 报告")

    lines.append("")
    lines.append("按表计划（主库删除 / vault 复制；只列有数据或有迁移行的表）：")
    header = (
        f"  {'表':28s} {'总行数':>10s} {'敏感行':>8s} {'未绑定':>8s} "
        f"{'非敏感绑定':>10s} {'vault复制':>9s} {'补父行':>7s}"
    )
    lines.append(header)
    listed = 0
    for item in report["tables"]:
        if not (item["total_rows"] or item["sensitive_rows"] or item["vault_copy_rows"]):
            continue
        listed += 1
        unbound = item.get("unbound_rows", "-")
        bound = item.get("non_sensitive_bound_rows", "-")
        lines.append(
            f"  {item['table']:28s} {_format_int(item['total_rows']):>10s} "
            f"{_format_int(item['sensitive_rows']):>8s} {str(unbound):>8s} "
            f"{str(bound):>10s} {_format_int(item['vault_copy_rows']):>9s} "
            f"{_format_int(item['vault_copy_extra_rows']):>7s}"
        )
    if not listed:
        lines.append("  （没有需要迁移的行）")
    totals = report["totals"]
    lines.append(
        f"  合计：主库删除 {_format_int(totals.get('selected_rows', 0))} 行；"
        f"vault 复制 {_format_int(totals.get('vault_copy_rows', 0))} 行；"
        f"项目绑定表未绑定行 {_format_int(totals.get('project_unbound_rows', 0))}；"
        f"引用表未链到敏感对象的行 {_format_int(totals.get('reference_unlinked_rows', 0))}"
        f"（如 activity_log.task_id IS NULL —— 都不迁不删）"
    )
    excluded = report.get("excluded_tables") or []
    not_migrated = [item["table"] for item in excluded if item.get("kind") == "not_migrated"]
    fts_index = [item["table"] for item in excluded if item.get("kind") == "fts_index"]
    internal = [item["table"] for item in excluded if item.get("kind") == "internal"]
    if not_migrated:
        lines.append("不迁表（未读取、未写）: " + ", ".join(not_migrated))
    if fts_index:
        lines.append(
            f"FTS/虚拟表（不参与迁移，共 {len(fts_index)} 张；主库对应 FTS 索引在删除后按需 rebuild）"
        )
    if internal:
        lines.append("SQLite 内部表（不碰）: " + ", ".join(internal))

    vault = report.get("vault") or {}
    if vault:
        lines.append("")
        lines.append(
            "vault 预检: "
            f"已有敏感项目 {len(vault.get('sensitive_projects_present', []))} 个 ｜ "
            f"非敏感项目 {vault.get('non_sensitive_projects', 0)} 个 ｜ "
            f"项目表里的非敏感行 {vault.get('non_sensitive_rows_in_project_tables', 0)} ｜ "
            f"FK 违规 {vault.get('foreign_key_violations', 0)}"
        )
    if report.get("schema"):
        lines.append(
            "schema: "
            f"主库 migration={report['schema'].get('main_migration')} ｜ "
            f"vault migration={report['schema'].get('vault_migration')}"
        )

    if report.get("warnings"):
        lines.append("")
        lines.append("警告:")
        for warning in report["warnings"]:
            lines.append(f"  ! {warning}")
    if report.get("blockers"):
        lines.append("")
        lines.append("阻断项（apply 会拒绝执行，需人工裁决）:")
        for blocker in report["blockers"]:
            lines.append(f"  x {blocker}")

    for phase, label in (("backup", "备份"), ("copy", "vault 写入"), ("delete", "主库删除")):
        data = report.get(phase) or {}
        if not data:
            continue
        lines.append("")
        if phase == "backup":
            for key in ("main", "vault"):
                info = data.get(key) or {}
                if info:
                    lines.append(
                        f"备份 {key}: {info['path']}"
                        f"（{_format_int(info['size_bytes'])} B；page_count "
                        f"{info['page_count']} = 源 {info['source_page_count']}；"
                        f"integrity {info['integrity_check']}）"
                    )
        elif phase == "copy":
            lines.append(
                f"[vault 写入] 复制 {_format_int(data.get('copied_rows', 0))} 行；"
                f"跳过已存在 {_format_int(data.get('skipped_existing_rows', 0))} 行；"
                f"新增外键违规 {data.get('new_foreign_key_violations', 0)} "
                f"（原有 {data.get('preexisting_fk_violations', 0)} 处）"
            )
            for name, info in sorted((data.get("tables") or {}).items()):
                lines.append(
                    f"  {name:28s} 计划 {info['planned_rows']:>7d} 复制 {info['copied_rows']:>7d} "
                    f"跳过 {info['skipped_existing_rows']:>5d} → vault 共 {info['vault_total_after']}"
                )
        else:
            trigger_count = len(data.get("trigger_ddl") or {})
            fts_rebuilt = data.get("fts_rebuilt") or []
            lines.append(
                f"[主库删除] 删除 {_format_int(data.get('deleted_rows', 0))} 行；"
                f"新增外键违规 {data.get('fk_new_violations', 0)} "
                f"（原有 {data.get('fk_preexisting_violations', 0)} 处）；"
                f"schema 未变 {data.get('schema_unchanged')}；"
                f"触发器事务内摘除/原样恢复 {trigger_count} 个；"
                f"FTS rebuild {fts_rebuilt}"
            )
            for name, info in sorted((data.get("table_formulas") or {}).items()):
                lines.append(
                    f"  {name:28s} {info['before']:>9d} − {info['sensitive_rows']:>7d} = "
                    f"{info['after']:>9d}  {'PASS' if info['formula_ok'] else 'FAIL'}"
                )

    checks = report.get("checks") or {}
    if checks:
        lines.append("")
        lines.append("复核:")
        if "main_sensitive_projects_remaining" in checks:
            lines.append(
                f"  主库剩余敏感项目 {checks['main_sensitive_projects_remaining']} ｜ "
                f"剩余敏感绑定行 {checks.get('main_sensitive_rows_remaining')} ｜ "
                f"integrity {checks.get('main_integrity_check')} ｜ "
                f"新增外键违规 {checks.get('main_new_fk_violations', 0)}"
                f"（原有 {checks.get('main_fk_violations_total', 0)} 处）｜ "
                f"schema 未变 {checks.get('main_schema_unchanged')}"
            )
        if "vault_project_count" in checks:
            lines.append(
                f"  vault 项目 {checks['vault_project_count']}（敏感 {checks['vault_sensitive_projects_present']}，"
                f"非敏感 {checks['vault_non_sensitive_projects']}）｜ "
                f"integrity {checks.get('vault_integrity_check')} ｜ "
                f"新增外键违规 {checks.get('vault_new_fk_violations', 0)}"
                f"（原有 {checks.get('vault_fk_violations_total', 0)} 处）｜ "
                f"schema 未变 {checks.get('vault_schema_unchanged_vs_before')}"
            )

    if report.get("error"):
        lines.append("")
        lines.append(f"错误: {report['error']}")
    if mode == "apply" and report.get("steps"):
        lines.append("")
        lines.append("步骤（已做/未做）:")
        for step in report["steps"]:
            lines.append(f"  - {step['name']}: {step['status']}")

    lines.append("")
    if report["status"] == "dry_run_ok":
        lines.append("结论: dry-run 完成，未写入任何数据库。")
    elif report["status"] == "applied":
        lines.append("结论: 迁移完成（vault 已写入、主库敏感行已删除、复核通过）。")
    elif report["status"] == "blocked":
        lines.append("结论: 被阻断，未写入任何数据库；处理阻断项后再跑 dry-run。")
    elif report["status"] == "failed":
        lines.append("结论: 执行失败/已回滚；备份保留，主库与 vault 状态见步骤与错误。")
    return "\n".join(lines)


def _write_report(report: dict[str, Any], json_out: Path | None) -> None:
    if json_out is None:
        return
    json_out.parent.mkdir(parents=True, exist_ok=True)
    json_out.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )


def _vault_blockers(vault_info: dict[str, Any]) -> list[str]:
    blockers: list[str] = []
    if vault_info.get("non_sensitive_projects"):
        blockers.append(
            f"vault 中已有 {vault_info['non_sensitive_projects']} 个非敏感项目；"
            f"vault 必须是「只有敏感数据」的空间，请先人工清理后再迁移"
        )
    if vault_info.get("non_sensitive_rows_in_project_tables"):
        blockers.append(
            f"vault 项目绑定表里已有 {vault_info['non_sensitive_rows_in_project_tables']} 行"
            f"非敏感/未绑定数据；请先人工清理后再迁移"
        )
    return blockers


# ══════════════════════════════════════════════════════════════════════════════
# 反向模式（阶段 4）：vault → 主库 + projects.sensitive=1
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class ReversePlan:
    """反向迁移计划：vault 侧选中集合 + 主库冲突分类 + 插入顺序。"""

    main_schema: Schema
    vault_schema: Schema
    selection: Plan
    vault_sensitive: list[dict[str, str]]
    vault_non_sensitive_count: int
    insert_order: list[str] = field(default_factory=list)
    copied_columns: dict[str, list[str]] = field(default_factory=dict)
    # 主库已有同主键：内容逐列相同（幂等跳过） / 内容不同（阻断）
    conflicts_identical: dict[str, set[int]] = field(default_factory=dict)
    conflicts_divergent: list[dict[str, Any]] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    main_baseline_counts: dict[str, int] = field(default_factory=dict)
    vault_baseline_counts: dict[str, int] = field(default_factory=dict)
    main_fk_baseline: dict[tuple[str, str, int], int] = field(default_factory=dict)

    @property
    def sensitive_ids(self) -> set[str]:
        return {p["id"] for p in self.vault_sensitive}

    @property
    def planned_total(self) -> int:
        return sum(len(tp.copy_rows) for tp in self.selection.tables.values())

    @property
    def identical_total(self) -> int:
        return sum(len(rows) for rows in self.conflicts_identical.values())

    @property
    def divergent_total(self) -> int:
        return len(self.conflicts_divergent)

    @property
    def insert_total(self) -> int:
        return self.planned_total - self.identical_total


def _rows_with_columns(
    conn: sqlite3.Connection, table: Table, columns: list[str], rowids: set[int]
) -> list[tuple[int, tuple[Any, ...]]]:
    """(rowid, 列值) 列表；只取给定 rowid，列顺序按 ``columns``。"""
    out: list[tuple[int, tuple[Any, ...]]] = []
    if not rowids:
        return out
    col_sql = ", ".join(_qi(c) for c in columns)
    for chunk in _chunked(_sorted_values(rowids)):
        sql = (
            f"SELECT rowid, {col_sql} FROM {_qi(table.name)} "
            f"WHERE rowid IN ({_placeholders(len(chunk))})"
        )
        out.extend((int(row[0]), tuple(row[1:])) for row in conn.execute(sql, chunk))
    return out


def _main_rows_by_pk(
    conn: sqlite3.Connection,
    table: Table,
    columns: list[str],
    pk_pairs: list[tuple[Any, ...]],
) -> dict[tuple[Any, ...], tuple[Any, ...]]:
    """按主键批量取主库行（``columns`` 是两库列交集，含主键列）。"""
    pk = [c for c in table.pk_columns if c in columns]
    if not pk or not pk_pairs:
        return {}
    pk_idx = [columns.index(c) for c in pk]
    conditions = "(" + " AND ".join(f"{_qi(c)} = ?" for c in pk) + ")"
    out: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    for chunk in _chunked(pk_pairs, 100):
        where = " OR ".join(conditions for _ in chunk)
        params = [value for pair in chunk for value in pair]
        sql = (
            f"SELECT {', '.join(_qi(c) for c in columns)} FROM {_qi(table.name)} "
            f"WHERE {where}"
        )
        for row in conn.execute(sql, params):
            out[tuple(row[i] for i in pk_idx)] = tuple(row)
    return out


def _detect_conflicts(
    vault_conn: sqlite3.Connection,
    main_conn: sqlite3.Connection,
    reverse: ReversePlan,
    ignore_columns: frozenset[str] = frozenset(),
) -> tuple[dict[str, set[int]], list[dict[str, Any]]]:
    """主键冲突分类：内容逐列相同（幂等跳过） vs 内容不同（阻断，不静默丢数据）。

    ``ignore_columns`` 用于**迁移后**复核：``projects.sensitive`` 是本脚本有意改写的列，
    不能因为 vault 里是 0、主库已置 1 就判成「内容冲突」。
    """
    identical: dict[str, set[int]] = {}
    divergent: list[dict[str, Any]] = []
    for name in sorted(reverse.selection.tables):
        tp = reverse.selection.tables[name]
        if not tp.copy_rows:
            continue
        vault_table = reverse.vault_schema.tables[name]
        main_table = reverse.main_schema.tables.get(name)
        if main_table is None:
            continue
        columns = [
            c
            for c in vault_table.column_names
            if c in set(main_table.column_names) and c not in ignore_columns
        ]
        pk = [c for c in vault_table.pk_columns if c in columns]
        if not pk:
            continue
        pk_idx = [columns.index(c) for c in pk]
        rows = _rows_with_columns(vault_conn, vault_table, columns, tp.copy_rows)
        pairs = [tuple(values[i] for i in pk_idx) for _rowid, values in rows]
        main_rows = _main_rows_by_pk(main_conn, main_table, columns, pairs)
        matched: set[int] = set()
        for rowid, values in rows:
            key = tuple(values[i] for i in pk_idx)
            existing = main_rows.get(key)
            if existing is None:
                continue
            if tuple(existing) == tuple(values):
                matched.add(rowid)
            elif len(divergent) < 200:
                diff = [c for c, a, b in zip(columns, values, existing) if a != b]
                divergent.append(
                    {
                        "table": name,
                        "pk": [str(value) for value in key],
                        "differing_columns": diff,
                    }
                )
        if matched:
            identical[name] = matched
    return identical, divergent


def build_reverse_plan(
    main_conn: sqlite3.Connection,
    vault_conn: sqlite3.Connection,
    main_schema: Schema,
    vault_schema: Schema,
) -> ReversePlan:
    """反向计划：vault 敏感子树选中 + 主库 schema/冲突预检 + 父先子后插入顺序。"""
    vault_sensitive, vault_others = find_sensitive_projects(vault_conn)
    selection, protected_hits = _select_sensitive_subtree(
        vault_conn, vault_schema, vault_sensitive, vault_others
    )
    reverse = ReversePlan(
        main_schema=main_schema,
        vault_schema=vault_schema,
        selection=selection,
        vault_sensitive=vault_sensitive,
        vault_non_sensitive_count=vault_others,
    )
    reverse.main_baseline_counts = {
        name: _count_rows(main_conn, name) for name in sorted(main_schema.tables)
    }
    reverse.vault_baseline_counts = {
        name: _count_rows(vault_conn, name) for name in sorted(vault_schema.tables)
    }
    reverse.main_fk_baseline = fk_violation_counts(main_conn)
    reverse.warnings.extend(selection.warnings)

    if vault_others:
        reverse.blockers.append(
            f"vault 中有 {vault_others} 个非敏感项目（应为 0）；迁移会把非敏感数据带回主库"
            f"并错误置 sensitive=1，请先人工裁决"
        )
    if protected_hits:
        reverse.blockers.append(
            f"vault 中有 {sum(protected_hits)} 行「明确归属非敏感项目」的数据引用了敏感行；"
            f"vault 口径已被破坏，请先人工裁决"
        )
    reverse.blockers.extend(selection.blockers)
    if selection.reference_dependencies:
        reverse.warnings.append(
            f"vault 中有 {len(selection.reference_dependencies)} 行非敏感绑定父行（正向为保持"
            f"引用完整性复制过去）；反向时主库已有同主键 ⇒ 跳过，详见 reference_dependencies"
        )

    # 表/列兼容性（vault 是源、主库是目标；两库 schema 可能不同步）
    copy_tables: set[str] = set()
    fatal_schema = False
    for name in sorted(selection.tables):
        tp = selection.tables[name]
        if not tp.copy_rows:
            continue
        vault_table = vault_schema.tables[name]
        main_table = main_schema.tables.get(name)
        if main_table is None:
            reverse.blockers.append(
                f"主库缺少表 {name}：vault 有 {len(tp.copy_rows)} 行无法插入（不静默丢数据）"
            )
            fatal_schema = True
            continue
        missing_in_main = [
            c for c in vault_table.column_names if c not in set(main_table.column_names)
        ]
        if missing_in_main:
            reverse.blockers.append(
                f"vault 表 {name} 的列 {missing_in_main} 在主库不存在（主库 schema 更旧），"
                f"无法插入"
            )
            fatal_schema = True
            continue
        if vault_table.pk_columns != main_table.pk_columns:
            reverse.blockers.append(
                f"vault 表 {name} 主键 {vault_table.pk_columns} 与主库 "
                f"{main_table.pk_columns} 不一致，无法安全去重/幂等插入"
            )
            fatal_schema = True
            continue
        extra = [c for c in main_table.column_names if c not in set(vault_table.column_names)]
        required = [
            c.name
            for c in main_table.columns
            if c.name in extra and c.notnull and c.default_value is None and c.pk_index == 0
        ]
        if required:
            reverse.blockers.append(
                f"主库表 {name} 的列 {required} NOT NULL 且无默认值，而 vault 没有这些列，"
                f"插入会失败"
            )
            fatal_schema = True
            continue
        if extra:
            reverse.warnings.append(
                f"主库表 {name} 有 vault 没有的列 {extra}（插入时省略，用主库默认值）"
            )
        reverse.copied_columns[name] = list(vault_table.column_names)
        copy_tables.add(name)

    for name in sorted(main_schema.tables):
        if name not in vault_schema.tables:
            reverse.warnings.append(f"主库独有表 {name}（vault 没有，本次不写入）")
    main_projects = main_schema.tables.get("projects")
    if main_projects is not None and "sensitive" not in main_projects.column_names:
        reverse.blockers.append(
            "主库 projects 没有 sensitive 列（迁移 344 未应用？）：无法标记敏感归属，"
            "请先升级主库 schema 再跑反向迁移"
        )

    if copy_tables and not fatal_schema:
        edges = [(parent, child) for child, parent, _c, _p in _declared_edges(vault_schema)]
        reverse.insert_order = _topo_parent_first(copy_tables, edges)

    # 主键冲突分类（只有 schema 没致命问题才做，避免给出误导性的「可插」结论）。
    # `sensitive` 是本脚本有意改写的列（vault 里是 0、迁回后置 1），不参与内容比较；
    # 否则「重复 apply」会把上一次自己的写入判成内容冲突。
    if not fatal_schema:
        reverse.conflicts_identical, reverse.conflicts_divergent = _detect_conflicts(
            vault_conn, main_conn, reverse, ignore_columns=MANAGED_COLUMNS
        )
    if reverse.conflicts_divergent:
        sample = "；".join(
            f"{item['table']} pk={item['pk']} 差异列={item['differing_columns']}"
            for item in reverse.conflicts_divergent[:5]
        )
        reverse.blockers.append(
            f"主库已有同主键但**内容不同**的行 {len(reverse.conflicts_divergent)} 行"
            f"（{sample}）；静默跳过会在 --purge-vault 时删掉 vault 里那份数据，请先人工裁决"
        )
    return reverse


def _fill_reverse_plan_report(report: dict[str, Any], reverse: ReversePlan) -> None:
    report["vault_sensitive_projects"] = reverse.vault_sensitive
    report["vault_sensitive_project_count"] = len(reverse.vault_sensitive)
    report["vault_non_sensitive_project_count"] = reverse.vault_non_sensitive_count
    rows: list[dict[str, Any]] = []
    for name in sorted(reverse.selection.tables):
        tp = reverse.selection.tables[name]
        if not (tp.total or tp.copy_rows):
            continue
        identical = len(reverse.conflicts_identical.get(name, set()))
        divergent = sum(1 for item in reverse.conflicts_divergent if item["table"] == name)
        rows.append(
            {
                "table": name,
                "vault_rows": tp.total,
                "selected_rows": len(tp.selected),
                "parent_closure_rows": len(tp.copy_extra),
                "planned_rows": len(tp.copy_rows),
                "conflict_identical_rows": identical,
                "conflict_divergent_rows": divergent,
                "insert_rows": len(tp.copy_rows) - identical,
            }
        )
    report["tables"] = rows
    report["totals"] = {
        "vault_rows_in_tables": sum(item["vault_rows"] for item in rows),
        "planned_rows": reverse.planned_total,
        "conflict_identical_rows": reverse.identical_total,
        "conflict_divergent_rows": reverse.divergent_total,
        "insert_rows": reverse.insert_total,
        "tables_with_planned_rows": len(reverse.insert_order),
    }
    report["conflicts"] = {
        "identical": {
            name: len(values) for name, values in sorted(reverse.conflicts_identical.items())
        },
        "divergent": reverse.conflicts_divergent,
    }
    report["excluded_tables"] = [
        {"table": name, "reason": info.get("reason", ""), "kind": info.get("kind", "")}
        for name, info in sorted(reverse.vault_schema.excluded.items())
    ]
    report["blockers"] = list(dict.fromkeys(report.get("blockers", []) + reverse.blockers))
    report["warnings"] = list(dict.fromkeys(report.get("warnings", []) + reverse.warnings))
    report["reference_dependencies"] = reverse.selection.reference_dependencies
    report["dangling_references"] = reverse.selection.dangling_references
    report["residuals"] = [
        "反向只做**项目级**规则：未绑定项目的数据（vault 实例自己的 activity/jobs/settings 等）"
        "不迁回主库",
        "主键相同且内容相同的行跳过（幂等）；内容不同的行**阻断**，需人工裁决后重跑",
        "不迁表（file_entries/file_locations/file_fts*/sqlite_*/schema_migrations）不读取、不写入；"
        "requirement_entries_fts 在主库侧只做 rebuild + integrity-check",
        "备份目录里的 main-before.db / vault-before.db 是含敏感数据的全量副本（仅供回滚）；"
        "确认迁移无误后应删除该目录或加密保管",
        "purge 不删 vault 库文件本身；vault 中不属于本次迁移集合的行（如 vault 实例活动）保留",
    ]


def _reverse_quiescence(
    main_watch: sqlite3.Connection,
    vault_watch: sqlite3.Connection,
    reverse: ReversePlan,
    main_data_version: int,
    vault_data_version: int,
) -> list[str]:
    """预检后两库是否被外部写过（``data_version`` + 逐表 count 双路径）。"""
    problems: list[str] = []
    live_main = int(main_watch.execute("PRAGMA data_version").fetchone()[0])
    live_vault = int(vault_watch.execute("PRAGMA data_version").fetchone()[0])
    if live_main != main_data_version:
        problems.append("主库在预检后发生变化（疑似实例仍在写）")
    if live_vault != vault_data_version:
        problems.append("vault 在预检后发生变化（疑似实例仍在写）")
    for name, expected in sorted(reverse.main_baseline_counts.items()):
        actual = _count_rows(main_watch, name)
        if actual != expected:
            problems.append(f"主库 {name} 行数 {expected} → {actual}")
    for name, expected in sorted(reverse.vault_baseline_counts.items()):
        actual = _count_rows(vault_watch, name)
        if actual != expected:
            problems.append(f"vault {name} 行数 {expected} → {actual}")
    return problems


def insert_into_main(
    main_db: Path,
    source_snapshot: Path,
    reverse: ReversePlan,
    main_watch: sqlite3.Connection,
    vault_watch: sqlite3.Connection,
    main_data_version: int,
    vault_data_version: int,
) -> dict[str, Any]:
    """把 vault 快照中的选中行**单事务**插入主库，并把迁回项目置 sensitive=1。"""
    conn = _connect_rw(main_db)
    stats: dict[str, Any] = {
        "tables": {},
        "inserted_rows": 0,
        "skipped_identical_rows": 0,
        "sensitive_projects_marked": 0,
        "sensitive_rows_marked": 0,
        "trigger_ddl": {},
        "triggers_restored": False,
        "fts_rebuilt": [],
        "fts_integrity_checked": [],
        "schema_unchanged": False,
        "new_foreign_key_violations": 0,
        "preexisting_fk_violations": sum(reverse.main_fk_baseline.values()),
        "table_formulas": {},
    }
    try:
        conn.execute("ATTACH DATABASE ? AS src", (_db_uri(source_snapshot, "ro"),))
        # 与正向 copy 同理：不打开 foreign_keys（源库可能有迁移前就存在的悬空引用），
        # 改为「父先子后 + foreign_key_check 增量为 0」机械校验。
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 0) 静止性：预检之后任何外部提交 ⇒ 回滚，不写任何行
            drift = _reverse_quiescence(
                main_watch, vault_watch, reverse, main_data_version, vault_data_version
            )
            if drift:
                raise MigrationError(
                    "预检后数据库发生变化（疑似实例仍在运行/写入）：" + "；".join(drift[:6])
                    + "。请停实例后重跑；本次未写入主库、未 purge vault。"
                )

            # 1) 基线：schema 指纹 / 外键 / 逐表计数
            schema_before = _fingerprint_schema(conn)
            fk_before = fk_violation_counts(conn)
            before_counts = {
                name: _count_rows(conn, name) for name in sorted(reverse.insert_order)
            }

            # 2) 捕获并临时摘除目标表上的触发器（事务内原样恢复）
            triggers = conn.execute(
                "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger' "
                f"AND tbl_name IN ({_placeholders(len(reverse.insert_order))}) ORDER BY name",
                _sorted_values(reverse.insert_order),
            ).fetchall()
            captured = [(str(n), str(t), str(s)) for n, t, s in triggers]
            stats["trigger_ddl"] = {n: s for n, _t, s in captured}
            for name, _tbl, _sql in captured:
                conn.execute(f"DROP TRIGGER {_qi(name)}")

            # 3) 父先子后插入（同主键已存在 ⇒ 跳过并计数）
            for name in reverse.insert_order:
                table = reverse.vault_schema.tables[name]
                columns = reverse.copied_columns[name]
                col_sql = ", ".join(_qi(c) for c in columns)
                pk = [c for c in table.pk_columns if c in columns]
                rowids = _sorted_values(reverse.selection.tables[name].copy_rows)
                inserted = 0
                for chunk in _chunked(rowids):
                    not_exists = ""
                    if pk:
                        conditions = " AND ".join(
                            f"d.{_qi(c)} = s.{_qi(c)}" for c in pk
                        )
                        not_exists = (
                            f" AND NOT EXISTS (SELECT 1 FROM main.{_qi(name)} AS d "
                            f"WHERE {conditions})"
                        )
                    sql = (
                        f"INSERT INTO main.{_qi(name)} ({col_sql}) "
                        f"SELECT {col_sql} FROM src.{_qi(name)} AS s "
                        f"WHERE s.rowid IN ({_placeholders(len(chunk))}){not_exists}"
                    )
                    inserted += int(conn.execute(sql, list(chunk)).rowcount)
                skipped = len(rowids) - inserted
                stats["tables"][name] = {
                    "planned_rows": len(rowids),
                    "inserted_rows": inserted,
                    "skipped_identical_rows": skipped,
                    "main_total_after": _count_rows(conn, name),
                }
                stats["inserted_rows"] += inserted
                stats["skipped_identical_rows"] += skipped

            # 4) 受影响 FTS rebuild + integrity-check（触发器已摘除，索引必与内容一致）
            affected = set(reverse.insert_order)
            for fts_name, content_table in _fts_tables(conn):
                if content_table in affected:
                    conn.execute(f"INSERT INTO {_qi(fts_name)}({_qi(fts_name)}) VALUES('rebuild')")
                    conn.execute(
                        f"INSERT INTO {_qi(fts_name)}({_qi(fts_name)}) VALUES('integrity-check')"
                    )
                    stats["fts_rebuilt"].append(fts_name)
                    stats["fts_integrity_checked"].append(fts_name)

            # 5) 原样重建触发器 + 逐字校验
            for name, _tbl, sql in captured:
                conn.execute(sql)
            restored = {
                str(row[0]): str(row[1])
                for row in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'")
            }
            stats["triggers_restored"] = all(
                restored.get(name) == sql for name, _tbl, sql in captured
            )
            if not stats["triggers_restored"]:
                raise MigrationError("触发器未能按原 DDL 恢复，回滚。")

            # 6) 敏感标记：迁回的项目置 sensitive=1（同值不写 ⇒ 重复 apply 零写入）
            sensitive_ids = _sorted_values(reverse.sensitive_ids)
            marked = 0
            for chunk in _chunked(sensitive_ids):
                sql = (
                    f"UPDATE projects SET sensitive = 1 "
                    f"WHERE id IN ({_placeholders(len(chunk))}) AND COALESCE(sensitive, 0) = 0"
                )
                marked += int(conn.execute(sql, list(chunk)).rowcount)
            stats["sensitive_projects_marked"] = marked
            stats["sensitive_rows_marked"] = marked

            # 6b) 事务内确认：选中的敏感项目**全部**已置 1（不等到 COMMIT 后才发现）
            verified_marked = 0
            for chunk in _chunked(_sorted_values(reverse.sensitive_ids)):
                verified_marked += int(
                    conn.execute(
                        f"SELECT count(*) FROM projects WHERE sensitive = 1 "
                        f"AND id IN ({_placeholders(len(chunk))})",
                        list(chunk),
                    ).fetchone()[0]
                )
            stats["sensitive_ids_marked_verified"] = verified_marked
            if verified_marked != len(reverse.sensitive_ids):
                raise MigrationError(
                    f"置 sensitive=1 后校验失败：{verified_marked}/{len(reverse.sensitive_ids)} "
                    f"个项目已标记，回滚。"
                )

            # 7) 事务内复核：schema / 外键 / 逐表公式
            schema_after = _fingerprint_schema(conn)
            stats["schema_unchanged"] = schema_after == schema_before
            if not stats["schema_unchanged"]:
                raise MigrationError("插入前后 schema 指纹不一致（触发器未完全恢复），回滚。")

            fk_after = fk_violation_counts(conn)
            new_violations = new_fk_violations(fk_before, fk_after)
            stats["new_foreign_key_violations"] = sum(new_violations.values())
            if new_violations:
                raise MigrationError(
                    f"插入后出现 {sum(new_violations.values())} 处**新增**外键违规"
                    f"（样例 {list(new_violations.items())[:5]}），回滚。"
                )

            formulas: dict[str, Any] = {}
            for name in sorted(reverse.insert_order):
                info = stats["tables"][name]
                after = _count_rows(conn, name)
                info["main_total_after"] = after
                ok = (
                    info["inserted_rows"] + info["skipped_identical_rows"]
                    == info["planned_rows"]
                    and before_counts[name] + info["inserted_rows"] == after
                )
                formulas[name] = {
                    "before": before_counts[name],
                    "inserted": info["inserted_rows"],
                    "skipped_identical": info["skipped_identical_rows"],
                    "after": after,
                    "planned": info["planned_rows"],
                    "formula": f"{before_counts[name]} + {info['inserted_rows']} = {after}",
                    "formula_ok": bool(ok),
                }
                if not ok:
                    raise MigrationError(
                        f"{name} 计数公式不成立（before {before_counts[name]} + inserted "
                        f"{info['inserted_rows']} ≠ after {after}），回滚。"
                    )
            stats["table_formulas"] = formulas
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        try:
            conn.execute("DETACH DATABASE src")
        except sqlite3.Error:
            pass
        conn.close()
    return stats


def _content_digests(conn: sqlite3.Connection, schema: Schema) -> dict[str, str]:
    """逐表全行内容 sha256（用于「某库一行没变」的机械断言）。"""
    out: dict[str, str] = {}
    for name in sorted(schema.tables):
        digest = hashlib.sha256()
        for row in conn.execute(f"SELECT * FROM {_qi(name)} ORDER BY rowid"):
            digest.update(repr(tuple(row)).encode("utf-8", "surrogatepass"))
        out[name] = digest.hexdigest()
    return out


def _rowid_fingerprint(conn: sqlite3.Connection, table: str) -> dict[str, Any]:
    row = conn.execute(
        f"SELECT count(*), COALESCE(sum(rowid), 0), COALESCE(max(rowid), 0) FROM {_qi(table)}"
    ).fetchone()
    return {"rows": int(row[0]), "rowid_sum": int(row[1]), "max_rowid": int(row[2])}


def verify_reverse_after_apply(
    main_db: Path,
    vault_db: Path,
    main_before: Path,
    vault_before: Path,
    reverse: ReversePlan,
    insert_stats: dict[str, Any],
) -> dict[str, Any]:
    """只读复核：计数公式 / 敏感归属 / FK / schema / 触发器 / FTS / 不迁表 / vault 未动。"""
    checks: dict[str, Any] = {}
    main = _connect_ro(main_db)
    main_before_conn = _connect_ro(main_before)
    vault = _connect_ro(vault_db)
    vault_before_conn = _connect_ro(vault_before)
    try:
        # ── 主库：行数公式 ───────────────────────────────────────────────
        formulas: dict[str, Any] = {}
        for name, info in sorted(insert_stats.get("table_formulas", {}).items()):
            after = _count_rows(main, name)
            before = _count_rows(main_before_conn, name)
            ok = after == before + info["inserted"] and after == info["after"]
            formulas[name] = {
                "before": before,
                "inserted": info["inserted"],
                "after": after,
                "expected": info["after"],
                "ok": ok,
            }
        checks["table_formulas"] = formulas
        checks["count_formulas_ok"] = all(item["ok"] for item in formulas.values())

        # ── 敏感标记与归属 ──────────────────────────────────────────────
        marked = {
            str(row[0])
            for row in main.execute("SELECT id FROM projects WHERE COALESCE(sensitive,0) = 1")
        }
        checks["main_sensitive_flag_count"] = len(marked)
        checks["sensitive_ids"] = sorted(reverse.sensitive_ids)
        checks["sensitive_ids_all_marked"] = reverse.sensitive_ids <= marked
        checks["sensitive_flag_count_matches"] = len(marked) == len(reverse.sensitive_ids)
        checks["main_projects_total"] = _count_rows(main, "projects")
        checks["main_sensitive_projects_present"] = len(find_sensitive_projects(main)[0])

        # ── vault 每一行都已进主库且内容一致（复用冲突检测：应全部 identical）──
        identical, divergent = _detect_conflicts(
            vault, main, reverse, ignore_columns=MANAGED_COLUMNS
        )
        missing = {
            name: len(tp.copy_rows) - len(identical.get(name, set()))
            for name, tp in reverse.selection.tables.items()
            if tp.copy_rows
        }
        missing = {name: count for name, count in missing.items() if count}
        checks["vault_rows_missing_in_main"] = missing
        checks["vault_rows_all_present_in_main"] = not missing
        checks["divergent_conflicts_after_apply"] = len(divergent)

        checks["main_integrity_check"] = [
            str(row[0]) for row in main.execute("PRAGMA integrity_check")
        ]
        checks["main_fk_violations_total"] = sum(fk_violation_counts(main).values())
        checks["main_new_fk_violations"] = insert_stats.get("new_foreign_key_violations", 0)
        checks["main_schema_unchanged"] = (
            _fingerprint_schema(main) == _fingerprint_schema(main_before_conn)
        )
        checks["main_triggers_unchanged"] = (
            {
                str(n): str(s)
                for n, s in main.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'")
            }
            == {
                str(n): str(s)
                for n, s in main_before_conn.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type='trigger'"
                )
            }
        )

        # ── 不迁表（本机文件索引）：计数 + rowid 指纹不变 ──────────────────
        excluded_counts: dict[str, int] = {}
        excluded_unchanged = True
        for name in sorted(EXCLUDED_TABLE_NAMES):
            exists = main.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (name,)
            ).fetchone()
            if not exists:
                continue
            excluded_counts[name] = _count_rows(main, name)
            if _rowid_fingerprint(main, name) != _rowid_fingerprint(main_before_conn, name):
                excluded_unchanged = False
        checks["excluded_table_counts"] = excluded_counts
        checks["excluded_tables_unchanged"] = excluded_unchanged

        # ── FTS：迁回内容可检索；integrity-check 已在插入事务内通过 ────────
        fts_checked = set(insert_stats.get("fts_integrity_checked") or [])
        affected = set(reverse.insert_order)
        fts_required = {
            name for name, content in _fts_tables(main) if content in affected
        }
        checks["fts_integrity_ok"] = fts_required <= fts_checked
        sample_tokens: list[str] = []
        for name in sorted(reverse.selection.tables):
            tp = reverse.selection.tables[name]
            if not tp.copy_rows:
                continue
            table = reverse.vault_schema.tables[name]
            if "verbatim" not in table.column_names:
                continue
            columns = ["verbatim"]
            rows = _rows_with_columns(vault, table, columns, tp.copy_rows)
            for _rowid, values in rows:
                tokens = re.findall(r"[A-Za-z0-9_]+", str(values[0] or ""))
                if tokens and len(sample_tokens) < 5:
                    sample_tokens.append(max(tokens, key=len))
            if sample_tokens:
                break
        fts_hits = 0
        for token in sample_tokens:
            if main.execute(
                "SELECT rowid FROM requirement_entries_fts WHERE requirement_entries_fts MATCH ?",
                (f'"{token}"',),
            ).fetchall():
                fts_hits += 1
        checks["fts_search_checked"] = sample_tokens
        checks["fts_search_hits"] = fts_hits
        checks["fts_search_ok"] = bool(sample_tokens) and fts_hits == len(sample_tokens)

        # ── vault：未 purge 时必须一行未动 ──────────────────────────────
        checks["vault_integrity_check"] = [
            str(row[0]) for row in vault.execute("PRAGMA integrity_check")
        ]
        checks["vault_counts_unchanged_vs_before"] = all(
            _count_rows(vault, name) == _count_rows(vault_before_conn, name)
            for name in reverse.vault_schema.tables
        )
        checks["vault_content_unchanged_vs_before"] = (
            _content_digests(vault, reverse.vault_schema)
            == _content_digests(vault_before_conn, reverse.vault_schema)
        )
        checks["vault_schema_unchanged_vs_before"] = (
            _fingerprint_schema(vault) == _fingerprint_schema(vault_before_conn)
        )
    finally:
        main.close()
        main_before_conn.close()
        vault.close()
        vault_before_conn.close()
    return checks


def _reverse_problems(checks: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    if checks.get("count_formulas_ok") is not True:
        problems.append("逐表计数公式不成立")
    if checks.get("sensitive_ids_all_marked") is not True:
        problems.append("有迁回项目没有 sensitivity=1")
    if checks.get("sensitive_flag_count_matches") is not True:
        problems.append(
            f"sensitive=1 计数 {checks.get('main_sensitive_flag_count')} ≠ 迁回项目数 "
            f"{len(checks.get('sensitive_ids') or [])}"
        )
    if checks.get("vault_rows_all_present_in_main") is not True:
        problems.append(f"vault 行未全部进主库：{checks.get('vault_rows_missing_in_main')}")
    if checks.get("divergent_conflicts_after_apply"):
        problems.append(f"主库存在内容不同的同主键行 {checks['divergent_conflicts_after_apply']}")
    if checks.get("main_integrity_check") != ["ok"]:
        problems.append(f"主库 integrity_check={checks.get('main_integrity_check')}")
    if checks.get("main_new_fk_violations"):
        problems.append(f"主库新增外键违规 {checks['main_new_fk_violations']} 处")
    if checks.get("main_schema_unchanged") is False:
        problems.append("主库 schema 指纹变化")
    if checks.get("main_triggers_unchanged") is False:
        problems.append("主库触发器未原样恢复")
    if checks.get("excluded_tables_unchanged") is False:
        problems.append("不迁表（file_entries/file_locations）发生变化")
    if checks.get("fts_integrity_ok") is False:
        problems.append("FTS integrity-check 未覆盖/未通过")
    if checks.get("fts_search_ok") is False:
        problems.append("FTS 搜不到迁回内容")
    if checks.get("vault_integrity_check") != ["ok"]:
        problems.append(f"vault integrity_check={checks.get('vault_integrity_check')}")
    if checks.get("vault_counts_unchanged_vs_before") is False:
        problems.append("vault 行数在未 purge 的 apply 中发生变化")
    if checks.get("vault_content_unchanged_vs_before") is False:
        problems.append("vault 内容在未 purge 的 apply 中发生变化")
    if checks.get("vault_schema_unchanged_vs_before") is False:
        problems.append("vault schema 指纹变化")
    return problems


def purge_vault(
    vault_db: Path,
    main_db: Path,
    reverse: ReversePlan,
) -> dict[str, Any]:
    """删除 vault 中已迁回的行（单事务；叶子先删；触发器摘除/原样恢复；FTS rebuild）。"""
    order = list(reversed(reverse.insert_order))
    conn = _connect_rw(vault_db)
    stats: dict[str, Any] = {
        "tables": {},
        "deleted_rows": 0,
        "not_deleted_missing_in_main": 0,
        "trigger_ddl": {},
        "triggers_restored": False,
        "fts_rebuilt": [],
        "schema_unchanged": False,
        "new_foreign_key_violations": 0,
        "table_formulas": {},
    }
    try:
        conn.execute("ATTACH DATABASE ? AS mn", (_db_uri(main_db, "ro"),))
        conn.execute("BEGIN IMMEDIATE")
        try:
            schema_before = _fingerprint_schema(conn)
            fk_before = fk_violation_counts(conn)
            before_counts = {name: _count_rows(conn, name) for name in order}

            triggers = conn.execute(
                "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger' "
                f"AND tbl_name IN ({_placeholders(len(order))}) ORDER BY name",
                _sorted_values(order),
            ).fetchall()
            captured = [(str(n), str(t), str(s)) for n, t, s in triggers]
            stats["trigger_ddl"] = {n: s for n, _t, s in captured}
            for name, _tbl, _sql in captured:
                conn.execute(f"DROP TRIGGER {_qi(name)}")

            for name in order:
                table = reverse.vault_schema.tables[name]
                pk = [c for c in table.pk_columns if c in reverse.copied_columns.get(name, [])]
                rowids = _sorted_values(reverse.selection.tables[name].copy_rows)
                deleted = 0
                for chunk in _chunked(rowids):
                    guard = ""
                    if pk:
                        conditions = " AND ".join(
                            f'd.{_qi(c)} = {_qi(name)}.{_qi(c)}' for c in pk
                        )
                        guard = (
                            f" AND EXISTS (SELECT 1 FROM mn.{_qi(name)} AS d "
                            f"WHERE {conditions})"
                        )
                    sql = (
                        f"DELETE FROM {_qi(name)} WHERE rowid IN "
                        f"({_placeholders(len(chunk))}){guard}"
                    )
                    deleted += int(conn.execute(sql, list(chunk)).rowcount)
                stats["tables"][name] = {
                    "planned_rows": len(rowids),
                    "deleted_rows": deleted,
                    "remaining_rows": _count_rows(conn, name),
                }
                stats["deleted_rows"] += deleted
                stats["not_deleted_missing_in_main"] += len(rowids) - deleted

            affected = set(order)
            for fts_name, content_table in _fts_tables(conn):
                if content_table in affected:
                    conn.execute(f"INSERT INTO {_qi(fts_name)}({_qi(fts_name)}) VALUES('rebuild')")
                    conn.execute(
                        f"INSERT INTO {_qi(fts_name)}({_qi(fts_name)}) VALUES('integrity-check')"
                    )
                    stats["fts_rebuilt"].append(fts_name)

            for name, _tbl, sql in captured:
                conn.execute(sql)
            restored = {
                str(row[0]): str(row[1])
                for row in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'")
            }
            stats["triggers_restored"] = all(
                restored.get(name) == sql for name, _tbl, sql in captured
            )
            if not stats["triggers_restored"]:
                raise MigrationError("vault 触发器未能按原 DDL 恢复，回滚 purge。")

            schema_after = _fingerprint_schema(conn)
            stats["schema_unchanged"] = schema_after == schema_before
            if not stats["schema_unchanged"]:
                raise MigrationError("vault purge 前后 schema 指纹不一致，回滚 purge。")

            fk_after = fk_violation_counts(conn)
            stats["new_foreign_key_violations"] = sum(
                new_fk_violations(fk_before, fk_after).values()
            )
            if stats["new_foreign_key_violations"]:
                raise MigrationError("vault purge 后出现新增外键违规，回滚 purge。")

            formulas: dict[str, Any] = {}
            for name in order:
                info = stats["tables"][name]
                after = _count_rows(conn, name)
                info["remaining_rows"] = after
                ok = before_counts[name] - info["deleted_rows"] == after
                formulas[name] = {
                    "before": before_counts[name],
                    "deleted": info["deleted_rows"],
                    "after": after,
                    "formula": f"{before_counts[name]} - {info['deleted_rows']} = {after}",
                    "formula_ok": bool(ok),
                }
                if not ok:
                    raise MigrationError(f"vault {name} purge 计数公式不成立，回滚 purge。")
            stats["table_formulas"] = formulas
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        try:
            conn.execute("DETACH DATABASE mn")
        except sqlite3.Error:
            pass
        conn.close()
    return stats


def run_reverse_dry_run(main_db: Path, vault_db: Path, backup_root: Path) -> dict[str, Any]:
    report = _base_report("dry-run", main_db, vault_db, backup_root, direction="reverse")
    _start_step(report, "preflight")
    main = _connect_ro(main_db)
    vault = _connect_ro(vault_db)
    try:
        main_schema = load_schema(main)
        vault_schema = load_schema(vault)
        reverse = build_reverse_plan(main, vault, main_schema, vault_schema)
        main_version = _schema_version(main)
        vault_version = _schema_version(vault)
    finally:
        main.close()
        vault.close()
    _fill_reverse_plan_report(report, reverse)
    report["schema"] = {"main_migration": main_version, "vault_migration": vault_version}
    nothing = not reverse.vault_sensitive and not reverse.vault_non_sensitive_count
    report["status"] = "nothing_to_migrate" if nothing else "dry_run_ok"
    report["exit_code"] = EXIT_OK
    _record_step(report, "preflight", "done")
    return report


def run_reverse_apply(
    main_db: Path, vault_db: Path, backup_root: Path, purge_vault_rows: bool
) -> dict[str, Any]:
    report = _base_report("apply", main_db, vault_db, backup_root, direction="reverse")
    backup_dir: Path | None = None
    main_watch: sqlite3.Connection | None = None
    vault_watch: sqlite3.Connection | None = None
    try:
        _start_step(report, "preflight")
        main_watch = _connect_ro(main_db)
        vault_watch = _connect_ro(vault_db)
        main_data_version = int(main_watch.execute("PRAGMA data_version").fetchone()[0])
        vault_data_version = int(vault_watch.execute("PRAGMA data_version").fetchone()[0])
        sensitive, others = find_sensitive_projects(vault_watch)
        if not sensitive and not others:
            report["status"] = "nothing_to_migrate"
            report["exit_code"] = EXIT_OK
            report["vault_sensitive_project_count"] = 0
            _record_step(report, "preflight", "skipped", reason="nothing_to_migrate")
            return report
        _record_step(report, "preflight", "done", vault_sensitive_project_count=len(sensitive))

        # 1) 备份主库 + vault；校验失败即止（不做任何写入）
        _start_step(report, "backup")
        backup_dir = _create_backup_dir(backup_root)
        main_before = backup_dir / "main-before.db"
        vault_before = backup_dir / "vault-before.db"
        report["backup"]["dir"] = str(backup_dir)
        _progress(f"备份主库 → {main_before}")
        report["backup"]["main"] = backup_database(main_db, main_before, "主库")
        _progress(
            f"主库备份完成（page_count={report['backup']['main']['page_count']}，integrity=ok）"
        )
        _progress(f"备份 vault → {vault_before}")
        report["backup"]["vault"] = backup_database(vault_db, vault_before, "vault")
        _record_step(report, "backup", "done")

        # 2) 在备份快照上生成计划（与正向「快照上计划」同款：执行时再验静止性）
        _start_step(report, "plan")
        snapshot_main = _connect_ro(main_before)
        snapshot_vault = _connect_ro(vault_before)
        try:
            main_schema = load_schema(snapshot_main)
            vault_schema = load_schema(snapshot_vault)
            reverse = build_reverse_plan(snapshot_main, snapshot_vault, main_schema, vault_schema)
            main_version = _schema_version(snapshot_main)
            vault_version = _schema_version(snapshot_vault)
        finally:
            snapshot_main.close()
            snapshot_vault.close()
        _fill_reverse_plan_report(report, reverse)
        report["schema"] = {"main_migration": main_version, "vault_migration": vault_version}
        if not reverse.vault_sensitive and not reverse.vault_non_sensitive_count:
            report["status"] = "nothing_to_migrate"
            report["exit_code"] = EXIT_OK
            _record_step(report, "plan", "skipped", reason="nothing_to_migrate")
            return report
        _record_step(report, "plan", "done")
        if report["blockers"]:
            report["status"] = "blocked"
            report["exit_code"] = EXIT_FAILED
            _fill_missing_steps(report, _REVERSE_APPLY_STEPS)
            return report

        # 3) 静止性：预检后（备份前）两库不能被写过
        _start_step(report, "quiescence_check")
        drift = _reverse_quiescence(
            main_watch, vault_watch, reverse, main_data_version, vault_data_version
        )
        if drift:
            report["status"] = "blocked"
            report["exit_code"] = EXIT_FAILED
            report["error"] = (
                "预检后数据库发生变化（疑似实例仍在运行/写入）：" + "；".join(drift[:8])
                + "。请停止实例后重跑；本次未写主库、未 purge vault。"
            )
            _record_step(report, "quiescence_check", "failed", drift=drift[:8])
            _fill_missing_steps(report, _REVERSE_APPLY_STEPS)
            return report
        _record_step(report, "quiescence_check", "done")

        # 4) 单事务插入主库（插完同一事务内置 sensitive=1）
        _progress(
            f"开始插入主库（单事务）：计划 {reverse.planned_total} 行，"
            f"其中已存在跳过 {reverse.identical_total} 行"
        )
        _start_step(report, "insert_into_main")
        insert_stats = insert_into_main(
            main_db, vault_before, reverse,
            main_watch, vault_watch, main_data_version, vault_data_version,
        )
        report["insert"] = insert_stats
        _progress(
            f"主库插入完成：插入 {insert_stats['inserted_rows']} 行，跳过已存在 "
            f"{insert_stats['skipped_identical_rows']} 行，置 sensitive=1 "
            f"{insert_stats['sensitive_projects_marked']} 个项目（已提交）"
        )
        _record_step(
            report, "insert_into_main", "done",
            inserted_rows=insert_stats["inserted_rows"],
            skipped_identical_rows=insert_stats["skipped_identical_rows"],
        )

        # 5) 只读复核
        _progress("开始复核（计数公式 / 敏感标记 / FK / schema / 触发器 / FTS / vault）…")
        _start_step(report, "verify")
        checks = verify_reverse_after_apply(
            main_db, vault_db, main_before, vault_before, reverse, insert_stats
        )
        report["checks"] = checks
        problems = _reverse_problems(checks)
        _record_step(report, "verify", "done" if not problems else "failed", problems=problems)
        if problems:
            report["status"] = "failed"
            report["exit_code"] = EXIT_FAILED
            report["error"] = "复核未通过：" + "；".join(problems)
            report["purge"] = {
                "performed": False,
                "reason": "复核未通过，拒绝 purge（vault 保留作回滚）",
            }
            _fill_missing_steps(report, _REVERSE_APPLY_STEPS)
            return report

        # 6) 可选 purge（默认关；只在全部复核通过后执行）
        if purge_vault_rows:
            _progress("复核全过，开始 purge vault 已迁回行（单事务）…")
            _start_step(report, "purge_vault")
            purge_stats = purge_vault(vault_db, main_db, reverse)
            report["purge"] = {"performed": True, **purge_stats}
            purge_problems: list[str] = []
            if purge_stats["not_deleted_missing_in_main"]:
                purge_problems.append(
                    f"{purge_stats['not_deleted_missing_in_main']} 行在主库找不到同主键，"
                    f"已留在 vault"
                )
            if not purge_stats["schema_unchanged"]:
                purge_problems.append("vault schema 指纹变化")
            if not purge_stats["triggers_restored"]:
                purge_problems.append("vault 触发器未原样恢复")
            if purge_stats["new_foreign_key_violations"]:
                purge_problems.append(
                    f"vault purge 后新增外键违规 {purge_stats['new_foreign_key_violations']} 处"
                )
            _record_step(report, "purge_vault", "done" if not purge_problems else "failed")
            _progress(f"vault purge 完成：删除 {purge_stats['deleted_rows']} 行")
            if purge_problems:
                report["status"] = "failed"
                report["exit_code"] = EXIT_FAILED
                report["error"] = "主库迁移已提交，但 vault purge 复核未通过：" + "；".join(purge_problems)
                return report
        else:
            report["purge"] = {
                "performed": False,
                "reason": "未指定 --purge-vault：vault 暂留作回滚；确认无误后可加 --purge-vault 重跑（幂等）",
            }
        report["status"] = "applied"
        report["exit_code"] = EXIT_OK
        return report
    except MigrationError as exc:
        report["status"] = "failed"
        report["exit_code"] = exc.exit_code
        report["error"] = str(exc)
        for step in report["steps"]:
            if step.get("status") == "running":
                step["status"] = "failed"
        _fill_missing_steps(report, _REVERSE_APPLY_STEPS)
        return report
    except sqlite3.Error as exc:
        report["status"] = "failed"
        report["exit_code"] = EXIT_USAGE
        hint = "（疑似实例仍在运行占着库；请停 8010/8012 后重跑）" if "locked" in str(exc).lower() else ""
        report["error"] = f"SQLite 错误：{exc}{hint}"
        for step in report["steps"]:
            if step.get("status") == "running":
                step["status"] = "failed"
        _fill_missing_steps(report, _REVERSE_APPLY_STEPS)
        return report
    except Exception as exc:  # noqa: BLE001 - 兜底：绝不吞错
        report["status"] = "failed"
        report["exit_code"] = EXIT_FAILED
        report["error"] = f"未预期错误：{type(exc).__name__}: {exc}"
        for step in report["steps"]:
            if step.get("status") == "running":
                step["status"] = "failed"
        _fill_missing_steps(report, _REVERSE_APPLY_STEPS)
        return report
    finally:
        for conn in (main_watch, vault_watch):
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
        if backup_dir is not None:
            try:
                _write_report(report, backup_dir / "migration-report.json")
            except OSError:
                pass


def _render_human_reverse(report: dict[str, Any]) -> str:
    lines: list[str] = []
    mode = report["mode"]
    title = "dry-run（只读）" if mode == "dry-run" else "apply（先备份，后反向迁移）"
    lines.append(f"=== Tridea 敏感项目反向迁移（vault → 主库）— {title} ===")
    lines.append(f"主库  : {report['main_db']}")
    lines.append(f"vault : {report['vault_db']}")
    rule = report["rule"]
    lines.append(
        f"规则  : {' / '.join(rule['fields'])} 含 \"{rule['contains']}\"（不区分大小写）"
    )

    if report["status"] == "nothing_to_migrate":
        lines.append("")
        lines.append("nothing to migrate：vault 中没有可迁回的项目；两库均未写入。")
        if report.get("error"):
            lines.append(f"error : {report['error']}")
        return "\n".join(lines)

    lines.append("")
    lines.append(
        f"命中  : {report['vault_sensitive_project_count']} 个 vault 敏感项目"
        f"（vault 非敏感项目 {report['vault_non_sensitive_project_count']} 个，应为 0）"
    )
    for project in report["vault_sensitive_projects"][:50]:
        lines.append(f"  - {project['id']}  {project['name']}  ({project['slug']})")
    if report["vault_sensitive_project_count"] > 50:
        lines.append(f"  … 其余 {report['vault_sensitive_project_count'] - 50} 个见 JSON 报告")

    lines.append("")
    lines.append("按表计划（vault → 主库；只列 vault 有行或计划有行的表）：")
    name_width = max(
        [28]
        + [len(str(item["table"])) for item in report["tables"]]
        + [len(str(name)) for name in (report.get("insert") or {}).get("tables", {})]
    )
    lines.append(
        f"  {'表':{name_width}s} {'vault行数':>10s} {'待插入':>8s} "
        f"{'已存在跳过':>10s} {'内容冲突':>8s}"
    )
    listed = 0
    for item in report["tables"]:
        listed += 1
        lines.append(
            f"  {item['table']:{name_width}s} {_format_int(item['vault_rows']):>10s} "
            f"{_format_int(item['insert_rows']):>8s} "
            f"{_format_int(item['conflict_identical_rows']):>10s} "
            f"{_format_int(item['conflict_divergent_rows']):>8s}"
        )
    if not listed:
        lines.append("  （没有需要迁回的行）")
    totals = report["totals"]
    lines.append(
        f"  合计：vault 待迁 {_format_int(totals.get('planned_rows', 0))} 行 → "
        f"待插入 {_format_int(totals.get('insert_rows', 0))} 行；已存在跳过（内容相同）"
        f"{_format_int(totals.get('conflict_identical_rows', 0))}；内容冲突 "
        f"{_format_int(totals.get('conflict_divergent_rows', 0))}"
    )
    not_migrated = [
        item["table"] for item in (report.get("excluded_tables") or [])
        if item.get("kind") == "not_migrated"
    ]
    if not_migrated:
        lines.append("不迁表（未读取、未写）: " + ", ".join(not_migrated))
    if report.get("schema"):
        lines.append(
            "schema: "
            f"主库 migration={report['schema'].get('main_migration')} ｜ "
            f"vault migration={report['schema'].get('vault_migration')}"
        )
    if report.get("warnings"):
        lines.append("")
        lines.append("警告:")
        for warning in report["warnings"]:
            lines.append(f"  ! {warning}")
    if report.get("blockers"):
        lines.append("")
        lines.append("阻断项（apply 会拒绝执行，需人工裁决）:")
        for blocker in report["blockers"]:
            lines.append(f"  x {blocker}")

    backup = report.get("backup") or {}
    if backup:
        lines.append("")
        for key in ("main", "vault"):
            info = backup.get(key) or {}
            if info:
                lines.append(
                    f"备份 {key}: {info['path']}"
                    f"（{_format_int(info['size_bytes'])} B；page_count "
                    f"{info['page_count']} = 源 {info['source_page_count']}；"
                    f"integrity {info['integrity_check']}）"
                )
    insert = report.get("insert") or {}
    if insert:
        lines.append("")
        lines.append(
            f"[主库插入] 插入 {_format_int(insert.get('inserted_rows', 0))} 行；"
            f"跳过已存在（内容相同）{_format_int(insert.get('skipped_identical_rows', 0))} 行；"
            f"置 sensitive=1 {insert.get('sensitive_projects_marked', 0)} 个项目；"
            f"新增外键违规 {insert.get('new_foreign_key_violations', 0)} "
            f"（原有 {insert.get('preexisting_fk_violations', 0)} 处）；"
            f"schema 未变 {insert.get('schema_unchanged')}；"
            f"触发器事务内摘除/原样恢复 {len(insert.get('trigger_ddl') or {})} 个；"
            f"FTS rebuild {insert.get('fts_rebuilt')}"
        )
        for name, info in sorted((insert.get("tables") or {}).items()):
            lines.append(
                f"  {name:{name_width}s} 计划 {info['planned_rows']:>7d} "
                f"插入 {info['inserted_rows']:>7d} "
                f"跳过 {info['skipped_identical_rows']:>5d} → 主库共 {info['main_total_after']}"
            )
    purge = report.get("purge") or {}
    if purge:
        lines.append("")
        if purge.get("performed"):
            lines.append(
                f"[vault purge] 删除 {_format_int(purge.get('deleted_rows', 0))} 行；"
                f"未删（主库找不到同主键）{purge.get('not_deleted_missing_in_main', 0)} 行；"
                f"schema 未变 {purge.get('schema_unchanged')}；"
                f"触发器原样恢复 {purge.get('triggers_restored')}"
            )
        else:
            lines.append(f"[vault] 未 purge：{purge.get('reason', '')}")

    checks = report.get("checks") or {}
    if checks:
        lines.append("")
        lines.append("复核:")
        lines.append(
            f"  主库项目 {checks.get('main_projects_total')} "
            f"（sensitive=1 计数 {checks.get('main_sensitive_flag_count')}，"
            f"应为 {len(checks.get('sensitive_ids') or [])}）｜ "
            f"计数公式全 PASS {checks.get('count_formulas_ok')} ｜ "
            f"vault 行全在主库 {checks.get('vault_rows_all_present_in_main')} ｜ "
            f"integrity {checks.get('main_integrity_check')} ｜ "
            f"新增外键违规 {checks.get('main_new_fk_violations', 0)} ｜ "
            f"schema 未变 {checks.get('main_schema_unchanged')} ｜ "
            f"触发器未变 {checks.get('main_triggers_unchanged')} ｜ "
            f"不迁表未动 {checks.get('excluded_tables_unchanged')} ｜ "
            f"FTS {checks.get('fts_search_hits')}/{len(checks.get('fts_search_checked') or [])}"
        )
        lines.append(
            f"  vault 行数未变 {checks.get('vault_counts_unchanged_vs_before')} ｜ "
            f"vault 内容未变 {checks.get('vault_content_unchanged_vs_before')} ｜ "
            f"vault integrity {checks.get('vault_integrity_check')}"
        )

    if report.get("error"):
        lines.append("")
        lines.append(f"错误: {report['error']}")
    if mode == "apply" and report.get("steps"):
        lines.append("")
        lines.append("步骤（已做/未做）:")
        for step in report["steps"]:
            lines.append(f"  - {step['name']}: {step['status']}")

    lines.append("")
    if report["status"] == "dry_run_ok":
        lines.append("结论: dry-run 完成，未写入任何数据库。")
    elif report["status"] == "applied":
        lines.append("结论: 反向迁移完成（主库已插入、sensitive 已标记、复核通过）。")
    elif report["status"] == "blocked":
        lines.append("结论: 被阻断，未写入任何数据库；处理阻断项后再跑 dry-run。")
    elif report["status"] == "failed":
        lines.append("结论: 执行失败/已回滚；备份保留，主库与 vault 状态见步骤与错误。")
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════════════
# 两种模式
# ══════════════════════════════════════════════════════════════════════════════

def run_dry_run(main_db: Path, vault_db: Path, backup_root: Path) -> dict[str, Any]:
    report = _base_report("dry-run", main_db, vault_db, backup_root)
    _start_step(report, "preflight")
    main = _connect_ro(main_db)
    try:
        schema = load_schema(main)
        plan = build_plan(main, schema)
        main_version = _schema_version(main)
    finally:
        main.close()
    _fill_plan_report(report, plan)

    vault = _connect_ro(vault_db)
    try:
        vault_schema = load_schema(vault)
        vault_info = inspect_vault(vault, vault_schema, plan.sensitive_ids)
        vault_version = _schema_version(vault)
        compat_errors, compat_warnings = check_schema_compat(schema, vault_schema, plan.tables)
    finally:
        vault.close()
    report["vault"] = vault_info
    report["schema"] = {"main_migration": main_version, "vault_migration": vault_version}
    report["warnings"].extend(compat_warnings)
    report["blockers"].extend(compat_errors)
    report["blockers"].extend(_vault_blockers(vault_info))
    report["status"] = "dry_run_ok"
    report["exit_code"] = EXIT_OK
    _record_step(report, "preflight", "done")
    return report


def run_apply(main_db: Path, vault_db: Path, backup_root: Path) -> dict[str, Any]:
    report = _base_report("apply", main_db, vault_db, backup_root)
    try:
        _start_step(report, "preflight")
        main_ro = _connect_ro(main_db)
        try:
            sensitive, _others = find_sensitive_projects(main_ro)
        finally:
            main_ro.close()
        if not sensitive:
            report["status"] = "nothing_to_migrate"
            report["exit_code"] = EXIT_OK
            _record_step(report, "preflight", "skipped", reason="nothing_to_migrate")
            return report
        _record_step(report, "preflight", "done", sensitive_project_count=len(sensitive))

        # 1) 备份（主库 + vault），校验失败即止
        _start_step(report, "backup")
        backup_dir = _create_backup_dir(backup_root)
        main_before = backup_dir / "main-before.db"
        vault_before = backup_dir / "vault-before.db"
        report["backup"]["dir"] = str(backup_dir)
        _progress(f"备份主库 → {main_before}")
        report["backup"]["main"] = backup_database(main_db, main_before, "主库")
        _progress(
            f"主库备份完成（page_count={report['backup']['main']['page_count']}，integrity=ok）"
        )
        _progress(f"备份 vault → {vault_before}")
        report["backup"]["vault"] = backup_database(vault_db, vault_before, "vault")
        _record_step(report, "backup", "done")

        _start_step(report, "plan")
        snapshot = _connect_ro(main_before)
        try:
            schema = load_schema(snapshot)
            plan = build_plan(snapshot, schema)
            snapshot_fp = compute_fingerprint(
                snapshot, schema, {name: set(tp.selected) for name, tp in plan.tables.items()}
            )
            snapshot_fk_counts = fk_violation_counts(snapshot)
            main_version = _schema_version(snapshot)
        finally:
            snapshot.close()
        _fill_plan_report(report, plan)
        if not plan.sensitive:
            report["status"] = "nothing_to_migrate"
            report["exit_code"] = EXIT_OK
            _record_step(report, "plan", "skipped", reason="nothing_to_migrate")
            return report

        vault_ro = _connect_ro(vault_db)
        try:
            vault_schema = load_schema(vault_ro)
            vault_info = inspect_vault(vault_ro, vault_schema, plan.sensitive_ids)
            vault_version = _schema_version(vault_ro)
        finally:
            vault_ro.close()
        report["vault"] = vault_info
        report["schema"] = {"main_migration": main_version, "vault_migration": vault_version}
        compat_errors, compat_warnings = check_schema_compat(schema, vault_schema, plan.tables)
        report["warnings"].extend(compat_warnings)
        report["blockers"].extend(compat_errors)
        report["blockers"].extend(_vault_blockers(vault_info))
        _record_step(report, "plan", "done")

        if report["blockers"]:
            report["status"] = "blocked"
            report["exit_code"] = EXIT_FAILED
            _fill_missing_steps(report)
            return report

        # 2) 静止性：备份之后主库不能被写过
        _start_step(report, "quiescence_check")
        live_ro = _connect_ro(main_db)
        try:
            live_fp = compute_fingerprint(
                live_ro, schema, {name: set(tp.selected) for name, tp in plan.tables.items()}
            )
        finally:
            live_ro.close()
        drift = diff_fingerprints(snapshot_fp, live_fp)
        if drift:
            report["status"] = "blocked"
            report["exit_code"] = EXIT_FAILED
            report["error"] = (
                "主库在备份后发生变化（疑似实例仍在运行/写入）：" + "；".join(drift[:8])
                + "。请停止实例后重跑；本次未写 vault、未删主库。"
            )
            _record_step(report, "quiescence_check", "failed", drift=drift[:8])
            _fill_missing_steps(report)
            return report
        _record_step(report, "quiescence_check", "done")

        # 3) 先写 vault（单事务）
        _progress("开始写入 vault（单事务）…")
        _start_step(report, "copy_to_vault")
        copy_stats = copy_to_vault(
            main_before, vault_db, schema, plan, vault_schema, snapshot_fk_counts
        )
        report["copy"] = copy_stats
        _progress(
            f"vault 写入完成：复制 {copy_stats['copied_rows']} 行，"
            f"跳过已存在 {copy_stats['skipped_existing_rows']} 行"
        )
        _record_step(
            report, "copy_to_vault", "done",
            copied_rows=copy_stats["copied_rows"],
            skipped_existing_rows=copy_stats["skipped_existing_rows"],
        )

        # 4) 再删主库（单事务）
        _progress("开始删除主库敏感数据（单事务）…")
        _start_step(report, "delete_from_main")
        delete_stats = delete_from_main(main_db, schema, plan, snapshot_fp)
        report["delete"] = delete_stats
        _progress(f"主库删除完成：{delete_stats['deleted_rows']} 行（已提交）")
        _record_step(
            report, "delete_from_main", "done", deleted_rows=delete_stats["deleted_rows"]
        )

        # 5) 复核
        _progress("开始复核（integrity / FK / 计数公式 / FTS）…")
        _start_step(report, "verify")
        checks = verify_after_apply(
            main_db, vault_db, schema, vault_schema, plan,
            delete_stats, copy_stats, vault_before, main_before,
        )
        report["checks"] = checks
        problems: list[str] = []
        if checks.get("main_sensitive_projects_remaining"):
            problems.append("主库仍有敏感项目")
        if checks.get("main_sensitive_rows_remaining"):
            problems.append(f"主库仍有敏感绑定行 {checks['main_sensitive_rows_remaining']}")
        if checks.get("main_integrity_check") != ["ok"]:
            problems.append(f"主库 integrity_check={checks.get('main_integrity_check')}")
        if checks.get("main_new_fk_violations"):
            problems.append(f"主库新增外键违规 {checks['main_new_fk_violations']} 处")
        if checks.get("main_schema_unchanged") is False:
            problems.append("主库 schema 指纹变化")
        if checks.get("vault_integrity_check") != ["ok"]:
            problems.append(f"vault integrity_check={checks.get('vault_integrity_check')}")
        if checks.get("vault_new_fk_violations"):
            problems.append(f"vault 新增外键违规 {checks['vault_new_fk_violations']} 处")
        if checks.get("vault_non_sensitive_projects"):
            problems.append("vault 存在非敏感项目")
        if checks.get("vault_non_sensitive_rows_in_project_tables"):
            problems.append("vault 项目表存在非敏感行")
        if checks.get("vault_sensitive_projects_present") != len(plan.sensitive):
            problems.append("vault 敏感项目数不符")
        bad_counts = [
            name for name, info in (checks.get("vault_copy_counts") or {}).items()
            if not info.get("ok")
        ]
        if bad_counts:
            problems.append(f"vault 计数不符：{bad_counts}")
        if checks.get("count_mismatches"):
            problems.append(f"主库最终计数不符：{checks['count_mismatches']}")
        _record_step(report, "verify", "done" if not problems else "failed", problems=problems)

        report["reports"]["json"] = str(backup_dir / "migration-report.json")
        if problems:
            report["status"] = "failed"
            report["exit_code"] = EXIT_FAILED
            report["error"] = "复核未通过：" + "；".join(problems)
        else:
            report["status"] = "applied"
            report["exit_code"] = EXIT_OK
        return report
    except MigrationError as exc:
        report["status"] = "failed"
        report["exit_code"] = exc.exit_code
        report["error"] = str(exc)
        for step in report["steps"]:
            if step.get("status") == "running":
                step["status"] = "failed"
        _fill_missing_steps(report)
        return report
    except sqlite3.Error as exc:
        report["status"] = "failed"
        report["exit_code"] = EXIT_USAGE
        hint = ""
        if "locked" in str(exc).lower():
            hint = "（疑似实例仍在运行占着库；请停 8010/8012 后重跑）"
        report["error"] = f"SQLite 错误：{exc}{hint}"
        for step in report["steps"]:
            if step.get("status") == "running":
                step["status"] = "failed"
        _fill_missing_steps(report)
        return report
    except Exception as exc:  # noqa: BLE001 - 兜底：绝不吞错
        report["status"] = "failed"
        report["exit_code"] = EXIT_FAILED
        report["error"] = f"未预期错误：{type(exc).__name__}: {exc}"
        for step in report["steps"]:
            if step.get("status") == "running":
                step["status"] = "failed"
        _fill_missing_steps(report)
        return report
    finally:
        # 失败也把已产生的报告落盘（备份目录在时）
        backup_dir_str = (report.get("backup") or {}).get("dir")
        if backup_dir_str:
            try:
                _write_report(report, Path(backup_dir_str) / "migration-report.json")
            except OSError:
                pass


# ══════════════════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════════════════

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrate_sensitive_to_vault",
        description=(
            "把命中项目级敏感规则（projects.name/slug 含 2api，不区分大小写）的项目子树"
            "在主库与 vault 库之间迁移。默认正向（主库 → vault：先写 vault 再删主库）；"
            "默认 dry-run（只读），--apply 才执行。--reverse 为阶段 4 反向"
            "（vault → 主库，并把迁回项目置 projects.sensitive=1）。"
        ),
    )
    parser.add_argument("--main-db", type=Path, default=DEFAULT_MAIN_DB, help="主库路径（默认生产主库）")
    parser.add_argument("--vault-db", type=Path, default=DEFAULT_VAULT_DB, help="vault 库路径（默认生产 vault）")
    parser.add_argument(
        "--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT,
        help="备份根目录（默认 X:\\Workspace\\_backup；apply 时在其下建 UTC 时间戳目录）",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="显式执行写入（先备份；默认不开）")
    mode.add_argument("--dry-run", action="store_true", help="显式 dry-run（默认行为；只读）")
    parser.add_argument(
        "--reverse", action="store_true",
        help="反向模式：vault → 主库（阶段 4）；配合 --apply 才写入，配合 --purge-vault 才删 vault 行",
    )
    parser.add_argument(
        "--purge-vault", action="store_true",
        help="反向 apply 复核全过后，删除 vault 中已迁回的行（默认关 = vault 暂留作回滚）",
    )
    parser.add_argument("--json", action="store_true", help="stdout 只输出 JSON 报告（进度/摘要走 stderr）")
    parser.add_argument("--json-out", type=Path, default=None, help="把 JSON 报告另存到该路径")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    direction = "reverse" if args.reverse else "forward"
    try:
        main_db = _require_existing(args.main_db, "主库")
        vault_db = _require_existing(args.vault_db, "vault 库")
        if main_db == vault_db:
            raise UsageError("--main-db 与 --vault-db 指向同一个文件，拒绝执行。")
        if args.purge_vault and not args.reverse:
            raise UsageError("--purge-vault 只能与 --reverse 一起使用（正向没有 vault purge 语义）。")
        mode = "apply" if args.apply else "dry-run"
        if args.reverse:
            if mode == "apply":
                report = run_reverse_apply(main_db, vault_db, args.backup_root, args.purge_vault)
            else:
                report = run_reverse_dry_run(main_db, vault_db, args.backup_root)
                if args.purge_vault:
                    report["warnings"].append(
                        "--purge-vault 只在 --apply 时生效；本次 dry-run 未 purge，vault 行原样保留"
                    )
        elif mode == "apply":
            report = run_apply(main_db, vault_db, args.backup_root)
        else:
            report = run_dry_run(main_db, vault_db, args.backup_root)
    except UsageError as exc:
        report = _base_report("dry-run", args.main_db, args.vault_db, args.backup_root, direction=direction)
        report["status"] = "usage_error"
        report["error"] = str(exc)
        report["exit_code"] = EXIT_USAGE
    except MigrationError as exc:
        report = _base_report("dry-run", args.main_db, args.vault_db, args.backup_root, direction=direction)
        report["status"] = "failed"
        report["error"] = str(exc)
        report["exit_code"] = exc.exit_code
    except sqlite3.Error as exc:
        report = _base_report("dry-run", args.main_db, args.vault_db, args.backup_root, direction=direction)
        report["status"] = "failed"
        hint = ""
        if "locked" in str(exc).lower():
            hint = "（疑似实例仍在运行占着库；请停 8010/8012 后重跑）"
        report["error"] = f"SQLite 错误：{exc}{hint}"
        report["exit_code"] = EXIT_USAGE
    except Exception as exc:  # noqa: BLE001 - CLI 兜底，绝不把 traceback 当报告
        report = _base_report("dry-run", args.main_db, args.vault_db, args.backup_root, direction=direction)
        report["status"] = "failed"
        report["error"] = f"未预期错误：{type(exc).__name__}: {exc}"
        report["exit_code"] = EXIT_FAILED

    json_out = args.json_out
    if json_out is None and report.get("backup", {}).get("dir"):
        json_out = Path(report["backup"]["dir"]) / "migration-report.json"
    try:
        _write_report(report, json_out)
    except OSError as exc:
        report.setdefault("warnings", []).append(f"JSON 报告写入失败：{exc}")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        rendered = render_human(report)
        if report["status"] == "usage_error":
            print(rendered, file=sys.stderr)
        else:
            print(rendered)
        if json_out:
            print(f"\nJSON 报告：{json_out}")
    return int(report.get("exit_code") if report.get("exit_code") is not None else EXIT_FAILED)


if __name__ == "__main__":
    raise SystemExit(main())