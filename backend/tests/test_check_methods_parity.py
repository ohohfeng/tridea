"""E85/卡 e3002e2c：`CHECK_METHODS` 白名单的**前后端一致性机械断言**。

## 为什么要有这个守卫

同一份"复核方法"白名单有 **两处实现**：

  · 后端 `app/constants.py: CHECK_METHODS`（`app/policy.py` 把它作为 `policy.check_methods` 对外声明，
    服务端 `POST /api/tasks/{id}/done` 按它校验 `check_method`）；
  · 前端 `frontend/src/services/api.ts: CHECK_METHODS`（`DoneNoteModal` 用它渲染下拉，
    `CHECK_METHOD_LABEL` 给中文说明）。

此前**仅靠注释互指**、没有任何自动断言（卡面原话）。失败方式是本仓最熟悉的那一种：
**后端加/删一个值，前端 select 立刻列出服务端不认的选项（用户选完必 422），且没有任何测试会红**。

## 与既有先例同源

本仓已有同类守卫活下来过 —— `test_policy_declared_limits_match_enforced_limits`
（policy 声明与实际写入逐字判等）与 `test_evidence_prefix_parity.py`（三处前缀表）。
本文件是同一形态的第三个实例：**改单端即测试失败，强制两端同改**。

## 判据（刻意用**集合**而不是顺序）

顺序对两处都无语义：后端是 `list`，前端是 `as const` 元组只用于类型推导；
真正会让用户踩坑的是**值域的增删**。所以断言 `set(...)` 全等 —— 顺序调整不该无谓地红，
但一旦有人按顺序写死映射表，`CHECK_METHOD_LABEL` 的覆盖断言会兜住（见下第二条）。
"""
from __future__ import annotations

import re
from pathlib import Path

from app.constants import CHECK_METHODS
from app.policy import build_policy

REPO_ROOT = Path(__file__).resolve().parents[2]
API_TS = REPO_ROOT / "frontend" / "src" / "services" / "api.ts"
WIDGET_TS = REPO_ROOT / "widget" / "src" / "api.ts"

# ⚠️ **范围说明（E85 独立复核发现的盲区，已在此补上）**
# 这份白名单当时实际有 **5 处引用**：constants / policy（同源，不算独立副本）/
# frontend api.ts / **widget api.ts（E85 新加）** / **cli.py（本地预检元组）**。
# 第一版守卫只守住 frontend 一处 —— 复核者分别变异 widget 与 cli.py 里的 `manual`，
# 守卫 rc=0 **没发现**。这里把另外两处独立副本一并纳入。
CLI_PY = REPO_ROOT / "backend" / "app" / "cli.py"


def _read_api_ts() -> str:
    assert API_TS.exists(), f"找不到前端文件：{API_TS}"
    return API_TS.read_text(encoding="utf-8")


def _frontend_methods() -> tuple[str, ...]:
    """解析 `export const CHECK_METHODS = ['test', ...] as const`。"""
    m = re.search(r"export const CHECK_METHODS\s*=\s*\[([^\]]*)\]", _read_api_ts())
    assert m, "api.ts 里找不到 `export const CHECK_METHODS = [...]` 常量"
    return tuple(re.findall(r"'([^']+)'", m.group(1)))


def test_frontend_check_methods_match_backend_exactly():
    backend = tuple(CHECK_METHODS)
    frontend = _frontend_methods()

    assert set(frontend) == set(backend), (
        f"复核方法白名单两端不一致：前端={sorted(frontend)} 后端={sorted(backend)} —— "
        "两端必须同改（前端多 → 用户选完必 422；前端少 → 服务端认的值在 UI 里填不出）"
    )
    assert len(frontend) == len(set(frontend)), f"前端白名单有重复项：{frontend}"
    # 值域本身也是契约的一部分：改它必须是有意识的（同时会改 policy 的对外声明）
    assert list(backend) == ["test", "probe", "dom", "pixel", "readback", "manual"], (
        f"后端 CHECK_METHODS 被改动：{list(backend)} —— 若是有意为之，请同步前端与 policy 并更新本条断言"
    )


