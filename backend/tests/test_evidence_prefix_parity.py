"""evidence 前缀约定的跨端 parity 守卫（W5b，卡 0ad57557 / 审计 F-10）。

**真源（唯一）**：backend/app/services/evidence_prefixes.py 的 EVIDENCE_PREFIXES（叶子模块）。
**消费端（实施后实际存在的点位，grep 可复现）**：
  ① 后端分组 app/api/tasks_ext.py: EVIDENCE_PREFIXES（**import 转出**，不许再写字面量）
  ② CLI 本地校验 app/cli.py: CHECK_EVIDENCE_PREFIXES（派生）
  ③ CLI 分组顺序 app/cli.py: EVIDENCE_PREFIX_ORDER（派生 + other 兜底组）
  ④ 前端常量 frontend/src/pages/TasksPage.tsx: EVIDENCE_PREFIXES
  ⑤ 前端分组键 TasksPage.tsx: EVIDENCE_GROUP_KEYS（**由常量派生**，不再有第二份字面量）

为什么不是只比几处**值**：单点改动是**静默**的 ——
  · CLI 分组整条不显示（表头按 raw 计数、展示按本地表取值 ⇒ 数目自相矛盾、exit=0 零信号）
  · 前端分组键 undefined ⇒ groups[prefix].push 抛 TypeError ⇒ 整张卡面崩
所以判据落在**源码**上：字面量普查（全 backend/app 只许 1 处 = 真源）+ 派生形状断言。

**负向判据（计划书 v4 §六②）**：_audit() 是纯函数；MUTATIONS 对**每个实际点位**逐点变异
（**只在内存里换文本 / 换模块属性，绝不写回源文件**）并断言 _audit() 必须报错、且报错文本
指到该点位。正向对照 = test_audit_green_on_current_tree。

⚠️ 历史教训（这条测试为什么长这样）：上一版 parity 只守 3 处值，Reviewer 用变异式双向对照
实测证明「注入一处前缀改动 ⇒ 变红」对**真正零覆盖的两个点位恒真（仍绿）** —— 一条对目标点位
从不生效的防线，比没有防线更危险。故此处把「变异必须变红」本身写成参数化用例。
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
sys.path.insert(0, str(BACKEND_ROOT))

from app import cli as cli_module  # noqa: E402
from app.api import tasks_ext as tasks_ext_module  # noqa: E402
from app.services.evidence_prefixes import EVIDENCE_OTHER_GROUP, EVIDENCE_PREFIXES  # noqa: E402

LEAF = BACKEND_ROOT / "app" / "services" / "evidence_prefixes.py"
TASKS_EXT = BACKEND_ROOT / "app" / "api" / "tasks_ext.py"
CLI = BACKEND_ROOT / "app" / "cli.py"
TSX = REPO_ROOT / "frontend" / "src" / "pages" / "TasksPage.tsx"

#: 冻结契约值（改它 = 改契约：必须显式改这里并同步三端 + 前端标签表）
#: `issue` 是 2026-10-20 加的（候选 G M1：issue 跟踪卡的 source/evidence 引用前缀）。
#: 它是**第二个被消费的前缀** —— 第一个是 `note`（T-44 消费闭环），
#: 所以 parity 判据从"三端一致"扩到"三端一致 + 两个有消费方的前缀都在表里"。
FROZEN = ("note", "issue", "doc", "commit", "file")
#: 必须有**消费方**（不只是被列在表里）的前缀 —— 空表 = 约定没人执行，等于没有。
CONSUMED_PREFIXES = ("note", "issue")
OTHER = "other"

#: 后端源码里的**前缀字面量**（五元组；带不带 other 都算）
_TUPLE_LITERAL = re.compile(r'\(\s*["\']note["\']\s*,\s*["\']issue["\']\s*,\s*["\']doc["\']\s*,\s*["\']commit["\']\s*,\s*["\']file["\']')
_LEAF_ASSIGN = re.compile(r'^EVIDENCE_PREFIXES(?:\s*:\s*[^=]+)?\s*=\s*\(([^)]*)\)', re.M)
_TSX_CONST = re.compile(r"const EVIDENCE_PREFIXES = \[([^\]]*)\]")
_TSX_GROUPS = re.compile(r"const EVIDENCE_GROUP_KEYS = \[([^\]]*)\]")
_TSX_FN = re.compile(r"function groupEvidence\([^)]*\)\s*\{(.*?)\n\}", re.S)

_QUOTED = re.compile(r'["\']([^"\']+)["\']')


def _rel(p: Path) -> str:
    return str(p.relative_to(REPO_ROOT)).replace("\\", "/")


def _read(p: Path, overrides) -> str:
    """读文件；overrides 里给了替身文本就用替身（**只在内存里**，不落盘）。"""
    if overrides and p in overrides:
        return overrides[p]
    return p.read_text(encoding="utf-8")


def _audit(*, overrides=None, runtime=None) -> list[str]:
    """对当前仓做 parity 审计，返回问题清单（空 = 一致）。

    - overrides: {Path: 替换后的文件文本} —— 负向用例用，**绝不写回源文件**
    - runtime:   {键: 替身值} —— 在内存里变异运行时常量（backend / cli_order / cli_check）
    """
    problems: list[str] = []
    rt = runtime or {}

    m = _LEAF_ASSIGN.search(_read(LEAF, overrides))
    if not m:
        problems.append(f"{_rel(LEAF)}: 找不到 EVIDENCE_PREFIXES = (...) 字面量")
        leaf: tuple = ()
    else:
        leaf = tuple(_QUOTED.findall(m.group(1)))

    backend = tuple(rt.get("backend", tasks_ext_module.EVIDENCE_PREFIXES))
    cli_order = tuple(rt.get("cli_order", cli_module.EVIDENCE_PREFIX_ORDER))
    cli_check = tuple(rt.get("cli_check", cli_module.CHECK_EVIDENCE_PREFIXES))

    tsx = _read(TSX, overrides)
    mc = _TSX_CONST.search(tsx)
    frontend = tuple(_QUOTED.findall(mc.group(1))) if mc else None
    mg = _TSX_GROUPS.search(tsx)
    groups_expr = mg.group(1) if mg else None
    mf = _TSX_FN.search(tsx)
    fn_body = mf.group(1) if mf else None

    # ① 真源本身
    if leaf and leaf != FROZEN:
        problems.append(
            f"真源被改动：{_rel(LEAF)} 的 EVIDENCE_PREFIXES={leaf}，冻结值={FROZEN}"
            "（改契约就要显式改 FROZEN 并同步三端）")
    # ② 后端（import 转出）
    if leaf and backend != leaf:
        problems.append(f"后端 EVIDENCE_PREFIXES != 真源：{backend} vs {leaf}")
    # ③④ CLI 两个常量（派生）
    if leaf and cli_check != leaf:
        problems.append(f"CLI CHECK_EVIDENCE_PREFIXES != 真源：{cli_check} vs {leaf}")
    if leaf and cli_order != leaf + (OTHER,):
        problems.append(
            f"CLI EVIDENCE_PREFIX_ORDER != 真源+other：{cli_order} vs {leaf + (OTHER,)}")
    # ⑤ 前端常量
    if frontend is None:
        problems.append("TasksPage.tsx 里找不到 const EVIDENCE_PREFIXES = [...] 常量")
    elif leaf and frontend != leaf:
        problems.append(f"前端常量 != 真源：{frontend} vs {leaf}")
    # ⑥ 前端分组键必须**由常量派生**（写死第二份 == 崩卡面的根因）
    if groups_expr is None:
        problems.append("TasksPage.tsx 里找不到 const EVIDENCE_GROUP_KEYS = [...]")
    else:
        norm = [p.strip().replace('"', "'") for p in groups_expr.split(",")]
        if norm != ["...EVIDENCE_PREFIXES", "'other'"]:
            problems.append(
                f"前端分组键不是由常量派生的形状：EVIDENCE_GROUP_KEYS = [{groups_expr}]"
                "（期望 [...EVIDENCE_PREFIXES, 'other'] —— 写死第二份就会漏改即崩）")
    if fn_body is None:
        problems.append("TasksPage.tsx 里找不到 groupEvidence 函数体")
    else:
        if "EVIDENCE_GROUP_KEYS" not in fn_body:
            problems.append("groupEvidence 没有用 EVIDENCE_GROUP_KEYS 建分组（可能又写死了字面量）")
        for p in FROZEN + (OTHER,):
            if re.search(r"\b" + p + r"\s*:\s*\[\s*\]", fn_body):
                problems.append(
                    f"groupEvidence 里又出现硬编码分组键 {p!r}: []（改一处漏一处的老路）")

    # ⑦ 字面量普查：整个 backend/app 只许 1 处（= 真源）
    sites: list[tuple[Path, int, str]] = []
    for path in sorted((BACKEND_ROOT / "app").rglob("*.py")):
        for i, line in enumerate(_read(path, overrides).splitlines(), 1):
            if _TUPLE_LITERAL.search(line):
                sites.append((path, i, line.strip()))
    if len(sites) != 1:
        problems.append(
            "backend/app 里的前缀字面量应为**恰好 1 处**（真源），实际 "
            f"{len(sites)} 处：{[( _rel(p), i, s) for p, i, s in sites]}")
    elif sites[0][0] != LEAF:
        problems.append(f"唯一的那处字面量不在真源文件里：{(_rel(sites[0][0]), sites[0][1])}")
    for path, label in ((TASKS_EXT, "tasks_ext.py"), (CLI, "cli.py")):
        if _TUPLE_LITERAL.search(_read(path, overrides)):
            problems.append(f"{label} 里又出现了前缀字面量（应当从真源 import / 派生）")
    return problems


# ---------------------------------------------------------------------------
# 正向对照
# ---------------------------------------------------------------------------

def test_audit_green_on_current_tree():
    assert _audit() == [], "\n".join(_audit())


def test_runtime_values_equal_source_truth():
    """源码文本说的 == 实际 import 到的（文本层不许与现实脱节）。"""
    assert tuple(EVIDENCE_PREFIXES) == FROZEN
    assert tuple(tasks_ext_module.EVIDENCE_PREFIXES) == FROZEN      # 转出仍在
    assert tuple(cli_module.CHECK_EVIDENCE_PREFIXES) == FROZEN
    assert tuple(cli_module.EVIDENCE_PREFIX_ORDER) == FROZEN + (OTHER,)
    assert EVIDENCE_OTHER_GROUP == OTHER


def test_frontend_label_table_covers_every_prefix():
    m = re.search(r"const EVIDENCE_LABEL[^=]*=\s*\{([^}]*)\}", TSX.read_text(encoding="utf-8"))
    assert m, "TasksPage.tsx 里找不到 EVIDENCE_LABEL 标签表"
    keys = set(re.findall(r"(\w+)\s*:", m.group(1)))
    missing = sorted((set(FROZEN) | {OTHER}) - keys)
    assert not missing, f"前端标签表缺前缀：{missing}（新增前缀必须同时给中文标签）"


def test_every_prefix_in_the_table_is_consumed_somewhere():
    """前缀表不许有"列了但没人执行"的成员（约定无人执行 = 假契约）。

    判据落在**源码文本**上（可 grep 复现）：
      · `note:`  → `_note_refs_in` / `extract_note_refs`（T-44 消费闭环）认它；
      · `issue:` → `_issue_source_form`（source 形态契约）+ `source_prefix` 读面认它。
    只断言"在表里"是不够的：那正是本次要修的洞 —— `issue` 在前端标签表之外静默漂移过
    （分组键 undefined ⇒ push TypeError），而表里多一个没人认的前缀同样没有任何信号。
    """
    problems: list[str] = []
    leaf_src = LEAF.read_text(encoding="utf-8")
    task_schema = (BACKEND_ROOT / "app" / "schemas" / "task.py").read_text(encoding="utf-8")
    tasks_api = (BACKEND_ROOT / "app" / "api" / "tasks.py").read_text(encoding="utf-8")
    lifecycle = (BACKEND_ROOT / "app" / "services" / "note_lifecycle.py").read_text(encoding="utf-8")
    if '("note", "issue", "doc", "commit", "file")' not in leaf_src:
        problems.append("真源里找不到 note/issue/doc/commit/file 五元组（契约变了？）")
    for p in CONSUMED_PREFIXES:
        if f'"{p}"' not in leaf_src:
            problems.append(f"前缀 {p!r} 不在真源表里 ⇒ 消费方会拿到未登记前缀")
    if "_issue_source_form" not in task_schema and "ISSUE_SOURCE_PREFIX" not in task_schema:
        problems.append("schemas/task.py 里找不到 issue source 形态校验 ⇒ issue: 仍是零校验纯字符串")
    if "source_prefix" not in tasks_api:
        problems.append("api/tasks.py 里没有 source_prefix 读面 ⇒ 前缀表没有读面支撑")
    if "note:" not in lifecycle:
        problems.append("note_lifecycle.py 里没有 note: 前缀 ⇒ note 的消费闭环判据漂走了")
    assert not problems, "\n".join(problems)


# ---------------------------------------------------------------------------
# 依赖纪律：叶子模块不许把 Web 框架拖进 CLI 启动路径
# ---------------------------------------------------------------------------

def _modules_after_import(module: str) -> dict:
    """**同一条测量方式**：子进程 import 指定模块后，看 fastapi / sqlalchemy 在不在 sys.modules。

    抽成函数是为了让「叶子模块不拖 Web 框架」与它的**负向对照**用完全相同的探针 ——
    否则两条断言测的可能是两件事。
    """
    code = ("import sys, importlib;"
            "importlib.import_module(%r);"
            "print('fastapi', 'fastapi' in sys.modules);"
            "print('sqlalchemy', 'sqlalchemy' in sys.modules)" % module)
    proc = subprocess.run([sys.executable, "-c", code], cwd=BACKEND_ROOT,
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (module, proc.stderr)
    return {"fastapi": "fastapi True" in proc.stdout,
            "sqlalchemy": "sqlalchemy True" in proc.stdout,
            "raw": proc.stdout}


def test_leaf_module_pulls_no_web_framework():
    r = _modules_after_import("app.services.evidence_prefixes")
    assert r["fastapi"] is False and r["sqlalchemy"] is False, r["raw"]


def test_guard_has_discriminating_power():
    """负向对照：同一探针在**会**拖 Web 框架的模块上必须报 True。

    为什么非有不可（Reviewer N4④）：只断言「叶子模块不拖 Web 框架」时，若叶子模块哪天被删、
    或 import 路径变成 no-op，那条断言会**照样通过** —— 一个永远不会失败的检查比没有检查更危险。
    这里用完全相同的测量方式在 app.api.tasks_ext 上证明：探针**测得出 True**。
    """
    r = _modules_after_import("app.api.tasks_ext")
    assert r["fastapi"] is True, r["raw"]
    assert r["sqlalchemy"] is True, r["raw"]


def test_cli_still_starts_without_the_web_stack():
    """叶子模块若拖进 FastAPI/SQLAlchemy，第一个受害者是 CLI 启动路径 ⇒ 真入口子进程跑一次。"""
    proc = subprocess.run(
        [sys.executable, str(BACKEND_ROOT / "tridea.py"), "--help"],
        cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "usage:" in proc.stdout, proc.stdout


# ---------------------------------------------------------------------------
# 负向判据：逐点变异 ⇒ 必须报错（只改内存，不动源文件）
# ---------------------------------------------------------------------------

def _sub_once(text: str, old: str, new: str) -> str:
    assert old in text, f"变异基准串没找到（源码已变，请同步本用例）：{old!r}"
    return text.replace(old, new, 1)


def _m_leaf_add():
    src = LEAF.read_text(encoding="utf-8")
    return dict(overrides={LEAF: _sub_once(src, '("note", "issue", "doc", "commit", "file")',
                                           '("note", "issue", "doc", "commit", "file", "combo")')})


def _m_leaf_typo():
    src = LEAF.read_text(encoding="utf-8")
    return dict(overrides={LEAF: _sub_once(src, '"doc"', '"docx"')})


def _m_cli_order_runtime():
    return dict(runtime={"cli_order": FROZEN + (OTHER, "combo")})


def _m_cli_check_runtime():
    return dict(runtime={"cli_check": FROZEN + ("combo",)})


def _m_backend_runtime():
    return dict(runtime={"backend": FROZEN + ("combo",)})


def _m_tsx_const_add():
    src = TSX.read_text(encoding="utf-8")
    return dict(overrides={TSX: _sub_once(
        src, "const EVIDENCE_PREFIXES = ['note', 'issue', 'doc', 'commit', 'file'] as const",
        "const EVIDENCE_PREFIXES = ['note', 'issue', 'doc', 'commit', 'file', 'combo'] as const")})


def _m_tsx_groups_hardcode():
    src = TSX.read_text(encoding="utf-8")
    return dict(overrides={TSX: _sub_once(
        src, "const EVIDENCE_GROUP_KEYS = [...EVIDENCE_PREFIXES, 'other']",
        "const EVIDENCE_GROUP_KEYS = ['note', 'issue', 'doc', 'commit', 'file', 'other']")})


def _m_tsx_fn_hardcode():
    src = TSX.read_text(encoding="utf-8")
    return dict(overrides={TSX: _sub_once(
        src, "EVIDENCE_GROUP_KEYS.map((p) => [p, [] as string[]] as const),",
        "{ note: [], issue: [], doc: [], commit: [], file: [], other: [] },")})


def _m_cli_literal():
    src = CLI.read_text(encoding="utf-8")
    return dict(overrides={CLI: src + '\nCHECK_EVIDENCE_PREFIXES_LEGACY = ("note", "issue", "doc", "commit", "file")\n'})


def _m_tasksext_literal():
    src = TASKS_EXT.read_text(encoding="utf-8")
    return dict(overrides={TASKS_EXT: src + '\nLEGACY_EVIDENCE_PREFIXES = ("note", "issue", "doc", "commit", "file")\n'})


#: (用例 id, 变异构造器, 期望在报错文本里出现的子串 —— 证明"红"红在该点位)
MUTATIONS = [
    ("MUT-1-真源多一个前缀", _m_leaf_add, "真源被改动"),
    ("MUT-2-真源改一个字符", _m_leaf_typo, "真源被改动"),
    ("MUT-3-CLI顺序表漂移", _m_cli_order_runtime, "EVIDENCE_PREFIX_ORDER"),
    ("MUT-4-CLI校验表漂移", _m_cli_check_runtime, "CHECK_EVIDENCE_PREFIXES"),
    ("MUT-5-后端表漂移", _m_backend_runtime, "后端 EVIDENCE_PREFIXES"),
    ("MUT-6-前端常量加一项", _m_tsx_const_add, "前端常量"),
    ("MUT-7-前端分组键退回硬编码", _m_tsx_groups_hardcode, "派生的形状"),
    ("MUT-8-groupEvidence 又写死分组键", _m_tsx_fn_hardcode, "硬编码分组键"),
    ("MUT-9-cli.py 又写死字面量", _m_cli_literal, "又出现了前缀字面量"),
    ("MUT-10-tasks_ext.py 又写死字面量", _m_tasksext_literal, "又出现了前缀字面量"),
]


@pytest.mark.parametrize("name,build,expect", MUTATIONS, ids=[m[0] for m in MUTATIONS])
def test_audit_reports_red_for_each_mutated_point(name, build, expect):
    problems = _audit(**build())
    assert problems, f"{name}: 变异了却仍然全绿 —— 这条防线对该点位不生效"
    joined = "\n".join(problems)
    assert expect in joined, f"{name}: 报错了但没指到该点位（缺 {expect!r}）\n实际：\n{joined}"


def test_mutations_do_not_touch_the_working_tree():
    """变异必须只在内存里：跑完一圈后源文件字节级未变。"""
    before = {p: p.read_bytes() for p in (LEAF, TASKS_EXT, CLI, TSX)}
    for _, build, _ in MUTATIONS:
        _audit(**build())
    after = {p: p.read_bytes() for p in (LEAF, TASKS_EXT, CLI, TSX)}
    assert before == after, "变异写回了源文件（必须只在内存/临时副本里改）"
    assert _audit() == []
