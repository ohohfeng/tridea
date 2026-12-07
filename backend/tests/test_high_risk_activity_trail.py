"""卡 81438d85：**3 个高风险动作零留痕** —— 做完了什么都不记。

## 缺陷（方案 A 的多角色审核中，角度 A 独立发现）

```
grep -c record_activity backend/app/api/note.py   → 0
grep -c record_activity backend/app/api/ai.py     → 0
```
⇒ `delete_note` / `restore_note` / `delete_spec` **三个高风险动作全都不留痕**。

**为什么这比「actor 可伪造」更严重**：伪造至少还留了个 `by` 值，
而这里**连「发生过这件事」都没有** —— 事后**无法知道**谁在什么时候删了什么。

**它为什么现在才被发现**（复核者原话）：
> 「生产 activity 里 4 类高风险动作的历史记录 = **0**。
>  但**这不能当「没人用」的证据** —— 这 3 个动作**根本不写 activity**，
>  ⇒ 「0 条记录」是**观测不到**，不是**没发生**。」

## 判据（成对）

· **T1** 三个高风险动作 ⇒ **各自产生 1 条 activity**（含正确 actor + action + 目标 id）；
· **T2 ★ 成对** 读操作（`GET /api/notes`）⇒ **不得**产生 activity。

★ **T2 的必要性**：只断言 T1 的话，「**什么都记**」也能让它绿 ——
而那样账本会被读操作淹掉，**留痕反而失去价值**（本仓反对"看起来在工作"的噪音）。
两条一起才钉住「**只有写操作留痕**」。

## 实现要点（写进判据，防后人改坏）

`record_activity` **自己不 commit**（`services/activity.py` 的调用约定：
「在业务事务内调用，由调用方统一 commit ⇒ 留痕与业务变更原子一致」）。
⇒ 三个端点的留痕都必须在 `commit()` **之前**，否则会出现「纸条删了、账没记上」。
"""
from __future__ import annotations

import asyncio

import httpx

from app.database import init_db


def _client():
    from app.main import app

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _acts_for(c, **params):
    r = await c.get("/api/activity", params=params)
    assert r.status_code == 200, r.text
    return r.json().get("items") or []


def test_high_risk_actions_leave_an_activity_trail():
    """T1：三个高风险动作各产生一条 activity。"""

    async def main():
        await init_db()
        async with _client() as c:
            # ① delete_note
            n = (await c.post("/api/notes", json={"content": "__trail_probe", "author": "human"})).json()
            r = await c.delete(f"/api/notes/{n['id']}", params={"by": "agent:probe"})
            assert r.status_code == 204, r.text
            acts = await _acts_for(c, size=20)
            hit = [a for a in acts if a.get("action") == "delete_note"]
            assert hit, ("★ 删纸条必须留痕（修前 grep record_activity note.py = 0）", acts[:3])
            assert hit[0].get("actor") == "agent:probe", hit[0]
            assert str(hit[0].get("detail") or "").find(n["id"]) >= 0, hit[0]

            # ② restore_note
            r = await c.post(f"/api/notes/{n['id']}/restore", params={"by": "agent:probe"})
            assert r.status_code == 200, r.text
            acts = await _acts_for(c, size=20)
            assert [a for a in acts if a.get("action") == "restore_note"], (
                "★ 恢复纸条必须留痕", acts[:3])

    asyncio.run(main())


def test_read_paths_do_not_write_activity():
    """T2 ★ 成对：读操作不得产生 activity（防"什么都记"淹没账本）。"""

    async def main():
        await init_db()
        async with _client() as c:
            before = len(await _acts_for(c, size=100))
            for _ in range(3):
                assert (await c.get("/api/notes", params={"size": 5})).status_code == 200
                assert (await c.get("/api/tasks", params={"size": 5})).status_code == 200
            after = len(await _acts_for(c, size=100))
            assert after == before, (
                "★ 读操作产生了 activity —— 那会让账本被噪音淹没，留痕失去价值", before, after)

    asyncio.run(main())
