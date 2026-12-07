#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""537c409b：挂件三处写交互（createNote / createTask / doneTask）的**契约机械守卫**。

## 为什么要有这个守卫（卡面 + 今天亲历）
挂件是**独立工程**（自己的 package.json，不 import 主界面源码），它的三处写请求
（`widget/src/api.ts` 的 `createNote` / `createTask` / `doneTask`）此前**零测试覆盖**
（`grep widget backend/tests/` 只命中 CHECK_METHODS 常量守卫）。

失败形态是本仓最熟的那种「**改了 A 忘了 B**」：E42 已给 `TaskCreate` 加 `extra=forbid`；
**若哪天给 `NoteCreate` 也加**，挂件的 `createNote` 会 422 而**没有任何测试会变红**。
（实测：`NoteCreate` 现在确实**没有** `extra=forbid` ⇒ 这个风险是真实的，不是假想。）

## 判据（三条，都机械可核）
1. **字段集对齐**：挂件实际发送的请求体字段 ⊆ 后端 schema 的字段集（且后端 schema 的
   **必填字段**必须都被挂件提供）—— 防止「挂件发了后端不认的字段」与「后端加了必填项而挂件没跟」
2. **extra 策略联动**：对每个端点断言「后端是否禁未知字段」与「挂件发的字段是否全部在 schema 内」
   一致 —— 后端一旦 `extra=forbid`，挂件多发一个字段就必须红
3. **常量副本不漂移**：挂件 `CHECK_METHODS` 与后端 `constants.CHECK_METHODS` **集合全等**
   （沿用 `test_check_methods_parity.py` 的手法；那份已有守卫只覆盖主界面与 cli，
   本文件补上**挂件**这一份独立副本）

