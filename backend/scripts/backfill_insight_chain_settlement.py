#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Idempotently settle note-consumption references for terminal tasks sourced from insights. Reuse the shared reference extractor and settlement predicate; open alternate paths remain unconsumed. Default mode is dry-run, --apply writes and records activity. --task selects one target, and --by supplies the audit actor. Validate against an isolated database before using an authorized maintenance workflow."""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import select  # noqa: E402

from app.database import async_session  # noqa: E402
from app.models.task import Task  # noqa: E402
from app.services.activity import record_activity  # noqa: E402
from app.services.note_lifecycle import (  # noqa: E402
    extract_task_note_refs,
    settle_note_consumption,
)

# 扫描的终态 → 补结算标记卡号（done 腿 4c42a0ae 原样保留；dropped 腿 13733fc7）
SCAN_STATUSES = {"done": "4c42a0ae", "dropped": "13733fc7"}


async def main() -> int:
    ap = argparse.ArgumentParser(description="insight 来源链纸条消费补结算（卡 4c42a0ae / 13733fc7）")
    ap.add_argument("--apply", action="store_true",
                    help="真正置位（默认 dry-run：只报告将置位哪些，不写库）")
    ap.add_argument("--task", default=None, help="只处理指定 task_id（定向补结算）")
    ap.add_argument("--by", default="agent:maintenance", help="activity 留痕 actor")
    args = ap.parse_args()

    async with async_session() as db:
        stmt = select(Task).where(Task.status.in_(tuple(SCAN_STATUSES)),
                                  Task.source.like("insight:%"))
        if args.task:
            stmt = stmt.where(Task.id == args.task)
        tasks = (await db.execute(stmt)).scalars().all()
        if not tasks:
            print("no done/dropped tasks with source=insight:* —— 无需补结算")
            return 0

        total_settled: list[str] = []
        report: list[str] = []
        by_status = {s: 0 for s in SCAN_STATUSES}
        for t in tasks:
            by_status[t.status] += 1
            card = SCAN_STATUSES[t.status]
            ins_id = (t.source or "")[len("insight:"):]
            refs = await extract_task_note_refs(db, t.source, t.evidence)
            if not refs:
                report.append(f"task {t.id[:8]}[{t.status}] ← insight {ins_id[:8]}：无纸条引用，跳过")
                continue
            reason = f"task:{t.id} {t.status}（{card} 补结算：insight:{ins_id} 链）"
            settled = await settle_note_consumption(db, refs, reason)
            total_settled.extend(settled)
            already = [nid for nid in refs if nid not in settled]
            line = (f"task {t.id[:8]}[{t.status}] ← insight {ins_id[:8]}：引用 {len(refs)} 张，"
                    f"本次置位 {len(settled)}")
            if already:
                line += f"（{len(already)} 张已置位/仍有 open 路径，跳过）"
            report.append(line)
            if settled and args.apply:
                await record_activity(
                    db,
                    task_id=t.id,
                    actor=args.by,
                    action="note_consumption_backfill",
                    note=f"补结算 {len(settled)} 张纸条消费（insight 链回溯）",
                    detail={"note_ids": settled, "insight_id": ins_id,
                            "reason": reason, "card": card},
                )

        for line in report:
            print(line)
        mode = "APPLY" if args.apply else "DRY-RUN"
        breakdown = ",".join(f"{s}:{n}" for s, n in by_status.items())
        print(f"[{mode}] scanned={len(tasks)} would_settle/settled={len(total_settled)} "
              f"by_status={breakdown}")
        if args.apply:
            await db.commit()
            print(f"committed：{len(total_settled)} 张纸条消费已置位"
                  f"（consumed_reason 带 4c42a0ae / 13733fc7 链标记）")
        else:
            await db.rollback()
            print("dry-run 未写库；确认后加 --apply 执行")
        return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