def test_frontend_label_table_covers_every_method():
    """中文标签表必须**恰好**覆盖白名单：漏一个 ⇒ 下拉出现空白项；多一个 ⇒ 死键。"""
    m = re.search(r"export const CHECK_METHOD_LABEL[^=]*=\s*\{([^}]*)\}", _read_api_ts())
    assert m, "api.ts 里找不到 CHECK_METHOD_LABEL 标签表"
    keys = set(re.findall(r"^\s*(\w+)\s*:", m.group(1), re.M))
    expected = set(CHECK_METHODS)
    assert keys == expected, (
        f"标签表与白名单不一致：缺={sorted(expected - keys)} 多={sorted(keys - expected)}"
    )


def _widget_methods() -> tuple[str, ...]:
    """解析 widget 的 `export const CHECK_METHODS = ['test', ...] as const`。"""
    src = WIDGET_TS.read_text(encoding="utf-8")
    m = re.search(r"export const CHECK_METHODS\s*=\s*\[([^\]]*)\]", src)
    assert m, "widget/src/api.ts 里找不到 `export const CHECK_METHODS = [...]` 常量"
    return tuple(re.findall(r"'([^']+)'", m.group(1)))


def _widget_label_keys() -> set[str]:
    src = WIDGET_TS.read_text(encoding="utf-8")
    m = re.search(r"export const CHECK_METHOD_LABEL[^=]*=\s*\{([^}]*)\}", src)
    assert m, "widget/src/api.ts 里找不到 CHECK_METHOD_LABEL 标签表"
    return set(re.findall(r"^\s*(\w+)\s*:", m.group(1), re.M))


def _cli_methods() -> tuple[str, ...]:
    """解析 CLI 本地预检元组 `CHECK_METHODS = ("test", ...)`。"""
    src = CLI_PY.read_text(encoding="utf-8")
    m = re.search(r"^CHECK_METHODS\s*=\s*\(([^)]*)\)", src, re.M)
    assert m, "cli.py 里找不到 `CHECK_METHODS = (...)` 元组"
    return tuple(re.findall(r'"([^"]+)"', m.group(1)))


def test_widget_check_methods_match_backend_exactly():
    """挂件是**第三份**独立副本（E85 新增）—— 它同样会漂移，同样必须守。"""
    widget = _widget_methods()
    assert set(widget) == set(CHECK_METHODS), (
        f"挂件白名单与后端不一致：挂件={sorted(widget)} 后端={sorted(CHECK_METHODS)} —— 两端必须同改"
    )
    assert len(widget) == len(set(widget)), f"挂件白名单有重复项：{widget}"


def test_widget_label_table_covers_every_method():
    assert _widget_label_keys() == set(CHECK_METHODS), (
        f"挂件标签表与白名单不一致：{sorted(_widget_label_keys() ^ set(CHECK_METHODS))}"
    )


def test_cli_check_methods_match_backend_exactly():
    """CLI 的本地预检元组是**第四份**副本：它决定"非法 --check-method 不发请求"。
    少一个值 ⇒ CLI 会拦住服务端认的值（本地 code=2），多一个 ⇒ 白跑一次 422。"""
    cli = _cli_methods()
    assert set(cli) == set(CHECK_METHODS), (
        f"CLI 白名单与后端不一致：CLI={sorted(cli)} 后端={sorted(CHECK_METHODS)} —— 两端必须同改"
    )


def test_policy_declares_the_same_whitelist():
    """`policy.check_methods` 是对外机读声明 —— 与**实现**同源（同一常量），此处锁死这一事实。"""
    policy = build_policy()
    assert list(policy.get("check_methods") or []) == list(CHECK_METHODS), (
        f"policy 声明的复核方法与实现不一致："
        f"policy={policy.get('check_methods')} 实现={CHECK_METHODS}"
    )
