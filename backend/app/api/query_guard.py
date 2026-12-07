"""未声明 query 参数的**唯一守卫**（卡 d50be7be / 批A 0d198130）。

## 为什么要有这个模块（不是"风格统一"，是修一个真实存在的静默退化）

修前实测（生产容器 `tridea`，2026-10-01）：

    GET /api/tasks?size=5&offset=100      → 与 `?size=5` 首条 id **完全相同**
    GET /api/tasks?size=5&limit=5         → 同上（`limit` 根本不存在，被静默丢弃）
    GET /api/tasks?size=5&repo_path=/x    → 同上（`repo_path` 不是本端点参数，返回全部 19 条）
    GET /api/activity?size=5&offset=100   → 同上

FastAPI 对**未声明**的 query 参数**不报错**：它只是不出现在函数签名里，请求照常 200。
于是「参数写错 / 以为支持翻页」的调用方拿到的是**一份看起来完全正常的错数据**——
本仓把这族病叫「静默退化 → 假绿」，它是"全量审计经 HTTP 做不到"（复核者只能给出
"窗口内 + 计数闭环"的保证）的直接原因。

## 口径（与 `api/lineage.py` 既有实现**逐字同源**）

谱系四个写端点早在 E86/卡 5f1bbb62 就有这条守卫（`PATCH /api/lineage/{id}?branch_lable=X`
曾 200 且什么都没改）。本模块把那份实现提成**单一实现源**，四个写端点改为 import 它，
其余列表端点也挂上 ⇒ 修的是"**同一族病只在一处被治**"。

## 为什么守卫放在**函数体内**而不是中间件

中间件会连带拦掉 FastAPI 自己的 `/docs`、`/openapi.json` 以及带 `?` 的静态资源；
而且"哪些键合法"是**逐端点**的事实，只有端点自己知道。
放在函数体第一行 ⇒ 语义精确、可逐端点测试、零全局副作用。

## 边界（如实说明，别读成"全局已封"）

本模块只保护**挂载了它**的端点。**今天的真实覆盖面是"部分端点有守卫"**：
`GET /api/tasks/{id}`、`GET /api/agent/policy`、`GET /api/health`、各 `{id}` 详情端点等
**没有挂守卫**，它们的未声明 query 仍被**静默忽略**（暂时无实害 —— 它们本来也不声明任何
query 参数；但"拼错参数名 → 200 假绿"这族病在那里**仍然存在**）。

防"新端点忘了挂"靠 `tests/test_query_param_contract.py` 的**两道**机械判据：

1. `test_unknown_query_is_422_on_every_endpoint` —— 手写矩阵（24 行 = 24 次守卫调用），
   逐个塞未声明键断言 422，并断言报错文本里**指得出那个键**；
2. `test_guard_coverage_is_explicit` —— **遍历 `app.routes`**（AST 取每个 GET/写端点的
   **声明** query 参数名），要求每个端点要么**有守卫**，要么出现在
   `_UNGUARDED_ENDPOINTS` **显式豁免清单**里（带理由）。新增端点忘了挂 ⇒ 它既不在
   守卫名单、也不在豁免名单 ⇒ **当场红**。

⚠️ 第 2 条是**复核者指出的口径更正**（2026-10-01，报告 `docs/taskboard/batchAB-review.md` G-1）：
本文件原先声称"遍历 `app.routes`"，而当时的测试**只做源码计数比对**，
14 个无守卫端点**不在任何判据里**。现在那句话是真的了。
"""

from __future__ import annotations

from fastapi import HTTPException, Request


def reject_unknown_query(
    request: Request,
    allowed: set[str] | frozenset[str] | tuple[str, ...],
    *,
    endpoint: str = "",
) -> None:
    """未声明的 query 参数 → **422**（列出未知键与合法键，便于照着改）。

    参数
    ----
    request
        当前请求（FastAPI 自动注入）。
    allowed
        本端点**接受**的 query 参数名集合。**必须与函数签名里的参数名逐字一致** ——
        多写一个等于给自己开后门，少写一个等于把合法调用拒掉。
    endpoint
        可选的端点标识，只用于报错文本里指明"是哪个端点拒的"（多端点批量调用时好定位）。

    行为
    ----
    · 全部合法 ⇒ 直接返回（零副作用，不读库、不写库）；
    · 存在未知键 ⇒ 抛 `HTTPException(422)`，`detail` 里带未知键、合法键全集与端点名。
    """
    unknown = sorted({k for k in request.query_params.keys() if k not in allowed})
    if not unknown:
        return
    where = f"（端点 {endpoint}）" if endpoint else ""
    raise HTTPException(
        status_code=422,
        detail=(
            f"unknown query parameter(s): {unknown}{where} —— "
            f"本端点接受的 query 参数只有 {sorted(allowed)}；"
            "参数名写错不会再静默返回 200（改了没生效型事故；卡 d50be7be）"
        ),
    )
