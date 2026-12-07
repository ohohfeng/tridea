"""卡 e0753745 / D-1（2026-10-07）：**同源复核必须在两端都「一眼看得出」**。

## 为什么立这条守卫（现场留档）

D-1 的目的：把「同源（作者自证）」标记做到**卡面可见**，与真·独立复核区分开。
主界面 `frontend/src/services/review.ts` 早就做到了（同源 ⇒ `chip p1` 警示色）；
但**挂件 `widget/src/api.ts` 的 `reviewChipCls` 完全不看 `review_state`** ⇒
同一张同源卡在**主界面是警示色、挂件是绿色**「已复核」。

**我是怎么把它撤回去的**（这是本条守卫存在的直接原因）：
那段修复和 D-2 的「存在性判据」**在同一个 commit（`dd658d5`）里**，
我 revert 整个 commit 时**把它一起撤了** —— 而它**独立于**存在性判据，是 D-1 的一部分。
抓到它的是独立复核者 `angle-b-mutation`：**逐字抽两端函数跑**，实测
```
主界面 reviewChipCls({review_state: "same_source"}) = chip p1   （警示色）
挂件   reviewChipCls({review_state: "same_source"}) = chip done （绿色）
```

## 判据（**行为**判据，不是 grep）

⚠️ 为什么不用 grep：本次教训恰恰是「**grep 得到函数名 ≠ 函数真的看那个字段**」——
挂件里 `review_state` 字段声明**是在**的（`api.ts:38`），但 `reviewChipCls` 不用它。
⇒ 必须**逐字抽出两个函数体、在 node 里真跑**，比**返回值**。

★ **必须成对**：只断言「同源 ⇒ 警示色」的话，把两个函数都改成「永远返回警示色」照样绿；
所以同时断言「真异源复核 ⇒ 不是警示色」—— 保证判据**有区分力**。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MAIN = REPO_ROOT / "frontend" / "src" / "services" / "review.ts"
WIDGET = REPO_ROOT / "widget" / "src" / "api.ts"


def _fn_body(src: str, name: str) -> str:
    """抽出 `export function <name>(...) {...}` 的**函数体**（不含签名）。

    ⚠️ **函数体的 `{` 不能在参数列表里找** —— 参数的类型标注本身就有 `{`
    （`(t: { checked_by?: string | null })`）。我第一版直接 `src.index("{", m.end())`，
    于是截出半个函数、node 报 SyntaxError。
    正确做法：① 从 `(` 起把**参数括号配平**；② 之后的第一个 `{` 才是函数体。
    """
    m = re.search(rf"export function {name}\s*\(", src)
    assert m, f"{name} 未找到（两端都必须有它）"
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
                # 只取 `{...}` 本体（签名一律换成 `(t)` —— 我们只关心行为）
                return src[open_brace:j + 1]
    raise AssertionError(f"{name} 括号不配平")


def _run_pair(cases: list[dict]) -> dict:
    """两端的 `reviewChipCls` 逐字抽出、在 node 里**真跑**，比返回值。"""
    node = shutil.which("node")
    assert node, "node 不在 PATH（本判据需要它真跑函数）"
    main_src = MAIN.read_text(encoding="utf-8")
    widget_src = WIDGET.read_text(encoding="utf-8")
    script = "\n".join([
        # ⚠️ **必须把它依赖的那个判据也抽出来** —— 主界面 `reviewChipCls` 调的是 `reviewFaceState`
        #    （不是 `reviewState`）；只给替身会让函数体里出现未定义标识符。
        #    这里**逐字抽真身**（连同它依赖的 `reviewState`），不写替身 ——
        #    替身会把"两端判据不同"这件事掩盖掉，而那正是本判据要看的。
        "function reviewFaceState(t) " + _fn_body(main_src, "reviewFaceState"),
        "function reviewState(t) " + _fn_body(main_src, "reviewState"),
        "function mainReviewChipCls(t) " + _fn_body(main_src, "reviewChipCls"),
        "function widgetReviewChipCls(t) " + _fn_body(widget_src, "reviewChipCls"),
        # 挂件侧同样有 `reviewState`（同名不同实现）—— 若上面已定义过就跳过，避免覆盖。
        f"const CASES = {json.dumps(cases, ensure_ascii=False)};",
        "const out = { main: [], widget: [] };",
        "for (const c of CASES) { out.main.push(mainReviewChipCls(c)); out.widget.push(widgetReviewChipCls(c)); }",
        "process.stdout.write(JSON.stringify(out));",
    ])
    p = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, (p.returncode, p.stderr[-900:])
    return json.loads(p.stdout)


SAME = {"review_state": "same_source", "checked_by": "agent:x", "check_method": "test"}
REAL = {"review_state": "checked", "checked_by": "agent:rev", "check_method": "test"}


def test_same_source_is_warn_colored_on_BOTH_ends():
    """★ D-1 的核心：同源卡在**主界面与挂件**都必须是警示色（`chip p1`）。"""
    r = _run_pair([SAME, REAL])
    assert r["main"][0] == "chip p1", ("主界面同源卡应是警示色", r)
    assert r["widget"][0] == "chip p1", (
        "★ 挂件同源卡不是警示色 —— D-1 在挂件上失效（这正是我误撤过的那一段）", r
    )


def test_real_review_is_NOT_warn_colored_on_either_end():
    """★ 成对判据：真·异源复核**不得**是警示色 —— 保证上一条有区分力。

    没有这条的话，把两个函数都改成「永远 chip p1」照样绿。
    """
    r = _run_pair([SAME, REAL])
    assert r["main"][1] == "chip done", ("主界面真复核应是完成色", r)
    assert r["widget"][1] == "chip done", ("挂件真复核应是完成色", r)
