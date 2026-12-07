"""写者全局单写者租约服务 —— v4.0 P3（§5.3.4 外部 agent 互斥）。

串行写入保护（多外部 agent 并发写，见 §R13）：单行租约表 + acquire/完整校验。
epoch = holder + 获取时间戳（§5.3.11 简化定案，不做严格单调计数）。

语义：
- acquire：无租约或已过期 → 抢占成功（写 holder + epoch + acquired_at + expires_at），
  返回 acquired=True；
  被占用（未过期）→ 返回 acquired=False + holder + remaining_seconds，
  CLI 退出码非 0，退避不硬抢。
- release：持有人匹配才释放（清空单行）。
- status：返回当前租约状态（或 null）。

时间契约（铁律 #9）：一律 aware UTC。

## 卡 9e5905e5 / 3cf7c4ac（2026-10-02 会长当值轮）：异常路径收口

修前 9 条缺口（F-L1…L9），本轮逐条处置。核心三条：

· **F-L1 TTL 无上限**：ttl=999999999 ⇒ expires_at=2058 ⇒ 全员 409 直到 2058。
  ⇒ MAX_LEASE_TTL 夹取 + ttl<=0 **422**（不再"拿到却等于没拿"）。
· **F-L5 status 误报僵死持有者**（本轮**真实发生两次**）：租约已过期，GET /api/agent/status
  仍报 holder=<某人>（只是 remaining_seconds=0）⇒ 读 status 的 agent 以为有人在值而退避。
  ⇒ 过期即视为**无租约**（status 返回 None），并新增 is_expired / stale_seconds 两个
    机读字段供"想看到僵死行"的调用方使用。
· **F-L2/L4 无接管、无法续租**：未到期时只有"等 TTL"一条路；持有人本人再 acquire 也 409。
  ⇒ 持有人**续租**（本人 acquire = 刷新 TTL，不再是 409）；**接管**需显式 takeover_reason
    并**落 activity 留痕**（lease_takeover）—— 从"全员停摆"变成"可接管且可审计"。

其余六条：F-L3 接管留痕（见上）；F-L6 release 失败口径统一（**409** 而非 200 false；复核者 2026-10-04 指出此处原写 422 是笔误）；
F-L7 release 也过 actor 判据；F-L8 validate_epoch 死代码 + naive/aware 比较 ⇒ 修好并接上
（acquire 时校验）；F-L9 ttl<=0 ⇒ 422。
"""

from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import MAX_LEASE_TTL, WRITER_LEASE_TTL
from app.models.work import WriterLease

# 固定单行 id（全局唯一写者锁）
LEASE_ID = "writer-lease-singleton"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime | None) -> datetime | None:
    """SQLite 回读会丢失 tzinfo（naive）。我们写入的始终是 aware UTC，故 naive 视为 UTC。"""
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _clamp_ttl(ttl: int) -> int:
    """F-L1 / F-L9：TTL 必须落在 [1, MAX_LEASE_TTL]。

    修前 `ttl` 直接相加且无 ge/le ⇒ `ttl=999999999` 实测把 `expires_at` 推到 **2058-06-09**，
    期间**全员 409**；而 `ttl=0`/负数返回 `acquired: true`（"拿到"却等于没拿，因为立刻过期）。
    这里 fail-loud：非法值 **422**（与 claim 缺 by 同范式），不静默夹取 ——
    静默夹取会让调用方以为自己拿到了 30 天，实际只有 2 小时。
    """
    if not isinstance(ttl, int) or ttl <= 0:
        raise HTTPException(
            status_code=422,
            detail=f"ttl 必须是正整数秒（收到 {ttl!r}）—— ttl<=0 等于「拿到却立刻失效」，不接受",
        )
    if ttl > MAX_LEASE_TTL:
        raise HTTPException(
            status_code=422,
            detail=(
                f"ttl={ttl} 超过上限 {MAX_LEASE_TTL} 秒（{MAX_LEASE_TTL // 3600} 小时）—— "
                "租约是「临时独占」，超长 TTL 会让当值者崩溃后**全员停摆到 TTL 到期**；"
                "要长时间当值请**续租**（同一 holder 再 acquire 即刷新 TTL）"
            ),
        )
    return ttl


async def _ensure_row(db: AsyncSession) -> WriterLease:
    """取或建单行租约记录。

    ⚠️ **并发安全**（本卡测试 `test_concurrent_acquire_has_exactly_one_winner` 当场抓到）：
    修前是「`db.get` 查不到就 `db.add` + `flush`」—— 三个并发 acquire 同时查不到 ⇒ 同时 INSERT
    ⇒ `IntegrityError: UNIQUE constraint failed: writer_lease.id` ⇒ **500**。
    修法：**先 INSERT OR IGNORE**（SQLite 原子），再读回。这样并发时只有一个真的插入，
    其余静默跳过，随后大家都读同一行 —— 由后续的"是否被占用"判据决定谁赢。
    """
    await db.execute(
        text("INSERT OR IGNORE INTO writer_lease (id) VALUES (:lid)"),
        {"lid": LEASE_ID},
    )
    await db.flush()
    row = await db.get(WriterLease, LEASE_ID)
    if row is None:  # pragma: no cover —— INSERT OR IGNORE 之后不可能发生；留着 fail-loud
        raise RuntimeError(f"writer_lease 单行 {LEASE_ID} 既插不进也读不到 —— 库状态异常")
    return row


def _is_expired(row: WriterLease, now: datetime) -> bool:
    """持有者为空、或 expires_at 已过 ⇒ 视为**无租约**（F-L5 的核心判据）。

    修前 `status()` 只看 `holder is not None` ⇒ 过期租约仍报 holder（本轮实测两次：
    `remaining_seconds: 0` 但 `holder` 有值）⇒ 读 status 的 agent 以为有人在值而退避。
    """
    if row.holder is None:
        return True
    exp = _as_utc(row.expires_at)
    return exp is None or exp <= now


