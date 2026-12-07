#!/usr/bin/env python
"""Remove only the named machine-snapshot prefixes from upstream rationale. Unknown lines and human text remain intact; prefix matching can still remove human prose that deliberately starts with a listed prefix. This is not a semantic parser. Default mode is dry-run; --apply writes and records one audit event per changed card. Repeated application is idempotent."""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app.database import async_session, init_db  # noqa: E402
from app.models.insight import Insight  # noqa: E402
from app.services.activity import record_activity  # noqa: E402

#: Stable audit action: one event per changed card, without copying rationale text.
ACTION = "strip_upstream_rationale_snapshot"
#: 写 activity 时用的 actor（本脚本由会长/维护者手动跑，不冒充上游巡检）。
DEFAULT_ACTOR = "agent:maintenance"

#: 要剥掉的**标签白名单** —— 全部是「世界现在的样子」（`evidence` 里有活的副本）。
#: 新增标签必须同时问一句「它在 evidence 里有可刷新的副本吗」，有才加进来。
SNAPSHOT_LABELS = (
    "· 项目：",
    "· 上游：",
    "· 最新版本：",
    "· 当前已知版本：",
    "· 检测时间：",
)


def strip_snapshot_lines(rationale: str) -> tuple[str, int]:
    """返回 `(剥完的文本, 删掉的行数)`。纯函数，便于单测。

    **只删白名单命中的行**；其余逐行原样保留（含空行与顺序）。
    """
    if not rationale:
        return rationale, 0
    kept: list[str] = []
    removed = 0
    for line in rationale.split("\n"):
        stripped = line.strip()
        if any(stripped.startswith(lbl) for lbl in SNAPSHOT_LABELS):
            removed += 1
            continue
        kept.append(line)
    if removed == 0:
        return rationale, 0
    # 折叠"删完留下的连续空行"（只折叠到最多一个，别把段落间距改掉）
    out: list[str] = []
    for line in kept:
        if line.strip() == "" and out and out[-1].strip() == "":
            continue
        out.append(line)
    text = "\n".join(out).strip("\n")
    return text, removed


async def main(apply: bool, actor: str = DEFAULT_ACTOR) -> int:
    await init_db()
    async with async_session() as db:
        rows = (await db.execute(select(Insight).where(Insight.kind == "optimize"))).scalars().all()
        changed = 0
        total_removed = 0
        per_card: list[tuple[Insight, int]] = []
        for ins in rows:
            new_text, removed = strip_snapshot_lines(ins.rationale or "")
            if removed == 0:
                continue
            changed += 1
            total_removed += removed
            per_card.append((ins, removed))
            if apply:
                ins.rationale = new_text
        if apply and changed:
            # 留痕：**一张卡一条**（与 backfill_upstream_evidence.py 同族）。
            # 只记「改过这件事」与删了几行 —— 不记 rationale 全文（它可能含人的判断）。
            for _ins, _removed in per_card:
                await record_activity(
                    db,
                    actor=actor,
                    action=ACTION,
                    note=f"剥离 {_removed} 行「世界现在的样子」快照（卡 138a2dd7）",
                    detail={"insight_id": _ins.id, "removed_lines": _removed, "keys": list(SNAPSHOT_LABELS)},
                )
        if apply:
            await db.commit()
        print(f"kind=optimize 卡 {len(rows)} 张（**含非上游卡**，见 docstring）｜需剥 {changed} 张｜共删 {total_removed} 行"
              f"｜{'已应用' if apply else '干跑（加 --apply 才写）'}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真的写库（默认只干跑报数）")
    ap.add_argument("--by", default=DEFAULT_ACTOR, help="写 activity 用的 actor（默认 %(default)s）")
    args = ap.parse_args()
    raise SystemExit(asyncio.run(main(args.apply, args.by)))