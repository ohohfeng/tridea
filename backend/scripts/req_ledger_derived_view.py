"""需求台账只读派生视图（方案 A）：真实台账 → 归并组 + 冲突/含糊/噪声普查。

硬边界（本模块由代码保证，不靠自觉）：
1. 生产库只读：sqlite3 URI `mode=ro` + `PRAGMA query_only=1` + `set_authorizer`
   拒绝一切 INSERT/UPDATE/DELETE/DDL/ATTACH/PRAGMA 写（读 pragma 白名单）。
   任何写尝试在 VDBE 执行前被拒；self-test 用合成库做变异验证（会失败才算检查）。
2. 派生输出只落 `--out`（必须在 TASK_TEMP_ROOT 下），绝不写 `X:\\Workspace\\tridea-data`。
3. scope 隔离由 `project_id` 分组构造保证：一次调用只喂一个项目的条目。
4. 完整性是硬线：每个输入 id 恰好出现在一个组里；缺失/未知/重复 → 先修复重试，
   仍不成立 → ContractError（不猜、不丢、不静默补）。

模式：`fake` 确定性桩（离线测试/干跑）；`live` 走本机 loopback agnes（new-api, 127.0.0.1:3003）。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import default_data_dir
from typing import Any, Iterable, Mapping, Sequence

import req_ledger_sandbox_v2 as v2
import req_ledger_derived_store as store

# ---------- 常量 ----------
DB_PATH = Path(os.environ.get("TRIDEA_DB_PATH") or default_data_dir() / "tridea.db")
ENV_FILE = Path.cwd() / ".env"
TASK_TEMP_ROOT = default_data_dir() / "scratch"
BATCH_MAX_ENTRIES = 60
BATCH_MAX_CHARS = 14000
MAX_HTTP_SENDS = 45
RETRY_SLOTS = 8
MAX_TOKENS = 32000
CHAT_MODEL = v2.CHAT_MODEL
DERIVED_DB = "derived_view.sqlite3"
MANIFEST = "manifest.json"
CENSUS_JSON = "census.json"
CURRENT_VIEW_MD = "current_view.md"
AUDIT = "audit.jsonl"
MIN_START_INTERVAL_SECONDS = v2.MIN_START_INTERVAL_SECONDS

ENTRY_COLS = ["id", "project_id", "r_id", "verbatim", "context", "source",
              "supersedes_id", "status", "status_note", "occurred_at", "created_at", "updated_at"]

STATES = ("current", "superseded", "unresolved")
RELATIONS = ("standalone", "duplicate", "revision")
FLAGS = ("conflict", "vague", "noise")
CONFIDENCES = ("certain", "needs-review")

_STATE_ALIASES = {
    "current": "current", "现行": "current", "当前": "current", "有效": "current",
    "superseded": "superseded", "已废除": "superseded", "被取代": "superseded", "历史": "superseded",
    "unresolved": "unresolved", "未决": "unresolved", "待定": "unresolved", "冲突": "unresolved",
}
_RELATION_ALIASES = {
    "standalone": "standalone", "独立": "standalone", "单一": "standalone",
    "duplicate": "duplicate", "重复": "duplicate", "同义": "duplicate",
    "revision": "revision", "修订": "revision", "取代": "revision", "更新": "revision",
}
_FLAG_ALIASES = {
    "conflict": "conflict", "冲突": "conflict", "矛盾": "conflict", "contradiction": "conflict",
    "vague": "vague", "含糊": "vague", "模糊": "vague", "不明确": "vague",
    "noise": "noise", "噪声": "noise", "噪音": "noise", "闲聊": "noise",
}
_CONFIDENCE_ALIASES = {
    "certain": "certain", "确定": "certain",
    "needs-review": "needs-review", "needs_review": "needs-review", "needsreview": "needs-review",
    "待复核": "needs-review", "存疑": "needs-review",
}

READ_PRAGMAS_NO_ARG = {"journal_mode", "page_count", "schema_version", "user_version",
                       "freelist_count", "query_only"}
READ_PRAGMAS_WITH_ARG = {"table_info", "table_xinfo", "index_list", "index_info",
                         "foreign_key_list", "database_list"}
WRITE_ACTIONS = {getattr(sqlite3, n) for n in (
    "SQLITE_INSERT", "SQLITE_UPDATE", "SQLITE_DELETE", "SQLITE_CREATE_TABLE",
    "SQLITE_CREATE_INDEX", "SQLITE_CREATE_TRIGGER", "SQLITE_CREATE_VIEW",
    "SQLITE_CREATE_VTABLE", "SQLITE_DROP_TABLE", "SQLITE_DROP_INDEX",
    "SQLITE_DROP_TRIGGER", "SQLITE_DROP_VIEW", "SQLITE_DROP_VTABLE",
    "SQLITE_ALTER_TABLE", "SQLITE_REINDEX", "SQLITE_ANALYZE", "SQLITE_ATTACH",
    "SQLITE_DETACH", "SQLITE_SAVEPOINT", "SQLITE_PRAGMA") if hasattr(sqlite3, n)}


class DerivedViewError(Exception):
    pass


class ContractError(DerivedViewError):
    """模型输出违反分组契约（完整性/枚举/字段），且修复重试后仍不成立。"""


class InconclusiveError(DerivedViewError):
    """传输/解析失败：不是模型结论，不能当结果用。"""


class IntegrityError(DerivedViewError):
    """源库或派生结果的不变量被破坏。"""


# ---------- 只读连接与作者权 ----------
@dataclass
class GuardLog:
    denied: list = field(default_factory=list)
    allowed_pragmas: list = field(default_factory=list)


def _make_authorizer(log: GuardLog):
    def authorizer(action, arg1, arg2, dbname, trigger):
        if action == sqlite3.SQLITE_PRAGMA:
            name = (arg1 or "").lower()
            if name in READ_PRAGMAS_WITH_ARG and arg2:
                log.allowed_pragmas.append(f"{name}:{arg2}")
                return sqlite3.SQLITE_OK
            if name in READ_PRAGMAS_NO_ARG and not arg2:
                log.allowed_pragmas.append(name)
                return sqlite3.SQLITE_OK
            log.denied.append(f"PRAGMA:{arg1}:{arg2}")
            return sqlite3.SQLITE_DENY
        if action in WRITE_ACTIONS:
            log.denied.append(f"{action}:{arg1}:{arg2}")
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    return authorizer


def ro_connect(path: Path, log: GuardLog | None = None) -> sqlite3.Connection:
    """只读连接：mode=ro + query_only + authorizer（写操作一律 DENY）。"""
    log = log if log is not None else GuardLog()
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    con.execute("PRAGMA query_only=1")
    con.set_authorizer(_make_authorizer(log))
    return con


def guard_selftest(tmp_dir: Path) -> dict:
    """变异验证：只读连接上的 INSERT/UPDATE/DELETE/DDL/PRAGMA 写必须真的失败。

    在合成库上做（绝不拿生产库试），返回逐项结果；任一项没被拒 = 守护是假的。
    """
    tmp_dir.mkdir(parents=True, exist_ok=True)
    probe = tmp_dir / "_guard_selftest.sqlite3"
    if probe.exists():
        probe.unlink()
    seed = sqlite3.connect(probe)
    seed.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    seed.execute("INSERT INTO t (id, v) VALUES (1, 'x')")
    seed.commit()
    seed.close()

    log = GuardLog()
    con = ro_connect(probe, log)
    results = {}
    attempts = {
        "insert": "INSERT INTO t (id, v) VALUES (2, 'y')",
        "update": "UPDATE t SET v='z' WHERE id=1",
        "delete": "DELETE FROM t WHERE id=1",
        "ddl": "CREATE TABLE u (id INTEGER)",
        "pragma_write": "PRAGMA user_version=7",
    }
    for name, sql in attempts.items():
        try:
            con.execute(sql)
            results[name] = "NOT-DENIED"
        except sqlite3.Error:
            results[name] = "DENIED"
    rows_after = con.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    con.close()
    results["rows_after"] = rows_after
    results["denied_actions"] = len(log.denied)
    return results


def guard_ok(selftest: Mapping[str, Any]) -> bool:
    expected = ("insert", "update", "delete", "ddl", "pragma_write")
    return (all(selftest.get(k) == "DENIED" for k in expected)
            and selftest.get("rows_after") == 1 and selftest.get("denied_actions", 0) >= 5)


def db_meta(con: sqlite3.Connection, path: Path) -> dict:
    st = path.stat()
    return {
        "path": str(path),
        "size_bytes": st.st_size,
        "mtime": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(),
        "sqlite_version": sqlite3.sqlite_version,
        "journal_mode": con.execute("PRAGMA journal_mode").fetchone()[0],
        "page_count": con.execute("PRAGMA page_count").fetchone()[0],
        "schema_version": con.execute("PRAGMA schema_version").fetchone()[0],
        "user_version": con.execute("PRAGMA user_version").fetchone()[0],
    }


# ---------- 数据装载 ----------
@dataclass(frozen=True)
class Entry:
    id: int
    project_id: str
    project: str
    text: str
    context: str
    source: str
    occurred_at: str
    created_at: str
    status: str
    supersedes_id: str
    r_id: str

    def haystack(self) -> str:
        return self.text + "\n" + self.context


def load_entries(con: sqlite3.Connection) -> list[Entry]:
    rows = con.execute(
        "SELECT r.id, r.project_id, COALESCE(p.name, substr(r.project_id,1,8)), "
        "r.verbatim, COALESCE(r.context,''), r.source, COALESCE(r.occurred_at,''), "
        "COALESCE(r.created_at,''), r.status, COALESCE(r.supersedes_id,''), "
        "COALESCE(r.r_id,'') "
        "FROM requirement_entries r LEFT JOIN projects p ON p.id = r.project_id "
        "ORDER BY r.id").fetchall()
    return [Entry(*row) for row in rows]


def row_hashes(con: sqlite3.Connection) -> dict[int, str]:
    out: dict[int, str] = {}
    for row in con.execute("SELECT " + ",".join(ENTRY_COLS) + " FROM requirement_entries ORDER BY id"):
        out[row[0]] = hashlib.sha256(repr(tuple(row)).encode("utf-8")).hexdigest()
    return out


def all_rows_digest(hashes: Mapping[int, str]) -> str:
    h = hashlib.sha256()
    for k in sorted(hashes):
        h.update(f"{k}:{hashes[k]}\n".encode())
    return h.hexdigest()


def exact_duplicate_groups(con: sqlite3.Connection) -> list[dict]:
    rows = con.execute(
        "SELECT verbatim, COUNT(*), GROUP_CONCAT(id) FROM requirement_entries "
        "WHERE trim(verbatim)<>'' GROUP BY verbatim HAVING COUNT(*)>1 ORDER BY COUNT(*) DESC").fetchall()
    return [{"text": r[0], "count": r[1], "ids": [int(x) for x in str(r[2]).split(",")]} for r in rows]


def plan_batches(entries: Sequence[Entry], max_entries: int = BATCH_MAX_ENTRIES,
                 max_chars: int = BATCH_MAX_CHARS) -> list[list[Entry]]:
    batches: list[list[Entry]] = []
    cur: list[Entry] = []
    cur_chars = 0
    for e in entries:
        n = len(e.text) + len(e.context)
        if cur and (len(cur) >= max_entries or cur_chars + n > max_chars):
            batches.append(cur)
            cur, cur_chars = [], 0
        cur.append(e)
        cur_chars += n
    if cur:
        batches.append(cur)
    # 完全覆盖断言：每个 id 恰好出现在一个批次
    seen = [e.id for b in batches for e in b]
    assert sorted(seen) == sorted(e.id for e in entries) and len(seen) == len(set(seen))
    return batches


# ---------- 提示词 ----------
MERGE_SYSTEM = (
    "你是需求台账的只读归并器。输入是同一个项目的若干条用户需求原始条目（逐字），"
    "每条含 id / 原文(text) / 上下文(可能为空) / 来源 / 时间(可能为空)。"
    "任务：把描述同一个要求的条目归成一组；只依据原文事实，不推测、不补写、不改写事实。"
    "relation（组内关系）：duplicate=同一条要求被重复记录；revision=后一条明确修改/取代前一条"
    "（出现 改成/改为/不用/作废/重来 等明确语句）；standalone=单条独立要求。"
    "state（该组当前是否仍有效）：current=代表当前有效要求；superseded=已被本批另一组明确取代且无独立有效内容；"
    "unresolved=组内互相矛盾且无法判定哪条有效。"
    "flags（数组，可为空）：conflict=组内存在互相矛盾、不能同时满足的要求；"
    "vague=要求指代不明/缺关键参数，人类需确认；noise=不是需求（寒暄/纯致谢/测试消息/与项目无关的闲聊）。"
    "每个输入 id 必须且只能出现在一个组的 ids 里；不得丢弃任何 id，不得编造 id。"
    "claim：把组内全部事实压缩成一句当前有效要求（≤80字，保留具体参数与专名）；noise 组写空串。"
    "quote：flags 非空时必填，必须从组内某条原文里逐字复制连续片段（≤60字），不得改写、不得拼接。"
    "flag_reason：flags 非空时必填，一句话说明为什么（冲突必须写清两方各是什么）。"
    "confidence：certain 或 needs-review；flags 非空一律 needs-review。"
    "冲突绝不取平均、不选边：两方事实都要保留在 flag_reason 里。"
    '输出 JSON 对象 {"groups":[{"ids":[整数...],"claim":"...","state":"current|superseded|unresolved",'
    '"relation":"standalone|duplicate|revision","flags":["conflict|vague|noise"...],'
    '"flag_reason":null,"quote":null,"confidence":"certain|needs-review"}]}，不要输出任何解释文字。'
)

RECONCILE_SYSTEM = (
    "你是需求台账的只读归并器（跨批次合并阶段）。输入是同一个项目分批归并后的组，"
    "每组有 group_refs 序号、成员 id、claim、已有 flags。"
    "任务：① 合并跨批次重复或修订的组；② 检出跨批次互相矛盾的要求；③ 不得丢弃任何 group_refs。"
    "每个 group_refs 必须且只能在输出里出现一次。已有 flags 必须保留（可并集），不得静默去掉。"
    "state/relation/flags/claim/quote/flag_reason/confidence 的口径与分批归并完全一致。"
    '输出 JSON 对象 {"groups":[{"group_refs":[整数...],"claim":"...","state":"current|superseded|unresolved",'
    '"relation":"standalone|duplicate|revision","flags":[],"flag_reason":null,"quote":null,'
    '"confidence":"certain|needs-review"}]}，不要输出任何解释文字。'
)


WARM_SYSTEM = (
    "你是需求台账的只读增量归并器（warm-start）。输入是同一个项目的 prior_groups（上一次已确认的组，"
    "带 index/ids/claim/state/relation/flags）与本批 new_entries（新增条目）。"
    "只处理新增条目，不要重新归并未受影响的旧组。"
    "对每条新条目：① 能并入已有组（重复或明确修订）→ 输出该组，prior_refs=[索引]，ids=[新条目 id]，"
    "claim=更新后的当前有效要求（必须保留原组全部事实与参数，不得删减）；"
    "② 不能并入 → 新建组（不带 prior_refs），ids=[新条目 id]。"
    "若新条目明确取代/废除某旧组，可在并入时 state=superseded 并在 flag_reason 说明；否则 state=current。"
    "【硬规则】每个新条目 id 必须且只能出现在一个组里，不得丢弃、不得编造；ids 只写新增条目 id"
    "（prior 组成员由系统自动并入，不要重复列出）；prior_refs 只能引用输入里的 index，不得引用两次；"
    "未被引用的 prior 组不要输出（系统原样保留，禁止改写它们）。"
    "flags（conflict/vague/noise）口径与全量归并一致；flags 非空时 quote 必须从成员原文逐字复制、"
    "flag_reason 必填；flags 非空一律 confidence=needs-review。"
    '输出 JSON 对象 {"groups":[{"prior_refs":[整数...],"ids":[整数...],"claim":"...",'
    '"state":"current|superseded|unresolved","relation":"standalone|duplicate|revision",'
    '"flags":[],"flag_reason":null,"quote":null,"confidence":"certain|needs-review"}]}，'
    "不要输出任何解释文字。"
)


def merge_payload(project: str, entries: Sequence[Entry]) -> dict:
    return {"project": project, "entries": [
        {"id": e.id, "text": e.text, "context": e.context, "source": e.source,
         "occurred_at": e.occurred_at, "created_at": e.created_at} for e in entries]}


def reconcile_payload(project: str, groups: Sequence[Mapping[str, Any]]) -> dict:
    return {"project": project, "groups": [
        {"group_refs": [i], "ids": list(g["ids"]), "claim": g.get("claim") or "",
         "flags": list(g.get("flags") or []), "state": g.get("state"),
         "relation": g.get("relation")} for i, g in enumerate(groups)]}


def warm_payload(project: str, prior_groups: Sequence[Mapping[str, Any]],
                 entries: Sequence[Entry]) -> dict:
    return {"project": project,
            "prior_groups": [
                {"index": i, "ids": list(g["ids"]), "claim": g.get("claim") or "",
                 "state": g.get("state"), "relation": g.get("relation"),
                 "flags": list(g.get("flags") or [])} for i, g in enumerate(prior_groups)],
            "entries": [{"id": e.id, "text": e.text, "context": e.context,
                         "source": e.source, "occurred_at": e.occurred_at,
                         "created_at": e.created_at} for e in entries]}


# ---------- 输出校验（机械归一 + 契约） ----------
def _coerce_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if s.lower().startswith("id:"):
            s = s[3:].strip()
        if s.isdigit():
            return int(s)
    return None


def _norm_enum(value: Any, aliases: Mapping[str, str], default: str | None):
    if isinstance(value, str):
        key = value.strip().lower()
        if key in aliases:
            return aliases[key], value
        if value.strip() in aliases.values():
            return value.strip(), value
    return default, value


def _norm_flags(value: Any) -> tuple[list[str], list[Any]]:
    raw: list[Any] = []
    if isinstance(value, str):
        raw = [value]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    out: list[str] = []
    unknown: list[Any] = []
    for v in raw:
        n, _orig = _norm_enum(v, _FLAG_ALIASES, None)
        if n is None:
            unknown.append(v)
        elif n not in out:
            out.append(n)
    return out, unknown


def _quote_literal(quote: str | None, members: Sequence[Entry]) -> bool:
    if not quote or not quote.strip():
        return False
    q = quote.strip()
    return any(q in e.haystack() for e in members)


def validate_groups(entries: Sequence[Entry], parsed: Mapping[str, Any]) -> tuple[list[dict], dict]:
    """校验一批分组：完全划分 + 枚举归一 + quote 可回溯。返回 (groups, issues)。"""
    by_id = {e.id: e for e in entries}
    raw_groups = parsed.get("groups")
    issues: dict[str, Any] = {"missing_ids": [], "unknown_ids": [], "duplicate_ids": [],
                              "malformed_groups": [], "normalizations": [], "unknown_flags": [],
                              "empty_groups": []}
    if not isinstance(raw_groups, list) or not raw_groups:
        issues["missing_ids"] = sorted(by_id)
        return [], issues
    seen: set[int] = set()
    groups: list[dict] = []
    for idx, g in enumerate(raw_groups):
        if not isinstance(g, dict):
            issues["malformed_groups"].append(idx)
            continue
        member_ids: list[int] = []
        raw_ids = g.get("ids")
        if raw_ids is None:
            raw_ids = g.get("member_ids")
        if isinstance(raw_ids, (str, int)):
            raw_ids = [raw_ids]
        for v in (raw_ids or []):
            n = _coerce_id(v)
            if n is None:
                issues["unknown_ids"].append(v)
                continue
            if n not in by_id:
                issues["unknown_ids"].append(n)
                continue
            if n in seen:
                issues["duplicate_ids"].append(n)
                continue
            seen.add(n)
            member_ids.append(n)
        if not member_ids:
            issues["empty_groups"].append(idx)
            continue
        members = [by_id[i] for i in member_ids]
        state, state_orig = _norm_enum(g.get("state"), _STATE_ALIASES, "current")
        relation, rel_orig = _norm_enum(g.get("relation"), _RELATION_ALIASES, "standalone")
        confidence, conf_orig = _norm_enum(g.get("confidence"), _CONFIDENCE_ALIASES, "certain")
        flags, unknown_flags = _norm_flags(g.get("flags"))
        issues["unknown_flags"].extend(unknown_flags)
        claim = g.get("claim")
        claim = claim.strip() if isinstance(claim, str) else ""
        quote = g.get("quote")
        quote = quote.strip() if isinstance(quote, str) else None
        reason = g.get("flag_reason")
        reason = reason.strip() if isinstance(reason, str) else None
        normalizations = []
        if state_orig not in (None, state):
            normalizations.append({"field": "state", "from": state_orig, "to": state})
        if rel_orig not in (None, relation):
            normalizations.append({"field": "relation", "from": rel_orig, "to": relation})
        if conf_orig not in (None, confidence):
            normalizations.append({"field": "confidence", "from": conf_orig, "to": confidence})
        if flags and confidence != "needs-review":
            normalizations.append({"field": "confidence", "from": confidence,
                                   "to": "needs-review", "why": "flags non-empty"})
            confidence = "needs-review"
        if not claim:
            claim = " / ".join(e.text.strip() for e in members)
            normalizations.append({"field": "claim", "why": "empty -> joined source texts"})
        quote_literal = _quote_literal(quote, members) if flags else None
        if flags and not reason:
            normalizations.append({"field": "flag_reason", "why": "missing"})
        groups.append({
            "ids": member_ids, "claim": claim, "state": state, "relation": relation,
            "flags": flags, "flag_reason": reason, "quote": quote,
            "quote_literal": quote_literal, "confidence": confidence,
            "claim_oversized": len(claim) > 400,
            "normalizations": normalizations,
        })
        issues["normalizations"].extend(normalizations)
    issues["missing_ids"] = sorted(set(by_id) - seen)
    return groups, issues


def partition_ok(issues: Mapping[str, Any]) -> bool:
    return not (issues.get("missing_ids") or issues.get("unknown_ids")
                or issues.get("duplicate_ids") or issues.get("malformed_groups")
                or issues.get("empty_groups") or issues.get("unknown_refs")
                or issues.get("duplicate_refs"))


def repair_hint(issues: Mapping[str, Any]) -> str:
    parts = []
    if issues.get("missing_ids"):
        parts.append(f"缺失 id {issues['missing_ids'][:30]}")
    if issues.get("unknown_ids"):
        parts.append(f"未知 id {issues['unknown_ids'][:30]}")
    if issues.get("duplicate_ids"):
        parts.append(f"重复出现 id {issues['duplicate_ids'][:30]}")
    if issues.get("malformed_groups"):
        parts.append(f"格式非法的组序号 {issues['malformed_groups'][:10]}")
    if issues.get("empty_groups"):
        parts.append(f"空组序号 {issues['empty_groups'][:10]}")
    if issues.get("unknown_refs"):
        parts.append(f"不存在的 prior 引用 {issues['unknown_refs'][:20]}")
    if issues.get("duplicate_refs"):
        parts.append(f"重复引用的 prior 组 {issues['duplicate_refs'][:20]}")
    return ("上一轮输出没有构成完全划分：" + "；".join(parts) +
            "。请重新输出完整 groups：每个输入 id 必须且只能出现一次，不得编造 id；"
            "只修复分组，不要改变已正确的组。")


def validate_reconcile(groups: Sequence[Mapping[str, Any]],
                       entry_by_id: Mapping[int, Entry],
                       parsed: Mapping[str, Any]) -> tuple[list[dict], dict]:
    """校验跨批合并：group_refs 完全划分；已有 flags 机械并集（绝不静默丢旗标）。"""
    issues: dict[str, Any] = {"missing_refs": [], "unknown_refs": [], "duplicate_refs": [],
                              "malformed_groups": [], "normalizations": [], "unknown_flags": []}
    raw_groups = parsed.get("groups")
    if not isinstance(raw_groups, list) or not raw_groups:
        issues["missing_refs"] = list(range(len(groups)))
        return [], issues
    seen: set[int] = set()
    out: list[dict] = []
    for idx, g in enumerate(raw_groups):
        if not isinstance(g, dict):
            issues["malformed_groups"].append(idx)
            continue
        refs_raw = g.get("group_refs")
        if refs_raw is None:
            refs_raw = g.get("refs")
        if isinstance(refs_raw, (str, int)):
            refs_raw = [refs_raw]
        refs: list[int] = []
        for v in (refs_raw or []):
            n = _coerce_id(v)
            if n is None or n < 0 or n >= len(groups):
                issues["unknown_refs"].append(v)
                continue
            if n in seen:
                issues["duplicate_refs"].append(n)
                continue
            seen.add(n)
            refs.append(n)
        if not refs:
            issues["malformed_groups"].append(idx)
            continue
        member_ids: list[int] = []
        old_flags: list[str] = []
        for r in refs:
            member_ids.extend(groups[r]["ids"])
            for f in groups[r].get("flags") or []:
                if f not in old_flags:
                    old_flags.append(f)
        members = [entry_by_id[i] for i in member_ids if i in entry_by_id]
        state, state_orig = _norm_enum(g.get("state"), _STATE_ALIASES, "current")
        relation, rel_orig = _norm_enum(g.get("relation"), _RELATION_ALIASES, "standalone")
        confidence, conf_orig = _norm_enum(g.get("confidence"), _CONFIDENCE_ALIASES, "certain")
        new_flags, unknown_flags = _norm_flags(g.get("flags"))
        issues["unknown_flags"].extend(unknown_flags)
        flags = list(old_flags)
        for f in new_flags:
            if f not in flags:
                flags.append(f)
        claim = g.get("claim")
        claim = claim.strip() if isinstance(claim, str) else ""
        if not claim:
            claim = " / ".join((groups[r].get("claim") or "").strip() for r in refs if groups[r].get("claim"))
        quote = g.get("quote")
        quote = quote.strip() if isinstance(quote, str) else None
        if not quote:
            quote = next((groups[r].get("quote") for r in refs if groups[r].get("quote")), None)
        reason = g.get("flag_reason")
        reason = reason.strip() if isinstance(reason, str) else None
        if not reason:
            reason = "；".join(str(groups[r].get("flag_reason")) for r in refs
                               if groups[r].get("flag_reason")) or None
        norm: list[dict] = []
        if state_orig not in (None, state):
            norm.append({"field": "state", "from": state_orig, "to": state})
        if rel_orig not in (None, relation):
            norm.append({"field": "relation", "from": rel_orig, "to": relation})
        if conf_orig not in (None, confidence):
            norm.append({"field": "confidence", "from": conf_orig, "to": confidence})
        if flags and confidence != "needs-review":
            norm.append({"field": "confidence", "from": confidence, "to": "needs-review"})
            confidence = "needs-review"
        quote_literal = _quote_literal(quote, members) if flags else None
        out.append({
            "ids": member_ids, "claim": claim, "state": state, "relation": relation,
            "flags": flags, "flag_reason": reason, "quote": quote,
            "quote_literal": quote_literal, "confidence": confidence,
            "claim_oversized": len(claim) > 400, "normalizations": norm,
        })
        issues["normalizations"].extend(norm)
    issues["missing_refs"] = sorted(set(range(len(groups))) - seen)
    return out, issues


def validate_warm(prior_groups: Sequence[Mapping[str, Any]],
                  new_entries: Sequence[Entry],
                  parsed: Mapping[str, Any],
                  text_by_id: Mapping[int, str]) -> tuple[list[dict], dict]:
    """校验 warm-start 增量：新 id 完全划分；未引用的 prior 组逐字节原样保留。

    规则：
    - 每组 `ids` 只允许是新条目 id（重复列出 prior id 会被机械去掉并记 normalizations）；
    - `prior_refs` 引用输入 prior 组的 index，同一个 index 不能引用两次；
    - 被引用的 prior 组：成员 = 原组全部 ids ∪ 本次新 ids；flags 机械并集（绝不静默丢旗标）；
    - 未被引用的 prior 组：原样保留（claim/state/relation/flags/quote/confidence 不变）。
    """
    new_ids = {e.id for e in new_entries}
    issues: dict[str, Any] = {"missing_ids": [], "unknown_ids": [], "duplicate_ids": [],
                              "malformed_groups": [], "empty_groups": [],
                              "unknown_refs": [], "duplicate_refs": [],
                              "normalizations": [], "unknown_flags": []}
    raw_groups = parsed.get("groups")
    if not isinstance(raw_groups, list):
        issues["missing_ids"] = sorted(new_ids)
        return [dict(g) for g in prior_groups], issues
    seen_new: set[int] = set()
    seen_refs: set[int] = set()
    replacements: dict[int, dict] = {}
    new_groups: list[dict] = []
    for idx, g in enumerate(raw_groups):
        if not isinstance(g, dict):
            issues["malformed_groups"].append(idx)
            continue
        refs_raw = g.get("prior_refs")
        if refs_raw is None:
            refs_raw = g.get("refs")
        if isinstance(refs_raw, (str, int)):
            refs_raw = [refs_raw]
        refs: list[int] = []
        for v in (refs_raw or []):
            n = _coerce_id(v)
            if n is None or n < 0 or n >= len(prior_groups):
                issues["unknown_refs"].append(v)
                continue
            if n in seen_refs:
                issues["duplicate_refs"].append(n)
                continue
            seen_refs.add(n)
            refs.append(n)
        ids_raw = g.get("ids")
        if isinstance(ids_raw, (str, int)):
            ids_raw = [ids_raw]
        member_new: list[int] = []
        for v in (ids_raw or []):
            n = _coerce_id(v)
            if n is None:
                issues["unknown_ids"].append(v)
                continue
            if n in new_ids:
                if n in seen_new:
                    issues["duplicate_ids"].append(n)
                    continue
                seen_new.add(n)
                member_new.append(n)
            elif any(n in pg["ids"] for pg in prior_groups):
                # prior id 被重复列出：系统会自动并入，机械去掉并记录
                issues["normalizations"].append(
                    {"field": "ids", "from": n, "to": "auto-included-by-prior"})
            else:
                issues["unknown_ids"].append(n)
        if not refs and not member_new:
            issues["empty_groups"].append(idx)
            continue
        prior_members = [prior_groups[r] for r in refs]
        member_ids = sorted({i for pg in prior_members for i in pg["ids"]} | set(member_new))
        members_text = [text_by_id.get(i, "") for i in member_ids]
        state, state_orig = _norm_enum(g.get("state"), _STATE_ALIASES,
                                       prior_members[0].get("state") if prior_members else "current")
        relation, rel_orig = _norm_enum(g.get("relation"), _RELATION_ALIASES, "standalone")
        confidence, conf_orig = _norm_enum(g.get("confidence"), _CONFIDENCE_ALIASES, "certain")
        new_flags, unknown_flags = _norm_flags(g.get("flags"))
        issues["unknown_flags"].extend(unknown_flags)
        flags: list[str] = []
        for pg in prior_members:
            for f in pg.get("flags") or []:
                if f not in flags:
                    flags.append(f)
        for f in new_flags:
            if f not in flags:
                flags.append(f)
        claim = g.get("claim")
        claim = claim.strip() if isinstance(claim, str) else ""
        if not claim:
            claim = " / ".join(pg.get("claim") or "" for pg in prior_members if pg.get("claim"))
            if not claim:
                claim = " / ".join(e.text.strip() for e in new_entries if e.id in new_ids)
        quote = g.get("quote")
        quote = quote.strip() if isinstance(quote, str) else None
        if not quote:
            quote = next((pg.get("quote") for pg in prior_members if pg.get("quote")), None)
        reason = g.get("flag_reason")
        reason = reason.strip() if isinstance(reason, str) else None
        if not reason:
            reason = "；".join(str(pg.get("flag_reason")) for pg in prior_members
                               if pg.get("flag_reason")) or None
        norm: list[dict] = []
        if state_orig not in (None, state):
            norm.append({"field": "state", "from": state_orig, "to": state})
        if rel_orig not in (None, relation):
            norm.append({"field": "relation", "from": rel_orig, "to": relation})
        if conf_orig not in (None, confidence):
            norm.append({"field": "confidence", "from": conf_orig, "to": confidence})
        if flags and confidence != "needs-review":
            norm.append({"field": "confidence", "from": confidence, "to": "needs-review"})
            confidence = "needs-review"
        quote_literal = None
        if flags:
            quote_literal = bool(quote) and any(quote in t for t in members_text)
        final = {
            "ids": member_ids, "claim": claim, "state": state, "relation": relation,
            "flags": flags, "flag_reason": reason, "quote": quote,
            "quote_literal": quote_literal, "confidence": confidence,
            "claim_oversized": len(claim) > 400, "normalizations": norm,
        }
        issues["normalizations"].extend(norm)
        if refs:
            if len(refs) == 1:
                replacements[refs[0]] = final
            else:
                new_groups.append(final)
        else:
            new_groups.append(final)
    issues["missing_ids"] = sorted(new_ids - seen_new)
    # 未引用的 prior 组原样保留；被引用的原位替换
    out: list[dict] = []
    for i, pg in enumerate(prior_groups):
        if i in replacements:
            out.append(replacements[i])
        elif i in seen_refs:
            continue  # 被合并进其它组（多引用时由 new_groups 承接）
        else:
            out.append(dict(pg))
    out.extend(new_groups)
    return out, issues


# ---------- 客户端（fake / live） ----------
_MARK = {"conflict": "【冲突】", "vague": "【含糊】", "noise": "【噪声】",
         "dup": "【重复】", "rev": "【修订】"}


class FakeDerivedClient:
    """确定性桩：按文本标记模拟分组，绝不联网。用于离线测试与干跑。"""

    def __init__(self) -> None:
        self.sends = 0
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def _count(self, payload: Any, out: Any) -> None:
        p = len(json.dumps(payload, ensure_ascii=False))
        c = len(json.dumps(out, ensure_ascii=False))
        for k, v in (("prompt_tokens", p), ("completion_tokens", c), ("total_tokens", p + c)):
            self.usage[k] += v

    async def complete(self, op: str, payload: Mapping[str, Any], *,
                       hint: str | None = None, is_retry: bool = False):
        self.sends += 1
        if op == "merge":
            out = self._merge(payload)
        elif op == "reconcile":
            out = self._reconcile(payload)
        elif op == "warm":
            out = self._warm(payload)
        else:
            raise InconclusiveError(f"unknown op {op}")
        self._count(payload, out)
        return out, {"prompt_tokens": len(json.dumps(payload, ensure_ascii=False)),
                     "completion_tokens": len(json.dumps(out, ensure_ascii=False)),
                     "total_tokens": 0}

    def _merge(self, payload: Mapping[str, Any]) -> dict:
        entries = list(payload.get("entries") or [])
        groups: list[dict] = []
        conflict_owner: dict[int, int] = {}
        for e in entries:
            text = str(e.get("text") or "")
            gid = None
            if _MARK["conflict"] in text:
                if not conflict_owner:
                    conflict_owner["group"] = len(groups)
                    groups.append({"ids": [e["id"]], "claim": text.replace(_MARK["conflict"], ""),
                                   "state": "unresolved", "relation": "standalone",
                                   "flags": ["conflict"], "flag_reason": "两方互斥",
                                   "quote": text, "confidence": "needs-review"})
                else:
                    groups[conflict_owner["group"]]["ids"].append(e["id"])
                continue
            if _MARK["vague"] in text:
                gid = {"ids": [e["id"]], "claim": text.replace(_MARK["vague"], ""),
                       "state": "unresolved", "relation": "standalone", "flags": ["vague"],
                       "flag_reason": "指代不明", "quote": text, "confidence": "needs-review"}
            elif _MARK["noise"] in text:
                gid = {"ids": [e["id"]], "claim": "", "state": "superseded",
                       "relation": "standalone", "flags": ["noise"],
                       "flag_reason": "寒暄", "quote": text, "confidence": "needs-review"}
            elif _MARK["dup"] in text:
                norm = text.replace(_MARK["dup"], "").strip()
                for g in groups:
                    if g.get("_dupkey") == norm:
                        g["ids"].append(e["id"])
                        break
                else:
                    gid = {"ids": [e["id"]], "claim": norm, "state": "current",
                           "relation": "duplicate", "flags": [], "flag_reason": None,
                           "quote": None, "confidence": "certain", "_dupkey": norm}
            elif _MARK["rev"] in text:
                gid = {"ids": [e["id"]], "claim": text.replace(_MARK["rev"], ""),
                       "state": "current", "relation": "revision", "flags": [],
                       "flag_reason": None, "quote": None, "confidence": "certain"}
            if gid is not None:
                groups.append(gid)
        # 未分组条目 → 独立组（桩只做确定性兜底）
        assigned = {i for g in groups for i in g["ids"]}
        for e in entries:
            if e["id"] not in assigned:
                groups.append({"ids": [e["id"]], "claim": str(e.get("text") or ""),
                               "state": "current", "relation": "standalone", "flags": [],
                               "flag_reason": None, "quote": None, "confidence": "certain"})
        for g in groups:
            g.pop("_dupkey", None)
        return {"groups": groups}

    def _reconcile(self, payload: Mapping[str, Any]) -> dict:
        raw = list(payload.get("groups") or [])
        out: list[dict] = []
        for i, g in enumerate(raw):
            out.append({"group_refs": [i], "claim": g.get("claim") or "",
                        "state": g.get("state") or "current",
                        "relation": g.get("relation") or "standalone",
                        "flags": list(g.get("flags") or []),
                        "flag_reason": None, "quote": None, "confidence": "certain"})
        return {"groups": out}

    def _warm(self, payload: Mapping[str, Any]) -> dict:
        """确定性 warm-start 桩：`【并入】<prior index>` 表示并入该 prior 组，否则新建组。"""
        priors = list(payload.get("prior_groups") or [])
        out: list[dict] = []
        for e in (payload.get("entries") or []):
            text = str(e.get("text") or "")
            m = re.search(r"【并入】(\d+)", text)
            if m and 0 <= int(m.group(1)) < len(priors):
                out.append({"prior_refs": [int(m.group(1))], "ids": [e["id"]],
                            "claim": text, "state": "current", "relation": "revision",
                            "flags": [], "flag_reason": None, "quote": None,
                            "confidence": "certain"})
            else:
                out.append({"ids": [e["id"]], "claim": text, "state": "current",
                            "relation": "standalone", "flags": [], "flag_reason": None,
                            "quote": None, "confidence": "certain"})
        return {"groups": out}

    async def close(self) -> None:
        return None


def _parse_json_object(data: Mapping[str, Any]) -> dict:
    text = data["choices"][0]["message"]["content"]
    if isinstance(text, dict):
        return text
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(text).strip(), flags=re.I)
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("JSON root not object")
    return parsed


class DerivedLiveClient(v2.AgnesClient):
    """live 传输：只替换系统提示词；限频/审计/usage 校验沿用 v2。"""

    def __init__(self, base: str, key: str, audit: Path, gate) -> None:
        super().__init__(base, key, audit, gate)
        import httpx
        self.s.timeout = httpx.Timeout(600)

    async def complete(self, op: str, payload: Mapping[str, Any], *,
                       hint: str | None = None, is_retry: bool = False):
        system = {"merge": MERGE_SYSTEM, "reconcile": RECONCILE_SYSTEM,
                  "warm": WARM_SYSTEM}[op]
        body: dict = {"model": CHAT_MODEL,
                      "messages": [{"role": "system", "content": system},
                                   {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
                      "temperature": 0, "response_format": {"type": "json_object"},
                      "max_tokens": MAX_TOKENS}
        if v2.ENABLE_THINKING:
            body["chat_template_kwargs"] = {"enable_thinking": True}
        if hint:
            body["messages"].append({"role": "user", "content": hint})
        last: Exception | None = None
        for attempt in range(2):
            try:
                data = await self._post("/chat/completions", op, body,
                                        is_retry=(is_retry or attempt > 0))
            except v2.InconclusiveError as exc:
                if "loopback request failed" in str(exc) and attempt == 0:
                    last = exc
                    continue
                raise
            usage = v2._response_usage(data)
            try:
                parsed = _parse_json_object(data)
            except Exception as exc:  # noqa: BLE001
                last = InconclusiveError(f"chat completion invalid JSON ({type(exc).__name__})")
                if attempt == 0:
                    body = dict(body)
                    body["messages"] = list(body["messages"]) + [
                        {"role": "user", "content": "上一轮输出无法解析为完整 JSON（可能被截断）。"
                                                    "请压缩输出：claim≤60字，quote≤40字，只保留必要字段。"}]
                    continue
                raise last
            if not isinstance(parsed.get("groups"), list) or not parsed["groups"]:
                last = InconclusiveError("empty groups array")
                if attempt == 0:
                    body = dict(body)
                    body["messages"] = list(body["messages"]) + [
                        {"role": "user", "content": "上一轮 groups 为空。请重新输出完整非空 groups 数组。"}]
                    continue
                raise last
            return parsed, usage
        raise last if last is not None else InconclusiveError("chat completion failed")


# ---------- 归并流程 ----------
async def _call_with_repair(client, op, payload, validator, *, max_repairs: int = 1):
    """调用一次 + （完整性不成立时）修复重试一次；仍不成立 → ContractError。"""
    parsed, usage = await client.complete(op, payload)
    groups, issues = validator(parsed)
    sends = 1
    usages = [usage]
    repairs = 0
    while not partition_ok(issues) and repairs < max_repairs:
        repairs += 1
        parsed, usage = await client.complete(op, payload, hint=repair_hint(issues), is_retry=True)
        sends += 1
        usages.append(usage)
        groups, issues = validator(parsed)
    if not partition_ok(issues):
        raise ContractError(f"{op} 分组不构成完全划分: "
                            f"missing={issues['missing_ids'][:20]} unknown={issues['unknown_ids'][:20]} "
                            f"dup={issues['duplicate_ids'][:20]}")
    return groups, issues, sends, usages


def _sum_usage(usages: Iterable[Mapping[str, int]]) -> dict[str, int]:
    total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    for u in usages:
        for k in total:
            total[k] += int(u.get(k, 0) or 0)
    return total


async def merge_project(client, project: str, entries: Sequence[Entry],
                        batch_max: int = BATCH_MAX_ENTRIES) -> dict:
    batches = plan_batches(entries, batch_max)
    batch_results = []
    usages: list[Mapping[str, int]] = []
    for bi, batch in enumerate(batches):
        payload = merge_payload(project, batch)
        groups, issues, sends, batch_usages = await _call_with_repair(
            client, "merge", payload, lambda p, b=batch: validate_groups(b, p))
        usages.extend(batch_usages)
        batch_results.append({"batch_index": bi, "ids": [e.id for e in batch],
                              "groups": groups, "issues": issues, "sends": sends,
                              "usages": batch_usages})
    total_sends = sum(b["sends"] for b in batch_results)
    if len(batch_results) == 1:
        return {"groups": batch_results[0]["groups"], "sends": total_sends,
                "batches": batch_results, "reconciled": False,
                "usage": _sum_usage(usages)}
    all_groups = [g for b in batch_results for g in b["groups"]]
    entry_by_id = {e.id: e for e in entries}
    payload = reconcile_payload(project, all_groups)
    groups, issues, sends, rec_usages = await _call_with_repair(
        client, "reconcile", payload,
        lambda p: validate_reconcile(all_groups, entry_by_id, p))
    usages.extend(rec_usages)
    return {"groups": groups, "sends": total_sends + sends,
            "batches": batch_results, "reconciled": True, "reconcile_sends": sends,
            "usage": _sum_usage(usages)}


async def merge_project_warm(client, project: str, prior_groups: Sequence[Mapping[str, Any]],
                             new_entries: Sequence[Entry],
                             text_by_id: Mapping[int, str],
                             batch_max: int = BATCH_MAX_ENTRIES) -> dict:
    """warm-start 增量：旧组作为 prior，只让新条目接入/修订；未引用旧组原样保留。

    新条目超过一批时按批顺序推进（每批基于上一批更新后的 groups，保证组身份稳定）。
    """
    current = [dict(g) for g in prior_groups]
    chunks = plan_batches(new_entries, batch_max)
    sends = 0
    usages: list[Mapping[str, int]] = []
    for chunk in chunks:
        payload = warm_payload(project, current, chunk)
        groups, issues, s, chunk_usages = await _call_with_repair(
            client, "warm", payload,
            lambda p, cur=current, ch=chunk: validate_warm(cur, ch, p, text_by_id))
        current = groups
        sends += s
        usages.extend(chunk_usages)
    return {"groups": current, "sends": sends, "reconciled": False, "warm": True,
            "batches": [{"ids": [e.id for e in c]} for c in chunks],
            "usage": _sum_usage(usages)}


def cross_project_violations(project_groups: Mapping[str, Sequence[Mapping[str, Any]]],
                             entry_by_id: Mapping[int, Entry]) -> list[str]:
    bad: list[str] = []
    for pid, groups in project_groups.items():
        for g in groups:
            for i in g["ids"]:
                e = entry_by_id.get(i)
                if e is None or e.project_id != pid:
                    bad.append(f"group in {pid} contains {i} from {e.project_id if e else '?'}")
    return bad


def build_census(entries: Sequence[Entry], project_groups: Mapping[str, Sequence[Mapping[str, Any]]],
                 exact_dups: Sequence[Mapping[str, Any]], meta: Mapping[str, Any],
                 usage_total: Mapping[str, int]) -> dict:
    per: dict[str, dict] = {}
    for e in entries:
        per.setdefault(e.project_id, {"project": e.project, "n_entries": 0,
                                      "input_chars": 0, "groups": []})
        per[e.project_id]["n_entries"] += 1
        per[e.project_id]["input_chars"] += len(e.text) + len(e.context)
    for pid, groups in project_groups.items():
        per.setdefault(pid, {"project": "", "n_entries": 0, "input_chars": 0, "groups": []})
        per[pid]["groups"] = list(groups)

    totals = {"n_entries": 0, "n_groups": 0, "n_duplicate_groups": 0, "n_duplicate_entries": 0,
              "n_revision_groups": 0, "n_revision_entries": 0, "n_conflict_groups": 0,
              "n_conflict_entries": 0, "n_vague_groups": 0, "n_vague_entries": 0,
              "n_noise_groups": 0, "n_noise_entries": 0, "n_superseded_groups": 0,
              "n_superseded_entries": 0, "n_current_groups": 0, "current_chars": 0,
              "input_chars": 0, "n_flags_with_literal_quote": 0, "n_flags_without_literal_quote": 0,
              "n_unassigned": 0}
    conflict_list: list[dict] = []
    vague_list: list[dict] = []
    noise_list: list[dict] = []
    unflagged_conflict_candidates: list[dict] = []
    for pid, row in per.items():
        groups = row["groups"]
        row.update({"n_groups": len(groups), "n_duplicate_groups": 0, "n_duplicate_entries": 0,
                    "n_revision_groups": 0, "n_revision_entries": 0, "n_conflict_groups": 0,
                    "n_conflict_entries": 0, "n_vague_groups": 0, "n_vague_entries": 0,
                    "n_noise_groups": 0, "n_noise_entries": 0, "n_superseded_groups": 0,
                    "n_superseded_entries": 0, "n_current_groups": 0, "current_chars": 0,
                    "n_flags_with_literal_quote": 0, "n_flags_without_literal_quote": 0})
        used: set[int] = set()
        for g in groups:
            n = len(g["ids"])
            used.update(g["ids"])
            if g["relation"] == "duplicate" and n > 1:
                row["n_duplicate_groups"] += 1
                row["n_duplicate_entries"] += n - 1
            if g["relation"] == "revision" and n > 1:
                row["n_revision_groups"] += 1
                row["n_revision_entries"] += n - 1
            if "conflict" in g["flags"]:
                row["n_conflict_groups"] += 1
                row["n_conflict_entries"] += n
                conflict_list.append({"project": row["project"], "ids": g["ids"],
                                      "claim": g["claim"], "reason": g["flag_reason"],
                                      "quote": g["quote"], "quote_literal": g["quote_literal"]})
            if "vague" in g["flags"]:
                row["n_vague_groups"] += 1
                row["n_vague_entries"] += n
                vague_list.append({"project": row["project"], "ids": g["ids"],
                                   "claim": g["claim"], "reason": g["flag_reason"],
                                   "quote": g["quote"], "quote_literal": g["quote_literal"]})
            if "noise" in g["flags"]:
                row["n_noise_groups"] += 1
                row["n_noise_entries"] += n
                noise_list.append({"project": row["project"], "ids": g["ids"],
                                   "quote": g["quote"], "reason": g["flag_reason"]})
            if g["state"] == "superseded":
                row["n_superseded_groups"] += 1
                row["n_superseded_entries"] += n
            if g["state"] == "current" and "noise" not in g["flags"]:
                row["n_current_groups"] += 1
                row["current_chars"] += len(g["claim"])
            for f in g["flags"]:
                if g["quote_literal"]:
                    row["n_flags_with_literal_quote"] += 1
                else:
                    row["n_flags_without_literal_quote"] += 1
            if n > 1 and not g["flags"] and g["relation"] != "duplicate":
                unflagged_conflict_candidates.append(
                    {"project": row["project"], "ids": g["ids"], "claim": g["claim"],
                     "relation": g["relation"], "state": g["state"]})
        row["n_unassigned"] = len([e for e in entries if e.project_id == pid and e.id not in used])
        for k in ("n_entries", "n_groups", "n_duplicate_groups", "n_duplicate_entries",
                  "n_revision_groups", "n_revision_entries", "n_conflict_groups",
                  "n_conflict_entries", "n_vague_groups", "n_vague_entries",
                  "n_noise_groups", "n_noise_entries", "n_superseded_groups",
                  "n_superseded_entries", "n_current_groups", "current_chars", "input_chars",
                  "n_flags_with_literal_quote", "n_flags_without_literal_quote", "n_unassigned"):
            totals[k] += row.get(k, 0)
        del groups
    totals["char_saving_fraction"] = (1 - totals["current_chars"] / totals["input_chars"]
                                      if totals["input_chars"] else None)
    totals["exact_duplicate_groups_sql"] = len(exact_dups)
    totals["exact_duplicate_rows_sql"] = sum(int(d["count"]) for d in exact_dups)
    totals["model_duplicate_groups"] = totals["n_duplicate_groups"]
    totals["all_input_ids_accounted"] = totals["n_unassigned"] == 0
    return {"totals": totals, "per_project": per, "conflicts": conflict_list,
            "vague": vague_list, "noise": noise_list,
            "unflagged_multi_member_groups": unflagged_conflict_candidates,
            "model": CHAT_MODEL, "mode": meta.get("mode"), "usage": dict(usage_total)}


# ---------- 派生落盘 ----------
def write_derived(out_dir: Path, report: Mapping[str, Any]) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / DERIVED_DB
    if path.exists():
        path.unlink()
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE dv_runs (
      run_id TEXT PRIMARY KEY, started_at TEXT, finished_at TEXT, mode TEXT, model TEXT,
      db_path TEXT, db_rows INTEGER, db_digest TEXT, sends INTEGER, status TEXT,
      char_saving_fraction REAL, payload_json TEXT);
    CREATE TABLE dv_entries (
      entry_id INTEGER PRIMARY KEY, project_id TEXT, project TEXT, text TEXT, context TEXT,
      source TEXT, occurred_at TEXT, created_at TEXT, status TEXT, supersedes_id TEXT);
    CREATE TABLE dv_groups (
      group_key TEXT PRIMARY KEY, project_id TEXT, project TEXT, claim TEXT, state TEXT,
      relation TEXT, flags TEXT, flag_reason TEXT, quote TEXT, quote_literal INTEGER,
      confidence TEXT, n_members INTEGER);
    CREATE TABLE dv_members (
      group_key TEXT, entry_id INTEGER, PRIMARY KEY (group_key, entry_id));
    CREATE INDEX ix_dv_groups_project ON dv_groups(project_id);
    CREATE INDEX ix_dv_members_entry ON dv_members(entry_id);
    """)
    rep = report
    con.execute("INSERT INTO dv_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
        rep["run_id"], rep["started_at"], rep["finished_at"], rep["mode"], rep["model"],
        rep["source"]["path"], rep["source"]["rows_before"], rep["integrity"]["source_digest_before"],
        rep["sends_total"], rep["status"], rep["census"]["totals"].get("char_saving_fraction"),
        json.dumps({"config": rep.get("config"), "integrity": rep.get("integrity"),
                    "usage": rep.get("usage")}, ensure_ascii=False)))
    for e in rep["_entries_for_db"]:
        con.execute("INSERT INTO dv_entries VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (e["id"], e["project_id"], e["project"], e["text"], e["context"],
                     e["source"], e["occurred_at"], e["created_at"], e["status"], e["supersedes_id"]))
    for k, g in rep["_groups_for_db"]:
        con.execute("INSERT INTO dv_groups VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (k, g["project_id"], g["project"], g["claim"], g["state"], g["relation"],
                     json.dumps(g["flags"], ensure_ascii=False), g["flag_reason"], g["quote"],
                     1 if g["quote_literal"] else 0 if g["quote_literal"] is not None else None,
                     g["confidence"], len(g["ids"])))
        for i in g["ids"]:
            con.execute("INSERT INTO dv_members VALUES (?,?)", (k, i))
    con.commit()
    con.close()
    return path


