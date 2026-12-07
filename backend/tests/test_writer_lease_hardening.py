"""卡 9e5905e5 / 3cf7c4ac（会长写租约异常路径）—— 9 条缺口的机械判据。

## 为什么这张卡必须修（本轮**真实发生两次**）

会长制 = 写者租约（同一时间只有一名当值）。正常路径早就验过，**异常路径全是洞**，
而"当值者崩溃"是**必然会发生**的事。本轮我本人就两次读到 `holder=<我>` 但
`remaining_seconds: 0` 的**僵死误报** —— 读 status 的 agent 会以为有人在值而退避。

## 9 条缺口与本文件的对应

| 缺口 | 修法 | 本文件用例 |
|---|---|---|
| F-L1 TTL 无上限（可占到 2058） | `MAX_LEASE_TTL=7200` + 超限 **422** | `test_ttl_over_max_is_422` |
| F-L9 `ttl<=0` 也 acquired=true | 非法值 **422** | `test_ttl_non_positive_is_422` |
| F-L5 status 误报僵死持有者 | 过期 ⇒ **视为无租约**（全 null）；`?raw=true` 看僵死 | `test_status_hides_expired_lease` / `test_status_raw_reveals_stale_lease` |
| F-L4 无法续租（本人再 acquire 也 409） | 同一 holder ⇒ **续租** | `test_same_holder_renews` |
| F-L2 无正当接管路径 | 带 `takeover_reason` ⇒ 可接管 | `test_takeover_with_reason_succeeds` |
| F-L3 接管零留痕 | 接管落 `activity(action=lease_takeover)` | `test_takeover_is_audited` |
| F-L6 release 失败静默 200 false | 没释放 ⇒ **409** | `test_release_by_non_holder_is_409` |
| F-L7 release 的 name 无判据 | release 也过 actor 判据 | `test_release_rejects_dirty_name` |
| F-L8 `validate_epoch` 死代码 + naive/aware 比较 | 修好并**接上**（acquire 校验） | `test_stale_epoch_is_rejected` |

## 纪律

判据一律**回读库/响应里的真实值**，不看提示文字；全部在**隔离实例**上跑（临时库 + 子进程），
**绝不碰生产 8010**。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(BACKEND_ROOT))

_TEMPLATE = (
    "import asyncio, os, sys\n"
    "sys.path.insert(0, r'@@BACKEND@@')\n"
    "import app.models\n"  # noqa: F401
    "from app.database import init_db\n"
    "import httpx\n"
    "async def main():\n"
    "    await init_db()\n"
    "    from app.main import app\n"
    "    transport = httpx.ASGITransport(app=app)\n"
    "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
    "@@BODY@@"
    "\nasyncio.run(main())\n"
)


def run_http(body: str) -> subprocess.CompletedProcess[str]:
    script = _TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@", textwrap.indent(bodyscript(body), "        ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-lease-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "lease.db")
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


#: 公共前置：一个 acquire/release/status 的薄封装
HELPERS = r"""
A = "agent:alice"
B = "agent:bob"


async def acq(name, ttl=300, **kw):
    return await c.post("/api/agent/acquire", json={"name": name, "ttl": ttl, **kw})


async def rel(name):
    return await c.post("/api/agent/release", json={"name": name})


async def st(**params):
    return await c.get("/api/agent/status", params=params)
"""


def test_ttl_over_max_is_422():
    """F-L1：超长 TTL 必须 **422**（不静默夹取、更不写进库）。

    修前实测 `ttl=999999999` ⇒ `expires_at=2058-06-09`，期间全员 409。
    判据是**回读库里的 expires_at**（不是只看状态码）—— 确认它没被写进去。
    """
    body = HELPERS + r"""
