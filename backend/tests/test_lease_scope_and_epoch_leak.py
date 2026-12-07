"""方案 B′ 第 2/3 件（卡 d0a2513d）—— **5/5 多角色通过后开工**。

## 判据（**每条都写死确切写法**，因为复核者实测"写法选错就会漏网"）

实测两种写法对**同一个变异响应**判定相反：
```
变异 A（键在、值 None）: "epoch" in body -> 绿（漏网）  bool(body.get("epoch")) -> 红 ✅
变异 B（键在、值 None）: "epoch" not in body -> 红 ✅   not body.get("epoch") -> 绿（漏网）
```
⇒ **1/2/3 必须写「键不存在」；4 必须写「值非空且可用」**。

## 验收（对应方案 §3 的 1-9）

· **1/2** `status` 与 `status?raw=true` ⇒ **键不存在**；
· **3** `acquire` 的 **409 body** ⇒ **键不存在**；
· **4a** `acquire` 成功 ⇒ 值**非空**；
· **4b** 该 epoch **可用**（拿它续租 ⇒ 200 `renewed:true`）；
· **4c ★ 负向** 篡改的 epoch ⇒ 续租 **409 `epoch_stale`**；
· **7** `policy` 能读到 `lease_scope_boundaries`（**结构化断言键名**）；
· **8 ★** `concurrent_limit_note` **不得含「唯一性保证」**（承诺式措辞）。

★ **验收 8 的判据写法很讲究**（我自己踩过一次）：
第一版我写 `"保证" not in note` —— **错的**，因为新文本里的「**不**保证只有当值者能写」
包含子串「保证」⇒ 判据会**假红**。必须断言**完整短语**「唯一性保证」。
"""
from __future__ import annotations

import asyncio

import httpx

from app.database import init_db


def _client():
    from app.main import app

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def test_epoch_is_not_broadcast_in_unauthenticated_responses():
    """验收 1/2/3/4a/4b/4c。"""

    async def main():
        await init_db()
        async with _client() as c:
            A, B = "agent:probe-a", "agent:probe-b"
            acq = await c.post("/api/agent/acquire", json={"name": A, "ttl": 300})
            assert acq.status_code == 200, acq.text
            issued = acq.json().get("epoch")

            # 4a：成功响应**保留** epoch（唯一合法交付点）
            assert issued, ("★ acquire 成功必须交付 epoch（调用方要用它做 fencing）", acq.json())

            # 1：status **键不存在**
            st = (await c.get("/api/agent/status")).json()
            assert "epoch" not in st, ("★ status 不得回显 epoch（它无凭据可读）", st)

            # 2：?raw=true 同上
            raw = (await c.get("/api/agent/status", params={"raw": "true"})).json()
            assert "epoch" not in raw, ("★ ?raw=true 同样不得回显", raw)

            # 3：409 body **键不存在**
            r409 = await c.post("/api/agent/acquire", json={"name": B, "ttl": 300})
            assert r409.status_code == 409, r409.text
            assert "epoch" not in r409.json(), (
                "★ 被占时的 409 不得回显 epoch（修前它连「没拿到租约」的人都给）", r409.json())

            # 4b：issued 可用（拿它续租 ⇒ 200 renewed）
            r = await c.post("/api/agent/acquire", json={"name": A, "ttl": 300, "epoch": issued})
            assert r.status_code == 200 and r.json().get("renewed") is True, (
                "★ 4b：acquire 交付的 epoch 必须真的可用", r.status_code, r.text[:200])

            # 4c ★ 负向：篡改的 epoch ⇒ 409 epoch_stale
            r = await c.post("/api/agent/acquire", json={"name": A, "ttl": 300, "epoch": "x"})
            assert r.status_code == 409, ("★ 4c：篡改的 epoch 必须被拒", r.status_code, r.text[:200])
            assert r.json().get("reason") == "epoch_stale", r.json()

    asyncio.run(main())


def test_policy_states_lease_scope_boundaries():
    """验收 7/8：契约必须写明租约的**适用范围**，且不再用承诺式措辞。"""
    from app.policy import build_policy

    chair = build_policy()["chair"]

    # 7：新段落存在，且**结构化断言键名**（不是 `in json.dumps(...)`）
    b = chair.get("lease_scope_boundaries")
    assert isinstance(b, dict), ("★ 契约必须新增 lease_scope_boundaries 段", list(chair.keys()))
    for k in ("purpose", "actor_is_self_reported", "auditability_is_the_answer", "scope_is_four_endpoints"):
        assert k in b, ("★ 缺边界条目", k, list(b.keys()))

    # 8 ★：不得含**完整短语**「唯一性保证」
    note = chair.get("concurrent_limit_note") or ""
    assert "唯一性保证" not in note, (
        "★ 原文「由租约唯一性保证」是承诺式措辞，与 lease_gate 的代码事实矛盾", note)
    assert "不保证" in note, ("★ 必须**显式**写明它不保证什么", note)

    # ⚠️ 不能污染 lease_anomaly_paths（该段语义是"异常路径"，有专门守卫）
    assert "lease_scope_boundaries" not in chair.get("lease_anomaly_paths", {}), (
        "★ 边界不能塞进 lease_anomaly_paths —— 语义不符，且有专门用例防错插")