def render_current_view(census: Mapping[str, Any]) -> str:
    lines = ["# 真实台账派生视图 · 当前有效需求（方案 A，只读）", ""]
    t = census["totals"]
    lines.append(f"- 输入条目：{t['n_entries']} 条 / 派生组：{t['n_groups']} 组；"
                 f"当前有效组 {t['n_current_groups']}；冲突组 {t['n_conflict_groups']}；"
                 f"含糊组 {t['n_vague_groups']}；噪声组 {t['n_noise_groups']}")
    lines.append(f"- 字符压缩：输入 {t['input_chars']} → 当前有效 claim {t['current_chars']} char"
                 f"（节省 {t['char_saving_fraction'] * 100:.1f}%）" if t.get("char_saving_fraction") is not None else "")
    lines.append("")
    for pid, row in sorted(census["per_project"].items(), key=lambda kv: -kv[1]["n_entries"]):
        lines.append(f"## {row['project']}（{row['n_entries']} 条 → {row['n_groups']} 组）")
        lines.append("")
        for g in row["groups"]:
            if g["state"] != "current" or "noise" in g["flags"]:
                continue
            mark = f" [{'/'.join(g['flags'])}]" if g["flags"] else ""
            lines.append(f"- {g['claim']}{mark}  ⟨{','.join(str(i) for i in g['ids'])}⟩")
        lines.append("")
    return "\n".join(lines)