async def acquire(
    db: AsyncSession,
    *,
    holder: str,
    ttl: int = WRITER_LEASE_TTL,
    takeover_reason: str | None = None,
) -> dict:
    """尝试抢占写者租约（含**续租**与**接管**）。

    返回 {"acquired": bool, ...}。三种成功路径：
      ① 无租约 / 已过期 ⇒ 直接拿到；
      ② **同一 holder** ⇒ **续租**（刷新 TTL；F-L4：修前本人再 acquire 也 409）；
      ③ 被**别人**占着且未过期 + 给了 `takeover_reason` ⇒ **接管**（F-L2），
         返回体带 `took_over_from` 供调用方留痕。

    被占且没给理由 ⇒ acquired=False（调用方退避，CLI 非 0 退出）。
    """
    ttl = _clamp_ttl(ttl)
    now = _now()
    row = await _ensure_row(db)

    if not _is_expired(row, now):
        if row.holder == holder:
            # ② 续租：同一持有者刷新到期时间（epoch 也刷新 —— 它是"本次持有"的 fencing token）
            row.epoch = f"{holder}:{now.timestamp()}"
            row.acquired_at = now
            row.expires_at = now + timedelta(seconds=ttl)
            await db.flush()
            return {"acquired": True, "epoch": row.epoch, "renewed": True}
        reason = (takeover_reason or "").strip()
        if not reason:
            remaining = int((_as_utc(row.expires_at) - now).total_seconds())
            await db.flush()
            # ★ **方案 B' 第 2 件：409 不再回显 epoch**。
            #    修前**连「没拿到租约」的人都拿得到**现任持有者的 epoch（复核者实测）=>
            #    那是三条泄漏通道里最隐蔽的一条（失败响应通常不被当作信息面）。
            return {
                "acquired": False,
                "holder": row.holder,
                "remaining_seconds": remaining,
            }
        # ③ 接管：显式理由 ⇒ 抢占（留痕由调用方写 activity）
        previous = row.holder
        row.holder = holder
        row.epoch = f"{holder}:{now.timestamp()}"
        row.acquired_at = now
        row.expires_at = now + timedelta(seconds=ttl)
        await db.flush()
        return {"acquired": True, "epoch": row.epoch, "took_over_from": previous,
                "takeover_reason": reason}

    # ① 无租约 / 已过期（含僵死行）⇒ 直接拿到
    epoch = f"{holder}:{now.timestamp()}"
    row.holder = holder
    row.epoch = epoch
    row.acquired_at = now
    row.expires_at = now + timedelta(seconds=ttl)
    await db.flush()
    return {"acquired": True, "epoch": epoch}


async def release(db: AsyncSession, *, holder: str) -> bool:
    """释放租约：仅持有人可释放。返回是否实际释放。

    ⚠️ F-L6：**"没释放"不再是静默 200 false** —— 调用方（端点）据此返回 409，
    与 acquire 的失败口径统一（都是"你没拿到/没持有"）。
    """
    row = await db.get(WriterLease, LEASE_ID)
    if row is None or row.holder is None:
        return False
    if row.holder != holder:
        return False
    row.holder = None
    row.epoch = None
    row.acquired_at = None
    row.expires_at = None
    await db.flush()
    return True


async def status(db: AsyncSession) -> dict | None:
    """当前租约状态；**过期视为无租约**（返回 None）。

    F-L5：修前只看 holder 非空 ⇒ 过期租约仍报 holder，读 status 的 agent 误以为有人在值。
    现在过期即返回 None。想**看到**僵死行的调用方请用 `status_raw()`。
    """
    row = await db.get(WriterLease, LEASE_ID)
    if row is None or _is_expired(row, _now()):
        return None
    return _status_dict(row)


async def status_raw(db: AsyncSession) -> dict | None:
    """**不过滤过期**的租约状态 + 两个机读字段（is_expired / stale_seconds）。

    为什么保留它：`status()` 的"过期即 None"解决了误报，但也让"**有人崩了没释放**"这件事
    看不见了。这个函数让巡检/看板能区分三种情形：无租约 / 正常持有 / **僵死持有**。
    """
    row = await db.get(WriterLease, LEASE_ID)
    if row is None or row.holder is None:
        return None
    d = _status_dict(row)
    now = _now()
    exp = _as_utc(row.expires_at)
    d["is_expired"] = _is_expired(row, now)
    d["stale_seconds"] = max(int((now - exp).total_seconds()), 0) if exp else 0
    return d


def _status_dict(row: WriterLease) -> dict:
    now = _now()
    exp = _as_utc(row.expires_at)
    remaining = int((exp - now).total_seconds()) if exp else 0
    return {
        "holder": row.holder,
        "epoch": row.epoch,
        "acquired_at": row.acquired_at.isoformat() if row.acquired_at else None,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "remaining_seconds": max(remaining, 0),
    }


async def validate_epoch(db: AsyncSession, *, epoch: str) -> bool:
    """写操作前校验 epoch 未过期（防僵尸写入）。

    F-L8：修前它是**死代码**（全仓仅自身定义一处命中），且 `:126` 用 naive `row.expires_at`
    与 aware `_now()` 比较 ⇒ SQLite 回读下会 **TypeError**。现在：
      · 用 `_as_utc()` 归一（与其它路径同一判据）；
      · 真正接上 —— `acquire` 的续租路径会校验传入 epoch（见端点层）。
    """
    row = await db.get(WriterLease, LEASE_ID)
    if row is None or row.epoch != epoch:
        return False
    exp = _as_utc(row.expires_at)
    return exp is not None and exp > _now()
