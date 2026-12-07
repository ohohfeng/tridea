"""文件处置（P3）：把处置决策变成可执行的 work_item，并校验执行前置条件。

## 铁律（跨期红线，每一条都有来源）

     1. **AI delete 必须有人工或逐版本外置复核批次授权** —— 政策 A（req 581）
        与后续外置 AI 复核（req 1101/1102/1104）。批外一律拒绝。
        外置批次不放宽 >7d，版本绑定在 resolve/enqueue/executor 重验；
        声明不是共享 token 背后模型身份的密码学认证。
    2. **未逾期（content_age <= 7d）AI 无法处置** —— 用户第 4 条。
       ⚠️ 例外（同一依据）：批内文件的闸 2/3 由人工预批准覆盖 —— 人建批时
       已逐个见过，AI 不再重复判「来源/逾期」；闸 4（终态）/闸 5（硬链接组）
       **不被批次覆盖**。
    3. **unknown 来源且无 path_rule ⇒ 谁都不许处置** —— 2026-11-05 裁决。
       （批内 agent delete 例外，见铁律 2 的依据说明；人工行为完全不变。）
    4. **容器对 /host-ai 只读**（实测写文件返回 Errno 30）⇒ 写盘动作只能在宿主执行。
    5. **junction 一律拒绝**，不做识别后穿透（AGENTS 铁律：历史事故是递归删除穿透 junction）。
    6. **delete 两阶段**：先 archive 保留 7 天，再真删。

## 为什么处置要走 work_items 而不是直接做

本仓已有领取制队列（lease_by / lease_expires_at / 3 次失败进 dead_letter），
给 agent 用的。处置任务复用它有三个好处：

  · 租约 —— 执行器崩了任务自动回 pending，不会卡死
  · attempts —— 连续失败 3 次进 dead_letter，不会无限重试烧磁盘
  · 留痕 —— 谁领的、什么时候、结果是什么，都在表里

新造一套队列是纯浪费，而且会和既有的抢同一批语义。
"""

from __future__ import annotations

import hashlib
import logging
import os
import stat
from dataclasses import dataclass
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import case, func, select as _sel
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import default_data_dir, to_host_path
from app.models.file_scan import (
    DisposeApprovalBatch,
    DisposeApprovalBatchItem,
    FileEntry,
    FileLocation,
)
from app.models.work import WorkItem
from app.services import file_external_review

logger = logging.getLogger("tridea.file_dispose")

ACTION_KEEP = "keep"
ACTION_ARCHIVE = "archive"
ACTION_DELETE = "delete"
ACTIONS = {ACTION_KEEP, ACTION_ARCHIVE, ACTION_DELETE}

OVERDUE_DAYS = 7
DELETE_GRACE_DAYS = 7

ARCHIVE_ROOT = os.environ.get("TRIDEA_ARCHIVE_ROOT") or str(default_data_dir() / "archive")

CATEGORIES = ["文档", "图片", "数据", "代码", "压缩包", "音视频", "构建产物", "其他"]

# ── 预批准批次（政策 A，req 台账 581）──────────────────────────────────
#: 批次三态（与 models.DisposeApprovalBatch.status 同源）。
BATCH_OPEN = "open"
BATCH_EXHAUSTED = "exhausted"
BATCH_CLOSED = "closed"
#: 成员的「已处理完」集合：这些状态下决策已落定 / 路径已离开待办，
#: 不再消耗批次授权。remaining（未处理完）= 成员总数 - 已处理完。
BATCH_SETTLED_STATUSES = ("approved", "executed", "disposed", "kept", "missing")


@dataclass
class PrecheckResult:
    ok: bool
    reason: str = ""
    detail: dict | None = None


def archive_target(host_path: str, category: str, sha256: str, now: datetime | None = None) -> str:
    """算归档目标路径。纯函数，可单测。

    树形：X:/Workspace/_archive/temp/<category>/<yyyy-mm>/<name>[__<sha8>].<ext>

    为什么用 sha8 后缀而不是 (1)(2)：
    同名冲突时 (1) 这类后缀会随删除/重建不断变，无法与内容对应；
    sha8 让「这个文件名」直接指向内容，且天然去重。
    """
    now = now or datetime.utcnow()
    name = os.path.basename((host_path or "").replace("\\", "/"))
    stem, ext = os.path.splitext(name)
    ym = f"{now:%Y-%m}"
    base = f"{ARCHIVE_ROOT}/{category}/{ym}"
    if not sha256:
        return f"{base}/{name}"
    return f"{base}/{stem}__{sha256[:8]}{ext}"


