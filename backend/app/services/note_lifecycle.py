"""T-44 消费闭环：纸条「消费」结算服务。

模型见 docs/plans/note-lifecycle-notes.md §3（老板 2026-09-11 拍板）：

- 消费 = 该纸条**所有行动路径**全部终态，缺一路径未终态则整体不消费（多路径部分结算）。
  路径A：task（source 或 evidence 引用 note:<id>）→ status ∈ {done, dropped} = 终态
        （dropped 也算消费，老板拍板 ②；inbox/planned/doing 未终态）
  路径B：insight（evidence 引用 note id）→ state=dismissed = 终态；snoozed/new = 未终态；
        state=adopted → 消费点转移到它生成的任务（source=insight:<id>）的终态
  路径C：combo / spec（创意路径）—— 永不消费，不参与判定
- 结算点：tasks done / tasks 转 dropped / insights dismiss(仅 dismissed) 三处调用 settle()。
- ⚠️ 绝不动 is_active —— 那是删除语义（级联作废 combo + 从墙上消失），与消费无关。
"""

import logging
import re
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.insight import Insight
from app.models.note import Note
from app.models.task import Task

logger = logging.getLogger("tridea.note_lifecycle")

TASK_OPEN_STATUSES = ("inbox", "planned", "doing")
INSIGHT_OPEN_STATES = ("new", "snoozed")


def _note_refs_in(source: str | None, evidence: list | None, note_id: str) -> bool:
    """task 是否引用该纸条（source 单值 + evidence 数组，都认 note:<id> 前缀）。"""
    if source and source == f"note:{note_id}":
        return True
    for ev in evidence or []:
        if isinstance(ev, str) and ev == f"note:{note_id}":
            return True
    return False


async def _note_has_open_path(db: AsyncSession, note_id: str) -> bool:
    """反查该纸条是否还有未终态的行动路径。True = 还有活口，不能消费。"""
    # 路径A：引用它的任务里有 open 的吗
    result = await db.execute(select(Task))
    for t in result.scalars().all():
        if t.status in TASK_OPEN_STATUSES and _note_refs_in(t.source, t.evidence, note_id):
            return True
    # 路径B：引用它的建议。insight.evidence 存的是**裸 id**（实测真实库形态，无 note: 前缀）
    result = await db.execute(select(Insight))
    for ins in result.scalars().all():
        if not isinstance(ins.evidence, list):
            continue
        if not any(isinstance(e, str) and (e == note_id or e == f"note:{note_id}") for e in ins.evidence):
            continue
        if ins.state in INSIGHT_OPEN_STATES:
            return True
        if ins.state == "adopted":
            # 消费点转移到 adopt 生成的任务（source=insight:<id>）——它未终态则纸条未消费
            result2 = await db.execute(
                select(Task).where(Task.source == f"insight:{ins.id}")
            )
            for t in result2.scalars().all():
                if t.status in TASK_OPEN_STATUSES:
                    return True
    return False


async def settle_note_consumption(
    db: AsyncSession, note_ids: list[str], reason: str
) -> list[str]:
    """尝试结算一批纸条的消费。返回本次实际置位的 note_id。

    幂等：consumed_at 已非空的纸条跳过。多路径未终态的纸条不置位（等最后一个终态触发）。
    调用方负责 commit（与触发它的业务变更同一事务）。
    """
    settled: list[str] = []
    for nid in dict.fromkeys(note_ids):  # 去重保序
        note = await db.get(Note, nid)
        if not note or note.consumed_at is not None:
            continue
        if not note.is_active:
            # 已软删的纸条不结算消费（删除与消费是两个独立概念）
            continue
        if await _note_has_open_path(db, nid):
            continue
        note.consumed_at = datetime.utcnow()
        note.consumed_reason = reason
        settled.append(nid)
    if settled:
        logger.info(
            "consumed %d note(s): %s (reason=%s)", len(settled), settled, reason
        )
    return settled


def extract_note_refs(source: str | None, evidence: list | None) -> list[str]:
    """从 task 的 source/evidence 里抽全部 note id（结算点取引用集合用）。"""
    ids: list[str] = []
    if source and source.startswith("note:"):
        ids.append(source[len("note:"):])
    for ev in evidence or []:
        if isinstance(ev, str) and ev.startswith("note:"):
            ids.append(ev[len("note:"):])
    return ids


async def extract_task_note_refs(
    db: AsyncSession, source: str | None, evidence: list | None
) -> list[str]:
    """done / dropped 结算点的引用集合（卡 4c42a0ae；dropped 点由卡 13733fc7 接入）——
    在 extract_note_refs 之上**回溯 insight 来源链**。

    为什么：adopted 建议（insight）落成任务后，消费点转移到任务（`source=insight:<id>`）；
    任务 done / dropped 时原 `extract_note_refs` 只认 `note:` 前缀 ⇒ 对这类任务返回空 ⇒
    「dismiss 先行 + 任务终态收尾」的链上，最后一个终态事件永远触发不了结算，
    纸条永久卡未消耗（实测案例：note 17e42546 ← 048ccf0f[adopted→任务已 done] +
    0ff2c4ec[dismissed]）。

    回溯规则（只在 `source=insight:<id>` 时触发）：
    - 该建议 `evidence` 的每一项：裸 id（真实库实测形态）或 `note:<id>` 前缀，
      逐个经 Note 表存在性校验后计入 —— 非纸条引用（task:/combo:/spec: 等）不计；
    - 该建议 `rationale` 正文里的 `note:<id>` 字面引用，同样经存在性校验后计入。
    「无其他 open 路径才置位」的既有语义不变（settle_note_consumption 原样把关）。
    """
    ids = extract_note_refs(source, evidence)
    if not (source and source.startswith("insight:")):
        return list(dict.fromkeys(ids))
    ins = await db.get(Insight, source[len("insight:"):])
    if ins is None:
        return list(dict.fromkeys(ids))
    for ev in ins.evidence or []:
        if not isinstance(ev, str):
            continue
        cand = ev[len("note:"):] if ev.startswith("note:") else ev
        if cand and await db.get(Note, cand):
            ids.append(cand)
    for m in re.finditer(r"note:([0-9a-fA-F-]{6,})", ins.rationale or ""):
        cand = m.group(1)
        if await db.get(Note, cand):
            ids.append(cand)
    return list(dict.fromkeys(ids))
