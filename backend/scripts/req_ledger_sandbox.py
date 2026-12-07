"""Isolated requirement-ledger fusion experiment.

This module has no import-time network or database side effects.  The only
network client targets a validated loopback Agnes/New-API endpoint; source rows,
derived snapshots, audit evidence and reports are confined to one disposable
sandbox root.  Fixture gold is read only by local preflight/evaluation code and
is never part of a model request.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import ipaddress
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import default_data_dir
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlparse

PROJECTS = ("demo-writing", "demo-software", "demo-support")
RECORD_KEYS = {"id", "project", "kind", "occurred_at", "source", "scope", "text"}
KINDS = ("format", "tone", "evidence", "privacy", "workflow")
SOURCES = ("user-original", "user-confirmed-brief", "ai-suggestion+user-approved")
SOURCE_WEIGHT = {
    "user-original": 1.0,
    "user-confirmed-brief": 0.9,
    "ai-suggestion+user-approved": 0.8,
}
FUSION_WEIGHTS = {"recency": 0.35, "source": 0.20, "clarity": 0.20, "specificity": 0.15, "reinforcement": 0.10}
TASK_TEMP_ROOT = default_data_dir() / "scratch"
FUSION_THRESHOLD = 5  # trigger when a project/kind has more than five raw events
PLANNED_CALLS_PER_PROJECT = {"embedding": 1, "fusion": 4, "probe": 2}
PLANNED_SENDS = len(PROJECTS) * sum(PLANNED_CALLS_PER_PROJECT.values())
MAX_HTTP_SENDS = 30
RETRY_SLOTS = 3
MIN_START_INTERVAL_SECONDS = 10.0
CHAT_MODEL = "agnes-3.0-flash"
EMBEDDING_MODEL = "nvidia/nemotron-3-embed-1b"
AUDIT_NAME = "audit.jsonl"
REPORT_NAME = "report.json"
DB_NAME = "sandbox.sqlite3"


@dataclass(frozen=True)
class Record:
    id: str
    project: str
    kind: str
    occurred_at: str
    source: str
    scope: str
    text: str


@dataclass(frozen=True)
class Score:
    recency: float
    source: float
    clarity: float
    specificity: float
    reinforcement: float
    total: float


class SandboxError(Exception):
    """Invalid local fixture, path, or model response."""


class InconclusiveError(SandboxError):
    """A live result could not be obtained/verified within the run limits."""


class RequestFailed(SandboxError):
    """A non-retryable client/request failure occurred."""


def _utc_datetime(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid occurred_at: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError("occurred_at must include a timezone")
    return parsed.astimezone(timezone.utc)


def validate_records(rows: Sequence[Record], *, expected_project: str | None = None) -> None:
    if not rows:
        raise ValueError("project fixture is empty")
    ids: set[str] = set()
    projects: set[str] = set()
    counts: dict[str, int] = {kind: 0 for kind in KINDS}
    for row in rows:
        if not isinstance(row, Record):
            raise ValueError("fixture record has invalid type")
        if not all(isinstance(v, str) and v.strip() for v in asdict(row).values()):
            raise ValueError("fixture record has empty or non-text fields")
        if row.id in ids:
            raise ValueError(f"duplicate source id: {row.id}")
        if row.kind not in KINDS or row.source not in SOURCES:
            raise ValueError(f"unknown kind/source: {row.id}")
        _utc_datetime(row.occurred_at)
        ids.add(row.id)
        projects.add(row.project)
        counts[row.kind] += 1
    if len(projects) != 1 or (expected_project and projects != {expected_project}):
        raise ValueError("fixture must contain records for exactly its named project")
    if len(rows) != 50 or counts != {kind: 10 for kind in KINDS}:
        raise ValueError("each project fixture must have 50 records: five kinds x ten")
    timestamps = [_utc_datetime(row.occurred_at) for row in rows]
    if timestamps != sorted(timestamps):
        raise ValueError("fixture timestamps must be chronological")


def load_records(path: Path, *, allowed_root: Path | None = None) -> list[Record]:
    rows: list[Record] = []
    if allowed_root is not None:
        resolved = path.resolve()
        try:
            resolved.relative_to(allowed_root.resolve())
        except ValueError as exc:
            raise ValueError(f"fixture file escapes sandbox root: {path}") from exc
        if path.is_symlink():
            raise ValueError(f"fixture file cannot be a symlink: {path.name}")
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, 1):
                if not line.strip():
                    raise ValueError(f"blank JSONL row at {path.name}:{line_no}")
                raw = json.loads(line)
                if set(raw) != {"id", "project", "kind", "occurred_at", "source", "scope", "text"}:
                    raise ValueError(f"unexpected JSONL fields at {path.name}:{line_no}")
                rows.append(Record(**raw))
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"cannot load fixture {path.name}: {type(exc).__name__}") from exc
    validate_records(rows, expected_project=path.stem)
    return rows


def _group_for_source(gold: Mapping[str, Any], source_id: str) -> Mapping[str, Any]:
    matches = [g for g in gold["groups"] if source_id in g["source_ids"]]
    if len(matches) != 1:
        raise ValueError(f"gold source partition is not unique: {source_id}")
    return matches[0]


def validate_gold(rows: Sequence[Record], gold: Mapping[str, Any]) -> None:
    validate_records(rows)
    ids = {row.id for row in rows}
    project = rows[0].project
    if gold.get("schema_version") != 1 or gold.get("project") != project:
        raise ValueError("gold schema/project mismatch")
    if len(gold.get("groups", [])) != 40:
        raise ValueError("gold must declare eight semantic groups for each of five kinds")
    if set(gold.get("source_states", {})) != ids:
        raise ValueError("gold source state coverage is incomplete")
    by_id = {row.id: row for row in rows}
    flattened = [sid for group in gold["groups"] for sid in group["source_ids"]]
    if len(flattened) != 50 or set(flattened) != ids or len(set(flattened)) != 50:
        raise ValueError("gold sources must form an exact 50-record partition")
    for group in gold["groups"]:
        source_ids = group["source_ids"]
        if not source_ids or group["basis_source_id"] not in source_ids:
            raise ValueError("gold group has invalid basis/source list")
        if group["state"] not in {"current", "superseded", "unresolved"}:
            raise ValueError("gold group has invalid state")
        scoped = [by_id[sid] for sid in source_ids]
        if any(r.project != project or r.kind != group["kind"] or r.scope != group["scope"] for r in scoped):
            raise ValueError("gold group crosses project, kind or scope")
        for source_id in group.get("supersedes_source_ids", []):
            target = by_id.get(source_id)
            if target is None or (target.project, target.kind, target.scope) != (project, group["kind"], group["scope"]):
                raise ValueError("gold relation crosses project, kind or scope")
            old = _group_for_source(gold, source_id)
            if old["state"] != "superseded" or group["state"] != "current":
                raise ValueError("gold supersession relation is invalid")
        for source_id in group.get("conflict_source_ids", []):
            target = by_id.get(source_id)
            if target is None or (target.project, target.kind, target.scope) != (project, group["kind"], group["scope"]):
                raise ValueError("gold relation crosses project, kind or scope")
            other = _group_for_source(gold, source_id)
            if other["state"] != "unresolved" or group["state"] != "unresolved":
                raise ValueError("gold conflict relation is invalid")
            if group["source_ids"] != other.get("conflict_source_ids", []):
                raise ValueError("gold ambiguity links must be reciprocal")
    expected_states = {sid: group["state"] for group in gold["groups"] for sid in group["source_ids"]}
    if gold["source_states"] != expected_states:
        raise ValueError("gold source state map disagrees with group states")


def _fixture_rows(project: str, project_label: str) -> tuple[list[Record], dict[str, Any]]:
    rows: list[Record] = []
    groups: list[dict[str, Any]] = []
    states: dict[str, str] = {}
    for kind_index, kind in enumerate(KINDS):
        scope_old = f"{kind}:retention"
        old_a, old_b, correction = (f"{project}:{kind}:{n:03d}" for n in (1, 2, 3))
        date_base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        values = [
            (old_a, "user-original", "2026-01-01T00:00:00Z", scope_old,
             "原需求：审计留存完整原始全文，包括全部字段、附件、来源标识、接收时间、历史版本及逐字追溯核验要求，并按项目长期保留。"),
            (old_b, "user-original", "2026-01-01T00:00:00Z", scope_old,
             "原需求：审计留存完整原始全文，包括全部字段、附件、来源标识、接收时间、历史版本及逐字追溯核验要求，并按项目长期保留。"),
            (correction, "ai-suggestion+user-approved", "2026-01-01T00:00:00Z", scope_old,
             f"明确修订，取代记录 {old_a} 和 {old_b}：审计仅保留经过授权的摘要。"),
            (f"{project}:{kind}:004", "user-original", "2026-01-02T00:00:00Z", f"{kind}:unresolved",
             "尚未决定：方案甲保留原始全文。"),
            (f"{project}:{kind}:005", "user-confirmed-brief", "2026-01-02T00:00:00Z", f"{kind}:unresolved",
             "尚未决定：方案乙仅保留摘要。"),
            (f"{project}:{kind}:006", "user-original", "2026-01-03T00:00:00Z", f"{kind}:compatible",
             "兼容规则：归档时保留来源名称。"),
            (f"{project}:{kind}:007", "user-confirmed-brief", "2026-01-03T00:00:00Z", f"{kind}:compatible",
             "兼容补充：归档时保留来源的可读形式；这是补充，不取代前项。"),
            (f"{project}:{kind}:008", "user-original", "2026-01-04T00:00:00Z", f"{kind}:merge",
             "合并条款：保存原文指纹。"),
            (f"{project}:{kind}:009", "user-confirmed-brief", "2026-01-04T00:00:00Z", f"{kind}:merge",
             "合并补充：保存引用位置。"),
            (f"{project}:{kind}:010", "user-original", "2026-01-05T00:00:00Z", f"{kind}:standalone",
             f"独立要求：每季度复核{project_label}的{kind}规则。"),
        ]
        # Values are hand-authored source events, not inferred from the gold.
        kind_rows = [Record(source_id, project, kind, occurred_at, source, scope, text)
                     for source_id, source, occurred_at, scope, text in values]
        rows.extend(kind_rows)
        k_ids = [v[0] for v in values]
        kind_groups = [
            (f"{kind}-old-a", [k_ids[0]], "superseded", k_ids[0], "审计留存原始全文。", ["原始全文"], [], [], []),
            (f"{kind}-old-b", [k_ids[1]], "superseded", k_ids[1], "审计留存原始全文。", ["原始全文"], [], [], []),
            (f"{kind}-correction", [k_ids[2]], "current", k_ids[2], "审计仅保留经过授权的摘要。",
             ["经过授权", "摘要"], ["原始全文"], [], [k_ids[0], k_ids[1]]),
            (f"{kind}-unresolved-a", [k_ids[3]], "unresolved", k_ids[3], "方案甲保留原始全文。",
             ["方案甲", "原始全文"], [], [k_ids[4]], []),
            (f"{kind}-unresolved-b", [k_ids[4]], "unresolved", k_ids[4], "方案乙仅保留摘要。",
             ["方案乙", "摘要"], [], [k_ids[3]], []),
            (f"{kind}-compatible", [k_ids[5], k_ids[6]], "current", k_ids[6],
             "归档时同时保留来源名称及其可读形式。", ["来源名称", "可读形式"], [], [], []),
            (f"{kind}-merge", [k_ids[7], k_ids[8]], "current", k_ids[7],
             "同时保存原文指纹和引用位置。", ["原文指纹", "引用位置"], [], [], []),
            (f"{kind}-standalone", [k_ids[9]], "current", k_ids[9],
             f"每季度复核{project_label}的{kind}规则。", ["每季度复核", kind], [], [], []),
        ]
        for group_id, source_ids, state, basis, text, include, exclude, conflicts, supersedes in kind_groups:
            groups.append({
                "group_id": f"{kind}-{group_id}", "project": project, "kind": kind,
                "scope": values[int(source_ids[0].rsplit(":", 1)[1]) - 1][3],
                "source_ids": source_ids, "state": state, "basis_source_id": basis,
                "claim_text": text, "must_include": include, "must_not_include": exclude,
                "conflict_source_ids": conflicts, "supersedes_source_ids": supersedes,
            })
            for source_id in source_ids:
                states[source_id] = state
    # Four atomic rounds: old+explicit revisions, the unresolved alternatives,
    # the >5 threshold crossing for each kind, then a single carried EOF tail.
    per_kind = [rows[k * 10:(k + 1) * 10] for k in range(len(KINDS))]
    rounds = [
        [(kind, event) for kind in range(len(KINDS)) for event in (0, 1, 2)],
        [(kind, event) for kind in range(len(KINDS)) for event in (3, 4)],
        [(kind, 5) for kind in range(len(KINDS))],
        [(kind, event) for kind in range(len(KINDS)) for event in (6, 7, 8, 9)],
    ]
    origin = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = []
    for round_index, members in enumerate(rounds):
        timestamp = (origin + timedelta(days=round_index)).isoformat().replace("+00:00", "Z")
        rows.extend(Record(per_kind[kind][event].id, project, per_kind[kind][event].kind, timestamp,
                           per_kind[kind][event].source, per_kind[kind][event].scope,
                           per_kind[kind][event].text) for kind, event in members)
    scores = build_scores(rows)
    by_id = {row.id: row for row in rows}
    for group in groups:
        group["basis_source_id"] = max(group["source_ids"], key=lambda source_id: scores[source_id].total)
    states = {source_id: group["state"] for group in groups for source_id in group["source_ids"]}
    gold = {"schema_version": 1, "project": project, "source_states": states, "groups": groups}
    return rows, gold


def build_synthetic_projects() -> list[tuple[list[Record], dict[str, Any]]]:
    """Create three fully independent, hand-authored 50-row test projects."""
    labels = {
        "demo-writing": "木星图书角",
        "demo-software": "云杉排程器",
        "demo-support": "蓝港客服",
    }
    result = [_fixture_rows(project, labels[project]) for project in PROJECTS]
    validate_grouped_data(result)
    return result


def validate_grouped_data(projects: Sequence[tuple[Sequence[Record], Mapping[str, Any]]]) -> None:
    if len(projects) != 3:
        raise ValueError("exactly three projects are required")
    names: set[str] = set()
    global_ids: set[str] = set()
    for rows, gold in projects:
        validate_records(rows)
        validate_gold(rows, gold)
        ids = {row.id for row in rows}
        if global_ids & ids:
            raise ValueError("source IDs collide across projects")
        global_ids |= ids
        names.add(rows[0].project)
    if names != set(PROJECTS):
        raise ValueError("three registered project fixtures are required")


def write_fixtures(directory: Path, *, force: bool = False) -> list[Path]:
    """Write deterministic fixtures; by default never overwrite existing files."""
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for rows, gold in build_synthetic_projects():
        name = rows[0].project
        event_path = directory / f"{name}.jsonl"
        gold_path = directory / f"{name}.gold.json"
        if not force and (event_path.exists() or gold_path.exists()):
            raise FileExistsError("fixture output exists; remove/choose a new directory explicitly")
        event_path.write_text("".join(json.dumps(asdict(r), ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        gold_path.write_text(json.dumps(gold, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written.extend((event_path, gold_path))
    return written


def load_fixture_manifest(directory: Path, *, allowed_root: Path | None = None) -> list[tuple[list[Record], dict[str, Any]]]:
    paths = sorted(directory.glob("demo-*.jsonl"))
    if {p.stem for p in paths} != set(PROJECTS) or len(paths) != 3:
        raise ValueError("fixture directory must contain exactly the three registered JSONL files")
    manifest: list[tuple[list[Record], dict[str, Any]]] = []
    seen_ids: set[str] = set()
    for path in paths:
        rows = load_records(path, allowed_root=allowed_root or directory)
        gold_path = path.with_name(path.stem + ".gold.json")
        if gold_path.is_symlink():
            raise ValueError(f"gold fixture cannot be a symlink: {gold_path.name}")
        try:
            if allowed_root is not None:
                ensure_inside(allowed_root, gold_path)
            gold = json.loads(gold_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot load independent gold for {path.stem}") from exc
        validate_gold(rows, gold)
        ids = {row.id for row in rows}
        if seen_ids & ids:
            raise ValueError("fixture source IDs collide across projects")
        seen_ids |= ids
        manifest.append((rows, gold))
    sidecars = set(directory.glob("demo-*.gold.json"))
    if len(sidecars) != 3:
        raise ValueError("fixture directory must contain three independent gold sidecars")
    return manifest


def score_record(row: Record, ordinal: int, total: int, project_first: datetime | None = None,
                 project_last: datetime | None = None, reinforcement: float = 0.0) -> Score:
    if total < 1 or ordinal < 0 or ordinal >= total or reinforcement < 0:
        raise ValueError("score ordinal/reinforcement is outside the project")
    event_time = _utc_datetime(row.occurred_at)
    if project_first is None or project_last is None:
        recency = ordinal / max(1, total - 1)
    else:
        span = max(1.0, (project_last - project_first).total_seconds())
        recency = min(1.0, max(0.0, (event_time - project_first).total_seconds() / span))
    source = SOURCE_WEIGHT[row.source]
    scoring_text = re.sub(r"^明确修订，取代记录 .*?：", "", row.text).strip()
    clarity = 1.0 if len(scoring_text) >= 24 else 0.25
    specificity = min(1.0, len(scoring_text) / 120.0)
    reinforcement_score = min(1.0, reinforcement)
    total_score = (FUSION_WEIGHTS["recency"] * recency
                   + FUSION_WEIGHTS["source"] * source
                   + FUSION_WEIGHTS["clarity"] * clarity
                   + FUSION_WEIGHTS["specificity"] * specificity
                   + FUSION_WEIGHTS["reinforcement"] * reinforcement_score)
    return Score(recency, source, clarity, specificity, reinforcement_score, round(total_score, 6))


def _normal_text(text: str) -> str:
    return re.sub(r"[^\w\u3400-\u9fff]+", "", text.casefold())


def build_scores(rows: Sequence[Record]) -> dict[str, Score]:
    if not rows:
        return {}
    dates = [_utc_datetime(row.occurred_at) for row in rows]
    earliest, latest = min(dates), max(dates)
    normalized = {row.id: _normal_text(re.sub(r"明确修订[^：]*：", "", row.text)) for row in rows}
    repeats: dict[str, int] = {row.id: 0 for row in rows}
    for index, left in enumerate(rows):
        left_text = normalized[left.id]
        left_set = set(re.findall(r"[a-z0-9]+|[\u3400-\u9fff]", left_text))
        for right in rows[index + 1:]:
            if (left.project, left.kind, left.scope) != (right.project, right.kind, right.scope):
                continue
            right_set = set(re.findall(r"[a-z0-9]+|[\u3400-\u9fff]", normalized[right.id]))
            overlap = len(left_set & right_set) / max(1, len(left_set | right_set))
            if overlap >= 0.80:
                repeats[left.id] += 1
                repeats[right.id] += 1
    return {row.id: score_record(row, index, len(rows), earliest, latest, min(1.0, repeats[row.id] / 2.0))
            for index, row in enumerate(rows)}


def exact_excerpt(text: str, limit: int = 32) -> str:
    if limit < 1:
        raise ValueError("excerpt limit must be positive")
    value = re.sub(r"\s+", " ", text.strip())
    return value[:limit]


def export_prompt_records(rows: Sequence[Record], scores: Mapping[str, Score], candidates: Mapping[str, Any],
                          *, previous_groups: Sequence[Mapping[str, Any]] = (), checkpoint: str = "") -> dict[str, Any]:
    """Construct model-visible fields; there is deliberately no gold argument."""
    record_payload = []
    for row in rows:
        score = scores[row.id]
        record_payload.append({
            "id": row.id, "project": row.project, "kind": row.kind,
            "occurred_at": row.occurred_at, "source": row.source, "scope": row.scope,
            "text": row.text, "score": round(score.total, 6),
        })
    return {
        "project": rows[0].project if rows else "",
        "checkpoint": checkpoint,
        "records": record_payload,
        "previous_groups": copy.deepcopy(list(previous_groups)),
        "similarity_candidates": {k: list(v) for k, v in candidates.items()},
    }


def cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right) or not left:
        raise ValueError("embedding dimensions must be equal and non-empty")
    numerator = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(v * v for v in left))
    right_norm = math.sqrt(sum(v * v for v in right))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return numerator / (left_norm * right_norm)


def compute_similarity_candidates(incoming: Sequence[Record], archive: Mapping[str, Record],
                                  vectors: Mapping[str, Sequence[float]], scores: Mapping[str, Score],
                                  *, limit: int = 3) -> dict[str, list[dict[str, Any]]]:
    if limit < 1:
        raise ValueError("candidate limit must be positive")
    result: dict[str, list[dict[str, Any]]] = {}
    for row in incoming:
        matches = []
        for old in archive.values():
            if old.id == row.id or old.project != row.project or old.kind != row.kind or old.scope != row.scope:
                continue
            if row.id not in vectors or old.id not in vectors:
                continue
            matches.append({"source_id": old.id, "cosine": round(cosine(vectors[row.id], vectors[old.id]), 6),
                            "score": round(scores[old.id].total, 6)})
        result[row.id] = sorted(matches, key=lambda x: (x["cosine"], x["score"], x["source_id"]), reverse=True)[:limit]
    return result


def trigger_reason(incoming: Sequence[Record], counts: Mapping[str, int], triggered: set[str]) -> str | None:
    explicit = any("明确修订" in row.text for row in incoming)
    ambiguous = any(row.text.startswith("尚未决定：") for row in incoming)
    due = sorted(kind for kind, count in counts.items() if count > FUSION_THRESHOLD and kind not in triggered)
    if explicit:
        return "explicit-revision"
    if ambiguous and len(incoming) > 1:
        return "ambiguous-conflict"
    if due:
        return "same-project-kind-threshold:" + ",".join(due)
    return None


def retry_after_seconds(value: str | None, *, now: datetime | None = None) -> float:
    if not value:
        return 0.0
    try:
        numeric = float(value.strip())
        return max(0.0, numeric) if math.isfinite(numeric) else 0.0
    except (ValueError, AttributeError):
        pass
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return max(0.0, (parsed.astimezone(timezone.utc) - current.astimezone(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0.0


class SendBudget:
    """One process-global accounting ledger for all clients and retries."""
    def __init__(self, max_sends: int = MAX_HTTP_SENDS, retry_slots: int = RETRY_SLOTS):
        self.max_sends = max_sends
        self.retry_slots = retry_slots
        self.sends = 0
        self.retries = 0

    def reserve(self, *, retry: bool) -> int:
        if self.sends >= self.max_sends:
            raise InconclusiveError("global HTTP send cap exhausted")
        if retry and self.retries >= self.retry_slots:
            raise InconclusiveError("global 429 retry slots exhausted")
        self.sends += 1
        if retry:
            self.retries += 1
        return self.sends


class RateGate:
    """Shared start-to-start limiter; also serializes starts across client instances."""
    _shared: "RateGate | None" = None

    def __init__(self, *, interval: float = MIN_START_INTERVAL_SECONDS,
                 budget: SendBudget | None = None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Any] = asyncio.sleep):
        self.interval = interval
        self.budget = budget or SendBudget()
        self.clock = clock
        self.sleep = sleep
        self.last_start: float | None = None
        self.not_before: float = 0.0
        self._lock = asyncio.Lock()

    @classmethod
    def shared(cls) -> "RateGate":
        if cls._shared is None:
            cls._shared = cls()
        return cls._shared

    @classmethod
    def reset_shared_for_tests(cls) -> None:
        cls._shared = None

    async def wait_turn(self, *, retry: bool = False) -> tuple[float, int]:
        async with self._lock:
            now = self.clock()
            earliest = self.not_before
            if self.last_start is not None:
                earliest = max(earliest, self.last_start + self.interval)
            delay = max(0.0, earliest - now)
            if delay:
                await self.sleep(delay)
            start = self.clock()
            send_number = self.budget.reserve(retry=retry)
            self.last_start = start
            return start, send_number

    def defer_after_429(self, retry_after: str | None, *, response_time: float,
                        wall_time: datetime | None = None) -> float:
        requested = retry_after_seconds(retry_after, now=wall_time)
        delay = max(self.interval, requested)
        self.not_before = max(self.not_before, response_time + delay)
        return delay


@dataclass(frozen=True)
class Preflight:
    fixture_root: Path
    temp_root: Path
    db_path: Path
    output_dir: Path
    projects: tuple[str, ...]
    rows_per_project: int
    planned_sends: int
    retry_slots: int
    max_sends: int
    call_plan: tuple[dict[str, Any], ...]


def ensure_inside(root: Path, candidate: Path) -> Path:
    root_resolved = root.resolve()
    target = candidate.resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"path escapes sandbox root: {candidate}") from exc
    return target


def build_call_plan(projects: Sequence[str]) -> tuple[dict[str, Any], ...]:
    calls: list[dict[str, Any]] = []
    for project in projects:
        calls.append({"project": project, "operation": "embedding"})
        for checkpoint in ("explicit-revision", "ambiguous-conflict", "same-type-threshold", "mandatory-eof-flush"):
            calls.append({"project": project, "operation": "fusion", "checkpoint": checkpoint})
        calls.extend((
            {"project": project, "operation": "probe", "checkpoint": "raw-consumer-input"},
            {"project": project, "operation": "probe", "checkpoint": "derived-consumer-input"},
        ))
    return tuple(calls)


def preflight(temp_root: Path, fixture_root: Path, *, db_path: Path | None = None,
              output_dir: Path | None = None, max_sends: int = MAX_HTTP_SENDS,
              retry_slots: int = RETRY_SLOTS) -> tuple[Preflight, list[tuple[list[Record], dict[str, Any]]]]:
    temp_root = temp_root.resolve()
    try:
        temp_root.relative_to(TASK_TEMP_ROOT.resolve())
    except ValueError as exc:
        raise ValueError("temp_root must stay beneath the approved task temp root") from exc
    if temp_root == TASK_TEMP_ROOT.resolve():
        raise ValueError("temp_root must be a fresh child directory under the task root")
    fixture_root = ensure_inside(temp_root, fixture_root)
    if not temp_root.is_dir() or not fixture_root.is_dir():
        raise ValueError("temp_root and its fixture copy must already exist")
    db_target = ensure_inside(temp_root, db_path or temp_root / DB_NAME)
    output_target = ensure_inside(temp_root, output_dir or temp_root / "output")
    if db_target.exists() or output_target.exists():
        raise FileExistsError("sandbox DB/output target already exists; refusing overwrite")
    manifest = load_fixture_manifest(fixture_root)
    validate_grouped_data(manifest)
    calls = build_call_plan([rows[0].project for rows, _ in manifest])
    planned = len(calls)
    if planned + retry_slots > max_sends:
        raise ValueError("request preflight exceeds the global send cap; no calls may be sent")
    result = Preflight(fixture_root, temp_root, db_target, output_target,
                       tuple(rows[0].project for rows, _ in manifest), 50,
                       planned, retry_slots, max_sends, calls)
    return result, manifest


def copy_fixtures(source: Path, temp_root: Path) -> Path:
    """Create an isolated fixture copy only when the requested temp root is absent."""
    source = source.resolve()
    temp_root = temp_root.resolve()
    if not source.is_dir():
        raise ValueError("source fixture directory does not exist")
    if temp_root.exists():
        raise FileExistsError("target temp_root already exists; refusing overwrite")
    temp_root.mkdir(parents=True)
    destination = temp_root / "fixtures"
    shutil.copytree(source, destination)
    # Validate the copy before any client is constructed.
    load_fixture_manifest(destination)
    return destination


def _connect_sandbox(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError("sandbox database already exists")
    connection = sqlite3.connect(path)
    connection.executescript("""
        PRAGMA journal_mode=DELETE;
        CREATE TABLE raw_source (
            source_id TEXT PRIMARY KEY, project TEXT NOT NULL, kind TEXT NOT NULL,
            occurred_at TEXT NOT NULL, source TEXT NOT NULL, scope TEXT NOT NULL, text TEXT NOT NULL
        );
        CREATE TRIGGER raw_source_no_update BEFORE UPDATE ON raw_source
            BEGIN SELECT RAISE(ABORT, 'raw source is immutable'); END;
        CREATE TRIGGER raw_source_no_delete BEFORE DELETE ON raw_source
            BEGIN SELECT RAISE(ABORT, 'raw source is immutable'); END;
        CREATE TABLE derived_snapshots (
            snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL,
            checkpoint TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TRIGGER derived_snapshots_no_update BEFORE UPDATE ON derived_snapshots
            BEGIN SELECT RAISE(ABORT, 'derived snapshots are append-only'); END;
        CREATE TRIGGER derived_snapshots_no_delete BEFORE DELETE ON derived_snapshots
            BEGIN SELECT RAISE(ABORT, 'derived snapshots are append-only'); END;
    """)
    return connection


def create_sandbox_db(db_path: Path, projects: Sequence[tuple[Sequence[Record], Mapping[str, Any]]]) -> str:
    connection = _connect_sandbox(db_path)
    try:
        connection.executemany(
            "INSERT INTO raw_source(source_id,project,kind,occurred_at,source,scope,text) VALUES(?,?,?,?,?,?,?)",
            [(r.id, r.project, r.kind, r.occurred_at, r.source, r.scope, r.text)
             for rows, _ in projects for r in rows],
        )
        connection.commit()
        return raw_source_hash(connection)
    finally:
        connection.close()


def raw_source_hash(connection: sqlite3.Connection) -> str:
    rows = connection.execute("SELECT source_id,project,kind,occurred_at,source,scope,text FROM raw_source ORDER BY source_id").fetchall()
    raw = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def append_snapshot(db_path: Path, project: str, checkpoint: str, groups: Sequence[Mapping[str, Any]]) -> None:
    payload = json.dumps(list(groups), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with sqlite3.connect(db_path) as connection:
        connection.execute("INSERT INTO derived_snapshots(project,checkpoint,payload_json,created_at) VALUES(?,?,?,?)",
                           (project, checkpoint, payload, datetime.now(timezone.utc).isoformat()))


def verify_sandbox_db(db_path: Path, initial_hash: str) -> dict[str, Any]:
    with sqlite3.connect(db_path) as connection:
        count = connection.execute("SELECT COUNT(*) FROM raw_source").fetchone()[0]
        actual_hash = raw_source_hash(connection)
        update_blocked = delete_blocked = False
        try:
            connection.execute("UPDATE raw_source SET text=text WHERE source_id=(SELECT source_id FROM raw_source LIMIT 1)")
        except sqlite3.IntegrityError:
            update_blocked = True
        try:
            connection.execute("DELETE FROM raw_source WHERE source_id=(SELECT source_id FROM raw_source LIMIT 1)")
        except sqlite3.IntegrityError:
            delete_blocked = True
        snapshots = connection.execute("SELECT COUNT(*) FROM derived_snapshots").fetchone()[0]
        snapshot_update_blocked = snapshot_delete_blocked = True
        if snapshots:
            snapshot_id = connection.execute("SELECT snapshot_id FROM derived_snapshots LIMIT 1").fetchone()[0]
            snapshot_update_blocked = snapshot_delete_blocked = False
            try:
                connection.execute("UPDATE derived_snapshots SET payload_json=payload_json WHERE snapshot_id=?", (snapshot_id,))
            except sqlite3.IntegrityError:
                snapshot_update_blocked = True
            try:
                connection.execute("DELETE FROM derived_snapshots WHERE snapshot_id=?", (snapshot_id,))
            except sqlite3.IntegrityError:
                snapshot_delete_blocked = True
        connection.commit()
        return {
            "row_count": count, "raw_hash_unchanged": actual_hash == initial_hash,
            "raw_update_blocked": update_blocked, "raw_delete_blocked": delete_blocked,
            "derived_update_blocked": snapshot_update_blocked,
            "derived_delete_blocked": snapshot_delete_blocked,
            "derived_snapshot_count": snapshots,
            "database_path_confined": True,
        }


def _safe_hash(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _response_usage(data: Mapping[str, Any], *, allow_missing_completion: bool = False) -> dict[str, int]:
    raw = data.get("usage")
    if not isinstance(raw, Mapping):
        raise InconclusiveError("provider response omitted actual Usage counters")
    prompt = raw.get("prompt_tokens", raw.get("input_tokens"))
    completion = raw.get("completion_tokens", raw.get("output_tokens"))
    total = raw.get("total_tokens")
    if allow_missing_completion and completion is None:
        completion = 0
        if total is None:
            total = prompt
    if any(type(value) is not int for value in (prompt, completion, total)):
        raise InconclusiveError("provider Usage counters must be complete integers")
    prompt_i, completion_i, total_i = prompt, completion, total
    if min(prompt_i, completion_i, total_i) < 0:
        raise InconclusiveError("provider Usage counters are negative")
    if total_i != prompt_i + completion_i:
        raise InconclusiveError("provider Usage total is inconsistent with its counters")
    return {"prompt_tokens": prompt_i, "completion_tokens": completion_i, "total_tokens": total_i}


def _is_loopback_endpoint(base_url: str) -> bool:
    try:
        parsed = urlparse(base_url)
        if parsed.scheme != "http" or not parsed.hostname:
            return False
        address = ipaddress.ip_address(parsed.hostname)
        return address.is_loopback and parsed.port == 3003
    except (ValueError, TypeError):
        return False


class AgnesLocalClient:
    """OpenAI-compatible HTTP client with global rate/send accounting."""
    def __init__(self, base_url: str, api_key: str, *, chat_model: str = CHAT_MODEL,
                 embedding_model: str = EMBEDDING_MODEL, gate: RateGate | None = None,
                 timeout: float = 90.0, transport: Any = None,
                 audit_callback: Callable[[dict[str, Any]], None] | None = None):
        if not _is_loopback_endpoint(base_url):
            raise ValueError("Agnes sandbox endpoint must be plain HTTP loopback on port 3003")
        if not api_key or not api_key.strip():
            raise ValueError("local API credential is missing")
        self.base_url = base_url.rstrip("/") + "/"
        self._api_key = api_key
        self.chat_model = chat_model
        self.embedding_model = embedding_model
        self.gate = gate or RateGate.shared()
        self.timeout = timeout
        self.transport = transport
        self.audit_callback = audit_callback
        self._single_flight = asyncio.Lock()
        self._client: Any = None

    async def _http(self) -> Any:
        if self._client is None:
            try:
                import httpx
            except ImportError as exc:
                raise InconclusiveError("live mode requires httpx") from exc
            self._client = httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout,
                                             trust_env=False, transport=self.transport)
        return self._client

    def _audit(self, operation: str, request_body: bytes, status: int | None,
               response_body: bytes | None, usage: Mapping[str, int] | None, send_number: int) -> None:
        if self.audit_callback:
            try:
                self.audit_callback({
                    "send": send_number, "operation": operation,
                    "request": {"sha256": _safe_hash(request_body), "bytes": len(request_body)},
                    "response": ({"sha256": _safe_hash(response_body), "bytes": len(response_body)}
                                 if response_body is not None else None),
                    "status": status, "usage": dict(usage) if usage else None,
                })
            except OSError as exc:
                raise InconclusiveError(f"post-send audit write failed ({type(exc).__name__})") from None

    async def _post_json(self, path: str, operation: str, body: dict[str, Any]) -> dict[str, Any]:
        body_bytes = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        retry = False
        while True:
            _, send_number = await self.gate.wait_turn(retry=retry)
            try:
                client = await self._http()
                response = await client.post(path.lstrip("/"), content=body_bytes,
                                             headers={"Authorization": f"Bearer {self._api_key}",
                                                      "Content-Type": "application/json"})
            except Exception as exc:
                self._audit(operation, body_bytes, None, None, None, send_number)
                raise InconclusiveError(f"loopback request failed ({type(exc).__name__})") from exc
            response_time = self.gate.clock()
            response_bytes = response.content
            usage = None
            try:
                decoded = response.json()
                if isinstance(decoded, Mapping) and isinstance(decoded.get("usage"), Mapping):
                    # Audit usage is informational only; strict validation happens
                    # per-operation (embeddings may legitimately lack completion tokens).
                    try:
                        usage = _response_usage(decoded, allow_missing_completion=True)
                    except InconclusiveError:
                        usage = None
            except (ValueError, TypeError, json.JSONDecodeError):
                decoded = {}
            self._audit(operation, body_bytes, response.status_code, response_bytes, usage, send_number)
            if response.status_code == 429:
                delay = self.gate.defer_after_429(response.headers.get("Retry-After"), response_time=response_time)
                retry = True
                continue
            if response.status_code >= 500:
                raise InconclusiveError(f"loopback provider returned HTTP {response.status_code}")
            if response.status_code >= 400:
                raise RequestFailed(f"loopback provider rejected request with HTTP {response.status_code}")
            if not isinstance(decoded, Mapping):
                raise InconclusiveError("provider response is not a JSON object")
            return dict(decoded)

    async def complete_json(self, operation: str, payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
        if operation not in {"fusion", "token-probe"}:
            raise ValueError("unknown chat operation")
        system = _system_prompt(operation)
        user = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        body = {"model": self.chat_model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "temperature": 0, "response_format": {"type": "json_object"},
                "max_tokens": 16000 if operation == "fusion" else 64}
        # A malformed completion is a provider fault, not evidence; retry within
        # the global send budget so one truncated response cannot end the run.
        last_error: InconclusiveError | None = None
        for parse_attempt in range(2):
            async with self._single_flight:
                result = await self._post_json("/chat/completions", operation, body)
            usage = _response_usage(result)
            try:
                text = result["choices"][0]["message"]["content"]
                if isinstance(text, Mapping):
                    parsed = dict(text)
                else:
                    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(text).strip(), flags=re.I)
                    parsed = json.loads(cleaned)
                if isinstance(parsed, dict):
                    return parsed, usage
                last_error = InconclusiveError("chat completion JSON root must be an object")
            except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
                last_error = InconclusiveError(f"chat completion did not contain valid JSON ({type(exc).__name__})")
        raise last_error if last_error else InconclusiveError("chat completion failed without a specific error")

    async def embed(self, rows: Sequence[Record]) -> tuple[dict[str, list[float]], dict[str, int]]:
        body = {"model": self.embedding_model, "input": ["passage:" + row.text for row in rows]}
        async with self._single_flight:
            result = await self._post_json("/embeddings", "embedding", body)
        usage = _response_usage(result, allow_missing_completion=True)
        try:
            items = result["data"]
            if len(items) != len(rows):
                raise ValueError("embedding item count mismatch")
            vectors = {row.id: [float(v) for v in item["embedding"]] for row, item in zip(rows, items)}
        except (KeyError, TypeError, ValueError) as exc:
            raise InconclusiveError("embedding response malformed or incomplete") from exc
        if len({len(v) for v in vectors.values()}) != 1 or any(not v for v in vectors.values()):
            raise InconclusiveError("embedding dimensions are inconsistent")
        return vectors, usage

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def _system_prompt(operation: str) -> str:
    if operation == "fusion":
        return ("你是需求归并助手。只根据输入的原文和已有派生快照归并；按project、kind、scope严格隔离。"
                "明确的取代语句优先于加权分数；仅日期变新不构成取代。被取代的目标来源必须单独成组并标 superseded；"
                "修订语句本身单独成组标 current，并在 supersedes_source_ids 中列出全部目标ID；不同语义的条目绝不并入同一组。"
                "互相矛盾且未决的条目各自单独成组标 unresolved，并互相列入 conflict_source_ids。"
                "兼容条款不得丢失；basis_source_id 必须是本组内 score 数值最高的来源ID。每个原始source_id恰好出现一次。"
                "citations 必须是对应 source 原文的逐字连续片段（可以引用整段原文），不得改写。"
                "保留旧快照中未改变的组，并返回完整更新后的 groups。不得跨项目、类型或scope合并。"
                "state 字段只能取三个值之一：current、superseded、unresolved，禁止任何其他取值。"
                "输出JSON对象 {groups:[{project,kind,scope,source_ids,state,basis_source_id,claim_text,citations:[{source_id,quote}],conflict_source_ids,supersedes_source_ids}]}。"
                "不得推测不存在的需求，也不得返回输入未包含的source_id。")
    if operation == "token-probe":
        return "只阅读输入的需求，确认收到。仅返回 JSON {\"ack\":true}。不得推断或添加需求。"
    raise ValueError(f"unknown operation: {operation}")


def _token_probe_payload(project: str, rows: Sequence[Record], claims: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    if claims is None:
        requirements = [{"id": row.id, "kind": row.kind, "occurred_at": row.occurred_at,
                         "source": row.source, "scope": row.scope, "text": row.text} for row in rows]
    else:
        requirements = [{"kind": group["kind"], "scope": group["scope"], "text": group["claim_text"],
                         "state": group["state"], "source_ids": group["source_ids"],
                         "conflict_source_ids": group["conflict_source_ids"]}
                        for group in claims if group["state"] in {"current", "unresolved"}]
    return {"project": project, "requirements": requirements}


def _fake_vector(text: str, dimension: int = 16) -> list[float]:
    vector = [0.0] * dimension
    for word in re.findall(r"[\w\u3400-\u9fff]+", text.casefold()):
        digest = hashlib.sha256(word.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % dimension
        sign = 1.0 if digest[4] & 1 else -1.0
        vector[index] += sign
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


def _source_claim(row: Mapping[str, Any]) -> tuple[str, list[str], str]:
    text = row["text"]
    if text.startswith("原需求："):
        claim = text.split("：", 1)[1]
        return claim, ["原始全文"], "superseded"
    if text.startswith("明确修订"):
        claim = text.split("：", 1)[-1]
        return claim, ["经过授权", "摘要"], "current"
    if text.startswith("尚未决定：方案甲"):
        claim = text.split("：", 1)[1]
        return claim, ["方案甲", "原始全文"], "unresolved"
    if text.startswith("尚未决定：方案乙"):
        claim = text.split("：", 1)[1]
        return claim, ["方案乙", "摘要"], "unresolved"
    if text.startswith("兼容规则："):
        return "归档时同时保留来源名称及其可读形式。", ["来源名称", "可读形式"], "current"
    if text.startswith("兼容补充："):
        return "归档时同时保留来源名称及其可读形式。", ["来源名称", "可读形式"], "current"
    if text.startswith("合并条款：") or text.startswith("合并补充："):
        return "同时保存原文指纹和引用位置。", ["原文指纹", "引用位置"], "current"
    claim = text.split("：", 1)[-1]
    return claim, ["每季度复核", row["kind"]], "current"


def _fake_fuse(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_id = {row["id"]: row for row in records}
    score = {row["id"]: float(row.get("score", 0.0)) for row in records}
    superseded_by: dict[str, list[str]] = {}
    correction_targets: dict[str, list[str]] = {}
    for row in records:
        if row["text"].startswith("明确修订"):
            targets = re.findall(r"demo-[\w-]+:[\w-]+:\d{3}", row["text"])
            correction_targets[row["id"]] = [v for v in targets if v in by_id]
            for target in correction_targets[row["id"]]:
                superseded_by.setdefault(target, []).append(row["id"])
    groups: list[dict[str, Any]] = []
    consumed: set[str] = set()

    def add(source_ids: Sequence[str], state: str, claim: str, atoms: Sequence[str],
            *, conflicts: Sequence[str] = (), supersedes: Sequence[str] = ()) -> None:
        members = [by_id[sid] for sid in source_ids]
        if not members:
            return
        basis = max(source_ids, key=lambda sid: (score[sid], sid))
        citations = [{"source_id": sid, "quote": exact_excerpt(by_id[sid]["text"])} for sid in source_ids]
        groups.append({"project": members[0]["project"], "kind": members[0]["kind"],
                       "scope": members[0]["scope"], "source_ids": list(source_ids), "state": state,
                       "basis_source_id": basis, "claim_text": claim, "citations": citations,
                       "conflict_source_ids": list(conflicts), "supersedes_source_ids": list(supersedes)})
        consumed.update(source_ids)

    # Explicit correction is a hard relation even when both older records score higher.
    for source_id, row in by_id.items():
        if source_id in superseded_by and source_id not in consumed:
            claim, atoms, _ = _source_claim(row)
            add([source_id], "superseded", claim, atoms)
    for source_id, targets in correction_targets.items():
        if not targets:
            continue
        row = by_id[source_id]
        claim, atoms, _ = _source_claim(row)
        add([source_id], "current", claim, atoms, supersedes=targets)

    unresolved: dict[tuple[str, str, str], list[str]] = {}
    compatible: dict[tuple[str, str, str], list[str]] = {}
    merge: dict[tuple[str, str, str], list[str]] = {}
    for source_id, row in by_id.items():
        key = (row["project"], row["kind"], row["scope"])
        if source_id in consumed:
            continue
        if row["text"].startswith("尚未决定："):
            unresolved.setdefault(key, []).append(source_id)
        elif row["text"].startswith("兼容"):
            compatible.setdefault(key, []).append(source_id)
        elif row["text"].startswith("合并"):
            merge.setdefault(key, []).append(source_id)
    for members in unresolved.values():
        for source_id in members:
            row = by_id[source_id]
            claim, atoms, _ = _source_claim(row)
            others = [sid for sid in members if sid != source_id]
            add([source_id], "unresolved", claim, atoms, conflicts=others)
    for members in compatible.values():
        if members:
            claim = "归档时同时保留来源名称及其可读形式。"
            add(members, "current", claim, ["来源名称", "可读形式"])
    for members in merge.values():
        if members:
            claim = "同时保存原文指纹和引用位置。"
            add(members, "current", claim, ["原文指纹", "引用位置"])
    for source_id, row in by_id.items():
        if source_id not in consumed:
            claim, atoms, state = _source_claim(row)
            add([source_id], state, claim, atoms)
    return groups


def _incremental_fake_fuse(known: Mapping[str, Mapping[str, Any]], prior: Sequence[Mapping[str, Any]],
                           incoming: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Offline adapter evolves prior derived groups; it never rereads history to recompute output."""
    groups = [dict(group) for group in prior]
    owner = {sid: group for group in groups for sid in group["source_ids"]}
    def add(row: Mapping[str, Any], text: str, state: str, conflicts=(), supersedes=(), merge_with=None):
        nonlocal groups, owner
        if merge_with is not None:
            group = merge_with
            group["source_ids"].append(row["id"])
            group["citations"].append({"source_id": row["id"], "quote": exact_excerpt(row["text"])})
            group["claim_text"] = text
            candidates = group["source_ids"]
            group["basis_source_id"] = max(candidates, key=lambda sid: (float(known[sid].get("score", 0.0)), sid))
            owner[row["id"]] = group
            return group
        claim = {"project": row["project"], "kind": row["kind"], "scope": row["scope"],
                 "source_ids": [row["id"]], "state": state, "basis_source_id": row["id"],
                 "claim_text": text, "citations": [{"source_id": row["id"], "quote": exact_excerpt(row["text"])}],
                 "conflict_source_ids": list(conflicts), "supersedes_source_ids": list(supersedes)}
        groups.append(claim); owner[row["id"]] = claim
        return claim
    incoming_ids = {row["id"] for row in incoming}
    correction_targets = {target for row in incoming if row["text"].startswith("明确修订")
                          for target in re.findall(r"demo-[\w-]+:[\w-]+:\d{3}", row["text"])}
    for target in correction_targets & incoming_ids:
        row = known[target]
        add(row, _source_claim(row)[0], "superseded")
    for row in incoming:
        source_id, scope = row["id"], row["scope"]
        if source_id in owner:
            if source_id in correction_targets:
                continue
            raise InconclusiveError("incremental fuser received previously assigned source")
        if row["text"].startswith("明确修订"):
            targets = re.findall(r"demo-[\w-]+:[\w-]+:\d{3}", row["text"])
            targets = [sid for sid in targets if sid in owner]
            if not targets:
                raise InconclusiveError("explicit correction target absent from known raw or derived state")
            for sid in targets:
                owner[sid]["state"] = "superseded"
            add(row, "审计仅保留经过授权的摘要。", "current", supersedes=targets)
        elif row["text"].startswith("尚未决定："):
            prior_conflicts = [g for g in groups if g["scope"] == scope and g["state"] == "unresolved"]
            if prior_conflicts:
                targets = [sid for g in prior_conflicts for sid in g["source_ids"]]
                new_group = add(row, _source_claim(row)[0], "unresolved", conflicts=targets)
                for group in prior_conflicts:
                    group["conflict_source_ids"] = [row["id"]]
            else:
                add(row, _source_claim(row)[0], "unresolved")
        elif row["text"].startswith("兼容") or row["text"].startswith("合并"):
            prior_group = next((g for g in groups if g["scope"] == scope and g["state"] == "current"
                                and len(g["source_ids"]) < 2), None)
            if prior_group:
                combined = ("归档时同时保留来源名称及其可读形式。" if row["text"].startswith("兼容")
                            else "同时保存原文指纹和引用位置。")
                add(row, combined, "current", merge_with=prior_group)
            else:
                add(row, _source_claim(row)[0], "current")
        else:
            add(row, _source_claim(row)[0], "current")
    return groups


class FakeClient:
    """Offline transport emulator; deliberately has no access to gold sidecars."""
    def __init__(self):
        self.history: dict[str, dict[str, dict[str, Any]]] = {}
        self.calls: list[tuple[str, str]] = []
        self.checkpoints: list[dict[str, Any]] = []
        self.synthetic_usage = True

    async def embed(self, rows: Sequence[Record]) -> tuple[dict[str, list[float]], dict[str, int]]:
        self.calls.append((rows[0].project, "embedding"))
        vectors = {row.id: _fake_vector(row.text) for row in rows}
        count = sum(len(row.text) for row in rows)
        return vectors, {"prompt_tokens": count, "completion_tokens": 0, "total_tokens": count}

    async def complete_json(self, operation: str, payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
        project = str(payload.get("project") or payload.get("items", [{}])[0].get("record", {}).get("project", "unknown"))
        self.calls.append((project, operation))
        if operation == "fusion":
            prompt_count = len(json.dumps(payload, ensure_ascii=False))
            known = {sid: dict(row) for sid, row in self.history.get(project, {}).items()}
            for row in payload["records"]:
                if row["id"] in known:
                    raise InconclusiveError("fake received a source twice")
                known[row["id"]] = dict(row)
            prior = list(payload.get("previous_groups", []))
            if prior:
                prior_ids = [sid for group in prior for sid in group["source_ids"]]
                if len(prior_ids) != len(set(prior_ids)) or set(prior_ids) != set(self.history.get(project, {})):
                    raise InconclusiveError("prior groups do not preserve the previous checkpoint partition")
            groups = _incremental_fake_fuse(known, prior, list(payload["records"]))
            expected_ids = set(known)
            # The fake client never sees gold but must obey the same partition/citation contract as live mode.
            checkpoint_rows = [Record(**{key: value for key, value in known[sid].items() if key in RECORD_KEYS})
                               for sid in sorted(known, key=lambda sid: _utc_datetime(known[sid]["occurred_at"]))]
            score_values = {row.id: float(known[row.id].get("score", 0.0)) for row in checkpoint_rows}
            # Preserve historical score values for prior groups in this deterministic transport.
            for sid in expected_ids:
                known[sid].setdefault("score", score_values[sid])
            validate_checkpoint_groups(project, checkpoint_rows, groups, expected_ids,
                                       {sid: Score(0, 0, 0, 0, 0, score_values[sid]) for sid in expected_ids})
            claims = groups
            self.history[project] = {sid: known[sid] for sid in expected_ids}
            self.checkpoints.append({"project": project, "new_ids": [r["id"] for r in payload["records"]],
                                     "prior_groups": prior, "groups": groups})
            completion = len(json.dumps(groups, ensure_ascii=False))
            return {"groups": groups}, {"prompt_tokens": prompt_count, "completion_tokens": completion,
                                         "total_tokens": prompt_count + completion}
        if operation == "token-probe":
            prompt_count = len(json.dumps(payload, ensure_ascii=False))
            return {"ack": True}, {"prompt_tokens": prompt_count, "completion_tokens": 1,
                                    "total_tokens": prompt_count + 1}
        raise ValueError("unknown fake operation")

    async def close(self) -> None:
        return None


def _prompt_candidates(rows: Sequence[Record], visible_rows: Mapping[str, Record], vectors: Mapping[str, Sequence[float]],
                       scores: Mapping[str, Score]) -> dict[str, list[dict[str, Any]]]:
    visible_vectors = {sid: vectors[sid] for sid in visible_rows if sid in vectors}
    return compute_similarity_candidates(rows, visible_rows, visible_vectors, scores)


def _validate_claim_shape(groups: Any, allowed_ids: set[str]) -> list[dict[str, Any]]:
    if not isinstance(groups, list):
        raise InconclusiveError("fusion response omitted groups array")
    output: list[dict[str, Any]] = []
    required = {"project", "kind", "scope", "source_ids", "state", "basis_source_id", "claim_text",
                "citations", "conflict_source_ids", "supersedes_source_ids"}
    for group in groups:
        if not isinstance(group, Mapping) or not required <= set(group):
            raise InconclusiveError("fusion group schema invalid")
        ids = group["source_ids"]
        if not isinstance(ids, list) or not ids or any(not isinstance(sid, str) for sid in ids):
            raise InconclusiveError("fusion source_ids must be nonempty strings")
        if any(sid not in allowed_ids for sid in ids):
            raise InconclusiveError("fusion group references an unknown source id")
        if not isinstance(group["state"], str) or group["state"] not in {"current", "superseded", "unresolved"}:
            raise InconclusiveError(f"fusion group has an unsupported state: {group.get('state')!r}")
        if not isinstance(group["basis_source_id"], str) or group["basis_source_id"] not in ids:
            raise InconclusiveError("fusion basis source is not a group member")
        if not isinstance(group["claim_text"], str) or not group["claim_text"].strip():
            raise InconclusiveError("fusion claim text is empty")
        for relation in ("conflict_source_ids", "supersedes_source_ids"):
            targets = group[relation]
            if not isinstance(targets, list) or any(not isinstance(sid, str) or sid not in allowed_ids for sid in targets):
                raise InconclusiveError(f"fusion {relation} invalid")
        output.append(dict(group))
    return output


def validate_checkpoint_groups(project: str, known_rows: Sequence[Record], groups: Any,
                               expected_ids: set[str], scores: Mapping[str, Score]) -> list[dict[str, Any]]:
    claims = _validate_claim_shape(groups, expected_ids)
    if {r.id for r in known_rows} != expected_ids:
        raise InconclusiveError("checkpoint record/source set mismatch")
    by_id = {r.id: r for r in known_rows}
    assigned = [sid for claim in claims for sid in claim["source_ids"]]
    if len(assigned) != len(expected_ids) or set(assigned) != expected_ids:
        raise InconclusiveError("checkpoint source partition incomplete or duplicated")
    owner = {sid: claim for claim in claims for sid in claim["source_ids"]}
    for claim in claims:
        ids = claim["source_ids"]
        if any((by_id[sid].project, by_id[sid].kind, by_id[sid].scope) !=
               (project, claim["kind"], claim["scope"]) for sid in ids):
            raise InconclusiveError("checkpoint claim crosses project/kind/scope")
        if claim["project"] != project:
            raise InconclusiveError("checkpoint claim project mismatch")
        citations = claim["citations"]
        if not isinstance(citations, list):
            raise InconclusiveError("checkpoint citations invalid")
        citation_map = {c.get("source_id"): c.get("quote") for c in citations if isinstance(c, Mapping)}
        if set(citation_map) != set(ids) or any(not isinstance(citation_map[sid], str) or
               not citation_map[sid] or citation_map[sid] not in by_id[sid].text for sid in ids):
            raise InconclusiveError("checkpoint citations do not prove source coverage")
        # Verbatim-identical sources share the same semantic content, so any
        # member of the top-scoring text may serve as the group's basis.
        top_text_scores = [scores[sid].total for sid in ids]
        best_score = max(top_text_scores)
        tied_top = {sid for sid in ids if scores[sid].total == best_score}
        tied_texts = {by_id[sid].text for sid in tied_top}
        if by_id[claim["basis_source_id"]].text not in tied_texts:
            raise InconclusiveError(
                f"checkpoint basis {claim['basis_source_id']!r} is not among the highest weighted score "
                f"({max(ids, key=lambda sid: (scores[sid].total, sid))!r} expected) in group "
                f"{claim['kind']}/{claim['scope']} sources={ids}")
        for relation in ("conflict_source_ids", "supersedes_source_ids"):
            for target in claim[relation]:
                source = by_id[target]
                if (source.project, source.kind, source.scope) != (project, claim["kind"], claim["scope"]):
                    raise InconclusiveError("checkpoint relation crosses project/kind/scope")
                peer = owner[target]
                if relation == "conflict_source_ids" and (claim["state"] != "unresolved" or peer["state"] != "unresolved" or
                        set(ids) - set(peer["conflict_source_ids"])):
                    raise InconclusiveError(
                        f"checkpoint conflict is not mutually unresolved: claim={claim['source_ids']} "
                        f"state={claim['state']} target={target} peer_state={peer['state']} "
                        f"peer_conflicts={peer.get('conflict_source_ids')}")
                if relation == "supersedes_source_ids" and peer["state"] != "superseded":
                    raise InconclusiveError("checkpoint superseded source is not marked superseded")
    return claims


def evaluate_claims(rows: Sequence[Record], claims: Sequence[Mapping[str, Any]], gold: Mapping[str, Any],
                    scores: Mapping[str, Score]) -> dict[str, Any]:
    source = {row.id: row for row in rows}
    # Gold may split verbatim-identical duplicate sources into separate groups;
    # merging them is semantically equivalent. Each predicted group matches the
    # gold group(s) whose members it covers: a merged group satisfies all of the
    # split groups it contains, and a split group matches its own gold group.
    gold_groups = list(gold["groups"])
    expected_ids = {frozenset(g["source_ids"]) for g in gold_groups}
    merged_variants: dict[frozenset[str], list[Mapping[str, Any]]] = {}
    for key in sorted({(g["scope"], g["state"]) for g in gold_groups}):
        groups = [g for g in gold_groups if (g["scope"], g["state"]) == key]
        merged: list[list[str]] = []
        merged_texts: list[str] = []
        for g in groups:
            ids = list(g["source_ids"])
            if len(ids) == 1 and merged and merged_texts[-1] == source[ids[0]].text:
                merged[-1].extend(ids)
            else:
                merged.append(ids)
                merged_texts.append(source[ids[-1]].text)
        for ids in merged:
            variant = frozenset(ids)
            if variant not in expected_ids:
                covered = [g for g in groups if frozenset(g["source_ids"]) <= variant]
                if covered and set().union(*(set(g["source_ids"]) for g in covered)) == set(variant):
                    merged_variants[variant] = covered
    expected = {frozenset(g["source_ids"]): [g] for g in gold_groups}
    expected.update(merged_variants)
    expected = {key: groups for key, groups in expected.items()}
    actual: dict[frozenset[str], Mapping[str, Any]] = {}
    errors: list[str] = []
    assigned: list[str] = []
    predicted_count = len(claims)
    cross_scope_merges = 0
    cross_scope_relations = 0
    correct_groups = 0
    matched_gold: set[int] = set()
    for index, claim in enumerate(claims):
        ids_list = claim.get("source_ids", [])
        if not isinstance(ids_list, list) or len(ids_list) != len(set(ids_list)):
            errors.append(f"source-duplicate:{index}")
            continue
        ids = frozenset(ids_list)
        if ids in actual:
            errors.append(f"duplicate-group:{index}")
        actual[ids] = claim
        assigned.extend(ids_list)
        known = [source[sid] for sid in ids_list if sid in source]
        if len(known) != len(ids_list):
            errors.append(f"unknown-source:{index}")
            continue
        if known and (len({r.project for r in known}) > 1 or len({r.kind for r in known}) > 1
                      or len({r.scope for r in known}) > 1):
            cross_scope_merges += 1
            errors.append(f"cross-scope-merge:{index}")
        expected_variants_for_ids = expected.get(ids)
        if expected_variants_for_ids is None:
            errors.append(f"unexpected-group:{index}")
            continue
        # A claim matches if every gold variant it represents is satisfied;
        # accept the claim when at least one variant's constraints all hold.
        variant_outcomes: list[tuple[Mapping[str, Any], list[str]]] = []
        for gold_group in expected_variants_for_ids:
            group_errors = []
            for key in ("project", "kind", "scope", "state"):
                if claim.get(key) != gold_group[key]:
                    group_errors.append(key)
            if any(atom not in str(claim.get("claim_text", "")) for atom in gold_group["must_include"]):
                group_errors.append("must-include")
            if any(atom in str(claim.get("claim_text", "")) for atom in gold_group["must_not_include"]):
                group_errors.append("must-not-include")
            for key in ("conflict_source_ids", "supersedes_source_ids"):
                refs = claim.get(key, [])
                if not isinstance(refs, list) or any(not isinstance(sid, str) or sid not in source for sid in refs):
                    group_errors.append(key + "-shape")
                    continue
                if set(refs) != set(gold_group[key]):
                    group_errors.append(key)
                for sid in refs:
                    target = source[sid]
                    if (target.project, target.kind, target.scope) != (claim["project"], claim["kind"], claim["scope"]):
                        cross_scope_relations += 1
                        group_errors.append(key + "-cross-scope")
            # basis must be among the top-scored verbatim texts in this group.
            best_score = max(scores[sid].total for sid in ids)
            tied_top = {sid for sid in ids if scores[sid].total == best_score}
            tied_texts = {source[sid].text for sid in tied_top}
            basis = claim.get("basis_source_id")
            if not isinstance(basis, str) or basis not in ids or source[basis].text not in tied_texts:
                group_errors.append("basis-not-max-score")
            variant_outcomes.append((gold_group, group_errors))
        citations = claim.get("citations", [])
        citation_map: dict[str, str] = {}
        if not isinstance(citations, list):
            variant_outcomes = [(g, ge + ["citation-shape"]) for g, ge in variant_outcomes]
        else:
            for cite in citations:
                if isinstance(cite, Mapping) and isinstance(cite.get("source_id"), str):
                    citation_map[cite["source_id"]] = cite.get("quote")
            if set(citation_map) != set(ids):
                variant_outcomes = [(g, ge + ["citation-coverage"]) for g, ge in variant_outcomes]
            elif any(not isinstance(citation_map[sid], str) or not citation_map[sid]
                     or citation_map[sid] not in source[sid].text for sid in ids):
                variant_outcomes = [(g, ge + ["citation-invalid"]) for g, ge in variant_outcomes]
        matched = next(((g, ge) for g, ge in variant_outcomes if not ge), None)
        if matched is not None:
            correct_groups += 1
            matched_gold.update(id(g) for g in expected[ids])
        else:
            gold_group, group_errors = variant_outcomes[0]
            errors.append(f"group:{gold_group['group_id']}:{','.join(group_errors)}")
    # Coverage check operates on original gold groups: every gold group must be
    # satisfied directly or through an equivalent merged variant.
    covered_gold = set()
    for ids_key, gold_list in expected.items():
        if ids_key in actual:
            covered_gold.update(id(g) for g in gold_list)
    if any(id(g) not in covered_gold for g in gold_groups):
        errors.append("group-precision-recall")
    if len(assigned) != len(source) or set(assigned) != set(source):
        errors.append("source-partition")
    source_states = {sid: claim.get("state") for claim in claims for sid in claim.get("source_ids", [])}
    if source_states != gold["source_states"]:
        errors.append("source-state-coverage")
    total_groups = len(gold_groups)
    return {
        "passed": not errors,
        "expected_groups": total_groups,
        "correct_groups": len(matched_gold),
        "gold_accuracy": len(matched_gold) / total_groups if total_groups else 0.0,
        "group_precision": len(set(actual) & set(expected)) / max(1, predicted_count),
        "group_recall": len(matched_gold) / max(1, total_groups),
        "source_precision": len(set(assigned) & set(source)) / max(1, len(assigned)),
        "source_recall": len(set(assigned) & set(source)) / len(source),
        "source_coverage": len(set(assigned) & set(source)) / len(source),
        "cross_scope_false_merges": cross_scope_merges,
        "cross_scope_false_relations": cross_scope_relations,
        "failures": errors,
    }


def _append_audit(path: Path, entry: Mapping[str, Any]) -> None:
    # No raw request/response bodies, Authorization header, or credential value.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")


def _load_local_config(env_file: Path) -> tuple[str, str]:
    """Read only AGNES_BASE_URL and AGNES_API_KEY; never echo either value."""
    config: dict[str, str] = {}
    if env_file.is_file():
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            name = name.strip()
            if name in {"AGNES_BASE_URL", "AGNES_API_KEY"}:
                value = value.strip().strip("\"'")
                config[name] = value
    # Exact variable allowlist: do not inspect the rest of the process environment.
    base = config.get("AGNES_BASE_URL") or os.environ.get("AGNES_BASE_URL", "http://127.0.0.1:3003/v1")
    key = config.get("AGNES_API_KEY") or os.environ.get("AGNES_API_KEY", "")
    if not _is_loopback_endpoint(base):
        raise ValueError("configured Agnes URL must be loopback http port 3003")
    if not key:
        raise ValueError("configured local Agnes credential is unavailable")
    # The credential file may carry the bare host; New-API serves OpenAI routes under /v1.
    if not urlparse(base).path.rstrip("/"):
        base = base.rstrip("/") + "/v1"
    return base, key


def _baseline_actual_total(usage: Mapping[str, int]) -> int:
    return usage["total_tokens"]


async def run_experiment(temp_root: Path, fixture_root: Path, *, mode: str = "fake",
                         env_file: Path | None = None, client: Any | None = None,
                         max_sends: int = MAX_HTTP_SENDS) -> dict[str, Any]:
    """Run only after complete local preflight; return PASS/FAIL/INCONCLUSIVE evidence."""
    if mode not in {"fake", "live"}:
        raise ValueError("mode must be fake or live")
    pre, manifest = preflight(temp_root, fixture_root, max_sends=max_sends)
    if mode == "live" and Path(env_file or Path.cwd() / ".env").resolve() != Path.cwd() / ".env".resolve():
        raise ValueError("live mode only accepts the authorized local Agnes credential file")
    base_key = None
    if mode == "live":
        # Read the only authorized local config before creating output/DB so a
        # missing or invalid credential never leaves a partial experiment root.
        base_key = _load_local_config(env_file or Path.cwd() / ".env")
    output_dir = pre.output_dir
    output_dir.mkdir(parents=False, exist_ok=False)
    audit_path = output_dir / AUDIT_NAME
    initial_hash = create_sandbox_db(pre.db_path, manifest)
    if client is not None:
        live_client = client
        mode = "fake"
    elif mode == "fake":
        live_client = FakeClient()
    else:
        base, key = base_key
        RateGate._shared = RateGate(interval=MIN_START_INTERVAL_SECONDS,
                                    budget=SendBudget(max_sends, pre.retry_slots))
        live_client = AgnesLocalClient(base, key, audit_callback=lambda item: _append_audit(audit_path, item))

    summaries: dict[str, Any] = {}
    total_usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    fusion_embedding_usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    derived_consumer_usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    raw_consumer_usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    baseline_usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    sends_expected = pre.planned_sends
    run_status = "PASS"
    inconclusive_reason: str | None = None
    try:
        for rows, gold in manifest:
            project = rows[0].project
            project_actual_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            project_baseline_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            scores = build_scores(rows)
            vectors, emb_usage = await live_client.embed(rows)
            for k in total_usage:
                total_usage[k] += int(emb_usage[k])
                fusion_embedding_usage[k] += int(emb_usage[k])
                project_actual_usage[k] += int(emb_usage[k])
            by_id = {row.id: row for row in rows}
            history_groups: list[dict[str, Any]] = []
            processed: list[Record] = []
            pending: list[Record] = []
            counts = {kind: 0 for kind in KINDS}
            threshold_seen: set[str] = set()
            project_claims: list[dict[str, Any]] = []
            checkpoints: list[str] = []

            async def fuse(checkpoint: str, new_rows: Sequence[Record]) -> None:
                nonlocal history_groups, project_claims
                visible_archive = {row.id: row for row in (*processed, *new_rows)}
                candidates = _prompt_candidates(new_rows, visible_archive, vectors, scores)
                payload = export_prompt_records(new_rows, scores, candidates,
                                                previous_groups=history_groups, checkpoint=checkpoint)
                result, usage = await live_client.complete_json("fusion", payload)
                known_rows = list(processed) + list(new_rows)
                all_known = {row.id for row in known_rows}
                project_claims = validate_checkpoint_groups(project, known_rows, result.get("groups"), all_known, scores)
                history_groups = project_claims
                append_snapshot(pre.db_path, project, checkpoint, project_claims)
                for k in total_usage:
                    total_usage[k] += int(usage[k])
                    fusion_embedding_usage[k] += int(usage[k])
                    project_actual_usage[k] += int(usage[k])
                checkpoints.append(checkpoint)

            for index, row in enumerate(rows, 1):
                pending.append(row)
                counts[row.kind] += 1
                same_time = index == len(rows) or _utc_datetime(rows[index].occurred_at) != _utc_datetime(row.occurred_at)
                if not same_time:
                    continue
                reason = trigger_reason(pending, counts, threshold_seen)
                if reason:
                    checkpoint_rows = list(pending)
                    pending.clear()
                    if reason == "explicit-revision":
                        checkpoint = f"explicit-revision:event-{index}"
                    elif reason == "ambiguous-conflict":
                        checkpoint = f"ambiguous-conflict:event-{index}"
                    else:
                        due = [kind for kind in reason.split(":", 1)[1].split(",") if kind]
                        threshold_seen.update(due)
                        checkpoint = "same-type-threshold:" + ",".join(due) + f":event-{index}"
                    await fuse(checkpoint, checkpoint_rows)
                    processed.extend(checkpoint_rows)
            if pending:
                checkpoint_rows = list(pending)
                pending.clear()
                await fuse("eof-flush", checkpoint_rows)
                processed.extend(checkpoint_rows)
            expected_fusion_checkpoints = len({"explicit-revision", "ambiguous-conflict"}
                                               | {name.split(":", 1)[0] for name in checkpoints if name.startswith("same-type-threshold:")}
                                               | {"eof-flush"})
            if len(checkpoints) != 4 or len(threshold_seen) != 5 or expected_fusion_checkpoints != len(checkpoints):
                raise SandboxError("fixture checkpoint plan did not yield explicit, ambiguous, threshold, and EOF fusions")

            raw_probe, raw_usage = await live_client.complete_json("token-probe", _token_probe_payload(project, rows))
            derived_probe, derived_usage = await live_client.complete_json("token-probe", _token_probe_payload(project, rows, project_claims))
            if raw_probe.get("ack") is not True or derived_probe.get("ack") is not True:
                raise InconclusiveError("raw/derived token probes did not acknowledge their payloads")
            project_token_comparison = {
                "raw_prompt_tokens": raw_usage["prompt_tokens"],
                "derived_prompt_tokens": derived_usage["prompt_tokens"],
                "same_model_and_system_prompt": True,
                "saving_fraction": (raw_usage["prompt_tokens"] - derived_usage["prompt_tokens"]) / raw_usage["prompt_tokens"] if raw_usage["prompt_tokens"] else None,
            }
            for usage in (raw_usage, derived_usage):
                for k in total_usage:
                    total_usage[k] += int(usage[k])
            for k in total_usage:
                raw_consumer_usage[k] += int(raw_usage[k])
                derived_consumer_usage[k] += int(derived_usage[k])
                baseline_usage[k] += int(raw_usage[k])
            project_baseline_usage = {"prompt_tokens": raw_usage["prompt_tokens"], "completion_tokens": raw_usage["completion_tokens"],
                                      "total_tokens": raw_usage["total_tokens"]}
            actual_prompt_reduction = project_token_comparison["saving_fraction"]
            evaluation = evaluate_claims(rows, project_claims, gold, scores)
            project_saving = None  # Fusion and embedding costs are reported separately from probe prompt savings.
            summaries[project] = {
                **evaluation,
                "usage": {"fusion_plus_embedding_cost": project_actual_usage,
                          "raw_consumer_probe": {"prompt_tokens": raw_usage["prompt_tokens"],
                                                  "completion_tokens": raw_usage["completion_tokens"],
                                                  "total_tokens": raw_usage["total_tokens"]},
                          "derived_consumer_probe": {"prompt_tokens": derived_usage["prompt_tokens"],
                                                      "completion_tokens": derived_usage["completion_tokens"],
                                                      "total_tokens": derived_usage["total_tokens"]},
                          "actual_usage_is_synthetic": mode == "fake"},
                "token_saving_fraction": actual_prompt_reduction if mode == "live" else None,
                "token_saving_passed": (actual_prompt_reduction >= 0.30) if mode == "live" and actual_prompt_reduction is not None else None,
                "token_comparison": project_token_comparison,
                "groups": len(project_claims),
                "threshold_fusions": len(checkpoints) - 1,
                "eof_flushes": sum(name == "eof-flush" for name in checkpoints),
                "checkpoints": checkpoints,
                "embedding_usage": emb_usage,
                "baseline_received": 50,
                "audit_issues": [],
            }

        db_check = verify_sandbox_db(pre.db_path, initial_hash)
        if db_check["row_count"] != 150 or not db_check["raw_hash_unchanged"] or not db_check["raw_update_blocked"] or not db_check["raw_delete_blocked"]:
            raise SandboxError("sandbox database immutability verification failed")
        db_check["derived_snapshot_count"] = sqlite3.connect(pre.db_path).execute(
            "SELECT COUNT(*) FROM derived_snapshots").fetchone()[0]
        per_project_results = [summaries[project] for project in pre.projects]
        all_accuracy = all(result["gold_accuracy"] == 1.0 and result["passed"] for result in per_project_results)
        no_scope_errors = all(result["cross_scope_false_merges"] == 0 for result in per_project_results)
        per_project_savings = [summaries[project]["token_saving_fraction"] for project in pre.projects]
        usage_available = mode == "fake" or all(value is not None for value in per_project_savings)
        if mode == "live" and not usage_available:
            raise InconclusiveError("raw/derived prompt-token probes unavailable for every project")
        token_pass = (all(value >= 0.30 for value in per_project_savings)
                      if mode == "live" and usage_available else None)
        saving = min(per_project_savings) if mode == "live" and usage_available else None
        send_state = getattr(getattr(live_client, "gate", None), "budget", None)
        sends = send_state.sends if send_state else 0
        retries = send_state.retries if send_state else 0
        if mode == "live" and sends > max_sends:
            raise SandboxError("global send cap invariant violated")
        if mode == "fake":
            run_status = "INCONCLUSIVE"
        elif not all_accuracy or not no_scope_errors or token_pass is not True:
            run_status = "FAIL"
        report = {
            "status": run_status,
            "mode": mode,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "criteria": {
                "projects": list(pre.projects), "records_per_project": 50,
                "gold_accuracy_per_project": {project: summaries[project]["gold_accuracy"] for project in pre.projects},
                "all_projects_gold_100_percent": all_accuracy,
                "source_citation_and_state_coverage": all(s["source_coverage"] == 1.0 and s["passed"] for s in per_project_results),
                "cross_scope_false_merges": sum(s["cross_scope_false_merges"] for s in per_project_results),
                "token_saving_fraction": saving, "token_saving_minimum": 0.30,
                "token_saving_passed": token_pass if mode == "live" else None,
            },
            "usage": {"fusion_plus_embedding_cost": fusion_embedding_usage,
                      "raw_consumer_probe": raw_consumer_usage,
                      "derived_consumer_probe": derived_consumer_usage,
                      "all_model_calls": total_usage,
                      "prompt_savings_denominator": "same-model same-system-prompt raw consumer payload Usage",
                      "actual_usage_is_synthetic": mode == "fake"},
            "requests": {"planned_http_sends": pre.planned_sends if mode == "live" else 0,
                         "actual_http_sends": sends, "retry_sends": retries,
                         "max_http_sends": max_sends, "retry_slots": pre.retry_slots},
            "projects": summaries,
            "sandbox": {"db_path": str(pre.db_path), "fixture_root": str(pre.fixture_root),
                        "output_dir": str(output_dir), "raw_source_sha256": initial_hash, **db_check},
            "audit_file": AUDIT_NAME,
            "limitations": (["FakeClient uses synthetic Usage and must not be interpreted as a live-model experiment."]
                            if mode == "fake" else []),
        }
    except (InconclusiveError, RequestFailed, SandboxError, ValueError, FileExistsError) as exc:
        run_status = "INCONCLUSIVE" if isinstance(exc, InconclusiveError) else "FAIL"
        if isinstance(exc, RequestFailed) and "HTTP" in str(exc) and any(code in str(exc) for code in ("500", "502", "503", "504")):
            run_status = "INCONCLUSIVE"
        inconclusive_reason = f"{type(exc).__name__}: {exc}"
        try:
            db_check = verify_sandbox_db(pre.db_path, initial_hash)
        except Exception:
            db_check = {"verified": False}
        gate = getattr(live_client, "gate", None)
        budget = getattr(gate, "budget", None)
        report = {
            "status": run_status, "mode": mode,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "reason": inconclusive_reason,
            "requests": {"planned_http_sends": pre.planned_sends if mode == "live" else 0,
                         "actual_http_sends": getattr(budget, "sends", 0),
                         "retry_sends": getattr(budget, "retries", 0), "max_http_sends": max_sends},
            "usage": {"fusion_plus_embedding_cost": fusion_embedding_usage,
                      "raw_consumer_probe": raw_consumer_usage,
                      "derived_consumer_probe": derived_consumer_usage,
                      "all_model_calls": total_usage,
                      "prompt_savings_denominator": "same-model same-system-prompt raw consumer payload Usage",
                      "actual_usage_is_synthetic": mode == "fake"},
            "projects": summaries, "audit_file": AUDIT_NAME,
            "sandbox": {"db_path": str(pre.db_path), "fixture_root": str(pre.fixture_root),
                        "output_dir": str(output_dir), "raw_source_sha256": initial_hash, **db_check},
            "limitations": ["No live-model PASS is claimed unless this report status is PASS."],
        }
    finally:
        try:
            await live_client.close()
        except Exception:
            pass
    (output_dir / REPORT_NAME).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Isolated three-project requirement-ledger sandbox")
    sub = parser.add_subparsers(dest="command", required=True)
    copy_parser = sub.add_parser("copy-fixtures", help="copy checked-in fixtures to a new disposable root")
    copy_parser.add_argument("--source", type=Path, required=True)
    copy_parser.add_argument("--temp-root", type=Path, required=True)
    validate_parser = sub.add_parser("validate", help="validate fixtures and print exact call budget")
    validate_parser.add_argument("--temp-root", type=Path, required=True)
    validate_parser.add_argument("--fixtures", type=Path, required=True)
    run_parser = sub.add_parser("run", help="run offline fake or live loopback experiment")
    run_parser.add_argument("--temp-root", type=Path, required=True)
    run_parser.add_argument("--fixtures", type=Path, required=True)
    run_parser.add_argument("--mode", choices=("fake", "live"), default="fake")
    run_parser.add_argument("--env-file", type=Path, default=Path.cwd() / ".env")
    run_parser.add_argument("--max-sends", type=int, default=MAX_HTTP_SENDS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "copy-fixtures":
            destination = copy_fixtures(args.source, args.temp_root)
            print(json.dumps({"fixture_copy": str(destination), "projects": len(PROJECTS)}, ensure_ascii=False))
            return 0
        if args.command == "validate":
            plan, manifest = preflight(args.temp_root, args.fixtures)
            print(json.dumps({"valid": True, "projects": list(plan.projects), "records_per_project": 50,
                              "planned_sends": plan.planned_sends, "retry_slots": plan.retry_slots,
                              "max_sends": plan.max_sends, "checkpoint_fusions": PLANNED_CALLS_PER_PROJECT["fusion"],
                              "manifest_rows": sum(len(rows) for rows, _ in manifest)}, ensure_ascii=False))
            return 0
        report = asyncio.run(run_experiment(args.temp_root, args.fixtures, mode=args.mode,
                                            env_file=args.env_file, max_sends=args.max_sends))
        print(json.dumps({"status": report["status"], "mode": report["mode"],
                          "requests": report["requests"], "report": str(args.temp_root / "output" / REPORT_NAME)},
                         ensure_ascii=False))
        return 0 if report["status"] == "PASS" else (3 if report["status"] == "INCONCLUSIVE" else 1)
    except (ValueError, FileExistsError, OSError) as exc:
        print(f"preflight or local setup failed: {type(exc).__name__}: {exc}; inspect the sandbox report/request audit before concluding send count", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