def content_age_days(mtime: float | None, now: datetime | None = None) -> float | None:
    """内容年龄 = now - mtime。不是 first_seen（首扫会把 first_seen 洗成今天）。"""
    if not mtime:
        return None
    now = now or datetime.utcnow()
    return (now - datetime.utcfromtimestamp(mtime)).total_seconds() / 86400.0


def precheck(
    loc: FileLocation,
    entry: FileEntry | None,
    actor: str,
    action: str,
    *,
    now: datetime | None = None,
    agent_delete_authorized: bool = False,
) -> PrecheckResult:
    """执行/入队前的全部硬闸。任何一条不过就不许动。

    这些闸在 API 层（/decide）已经拦过一次，这里是执行前再拦一次 ——
    因为决策与执行之间可能隔了几小时，磁盘可能变了。

    `agent_delete_authorized`：API 层已经用 resolve_agent_delete_batch 判过
    「这条 location 在开放预批准批次里」时传 True（闸 1 第二道防线的二值形态）。
    纯函数缺省 False —— 没有批次授权的 AI delete 一律拒绝。
    """
    if action not in ACTIONS:
        return PrecheckResult(False, "invalid_action", {"allowed": sorted(ACTIONS)})

    is_agent = isinstance(actor, str) and actor.startswith("agent:")

    # 批内 agent delete = 已被人工预批准的删除决策。
    # ⚠️ 覆盖依据是**人工预批准**（人创建批次时逐个见过批内文件），不是 AI 自主
    #    —— AI 只是替人执行「人已经批过」的删除。闸 2/3 因此被覆盖；闸 4/5 不被覆盖。
    batch_delete = is_agent and action == ACTION_DELETE and agent_delete_authorized

    # 闸 1：AI delete 必须落在人工预批准批次内（政策 A · req 台账 581）。
    # 旧语义「AI 没有 delete 权限」已被批次制替代：人工建批时逐个见过批内文件，
    # 所以批内放行的依据是**人工预批准**，不是 AI 自主。批外一律拒绝。
    # 「不在批次 / 耗尽 / 关闭」三种错误码的区分由 API 层
    # resolve_agent_delete_batch 完成；本函数只做执行前的二值复判。
    if is_agent and action == ACTION_DELETE and not agent_delete_authorized:
        return PrecheckResult(False, "not_in_approval_batch", {
            "message": "AI delete 必须有人工预批准批次授权；批外一律 422",
        })

    # 闸 2/3：批内 agent delete 由批次批准覆盖（依据见上）；其余路径原样。
    if not batch_delete:
        # 闸 2：unknown 来源且无规则
        if (loc.origin_kind or "unknown") == "unknown" and not loc.matched_rule_id:
            return PrecheckResult(False, "unknown_origin")

        # 闸 3：逾期才能让 AI 处置
        age = content_age_days(loc.mtime, now)
        if is_agent and age is not None and age <= OVERDUE_DAYS:
            return PrecheckResult(False, "not_overdue", {"content_age_days": round(age, 2)})

    # 闸 4：终端状态
    if loc.status in ("executed", "disposed", "missing"):
        return PrecheckResult(False, "terminal_state", {"status": loc.status})

    # 闸 5：硬链接组 —— **组内只剩本行才允许**（否则删一条影响另一条）
    #
    # ⚠️ 第一版写成「有 hardlink_group 就拒」是错的：每条 location 都有 group
    #    （它就是个 st_dev:st_ino 标识），那样等于**永远拒绝一切处置**。
    #    正确判据是「组内是否还有别的行」—— 需要查库，所以放在下面的 async 处。

    return PrecheckResult(True)


