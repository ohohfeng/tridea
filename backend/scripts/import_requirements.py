#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
import_requirements.py — req-ledger 三批：存量工作区 REQUIREMENTS.md 导入 tridea 需求台账（卡 8588d243）

把所给工作区的多份活跃台账解析成需求台账条目并导入。
三种已知格式（按文件自动判别）：
  standard —— `### R-<id> | <时间> | source: <值>` + `>` 引用块 + `上下文：`/`supersedes:`（root / wechat）
  clash    —— `## <日期> · <主题>` 即条目，正文首个引用块为 verbatim，标题进 context（日期标题式）
  tridea   —— `**R-<id>（标题）** 原话…：` 与 `## R-<id>（标题）` 混用，标题（…）进 context（tridea）
  （root 实测另有 `## R-<id> · <标题>` 形态，standard 文件内按条目头识别——三态的文内混用不漏 r_id。）

铁律（卡面规格）：
  - 逐字：verbatim = md 引用块去每行行首 `> `（及其缩进）后的字节级原文；不 strip、不规整。
  - r_id 重复原样保留（不唯一、不重编号）；同文件内 (r_id, verbatim哈希) 字节级重复 → 只导一条并告警。
  - occurred_at 解析不了的留空并标注（掩码时间如 `00:4x`）。
  - supersedes 只认显式字段：纯 R-id（fullmatch）才建取代链；「R-xxx 中的…」部分取代语义 / 文外对象
    （如 `SURVEY.md §4`）→ 显式 warning、不建链、条目按 active 导入——绝不静默。
  - 一条头下多组「引用块+上下文」：引用块按序合并（块间空行分隔），多条上下文行按序并入 context
    字段，均显式告警（root R-20261011-07 实测 4 组，不丢不静默）。
  - 不可解析条目显式标 error，绝不静默跳过：无引用块的 Lead 自报/过程条目、standard 文件里
    无 R- 且无引用块的节（wechat 早期 `- **原话**：「…」` 内联式）都落成显式 skip 条目。
  - project 映射走 /api/projects 的 repo_path（大小写/斜杠不敏感）；映射不上 → unmapped 清单，绝不猜。
  - source 白名单 = tridea REQ_SOURCES 三值；带括号注记（如 `user-original（封面纠错）`）的括号部分
    并入 context；白名单外的 source（如 `dsh-a-report`）→ 该条记 warning 且 apply 跳过（dry-run 照列）。

模式（必须显式选，防误触发写）：
  --mode dry-run  只读解析 + 映射 + 计数对账，不写任何库。
  --mode apply    对 --base-url 指向的 tridea 实例走 API POST（默认 http://127.0.0.1:8026 隔离实例形态）。
                  ⚠️ 指向真实服务（:8010）必须再加 --live 且会打印红色警告；
                  目标项目已有条目时拒跑（除非 --force）——幂等防护。
                  对真实数据的 apply 属部署授权后由 lead 执行的动作。

用法：
  python import_requirements.py --mode dry-run  --base-url http://127.0.0.1:8010 X:\\Workspace\\REQUIREMENTS.md ...
  python import_requirements.py --mode apply    --base-url http://127.0.0.1:8026 X:\\Workspace\\REQUIREMENTS.md ...
  python import_requirements.py --mode dry-run --json ...   # 机读输出
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field

try:
    import httpx
except ImportError:  # pragma: no cover
    print("error: 需要 httpx（backend venv 内已有）", file=sys.stderr)
    sys.exit(2)

REQ_SOURCES = ("user-original", "ai-suggestion+user-approved", "user-confirmed-brief")
DEFAULT_BASE_URL = "http://127.0.0.1:8026"  # 隔离实例形态（apply 默认值；8010 需 --live）
REAL_SERVER_MARK = ":8010"
PAGE_SIZE_MAX = 200

# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

RE_STD_HEADER = re.compile(r"^###\s+(R-\S+?)\s*\|\s*([^|]+?)\s*\|\s*source:\s*(.+?)\s*$")
# 节标题：日期后允许直接跟标题，也允许先挂括号注记（clash 实测 `## 日期（第N轮）· 主题`，
# 24 个节头是这个形态）——括号注记原样留在标题里
RE_SECTION = re.compile(r"^##\s+(20\d{2}-\d{2}-\d{2})\s*(?:·\s*)?(.+?)\s*$")
RE_TRIDEA_HEADING = re.compile(r"^##\s+(R-\S+?)\s*（(.+?)）\s*$")
# root 实测 `## R-20260930-01 · 标题`（R- 头不带全角括号）——tridea 标题式不中时的兜底
RE_R_HEADING = re.compile(r"^##\s+(R-\S+?)(?:\s*·\s*|\s+)(\S.*)$")
RE_TRIDEA_INLINE = re.compile(r"^\*\*(R-\S+?)\s*（(.+?)）\*\*\s*(.*)$")
RE_QUOTE_LINE = re.compile(r"^\s*>\s?(.*)$")
RE_CONTEXT_LINE = re.compile(r"^(?:[-*]\s*)?(?:\*\*)?上下文(?:\*\*)?[:：]\s*(.*)$")
RE_SUPERSEDES_LINE = re.compile(r"^(?:[-*]\s*)?(?:\*\*)?supersedes(?:\*\*)?[:：]\s*(.*)$")
RE_DATE_IN_TEXT = re.compile(r"(20\d{2}-\d{2}-\d{2})")
RE_DATE_PAREN = re.compile(r"（(20\d{2}-\d{2}-\d{2})）")
RE_PURE_RID = re.compile(r"^R-\S+$")
RE_NON_EMPTY_SECTION3 = re.compile(r"^###\s+(?!R-)(.+?)\s*$")  # standard 文件里的非 R- 三级标题
RE_DATE_ONLY = re.compile(r"^20\d{2}-\d{2}-\d{2}(\s+\d{1,2}:\d{2}(:\d{2})?)?$")


