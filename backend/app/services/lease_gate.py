"""卡 67ba210c（老板 2026-10-04 裁决「只拦高风险写」）：租约闸门。

## 背景（老板的两个问题 + 实测答案）

老板问：「如果多个 AI 同时处理任务，由于租约唯一，A 在处理任务 1 的时候，
B 是不是就无法挂新的任务？C 是不是就不能领取任务 2？」

**实测答案（隔离实例，3 个 actor）**：现状下**完全不拦** ——

```
租约持有者 = agent:A
① B 挂新卡（B 无租约）    ⇒ [71d064b8] inbox B 的新卡        ← 成功
② C 领 A 开的卡（C 无租约）⇒ owner_hint=agent:C status=doing   ← 成功
③ B 给卡留言（B 无租约）  ⇒ note [78c9c18b] doing A 开的卡    ← 成功
④ C 结算该卡（C 无租约）  ⇒ done [78c9c18b] done A 开的卡     ← 成功
回读库：卡 done / owner_hint=agent:C / done_by=agent:C / activity 7 条
```

⇒ **租约从来没被任何写端点引用**（`grep -rn "writer_lease" app/api/` 除 agent 组外命中 0）。
  它只保证「谁有资格**当值**」，不保证「只有他能写」。
  所以 B/C 的并发**完全不受影响** —— 老板担心的那个后果**今天不存在**。

## 但"完全不拦"也是错的（复核者实测）

非持有人（哪怕租约已被别人接管）仍能 `PATCH /api/tasks/{id}` 并**真的写进去**。
而 `MANAGEMENT.md` 写的是「同一时间只有一名当值，**由租约唯一性保证**」⇒
**文档承诺 vs 代码事实不符**：读者会据此以为并发写被拦住了。

## 老板裁决：**只拦高风险写**（选项 C）

理由（我的理解，如与老板原意不符请纠正）：挂卡/领卡/留言/结算是**日常并发动作**，
拦它们会让"多 AI 并行"这个核心用法失效；而**删数据**与**重开终态**是
"改账本事实"的动作，值得要求"当值者才能做"。

## 本模块的设计（三条铁律）

① **只在"有活跃租约"时才拦**（无租约 ⇒ 零行为变化）。
   为什么：若"无租约也拦"，则没人当值时**谁都做不了高风险写** ⇒ 全员停摆。
   实测现状是"生产当前无租约"（`holder: null`）⇒ 本闸上线后**生产行为一字不变**。
② **只拦具名动作**：
   · `delete_note` / `delete_spec`（删数据，不可逆且抹审计）；
   · `restore_note`（卡 cf0dbd86：把已消失的数据**放回可见面**，与 delete 同量级）；
   · `reopen`（离开终态 done/dropped → 非终态，等于**改已结算的事实**）。
   其余写路径**一律不拦**（挂卡/领卡/留言/结算/普通状态流转/项目 CRUD）。
③ **可关**（env `TRIDEA_LEASE_GATE_HIGH_RISK`，默认开）。
   默认开是刻意的：它只在"有人当值"时才生效，影响面极小；
   而"当值期间有人绕过后台改账本"正是会长制要防的事。

## 判据

`tests/test_lease_high_risk_gate.py`：三态 × 两个动作，且**负向对照**证明它真会拦：
无租约 ⇒ 放行 / 持有人 ⇒ 放行 / **非持有人 ⇒ 409**；
且**低风险写（挂卡/领卡/留言/结算）在非持有人手上仍放行** ← 这条是老板问题 1 的回归腿。
"""

from __future__ import annotations

import os

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import writer_lease as wl

#: 环境开关名（与 TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK 同款：默认值写在代码里，
#: 且 policy 会把它作为机读字段暴露，让接入方读得到"现在是不是拦着"。
LEASE_GATE_ENV = "TRIDEA_LEASE_GATE_HIGH_RISK"

#: 高风险动作白名单（**只这些**需要持租约）。
#: 加新动作时必须同步：policy 的 lease_anomaly_paths + 本文件的测试。
# 卡 cf0dbd86：`restore_note` 也进高风险 —— 它把一条"已经消失"的数据**放回用户可见面**，
# 与 delete 是同一量级的动作（都是"改数据的存在性"）。老板 2026-10-04 裁决的口径是
# 「只拦高风险写」，恢复属于写且不可忽略 ⇒ 与 delete 对称地要求持租约。
HIGH_RISK_ACTIONS = frozenset({"delete_note", "delete_spec", "reopen", "restore_note"})


def gate_enabled() -> bool:
    """开关（默认开）。只有 `"0"` / `"false"` / `"no"`（不区分大小写）才关。"""
    raw = os.getenv(LEASE_GATE_ENV)
    if raw is None:
        return True
    return raw.strip().lower() not in ("0", "false", "no", "off")


async def require_lease_for(db: AsyncSession, *, actor: str | None, action: str) -> None:
    """高风险写前的租约检查。**三条铁律见模块 docstring**。

    · 开关关 ⇒ 直接放行；
    · 动作不在白名单 ⇒ 直接放行（**默认不拦**是刻意的：白名单外的东西不该被这里影响）；
    · **无活跃租约 ⇒ 放行**（否则没人当值时全员停摆）；
    · 有租约且 `actor == holder` ⇒ 放行；
    · 有租约且 `actor != holder` ⇒ **409**，并在 detail 里写清"谁在当值"与怎么接管。
    """
    if not gate_enabled():
        return
    if action not in HIGH_RISK_ACTIONS:
        return
    current = await wl.status(db)
    if current is None:
        # 无活跃租约（含"已过期"）⇒ 放行。**这一条是"不影响并发"的关键**。
        return
    holder = current.get("holder")
    if not actor or actor != holder:
        raise HTTPException(
            status_code=409,
            detail=(
                f"高风险写「{action}」需要持有写者租约：当前当值是 {holder}，而你是 {actor or '（未带 by）'}。"
                "（这是老板 2026-10-04 裁决的「只拦高风险写」：挂卡/领卡/留言/结算**不受影响**，"
                "只有删数据与重开终态需要当值者来做。）"
                "要接管：POST /api/agent/acquire 带 takeover_reason；要放行：等租约过期。"
            ),
        )

def _actor_from(request) -> str | None:
    """从请求里取操作者身份（**只读，不做校验**）。

    取法按优先级：`?by=` → header `X-Actor` → header `X-Tridea-Actor`。
    取不到返回 None（⇒ `require_lease_for` 在有租约时按"非持有人"处理）。

    ⚠️ 为什么不在**这里**做 actor 合法性校验：这两个端点（删纸条/删方案）**此前没有身份通道**，
    加校验会改变它们的输入契约（原本不带 by 也能删）。本闸只加"当值检查"，**不加新的输入约束** ——
    否则就是借"加闸"之名改契约。
    """
    # ⚠️ **必须容错**（实测踩到）：有的测试/脚本**直接调端点函数**（`await delete_note(id, db)`），
    # 此时第一个位置参数根本不是 Request。硬取 `.query_params` 会 `AttributeError` ⇒ 500。
    # 这是**助手**不是校验器 ⇒ 取不到就当"没带身份"（返回 None），由调用方的租约判据决定行为。
    # （修前实测：test_derived_data_lifecycle 直接调 delete_note ⇒ AttributeError。）
    qp = getattr(request, "query_params", None)
    if qp is not None:
        by = qp.get("by")
        if by and by.strip():
            return by.strip()
    headers = getattr(request, "headers", None)
    if headers is not None:
        for h in ("X-Actor", "X-Tridea-Actor"):
            v = headers.get(h)
            if v and v.strip():
                return v.strip()
    return None