async def precheck_with_db(
    session: AsyncSession,
    loc: FileLocation,
    entry: FileEntry | None,
    actor: str,
    action: str,
    *,
    now: datetime | None = None,
    agent_delete_authorized: bool = False,
) -> PrecheckResult:
    """带库查询的预检（在 precheck 之上补硬链接组判定）。

    `agent_delete_authorized` 原样透传给 precheck（闸 1 的批次授权二值形态，
    由 API 层先经 resolve_agent_delete_batch 判定）。
    """
    base = precheck(loc, entry, actor, action, now=now,
                    agent_delete_authorized=agent_delete_authorized)
    if not base.ok:
        return base

    # 闸 5（补齐）：组内必须只剩本行
    if action in (ACTION_ARCHIVE, ACTION_DELETE) and loc.hardlink_group:
        from sqlalchemy import func, select as _sel
        siblings = (await session.execute(
            _sel(func.count()).select_from(FileLocation).where(
                FileLocation.hardlink_group == loc.hardlink_group,
                FileLocation.id != loc.id,
                FileLocation.status.notin_(["disposed"]),
            )
        )).scalar() or 0
        if siblings > 0:
            return PrecheckResult(False, "hardlink_group_shared", {
                "hardlink_group": loc.hardlink_group, "siblings": siblings,
                "message": "同一 inode 还有别的路径；处置任一条都会影响另一条",
            })
    return PrecheckResult(True)

async def enqueue_dispose(
    session: AsyncSession,
    loc: FileLocation,
    entry: FileEntry | None,
    action: str,
    by: str,
    reason: str = "",
    *,
    approval_batch_id: str | None = None,
) -> WorkItem:
    """把一次处置决策落成 work_item（等宿主执行器来领）。

    返回新建的 WorkItem。不执行任何文件操作 —— 本模块全程只读。
    `approval_batch_id`：agent delete 经预批准批次授权时必带 —— 执行器闸 6
    按它放行（payload 级审计：这条 delete 是哪个批次批的）。
    """
    target = None
    if action == ACTION_ARCHIVE and entry is not None:
        target = archive_target(loc.host_path, entry.category or "其他", entry.sha256)

    payload = {
        "action": action,
        "host_path": loc.host_path,
        "sha256": (entry.sha256 if entry else None),
        "size": (entry.size if entry else None),
        "category": (entry.category if entry else None),
        "target_path": target,
        "reason": reason,
        "by": by,
        "content_age_days": round(content_age_days(loc.mtime) or 0, 2),
    }
    if approval_batch_id:
        payload["approval_batch_id"] = approval_batch_id
        batch = await session.get(DisposeApprovalBatch, approval_batch_id)
        if batch is not None:
            reviewed = await file_external_review.binding(session, batch, loc.id, pending=True)
            if reviewed is not None:
                payload["external_review"] = reviewed

    item = WorkItem(
        work_type=f"file_{action}",
        target_type="file_location",
        target_id=loc.id,
        status="pending",
        payload=payload,
    )
    session.add(item)
    loc.status = "approved"
    loc.decision = action
    loc.decided_by = by
    loc.decided_at = datetime.utcnow()
    loc.decided_reason = reason
    loc.archived_to = target
    await session.flush()
    return item


# ── 预批准批次判定（闸 1 的授权面 · 政策 A，req 台账 581）────────────────


async def batch_member_counts(session: AsyncSession, batch_id: str) -> dict:
    """批次进度（单条 SQL 聚合）：total / approved / processed / remaining。

    · approved  = status == 'approved'（delete 已批准、等执行器）
    · processed = status in ('executed', 'disposed')（执行完成）
    · remaining = 状态不在已处理完集合 且 decision 为空（还在等决策）
    其余成员（kept / missing 等）计入 settled_other（total - 前三者）。
    location 行意外缺失（理论上不发生，location 不删行）按已处理完计 —— 不让
    一条悬空成员永久撑住批次授权。
    """
    row = (await session.execute(
        _sel(
            func.count(DisposeApprovalBatchItem.id),
            func.sum(case((FileLocation.status == "approved", 1), else_=0)),
            func.sum(case((FileLocation.status.in_(("executed", "disposed")), 1), else_=0)),
            func.sum(case(
                (
                    FileLocation.status.notin_(BATCH_SETTLED_STATUSES)
                    & FileLocation.decision.is_(None),
                    1,
                ),
                else_=0,
            )),
        )
        .select_from(DisposeApprovalBatchItem)
        .outerjoin(FileLocation, FileLocation.id == DisposeApprovalBatchItem.location_id)
        .where(DisposeApprovalBatchItem.batch_id == batch_id)
    )).fetchone()
    total = int(row[0] or 0)
    approved = int(row[1] or 0)
    processed = int(row[2] or 0)
    remaining = int(row[3] or 0)
    return {
        "total": total, "approved": approved, "processed": processed,
        "remaining": remaining,
        "settled_other": max(0, total - approved - processed - remaining),
    }


