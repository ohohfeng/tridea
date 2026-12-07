"""卡 6bcf4665：**actor 面的机械收口**（不再靠人工枚举）。

## 为什么需要这个文件

同一形态在本仓**已出现 6+ 次**：actor（身份）在 N 个写入入口里只挂了 M 处判据，
漏掉的那个口始终能被写脏值并原样落库。已逐个堵掉：
  by（tasks note/done/PATCH）· checked_by（done 凭据）· 领取者（claim）· source（建卡）·
  lineage actor（fork/revive/merge）· writer（insights 建卡）· X-Actor（项目写端点）·
  work claim/complete 的 by · agent acquire 的 name · spec_ingest 的 by · judged_by（纸条归属）

**E86 四轮独立复核，每轮都还能再找出一个。** 人工枚举**已证明不可靠** ⇒ 本文件把它机械化。

## 判据位置二义性（复核者提的关键约束）

判据可落在 **schema 层**（field_validator）或 **端点层**（_validate_* 辅助函数）。
只扫模型层会把"判据在端点层"的入口**假红**（`StepCreateBody.by` 就是），
只扫端点层会漏模型层 ⇒ **两者都要认，且每个入口必须被登记**。

## 分类规则（本文件的核心设计）

AST 分不出"这个 `name` 是身份还是项目名"，所以按**类的用途**分三类，各用不同规则：

  ① **出参/响应体**（`*Response` / `*Item` / `*List` / `*Result` 等）—— **不是入口**，跳过。
     它们只是把库里已有的值读出来（库里存什么就回什么），在这里加判据毫无意义。
  ② **入参/请求体**（其余）—— **必须是身份入口或显式豁免**。
     其中 `name` 字段要**再分**：`ProjectCreate.name` 是**项目名**（不是身份），
     `AgentAcquireBody.name` 才是身份 —— 这个区别 AST 判不出，故用**显式豁免名单**表达。
  ③ 豁免项必须写理由（卡面："不许留成沉默的半成品"）。

## 做不到的（如实声明，不是遗漏）

AST 判不出"该字段是否真的持久化到身份列"，也判不出"调用点是否覆盖了所有分支"。
所以豁免名单是**人工维护**的；本文件的机械价值在于：**新增入参身份字段时一定变红**，
逼人来做一次显式决定（登记 or 豁免+理由）。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
APP = BACKEND_ROOT / "app"
sys.path.insert(0, str(BACKEND_ROOT))

JUDGE_FUNCS = {
    "actor_name_error",          # 唯一实现（schemas/insight.py）
    "is_valid_actor",            # 上面的布尔包装
    "_check_actor",              # value-error 包装（各写入体共用）
    "actor_or_env_name_error",   # 领取通道的宽值域（含 env:<machine>）
}

# 出参/响应体的类名后缀 —— 这些是**读**模型，不是入口
OUTPUT_CLASS_SUFFIXES = ("Response", "Item", "List", "Result", "Skipped")

# ── 登记表：**入参身份入口 → (判据落在哪层, 判据模块, 说明)** ─────────────
ACTOR_SURFACE: dict[str, tuple[str, str, str]] = {
    "app/schemas/insight.py:InsightCreate.writer": ("schema", "app/schemas/insight.py", "建议卡建卡的身份通道"),
    "app/schemas/insight.py:InsightAdoptBody.by": ("schema", "app/schemas/insight.py", "采纳/忽略/修订三体的 by"),
    "app/schemas/insight.py:InsightDismissBody.by": ("schema", "app/schemas/insight.py", "同上"),
    "app/schemas/insight.py:InsightReviseBody.by": ("schema", "app/schemas/insight.py", "同上"),
    "app/schemas/work.py:WorkClaimBody.by": ("schema", "app/schemas/insight.py", "work 领取者（写 lease_by + 参与 CAS）"),
    "app/schemas/work.py:WorkCompleteBody.by": ("schema", "app/schemas/insight.py", "work 完成者（与 lease_by 做 CAS 匹配）"),
    "app/schemas/work.py:AgentAcquireBody.name": ("schema", "app/schemas/insight.py", "writer lease 的 holder（注释自称 agent:<name>|human）"),
    "app/schemas/note.py:NoteJudgeBody.by": ("schema", "app/schemas/insight.py", "纸条归属批量请求的 by"),
    "app/schemas/task.py:TaskCreate.source": ("schema", "app/schemas/insight.py", "建卡端点的身份通道（只校验 agent: 形态）"),
    "app/api/spec_ingest.py:SpecIngestBody.by": ("schema", "app/api/spec_ingest.py", "spec ingest 身份（2026-09-26 收紧）"),
    "app/schemas/task.py:TaskUpdate.by": ("endpoint", "app/api/tasks.py", "PATCH tasks 的 by：判据在端点层（保错误形态为字符串）"),
    "app/schemas/note.py:NoteUpdate.judged_by": ("endpoint", "app/api/note.py", "纸条归属署名（PATCH 路径）"),
    "app/schemas/lineage.py:LineageActionBody.actor": ("endpoint", "app/api/lineage.py", "谱系 fork/revive/merge 的 actor"),
    "app/schemas/task.py:StepStatusUpdate.by": ("endpoint", "app/api/tasks_ext.py", "步骤状态变更的 by：判据在 _resolve_write_actor"),
    "app/schemas/task.py:StepCreateBody.by": ("endpoint", "app/api/tasks_ext.py", "建步骤的 by：判据在 _resolve_write_actor"),
    # 卡 40175b4c：req-ledger 两个写体的 by（判据复用 schemas.insight._check_actor）
    "app/schemas/requirement.py:RequirementCreate.by": ("schema", "app/schemas/insight.py", "req-ledger 追加的身份通道（缺/空白/非法 422）"),
    "app/schemas/requirement.py:RequirementStatusUpdate.by": ("schema", "app/schemas/insight.py", "req-ledger status 唯一可变端点的身份通道"),
}

# ── **有意不校验 / 不是身份** 的入参字段：必须登记 + 写理由 ──────────────
INTENTIONAL_EXEMPTIONS: dict[str, str] = {
    "app/schemas/project.py:ProjectCreate.name": "项目**名字**，不是身份（人员/agent 标识）",
    "app/schemas/project.py:ProjectUpdate.name": "同上：项目名字，不是身份标识",
    "app/schemas/note.py:NoteCreate.author": "纸条作者是**自由文本署名**（历史口径，非 actor 判据面）",
    "app/schemas/task.py:TaskCreate.done_by": "**建卡已显式 422**（P0 卡 52f87783 / F-01：完成凭据只属于 "
    "POST /tasks/{id}/done）⇒ 它不再是可用的入参面，也就谈不上进 activity.actor",
    "app/schemas/task.py:TaskUpdate.done_by": "同上：只进 tasks 的数据列，属[数据列是否该校验]这个另一个问题",
    "app/schemas/work.py:AgentReleaseBody.name": "释放租约是纯查询语义：实测脏值返回 200 且 released=false、**不落库**",
    "app/schemas/note.py:NoteUpdate.author": "纸条 author 是自由文本署名（历史口径，不在 actor 判据面）",
    "app/schemas/task.py:TaskUpdate.source": "PATCH 的 source 是[来源标记]数据列；它**不写 activity.actor**"
    "（actor 走 by，已登记）—— 与 PATCH by 的区别已在 tasks.py 注释里写明",
    # 卡 40175b4c：req-ledger 的 source 是**来源类型枚举**（user-original | ai-suggestion+user-approved
    # | user-confirmed-brief，白名单 422），不是 actor —— 身份走同体的 by（已登记 ACTOR_SURFACE）。
    "app/schemas/requirement.py:RequirementCreate.source": "台账条目的来源类型枚举，不是身份；身份通道是同体的 by",
}

IDENTITY_FIELD_NAMES = {"by", "writer", "actor", "name", "judged_by", "checked_by", "source", "done_by", "author"}


def _is_output_class(class_name: str) -> bool:
    return class_name.endswith(OUTPUT_CLASS_SUFFIXES)


def _iter_schema_identity_fields():
    """AST 扫 app/schemas/*.py → 产出 (相对路径, ClassName, field, 是否出参类)。"""
    for py in sorted((APP / "schemas").glob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        rel = py.relative_to(BACKEND_ROOT).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    nm = stmt.target.id
                    if nm in IDENTITY_FIELD_NAMES:
                        yield rel, node.name, nm, _is_output_class(node.name)


def _module_calls_judge(rel_path: str) -> bool:
    """该模块是否**真的调用**了统一判据（不只看 import —— 只看 import 会被空引用骗过）。"""
    py = BACKEND_ROOT / rel_path
    tree = ast.parse(py.read_text(encoding="utf-8"))
    called = {
        n.func.id
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in JUDGE_FUNCS
    }
    return bool(called)


def test_every_input_identity_field_is_registered_or_exempt():
    """**核心守卫**：每个**入参**身份形字段都必须登记或显式豁免（出参类跳过）。"""
    unregistered = []
    for rel, cls, field, is_out in _iter_schema_identity_fields():
        if is_out:
            continue
        key = f"{rel}:{cls}.{field}"
        if key in ACTOR_SURFACE or key in INTENTIONAL_EXEMPTIONS:
            continue
        unregistered.append(key)
    assert not unregistered, (
        "发现未登记的身份形**入参**字段（新增身份入口必须登记到 ACTOR_SURFACE 或 INTENTIONAL_EXEMPTIONS）：\n  "
        + "\n  ".join(sorted(unregistered))
    )


def test_registry_has_no_ghosts():
    """登记表**不得留幽灵**：登记了但代码里已没有 ⇒ 红（否则登记表会烂掉）。"""
    live = {f"{rel}:{cls}.{field}"
            for rel, cls, field, _out in _iter_schema_identity_fields()}
    ghosts = [k for k in list(ACTOR_SURFACE) + list(INTENTIONAL_EXEMPTIONS)
              if k.split(":")[0].startswith("app/schemas/") and k not in live]
    assert not ghosts, "登记表里有已不存在的入口（幽灵条目）：\n  " + "\n  ".join(sorted(ghosts))


def test_every_registered_entry_really_calls_the_shared_judge():
    """每个登记项的**判据模块**必须真的调用统一判据（写注释不算）。"""
    bad = []
    for key, (_where, judge_module, _why) in ACTOR_SURFACE.items():
        if not _module_calls_judge(judge_module):
            bad.append(f"{key} → 声称判据在 {judge_module}，但该模块没有调用统一判据")
    assert not bad, "\n  ".join(bad)


def test_judge_has_a_single_source():
    """统一判据只能有**一个实现**（多份正则正是漏口的源头）。"""
    src = (APP / "schemas" / "insight.py").read_text(encoding="utf-8")
    assert "def actor_name_error" in src, "唯一实现不见了"
    offenders = []
    for py in APP.rglob("*.py"):
        if py.parent.name == "schemas" and py.name == "insight.py":
            continue
        if "def actor_name_error" in py.read_text(encoding="utf-8"):
            offenders.append(str(py.relative_to(BACKEND_ROOT)))
    assert not offenders, f"判据被重复定义（必须单一来源）：{offenders}"


def test_exemptions_carry_a_reason():
    """豁免项必须写理由（卡面："不许留成沉默的半成品"）。"""
    for key, reason in INTENTIONAL_EXEMPTIONS.items():
        assert reason and len(reason.strip()) >= 10, f"{key} 的豁免理由太短，等于没写"


def test_scanner_is_not_vacuous():
    """**负向对照**：证明扫描器真的在扫（不是恒真）。"""
    found = list(_iter_schema_identity_fields())
    assert len(found) >= 10, f"扫到的身份形字段太少（{len(found)}）—— 扫描器可能坏了"
    assert any(f == "writer" for _r, _c, f, _o in found), "连 writer 都没扫到"
    src = "class TmpBody(BaseModel):\n    writer: str\n\nclass TmpResponse(BaseModel):\n    writer: str\n"
    tree = ast.parse(src)
    got = [(n.name, s.target.id, _is_output_class(n.name))
           for n in ast.walk(tree) if isinstance(n, ast.ClassDef)
           for s in n.body if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)
           if s.target.id in IDENTITY_FIELD_NAMES]
    assert got == [("TmpBody", "writer", False), ("TmpResponse", "writer", True)], got