r = await acq(A, ttl=999999999)
assert r.status_code == 422, (r.status_code, r.text[:200])
assert "上限" in r.text, r.text[:200]
s = await st()
assert s.json()["holder"] is None, s.json()   # 库里没有被写进超长租约
print("TTL-MAX-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "TTL-MAX-OK" in r.stdout, r.stdout[-1500:]


def test_ttl_non_positive_is_422():
    """F-L9：`ttl=0` / 负数必须 422（修前返回 acquired=true，等于"拿到却立刻失效"）。"""
    body = HELPERS + r"""
for bad in (0, -1):
    r = await acq(A, ttl=bad)
    assert r.status_code == 422, (bad, r.status_code, r.text[:200])
print("TTL-ZERO-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "TTL-ZERO-OK" in r.stdout, r.stdout[-1500:]


def test_same_holder_renews():
    """F-L4：同一 holder 再 acquire = **续租**（修前是 409，长任务只能到期后重抢）。"""
    body = HELPERS + r"""
r1 = await acq(A, ttl=300)
assert r1.status_code == 200, r1.text
e1 = r1.json()["epoch"]
r2 = await acq(A, ttl=600)
assert r2.status_code == 200, (r2.status_code, r2.text[:200])
assert r2.json().get("renewed") is True, r2.json()
e2 = r2.json()["epoch"]
assert e2 != e1, "续租应刷新 epoch（它是本次持有的 fencing token）"
s = (await st()).json()
assert s["holder"] == A, s
assert s["remaining_seconds"] > 500, s    # 回读确认 TTL 真的被刷成 600
print("RENEW-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "RENEW-OK" in r.stdout, r.stdout[-1500:]


def test_takeover_with_reason_succeeds():
    """F-L2：被**别人**占着且未过期 + 带理由 ⇒ 可接管（修前只能等到期）。"""
    body = HELPERS + r"""
await acq(A, ttl=300)
blocked = await acq(B, ttl=300)
assert blocked.status_code == 409, (blocked.status_code, blocked.text[:200])   # 没理由 ⇒ 退避
ok = await acq(B, ttl=300, takeover_reason="alice 心跳中断 15 分钟，需要接单")
assert ok.status_code == 200, (ok.status_code, ok.text[:200])
assert ok.json().get("took_over_from") == A, ok.json()
s = (await st()).json()
assert s["holder"] == B, s
print("TAKEOVER-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "TAKEOVER-OK" in r.stdout, r.stdout[-1500:]


def test_takeover_is_audited():
    """F-L3：接管必须**落 activity 留痕**（修前接管前后 activity 0 → 0）。"""
    body = HELPERS + r"""
await acq(A, ttl=300)
await acq(B, ttl=300, takeover_reason="崩溃接管")
r = await c.get("/api/activity", params={"action": "lease_takeover", "size": 50})
j = r.json()
assert j["total"] >= 1, j
row = j["items"][0]
assert row["actor"] == B, row
d = row["detail"] or {}
assert d.get("from_holder") == A and d.get("to_holder") == B, d
assert "崩溃接管" in (d.get("reason") or ""), d
print("AUDIT-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "AUDIT-OK" in r.stdout, r.stdout[-1500:]


def test_status_hides_expired_lease():
    """F-L5（本轮真实踩到两次）：过期租约**不得**在默认 status 里报 holder。

    构造方式：直接 acquire 一个**极短** TTL，然后等它过期（sleep 1.2s）。
    """
    body = HELPERS + r"""
r = await acq(A, ttl=1)
assert r.status_code == 200, r.text
assert (await st()).json()["holder"] == A, "刚拿到就该看到 holder"
await asyncio.sleep(1.4)
s = (await st()).json()
assert s["holder"] is None, ("过期租约不得报 holder（修前的僵死误报）", s)
assert s["remaining_seconds"] == 0, s
print("STATUS-HIDE-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "STATUS-HIDE-OK" in r.stdout, r.stdout[-1500:]


def test_status_raw_reveals_stale_lease():
    """F-L5 的另一半：`?raw=true` 必须**看得见僵死行**（否则"有人崩了"就隐身了）。"""
    body = HELPERS + r"""
await acq(A, ttl=1)
await asyncio.sleep(2.6)   # 留足余量：stale_seconds 是 int() 截断，太短会得 0
raw = (await st(raw="true")).json()
assert raw["holder"] == A, ("raw 应保留僵死行", raw)
assert raw["is_expired"] is True, raw
assert raw["stale_seconds"] >= 1, raw
print("STATUS-RAW-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "STATUS-RAW-OK" in r.stdout, r.stdout[-1500:]


def test_expired_lease_is_reacquirable_by_anyone():
    """过期 ⇒ 任何人可直接拿到（不必走接管）；且**无需** takeover_reason。"""
    body = HELPERS + r"""
await acq(A, ttl=1)
await asyncio.sleep(1.4)
r = await acq(B, ttl=300)
assert r.status_code == 200, (r.status_code, r.text[:200])
assert r.json().get("took_over_from") is None, ("expired is not takeover", r.json())
assert (await st()).json()["holder"] == B
print("REACQ-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "REACQ-OK" in r.stdout, r.stdout[-1500:]


def test_release_by_non_holder_is_409():
    """F-L6：非持有人 release ⇒ **409**（修前 200 {"released": false}，口径与 acquire 不一致）。"""
    body = HELPERS + r"""
await acq(A, ttl=300)
r = await rel(B)
assert r.status_code == 409, (r.status_code, r.text[:200])
assert r.json().get("reason") == "not_holder", r.json()
assert (await st()).json()["holder"] == A, "失败不该动租约"
ok = await rel(A)
assert ok.status_code == 200 and ok.json()["released"] is True, ok.json()
print("RELEASE-409-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "RELEASE-409-OK" in r.stdout, r.stdout[-1500:]


def test_release_rejects_dirty_name():
    """F-L7：release 的 name 也要过 actor 判据（修前脏/空 name 都 200 false）。"""
    body = HELPERS + r"""
for bad in ("", "   ", "agent:x;DROP--"):
    r = await rel(bad)
    assert r.status_code == 422, (bad, r.status_code, r.text[:200])
print("RELEASE-ACTOR-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "RELEASE-ACTOR-OK" in r.stdout, r.stdout[-1500:]


def test_stale_epoch_is_rejected():
    """F-L8：`validate_epoch` 从死代码变成**真判据** —— 拿旧 epoch 续租必须 409。

    这条同时证明它不再有 naive/aware 比较的 TypeError（能跑到判据就是证明）。
    """
    body = HELPERS + r"""
r1 = await acq(A, ttl=300)
old_epoch = r1.json()["epoch"]
# 别人接管 ⇒ A 的旧 epoch 立刻失效
rb = await acq(B, ttl=300, takeover_reason="接管")
r = await acq(A, ttl=300, epoch=old_epoch)
assert r.status_code == 409, (r.status_code, r.text[:200])
assert r.json().get("reason") == "epoch_stale", r.json()
assert (await st()).json()["holder"] == B, "旧持有者不得抢回"
# 现行 epoch 仍可续租
# ★ 方案 B' 第 2 件（卡 d0a2513d）：status **不再回显 epoch** => 改用 acquire 返回的那个。
#   ⚠️ 修前这行是 `cur = (await st()).json()["epoch"]`（**从 status 取**）；
#      在「置 null」那条路下它会拿到 None => 后续 `acq(B, epoch=None)` 等于**不传 epoch**
#      => 该断言退化成「不传 epoch 也能续租」= **判据静默空转**（复核者 angle-b 实测）。
#   => 现在从**接管那次 acquire 的响应**取（那是 epoch 的合法交付点）。
cur = rb.json()["epoch"]
r2 = await acq(B, ttl=600, epoch=cur)
assert r2.status_code == 200 and r2.json().get("renewed") is True, r2.json()
print("EPOCH-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "EPOCH-OK" in r.stdout, r.stdout[-1500:]


def test_concurrent_acquire_has_exactly_one_winner():
    """并发抢（评审不确定点①）：3 个并发 acquire，**只能一个赢**。"""
    body = HELPERS + r"""
import asyncio as _a
res = await _a.gather(acq(A, 300), acq(B, 300), acq("agent:carol", 300))
codes = sorted(r.status_code for r in res)
assert codes == [200, 409, 409], (codes, [r.text[:120] for r in res])
print("CONC-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "CONC-OK" in r.stdout, r.stdout[-1500:]