async def settle_batch_if_exhausted(session: AsyncSession, batch: DisposeApprovalBatch) -> bool:
    """open 批次 remaining==0 ⇒ 翻转为 exhausted（幂等）。返回是否翻转。"""
    if batch.status != BATCH_OPEN:
        return False
    counts = await batch_member_counts(session, batch.id)
    if counts["remaining"] > 0:
        return False
    batch.status = BATCH_EXHAUSTED
    await session.flush()
    return True


async def settle_open_batches_for_location(session: AsyncSession, location_id: str) -> int:
    """这条 location 所在的**全部 open 批次**做一次耗尽翻转（decide 成功后调用）。

    无论决策出自谁（agent 批内 delete / 人工 keep / 人工 delete）—— 成员一旦
    处理完，批次就该立即回到耗尽态，不能等下一次查询才翻转。
    """
    rows = (await session.execute(
        _sel(DisposeApprovalBatch)
        .join(DisposeApprovalBatchItem,
              DisposeApprovalBatchItem.batch_id == DisposeApprovalBatch.id)
        .where(DisposeApprovalBatchItem.location_id == location_id)
        .where(DisposeApprovalBatch.status == BATCH_OPEN)
    )).scalars().unique().all()
    n = 0
    for b in rows:
        if await settle_batch_if_exhausted(session, b):
            n += 1
    return n


async def resolve_agent_delete_batch(
    session: AsyncSession,
    location_id: str,
    *,
    batch_id: str | None = None,
) -> tuple[DisposeApprovalBatch | None, str]:
    """闸 1（政策 A）：判定「这条 location 的 agent delete 是否有人工预批准」。

    返回 (批次, reason)。授权成立 ⇒ (批次, "")；否则 (None, reason)：
      - ``not_in_approval_batch`` —— 不在任何预批准批次里；
      - ``batch_exhausted`` —— 在批次里，但批次已耗尽（成员全部处理完）；
      - ``batch_closed`` —— 在批次里，但批次已被人工关闭；
      - ``batch_not_found`` —— 显式引用的批次 id 不存在（仅 body 带
        approval_batch_id 时可能出现）。

    判据（授权面只有这一个）：∃ 批次 b，b.status == 'open' 且 b 包含该 location。
    同一 location 可以有多条历史成员行（关闭/耗尽的旧批次不阻挡重新入批）——
    只认 open 批次。open 批次 remaining==0 时惰性翻转为 exhausted（写库）：
    成员被 decide 之外的路径（reaper 判 missing、人工 decide keep）处理完时，
    耗尽也要立即生效，不能等下一次 GET。
    """
    if batch_id is not None:
        batch = (await session.execute(
            _sel(DisposeApprovalBatch).where(DisposeApprovalBatch.id == batch_id)
        )).scalar_one_or_none()
        if batch is None:
            return None, "batch_not_found"
        member = (await session.execute(
            _sel(DisposeApprovalBatchItem).where(
                DisposeApprovalBatchItem.batch_id == batch.id,
                DisposeApprovalBatchItem.location_id == location_id,
            )
        )).scalar_one_or_none()
        if member is None:
            return None, "not_in_approval_batch"
        if batch.status == BATCH_OPEN:
            if await settle_batch_if_exhausted(session, batch):
                return None, "batch_exhausted"
            await file_external_review.binding(session, batch, location_id, pending=True)
            return batch, ""
        return None, ("batch_exhausted" if batch.status == BATCH_EXHAUSTED else "batch_closed")

    # 反查：这条 location 在哪些批次里（含历史）。开放批次优先，最新的先看。
    rows = (await session.execute(
        _sel(DisposeApprovalBatch)
        .join(DisposeApprovalBatchItem,
              DisposeApprovalBatchItem.batch_id == DisposeApprovalBatch.id)
        .where(DisposeApprovalBatchItem.location_id == location_id)
        .order_by(DisposeApprovalBatch.created_at.desc(), DisposeApprovalBatch.id)
    )).scalars().unique().all()
    if not rows:
        return None, "not_in_approval_batch"
    reason_fallback = ""
    for batch in rows:
        if batch.status != BATCH_OPEN:
            if not reason_fallback:
                reason_fallback = (
                    "batch_exhausted" if batch.status == BATCH_EXHAUSTED else "batch_closed")
            continue
        if await settle_batch_if_exhausted(session, batch):
            # open 但 remaining==0：惰性翻转为 exhausted，不再授权。
            if not reason_fallback:
                reason_fallback = "batch_exhausted"
            continue
        await file_external_review.binding(session, batch, location_id, pending=True)
        return batch, ""
    return None, (reason_fallback or "not_in_approval_batch")