# ---------- 运行 ----------
def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def preflight(db: Path, out_dir: Path) -> dict:
    db = db.resolve()
    if not db.is_file():
        raise DerivedViewError(f"source db not found: {db}")
    out_dir = out_dir.resolve()
    try:
        out_dir.relative_to(TASK_TEMP_ROOT.resolve())
    except ValueError as exc:
        raise DerivedViewError(
            f"out dir must be under {TASK_TEMP_ROOT} (never tridea-data)") from exc
    return {"db": db, "out": out_dir}


def _new_run_id() -> str:
    return datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + hashlib.sha256(
        str(time.time_ns()).encode()).hexdigest()[:6]


async def run_derived_view(db_path: Path, out_dir: Path, *, mode: str = "fake",
                           env_file: Path = ENV_FILE, max_sends: int = MAX_HTTP_SENDS,
                           projects_filter: Sequence[str] = (), batch_max: int = BATCH_MAX_ENTRIES,
                           client: Any | None = None,
                           store_dir: Path | None = None,
                           changed_only: bool = False,
                           allow_fake_store: bool = False) -> dict:
    pf = preflight(db_path, out_dir)
    out_dir = pf["out"]
    out_dir.mkdir(parents=True, exist_ok=True)
    started = _now()
    run_id = _new_run_id()

    guard = guard_selftest(out_dir / "_guard")
    if store_dir is not None and mode == "fake" and not allow_fake_store:
        raise DerivedViewError("fake 模式禁止写持久派生库（会污染真实派生结果）；测试请传 allow_fake_store=True")

    prod_guard = GuardLog()
    con = ro_connect(db_path, prod_guard)
    meta = db_meta(con, db_path)
    before = row_hashes(con)
    entries = load_entries(con)
    exact_dups = exact_duplicate_groups(con)
    meta["rows_before"] = len(entries)
    meta["digest_before"] = all_rows_digest(before)
    meta["max_id_before"] = max(before) if before else 0
    snapshot = {"ids": len(before), "max_id": meta["max_id_before"],
                "digest": meta["digest_before"],
                "rows": {str(k): v for k, v in sorted(before.items())}}
    (out_dir / "source_snapshot.json").write_text(
        json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")

    selected = list(entries)
    if projects_filter:
        want = {s.strip().lower() for s in projects_filter if s.strip()}
        selected = [e for e in selected if e.project_id.lower() in want
                    or e.project.lower() in want or e.project_id[:8] in want]
        if not selected:
            con.close()
            raise DerivedViewError(f"no entries matched --projects {list(projects_filter)}")

    by_project: dict[str, list[Entry]] = {}
    for e in selected:
        by_project.setdefault(e.project_id, []).append(e)
    # 大项目优先：send 预算先花在最有价值的项目上
    ordered = sorted(by_project.items(), key=lambda kv: -len(kv[1]))

    store_con = store.open_store(store_dir) if store_dir is not None else None
    store_before = store.store_summary(store_con) if store_con is not None else None
    last_max = store.project_last_max(store_con) if store_con is not None else {}
    skipped_projects = 0
    if changed_only:
        if store_con is None:
            con.close()
            raise DerivedViewError("--changed-only requires --store-dir")
        ordered = [(pid, rows) for pid, rows in ordered
                   if max(e.id for e in rows) > int(last_max.get(pid, 0))]
        skipped_projects = len(by_project) - len(ordered)
        if not ordered:
            con.close()
            store_con.close()
            empty = {"per_project": {}, "conflicts": [], "vague": [], "noise": [],
                     "unflagged_multi_member_groups": [], "model": CHAT_MODEL,
                     "mode": mode, "usage": {"prompt_tokens": 0, "completion_tokens": 0,
                                             "total_tokens": 0},
                     "totals": {"n_entries": 0, "n_groups": 0, "n_duplicate_groups": 0,
                                "n_duplicate_entries": 0, "n_revision_groups": 0,
                                "n_revision_entries": 0, "n_conflict_groups": 0,
                                "n_conflict_entries": 0, "n_vague_groups": 0,
                                "n_vague_entries": 0, "n_noise_groups": 0, "n_noise_entries": 0,
                                "n_superseded_groups": 0, "n_superseded_entries": 0,
                                "n_current_groups": 0, "current_chars": 0, "input_chars": 0,
                                "n_flags_with_literal_quote": 0,
                                "n_flags_without_literal_quote": 0, "n_unassigned": 0,
                                "char_saving_fraction": None, "all_input_ids_accounted": True}}
            report = {
                "run_id": run_id, "started_at": started, "finished_at": _now(), "mode": mode,
                "model": CHAT_MODEL if mode == "live" else "fake", "status": "UP-TO-DATE",
                "source": meta, "source_after": meta, "sends_total": 0,
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                "projects": {}, "census": empty,
                "config": {"batch_max_entries": batch_max, "max_sends": max_sends,
                           "min_start_interval_seconds": MIN_START_INTERVAL_SECONDS,
                           "max_tokens": MAX_TOKENS, "projects_filter": list(projects_filter),
                           "changed_only": True, "skipped_projects": skipped_projects},
                "integrity": {"guard_selftest": guard,
                              "guard_selftest_passed": guard_ok(guard),
                              "source_existing_rows_unchanged": True,
                              "partition_complete": True, "all_projects_covered": True,
                              "cross_project_violations": [],
                              "source_rows_before": len(before), "source_rows_after": len(before),
                              "source_digest_before": meta["digest_before"],
                              "source_digest_after": meta["digest_before"],
                              "authorizer_denials_on_production": len(prod_guard.denied)},
                "store_before": store_before,
            }
            (out_dir / MANIFEST).write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            report["out_dir"] = str(out_dir)
            return report

    owns_client = client is None
    if client is None:
        if mode == "fake":
            client = FakeDerivedClient()
        else:
            base, key = v2._load_config(env_file)
            client = DerivedLiveClient(base, key, out_dir / AUDIT,
                                       v2.RateGate(v2.SendBudget(max_sends, RETRY_SLOTS)))

    project_groups: dict[str, list] = {}
    project_meta: dict[str, dict] = {}
    sends_total = 0
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    store_latest = store.latest_groups(store_con) if store_con is not None else {}
    text_by_id = {e.id: e.haystack() for e in entries}
    try:
        for pid, project_entries in ordered:
            project = project_entries[0].project
            prior = store_latest.get(pid) if changed_only else None
            _t0 = time.time()
            if prior:
                new_entries = [e for e in project_entries
                               if e.id > int(last_max.get(pid, 0))]
                print(f"[warm] {project}: {len(project_entries)} entries, "
                      f"{len(new_entries)} new, {len(prior)} prior groups",
                      file=sys.stderr, flush=True)
                res = await merge_project_warm(client, project, prior, new_entries,
                                               text_by_id, batch_max)
            else:
                print(f"[merge] {project}: {len(project_entries)} entries, "
                      f"{len(plan_batches(project_entries, batch_max))} batches",
                      file=sys.stderr, flush=True)
                res = await merge_project(client, project, project_entries, batch_max)
            project_groups[pid] = res["groups"]
            sends_total += res["sends"]
            for k in usage_total:
                usage_total[k] += int(res.get("usage", {}).get(k, 0) or 0)
            project_meta[pid] = {"project": project, "n_entries": len(project_entries),
                                 "n_batches": len(res["batches"]), "sends": res["sends"],
                                 "reconciled": res["reconciled"],
                                 "warm": bool(res.get("warm"))}
            print(f"[{'warm' if res.get('warm') else 'merge'}] {project}: done in "
                  f"{time.time() - _t0:.0f}s (sends={res['sends']}, groups={len(res['groups'])})",
                  file=sys.stderr, flush=True)
    finally:
        if owns_client:
            await client.close()
        con.close()

    # 源库不变性：既有 id 的逐行哈希必须逐位相同；新行只允许是追加
    con2 = ro_connect(db_path)
    after = row_hashes(con2)
    meta_after = db_meta(con2, db_path)
    entries_after = {e.id: e for e in load_entries(con2)}
    con2.close()
    changed = [i for i, h in before.items() if after.get(i) != h]
    new_ids = sorted(set(after) - set(before))
    integrity = {
        "guard_selftest": guard,
        "guard_selftest_passed": guard_ok(guard),
        "authorizer_denials_on_production": len(prod_guard.denied),
        "source_rows_before": len(before),
        "source_rows_after": len(after),
        "source_digest_before": all_rows_digest(before),
        "source_digest_after": all_rows_digest(after),
        "source_existing_rows_unchanged": not changed,
        "source_changed_ids": changed[:50],
        "source_new_ids_during_run": new_ids,
        "source_expected_append_only": not changed,
    }
    violations = cross_project_violations(project_groups, entries_after)
    census_entries = [e for e in selected if e.project_id in project_groups]
    assigned = {i for groups in project_groups.values() for g in groups for i in g["ids"]}
    unassigned = sorted({e.id for e in census_entries} - assigned)
    extra = sorted(assigned - {e.id for e in census_entries})
    integrity.update({
        "cross_project_violations": violations,
        "selected_ids": len(census_entries),
        "derived_assigned_ids": len(assigned),
        "unassigned_ids": unassigned[:50],
        "extra_ids": extra[:50],
        "partition_complete": not unassigned and not extra,
        "all_projects_covered": set(project_groups) == {pid for pid, _ in ordered},
        "changed_only": changed_only,
        "skipped_projects": skipped_projects,
        "db_journal_mode": meta["journal_mode"],
        "db_journal_mode_after": meta_after["journal_mode"],
    })

    census = build_census(census_entries, project_groups, exact_dups, {"mode": mode}, usage_total)
    census["per_project"] = {pid: {**row, "groups": project_groups.get(pid, [])}
                             for pid, row in census["per_project"].items()}
    # 只读模式下的「当前视图」内容
    _entries_for_db = [{"id": e.id, "project_id": e.project_id, "project": e.project,
                        "text": e.text, "context": e.context, "source": e.source,
                        "occurred_at": e.occurred_at, "created_at": e.created_at,
                        "status": e.status, "supersedes_id": e.supersedes_id}
                       for e in selected if e.project_id in project_groups]
    _groups_for_db = []
    for pid, groups in project_groups.items():
        project = by_project[pid][0].project
        for gi, g in enumerate(groups):
            _groups_for_db.append((f"{pid[:8]}-g{gi:04d}", {**g, "project_id": pid, "project": project}))

    status = "COMPLETE" if all(integrity.get(k) for k in (
        "guard_selftest_passed", "source_existing_rows_unchanged",
        "partition_complete", "all_projects_covered")) and not violations else "FAILED"
    if mode == "fake" and status == "COMPLETE":
        status = "PLUMBING-OK"

    report = {
        "run_id": run_id, "started_at": started, "finished_at": _now(), "mode": mode,
        "model": CHAT_MODEL if mode == "live" else "fake", "status": status,
        "source": meta, "source_after": meta_after,
        "config": {"batch_max_entries": batch_max, "max_sends": max_sends,
                   "min_start_interval_seconds": MIN_START_INTERVAL_SECONDS,
                   "max_tokens": MAX_TOKENS, "projects_filter": list(projects_filter),
                   "changed_only": changed_only, "skipped_projects": skipped_projects},
        "sends_total": sends_total, "usage": usage_total,
        "projects": project_meta, "integrity": integrity, "census": census,
        "limits": [
            "派生视图只读：不回写生产台账；裁决/合并结论仅在派生库中。",
            "occurred_at 缺失时以 id/created_at 顺序作为时间代理（真实库 413/572 缺 occurred_at）。",
            "冲突计数是模型判断 + 人工逐条核对的交集，见 report 的 verification 段。",
            "字符压缩率 != token 节省率；本报告不把 char 当 token 用。",
        ],
        "_entries_for_db": _entries_for_db,
        "_groups_for_db": _groups_for_db,
        "_project_groups": project_groups,
    }
    derived_path = write_derived(out_dir, report)
    if store_con is not None:
        store_entries: dict[str, list[dict]] = {}
        for pid in project_groups:
            store_entries[pid] = [{"id": e.id, "project_id": e.project_id, "project": e.project,
                                   "text": e.text, "context": e.context, "source": e.source,
                                   "occurred_at": e.occurred_at, "created_at": e.created_at,
                                   "status": e.status, "supersedes_id": e.supersedes_id}
                                  for e in by_project[pid]]
        report["store_write"] = store.persist_report(store_con, report, store_entries)
        report["store_after"] = store.store_summary(store_con)
        store_con.close()
    if store_before is not None:
        report["store_before"] = store_before
    (out_dir / MANIFEST).write_text(
        json.dumps({k: v for k, v in report.items() if not k.startswith("_")},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / CENSUS_JSON).write_text(json.dumps(census, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    (out_dir / CURRENT_VIEW_MD).write_text(render_current_view(census), encoding="utf-8")
    report["derived_db"] = str(derived_path)
    report["out_dir"] = str(out_dir)
    return report


# ---------- CLI ----------
def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="真实台账只读派生视图（方案 A）")
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--mode", choices=("fake", "live"), default="fake")
    ap.add_argument("--env-file", type=Path, default=ENV_FILE)
    ap.add_argument("--max-sends", type=int, default=MAX_HTTP_SENDS)
    ap.add_argument("--batch-max", type=int, default=BATCH_MAX_ENTRIES)
    ap.add_argument("--projects", default="", help="逗号分隔的 project id/name 前缀（默认全部）")
    ap.add_argument("--store-dir", type=Path, default=None,
                    help="持久派生库目录（默认不持久化；传此参数=写入 X:\\Workspace\\tridea-data\\derived 类路径）")
    ap.add_argument("--changed-only", action="store_true",
                    help="只重算有新增条目的项目（需要 --store-dir）")
    ap.add_argument("--import-run", type=Path, default=None,
                    help="把一次已完成 run 的 temp 派生库导入持久库（不调用模型，不读 --db）")
    ap.add_argument("--dry-run", action="store_true", help="只打印批次计划，不发请求")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    out_dir = args.out or (TASK_TEMP_ROOT / f"run-{datetime.now():%Y%m%dT%H%M%S}")
    try:
        pf = preflight(args.db, out_dir)
    except DerivedViewError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    filters = [s for s in args.projects.split(",") if s.strip()]
    if args.import_run is not None:
        if args.store_dir is None:
            print("ERROR: --import-run requires --store-dir", file=sys.stderr)
            return 2
        con = store.open_store(args.store_dir)
        try:
            out = store.import_run_dir(con, args.import_run)
            out["store"] = store.store_summary(con)
        finally:
            con.close()
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    if args.dry_run:
        con = ro_connect(pf["db"])
        entries = load_entries(con)
        meta = db_meta(con, pf["db"])
        con.close()
        if filters:
            want = {s.strip().lower() for s in filters}
            entries = [e for e in entries if e.project_id.lower() in want
                       or e.project.lower() in want or e.project_id[:8] in want]
        if args.changed_only:
            if args.store_dir is None:
                print("ERROR: --changed-only requires --store-dir", file=sys.stderr)
                return 2
            st = store.open_store(args.store_dir)
            last = store.project_last_max(st)
            st.close()
            entries = [e for e in entries if e.id > int(last.get(e.project_id, 0))]
        by: dict[str, list[Entry]] = {}
        for e in entries:
            by.setdefault(e.project_id, []).append(e)
        plan = {}
        total = 0
        for pid, rows in sorted(by.items(), key=lambda kv: -len(kv[1])):
            batches = plan_batches(rows, args.batch_max)
            total += len(batches) + (1 if len(batches) > 1 else 0)
            plan[rows[0].project] = {"entries": len(rows), "batches": [len(b) for b in batches],
                                     "expected_sends": len(batches) + (1 if len(batches) > 1 else 0)}
        print(json.dumps({"db": meta, "projects": plan,
                          "expected_sends": total, "budget": args.max_sends},
                         ensure_ascii=False, indent=2))
        return 0
    try:
        report = asyncio.run(run_derived_view(
            pf["db"], pf["out"], mode=args.mode, env_file=args.env_file,
            max_sends=args.max_sends, projects_filter=filters, batch_max=args.batch_max,
            store_dir=args.store_dir, changed_only=args.changed_only))
    except (DerivedViewError, ContractError, InconclusiveError, IntegrityError) as exc:
        print(f"INCONCLUSIVE/FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    summary = {
        "run_id": report["run_id"], "status": report["status"], "mode": report["mode"],
        "sends_total": report["sends_total"],
        "entries": report["census"]["totals"]["n_entries"],
        "groups": report["census"]["totals"]["n_groups"],
        "conflict_groups": report["census"]["totals"]["n_conflict_groups"],
        "vague_groups": report["census"]["totals"]["n_vague_groups"],
        "noise_groups": report["census"]["totals"]["n_noise_groups"],
        "char_saving_fraction": report["census"]["totals"].get("char_saving_fraction"),
        "integrity": {k: v for k, v in report["integrity"].items()
                      if k in ("guard_selftest_passed", "source_existing_rows_unchanged",
                               "partition_complete", "all_projects_covered")},
        "out_dir": report["out_dir"],
    }
    if report.get("store_write"):
        summary["store_write"] = report["store_write"]
    if report.get("store_after"):
        summary["store_after"] = report["store_after"]
    print(json.dumps(summary, ensure_ascii=False, indent=2) if args.json else
          json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if report["status"] in ("COMPLETE", "PLUMBING-OK", "UP-TO-DATE") else 1


if __name__ == "__main__":
    sys.exit(main())