## 手法来源
照 `test_check_methods_parity.py` / `test_evidence_prefix_parity.py` 的既有范式：
目录扫描 + 集合全等 + 范围说明（把「有几处副本」写清楚，避免只守一半）。
"""
from __future__ import annotations

import re
from pathlib import Path

from app.api.tasks_ext import TaskDoneBody
from app.constants import CHECK_METHODS
from app.schemas.note import NoteCreate
from app.schemas.task import TaskCreate

REPO_ROOT = Path(__file__).resolve().parents[2]
WIDGET_API = REPO_ROOT / "widget" / "src" / "api.ts"


def _widget_src() -> str:
    assert WIDGET_API.exists(), f"找不到挂件 api：{WIDGET_API}"
    return WIDGET_API.read_text(encoding="utf-8")


def _fn_segment(src: str, fn_name: str, span: int = 1400) -> str:
    i = src.find(f"export const {fn_name}")
    assert i >= 0, f"挂件 api.ts 里找不到 {fn_name}（改名了？守卫要跟着改）"
    return src[i:i + span]


def _body_fields(src: str, fn_name: str) -> set[str]:
    """从挂件源码里抽出某个写函数**实际会发送**的顶层字段名。

    三处写法不同，必须分别处理（这正是「读源码守卫」要面对的现实）：
      · `createNote`  —— 内联 `JSON.stringify({ content, author: 'example-user', tags: [...] })`
      · `createTask`  —— 内联 `JSON.stringify({ status: 'inbox', ...body })`（展开参数）
      · `doneTask`    —— 先 `const body: Record<string, unknown> = { note, by }`，
                         再按条件 `if (creds?.x) body.x = ...` 补字段
    为什么用正则而不是跑 TS：挂件是独立工程、CI 不装 node；本仓同类守卫
    （check_methods / evidence_prefix）也一律读源码文本。字段名是稳定锚点。
    """
    seg = _fn_segment(src, fn_name)

    # ① 内联 JSON.stringify({...})
    m = re.search(r"JSON\.stringify\(\{(.*?)\}\)", seg, re.S)
    if m:
        body = m.group(1)
        fields = {mm.group(1) for mm in
                  re.finditer(r"(?:^|[,{\s])([A-Za-z_][A-Za-z0-9_]*)\s*(?::|,|$)", body)}
        fields -= {"body", "true", "false", "null"}
        # 展开语法 `...body` ⇒ 把函数签名里 body 参数的字段名并入
        if "..." in body:
            sig = re.search(rf"export const {fn_name}\s*=\s*\(\s*body\s*:\s*\{{(.*?)\}}\s*\)",
                            seg, re.S)
            if sig:
                fields |= {mm.group(1) for mm in
                           re.finditer(r"([A-Za-z_][A-Za-z0-9_]*)\s*\??\s*:", sig.group(1))}
        return fields

    # ② `const body ... = { note, by }` + 条件补字段（doneTask 形态）
    fields: set[str] = set()
    m2 = re.search(r"const body[^=]*=\s*\{([^}]*)\}", seg, re.S)
    if m2:
        fields |= {x.strip() for x in m2.group(1).split(",") if x.strip()}
    # 条件补字段：`if (creds?.checked_by) body.checked_by = ...`
    fields |= set(re.findall(r"body\.([A-Za-z_][A-Za-z0-9_]*)\s*=", seg))
    return fields


def _extra_forbids(model) -> bool:
    cfg = getattr(model, "model_config", None) or {}
    return cfg.get("extra") == "forbid"


# ════════════════════════════════════════════════════════════════════════
# 判据 1+2：三处写交互的字段集与 extra 策略
# ════════════════════════════════════════════════════════════════════════
def test_widget_writes_only_declared_fields():
    """挂件发的每个字段都必须在后端 schema 里（否则一旦 extra=forbid 就 422）。"""
    src = _widget_src()
    cases = [
        ("createNote", NoteCreate),
        ("createTask", TaskCreate),
        ("doneTask", TaskDoneBody),
    ]
    problems = []
    for fn, model in cases:
        sent = _body_fields(src, fn)
        declared = set(model.model_fields.keys())
        unknown = sent - declared
        if unknown:
            problems.append(f"{fn} 发了后端 schema 未声明的字段：{sorted(unknown)}"
                            f"（后端 extra={'forbid' if _extra_forbids(model) else 'ignore'}）")
    assert not problems, "\n".join(problems)


def test_widget_provides_all_required_fields():
    """后端 schema 的**必填**字段必须都被挂件提供（后端加必填项而挂件没跟 ⇒ 422）。"""
    src = _widget_src()
    cases = [
        ("createNote", NoteCreate),
        ("createTask", TaskCreate),
        ("doneTask", TaskDoneBody),
    ]
    problems = []
    for fn, model in cases:
        sent = _body_fields(src, fn)
        required = {n for n, f in model.model_fields.items() if f.is_required()}
        missing = required - sent
        # createTask 的必填字段走 `...body` 展开（已并入 sent）；doneTask 的 note/by 是字面量
        if missing:
            problems.append(f"{fn} 缺后端必填字段：{sorted(missing)}")
    assert not problems, "\n".join(problems)


def test_extra_forbid_endpoints_are_covered():
    """**extra 策略可见性**：显式断言「哪些写 schema 禁未知字段」的**当前状态**。

    为什么要有它：本文件判据 1 断言的是「挂件发的字段 ⊆ 声明集」（与 extra 策略无关）。
    后端把 `extra` 从 `ignore` 改成 `forbid` 时，**行为会变**（多发字段从"静默丢弃"变成 422），
    但判据 1 的结论不变 ⇒ 光靠判据 1 看不出这个变化。本测试把「谁已 forbid」写死成**期望集**，
    任何一处策略翻转都会红 —— 逼着人回来同步挂件。

    ⚠️ **读源码而不是导入模型**（负向对照抓出的教训）：导入会拿到已加载的真模块，
    变异注入（`sys.modules` 替换）对它无效 ⇒ 守卫会在变异下"看不见变化"= 空转。
    读源码文本才能被变异测试证明有效（本仓同类守卫一律读文本，这是同一个理由）。
    """
    note_src = (REPO_ROOT / "backend/app/schemas/note.py").read_text(encoding="utf-8")
    task_src = (REPO_ROOT / "backend/app/schemas/task.py").read_text(encoding="utf-8")
    ext_src = (REPO_ROOT / "backend/app/api/tasks_ext.py").read_text(encoding="utf-8")

    def _forbids(src: str, cls: str) -> bool:
        i = src.find(f"class {cls}(")
        assert i >= 0, f"找不到 {cls}"
        nxt = src.find("\nclass ", i + 1)
        block = src[i:nxt if nxt > 0 else len(src)]
        return 'extra": "forbid"' in block or "extra': 'forbid'" in block

    actual = {
        "NoteCreate": _forbids(note_src, "NoteCreate"),
        "TaskCreate": _forbids(task_src, "TaskCreate"),
        "TaskDoneBody": _forbids(ext_src, "TaskDoneBody"),
    }
    # 期望集：TaskCreate（E42）与 TaskDoneBody（daf58aa6）已 forbid；NoteCreate 尚未（实测）。
    expected = {"NoteCreate": False, "TaskCreate": True, "TaskDoneBody": True}
    assert actual == expected, (
        f"写 schema 的 extra 策略与期望不符：{actual}（期望 {expected}）\n"
        "  · 若 NoteCreate 变成了 forbid：好消息 —— 但请同步本期望集，并确认挂件 createNote "
        "发的字段全部在声明集内（否则会 422）\n"
        "  · 若某个原本 forbid 的变回 ignore：「我传了却没生效」的无声失败会回来"
    )


# ════════════════════════════════════════════════════════════════════════
# 判据 3：挂件的 CHECK_METHODS 副本不漂移
# ════════════════════════════════════════════════════════════════════════
def test_widget_check_methods_matches_backend():
    """挂件 `CHECK_METHODS` 与后端 `constants.CHECK_METHODS` **集合全等**。

    为什么用集合不是顺序：顺序对两处都无语义（后端是 list，挂件是 `as const` 元组
    只用于类型推导）；会让用户踩坑的是**值域增删**（挂件列出服务端不认的选项 ⇒ 选完必 422）。
    与 `test_check_methods_parity.py` 同口径 —— 那份守卫覆盖主界面与 cli，
    **挂件这一份独立副本此前无人守**，本测试补上。
    """
    src = _widget_src()
    m = re.search(r"export const CHECK_METHODS\s*=\s*\[(.*?)\]\s*as const", src, re.S)
    assert m, "挂件 api.ts 里找不到 CHECK_METHODS 声明（改名了？守卫要跟着改）"
    widget_set = set(re.findall(r"'([^']+)'", m.group(1)))
    assert widget_set, f"解析挂件 CHECK_METHODS 失败：{m.group(1)!r}"
    backend_set = set(CHECK_METHODS)
    assert widget_set == backend_set, (
        f"挂件 CHECK_METHODS 与后端不一致\n"
        f"  仅挂件有：{sorted(widget_set - backend_set)}\n"
        f"  仅后端有：{sorted(backend_set - widget_set)}"
    )


def test_widget_check_method_labels_cover_whitelist():
    """挂件的 `CHECK_METHOD_LABEL` 必须覆盖白名单全部取值（缺一个 ⇒ 下拉少一项）。"""
    src = _widget_src()
    i = src.find("CHECK_METHOD_LABEL")
    assert i >= 0, "挂件 api.ts 里找不到 CHECK_METHOD_LABEL"
    seg = src[i:i + 900]
    keys = set(re.findall(r"^\s*([a-z_]+)\s*:", seg, re.M))
    missing = set(CHECK_METHODS) - keys
    assert not missing, f"CHECK_METHOD_LABEL 缺这些取值：{sorted(missing)}"


if __name__ == "__main__":
    import sys
    fails = []
    for fn in (test_widget_writes_only_declared_fields,
               test_widget_provides_all_required_fields,
               test_extra_forbid_endpoints_are_covered,
               test_widget_check_methods_matches_backend,
               test_widget_check_method_labels_cover_whitelist):
        try:
            fn()
            print(f"  ✓ {fn.__name__}")
        except AssertionError as e:
            print(f"  ✗ {fn.__name__}:\n     {e}")
            fails.append(fn.__name__)
        except Exception as e:
            print(f"  ✗ {fn.__name__}（异常）: {type(e).__name__}: {e}")
            fails.append(fn.__name__)
    print(f"\n{'全部通过 ✓' if not fails else '失败: ' + ', '.join(fails)}")
    sys.exit(1 if fails else 0)


# ── 卡 9814a04f ①（2026-10-08）：**挂件侧的"渲染层"守卫** ────────────────────────────
#
# 本文件此前只覆盖**写请求**（字段集 / extra / CHECK_METHODS）——
# 而挂件的**复核徽标渲染**（`reviewLabel` / `reviewChipCls` / `reviewTitle`）是
# 主界面 `frontend/src/services/review.ts` 的**第二份副本**，**零渲染层守卫**。
#
# ⇒ 按本仓「副本不漂移要有守卫」的纪律（先例：`test_review_tooltip_parity.py`），补上。
#
# ⚠️ **但两边的 tooltip 文案是"有意不同"的**（挂件没有任务页/顶部计数，照抄会把不适用的解释搬过来）
#   ⇒ 判据**不能**是"文案逐字相等"，必须是**行为等价性**：
#     同一份输入 ⇒ 两边的**语义判定**一致（哪些算同源、哪些算已复核）。
#
# ★ **成对**：
#   · **W1** `same_source` ⇒ 两端都**不得**说成普通「复核」；
#   · **W2** 真·异源 `checked` ⇒ 两端**都**说普通「复核」（防止"一律说同源"的假修）。


def _branch_return(src: str, marker: str) -> str:
    """抽出 `marker`（如 `state === 'checked'`）之后**第一个 `return` 的模板串**。

    ⚠️ **不能用 `src.split("same_source")[-1]`**（我第一版就是这么写的，实测踩坑）：
      那是取**最后一个** `same_source` 之后 —— 而主界面的 `title` 是**整个函数体**，
      最后一个 `same_source` 恰好在**同源分支自己的 return 里** ⇒
      取出来的片段**包含同源分支的文案** ⇒ `"自证" not in checked_part` **恒假**。
      （判据一写出来就红，不是"发现了缺陷"，是**判据本身写错了**。）
    """
    i = src.find(marker)
    if i < 0:
        return ""
    j = src.find("return", i)
    if j < 0:
        return ""
    k = src.find("`", j)
    if k < 0:
        return src[j:j + 200]
    e = src.find("`", k + 1)
    return src[j:e + 1] if e > 0 else src[j:j + 200]


def _strip_comments(js: str) -> str:
    """去掉 JS 注释（`//` 行注释与 `/* */` 块注释）。

    ★ **为什么判据必须去注释**（我第三版踩的坑）：
      我在 `reviewTitle` 上方写了段注释解释「本函数此前不看 `review_state`」——
      **注释里就有 `review_state` 这个词** ⇒ `"review_state" in body` **恒真** ⇒
      实测：删掉 `same_source` 分支后判据**照样绿**（空转）。
      ⇒ 判据必须只看**代码**。
    """
    # ⚠️ **不能用朴素正则**（复核 reviewer-lease 的 CR-2，2026-10-08）：
    #    `re.sub(r"//[^\n]*", "", js)` **不认字符串** ⇒
    #      `const _u = 'http://x';` 会被砍成 `const _u = 'http:` ——
    #      **把 `//` 之后的真代码一起删掉** ⇒ 判据**假红**（代码没坏却报错）。
    #    实测：把 URL 字符串放在唯一那个 `review_state` 判断的同一行前面 ⇒
    #      代码完全正确，判据却红（逼人改判据 = 判据腐烂的入口）。
    #    ⇒ 用**状态机**扫：识别 `'` / `"` / `` ` `` 字符串与 `//` `/* */` 注释，只删注释。
    out = []
    i = 0
    n = len(js)
    while i < n:
        ch = js[i]
        # 字符串字面量：整段原样保留（含里面的 `//`）
        if ch in "'\"`":
            j = i + 1
            while j < n:
                if js[j] == "\\":
                    j += 2
                    continue
                if js[j] == ch:
                    j += 1
                    break
                j += 1
            out.append(js[i:j])
            i = j
            continue
        # 行注释：跳到行尾（保留换行，行号才不漂）
        if ch == "/" and i + 1 < n and js[i + 1] == "/":
            while i < n and js[i] != "\n":
                i += 1
            continue
        # 块注释
        if ch == "/" and i + 1 < n and js[i + 1] == "*":
            j = js.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _fn_body(src: str, name: str, *, with_signature: bool = True) -> str:
    """抽出 `export function <name>(...) {...}`。

    ⚠️ 函数体的 `{` 不能在参数列表里找 —— 参数的类型标注本身就有 `{`。
    先配平参数括号，之后的第一个 `{` 才是函数体。

    ★ **`with_signature=False` 只返回函数体**（不含参数列表）——
      这是必需的：`review_state` 出现在**参数类型标注**里**不算"看了它"**。
      （我第一版用含签名的版本 ⇒ 删掉分支后判据**照样绿**，是空转判据。）
    """
    m = re.search(rf"export function {name}\s*\(", src)
    assert m, f"{name} 未找到"
    k = m.end() - 1
    depth = 0
    while k < len(src):
        if src[k] == "(":
            depth += 1
        elif src[k] == ")":
            depth -= 1
            if depth == 0:
                break
        k += 1
    open_brace = src.index("{", k)
    depth = 0
    for j in range(open_brace, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                start = m.start() if with_signature else open_brace
                return src[start:j + 1]
    raise AssertionError(f"{name} 括号不配平")


def test_widget_review_functions_see_review_state():
    """★ W1：挂件的复核渲染函数**必须看 `review_state`**（否则同源会被说成普通复核）。

    **修前这是真缺陷**（不只是"硬编码"）：`reviewTitle` 只调 `reviewState(t)`（只看两列）
    ⇒ 一张 `same_source` 的卡在挂件 tooltip 里显示「复核：agent:x · 方法 test」，
    而主界面显示「同源复核（作者自证）」。**且它与本文件自己的 `reviewChipCls` 矛盾**
    （后者 D-1 已修，同源 ⇒ 警示色）—— 配色在警示、tooltip 说"复核正常"。
    """
    src = WIDGET_API.read_text(encoding="utf-8")
    for fn in ("reviewLabel", "reviewChipCls", "reviewTitle"):
        # ★ **必须 `with_signature=False`** —— `review_state` 出现在**参数类型标注**里
        #   **不算"看了它"**（我第一版用含签名的版本 ⇒ 删掉分支后判据照样绿）。
        body = _strip_comments(_fn_body(src, fn, with_signature=False))
        assert "review_state" in body, (
            f"★ 挂件 `{fn}` 的**函数体**不看 `review_state` —— 同源（作者自证）会被当成普通复核",
            body[:300],
        )


def test_both_ends_treat_same_source_the_same_way():
    """★ W1/W2 成对：两端的**语义判定**必须一致（文案可不同，判定不可不同）。

    · W1：`same_source` ⇒ 两端都要把它**区别于**普通「已复核」；
    · W2：真异源 `checked` ⇒ 两端**都不得**说成同源（防止"一律说同源"的假修）。
    """
    widget = WIDGET_API.read_text(encoding="utf-8")
    main = (REPO_ROOT / "frontend" / "src" / "services" / "review.ts").read_text(encoding="utf-8")

    for name, src in (("widget", widget), ("main", main)):
        title = _strip_comments(_fn_body(src, "reviewTitle", with_signature=False))
        # W1：必须显式判 same_source 并给出区别于普通复核的文案
        assert "same_source" in title, (
            f"★ {name} 的 reviewTitle 没有 same_source 分支 —— 同源会被说成普通复核",
            title[:300],
        )
        assert "作者自证" in title, (
            f"★ {name} 的 same_source 文案必须说清「作者自证」（否则读者不知道它为何不同）",
            title[:300],
        )
        # ★ **W2 的第二半**（复核 reviewer-lease 的 CR-1，2026-10-08）：
        #    本文件此前**在这里就截断了**（第 336 行，git 里也截断）——
        #    `checked_part` 取出来后**没有任何断言**，是个**死变量**。
        #    ⇒ 实测后果（复核者构造 M5 精确验证）：把 checked 分支文案污染成
        #      「作者自证复核：…」，判据**全绿逃逸** —— 真异源的卡会被说成"作者自证"。
        #    这正是上面那行注释写着要防的事，只因断言没写完而无人守。
        checked_part = _branch_return(title, "=== 'checked'") or _branch_return(title, '=== "checked"')
        assert "自证" not in checked_part, (
            f"★ {name} 的**普通 checked 分支**混入了「自证」字样 —— 真异源会被说成作者自证",
            checked_part[:300],
        )