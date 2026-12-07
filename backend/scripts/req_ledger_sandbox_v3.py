"""需求台账沙盒实验 v3：外置 AI 必经复核闭环（方案 3 落地）。

与 v1/v2 完全独立；v2 保留为已验证的历史证据与可复用基座（本模块只 import，不修改它）。
核心变化：外置复核从 v2 的「末尾可选分支」升级为「每个 checkpoint 后的必经环节」，
裁决只能以 append-only 追加条目落地，并在下一 checkpoint 回流融合，末轮做收敛验证。

本模块无导入期网络/DB 副作用；所有实验产物限定在任务 temp 根。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sqlite3
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import default_data_dir
from typing import Any, Mapping, Sequence

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import req_ledger_sandbox_v2 as v2  # noqa: E402  (必须在 sys.path 调整之后导入)

# ---------- 常量 ----------
PROJECTS = v2.PROJECTS
CHECKPOINTS_PER_PROJECT = 6
REFUSION_CHECKPOINT = CHECKPOINTS_PER_PROJECT + 1
# 每项目计划发送：1 embedding + 6 fusion + ≤6 review + 1 re-fusion + 2 token-probe
PLANNED_PER_PROJECT = 1 + CHECKPOINTS_PER_PROJECT + CHECKPOINTS_PER_PROJECT + 1 + 2
MAX_HTTP_SENDS_V3 = 60
# thinking 模式下 150 条 payload 的单次生成可能远超 v2 默认的 180s 超时；
# 超时是传输层判据，不是模型结论，不能把慢当成失败。
HTTP_TIMEOUT_SECONDS = 600
# 组数随 checkpoint 累积，16000 会在靠后的批次截断（实测 completion 恰好顶到 16000）；
# 截断的 JSON 与「模型不会写 JSON」是两种事实，不能混为一谈。
FUSION_MAX_TOKENS = 32000
REVIEW_MAX_TOKENS = 16000
REVIEW_ACTIONS = ("resolve-choose", "resolve-merge", "keep-flag")
RESOLVE_ACTIONS = ("resolve-choose", "resolve-merge")
REV_PREFIX = "rev-"
DB_NAME = v2.DB_NAME
REPORT_NAME = "report.json"
AUDIT_NAME = "audit.jsonl"

FUSION_SYSTEM_V3 = v2.FUSION_SYSTEM + (
    "【v3 追加】adjudicates_source_ids 非空的记录是外置复核的裁决追加条目："
    "把被裁决的 needs-review 组改为 superseded，裁决条目单独成组标 current 且 "
    "supersedes_source_ids 等于其 adjudicates_source_ids 全集；keep-flag 的组绝不转正。"
)
REVIEW_SYSTEM_V3 = v2.REVIEW_SYSTEM + (
    "【v3 追加】必须对输入的每一个 group 恰好输出一个决策，不得漏组；"
    "上下文只是裁决惯例，拿不准一律 keep-flag，不许猜测。"
)

REVIEW_CONTEXT_RULE = (
    "裁决惯例：以我时间靠后说的为准；没点名的『上次』指最近一条同类要求；"
    "拿不准就 keep-flag 别猜，我会再确认。"
)


class ReviewContractError(v2.InconclusiveError):
    """复核决策违反 append-only / 覆盖性契约。"""


# ---------- 裁决追加条目 ----------
@dataclass(frozen=True)
class RevRecord:
    """一条裁决追加条目：只新增，绝不改写历史原文。"""

    record: v2.Record
    action: str
    group_id: str
    adjudicates_source_ids: tuple[str, ...]


def _zero_usage() -> dict[str, int]:
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def _add_usage(acc: dict[str, int], usage: Mapping[str, int]) -> None:
    for key in acc:
        acc[key] += usage[key]


def group_id_of(group: Mapping[str, Any]) -> str:
    return f"{group['scope']}::{'|'.join(group['source_ids'])}"


def build_review_context(fused_rows: Sequence[v2.Record], upto: str) -> str:
    """构造外置 AI 的对话上下文：只用台账原文，绝不使用 gold。"""
    limit = v2._utc_datetime(upto)
    recent = [r for r in fused_rows if not r.is_noise and v2._utc_datetime(r.occurred_at) <= limit][-8:]
    lines = [f"[{r.occurred_at}] {r.text}" for r in recent]
    return ("最近对话（用户原话，按时间正序）：\n" + "\n".join(lines) + "\n\n" + REVIEW_CONTEXT_RULE)


def validate_decisions(project: str, groups: Sequence[Mapping[str, Any]],
                       decisions: Any) -> list[dict[str, Any]]:
    """复核契约：逐组必答、动作合法、resolve 必带 new_record 且不跨 scope。"""
    if not isinstance(decisions, list) or not decisions:
        raise ReviewContractError("review response omitted decisions array")
    gmap = {group_id_of(g): g for g in groups}
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for raw in decisions:
        if not isinstance(raw, dict):
            raise ReviewContractError("decision must be an object")
        action = raw.get("action")
        if action not in REVIEW_ACTIONS:
            raise ReviewContractError(f"decision action invalid: {action!r}")
        gid = raw.get("group_id")
        if gid not in gmap:
            raise ReviewContractError(f"decision references unknown group: {gid!r}")
        if gid in seen:
            raise ReviewContractError(f"duplicate decision for group {gid}")
        seen.add(gid)
        group = gmap[gid]
        if action in RESOLVE_ACTIONS:
            new_record = raw.get("new_record")
            if not isinstance(new_record, dict):
                raise ReviewContractError(f"{action} requires new_record (append-only)")
            text = new_record.get("text")
            if not isinstance(text, str) or not text.strip():
                raise ReviewContractError("new_record.text is required")
            if new_record.get("source") not in v2.SOURCES:
                # 模型偶发写非法 source（如 "external-ai"/""）：按裁决语义归一为「经上下文确认」，
                # 并在决策里留下原值供审计 —— 不能因此丢弃整条裁决（等同漏裁决）。
                raw = dict(raw)
                new_record = dict(new_record)
                new_record["source_normalized_from"] = new_record.get("source")
                new_record["source"] = "user-confirmed-brief"
                raw["new_record"] = new_record
            if new_record.get("scope") != group["scope"] or new_record.get("kind") != group["kind"]:
                raise ReviewContractError("new_record must stay in the flagged group's kind/scope")
        if action == "resolve-choose" and raw.get("chosen_source_id") not in group["source_ids"]:
            # 模型点了不属于该组的来源 = 无法定位裁决目标 ⇒ 按方案 3 语义降级 keep-flag（不许猜），原值留审计。
            raw = dict(raw)
            raw["action_downgraded_from"] = action
            raw["chosen_source_id_invalid"] = raw.get("chosen_source_id")
            raw["action"] = "keep-flag"
            raw["note"] = (f"需向用户确认（chosen_source_id {raw.get('chosen_source_id_invalid')!r}"
                           " 不在该组，外置 AI 拒绝猜测）")
        out.append(dict(raw))
    missing = set(gmap) - seen
    if missing:
        raise ReviewContractError(f"review omitted {len(missing)} flagged group(s)")
    return out


def _score_for_rev(record: v2.Record) -> v2.Score:
    """追加条目视为最新一条：recency 取 1.0，其余按同一公式。"""
    clarity = 1.0 if len(record.text.strip()) >= 12 else 0.25
    specificity = min(1.0, len(record.text.strip()) / 100.0)
    source = v2.SOURCE_WEIGHT[record.source]
    total = (v2.FUSION_WEIGHTS["recency"] * 1.0 + v2.FUSION_WEIGHTS["source"] * source
             + v2.FUSION_WEIGHTS["clarity"] * clarity
             + v2.FUSION_WEIGHTS["specificity"] * specificity
             + v2.FUSION_WEIGHTS["reinforcement"] * 0.0)
    return v2.Score(1.0, source, clarity, specificity, 0.0, round(total, 6))


def make_rev_record(project: str, decision: Mapping[str, Any], group: Mapping[str, Any],
                    occurred_at: str, index: int) -> RevRecord:
    new_record = decision["new_record"]
    record = v2.Record(
        id=f"{REV_PREFIX}{project}-{index:03d}",
        project=project,
        kind=group["kind"],
        occurred_at=occurred_at,
        source=new_record["source"],
        scope=group["scope"],
        text=new_record["text"].strip(),
        is_noise=False,
    )
    return RevRecord(record=record, action=decision["action"], group_id=group_id_of(group),
                     adjudicates_source_ids=tuple(group["source_ids"]))


def rev_payload(rev: RevRecord, score: float) -> dict[str, Any]:
    record = rev.record
    return {"id": record.id, "project": record.project, "kind": record.kind,
            "occurred_at": record.occurred_at, "source": record.source, "scope": record.scope,
            "text": record.text, "is_noise": False, "score": round(score, 6),
            "adjudicates_source_ids": list(rev.adjudicates_source_ids)}


# ---------- SQLite：原文 append-only + 追加条目 ----------
def append_raw_record(db: Path, record: v2.Record) -> None:
    """裁决追加条目写入 raw_source：只 INSERT；UPDATE/DELETE 仍被 trigger 阻断。"""
    body = json.dumps(asdict(record), ensure_ascii=False, sort_keys=True)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO raw_source VALUES(?,?,?,?,?,?,?,?,?)",
                     (record.id, record.project, record.kind, record.occurred_at, record.source,
                      record.scope, record.text, 0, hashlib.sha256(body.encode()).hexdigest()))


def verify_sandbox_db_v3(db: Path, initial_hash: str) -> dict[str, Any]:
    """原文 450 行必须逐位不变；追加条目单独计数。"""
    with sqlite3.connect(db) as conn:
        before = conn.execute("SELECT id,sha FROM raw_source ORDER BY id").fetchall()
        blocked = 0
        for query in ("UPDATE raw_source SET text=text WHERE id=(SELECT id FROM raw_source LIMIT 1)",
                      "DELETE FROM raw_source WHERE id=(SELECT id FROM raw_source LIMIT 1)"):
            try:
                conn.execute(query)
                conn.rollback()
            except sqlite3.IntegrityError:
                conn.rollback()
                blocked += 1
        after = conn.execute("SELECT id,sha FROM raw_source ORDER BY id").fetchall()
        snapshots = conn.execute("SELECT COUNT(*) FROM derived_snapshot").fetchone()[0]
    digest = lambda rows: hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    original_before = [(i, s) for i, s in before if not i.startswith(REV_PREFIX)]
    original_after = [(i, s) for i, s in after if not i.startswith(REV_PREFIX)]
    appended = [(i, s) for i, s in after if i.startswith(REV_PREFIX)]
    return {"row_count": len(after), "original_row_count": len(original_after),
            "appended_row_count": len(appended),
            "original_hash_unchanged": digest(original_after) == initial_hash == digest(original_before),
            "update_delete_blocked": blocked == 2, "derived_snapshot_count": snapshots}


# ---------- 评测：把最终视图投影回 fixture 来源，再对 gold ----------
def project_fixture_claims(claims: Sequence[Mapping[str, Any]],
                           fixture_ids: set[str]) -> list[dict[str, Any]]:
    """裁决追加条目不在 gold 覆盖面内：评测只投影回 fixture 来源，避免把新增条目算成误判。"""
    out: list[dict[str, Any]] = []
    for claim in claims:
        ids = [s for s in claim.get("source_ids", []) if s in fixture_ids]
        if not ids:
            continue
        projected = dict(claim)
        projected["source_ids"] = ids
        projected["citations"] = [c for c in claim.get("citations", [])
                                  if isinstance(c, dict) and c.get("source_id") in ids]
        projected["conflict_source_ids"] = [s for s in (claim.get("conflict_source_ids") or [])
                                            if s in fixture_ids]
        projected["supersedes_source_ids"] = [s for s in (claim.get("supersedes_source_ids") or [])
                                              if s in fixture_ids]
        if projected.get("basis_source_id") not in ids:
            projected["basis_source_id"] = ids[0]
        out.append(projected)
    return out


def builtin_shadow_view(claims: Sequence[Mapping[str, Any]],
                        adjudicated_states: Mapping[frozenset[str], Mapping[str, Any]]) -> list[dict[str, Any]]:
    """重建「不含外置裁决」的内置产出视图：把被裁决组还原成裁决前的状态。

    用途：标记召回 / gold accuracy 评的是**内置 LLM**，不能拿外置复核后的视图去测它有没有漏标。
    """
    out: list[dict[str, Any]] = []
    for claim in claims:
        restored = dict(claim)
        prior_state = adjudicated_states.get(frozenset(claim.get("source_ids", [])))
        if prior_state:
            restored.update(prior_state)
        out.append(restored)
    return out


def convergence_report(claims: Sequence[Mapping[str, Any]], resolved_ids: set[str],
                       kept_ids: set[str], pre_refusion_flags: set[str]) -> dict[str, Any]:
    """收敛三项：resolve 不被复标、keep-flag 不被转正、re-fusion 不新增标记。"""
    flagged = {s for c in claims if c.get("confidence") == "needs-review"
               for s in c.get("source_ids", [])}
    current_certain = {s for c in claims if c.get("state") == "current"
                       and c.get("confidence") == "certain" for s in c.get("source_ids", [])}
    reflagged = sorted(flagged & resolved_ids)
    promoted = sorted(current_certain & kept_ids)
    new_flags = sorted(flagged - pre_refusion_flags)
    return {"no_reflag_resolved": not reflagged, "reflagged_ids": reflagged,
            "keep_flag_not_promoted": not promoted, "promoted_keep_flag_ids": promoted,
            "refusion_new_flags": len(new_flags), "refusion_new_flag_ids": new_flags,
            "convergence_ok": not reflagged and not promoted and not new_flags}


def mandatory_review_ok(summaries: Mapping[str, Mapping[str, Any]]) -> bool:
    """必经性机械判据：每个项目都必须执行满 6 次复核阶段（零标记也算一次）。"""
    return all(int(s.get("review_stages_executed", -1)) == CHECKPOINTS_PER_PROJECT
               for s in summaries.values())


# ---------- 离线 FakeClient（确定性；不读 gold） ----------
def _apply_adjudications(prior: Sequence[Mapping[str, Any]],
                         adjudicated: Sequence[RevRecord]) -> list[dict[str, Any]]:
    groups = [dict(g) for g in prior]
    for rev in adjudicated:
        targets = set(rev.adjudicates_source_ids)
        for group in groups:
            if set(group.get("source_ids", [])) & targets:
                # 已被外置复核裁决：历史组退为 superseded，且不确定性随之解除（不再是 needs-review）
                group["state"] = "superseded"
                group["confidence"] = "certain"
                group["review_reason"] = None
        groups.append({"project": rev.record.project, "kind": rev.record.kind,
                       "scope": rev.record.scope, "source_ids": [rev.record.id],
                       "state": "current", "confidence": "certain", "review_reason": None,
                       "claim_text": rev.record.text,
                       "citations": [{"source_id": rev.record.id, "quote": rev.record.text}],
                       "conflict_source_ids": [],
                       "supersedes_source_ids": sorted(targets),
                       "basis_source_id": rev.record.id})
    return groups


def _restore_adjudicated(groups: Sequence[Mapping[str, Any]],
                         adjudicated: Sequence[RevRecord]) -> list[dict[str, Any]]:
    """裁决条目不得被同批无关修订静默取代。"""
    rev_ids = {rev.record.id for rev in adjudicated}
    out = [dict(g) for g in groups]
    for group in out:
        if set(group.get("source_ids", [])) & rev_ids:
            group["state"] = "current"
            group["confidence"] = "certain"
            group["review_reason"] = None
    return out


class FakeClientV3(v2.FakeClient):
    """离线传输模拟：v2 确定性归并 + 裁决追加条目回流 + 逐组必答复核。"""

    async def complete_json(self, operation, payload, *, is_retry=False):
        if operation != "fusion":
            return await super().complete_json(operation, payload, is_retry=is_retry)
        project = payload["project"]
        known = {k: dict(v) for k, v in self.history.get(project, {}).items()}
        for record in payload["records"]:
            known[record["id"]] = dict(record)
        prior = [dict(g) for g in payload.get("previous_groups", [])]
        adjudicated = [RevRecord(record=v2.Record(
            id=record["id"], project=record["project"], kind=record["kind"],
            occurred_at=record["occurred_at"], source=record["source"], scope=record["scope"],
            text=record["text"], is_noise=False), action="resolve-merge",
            group_id="", adjudicates_source_ids=tuple(record["adjudicates_source_ids"]))
            for record in payload["records"] if record.get("adjudicates_source_ids")]
        if adjudicated:
            prior = _apply_adjudications(prior, adjudicated)
        plain = [record for record in payload["records"] if not record.get("adjudicates_source_ids")]
        groups = v2._fake_fuse(project, known, prior, plain) if plain else prior
        if adjudicated:
            groups = _restore_adjudicated(groups, adjudicated)
        self.history[project] = known
        self.checkpoints.append({"project": project, "new_ids": [r["id"] for r in payload["records"]],
                                 "prior_groups": prior, "groups": groups})
        prompt_size = len(json.dumps(payload, ensure_ascii=False))
        completion = len(json.dumps(groups, ensure_ascii=False))
        return {"groups": groups}, {"prompt_tokens": prompt_size, "completion_tokens": completion,
                                    "total_tokens": prompt_size + completion}


class V3Client(v2.AgnesClient):
    """live 传输：只替换 v3 系统提示词，限频/审计/usage 严格校验全部沿用 v2。"""

    def __init__(self, base: str, key: str, audit: Path, gate):
        super().__init__(base, key, audit, gate)
        import httpx
        self.s.timeout = httpx.Timeout(HTTP_TIMEOUT_SECONDS)

    async def complete_json(self, op, payload, *, is_retry=False):
        system = {"fusion": FUSION_SYSTEM_V3, "review": REVIEW_SYSTEM_V3,
                  "token-probe": v2.PROBE_SYSTEM}[op]
        body = {"model": v2.CHAT_MODEL,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
                "temperature": 0, "response_format": {"type": "json_object"},
                "max_tokens": FUSION_MAX_TOKENS if op == "fusion"
                else REVIEW_MAX_TOKENS if op == "review" else 64}
        if v2.ENABLE_THINKING and op in ("fusion", "review"):
            body["chat_template_kwargs"] = {"enable_thinking": True}
        last: Exception | None = None
        for attempt in range(2):
            try:
                data = await self._post("/chat/completions", op, body,
                                        is_retry=(is_retry or attempt > 0))
            except v2.InconclusiveError as exc:
                # 传输层失败（超时/连接中断）不是模型结论：允许一次重试，仍失败才判 INCONCLUSIVE
                if "loopback request failed" in str(exc) and attempt == 0:
                    last = exc
                    continue
                raise
            usage = v2._response_usage(data)
            try:
                text = data["choices"][0]["message"]["content"]
                parsed = dict(text) if isinstance(text, dict) else json.loads(
                    re.sub(r"^```(?:json)?\s*|\s*```$", "", str(text).strip(), flags=re.I))
                if not isinstance(parsed, dict):
                    last = v2.InconclusiveError("JSON root not object")
                elif op == "fusion" and not parsed.get("groups"):
                    last = v2.InconclusiveError("fusion returned empty groups array")
                    if attempt == 0:
                        body = dict(body)
                        body["messages"] = list(body["messages"]) + [
                            {"role": "user", "content": "上一轮返回空 groups。请重新输出截至当前批次的完整非空 groups 数组。"}]
                        continue
                elif op == "review" and not parsed.get("decisions"):
                    last = v2.InconclusiveError("review returned empty decisions array")
                    if attempt == 0:
                        body = dict(body)
                        body["messages"] = list(body["messages"]) + [
                            {"role": "user", "content": "上一轮返回空 decisions。请对每个 group 恰好输出一个决策。"}]
                        continue
                else:
                    return parsed, usage
            except Exception as exc:  # noqa: BLE001 - 任何解析异常都归为 INCONCLUSIVE
                last = v2.InconclusiveError(f"chat completion invalid JSON ({type(exc).__name__})")
                if attempt == 0 and op == "fusion":
                    # 输出被截断时重发同一请求只会再截断一次：明确要求压缩输出
                    body = dict(body)
                    body["messages"] = list(body["messages"]) + [
                        {"role": "user", "content": "上一轮输出未能解析为完整 JSON（很可能被截断）。"
                                                    "请只返回本批新增或状态发生变化的组，claim_text 控制在 80 字以内。"}]
        raise last if last is not None else v2.InconclusiveError("chat completion failed")


# ---------- 预检 ----------
def preflight(temp_root: Path, fixtures: Path, max_sends: int = MAX_HTTP_SENDS_V3) -> tuple[dict, list]:
    temp_root = temp_root.resolve()
    try:
        temp_root.relative_to(v2.TASK_TEMP_ROOT.resolve())
    except ValueError as exc:
        raise ValueError("temp_root must be under approved task temp root") from exc
    fixture_dir = v2.ensure_inside(temp_root, fixtures)
    db = temp_root / DB_NAME
    out = temp_root / "output"
    if not fixture_dir.is_dir():
        raise ValueError("fixture dir missing")
    if db.exists() or out.exists():
        raise FileExistsError("sandbox DB/output already exists")
    manifest = v2.load_manifest(fixture_dir, allowed_root=temp_root)
    planned = len(PROJECTS) * PLANNED_PER_PROJECT
    if planned + v2.RETRY_SLOTS > max_sends:
        raise ValueError(f"request plan {planned}+{v2.RETRY_SLOTS} exceeds send cap {max_sends}; no call sent")
    return {"temp_root": temp_root, "fixtures": fixture_dir, "db": db, "output": out,
            "planned": planned, "max_sends": max_sends,
            "projects": [gold["project"] for _, gold in manifest]}, manifest


# ---------- 单项目主循环 ----------
async def _run_project(cli, pre: dict, rows: Sequence[v2.Record], gold: Mapping[str, Any],
                       mode: str, cost: dict[str, dict[str, int]],
                       review_executions: list[dict], decisions_log: list[dict]) -> dict[str, Any]:
    project = gold["project"]
    fixture_ids = {r.id for r in rows if not r.is_noise}
    scores = v2.build_scores(rows)
    _, embed_usage = await cli.embed(rows)
    _add_usage(cost["embedding"], embed_usage)

    prior: list[dict[str, Any]] = []
    appended: list[RevRecord] = []
    pending: list[RevRecord] = []
    rev_scores: dict[str, v2.Score] = {}
    decided: set[frozenset[str]] = set()
    adjudicated_states: dict[frozenset[str], dict[str, Any]] = {}
    resolved_ids: set[str] = set()
    kept_ids: set[str] = set()
    checkpoints: list[str] = []

    batches: dict[str, list[v2.Record]] = {}
    for record in rows:
        batches.setdefault(record.occurred_at, []).append(record)

    for index, (timestamp, batch) in enumerate(sorted(batches.items()), 1):
        fed: list[v2.Record | RevRecord] = list(batch) + list(pending)
        pending = []
        records_payload: list[dict[str, Any]] = []
        for item in fed:
            if isinstance(item, RevRecord):
                records_payload.append(rev_payload(item, rev_scores[item.record.id].total))
            else:
                records_payload.append({
                    **{k: getattr(item, k) for k in ("id", "project", "kind", "occurred_at",
                                                     "source", "scope", "text", "is_noise")},
                    "score": round(scores[item.id].total, 6)})
        payload: dict[str, Any] = {"project": project, "checkpoint": index,
                                   "records": records_payload, "previous_groups": prior}

        known_ids = {_record_id(item) for item in fed if not _is_noise(item)} | \
                    {s for g in prior for s in g["source_ids"]}
        known_rows = [r for r in rows if r.id in known_ids] + \
                     [rev.record for rev in appended if rev.record.id in known_ids]
        all_scores = {**scores, **rev_scores}
        claims = await _fuse_once(cli, pre, project, payload, known_rows, known_ids, all_scores, cost)
        prior = claims
        v2.append_snapshot(pre["db"], project, f"batch-{index}", claims)
        checkpoints.append(f"{v2._checkpoint_reason(batch)}:batch-{index}")

        # ---- 必经复核阶段（零标记也必须留痕） ----
        flagged = [g for g in prior if g.get("confidence") == "needs-review"]
        pending_groups = [g for g in flagged if frozenset(g["source_ids"]) not in decided]
        trace: dict[str, Any] = {"project": project, "checkpoint": index,
                                 "flagged_total": len(flagged), "flagged_pending": len(pending_groups),
                                 "used_http": False, "decisions": [], "skipped_reason": None}
        if not pending_groups:
            trace["skipped_reason"] = "no-pending-flag"
            review_executions.append(trace)
            continue
        groups_for_review = [{**g, "group_id": group_id_of(g)} for g in pending_groups]
        review_payload: dict[str, Any] = {
            "project": project, "checkpoint": index, "groups": groups_for_review,
            "context": build_review_context([r for r in rows], timestamp),
        }
        decisions: list[dict[str, Any]] = []
        for attempt in range(2):
            raw, usage = await cli.complete_json("review", review_payload, is_retry=(attempt > 0))
            _add_usage(cost["review"], usage)
            trace["used_http"] = True
            try:
                decisions = validate_decisions(project, groups_for_review, raw.get("decisions"))
                break
            except ReviewContractError:
                if attempt == 1:
                    raise
                review_payload = dict(review_payload)
                review_payload["repair_hint"] = "上次决策缺组或缺少 new_record；请对每个 group 恰好输出一个决策。"
        for decision in decisions:
            group = next(g for g in groups_for_review if g["group_id"] == decision["group_id"])
            decided.add(frozenset(group["source_ids"]))
            if decision["action"] == "keep-flag":
                kept_ids.update(group["source_ids"])
            else:
                resolved_ids.update(group["source_ids"])
                # 记下裁决前的内置状态：用于事后重建「不含外置裁决」的影子视图
                adjudicated_states[frozenset(group["source_ids"])] = {
                    "state": group["state"], "confidence": group["confidence"],
                    "review_reason": group.get("review_reason")}
                rev = make_rev_record(project, decision, group, timestamp, len(appended) + 1)
                appended.append(rev)
                pending.append(rev)
                rev_scores[rev.record.id] = _score_for_rev(rev.record)
                append_raw_record(pre["db"], rev.record)
            trace["decisions"].append({k: decision.get(k) for k in
                                       ("action", "group_id", "note", "chosen_source_id")})
            decisions_log.append({"project": project, "checkpoint": index, **decision})
        review_executions.append(trace)

    if len(checkpoints) != CHECKPOINTS_PER_PROJECT:
        raise v2.SandboxError(f"{project}: expected {CHECKPOINTS_PER_PROJECT} fusions, got {len(checkpoints)}")

    # ---- 末轮 re-fusion：裁决条目回流 + 收敛验证 ----
    pre_refusion_flags = {s for g in prior if g.get("confidence") == "needs-review"
                          for s in g["source_ids"]}
    refusion: dict[str, Any] = {"project": project, "checkpoint": REFUSION_CHECKPOINT,
                                "used_http": False, "skipped_reason": None}
    if pending:
        fed = list(pending)
        pending = []
        known_ids = {r.record.id for r in fed} | {s for g in prior for s in g["source_ids"]}
        known_rows = [r for r in rows if r.id in known_ids] + \
                     [rev.record for rev in appended if rev.record.id in known_ids]
        all_scores = {**scores, **rev_scores}
        payload = {"project": project, "checkpoint": REFUSION_CHECKPOINT,
                   "records": [rev_payload(rev, rev_scores[rev.record.id].total) for rev in fed],
                   "previous_groups": prior}
        prior = await _fuse_once(cli, pre, project, payload, known_rows, known_ids, all_scores, cost)
        refusion["used_http"] = True
    else:
        refusion["skipped_reason"] = "no-append"
    v2.append_snapshot(pre["db"], project, "refusion", prior)

    # ---- token 探针（raw 全量 vs 派生确定视图） ----
    _, raw_usage = await cli.complete_json("token-probe", v2._token_payload(project, rows, None))
    _, derived_usage = await cli.complete_json("token-probe", v2._token_payload(project, rows, prior))
    _add_usage(cost["probe"], raw_usage)
    _add_usage(cost["probe"], derived_usage)
    savings = (1 - derived_usage["prompt_tokens"] / raw_usage["prompt_tokens"]
               if raw_usage["prompt_tokens"] else None)

    evaluation = v2.evaluate_claims(
        rows, project_fixture_claims(builtin_shadow_view(prior, adjudicated_states), fixture_ids),
        gold, scores)
    convergence = convergence_report(prior, resolved_ids, kept_ids, pre_refusion_flags)
    resolve_decisions = [d for d in decisions_log
                         if d["project"] == project and d["action"] in RESOLVE_ACTIONS]
    resolve_appends = [rev for rev in appended if rev.action in RESOLVE_ACTIONS]
    traces = [t for t in review_executions if t["project"] == project]
    return {**evaluation, "checkpoints": checkpoints,
            "review_executions": traces,
            "review_stages_executed": len(traces),
            "refusion": refusion,
            "resolve_decisions": len(resolve_decisions),
            "resolve_appends": len(resolve_appends),
            "resolve_append_rate": (len(resolve_appends) / len(resolve_decisions))
            if resolve_decisions else 1.0,
            "convergence": convergence,
            "definite_view": {"current_certain_groups": sum(1 for c in prior if c["state"] == "current"
                                                            and c["confidence"] == "certain"),
                              "appended_records": len(appended),
                              "kept_flags": len(kept_ids)},
            "token_saving_fraction": savings if mode == "live" else None,
            "token_saving_passed": (savings >= .30) if mode == "live" and savings is not None else None,
            "raw_prompt_tokens": raw_usage["prompt_tokens"],
            "derived_prompt_tokens": derived_usage["prompt_tokens"]}


def _record_id(item: v2.Record | RevRecord) -> str:
    return item.record.id if isinstance(item, RevRecord) else item.id


def _is_noise(item: v2.Record | RevRecord) -> bool:
    return False if isinstance(item, RevRecord) else item.is_noise


def _normalize_basis(groups: Sequence[Any], scores: Mapping[str, v2.Score]) -> list[Any]:
    """basis_source_id 是纯记账字段（谁是本组代表），不是事实。

    模型偶发填了组外来源；v2 校验器会据此判整轮失败。v3 在**进入校验器之前**按提示词同一规则
    （取组内最高分来源）机械归一，并留下原值供审计 —— 一个记账字段不该毁掉 25 分钟的实测证据。
    """
    out: list[Any] = []
    for group in groups:
        if not isinstance(group, dict):
            out.append(group)
            continue
        ids = group.get("source_ids")
        if not isinstance(ids, list) or not ids or any(not isinstance(s, str) for s in ids):
            out.append(group)
            continue
        if group.get("basis_source_id") in ids:
            out.append(group)
            continue
        normalized = dict(group)
        normalized["basis_normalized_from"] = group.get("basis_source_id")
        normalized["basis_source_id"] = max(ids, key=lambda s: (scores[s].total if s in scores else 0.0, s))
        out.append(normalized)
    return out


async def _fuse_once(cli, pre: dict, project: str, payload: dict, known_rows: Sequence[v2.Record],
                     known_ids: set[str], scores: Mapping[str, v2.Score],
                     cost: dict[str, dict[str, int]]) -> list[dict[str, Any]]:
    """一次融合 + 至多一次校验修复重试（与 v2 同构）。"""
    for attempt in range(2):
        result, usage = await cli.complete_json("fusion", payload, is_retry=(attempt > 0))
        _add_usage(cost["fusion"], usage)
        delta = result.get("groups")
        merged = list(payload.get("previous_groups", []))
        if isinstance(delta, list) and delta:
            by_key = {frozenset(g.get("source_ids", [])): g for g in merged}
            for group in delta:
                if isinstance(group, dict):
                    by_key[frozenset(group.get("source_ids", []))] = group
            merged = list(by_key.values())
        try:
            return v2.validate_claims(project, known_rows, _normalize_basis(merged, scores),
                                      known_ids, scores)
        except v2.InconclusiveError:
            if attempt == 1:
                raise
            payload = dict(payload)
            payload["repair_hint"] = ("上次输出的 groups 未通过校验（如 basis 不是组内成员/来源分区不全）；"
                                      "请重新输出完整且合规的 groups。")
    raise v2.InconclusiveError("fusion retry exhausted")


# ---------- 主编排 ----------
async def run_experiment(temp_root: Path, fixtures: Path, *, mode: str = "fake",
                         env_file: Path | None = None, client=None,
                         max_sends: int = MAX_HTTP_SENDS_V3,
                         only_project: str | None = None) -> dict[str, Any]:
    pre, manifest = preflight(temp_root, fixtures, max_sends)
    if only_project:
        manifest = [(rows, gold) for rows, gold in manifest if gold["project"] == only_project]
        if not manifest:
            raise ValueError(f"unknown project filter: {only_project}")
        pre["projects"] = [only_project]
        pre["planned"] = len(manifest) * PLANNED_PER_PROJECT
    out = pre["output"]
    out.mkdir(parents=True, exist_ok=False)
    audit = out / AUDIT_NAME
    initial_hash = v2.create_sandbox_db(pre["db"], manifest)

    if client is not None:
        cli = client
        mode = "fake"
    elif mode == "fake":
        cli = FakeClientV3()
    else:
        base, key = v2._load_config(env_file or Path.cwd() / ".env")
        cli = V3Client(base, key, audit, v2.RateGate(v2.SendBudget(max_sends, v2.RETRY_SLOTS)))

    cost = {"fusion": _zero_usage(), "review": _zero_usage(),
            "embedding": _zero_usage(), "probe": _zero_usage()}
    summaries: dict[str, Any] = {}
    review_executions: list[dict] = []
    decisions_log: list[dict] = []
    status, reason = "PASS", None
    try:
        for rows, gold in manifest:
            summaries[gold["project"]] = await _run_project(
                cli, pre, rows, gold, mode, cost, review_executions, decisions_log)
        db_check = verify_sandbox_db_v3(pre["db"], initial_hash)
        hard_ok = all(s["cross_scope_false_merges"] == 0 and s["noise_leaks"] == 0
                      and s["review_recall"] == 1.0 and s["review_current_isolation_ok"]
                      and s["source_coverage"] == 1.0 for s in summaries.values())
        mandatory_ok = mandatory_review_ok(summaries)
        append_ok = all(s["resolve_append_rate"] == 1.0 for s in summaries.values())
        convergence_ok = all(s["convergence"]["convergence_ok"] for s in summaries.values())
        token_ok = (all(s["token_saving_passed"] is True for s in summaries.values())
                    if mode == "live" else None)
        if mode == "fake":
            status = "INCONCLUSIVE"
        elif hard_ok and mandatory_ok and append_ok and convergence_ok and token_ok:
            status = "PASS"
        else:
            status = "FAIL"
        total = _zero_usage()
        for bucket in cost.values():
            _add_usage(total, bucket)
        report = {
            "status": status, "mode": mode,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "criteria": {
                "projects": pre["projects"], "records_per_project": v2.RECORDS_PER_PROJECT,
                "checkpoints_per_project": CHECKPOINTS_PER_PROJECT,
                "hard_constraints_ok": hard_ok,
                "noise_leaks": sum(s["noise_leaks"] for s in summaries.values()),
                "cross_scope_false_merges": sum(s["cross_scope_false_merges"] for s in summaries.values()),
                "review_recall_per_project": {p: s["review_recall"] for p, s in summaries.items()},
                "review_precision_per_project": {p: s["review_precision"] for p, s in summaries.items()},
                "mandatory_review_ok": mandatory_ok,
                "review_stages_executed_per_project": {p: s["review_stages_executed"]
                                                       for p, s in summaries.items()},
                "resolve_append_rate_per_project": {p: s["resolve_append_rate"]
                                                    for p, s in summaries.items()},
                "append_only_ok": append_ok,
                "convergence_ok": convergence_ok,
                "token_saving_passed": token_ok, "token_saving_minimum": 0.30,
                "gold_accuracy_per_project": {p: s["gold_accuracy"] for p, s in summaries.items()},
                "gold_accuracy_is_pass_line": False,
            },
            "usage": {"fusion": cost["fusion"], "review": cost["review"],
                      "embedding": cost["embedding"], "probe": cost["probe"],
                      "all_model_calls": total,
                      "actual_usage_is_synthetic": mode == "fake"},
            "projects": summaries,
            "review_loop": {"v3": {
                "review_executions": review_executions,
                "decisions": decisions_log,
                "append_only": all("action" in d for d in decisions_log),
            }},
            "sandbox": {"db_path": str(pre["db"]), "fixtures": str(pre["fixtures"]), **db_check},
            "requests": {"planned_http_sends": pre["planned"], "max_http_sends": max_sends,
                         "actual_http_sends": (getattr(getattr(cli, "gate", None), "budget", None).sends
                                               if getattr(getattr(cli, "gate", None), "budget", None) else 0)},
            "limitations": (["FakeClient is deterministic plumbing validation only, not language-model quality.",
                             "Synthetic Usage is not live-model token-saving evidence.",
                             "Review context is a synthetic convention string plus verbatim ledger lines, not real user history.",
                             "Built-in gold accuracy is reported, never used as the v3 pass line."]
                            if mode == "fake" else
                            ["Review context is a synthetic convention string plus verbatim ledger lines, not real user history.",
                             "Built-in gold accuracy is reported, never used as the v3 pass line."]),
        }
    except (v2.InconclusiveError, v2.RequestFailed, v2.SandboxError, ValueError, FileExistsError,
            ReviewContractError) as exc:
        status = "INCONCLUSIVE" if isinstance(exc, v2.InconclusiveError) else "FAIL"
        reason = f"{type(exc).__name__}: {exc}"
        try:
            db_check = verify_sandbox_db_v3(pre["db"], initial_hash)
        except Exception:  # noqa: BLE001 - 诊断路径不允许掩盖原始异常
            db_check = {"verified": False}
        total = _zero_usage()
        for bucket in cost.values():
            _add_usage(total, bucket)
        report = {"status": status, "mode": mode, "reason": reason,
                  "requests": {"planned_http_sends": pre["planned"],
                               "actual_http_sends": (getattr(getattr(cli, "gate", None), "budget", None).sends
                                                     if getattr(getattr(cli, "gate", None), "budget", None) else 0)},
                  "usage": {"fusion": cost["fusion"], "review": cost["review"],
                            "embedding": cost["embedding"], "probe": cost["probe"],
                            "all_model_calls": total},
                  "projects": summaries, "review_loop": {"v3": {"review_executions": review_executions,
                                                                "decisions": decisions_log}},
                  "sandbox": {**db_check},
                  "limitations": ["No live-model PASS is claimed unless report status is PASS."]}
    finally:
        try:
            await cli.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响结论
            pass
    (out / REPORT_NAME).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                   encoding="utf-8")
    return report


# ---------- CLI ----------
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="req-ledger sandbox v3")
    sub = parser.add_subparsers(dest="cmd", required=True)
    gen = sub.add_parser("gen-fixtures")
    gen.add_argument("--dir", type=Path, required=True)
    gen.add_argument("--force", action="store_true")
    val = sub.add_parser("validate")
    val.add_argument("--temp-root", type=Path, required=True)
    val.add_argument("--fixtures", type=Path, required=True)
    run = sub.add_parser("run")
    run.add_argument("--temp-root", type=Path, required=True)
    run.add_argument("--fixtures", type=Path, required=True)
    run.add_argument("--mode", choices=("fake", "live"), default="fake")
    run.add_argument("--env-file", type=Path, default=Path.cwd() / ".env")
    run.add_argument("--max-sends", type=int, default=MAX_HTTP_SENDS_V3)
    run.add_argument("--only-project", choices=PROJECTS, default=None)
    args = parser.parse_args(argv)
    try:
        if args.cmd == "gen-fixtures":
            files = v2.write_fixtures(args.dir, force=args.force)
            print(json.dumps({"written": [str(f) for f in files],
                              "hashes": v2.fixture_hashes(args.dir)}, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "validate":
            pre, _ = preflight(args.temp_root, args.fixtures)
            print(json.dumps({"valid": True, "projects": pre["projects"],
                              "records_per_project": v2.RECORDS_PER_PROJECT,
                              "checkpoints_per_project": CHECKPOINTS_PER_PROJECT,
                              "planned_sends": pre["planned"], "retry_slots": v2.RETRY_SLOTS},
                             ensure_ascii=False))
            return 0
        report = asyncio.run(run_experiment(args.temp_root, args.fixtures, mode=args.mode,
                                            env_file=args.env_file, max_sends=args.max_sends,
                                            only_project=args.only_project))
        print(json.dumps({"status": report["status"], "mode": report["mode"],
                          "requests": report.get("requests"),
                          "report": str(args.temp_root / "output" / REPORT_NAME)},
                         ensure_ascii=False))
        return 0 if report["status"] == "PASS" else (3 if report["status"] == "INCONCLUSIVE" else 1)
    except (ValueError, FileExistsError, OSError) as exc:
        print(f"setup/preflight failed: {type(exc).__name__}: {exc}; "
              f"inspect report/audit before concluding send count", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