async def work_item_batch_authorized(session: AsyncSession, item: WorkItem) -> bool:
    """执行器闸 6 的批内放行判据：payload 带 approval_batch_id 且成员关系成立。

    ⚠️ **不要求批次此刻仍是 open** —— 关闭/耗尽只拦**新决策**（decide 422）；
    已经 enqueue 的 work_item 是「人工预批准 + AI decide 已过闸」的产物，
    继续执行（与「approved = 已批准等执行」同一口径）。拒绝它只会把在途
    任务卡死成 failed，授权并没有被撤回。
    """
    batch_id = (item.payload or {}).get("approval_batch_id")
    if not batch_id or not item.target_id:
        return False
    member = (await session.execute(
        _sel(DisposeApprovalBatchItem).where(
            DisposeApprovalBatchItem.batch_id == batch_id,
            DisposeApprovalBatchItem.location_id == item.target_id,
        )
    )).scalar_one_or_none()
    if member is None:
        return False
    batch = (await session.execute(
        _sel(DisposeApprovalBatch).where(DisposeApprovalBatch.id == batch_id)
    )).scalar_one_or_none()
    if batch is None:
        return False
    try:
        reviewed = await file_external_review.binding(session, batch, item.target_id, pending=False)
    except HTTPException:
        return False
    if reviewed is None:
        return "external_review" not in (item.payload or {})  # 不允许在途外部复核降级为 legacy。
    payload = item.payload or {}
    loc = await session.get(FileLocation, item.target_id)
    return (payload.get("external_review") == reviewed and payload.get("action") == ACTION_DELETE
            and payload.get("host_path") == loc.host_path and payload.get("sha256") == reviewed["sha256"]
            and payload.get("size") == reviewed["size"] and payload.get("by") == loc.decided_by
            and payload.get("by") == reviewed["reviewer"]
            and loc.status == "approved" and loc.decision == ACTION_DELETE)


def resolve_host_path(host_path: str, host_prefix: str | None = None) -> str:
    """宿主路径 -> 可读路径。

    生产：X:/Workspace/x -> /host-ai/x（容器只读挂载）
    测试：env TRIDEA_FILE_SCAN_BASE 给出的目录直接当根（免挂载、免猜映射）
    """
    override = os.environ.get("TRIDEA_FILE_SCAN_BASE")
    if override:
        name = os.path.basename((host_path or "").replace("\\", "/"))
        return os.path.join(override, name)
    return to_host_path(host_path, host_prefix)


def verify_host_file(
    host_path: str,
    expected_sha256: str | None,
    *,
    host_prefix: str | None = None,
) -> PrecheckResult:
    """宿主侧执行前的最终校验（读真实字节，不信 DB）。

    判据（任一不成立就拒）：
      ① 不是链接/junction（AGENTS 铁律：递归删除穿透 junction 是历史事故）
      ② 是普通文件（S_ISREG）
      ③ 现场 sha256 == 记录的 sha256
    """
    real = resolve_host_path(host_path, host_prefix)
    try:
        st = os.lstat(real)
    except OSError as exc:
        return PrecheckResult(False, "not_found", {"error": str(exc)[:200]})

    if stat.S_ISLNK(st.st_mode):
        return PrecheckResult(False, "is_symlink")
    if not stat.S_ISREG(st.st_mode):
        return PrecheckResult(False, "not_regular_file")

    if expected_sha256:
        try:
            h = hashlib.sha256()
            with open(real, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
        except OSError as exc:
            return PrecheckResult(False, "unreadable", {"error": str(exc)[:200]})
        if h.hexdigest() != expected_sha256:
            return PrecheckResult(False, "sha_mismatch", {
                "expected": expected_sha256, "actual": h.hexdigest(),
            })

    return PrecheckResult(True, detail={"size": st.st_size})
