"""卡 5f4f6452（独立复核 reviewer-3b 抓到「自述与实现不符」）。

## 缺陷

`ProjectsPage` 在 `stability_days_derived == null` 时**渲染 `null`**（一片空白），
而代码注释/提交信息里自述的是「UI 显示「—」，不是假的 0」。
⇒ **我的表述比实现更"好"** —— 读者会以为空值有明确占位符，实际什么都没有。

## 修法选 A（补「—」）而不是 B（改自述）

本仓**已有这条约定**且是刻意的 —— `TodayPage.tsx:185` / `TasksPage.tsx:819`：
「`value === null` = **取不到** ⇒ 显示「—」，**不写 0**（0 会被读成"确知没有"）」。
⇒ 补占位符是**与既有口径一致**，不是新发明；
而"什么都不显示"会让读者分不清「取不到」与「这个项目没有这一项」。

## 判据（机械，不是人看）

卡片验收要求：「改完后，**注释里的说法**与**实际渲染**有一条机械判据对齐。」

⚠️ **必须成对**：
· **P1** 空值 ⇒ 渲染 **「—」**（且 `data-stability-state="unavailable"`）；
· **P2** 有值 ⇒ 渲染**那个数字**（且 state=`ok`）—— 防止"永远显示 —"这种假修。

⚠️ 本判据**读源码 + 断言 DOM 钩子**，不真起浏览器（本仓前端无 e2e 运行时）；
   但钩子是**渲染表达式的一部分**，所以它绑的是**实现**而不是注释。
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PAGE = REPO_ROOT / "frontend" / "src" / "pages" / "ProjectsPage.tsx"


def _block() -> str:
    """抽出「稳定天数」那个渲染块（从 data-stability-days 到它的闭合 div）。"""
    src = PAGE.read_text(encoding="utf-8")
    i = src.index("data-stability-days")
    j = src.index("稳定天数", i)
    # 取到该行所在的闭合（往后再找一小段足够覆盖表达式）
    return src[i:j + 200]


def test_null_renders_a_dash_placeholder():
    """P1：空值必须渲染「—」，且带 `unavailable` 钩子。

    ★ 修前这里是 `) : null}` ⇒ **什么都不渲染** ⇒ 这条会红。
    """
    b = _block()
    assert "unavailable" in b, ("★ 空值没有 unavailable 钩子（修前是 `: null`）", b[:400])
    # 渲染表达式必须含「—」
    assert "\u2014" in b, ("★ 空值必须渲染「—」（与 TodayPage/TasksPage 同口径）", b[:400])
    assert "data-stability-days" in b, b[:200]


def _value_expr() -> str:
    """抽出**值表达式**那一行（`{p.stability_days_derived == null ? ... : ...}`）。

    ⚠️ **必须精确到这一行** —— 我第一版 P2 检查的是 `data-stability-state` 那个钩子，
    而"恒 —"变异改的是**值表达式**（钩子原封不动）⇒ **P2 照样绿、假修漏过**。
    实测：把值改成恒 `—` 后，只查钩子的判据 0 红。⇒ 判据必须盯**它真正要守的那一行**。
    """
    src = PAGE.read_text(encoding="utf-8")
    for line in src.splitlines():
        # ★ 必须**同时**含「—」—— 否则会先匹配到 `data-stability-state` 那一行
        #   （它也含 `stability_days_derived == null ?`，但那是**钩子**不是值）。
        if ("stability_days_derived == null ?" in line and "\u2014" in line
                and "data-stability-state" not in line):
            return line.strip()
    raise AssertionError("未找到值表达式行（渲染结构变了？）")


def test_present_value_still_renders_the_number():
    """P2 ★ 成对：值表达式必须**显式区分** null 与有值 —— 防止"永远显示 —"的假修。

    没有这条的话，把渲染写成恒 `—` 照样绿（而那会让所有项目的稳定天数都消失）。
    """
    expr = _value_expr()
    # ★ 这一行必须同时出现「—」与「有值分支」
    assert "\u2014" in expr, ("值表达式必须含「—」（空值分支）", expr)
    assert re.search(r":\s*p\.stability_days_derived\s*\}", expr), (
        "★ 值表达式必须**否则渲染那个数字** —— 恒「—」会让所有项目的稳定天数都消失", expr
    )


# ── ★ CR（独立复核 reviewer-3b，2026-10-07）：本卡有**两处**渲染同一字段 ──────────────
#
# 我的修复第一版**只改了头部那一处**（`git show ae8dd2c | grep '^@@'` 只有一个 hunk），
# 而 `ProjectsPage` 在 foot 行还有**第二处**用同一个 `stability_days_derived`：
#   `{p.task_total > 0 && p.stability_days_derived != null && (<span>稳定 {…} 天</span>)}`
# —— **没有 else** ⇒ 「有任务但无事故数据」的项目在 foot 处**仍然什么都不显示**。
#
# 生产实测：**10 个有任务的项目里 10 个** `stability_days_derived` 为 null
# ⇒ 那条路径 **100% 触发**（不是理论边界）。
#
# ★ **教训**：本卡的判据第一版只钉了**一处** —— 而"同一事实两处渲染"正是本仓反复出现的形态。
#   ⇒ 判据必须**遍历全部渲染点**，不是钉住我记得的那一处。
def _foot_block() -> str:
    """抽出 foot 行的稳定天数渲染块（`data-stability-days-foot` 那一段）。"""
    src = PAGE.read_text(encoding="utf-8")
    i = src.index("data-stability-days-foot")
    j = src.index("</span>", i)
    return src[i:j + 7]


def test_foot_row_also_renders_a_placeholder():
    """★ CR 的判据：foot 行的第二处渲染**也**必须有 null 分支。

    ⚠️ 修前这里是 `{p.task_total > 0 && p.stability_days_derived != null && (…)}`（**无 else**）
    ⇒ 本用例会红。
    """
    b = _foot_block()
    assert "unavailable" in b, ("★ foot 处空值没有 unavailable 钩子（修前无 else）", b[:400])
    assert "\u2014" in b, ("★ foot 处空值必须渲染「—」", b[:400])
    # ★ 成对：有值时仍要渲染那个数字（防止"恒 —"）
    assert re.search(r"\$\{p\.stability_days_derived\}", b), (
        "★ foot 处有值时必须渲染那个数字", b[:400]
    )


def test_both_render_sites_are_covered():
    """★ **防止"只改一处"再次发生**：本文件必须能数出**两处**渲染点。

    这是本 CR 的元判据 —— 我的修复第一版只改了一处，因为**判据只钉了一处**。
    """
    src = PAGE.read_text(encoding="utf-8")
    n = src.count("stability_days_derived")
    # 头部 3 处（state 钩子 / title / 值）+ foot 3 处（同款）
    assert n >= 6, (
        "★ 渲染点数量变了（少于 6 处说明有一处被删/被合并）—— 请同步本文件的判据",
        n,
    )
    assert src.count("data-stability-state") >= 2, (
        "★ 两处渲染点都必须带可断言的钩子",
        src.count("data-stability-state"),
    )