def sha256_12(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def parse_occurred(raw: str | None) -> tuple[str | None, str | None]:
    """时间字段解析：完整日期[时间] 原样保留；含掩码（x/X）或不可解析 → (None, 原因)。"""
    if not raw:
        return None, None
    s = raw.strip()
    if RE_DATE_ONLY.fullmatch(s):
        return s, None
    if re.search(r"[xX]", s) and RE_DATE_IN_TEXT.search(s):
        return None, f"occurred_at 掩码不可精确解析（{s!r}），留空"
    return None, f"occurred_at 无法解析（{s!r}），留空"


def parse_source(raw: str | None) -> tuple[str, str | None, str | None, bool]:
    """source 解析 → (base, 括号注记, 原始值, 是否白名单内)。"""
    if not raw:
        return "user-original", None, None, True
    s = raw.strip()
    m = re.match(r"^([^(（]+?)\s*[（(](.+)[）)]\s*$", s)
    if m:
        base, note = m.group(1).strip(), m.group(2).strip()
    else:
        base, note = s, None
    return base, note, s, base in REQ_SOURCES


def classify_supersedes(raw: str | None) -> tuple[str | None, str | None]:
    """supersedes 显式字段分类 → (链接目标 r_id 或 None, 警告或 None)。

    - `（无）`/空 → (None, None)
    - 纯 R-id（fullmatch，如 `R-20260929-01`）→ (该 id, None)——可建取代链
    - 含 R- 引用但非纯 id（如 `R-20260929-01 中的封面选择（文章内容口径不变）`）
      → (None, warning)：部分取代语义，API 的 supersedes 是整条取代，擅自建链会把
        仍有效的部分（「文章内容口径不变」）一起标成 superseded ⇒ 不建链，显式告警。
    - 非条目引用（如 `SURVEY.md §4 第 3 条、§7 表（原文有误）`）→ (None, warning)
    """
    if raw is None:
        return None, None
    s = raw.strip()
    if not s or s in ("无", "（无）"):
        return None, None
    if RE_PURE_RID.fullmatch(s):
        return s, None
    if re.search(r"R-\S+", s):
        return None, (f"supersedes 值含 R- 引用但非纯 id（{s!r}）——部分取代语义，"
                      "不建取代链，条目按 active 导入")
    return None, f"supersedes 非条目引用（{s!r}），不建取代链，按 active 导入"


@dataclass
class Entry:
    file: str
    line: int
    fmt: str
    r_id: str | None
    occurred_at: str | None
    source: str
    source_raw: str | None
    context: str | None
    supersedes: str | None
    verbatim: str = ""  # 头先建、引用块后填；close 时仍为空 ⇒ 显式 skip（不静默）
    warnings: list[str] = field(default_factory=list)
    skip_reason: str | None = None  # None = 可导入；否则给出原因（显式，不静默）

    @property
    def sha(self) -> str:
        return sha256_12(self.verbatim)


def _make_entry(**kw) -> Entry:
    kw.setdefault("source", "user-original")
    kw.setdefault("source_raw", None)
    kw.setdefault("context", None)
    kw.setdefault("supersedes", None)
    kw.setdefault("occurred_at", None)
    kw.setdefault("r_id", None)
    return Entry(**kw)


def detect_format(lines: list[str]) -> str:
    joined = "\n".join(lines)
    if re.search(r"^###\s+R-", joined, re.M):
        return "standard"
    if re.search(r"^\*\*R-|^\s*##\s+R-", joined, re.M):
        return "tridea"
    if re.search(r"^##\s+20\d{2}-\d{2}-\d{2}\s*·", joined, re.M):
        return "clash"
    return "unknown"


def _is_structural(line: str) -> bool:
    """条目/节结构行（标记区扫描的终止条件之一）。"""
    return bool(RE_STD_HEADER.match(line) or RE_TRIDEA_INLINE.match(line)
                or RE_TRIDEA_HEADING.match(line) or RE_R_HEADING.match(line)
                or RE_SECTION.match(line))


def parse_file(path: str) -> tuple[str, list[Entry], list[str]]:
    """解析一份 REQUIREMENTS.md → (格式类, entries, 文件级排除注记)。
    不可解析处显式标 error，不静默跳过。"""
    with open(path, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()
    fmt = detect_format(lines)
    rel = os.path.abspath(path)

    entries: list[Entry] = []
    notes: list[str] = []
    section_date: str | None = None
    section_title: str | None = None
    section_entries = 0  # 当前 standard 节内已落条目数（判定空节 → 显式 skip 条目）

    # 打开中的条目状态
    cur: dict | None = None

    def close_cur(end_line: int):
        nonlocal cur, section_entries
        if cur is None:
            return
        e = cur["entry"]
        if cur.get("quote"):
            e.verbatim = cur["quote"]
        else:
            e.skip_reason = "无用户原话引用块（Lead 自报/纯过程记录类条目，台账只存用户原话）"
            e.warnings.append("无引用块，不导入（显式跳过）")
        entries.append(e)
        section_entries += 1
        cur = None

    def collect_quote(idx: int) -> tuple[str | None, int]:
        """从 idx 起收集连续引用块 → (verbatim, 下一行号)。块外首行即止。"""
        out: list[str] = []
        i = idx
        while i < len(lines):
            m = RE_QUOTE_LINE.match(lines[i])
            if not m:
                break
            out.append(m.group(1))
            i += 1
        if not out:
            return None, idx
        while out and not out[-1].strip():
            out.pop()
        return "\n".join(out), i

    def marker_zone(idx: int, own_marker: str) -> str:
        """条目头自带的标记文本 + 头之后直到首个引用块/结构行的文字（≤6 行）。

        只扫到引用块为止——不越过本条目的原话去偷看下一条的标记行
        （修前任 lookahead 渗漏：`原话逐字：` 的下一条是 `原话选项：` 时
        会把本条误判成 user-confirmed-brief）。
        """
        blob = own_marker
        j = idx + 1
        taken = 0
        while j < len(lines) and taken < 6:
            lj = lines[j]
            if RE_QUOTE_LINE.match(lj) or _is_structural(lj):
                break
            blob += " " + lj.strip()
            taken += 1
            j += 1
        return blob

    i = 0
    n = len(lines)
    preamble_quotes = 0  # 文件头说明块（首个结构行之前的引用行）——是台账自己的话，不导入
    seen_structure = False
    while i < n:
        line = lines[i]

        # ── 引用块：三种格式共用收集逻辑 ──────────────────────────────
        if RE_QUOTE_LINE.match(line):
            if not seen_structure:
                # 首个条目/节之前的引用块 = 文件头说明（「本文件是需求真源…」等
                # 台账自己的话）——不是用户原话，不导入
                preamble_quotes += 1
                i += 1
                continue
            verbatim, nxt = collect_quote(i)
            if cur is not None:
                if cur.get("quote") is None:
                    cur["quote"] = verbatim
                    cur["n_quotes"] = 1
                else:
                    # 同条目多个引用块（root R-20260930-01 两组原话 / root R-20261011-07
                    # 四组 / clash 节外批注 / wechat R-20261014-19 追问）：按序合并，
                    # 块间 "\n\n" 分隔——每块内部仍字节级原文，不拼接同行、不丢块。
                    cur["quote"] = cur["quote"] + "\n\n" + (verbatim or "")
                    cur["n_quotes"] += 1
                    cur["entry"].warnings.append(
                        f"条目含多个引用块（第 {cur['n_quotes']} 块在行 {i + 1}），"
                        "已按序合并（块间空行分隔），逐块字节级保留")
            elif fmt == "standard":
                # standard 格式滑落：引用块前没有 R- 头 ⇒ 按独立条目收录，
                # r_id/时间留空（逐字不丢、来源不伪造）
                e = _make_entry(
                    file=rel, line=i + 1, fmt="standard", r_id=None,
                    occurred_at=None, source="user-original",
                    context=section_title,
                    verbatim=verbatim or "",
                )
                e.warnings.append("无 R- 头的引用块（格式滑落），按独立条目收录，r_id/时间留空")
                entries.append(e)
                section_entries += 1
            elif fmt == "tridea" and entries:
                # tridea：条目闭合后的引用块位于非条目叙事区（AI 更正/批注，
                # tridea 实测 R-20260928-02 行 307「⚠️ 更正后的表述…」）——
                # 不是用户原话，来源分立：排除、不并入 verbatim、不入 context
                # 等任何字段，挂到被截断条目上显式告警
                entries[-1].warnings.append(
                    f"条目闭合后的引用块（行 {i + 1}）位于非条目叙事区"
                    "（AI 更正/批注），非用户原话——已排除不并入 verbatim（来源分立）")
            else:
                print(f"[warn] {os.path.basename(os.path.dirname(path))}:{i + 1} "
                      "节外的游离引用块被忽略", file=sys.stderr)
            i = nxt
            continue

        # ── standard 条目头 ─────────────────────────────────────────
        m = RE_STD_HEADER.match(line)
        if m:
            seen_structure = True
            close_cur(i)
            r_id, occurred_raw, source_raw = m.group(1), m.group(2), m.group(3)
            occurred, ocwarn = parse_occurred(occurred_raw)
            base, note, sraw, in_whitelist = parse_source(source_raw)
            e = _make_entry(
                file=rel, line=i + 1, fmt="standard", r_id=r_id,
                occurred_at=occurred, source=base, source_raw=sraw,
                context=section_title,
            )
            if ocwarn:
                e.warnings.append(ocwarn)
            if note:
                e.context = f"{section_title or ''}（{note}）".strip("｜ ")
                e.warnings.append(f"source 带括号注记，已并入 context：{note}")
            if not in_whitelist:
                e.warnings.append(
                    f"source={base!r} 不在 API 词表 {REQ_SOURCES}，apply 将跳过该条（dry-run 照列）")
                e.skip_reason = f"source 不在词表：{base}"
            cur = {"entry": e, "quote": None, "ctx_auto": True}
            i += 1
            continue

        # ── tridea 条目（内联粗体 / `## R-（标题）` / `## R- · 标题`）──
        m = RE_TRIDEA_INLINE.match(line) or RE_TRIDEA_HEADING.match(line) \
            or (RE_R_HEADING.match(line) if not RE_SECTION.match(line) else None)
        if m:
            seen_structure = True
            close_cur(i)
            r_id, title = m.group(1), m.group(2)
            own = m.group(3) if (m.re is RE_TRIDEA_INLINE and m.lastindex
                                 and m.lastindex >= 3) else ""
            e = _make_entry(
                file=rel, line=i + 1, fmt=fmt, r_id=r_id,
                occurred_at=None, source="user-original", context=title,
            )
            # 标记区：头行剩余文字 + 到首个引用块为止的后续行（不越过本条目）
            blob = marker_zone(i, own)
            if "选项" in blob:
                e.source = "user-confirmed-brief"
            else:
                e.source = "user-original"
            # 日期只认标记区的括号日期（`老板原话（2026-09-28）`）——
            # 引用正文里可能提到别的日期，宽匹配会拿错
            dm = RE_DATE_PAREN.search(blob)
            if dm:
                e.occurred_at = dm.group(1)
            elif section_date:
                e.occurred_at = section_date
            else:
                mymd = re.search(r"R-(20\d{2})(\d{2})(\d{2})-", r_id or "")
                if mymd:
                    # 台账编号规范 R-YYYYMMDD-NN（req-ledger skill §条目格式）：
                    # 从 r_id 日期段解码，非显式时间字段 ⇒ 显式标注
                    e.occurred_at = f"{mymd.group(1)}-{mymd.group(2)}-{mymd.group(3)}"
                    e.warnings.append("occurred_at 取自 r_id 日期段（解码值，非显式时间字段）")
                else:
                    e.warnings.append("occurred_at 无从解析（无标记日期/节日期/r_id 日期），留空")
            if "选项" not in blob and not re.search(r"原话", blob):
                e.warnings.append("无原话类型标记行 → source 默认 user-original（若实为 Lead 自报请人工复核）")
            cur = {"entry": e, "quote": None, "ctx_auto": True}
            i += 1
            continue

        # ── 节标题（clash：即条目；其他格式：只提供 section 上下文）──
        m = RE_SECTION.match(line)
        if m:
            seen_structure = True
            close_cur(i)
            if fmt == "standard" and section_title is not None and section_entries == 0:
                # standard 文件里上一节整节没有落任何条目（无 R- 头、无引用块）——
                # wechat 早期 `- **原话**：「…」` 内联式实测 14 节：显式落成 skip 条目，
                # 不静默（dry-run 逐条可见，apply 不导）。
                e = _make_entry(
                    file=rel, line=section_title_line or i + 1, fmt="standard",
                    r_id=None, occurred_at=section_date, source="user-original",
                    context=section_title,
                )
                e.skip_reason = ("节内无 R- 条目且无引用块（早期内联式 `- **原话**：` 记法"
                                 "不在卡面三格式内），本批不导入")
                e.warnings.append("内联式原话节，显式跳过（不静默）")
                entries.append(e)
            section_date, section_title = m.group(1), m.group(2)
            section_title_line = i + 1
            section_entries = 0
            if fmt == "clash":
                e = _make_entry(
                    file=rel, line=i + 1, fmt="clash", r_id=None,
                    occurred_at=section_date, source="user-original",
                    context=section_title,
                )
                cur = {"entry": e, "quote": None, "ctx_auto": True}
            i += 1
            continue

        # ── 非条目三级标题：条目边界 ─────────────────────────────────
        # - standard：root 实测「### 待回填：…」整节归档说明 → 注记
        # - tridea：条目内 ### 小节（tridea 实测 R-20260928-02「### 拆成四条…」）
        #   是 AI 叙事区而非用户原话区 → 同样作条目边界；其下引用块（AI 更正块）
        #   不再并入本条 verbatim（来源分立：排除并显式告警，不入任何字段）
        m3 = RE_NON_EMPTY_SECTION3.match(line)
        if m3 and fmt in ("standard", "tridea"):
            seen_structure = True
            close_cur(i)
            if fmt == "standard":
                notes.append(f"行 {i + 1} 的非条目三级标题「{m3.group(1)}」——归档说明类，不导入")
            i += 1
            continue

        # ── tridea 文件里的非条目 `##` 标题（tridea 实测「## 长期约束（…）」指针区，
        #    含一行畸形合并行）——显式注记，不静默 ─────────────────────
        if fmt == "tridea" and re.match(r"^##\s+\S", line) and not RE_SECTION.match(line):
            seen_structure = True
            close_cur(i)
            notes.append(f"行 {i + 1} 的非条目二级标题「{line.lstrip('#').strip()[:60]}」"
                         "——台账指针/约束区，不导入")
            i += 1
            continue

        # ── 上下文 / supersedes 行（standard 等 cur 打开时）──────────
        if cur is not None:
            mc = RE_CONTEXT_LINE.match(line)
            if mc:
                got = mc.group(1).strip()
                e = cur["entry"]
                if cur.get("ctx_auto"):
                    # 首条显式上下文行：
                    # - standard：取代节标题兜底（节标题是结构上下文，报告里可见）
                    # - tridea：标题是条目自身的摘要，保留、追加（不丢）
                    cur["ctx_auto"] = False
                    if fmt == "standard":
                        e.context = got or e.context
                    else:
                        e.context = f"{e.context}\n{got}" if e.context else got
                elif got:
                    # 一条头下多组「引用+上下文」（root R-20261011-07 实测 4 条）：
                    # 全部按序并入 context 字段，不丢、显式告警
                    e.context = (e.context or "") + "\n" + got
                    cur["n_ctx"] = cur.get("n_ctx", 1) + 1
                    e.warnings.append(
                        f"条目含第 {cur['n_ctx']} 条上下文行（行 {i + 1}），已按序并入 context")
                i += 1
                continue
            ms = RE_SUPERSEDES_LINE.match(line)
            if ms:
                raw = ms.group(1).strip()
                if raw and raw not in ("无", "（无）"):
                    target, sswarn = classify_supersedes(raw)
                    if cur["entry"].supersedes is None:
                        cur["entry"].supersedes = target or raw
                    elif target and target != cur["entry"].supersedes:
                        cur["entry"].warnings.append(
                            f"条目含第二条 supersedes 行（行 {i + 1}，{raw!r}），"
                            "与首条不同——保留首条，此处显式告警")
                    if sswarn:
                        cur["entry"].warnings.append(sswarn)
                i += 1
                continue

        i += 1

    # 文件收尾：先闭合打开条目，再做 standard 空节判定（顺序反了会把
    # 最后一条还开着的节误判成空节）
    close_cur(n)
    if fmt == "standard" and section_title is not None and section_entries == 0:
        e = _make_entry(
            file=rel, line=section_title_line or n, fmt="standard",
            r_id=None, occurred_at=section_date, source="user-original",
            context=section_title,
        )
        e.skip_reason = ("节内无 R- 条目且无引用块（早期内联式 `- **原话**：` 记法"
                         "不在卡面三格式内），本批不导入")
        e.warnings.append("内联式原话节，显式跳过（不静默）")
        entries.append(e)
    if preamble_quotes:
        notes.append(
            f"文件头说明块（{preamble_quotes} 行台账自己的话，首个条目/节之前）按文件头处理，不导入")

    # 同文件字节级去重：(r_id, verbatim哈希) 相同 → 只导第一条（告警，不静默）
    seen: dict[tuple[str, str], Entry] = {}
    for e in entries:
        if e.skip_reason:
            continue
        key = (e.r_id or "", e.sha)
        if key in seen:
            e.skip_reason = "同文件内字节级重复条目（同 r_id 同 verbatim），只保留首条"
            e.warnings.append(f"与 file 内条目（行 {seen[key].line}）字节级重复")
        else:
            seen[key] = e
    return fmt, entries, notes


# ---------------------------------------------------------------------------
# 项目映射 / API
# ---------------------------------------------------------------------------

def norm_path(p: str) -> str:
    return os.path.normpath(p).replace("\\", "/").rstrip("/").lower()


def fetch_projects(base_url: str) -> list[dict]:
    with httpx.Client(trust_env=False, timeout=10) as hc:
        r = hc.get(f"{base_url.rstrip('/')}/api/projects", params={"size": PAGE_SIZE_MAX})
        r.raise_for_status()
        data = r.json()
        return data.get("items", data if isinstance(data, list) else [])


def map_project(file_path: str, projects: list[dict]) -> dict | None:
    ws = norm_path(os.path.dirname(os.path.abspath(file_path)))
    for p in projects:
        rp = p.get("repo_path") or ""
        if rp and norm_path(rp) == ws:
            return p
    return None


def api(base_url: str, method: str, path: str, **kw):
    with httpx.Client(trust_env=False, timeout=30) as hc:
        r = hc.request(method, f"{base_url.rstrip('/')}{path}", **kw)
    return r


def fetch_existing_rids(base_url: str, pid: str) -> set[str]:
    """项目内已存在的 r_id 全集（分页游标取全，供取代链解析）。"""
    out: set[str] = set()
    after = 0
    while True:
        r = api(base_url, "GET", f"/api/projects/{pid}/requirements",
                params={"limit": PAGE_SIZE_MAX, "after_id": after})
        if r.status_code != 200:
            break
        d = r.json()
        for it in d.get("items", []):
            if it.get("r_id"):
                out.add(it["r_id"])
        nxt = d.get("next_after_id")
        if not nxt:
            break
        after = nxt
    return out


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="存量 REQUIREMENTS.md → tridea 需求台账导入器")
    ap.add_argument("files", nargs="+", help="REQUIREMENTS.md 路径（一个工作区一份）")
    ap.add_argument("--mode", choices=["dry-run", "apply"], required=True,
                    help="dry-run=只读解析对账；apply=走 API 导入（默认只对隔离实例）")
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL,
                    help=f"tridea 实例地址（默认 {DEFAULT_BASE_URL} 隔离实例形态）")
    ap.add_argument("--live", action="store_true",
                    help="apply 指向真实服务（:8010）时必须显式给出；会打印红色警告")
    ap.add_argument("--force", action="store_true",
                    help="apply：目标项目已有台账条目时仍强行导入（默认拒跑）")
    ap.add_argument("--by", default="agent:dsh-b-req-builder", help="actor（apply 用）")
    ap.add_argument("--json", action="store_true", help="机读输出")
    args = ap.parse_args()

    if args.mode == "apply" and REAL_SERVER_MARK in args.base_url and not args.live:
        print(f"error: apply 目标 {args.base_url} 是真实服务形态 —— 必须显式加 --live "
              f"（并确认你获得部署授权）。隔离实例请用 {DEFAULT_BASE_URL} 形态地址。", file=sys.stderr)
        return 2

    # ── 解析 ────────────────────────────────────────────────────────
    all_entries: list[Entry] = []
    fmt_report: dict[str, str] = {}
    file_notes: dict[str, list[str]] = {}
    for path in args.files:
        if not os.path.isfile(path):
            print(f"error: 文件不存在：{path}", file=sys.stderr)
            return 2
        fmt, entries, notes = parse_file(path)
        fmt_report[path] = fmt
        file_notes[path] = notes
        all_entries.extend(entries)

    # ── 映射（大小写/斜杠不敏感；键统一 abspath）──────────────────
    # 卡 02e4635e：实例不可达时必须 fail-loud——JSON 模式给 {"error":…} + exit 2
    # （不再裸 traceback；非 JSON 模式保持原样 raise）
    try:
        projects = fetch_projects(args.base_url)
    except httpx.HTTPError as exc:
        if args.json:
            print(json.dumps({"error": f"项目映射失败（GET /api/projects）：{exc}",
                              "mode": args.mode, "base_url": args.base_url},
                             ensure_ascii=False))
            return 2
        raise
    mapped: dict[str, dict | None] = {}
    unmapped: list[str] = []
    for path in args.files:
        p = map_project(path, projects)
        mapped[os.path.abspath(path)] = p
        if p is None:
            unmapped.append(os.path.abspath(path))

    importable = [e for e in all_entries if e.skip_reason is None]
    skipped = [e for e in all_entries if e.skip_reason is not None]
    warn_entries = [e for e in all_entries if e.warnings]

    # ── apply 前置判定（unmapped 文件绝不猜，显式跳过）────────────
    projects_to_apply: dict[str, list[Entry]] = {}
    for e in importable:
        p = mapped.get(e.file)
        if p is None:
            continue
        projects_to_apply.setdefault(p["id"], []).append(e)

    # ── 输出：逐条清单 ──────────────────────────────────────────────
    def entry_line(e: Entry) -> str:
        proj = mapped.get(e.file)
        pid = (proj or {}).get("id", "UNMAPPED")[:8]
        where = f"{os.path.basename(os.path.dirname(e.file))}/{os.path.basename(e.file)}:{e.line}"
        sup = f" supersedes={e.supersedes}" if e.supersedes else ""
        return (f"{where} [{e.fmt}] r_id={e.r_id or '-'} "
                f"occurred={e.occurred_at or '-'} source={e.source} sha={e.sha} "
                f"proj={pid} verbatim={len(e.verbatim)}字{sup}"
                + (f" ⚠ { '; '.join(e.warnings) }" if e.warnings else "")
                + (f" ✗SKIP: {e.skip_reason}" if e.skip_reason else ""))

    if args.json:
        report = {
            "mode": args.mode,
            "base_url": args.base_url,
            "files": {p: {"format": fmt_report[p],
                          "abspath": os.path.abspath(p),
                          "project": (mapped[os.path.abspath(p)] or {}).get("id"),
                          "project_name": (mapped[os.path.abspath(p)] or {}).get("name")}
                      for p in args.files},
            "unmapped": unmapped,
            "counts": {"parsed": len(all_entries), "importable": len(importable),
                       "skipped": len(skipped), "with_warnings": len(warn_entries),
                       "apply_projects": {pid: len(es) for pid, es in projects_to_apply.items()}},
            "entries": [{
                "file": e.file, "line": e.line, "fmt": e.fmt, "r_id": e.r_id,
                "occurred_at": e.occurred_at, "source": e.source,
                "context": e.context, "supersedes": e.supersedes,
                "sha": e.sha, "verbatim_chars": len(e.verbatim),
                "warnings": e.warnings, "skip_reason": e.skip_reason,
            } for e in all_entries],
            "file_notes": file_notes,
        }
        # 卡 02e4635e：--json+apply 必须执行与人类模式相同的 POST 循环——
        # JSON 打印移到循环之后，fail>0 或 mismatch>0 ⇒ exit 1（fail-loud）
        if args.mode == "apply":
            code, post_result, err = run_apply(args, unmapped, projects_to_apply, json_mode=True)
            if err:
                report["apply_error"] = err
            report["post_result"] = post_result
            print(json.dumps(report, ensure_ascii=False, indent=1))
            return code
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0

    for path in args.files:
        ap_ = os.path.abspath(path)
        p = mapped.get(ap_)
        tag = f"{os.path.basename(os.path.dirname(path))}/{os.path.basename(path)}"
        print(f"== {tag}  格式={fmt_report[path]}  项目={(p or {}).get('name') or 'UNMAPPED'}")
        for e in all_entries:
            if e.file == ap_:
                print("  " + entry_line(e))
        for note in file_notes.get(path, []):
            print(f"  [排除] {note}")
    print()
    print(f"base_url={args.base_url} mode={args.mode}")
    print(f"parsed={len(all_entries)} importable={len(importable)} skipped={len(skipped)} "
          f"with_warnings={len(warn_entries)}")
    print("per-file：")
    for path in args.files:
        ap_ = os.path.abspath(path)
        es = [e for e in all_entries if e.file == ap_]
        imp = [e for e in es if e.skip_reason is None]
        print(f"  {os.path.basename(os.path.dirname(path))}: parsed={len(es)} importable={len(imp)} "
              f"fmt={fmt_report[path]} proj={(mapped.get(ap_) or {}).get('name') or 'UNMAPPED'}")
    if unmapped:
        print("UNMAPPED（映射不上，绝不猜；apply 将跳过这些文件）：")
        for u in unmapped:
            print(f"  {u}")
    if warn_entries:
        print("warnings：")
        for e in warn_entries:
            for w in e.warnings:
                print(f"  {os.path.basename(os.path.dirname(e.file))}/{os.path.basename(e.file)}"
                      f":{e.line} {w}")

    # ── apply（人类模式；--json 分支在上方已走同一 run_apply）──────
    if args.mode != "apply":
        return 0
    code, _, _ = run_apply(args, unmapped, projects_to_apply, json_mode=False)
    return code


