"""卡 2a942477 / A5+A6（老板 2026-10-04 授权「零流量对象可开工」）：
`depends_on` 与 `write_scopes` 的**写入口** + 一个修好的**真缺口**。

## 为什么是"入口"而不是"能力"问题（实测）

这两个字段**端点与渲染早就齐了**：`TaskCreate`/`TaskUpdate` 都收它们，
看板（TasksPage）与今日页（TodayPage）都在渲染「依赖 N」。
缺的**只有"挂卡时能填"** —— 而 CLI 的 `task add` / `task update` 都没有对应旗标，
UI 也没有。实测生产：`depends_on` **0/263**、`write_scopes` **2 张卡**。

决策文档对 A5/A6 的结论正是「**接上**：它是有用的协作机制，缺的是入口或默认值」
（与 A1 `merges` 那类"死表该下车"是**相反**的处置）。

## 顺带修好的一个**真缺口**（不是入口问题，是判据问题）

`_attach_scope_conflicts` 修前只做**精确字符串交集** ⇒
`"backend/app/api"` 与 `"backend/app/api/deps.py"`（**父子路径**，多写者场景里最常见的形状）
**判不出冲突**。实测：两张 doing 卡分别写这两条 ⇒ `scope_conflicts` 恒 `[]`。

⇒ 这条 advisory 机制**在最需要它的场合静默失效**，而它是个"声明式字段"，
   给人**虚假的安全感**（我填了作用域，系统会帮我查 —— 实际不查）。

修法：双向前缀 + **按路径段边界**（`app/apix` 不算 `app/api` 的前缀）+ 归一化
（分隔符/首尾斜杠/大小写）。实测修后：两张卡**互相**报冲突，展示项取更宽的父路径。

## 判据

① 写入口：`task add --depends-on/--write-scope` 与 `task update` 同名旗标
   ⇒ **回读库**确认落库（不看提示文字）；
② 冲突检测：父子路径、同路径、大小写差异、分隔符差异**都要判出**；
   `app/apix` vs `app/api`（段边界相近但不同）**不得误报**；
③ 空作用域 / 非 doing 卡 ⇒ 恒 `[]`（回归腿，别把"没填"当"冲突"）。
"""
from __future__ import annotations

import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app.api.tasks_ext import _norm_scope, _overlapping_scopes  # noqa: E402


def test_parent_child_paths_conflict():
    """★ **修前恒不命中的那个形状**：父子路径必须判出冲突。

    实测修前：`{"backend/app/api"} & {"backend/app/api/deps.py"}` ⇒ 空集 ⇒ 静默失效。
    """
    hits = _overlapping_scopes({"backend/app/api"}, {"backend/app/api/deps.py"})
    assert hits == {"backend/app/api"}, hits   # 展示更宽的父路径
    # 反向也要成立（对称）
    assert _overlapping_scopes({"backend/app/api/deps.py"}, {"backend/app/api"}) == {"backend/app/api"}


def test_identical_and_normalized_paths_conflict():
    """同路径、尾斜杠、反斜杠、大小写差异 —— 都是"同一处"，必须判出。"""
    cases = [
        ({"backend/app"}, {"backend/app"}),
        ({"backend/app/"}, {"backend/app"}),
        ({"backend\\app"}, {"backend/app"}),
        ({"Backend/App"}, {"backend/app"}),
    ]
    for a, b in cases:
        assert _overlapping_scopes(a, b), (a, b)


def test_sibling_paths_do_not_conflict():
    """**不得误报**：段边界相近但不同（`app/apix` vs `app/api`）不是冲突。

    这条是防"把前缀判据写成裸 `startswith`" —— 那会把 `app/apix` 也算进去，
    于是**满屏假冲突**，机制同样不可用（只是从"不报"变成"乱报"）。
    """
    assert _overlapping_scopes({"backend/app/api"}, {"backend/app/apix"}) == set()
    assert _overlapping_scopes({"a/b"}, {"a/bc"}) == set()
    assert _overlapping_scopes({"src"}, {"src2"}) == set()


def test_empty_scopes_never_conflict():
    """空/空白项不参与（别把"没填"当"冲突"）。"""
    assert _overlapping_scopes(set(), {"a"}) == set()
    assert _overlapping_scopes({"  "}, {"a"}) == set()
    assert _overlapping_scopes({""}, {""}) == set()


def test_norm_scope_handles_the_common_forms():
    """归一化的四个动作：trim / 反斜杠 / 首尾斜杠 / 小写。"""
    assert _norm_scope("  Backend\\App\\Api/  ") == "backend/app/api"
    assert _norm_scope("backend/app/") == "backend/app"
    assert _norm_scope("") == ""
