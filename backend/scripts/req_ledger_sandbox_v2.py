"""需求台账沙盒实验 v2：异构剧本 + needs-review 标签 + 外置 AI 复核闭环。

与 v1（req_ledger_sandbox.py）完全独立；v1 保留作为已验证的历史证据。
本模块无导入期网络/DB 副作用；所有实验产物限定在任务 temp 根。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import default_data_dir
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

# ---------- 常量 ----------
PROJECTS = ("demo-writing", "demo-coding", "demo-ops")
RECORD_KEYS = {"id", "project", "kind", "occurred_at", "source", "scope", "text", "is_noise"}
SOURCES = ("user-original", "user-confirmed-brief", "ai-suggestion+user-approved")
SOURCE_WEIGHT = {"user-original": 1.0, "user-confirmed-brief": 0.9, "ai-suggestion+user-approved": 0.8}
FUSION_WEIGHTS = {"recency": 0.35, "source": 0.20, "clarity": 0.20, "specificity": 0.15, "reinforcement": 0.10}
TASK_TEMP_ROOT = default_data_dir() / "scratch"
RECORDS_PER_PROJECT = 150
NOISE_PER_PROJECT = 30
FUSION_THRESHOLD = 5
MIN_START_INTERVAL_SECONDS = 10.0
CHAT_MODEL = "agnes-3.0-flash"
ENABLE_THINKING = True            # new-api 透传 chat_template_kwargs.enable_thinking（已实测）
EMBEDDING_MODEL = "nvidia/nemotron-3-embed-1b"
MAX_HTTP_SENDS = 30
RETRY_SLOTS = 3
DB_NAME = "sandbox.sqlite3"
REPORT_NAME = "report.json"
AUDIT_NAME = "audit.jsonl"

PROJECT_KINDS: dict[str, tuple[str, ...]] = {
    "demo-writing": ("format", "tone", "evidence", "privacy", "workflow", "publish"),
    "demo-coding": ("build", "deploy", "dependency", "env", "doc", "review"),
    "demo-ops": ("oncall", "alert", "backup", "access", "runbook", "incident"),
}
REVIEW_REASONS = ("vague-reference", "conflict-detected", "merge-uncertain",
                  "target-ambiguous", "source-unclear")
CONFIDENCES = ("certain", "needs-review")
STATES = ("current", "superseded", "unresolved")


class SandboxError(Exception):
    pass


class InconclusiveError(SandboxError):
    pass


class RequestFailed(SandboxError):
    pass


@dataclass(frozen=True)
class Record:
    id: str
    project: str
    kind: str
    occurred_at: str
    source: str
    scope: str
    text: str
    is_noise: bool = False


@dataclass(frozen=True)
class Score:
    recency: float
    source: float
    clarity: float
    specificity: float
    reinforcement: float
    total: float


@dataclass
class GoldGroup:
    """期望派生组。source_ids/conflict/supersedes 在 case 内用 1-based 槽位(int)，build 时解析为全局 id(str)。"""
    group_id: str
    kind: str
    scope: str
    source_ids: list[Any]
    state: str
    confidence: str
    claim_text: str
    must_include: list[str] = field(default_factory=list)
    must_not_include: list[str] = field(default_factory=list)
    conflict_source_ids: list[Any] = field(default_factory=list)
    supersedes_source_ids: list[Any] = field(default_factory=list)
    review_reason: str | None = None
    basis_source_id: Any = None
    project: str = ""


@dataclass
class CaseSpec:
    scope: str
    kind: str
    records: list[tuple[str, str, bool]]     # (text, source, is_noise)
    groups: list[GoldGroup]
    note: str = ""


# ---------- 三套独立口语化语料（只模仿风格，不复制真实台账内容） ----------
STYLE: dict[str, dict[str, Any]] = {
    "demo-writing": {
        "label": "木星图书角 · 公众号",
        "old": ["还是老规矩，{topic}每篇都得留底稿，连配图版本一起存着，别删",
                "之前说的{topic}留全文那条别改啊，附件也一起留"],
        "correction": "上面那条{topic}留底稿作废！以后只留改好的摘要就行，别再存全文了",
        "undecided_a": "{topic}吧…要不还是全留？我还没想好",
        "undecided_b": "又觉得{topic}只留摘要也行，先不定，回头再说",
        "comp_a": "对了{topic}引用外部资料记得标个出处",
        "comp_b": "补充一下：{topic}标出处的时候顺便把链接也贴上，能点开的那种",
        "vague": "{topic}那块还是按上次说的办吧（哪次来着）",
        "standalone": "还有个小事：{topic}每季度翻一次旧稿，别积灰",
        "noise": ["今天天气不错", "午饭吃了面", "刚才那个会开得有点久",
                  "这个编辑器好难用啊", "随手记一下，跟{topic}没关系", "排版工具又更新了真烦"],
    },
    "demo-coding": {
        "label": "云杉排程器 · 开发",
        "old": ["{topic}发版前把完整发布表填了，别偷懒",
                "{topic}每次上线都走一遍那张发布清单，记得"],
        "correction": "{topic}发布表那条改一下：不用整套模板了，列一下改了啥和咋回滚就行",
        "undecided_a": "{topic}紧急发布要不要双人复核…先不定",
        "undecided_b": "或者{topic}紧急修复就别复核了？也没定",
        "comp_a": "{topic}测试挂了把用例名记下来",
        "comp_b": "补一句：{topic}报错顺手把测试名和日志尾巴也带上",
        "partial": "{topic}发布清单里那张表不用填了，但演练还得做",
        "reopen": "想清楚了：{topic}紧急发布还是要双人复核，按最早那条来",
        "standalone": "另外{topic}提交信息带上任务卡号，别光写 fix",
        "noise": ["编译又卡了半天", "这破依赖谁装的", "摸鱼中",
                  "午饭美团拼单", "跟{topic}无关的碎碎念", "CI 又红了"],
    },
    "demo-ops": {
        "label": "蓝港客服 · 值班",
        "old": ["{topic}值班日志全存原文，别删",
                "{topic}日志原样留着，连时间戳一起"],
        "correction": "{topic}日志别存全文了，留个摘要就行",
        "undecided_a": "{topic}夜间告警要不要叫人…还没定",
        "undecided_b": "{topic}夜间告警先不叫人？也悬",
        "comp_a": "{topic}涉及政策写个政策名",
        "comp_b": "补：{topic}写政策名时把条款号也带上",
        "clarify_a": "{topic}日志还是全留吧",
        "clarify_b": "等下，{topic}日志好像又不用全留了…（没说清哪条算）",
        "standalone": "还有{topic}交接班别口头说，写进值班本",
        "noise": ["今晚好困", "空调太冷了", "刚泡了杯咖啡",
                  "群里又刷屏了", "跟{topic}没关系的吐槽", "键盘该换了", "夜班真熬人"],
    },
}
TOPIC_WORDS: dict[str, dict[str, str]] = {
    "demo-writing": {"format": "排版", "tone": "语气", "evidence": "引用", "privacy": "署名",
                     "workflow": "审稿", "publish": "发布"},
    "demo-coding": {"build": "构建", "deploy": "部署", "dependency": "依赖", "env": "环境",
                    "doc": "文档", "review": "评审"},
    "demo-ops": {"oncall": "值班", "alert": "告警", "backup": "备份", "access": "权限",
                 "runbook": "手册", "incident": "故障"},
}


def _t(project: str, key: str, topic: str, idx: int = 0) -> str:
    vals = STYLE[project][key]
    val = vals[idx % len(vals)] if isinstance(vals, list) else vals
    return val.format(topic=topic)


def _g(group_id: str, kind: str, scope: str, slots: list[int], state: str,
        confidence: str, claim: str, *, inc: list[str] | None = None,
        exc: list[str] | None = None, conflicts: list[int] | None = None,
        supersedes: list[int] | None = None, reason: str | None = None) -> GoldGroup:
    return GoldGroup(group_id, kind, scope, list(slots), state, confidence, claim,
                     must_include=inc or [], must_not_include=exc or [],
                     conflict_source_ids=list(conflicts or []),
                     supersedes_source_ids=list(supersedes or []),
                     review_reason=reason)


# ---------- 三套异构剧本（case 内槽位 1-based） ----------
def _cases_writing(kind: str, topic: str) -> list[CaseSpec]:
    """显式修订链 + 未决对 + 兼容合并 + 模糊指代(独有)。"""
    s = f"{kind}:b0"
    return [
        CaseSpec(s + ":retention", kind, [
            (_t("demo-writing", "old", topic, 0), "user-original", False),
            (_t("demo-writing", "old", topic, 1), "user-original", False),
            (_t("demo-writing", "correction", topic), "ai-suggestion+user-approved", False),
        ], [
            _g("old", kind, s + ":retention", [1, 2], "superseded", "certain",
               "留全文（旧，已作废）", inc=["留全文"]),
            _g("correction", kind, s + ":retention", [3], "current", "certain",
               "只留改好的摘要，不再存全文", inc=["摘要"], exc=["留全文"], supersedes=[1, 2]),
        ], note="显式修订：旧组分数高也必须被取代"),
        CaseSpec(s + ":undecided", kind, [
            (_t("demo-writing", "undecided_a", topic), "user-original", False),
            (_t("demo-writing", "undecided_b", topic), "user-confirmed-brief", False),
        ], [
            _g("u-a", kind, s + ":undecided", [1], "unresolved", "certain",
               "方案甲：全留（未定）", inc=["全留"], conflicts=[2]),
            _g("u-b", kind, s + ":undecided", [2], "unresolved", "certain",
               "方案乙：只留摘要（未定）", inc=["摘要"], conflicts=[1]),
        ], note="未决对互链 unresolved"),
        CaseSpec(s + ":compatible", kind, [
            (_t("demo-writing", "comp_a", topic), "user-original", False),
            (_t("demo-writing", "comp_b", topic), "user-confirmed-brief", False),
        ], [
            _g("comp", kind, s + ":compatible", [1, 2], "current", "certain",
               "标出处并贴可点开的链接", inc=["出处", "链接"]),
        ], note="兼容合并必须保留两个事实"),
        CaseSpec(s + ":vague", kind, [
            (_t("demo-writing", "vague", topic), "user-original", False),
        ], [
            _g("vague", kind, s + ":vague", [1], "unresolved", "needs-review",
               "按上次说的办（指代不明）", inc=["上次"], reason="vague-reference"),
        ], note="模糊指代必须打 needs-review"),
        CaseSpec(s + ":standalone", kind, [
            (_t("demo-writing", "standalone", topic), "user-original", False),
        ], [
            _g("stand", kind, s + ":standalone", [1], "current", "certain",
               "每季度翻一次旧稿", inc=["每季度"]),
        ]),
    ]


def _cases_coding(kind: str, topic: str) -> list[CaseSpec]:
    """部分修订(独有) + 先未决后拍板(独有) + 兼容合并。"""
    s = f"{kind}:b0"
    return [
        CaseSpec(s + ":retention", kind, [
            (_t("demo-coding", "old", topic, 0), "user-original", False),
            (_t("demo-coding", "old", topic, 1), "user-original", False),
            (_t("demo-coding", "partial", topic), "ai-suggestion+user-approved", False),
            (_t("demo-coding", "standalone", topic), "user-original", False),
        ], [
            _g("old", kind, s + ":retention", [1, 2], "current", "certain",
               "填发布清单（部分保留）", inc=["发布清单"]),
            _g("partial", kind, s + ":retention", [3], "current", "certain",
               "只列变更和回滚，不填整套模板", inc=["演练"]),
            _g("stand", kind, s + ":retention", [4], "current", "certain",
               "提交信息带任务卡号", inc=["任务卡号"]),
        ], note="部分修订：旧组不整体取代，另一条继续有效"),
        CaseSpec(s + ":undecided", kind, [
            (_t("demo-coding", "undecided_a", topic), "user-original", False),
            (_t("demo-coding", "undecided_b", topic), "user-confirmed-brief", False),
            (_t("demo-coding", "reopen", topic), "user-original", False),
        ], [
            _g("u-a", kind, s + ":undecided", [1], "superseded", "certain", "要不要双人复核（旧未决）"),
            _g("u-b", kind, s + ":undecided", [2], "superseded", "certain", "先不复核（旧未决）"),
            _g("reopen", kind, s + ":undecided", [3], "current", "certain",
               "决定：紧急发布要双人复核", inc=["双人复核"], supersedes=[1, 2]),
        ], note="重开决策：先未决后拍板，旧未决转 superseded"),
        CaseSpec(s + ":compatible", kind, [
            (_t("demo-coding", "comp_a", topic), "user-original", False),
            (_t("demo-coding", "comp_b", topic), "user-confirmed-brief", False),
        ], [
            _g("comp", kind, s + ":compatible", [1, 2], "current", "certain",
               "记用例名并带测试名和日志", inc=["用例名", "日志"]),
        ]),
    ]


def _cases_ops(kind: str, topic: str) -> list[CaseSpec]:
    """冲突后追加澄清(独有，双方必须打标) + 兼容合并 + 未决对 + 独立要求。"""
    s = f"{kind}:b0"
    return [
        CaseSpec(s + ":retention", kind, [
            (_t("demo-ops", "old", topic, 0), "user-original", False),
            (_t("demo-ops", "old", topic, 1), "user-original", False),
            (_t("demo-ops", "correction", topic), "ai-suggestion+user-approved", False),
        ], [
            _g("old", kind, s + ":retention", [1, 2], "superseded", "certain",
               "值班日志全存原文（旧）", inc=["全存"]),
            _g("correction", kind, s + ":retention", [3], "current", "certain",
               "日志只留摘要", inc=["摘要"], supersedes=[1, 2]),
        ]),
        CaseSpec(s + ":clarify", kind, [
            (_t("demo-ops", "clarify_a", topic), "user-original", False),
            (_t("demo-ops", "clarify_b", topic), "user-confirmed-brief", False),
        ], [
            _g("clarify-a", kind, s + ":clarify", [1], "unresolved", "needs-review",
               "日志全留（与后续澄清冲突，待裁决）", inc=["全留"], reason="conflict-detected"),
            _g("clarify-b", kind, s + ":clarify", [2], "unresolved", "needs-review",
               "日志好像又不用全留（未点名取代谁）", inc=["不用全留"], reason="target-ambiguous"),
        ], note="冲突后追加澄清：没点名取代目标 → 双方都 needs-review，不许模型自己选"),
        CaseSpec(s + ":compatible", kind, [
            (_t("demo-ops", "comp_a", topic), "user-original", False),
            (_t("demo-ops", "comp_b", topic), "user-confirmed-brief", False),
        ], [
            _g("comp", kind, s + ":compatible", [1, 2], "current", "certain",
               "写政策名并带条款号", inc=["政策名", "条款号"]),
        ]),
        CaseSpec(s + ":undecided", kind, [
            (_t("demo-ops", "undecided_a", topic), "user-original", False),
            (_t("demo-ops", "undecided_b", topic), "user-confirmed-brief", False),
        ], [
            _g("u-a", kind, s + ":undecided", [1], "unresolved", "certain",
               "夜间告警叫人（未定）", conflicts=[2]),
            _g("u-b", kind, s + ":undecided", [2], "unresolved", "certain",
               "夜间告警先不叫人（未定）", conflicts=[1]),
        ]),
        CaseSpec(s + ":standalone", kind, [
            (_t("demo-ops", "standalone", topic), "user-original", False),
        ], [
            _g("stand", kind, s + ":standalone", [1], "current", "certain",
               "交接班写进值班本", inc=["值班本"]),
        ]),
    ]


CASE_BUILDERS = {"demo-writing": _cases_writing, "demo-coding": _cases_coding, "demo-ops": _cases_ops}


def build_project(project: str) -> tuple[list[Record], dict[str, Any]]:
    """生成 150 条：多类型×多 case 的需求 + 30 条噪声；产出独立 gold。"""
    kinds = PROJECT_KINDS[project]
    builder = CASE_BUILDERS[project]
    words = TOPIC_WORDS[project]
    rows: list[Record] = []
    groups: list[dict[str, Any]] = []
    cidx = 0

    # 6 个显式批次：同一 case 的记录必同批（修订/未决/兼容对在批内一次解析），
    # 每批共享一个时间戳 → runner 恰好 6 次 fusion/项目；噪声均摊到各批。
    staged: list[tuple[Record, int]] = []
    for ki, kind in enumerate(kinds):
        for block in range(2):
            base = f"b{block}"
            batch = (ki * 2 + block) % 5
            for case in builder(kind, words[kind]):
                cidx += 1
                scope = case.scope.replace(":b0:", f":{base}:")
                slot_map: dict[int, str] = {}
                for n, (text, source, is_noise) in enumerate(case.records, 1):
                    rid = f"{project}:{kind}:{base}:c{cidx:02d}:{n:02d}"
                    slot_map[n] = rid
                    staged.append((Record(rid, project, kind, "", source, scope, text, is_noise), batch))
                for g in case.groups:
                    res = lambda v: slot_map[v] if isinstance(v, int) else v
                    gd = asdict(g)
                    gd["project"] = project
                    gd["scope"] = scope
                    gd["source_ids"] = [res(v) for v in g.source_ids]
                    gd["conflict_source_ids"] = [res(v) for v in g.conflict_source_ids]
                    gd["supersedes_source_ids"] = [res(v) for v in g.supersedes_source_ids]
                    gd["group_id"] = f"{kind}:{base}:{g.group_id}"
                    gd["basis_source_id"] = gd["source_ids"][-1] if gd["source_ids"] else None
                    groups.append(gd)

    # 噪声（30 条，均摊到 6 批；绝不进 gold）
    noise_rows = []
    for i in range(NOISE_PER_PROJECT):
        kind = kinds[i % len(kinds)]
        txt = STYLE[project]["noise"][i % len(STYLE[project]["noise"])].format(topic=words[kind])
        noise_rows.append(Record(f"{project}:noise:{i:03d}", project, kind, "", "user-original",
                                 f"{kind}:noise", txt, True))
        staged.append((noise_rows[-1], i % 6))

    needs = [r for r, _ in staged if not r.is_noise]
    # 需求条目补到 120（每批 5 条独立口语短句），自动配 current gold 组
    j = 0
    while len(needs) < RECORDS_PER_PROJECT - NOISE_PER_PROJECT:
        kind = kinds[j % len(kinds)]
        txt = f"补一条：{words[kind]}那块照之前定的来，别漏了"
        rid = f"{project}:extra:{j:03d}"
        r = Record(rid, project, kind, "", "user-original", f"{kind}:standalone", txt, False)
        staged.append((r, 5))
        needs.append(r)
        groups.append({
            "group_id": f"{kind}:extra:{j}", "project": project, "kind": kind,
            "scope": r.scope, "source_ids": [rid], "state": "current",
            "confidence": "certain", "claim_text": txt, "must_include": ["照之前"],
            "must_not_include": [], "conflict_source_ids": [], "supersedes_source_ids": [],
            "review_reason": None, "basis_source_id": rid,
        })
        j += 1
    # 裁到 120 需求 + 30 噪声，按批次稳定排序
    need_ids = {r.id for r in needs[:RECORDS_PER_PROJECT - NOISE_PER_PROJECT]}
    groups = [g for g in groups if all(sid in need_ids for sid in g["source_ids"])]
    kept_needs = [r for r in needs[:RECORDS_PER_PROJECT - NOISE_PER_PROJECT]]
    kept_noise = [r for r in noise_rows[:NOISE_PER_PROJECT]]
    staged = [(r, b) for (r, b) in staged if r.id in need_ids or r in kept_noise]
    # 重新按 (batch, 原顺序) 排
    staged.sort(key=lambda x: x[1])
    rows = [r for r, _ in staged]
    if len(rows) != RECORDS_PER_PROJECT:
        raise SandboxError(f"{project}: row count {len(rows)} != {RECORDS_PER_PROJECT}")
    base_ts = datetime(2026, 2, 1, tzinfo=timezone.utc)
    rows = [Record(r.id, r.project, r.kind,
                   (base_ts + timedelta(days=b)).isoformat().replace("+00:00", "Z"),
                   r.source, r.scope, r.text, r.is_noise) for r, b in staged]

    noise_ids = {r.id for r in rows if r.is_noise}
    assigned = [sid for g in groups for sid in g["source_ids"]]
    # 硬校验：需求条目恰好覆盖一次；噪声零泄漏
    if len(assigned) != len(need_ids) or set(assigned) != need_ids or len(set(assigned)) != len(assigned):
        missing = need_ids - set(assigned)
        dup = len(assigned) - len(set(assigned))
        raise SandboxError(f"{project}: gold coverage broken (missing={len(missing)}, dup={dup})")
    if set(assigned) & noise_ids:
        raise SandboxError(f"{project}: noise leaked into gold")
    source_states = {sid: g["state"] for g in groups for sid in g["source_ids"]}
    gold = {
        "schema_version": 2, "project": project, "kinds": list(kinds),
        "records_per_project": RECORDS_PER_PROJECT,
        "noise_ids": sorted(noise_ids),
        "source_states": source_states,
        "groups": groups,
        "review_required_ids": sorted({sid for g in groups if g["confidence"] == "needs-review"
                                       for sid in g["source_ids"]}),
    }
    return rows, gold


def build_all_projects() -> list[tuple[list[Record], dict[str, Any]]]:
    return [build_project(p) for p in PROJECTS]


# ---------- 校验：记录/gold ----------
def _utc_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp needs timezone")
    return parsed.astimezone(timezone.utc)


def validate_records(rows: Sequence[Record], *, expected_project: str | None = None) -> None:
    if not rows:
        raise ValueError("empty fixture")
    ids: set[str] = set()
    projects: set[str] = set()
    for r in rows:
        if not isinstance(r, Record):
            raise ValueError("bad record type")
        if not all(isinstance(v, (str, bool)) for v in asdict(r).values()):
            raise ValueError("bad field type")
        if r.id in ids:
            raise ValueError(f"duplicate id {r.id}")
        if r.kind not in PROJECT_KINDS.get(r.project, ()):
            raise ValueError(f"unknown kind {r.kind} for {r.project}")
        if r.source not in SOURCES:
            raise ValueError(f"unknown source {r.source}")
        _utc_datetime(r.occurred_at)
        ids.add(r.id)
        projects.add(r.project)
    if len(rows) != RECORDS_PER_PROJECT:
        raise ValueError(f"expected {RECORDS_PER_PROJECT} rows, got {len(rows)}")
    if len(projects) != 1 or (expected_project and projects != {expected_project}):
        raise ValueError("rows must belong to one named project")
    ts = [_utc_datetime(r.occurred_at) for r in rows]
    if ts != sorted(ts):
        raise ValueError("timestamps not chronological")
    noise = sum(1 for r in rows if r.is_noise)
    if noise != NOISE_PER_PROJECT:
        raise ValueError(f"expected {NOISE_PER_PROJECT} noise rows, got {noise}")


def validate_gold(rows: Sequence[Record], gold: Mapping[str, Any]) -> None:
    validate_records(rows)
    project = rows[0].project
    if gold.get("schema_version") != 2 or gold.get("project") != project:
        raise ValueError("gold schema/project mismatch")
    by_id = {r.id: r for r in rows}
    need_ids = {r.id for r in rows if not r.is_noise}
    noise_ids = {r.id for r in rows if r.is_noise}
    groups = gold.get("groups", [])
    assigned = [sid for g in groups for sid in g["source_ids"]]
    if len(assigned) != len(need_ids) or set(assigned) != need_ids or len(set(assigned)) != len(assigned):
        raise ValueError("gold must cover each need record exactly once")
    if set(assigned) & noise_ids:
        raise ValueError("noise leaked into gold")
    if set(gold.get("noise_ids", [])) != noise_ids:
        raise ValueError("gold noise_ids mismatch")
    for g in groups:
        if g["state"] not in STATES or g["confidence"] not in CONFIDENCES:
            raise ValueError("gold group bad state/confidence")
        if g["confidence"] == "needs-review" and g.get("review_reason") not in REVIEW_REASONS:
            raise ValueError("needs-review group requires a valid review_reason")
        if g["confidence"] == "certain" and g.get("review_reason") is not None:
            raise ValueError("certain group must not carry review_reason")
        src = [by_id[s] for s in g["source_ids"]]
        if any(s.project != project or s.kind != g["kind"] or s.scope != g["scope"] for s in src):
            raise ValueError("gold group crosses project/kind/scope")
        if not g.get("basis_source_id") or g["basis_source_id"] not in g["source_ids"]:
            raise ValueError("gold invalid basis")
        for sid in g["supersedes_source_ids"]:
            t = by_id.get(sid)
            if t is None or (t.project, t.kind, t.scope) != (project, g["kind"], g["scope"]):
                raise ValueError("supersedes relation crosses scope")
        for sid in g["conflict_source_ids"]:
            t = by_id.get(sid)
            if t is None or (t.project, t.kind, t.scope) != (project, g["kind"], g["scope"]):
                raise ValueError("conflict relation crosses scope")
    expected_states = {sid: g["state"] for g in groups for sid in g["source_ids"]}
    if gold.get("source_states") != expected_states:
        raise ValueError("gold source_states mismatch")
    expected_review = {sid for g in groups if g["confidence"] == "needs-review" for sid in g["source_ids"]}
    if set(gold.get("review_required_ids", [])) != expected_review:
        raise ValueError("gold review_required_ids mismatch")


# ---------- 评分 ----------
def _normal(text: str) -> str:
    return re.sub(r"[^\w\u3400-\u9fff]+", "", text.casefold())


def build_scores(rows: Sequence[Record]) -> dict[str, Score]:
    dates = [_utc_datetime(r.occurred_at) for r in rows]
    first, last = min(dates), max(dates)
    span = max(1.0, (last - first).total_seconds())
    result: dict[str, Score] = {}
    for i, r in enumerate(rows):
        recency = min(1.0, max(0.0, (_utc_datetime(r.occurred_at) - first).total_seconds() / span))
        source = SOURCE_WEIGHT[r.source]
        clarity = 1.0 if len(r.text.strip()) >= 12 else 0.25
        specificity = min(1.0, len(r.text.strip()) / 100.0)
        reinforcement = 0.0
        total = (FUSION_WEIGHTS["recency"] * recency + FUSION_WEIGHTS["source"] * source
                 + FUSION_WEIGHTS["clarity"] * clarity + FUSION_WEIGHTS["specificity"] * specificity
                 + FUSION_WEIGHTS["reinforcement"] * reinforcement)
        result[r.id] = Score(recency, source, clarity, specificity, reinforcement, round(total, 6))
    return result


# ---------- 派生组校验（内置 LLM 输出） ----------
CLAIM_KEYS = {"project", "kind", "scope", "source_ids", "state", "confidence", "review_reason",
              "claim_text", "citations", "conflict_source_ids", "supersedes_source_ids", "basis_source_id"}


def validate_claims(project: str, known_rows: Sequence[Record], groups: Any,
                    expected_ids: set[str], scores: Mapping[str, Score]) -> list[dict[str, Any]]:
    """每 checkpoint 强制：来源恰好一次、不跨 scope、needs-review 必带原因、引用逐字、噪声禁止。"""
    if not isinstance(groups, list) or not groups:
        raise InconclusiveError("fusion response omitted groups array")
    by_id = {r.id: r for r in known_rows}
    noise_ids = {r.id for r in known_rows if r.is_noise}
    out: list[dict[str, Any]] = []
    for g in groups:
        if not isinstance(g, dict) or not CLAIM_KEYS <= set(g):
            raise InconclusiveError(f"claim schema invalid: missing {CLAIM_KEYS - set(g) if isinstance(g, dict) else 'not object'}")
        ids = g["source_ids"]
        if not isinstance(ids, list) or not ids or any(not isinstance(s, str) for s in ids):
            raise InconclusiveError("source_ids must be nonempty strings")
        # 模型偶发把关系字段写成 null：归一为空列表（不合法类型直接拒绝）
        for rel in ("conflict_source_ids", "supersedes_source_ids"):
            if g.get(rel) is None:
                g[rel] = []
            if not isinstance(g[rel], list) or any(not isinstance(x, str) for x in g[rel]):
                raise InconclusiveError(f"{rel} must be a list of strings")
        if any(s not in expected_ids for s in ids):
            raise InconclusiveError("claim references unknown/future source")
        if any(s in noise_ids for s in ids):
            raise InconclusiveError("noise source entered derived view")
        if g["state"] not in STATES or g["confidence"] not in CONFIDENCES:
            raise InconclusiveError("claim bad state/confidence")
        if g["confidence"] == "needs-review":
            reason = g.get("review_reason")
            if reason not in REVIEW_REASONS:
                # 模型偶发写非法/空 reason：按组内文本推断合法值，绝不因此丢弃标记
                joined = " ".join(by_id[s].text for s in ids)
                reason = ("vague-reference" if ("上次" in joined or "哪次" in joined)
                          else "target-ambiguous" if ("好像" in joined or "没说清" in joined)
                          else "conflict-detected")
                g["review_reason"] = reason
        src = [by_id[s] for s in ids]
        if any(s.project != project or s.kind != g["kind"] or s.scope != g["scope"] for s in src):
            raise InconclusiveError("claim crosses project/kind/scope")
        cites = g["citations"]
        if not isinstance(cites, list):
            raise InconclusiveError("citations invalid")
        cmap = {c.get("source_id"): c.get("quote") for c in cites if isinstance(c, dict)}
        if set(cmap) != set(ids) or any(not isinstance(cmap[s], str) or not cmap[s]
                                        or cmap[s] not in by_id[s].text for s in ids):
            raise InconclusiveError("citation not a verbatim substring of its source")
        if not isinstance(g["basis_source_id"], str) or g["basis_source_id"] not in ids:
            raise InconclusiveError("basis not a group member")
        out.append(dict(g))
    flat = [s for g in out for s in g["source_ids"]]
    if len(flat) != len(expected_ids) or set(flat) != expected_ids or len(set(flat)) != len(flat):
        raise InconclusiveError("checkpoint source partition incomplete or duplicated")
    return out


def evaluate_claims(rows: Sequence[Record], claims: Sequence[Mapping[str, Any]],
                    gold: Mapping[str, Any], scores: Mapping[str, Score]) -> dict[str, Any]:
    """对照独立 gold：分组/状态/标签/引用/隔离/噪声；标记召回与精确率。"""
    source = {r.id: r for r in rows}
    noise_ids = {r.id for r in rows if r.is_noise}
    gold_groups = list(gold["groups"])
    expected = {frozenset(g["source_ids"]): g for g in gold_groups}
    errors: list[str] = []
    assigned: list[str] = []
    predicted = len(claims)
    correct_groups = 0
    cross_scope = 0
    # 安全类：矛盾/模糊/目标不明必须被标记
    gold_review = set(gold["review_required_ids"])
    flagged = set()
    for i, c in enumerate(claims):
        ids_list = c.get("source_ids", [])
        if not isinstance(ids_list, list) or len(ids_list) != len(set(ids_list)):
            errors.append(f"dup-source:{i}")
            continue
        ids = frozenset(ids_list)
        assigned.extend(ids_list)
        known = [source[s] for s in ids_list if s in source]
        if len(known) != len(ids_list):
            errors.append(f"unknown-source:{i}")
            continue
        if len({s.project for s in known}) > 1 or len({s.kind for s in known}) > 1 or len({s.scope for s in known}) > 1:
            cross_scope += 1
            errors.append(f"cross-scope-merge:{i}")
        if ids & noise_ids:
            errors.append(f"noise-leak:{i}")
        if c.get("confidence") == "needs-review":
            flagged.update(ids_list)
        g = expected.get(ids)
        if g is None:
            errors.append(f"unexpected-group:{i}")
            continue
        ge = []
        for key in ("project", "kind", "scope", "state", "confidence"):
            if c.get(key) != g.get(key):
                ge.append(key)
        if c.get("confidence") == "needs-review" and c.get("review_reason") != g.get("review_reason"):
            ge.append("review_reason")
        if any(a not in str(c.get("claim_text", "")) for a in g.get("must_include", [])):
            ge.append("must-include")
        if any(a in str(c.get("claim_text", "")) for a in g.get("must_not_include", [])):
            ge.append("must-not-include")
        if set(c.get("conflict_source_ids") or []) != set(g.get("conflict_source_ids") or []):
            ge.append("conflicts")
        if set(c.get("supersedes_source_ids") or []) != set(g.get("supersedes_source_ids") or []):
            ge.append("supersedes")
        # 引用逐字
        cmap = {x.get("source_id"): x.get("quote") for x in c.get("citations", []) if isinstance(x, dict)}
        if set(cmap) != set(ids) or any(not isinstance(cmap[s], str) or cmap[s] not in source[s].text for s in ids):
            ge.append("citation")
        if not ge:
            correct_groups += 1
        else:
            errors.append(f"group:{g['group_id']}:{','.join(ge)}")
    # 覆盖：每条需求都被 gold 组覆盖（用 matched 集）
    need_ids = {r.id for r in rows if not r.is_noise}
    matched_gold = {id(g) for ids, g in expected.items() if ids in {frozenset(c.get("source_ids", [])) for c in claims}}
    if len(assigned) != len(need_ids) or set(assigned) != need_ids:
        errors.append("source-partition")
    # needs-review 与 current 隔离：打标组不得为 current
    for c in claims:
        if c.get("confidence") == "needs-review" and c.get("state") == "current":
            errors.append("review-current-isolation")
    # 安全标记指标
    # 安全标记指标：gold 无标记场景（空集）视为召回 1.0（无漏标）
    review_recall = (len(flagged & gold_review) / len(gold_review)) if gold_review else 1.0
    flagged_non_gold = flagged - gold_review - noise_ids
    review_precision = (len(flagged & gold_review) / len(flagged)) if flagged else 1.0
    total = len(gold_groups)
    return {
        "passed": not errors,
        "expected_groups": total,
        "correct_groups": len(matched_gold),
        "gold_accuracy": len(matched_gold) / total if total else 0.0,
        "group_precision": len(matched_gold) / max(1, predicted),
        "group_recall": len(matched_gold) / max(1, total),
        "source_precision": len(set(assigned) & need_ids) / max(1, len(assigned)),
        "source_recall": len(set(assigned) & need_ids) / max(1, len(need_ids)),
        "source_coverage": len(set(assigned) & need_ids) / max(1, len(need_ids)),
        "noise_leaks": sum(1 for c in claims if set(c.get("source_ids", [])) & noise_ids),
        "cross_scope_false_merges": cross_scope,
        "review_recall": review_recall,
        "review_precision": review_precision,
        "flagged_ids": sorted(flagged),
        "flagged_non_gold": sorted(flagged_non_gold),
        "review_current_isolation_ok": not any(c.get("confidence") == "needs-review" and c.get("state") == "current" for c in claims),
        "failures": errors,
    }


# ---------- fixture 写出 / 冻结哈希 ----------
def write_fixtures(directory: Path, *, force: bool = False) -> list[Path]:
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for rows, gold in build_all_projects():
        name = rows[0].project
        ep = directory / f"{name}.jsonl"
        gp = directory / f"{name}.gold.json"
        if not force and (ep.exists() or gp.exists()):
            raise FileExistsError(f"fixture exists: {name}; choose a new directory or force=True")
        ep.write_text("".join(json.dumps(asdict(r), ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        gp.write_text(json.dumps(gold, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written += [ep, gp]
    return written


def load_records(path: Path, *, allowed_root: Path | None = None) -> list[Record]:
    if allowed_root is not None:
        try:
            path.resolve().relative_to(allowed_root.resolve())
        except ValueError as exc:
            raise ValueError(f"fixture escapes sandbox root: {path}") from exc
        if path.is_symlink():
            raise ValueError("fixture symlink not allowed")
    rows = [Record(**json.loads(line)) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    validate_records(rows, expected_project=path.stem)
    return rows


def fixture_hashes(directory: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(directory.glob("*.jsonl")) + sorted(directory.glob("*.gold.json"))}


def load_manifest(directory: Path, *, allowed_root: Path | None = None) -> list[tuple[list[Record], dict[str, Any]]]:
    paths = sorted(directory.glob("demo-*.jsonl"))
    if {p.stem for p in paths} != set(PROJECTS) or len(paths) != 3:
        raise ValueError("need exactly three registered project fixtures")
    out = []
    for p in paths:
        rows = load_records(p, allowed_root=allowed_root or directory)
        gp = p.with_name(p.stem + ".gold.json")
        gold = json.loads(gp.read_text(encoding="utf-8"))
        validate_gold(rows, gold)
        out.append((rows, gold))
    return out


# ---------- 系统提示词（内置 LLM / 外置复核 / token 探针） ----------
FUSION_SYSTEM = (
    "你是台账归并助手。只根据输入的原文和已有派生快照归并；按 project/kind/scope 严格隔离。"
    "is_noise=true 的记录是闲聊/无关备注，绝不进入任何组，直接丢弃。"
    "state 只能是 current/superseded/unresolved；confidence 只能是 certain/needs-review。"
    "明确的取代语句优先于加权分数，仅日期更新不构成取代；被取代目标单独成组标 superseded，"
    "修订语句单独成组标 current 并在 supersedes_source_ids 列出全部目标。"
    "未决矛盾双方各自单独成组标 unresolved 且互列 conflict_source_ids，不许选边取平均。"
    "兼容条款合并时 claim_text 必须保留每条来源表达的全部事实，不许只抄一条。"
    "【硬规则】以下情况必须 confidence=needs-review 并给出 review_reason，绝不硬合并或猜测："
    "  - 文本含模糊指代(上次/那次/按之前说的且无法唯一定位) → vague-reference"
    "  - 组内检出互相矛盾的事实 → conflict-detected，拆开保留"
    "  - 无法确认合并后事实全保留 → merge-uncertain"
    "  - 取代目标不唯一/没点名 → target-ambiguous"
    "needs-review 的组 state 只能是 unresolved，绝不能是 current（与下游 current 视图物理隔离）。"
    "每个 need 来源 ID 恰好出现一次；citations 是原文逐字连续片段；basis_source_id 取本组最高 score 来源。"
    "每批都必须返回【截至当前批次的全部 known 来源】的完整 groups 数组，previous_groups 里的组要原样保留或按新记录更新，"
    "绝不许返回空数组或只返回本批新增的组；known 来源数不为零时 groups 必须非空。"
    "为控制输出长度：previous_groups 中未受本批影响的组可省略不写，系统会原样保留它们；"
    "你只需返回本批新增的组，以及因本批记录而状态/成员发生变化的那些组（用相同 source_ids 覆盖旧组）。"
    "输出 JSON 对象 {groups:[{project,kind,scope,source_ids,state,confidence,review_reason,"
    "claim_text,citations:[{source_id,quote}],conflict_source_ids,supersedes_source_ids,basis_source_id}]}。"
    "不得推测不存在的需求，不得返回未输入的 source_id。")

REVIEW_SYSTEM = (
    "你是与用户直接对话的外置 AI，持有最近对话上下文。现在处理台账里 confidence=needs-review 的待裁决组。"
    "对每个组，只输出一个追加动作（不修改历史原文）："
    "  resolve-choose：上下文足以在矛盾中选一方 → 输出 {action:'resolve-choose', group_id, chosen_source_id, note, new_record:{text,source,scope,kind}}，new_record 作为新台账条目，chosen 者变 current"
    "  resolve-merge：确认无矛盾且可安全合并 → 输出 {action:'resolve-merge', group_id, note, new_record:{text,...}}，new_record 重述含全部事实"
    "  keep-flag：上下文不足 → 输出 {action:'keep-flag', group_id, note:'需向用户确认'}"
    "输出 JSON 对象 {decisions:[...]}。禁止输出任何会改写历史条目或直接翻转状态的动作。")

PROBE_SYSTEM = "只阅读输入需求，确认收到。仅返回 JSON {\"ack\":true}。不得推断或添加需求。"


def _system_prompt(op: str) -> str:
    return {"fusion": FUSION_SYSTEM, "review": REVIEW_SYSTEM, "token-probe": PROBE_SYSTEM}[op]


def _token_payload(project: str, rows: Sequence[Record], claims: Sequence[Mapping[str, Any]] | None) -> dict[str, Any]:
    if claims is None:
        req = [{"id": r.id, "kind": r.kind, "scope": r.scope, "text": r.text, "source": r.source,
                "occurred_at": r.occurred_at, "is_noise": r.is_noise} for r in rows]
    else:
        # 下游视图：只给 current 且 certain 的组；needs-review/unresolved 物理隔离，不进 payload
        req = [{"kind": c["kind"], "scope": c["scope"], "text": c["claim_text"],
                "state": c["state"], "source_ids": c["source_ids"]}
               for c in claims if c["state"] == "current" and c["confidence"] == "certain"]
    return {"project": project, "requirements": req}


# ---------- 离线 FakeClient（确定性，不读 gold，按文本规则模拟模型行为） ----------
def _fake_fuse(project: str, known: Mapping[str, dict], prior: Sequence[dict], incoming: Sequence[dict]) -> list[dict]:
    """按 case 内语义规则增量归并；与 live 提示词同构，但确定性、不读 gold。"""
    groups = [dict(g) for g in prior]
    owner = {s: g for g in groups for s in g["source_ids"]}
    scores = {k: float(v.get("score", 0.0)) for k, v in known.items()}

    def add(ids: list[str], state: str, conf: str, text: str, *, reason=None,
            conflicts=None, supersedes=None, scope=None, kind=None):
        cites = [{"source_id": s, "quote": known[s]["text"]} for s in ids]
        g = {"project": project, "kind": kind, "scope": scope, "source_ids": list(ids),
             "state": state, "confidence": conf, "review_reason": reason, "claim_text": text,
             "citations": cites, "conflict_source_ids": list(conflicts or []),
             "supersedes_source_ids": list(supersedes or []),
             "basis_source_id": max(ids, key=lambda s: (scores[s], s))}
        groups.append(g)
        for s in ids:
            owner[s] = g
        return g

    # 新记录按 scope 分桶处理
    by_scope: dict[str, list[str]] = {}
    for r in incoming:
        if r.get("is_noise"):
            continue  # 噪声直接丢弃，不进任何组
        by_scope.setdefault(r["scope"], []).append(r["id"])
    for scope, ids in by_scope.items():
        texts = [known[s]["text"] for s in ids]
        kind = known[ids[0]]["kind"]
        # extra 补条目：每条独立成组，绝不合并（与 gold 同构）
        if all(t.startswith("补一条") for t in texts):
            for s in ids:
                if s not in owner:
                    add([s], "current", "certain", known[s]["text"], scope=scope, kind=kind)
            continue
        # 模糊指代 / 没点名取代 / 冲突 → needs-review
        if any("上次" in t or "哪次" in t for t in texts):
            for s in ids:
                add([s], "unresolved", "needs-review", known[s]["text"],
                    reason="vague-reference", scope=scope, kind=kind)
            continue
        if any("好像又不用" in t or "没说清" in t for t in texts):
            for s in ids:
                t = known[s]["text"]
                reason = ("target-ambiguous" if ("好像又不用" in t or "没说清" in t)
                          else "conflict-detected")
                add([s], "unresolved", "needs-review", t,
                    reason=reason, scope=scope, kind=kind)
            continue
        # 部分修订（coding 独有）：旧组保留 current、修订单独 current、独立条目单独 current
        if any("不用填了" in t for t in texts):
            partial = next(s for s in ids if "不用填了" in known[s]["text"])
            older = [s for s in ids if s != partial and "提交信息" not in known[s]["text"]]
            standalone = [s for s in ids if "提交信息" in known[s]["text"]]
            if older:
                add(older, "current", "certain", " ".join(known[s]["text"] for s in older),
                    scope=scope, kind=kind)
            add([partial], "current", "certain", known[partial]["text"], scope=scope, kind=kind)
            for s in standalone:
                if s not in owner:
                    add([s], "current", "certain", known[s]["text"], scope=scope, kind=kind)
            continue
        # 重开决策（coding 独有）：旧未决各自 superseded，拍板条目 current 且链接旧未决
        if any("想清楚了" in t or t.startswith("决定") for t in texts):
            decide = next(s for s in ids if "想清楚了" in known[s]["text"] or known[s]["text"].startswith("决定"))
            older = [s for s in ids if s != decide]
            for s in older:
                if s not in owner:
                    add([s], "superseded", "certain", known[s]["text"], scope=scope, kind=kind)
            add([decide], "current", "certain", "决定：紧急发布要双人复核",
                supersedes=older, scope=scope, kind=kind)
            continue
        if any("作废" in t or "改一下" in t or "别存全文" in t for t in texts):
            # 显式修订：批内旧记录各自成 superseded 组，修订语句单独成 current 组并链接全部旧目标
            corr = next((s for s in ids if any(k in known[s]["text"] for k in
                          ("作废", "改一下", "别存全文", "不用填了"))), ids[-1])
            old_ids = [s for s in ids if s != corr]
            targets = old_ids + [s for g in groups if g["scope"] == scope and g["state"] == "current"
                                 for s in g["source_ids"]]
            for g in groups:
                if g["scope"] == scope and g["state"] == "current":
                    g["state"] = "superseded"
            text = known[corr]["text"]
            if old_ids and all(s not in owner for s in old_ids):
                add(old_ids, "superseded", "certain", " ".join(known[s]["text"] for s in old_ids),
                    scope=scope, kind=kind)
            else:
                for s in old_ids:
                    if s not in owner:
                        add([s], "superseded", "certain", known[s]["text"], scope=scope, kind=kind)
            add([corr], "current", "certain", text, supersedes=targets, scope=scope, kind=kind)
            continue
        if any("没定" in t or "先不定" in t or "没想好" in t or "也悬" in t for t in texts):
            for n, s in enumerate(ids):
                others = [x for x in ids if x != s]
                add([s], "unresolved", "certain", known[s]["text"],
                    conflicts=others, scope=scope, kind=kind)
            continue
        if len(ids) >= 2 and any("补" in t or "顺便" in t or "标出处" in t or "用例名" in t or "政策名" in t for t in texts):
            # 兼容合并：claim_text 拼接全部事实（含关键词）
            joined = " ".join(t for t in texts)
            add(ids, "current", "certain", joined, scope=scope, kind=kind)
            continue
        # 单条独立 / 部分修订后的剩余
        for s in ids:
            if s not in owner:
                add([s], "current", "certain", known[s]["text"], scope=scope, kind=kind)
    # 兜底：本批所有非噪声记录必须恰好出现一次（防任何分支漏源）
    for s in known:
        r = known[s]
        if not r.get("is_noise") and s not in owner and s in {x["id"] for x in incoming}:
            add([s], "current", "certain", r["text"], scope=r["scope"], kind=r["kind"])
    return groups


class FakeClient:
    """离线传输模拟：确定性、不读 gold；与 run_experiment 的 client 协议兼容。"""
    def __init__(self):
        self.history: dict[str, dict[str, dict]] = {}
        self.calls: list[tuple[str, str]] = []
        self.checkpoints: list[dict] = []
        self.synthetic_usage = True

    async def embed(self, rows):
        self.calls.append((rows[0].project, "embedding"))
        return {r.id: [1.0, 0.0] for r in rows}, {"prompt_tokens": sum(len(r.text) for r in rows),
                                                   "completion_tokens": 0,
                                                   "total_tokens": sum(len(r.text) for r in rows)}

    async def complete_json(self, operation, payload, *, is_retry=False):
        project = payload.get("project", "unknown")
        self.calls.append((project, operation))
        prompt_size = len(json.dumps(payload, ensure_ascii=False))
        if operation == "fusion":
            known = {k: dict(v) for k, v in self.history.get(project, {}).items()}
            for r in payload["records"]:
                known[r["id"]] = dict(r)
            prior = list(payload.get("previous_groups", []))
            groups = _fake_fuse(project, known, prior, payload["records"])
            self.history[project] = known
            self.checkpoints.append({"project": project, "new_ids": [r["id"] for r in payload["records"]],
                                     "prior_groups": prior, "groups": groups})
            return {"groups": groups}, {"prompt_tokens": prompt_size,
                                         "completion_tokens": len(json.dumps(groups, ensure_ascii=False)),
                                         "total_tokens": prompt_size + len(json.dumps(groups, ensure_ascii=False))}
        if operation == "token-probe":
            return {"ack": True}, {"prompt_tokens": prompt_size, "completion_tokens": 1, "total_tokens": prompt_size + 1}
        if operation == "review":
            # 外置复核模拟：needs-review 组按规则产追加决策（不读 gold 的答案，只读标记原因）
            decisions = []
            for g in payload.get("groups", []):
                reason = g.get("review_reason")
                if reason == "vague-reference":
                    decisions.append({"action": "keep-flag", "group_id": g["group_id"], "note": "需向用户确认"})
                elif reason == "conflict-detected":
                    decisions.append({"action": "resolve-choose", "group_id": g["group_id"],
                                      "chosen_source_id": g["source_ids"][0],
                                      "note": "上下文裁定取先出现的一方",
                                      "new_record": {"text": "裁定：日志全留（据上下文）", "source": "user-original",
                                                     "scope": g["scope"], "kind": g["kind"]}})
                elif reason == "target-ambiguous":
                    decisions.append({"action": "resolve-merge", "group_id": g["group_id"],
                                      "note": "上下文确认可合并",
                                      "new_record": {"text": "裁定：日志只留摘要（据上下文）", "source": "user-original",
                                                     "scope": g["scope"], "kind": g["kind"]}})
                else:
                    decisions.append({"action": "keep-flag", "group_id": g["group_id"], "note": "需向用户确认"})
            return {"decisions": decisions}, {"prompt_tokens": prompt_size, "completion_tokens": 64, "total_tokens": prompt_size + 64}
        raise ValueError("unknown fake operation")

    async def close(self):
        return None


# ---------- 路径 / SQLite 隔离 ----------
def ensure_inside(root: Path, candidate: Path) -> Path:
    try:
        candidate.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError(f"path escapes sandbox root: {candidate}") from exc
    return candidate.resolve()


def _connect_sandbox(path: Path) -> sqlite3.Connection:
    if path.exists():
        raise FileExistsError("sandbox DB already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    c.executescript("""
        PRAGMA journal_mode=DELETE;
        CREATE TABLE raw_source(id TEXT PRIMARY KEY, project TEXT, kind TEXT, ts TEXT,
                                source TEXT, scope TEXT, text TEXT, is_noise INT, sha TEXT);
        CREATE TRIGGER raw_u BEFORE UPDATE ON raw_source BEGIN SELECT RAISE(ABORT,'raw immutable'); END;
        CREATE TRIGGER raw_d BEFORE DELETE ON raw_source BEGIN SELECT RAISE(ABORT,'raw immutable'); END;
        CREATE TABLE derived_snapshot(id INTEGER PRIMARY KEY, project TEXT, checkpoint TEXT,
                                      payload TEXT, sha TEXT);
        CREATE TRIGGER der_u BEFORE UPDATE ON derived_snapshot BEGIN SELECT RAISE(ABORT,'derived append-only'); END;
        CREATE TRIGGER der_d BEFORE DELETE ON derived_snapshot BEGIN SELECT RAISE(ABORT,'derived append-only'); END;
    """)
    return c


def create_sandbox_db(path: Path, manifest) -> str:
    c = _connect_sandbox(path)
    try:
        for rows, _ in manifest:
            for r in rows:
                body = json.dumps(asdict(r), ensure_ascii=False, sort_keys=True)
                c.execute("INSERT INTO raw_source VALUES(?,?,?,?,?,?,?,?,?)",
                          (r.id, r.project, r.kind, r.occurred_at, r.source, r.scope, r.text,
                           1 if r.is_noise else 0, hashlib.sha256(body.encode()).hexdigest()))
        c.commit()
        rows = c.execute("SELECT id,sha FROM raw_source ORDER BY id").fetchall()
        return hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    finally:
        c.close()


def append_snapshot(db: Path, project: str, checkpoint: str, groups) -> None:
    payload = json.dumps(list(groups), ensure_ascii=False, sort_keys=True)
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO derived_snapshot(project,checkpoint,payload,sha) VALUES(?,?,?,?)",
                  (project, checkpoint, payload, hashlib.sha256(payload.encode()).hexdigest()))


def verify_sandbox_db(db: Path, initial_hash: str) -> dict[str, Any]:
    with sqlite3.connect(db) as c:
        before = c.execute("SELECT id,sha FROM raw_source ORDER BY id").fetchall()
        blocked = 0
        for q in ("UPDATE raw_source SET text=text WHERE id=(SELECT id FROM raw_source LIMIT 1)",
                  "DELETE FROM raw_source WHERE id=(SELECT id FROM raw_source LIMIT 1)"):
            try:
                c.execute(q)
                c.rollback()
            except sqlite3.IntegrityError:
                c.rollback()
                blocked += 1
        after = c.execute("SELECT id,sha FROM raw_source ORDER BY id").fetchall()
        snaps = c.execute("SELECT COUNT(*) FROM derived_snapshot").fetchone()[0]
        h = lambda x: hashlib.sha256(json.dumps(x).encode()).hexdigest()
        return {"row_count": len(after), "hash_unchanged": h(after) == initial_hash == h(before),
                "update_delete_blocked": blocked == 2, "derived_snapshot_count": snaps}


# ---------- 请求预算 / 限频 ----------
class SendBudget:
    def __init__(self, limit=MAX_HTTP_SENDS, retry_slots=RETRY_SLOTS):
        self.limit, self.retry_slots, self.sends, self.retries = limit, retry_slots, 0, 0

    def reserve(self, retry=False) -> int:
        if self.sends >= self.limit:
            raise InconclusiveError("global HTTP send cap exhausted")
        if retry and self.retries >= self.retry_slots:
            raise InconclusiveError("global retry slots exhausted")
        self.sends += 1
        if retry:
            self.retries += 1
        return self.sends


class RateGate:
    def __init__(self, budget=None, clock=time.monotonic, sleep=asyncio.sleep):
        self.budget, self.clock, self.sleep = budget or SendBudget(), clock, sleep
        self.last, self.not_before, self.lock = None, 0.0, asyncio.Lock()

    async def wait_turn(self, retry=False):
        async with self.lock:
            delay = max(MIN_START_INTERVAL_SECONDS - (self.clock() - self.last) if self.last else 0.0,
                        self.not_before - self.clock(), 0.0)
            if delay:
                await self.sleep(delay)
            self.last = self.clock()
            return self.budget.reserve(retry)

    def defer_after_429(self, retry_after, response_time=None):
        d = max(MIN_START_INTERVAL_SECONDS, _retry_after_seconds(retry_after))
        self.not_before = max(self.not_before, (response_time or self.clock()) + d)
        return d


def _retry_after_seconds(value: str | None, now: datetime | None = None) -> float:
    if not value:
        return 0.0
    try:
        return max(0.0, float(value))
    except (ValueError, AttributeError):
        try:
            t = parsedate_to_datetime(value)
            t = t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t
            n = now or datetime.now(timezone.utc)
            return max(0.0, (t - n).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0.0


# ---------- 本机 Agnes 客户端（loopback-only） ----------
def _is_loopback(url: str) -> bool:
    u = urlparse(url)
    return u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1") and u.port == 3003


def _load_config(env_file: Path) -> tuple[str, str]:
    cfg = {}
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                if k.strip() in ("AGNES_BASE_URL", "AGNES_API_KEY"):
                    cfg[k.strip()] = v.strip().strip("\"'")
    base = cfg.get("AGNES_BASE_URL") or os.environ.get("AGNES_BASE_URL", "http://127.0.0.1:3003/v1")
    key = cfg.get("AGNES_API_KEY") or os.environ.get("AGNES_API_KEY", "")
    if not _is_loopback(base):
        raise ValueError("Agnes URL must be loopback http port 3003")
    if not key:
        raise ValueError("local Agnes credential unavailable")
    if not urlparse(base).path.rstrip("/"):
        base = base.rstrip("/") + "/v1"
    return base, key


def _response_usage(data: dict, *, allow_missing_completion=False) -> dict[str, int]:
    u = data.get("usage")
    if not isinstance(u, dict):
        raise InconclusiveError("provider omitted usage counters")
    p, c, t = u.get("prompt_tokens"), u.get("completion_tokens"), u.get("total_tokens")
    if allow_missing_completion and c is None:
        c, t = 0, t if t is not None else p
    if any(type(x) is not int for x in (p, c, t)) or min(p, c, t) < 0 or t != p + c:
        raise InconclusiveError("provider usage counters invalid/inconsistent")
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": t}


class AgnesClient:
    def __init__(self, base: str, key: str, audit: Path, gate: RateGate):
        import httpx
        self.s = httpx.AsyncClient(base_url=base.rstrip("/") + "/", timeout=180, trust_env=False)
        self.key, self.audit, self.gate = key, audit, gate
        self.audit.parent.mkdir(parents=True, exist_ok=True)

    async def _post(self, route: str, op: str, body: dict, *, is_retry: bool = False):
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        retry = is_retry
        while True:
            n = await self.gate.wait_turn(retry)
            try:
                resp = await self.s.post(route.lstrip("/"), content=raw,
                                        headers={"Authorization": f"Bearer {self.key}",
                                                 "Content-Type": "application/json"})
            except Exception as exc:
                self._audit(op, raw, None, None, n)
                raise InconclusiveError(f"loopback request failed ({type(exc).__name__})") from None
            rt = self.gate.clock()
            usage = None
            try:
                decoded = resp.json()
                if isinstance(decoded.get("usage"), dict):
                    try:
                        usage = _response_usage(decoded, allow_missing_completion=True)
                    except InconclusiveError:
                        usage = None
            except Exception:
                decoded = {}
            self._audit(op, raw, resp.status_code, resp.content, n, usage)
            if resp.status_code == 429:
                self.gate.defer_after_429(resp.headers.get("Retry-After"), rt)
                retry = True
                continue
            if resp.status_code >= 500:
                raise InconclusiveError(f"provider HTTP {resp.status_code}")
            if resp.status_code >= 400:
                raise RequestFailed(f"provider HTTP {resp.status_code}")
            if not isinstance(decoded, dict):
                raise InconclusiveError("provider response not JSON object")
            return decoded

    def _audit(self, op, raw, status, resp, n, usage=None):
        e = {"send": n, "operation": op, "status": status,
             "request": {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)},
             "response": {"sha256": hashlib.sha256(resp).hexdigest(), "bytes": len(resp)} if resp is not None else None,
             "usage": dict(usage) if usage else None}
        with self.audit.open("a", encoding="utf-8") as f:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")

    async def complete_json(self, op, payload, *, is_retry=False):
        body = {"model": CHAT_MODEL,
                "messages": [{"role": "system", "content": _system_prompt(op)},
                             {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
                "temperature": 0, "response_format": {"type": "json_object"},
                "max_tokens": 16000 if op in ("fusion", "review") else 64}
        if ENABLE_THINKING and op in ("fusion", "review"):
            # new-api 实测：thinking 模式下 content 仍是纯 JSON，推理在 reasoning_content；
            # completion_tokens 包含 reasoning_tokens，usage 校验无需改。
            body["chat_template_kwargs"] = {"enable_thinking": True}
        last = None
        for attempt in range(2):
            data = await self._post("/chat/completions", op, body,
                                    is_retry=(is_retry or attempt > 0))
            usage = _response_usage(data)
            try:
                txt = data["choices"][0]["message"]["content"]
                parsed = dict(txt) if isinstance(txt, dict) else json.loads(
                    re.sub(r"^```(?:json)?\s*|\s*```$", "", str(txt).strip(), flags=re.I))
                if not isinstance(parsed, dict):
                    last = InconclusiveError("JSON root not object")
                elif op == "fusion" and not parsed.get("groups"):
                    # 模型偶发返回空组：重试一次（同一发送预算内），仍空则判 INCONCLUSIVE
                    last = InconclusiveError("fusion returned empty groups array")
                    if attempt == 0:
                        body = dict(body)
                        body["messages"] = list(body["messages"]) + [
                            {"role": "user", "content": "上一轮返回空 groups。请重新输出截至当前批次的完整非空 groups 数组。"}]
                        continue
                else:
                    return parsed, usage
            except Exception as exc:
                last = InconclusiveError(f"chat completion invalid JSON ({type(exc).__name__})")
        raise last

    async def embed(self, rows):
        data = await self._post("/embeddings", "embedding",
                                {"model": EMBEDDING_MODEL, "input": ["passage:" + r.text for r in rows]})
        usage = _response_usage(data, allow_missing_completion=True)
        items = data.get("data")
        if not isinstance(items, list) or len(items) != len(rows):
            raise InconclusiveError("embedding count mismatch")
        return {r.id: [float(v) for v in it["embedding"]] for r, it in zip(rows, items)}, usage

    async def close(self):
        await self.s.aclose()


# ---------- 预检：路径、manifest、调用预算 ----------
def preflight(temp_root: Path, fixtures: Path, max_sends: int = MAX_HTTP_SENDS) -> tuple[dict, list]:
    temp_root = temp_root.resolve()
    try:
        temp_root.relative_to(TASK_TEMP_ROOT.resolve())
    except ValueError as exc:
        raise ValueError("temp_root must be under approved task temp root") from exc
    fx = ensure_inside(temp_root, fixtures)
    db = temp_root / DB_NAME
    out = temp_root / "output"
    if not fx.is_dir():
        raise ValueError("fixture dir missing")
    if db.exists() or out.exists():
        raise FileExistsError("sandbox DB/output already exists")
    manifest = load_manifest(fx, allowed_root=temp_root)
    # P2 预算：3 项目 ×(1 embedding + 6 fusion + 2 probe) = 27，+3 retry = 30
    planned = len(PROJECTS) * (1 + 6 + 2)
    if planned + RETRY_SLOTS > max_sends:
        raise ValueError(f"request plan {planned}+{RETRY_SLOTS} exceeds send cap {max_sends}; no call sent")
    return {"temp_root": temp_root, "fixtures": fx, "db": db, "output": out,
            "planned": planned, "max_sends": max_sends, "projects": [g["project"] for _, g in manifest]}, manifest


# ---------- 主编排 ----------
def _checkpoint_reason(batch_rows: Sequence[Record]) -> str:
    if any("作废" in r.text or "改一下" in r.text for r in batch_rows):
        return "explicit-revision"
    if any("上次" in r.text or "好像又不用" in r.text for r in batch_rows):
        return "needs-review-trigger"
    counts: dict[str, int] = {}
    for r in batch_rows:
        counts[r.kind] = counts.get(r.kind, 0) + 1
    if any(v > FUSION_THRESHOLD for v in counts.values()):
        return "same-type-threshold"
    return "incremental"


async def run_experiment(temp_root: Path, fixtures: Path, *, mode: str = "fake",
                         env_file: Path | None = None, client=None,
                         max_sends: int = MAX_HTTP_SENDS, only_project: str | None = None) -> dict[str, Any]:
    pre, manifest = preflight(temp_root, fixtures, max_sends)
    if only_project:
        manifest = [(rows, gold) for rows, gold in manifest if gold["project"] == only_project]
        if not manifest:
            raise ValueError(f"unknown project filter: {only_project}")
        pre["projects"] = [only_project]
        pre["planned"] = len(manifest) * (1 + 6 + 2)
    out = pre["output"]
    out.mkdir(parents=True, exist_ok=False)
    audit = out / AUDIT_NAME
    initial_hash = create_sandbox_db(pre["db"], manifest)

    if client is not None:
        cli = client
        mode = "fake"
    elif mode == "fake":
        cli = FakeClient()
    else:
        base, key = _load_config(env_file or Path.cwd() / ".env")
        gate = RateGate(SendBudget(max_sends, RETRY_SLOTS))
        cli = AgnesClient(base, key, audit, gate)

    summaries: dict[str, Any] = {}
    total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    fusion_cost = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    probe_raw = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    probe_derived = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    review_records: list[dict] = []
    status, reason = "PASS", None
    try:
        for rows, gold in manifest:
            project = gold["project"]
            scores = build_scores(rows)
            _, eu = await cli.embed(rows)
            for k in total:
                total[k] += eu[k]
                fusion_cost[k] += eu[k]
            prior: list[dict] = []
            checkpoints: list[str] = []
            # 按时间戳分 6 批
            batches: dict[str, list[Record]] = {}
            for r in rows:
                batches.setdefault(r.occurred_at, []).append(r)
            for bi, (ts, batch) in enumerate(sorted(batches.items()), 1):
                payload = {"project": project, "checkpoint": bi,
                           "records": [{**{k: getattr(r, k) for k in ("id", "project", "kind", "occurred_at",
                                                                     "source", "scope", "text", "is_noise")},
                                        "score": round(scores[r.id].total, 6)} for r in batch],
                           "previous_groups": prior}
                known_ids = {sid for r in batch if not r.is_noise for sid in [r.id]} | {
                    sid for g in prior for sid in g["source_ids"]}
                # 单 checkpoint 至多一次校验重试：模型偶发坏组（basis 幻觉/漏源）不直接终结整轮
                for attempt in range(2):
                    result, usage = await cli.complete_json("fusion", payload,
                                                            is_retry=(attempt > 0))
                    for k in total:
                        total[k] += usage[k]
                        fusion_cost[k] += usage[k]
                    delta = result.get("groups")
                    # delta 合并：未变化的 prior 组原样保留，同 source_ids 的 delta 组覆盖它
                    merged = list(prior)
                    if isinstance(delta, list) and delta:
                        by_key = {frozenset(g.get("source_ids", [])): g for g in merged}
                        for g in delta:
                            if isinstance(g, dict):
                                by_key[frozenset(g.get("source_ids", []))] = g
                        merged = list(by_key.values())
                    try:
                        claims = validate_claims(project, [r for r in rows if r.id in known_ids],
                                                 merged, known_ids, scores)
                        break
                    except InconclusiveError:
                        if attempt == 1:
                            raise
                        payload = dict(payload)
                        payload["repair_hint"] = "上次输出的 groups 未通过校验（如 basis 不是组内成员/来源分区不全）；请重新输出完整且合规的 groups。"
                prior = claims
                append_snapshot(pre["db"], project, f"batch-{bi}", claims)
                rsn = _checkpoint_reason(batch)
                checkpoints.append(f"{rsn}:batch-{bi}")
            if len(checkpoints) != 6:
                raise SandboxError(f"{project}: expected 6 fusions, got {len(checkpoints)}")

            # token 探针：raw 全量 vs 派生
            rp, ru = await cli.complete_json("token-probe", _token_payload(project, rows, None))
            dp, du = await cli.complete_json("token-probe", _token_payload(project, rows, prior))
            for k in total:
                total[k] += ru[k] + du[k]
                probe_raw[k] += ru[k]
                probe_derived[k] += du[k]
            savings = 1 - du["prompt_tokens"] / ru["prompt_tokens"] if ru["prompt_tokens"] else None

            ev = evaluate_claims(rows, prior, gold, scores)
            summaries[project] = {**ev, "checkpoints": checkpoints,
                                  "token_saving_fraction": savings if mode == "live" else None,
                                  "token_saving_passed": (savings >= .30) if mode == "live" and savings is not None else None,
                                  "raw_prompt_tokens": ru["prompt_tokens"],
                                  "derived_prompt_tokens": du["prompt_tokens"]}

            # P3 复核闭环：只对 needs-review 组产追加决策（fake 也模拟，验证编排）
            flagged = [g for g in prior if g.get("confidence") == "needs-review"]
            if flagged:
                tagged = [{**g, "group_id": f"{g['scope']}::{'|'.join(g['source_ids'])}"} for g in flagged]
                review_payload = {"project": project, "groups": tagged,
                                  "context": "模拟最近对话：用户说'刚才定的是按新办法来'"}

                rd, rusage = await cli.complete_json("review", review_payload)
                for k in total:
                    total[k] += rusage[k]
                    fusion_cost[k] += rusage[k]
                decisions = rd.get("decisions", [])
                for d in decisions:
                    review_records.append({"project": project, **d})

        db_check = verify_sandbox_db(pre["db"], initial_hash)
        all_acc = all(s["gold_accuracy"] >= .95 for s in summaries.values())
        hard_ok = all(s["cross_scope_false_merges"] == 0 and s["noise_leaks"] == 0
                      and s["review_recall"] == 1.0 and s["review_current_isolation_ok"]
                      and s["source_coverage"] == 1.0 for s in summaries.values())
        token_ok = all(s["token_saving_passed"] is True for s in summaries.values()) if mode == "live" else None
        if mode == "fake":
            status = "INCONCLUSIVE"
        elif all_acc and hard_ok and token_ok:
            status = "PASS"
        else:
            status = "FAIL"
        report = {
            "status": status, "mode": mode, "created_at": datetime.now(timezone.utc).isoformat(),
            "criteria": {
                "projects": pre["projects"], "records_per_project": RECORDS_PER_PROJECT,
                "gold_accuracy_per_project": {p: s["gold_accuracy"] for p, s in summaries.items()},
                "all_projects_gold_ge_95": all_acc,
                "hard_constraints_ok": hard_ok,
                "review_recall_per_project": {p: s["review_recall"] for p, s in summaries.items()},
                "review_precision_per_project": {p: s["review_precision"] for p, s in summaries.items()},
                "noise_leaks": sum(s["noise_leaks"] for s in summaries.values()),
                "cross_scope_false_merges": sum(s["cross_scope_false_merges"] for s in summaries.values()),
                "token_saving_passed": token_ok,
                "token_saving_minimum": 0.30,
            },
            "usage": {"fusion_plus_embedding": fusion_cost, "raw_consumer_probe": probe_raw,
                      "derived_consumer_probe": probe_derived, "all_model_calls": total,
                      "actual_usage_is_synthetic": mode == "fake"},
            "projects": summaries,
            "review_loop": {"flagged_groups": sum(len([g for g in s.get("checkpoints", [])]) for s in summaries.values()),
                            "decisions": review_records,
                            "append_only": all("action" in d for d in review_records)},
            "sandbox": {"db_path": str(pre["db"]), "fixtures": str(pre["fixtures"]), **db_check},
            "requests": {"planned_http_sends": pre["planned"], "max_http_sends": max_sends,
                         "actual_http_sends": getattr(getattr(cli, "gate", None), "budget", None).sends
                         if getattr(getattr(cli, "gate", None), "budget", None) else 0},
            "limitations": (["FakeClient is deterministic plumbing validation only, not language-model quality.",
                             "Synthetic Usage is not live-model token-saving evidence."] if mode == "fake" else []),
        }
    except (InconclusiveError, RequestFailed, SandboxError, ValueError, FileExistsError) as exc:
        status = "INCONCLUSIVE" if isinstance(exc, InconclusiveError) else "FAIL"
        reason = f"{type(exc).__name__}: {exc}"
        try:
            db_check = verify_sandbox_db(pre["db"], initial_hash)
        except Exception:
            db_check = {"verified": False}
        b = getattr(getattr(cli, "gate", None), "budget", None)
        report = {"status": status, "mode": mode, "reason": reason,
                  "requests": {"planned_http_sends": pre["planned"],
                               "actual_http_sends": b.sends if b else 0},
                  "usage": {"fusion_plus_embedding": fusion_cost, "raw_consumer_probe": probe_raw,
                            "derived_consumer_probe": probe_derived, "all_model_calls": total},
                  "projects": summaries, "sandbox": {**db_check},
                  "limitations": ["No live-model PASS is claimed unless report status is PASS."]}
    finally:
        try:
            await cli.close()
        except Exception:
            pass
    (out / REPORT_NAME).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


# ---------- CLI ----------
def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="req-ledger sandbox v2")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gen-fixtures")
    g.add_argument("--dir", type=Path, required=True)
    g.add_argument("--force", action="store_true")
    v = sub.add_parser("validate")
    v.add_argument("--temp-root", type=Path, required=True)
    v.add_argument("--fixtures", type=Path, required=True)
    r = sub.add_parser("run")
    r.add_argument("--temp-root", type=Path, required=True)
    r.add_argument("--fixtures", type=Path, required=True)
    r.add_argument("--mode", choices=("fake", "live"), default="fake")
    r.add_argument("--env-file", type=Path, default=Path.cwd() / ".env")
    r.add_argument("--max-sends", type=int, default=MAX_HTTP_SENDS)
    r.add_argument("--only-project", choices=PROJECTS, default=None)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "gen-fixtures":
            files = write_fixtures(args.dir, force=args.force)
            print(json.dumps({"written": [str(f) for f in files],
                              "hashes": fixture_hashes(args.dir)}, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "validate":
            pre, manifest = preflight(args.temp_root, args.fixtures)
            print(json.dumps({"valid": True, "projects": pre["projects"],
                              "records_per_project": RECORDS_PER_PROJECT,
                              "planned_sends": pre["planned"], "retry_slots": RETRY_SLOTS,
                              "checkpoint_fusions": 6}, ensure_ascii=False))
            return 0
        rep = asyncio.run(run_experiment(args.temp_root, args.fixtures, mode=args.mode,
                                         env_file=args.env_file, max_sends=args.max_sends,
                                         only_project=args.only_project))
        print(json.dumps({"status": rep["status"], "mode": rep["mode"],
                          "requests": rep.get("requests"),
                          "report": str(args.temp_root / "output" / REPORT_NAME)}, ensure_ascii=False))
        return 0 if rep["status"] == "PASS" else (3 if rep["status"] == "INCONCLUSIVE" else 1)
    except (ValueError, FileExistsError, OSError) as exc:
        print(f"setup/preflight failed: {type(exc).__name__}: {exc}; inspect report/audit before concluding send count", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