def run_apply(args, unmapped: list[str], projects_to_apply: dict[str, list[Entry]],
              json_mode: bool) -> tuple[int, dict | None, str | None]:
    """执行 apply：幂等防护 → POST 循环 → 读回验证。

    卡 02e4635e：POST 循环与人类模式**完全相同**（--json 曾提前 return 静默空转）；
    json_mode 只切换输出方式——人类模式逐字保留原打印，JSON 模式静默收集
    post_result（逐条 post_status + ok/fail + 各项目 roundtrip）。
    fail>0 或 mismatch>0 ⇒ exit 1；幂等拒跑 ⇒ exit 4；防护检查不可达 ⇒ exit 2。
    返回 (exit_code, post_result|None, err_msg)。
    """
    if REAL_SERVER_MARK in args.base_url:
        print("\033[31m*** 警告：apply 目标是真实服务（:8010）——本操作写入生产台账，"
              "必须已获得部署授权！***\033[0m", file=sys.stderr)

    if unmapped:
        print("apply 跳过 UNMAPPED 文件的条目（绝不猜项目）："
              + "；".join(os.path.basename(os.path.dirname(u)) for u in unmapped), file=sys.stderr)

    # 幂等防护：目标项目已有条目 ⇒ 拒跑（除非 --force）
    for pid, es in projects_to_apply.items():
        try:
            r = api(args.base_url, "GET", f"/api/projects/{pid}/requirements", params={"limit": 1})
        except httpx.HTTPError as exc:
            msg = f"幂等防护检查失败（GET /api/projects/{pid[:8]}）：{type(exc).__name__}: {exc}"
            if not json_mode:
                print(f"error: {msg}", file=sys.stderr)
            return 2, None, msg
        if r.status_code == 200 and r.json().get("total", 0) > 0 and not args.force:
            msg = (f"项目 {pid[:8]} 已有 {r.json()['total']} 条台账条目 —— 拒绝重复导入"
                   f"（确认要追加请加 --force）")
            if not json_mode:
                print(f"error: {msg}", file=sys.stderr)
            return 4, None, msg

    ok = fail = 0
    expected: dict[str, list[str]] = {}
    posts: list[dict] = []
    for pid, es in projects_to_apply.items():
        expected[pid] = []
        # 先取库内已有 r_id（fresh 库为空集）——取代链只链到「解析时已存在」的目标
        try:
            existing = fetch_existing_rids(args.base_url, pid) if not args.force else set()
        except httpx.HTTPError as exc:
            for e in es:
                fail += 1
                posts.append({"file": e.file, "line": e.line, "r_id": e.r_id, "sha": e.sha,
                              "project_id": pid,
                              "post_status": f"未发送（取库内 r_id 失败）：{type(exc).__name__}: {exc}"[:200]})
                if not json_mode:
                    print(f"error: POST 未执行 {os.path.basename(e.file)}:{e.line} → "
                          f"{type(exc).__name__}: {exc}", file=sys.stderr)
            continue
        for e in es:
            body: dict = {"verbatim": e.verbatim, "source": e.source, "by": args.by}
            if e.r_id:
                body["r_id"] = e.r_id
            if e.context:
                body["context"] = e.context
            if e.occurred_at:
                body["occurred_at"] = e.occurred_at
            # supersedes 只认显式纯 R-id，且目标必须已存在（本批先前已导或库内已有）；
            # 解析不到 → 显式告警 + 按 active 导入（绝不猜、不静默）
            sent_sup = False
            if e.supersedes and RE_PURE_RID.fullmatch(e.supersedes):
                if e.supersedes in existing or any(x.r_id == e.supersedes for x in es):
                    body["supersedes_r_id"] = e.supersedes
                    sent_sup = True
                else:
                    e.warnings.append(
                        f"supersedes 目标 {e.supersedes} 在本项目不存在，未建取代链（按 active 导入）")
            try:
                r = api(args.base_url, "POST", f"/api/projects/{pid}/requirements", json=body)
            except httpx.HTTPError as exc:
                fail += 1
                posts.append({"file": e.file, "line": e.line, "r_id": e.r_id, "sha": e.sha,
                              "project_id": pid,
                              "post_status": f"请求异常：{type(exc).__name__}: {exc}"[:200]})
                if not json_mode:
                    print(f"error: POST 异常 {os.path.basename(e.file)}:{e.line} → "
                          f"{type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            if r.status_code == 201:
                ok += 1
                expected[pid].append(e.sha)
                if e.r_id:
                    existing.add(e.r_id)
                posts.append({"file": e.file, "line": e.line, "r_id": e.r_id, "sha": e.sha,
                              "project_id": pid, "post_status": 201,
                              "supersedes_link": e.supersedes if sent_sup else None})
                if sent_sup and not json_mode:
                    print(f"  [链] {os.path.basename(e.file)}:{e.line} supersedes→{e.supersedes}")
            else:
                fail += 1
                posts.append({"file": e.file, "line": e.line, "r_id": e.r_id, "sha": e.sha,
                              "project_id": pid, "post_status": r.status_code,
                              "error": r.text[:200]})
                if not json_mode:
                    print(f"error: POST 失败 {os.path.basename(e.file)}:{e.line} → "
                          f"{r.status_code} {r.text[:200]}", file=sys.stderr)
    if not json_mode:
        print(f"apply：POST ok={ok} fail={fail}")

    # 读回验证：条目数 + 逐条 verbatim 哈希一致
    mismatch = 0
    roundtrips: list[dict] = []
    for pid, shas in expected.items():
        row: dict = {"project_id": pid, "expected": len(shas)}
        try:
            r = api(args.base_url, "GET", f"/api/projects/{pid}/requirements",
                    params={"limit": PAGE_SIZE_MAX})
        except httpx.HTTPError as exc:
            mismatch += 1
            row.update({"got": None, "match": False,
                        "error": f"{type(exc).__name__}: {exc}"[:200]})
            roundtrips.append(row)
            if not json_mode:
                print(f"error: 读回异常 {pid[:8]} → {type(exc).__name__}: {exc}", file=sys.stderr)
            continue
        if r.status_code != 200:
            mismatch += 1
            row.update({"got": None, "match": False,
                        "error": f"HTTP {r.status_code} {r.text[:160]}"})
            roundtrips.append(row)
            if not json_mode:
                print(f"error: 读回失败 {pid[:8]} → {r.status_code}", file=sys.stderr)
            continue
        items = r.json().get("items", [])
        got = [sha256_12(it["verbatim"]) for it in items]
        row["got"] = len(got)
        if got != shas:
            mismatch += 1
            row["match"] = False
            row["first_diff"] = next(
                (k for k, (a, b) in enumerate(zip(shas, got)) if a != b), "长度差")
            roundtrips.append(row)
            if not json_mode:
                print(f"error: 读回不一致 {pid[:8]}：期望 {len(shas)} 条 got {len(got)} 条；"
                      f"首个差异位 {row['first_diff']}", file=sys.stderr)
        else:
            row["match"] = True
            roundtrips.append(row)
            if not json_mode:
                print(f"roundtrip {pid[:8]}：{len(got)} 条 verbatim 哈希逐条一致 ✓")
    if not json_mode and fail == 0 and mismatch == 0:
        print("roundtrip：读回条目数与 verbatim 哈希逐条一致 ✓")
    post_result = {"ok": ok, "fail": fail, "mismatch": mismatch,
                   "posts": posts, "roundtrip": roundtrips}
    return (0 if fail == 0 and mismatch == 0 else 1), post_result, None


if __name__ == "__main__":
    sys.exit(main())
