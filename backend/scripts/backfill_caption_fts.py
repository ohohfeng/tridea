"""一次性：把已生成图注回填进 FTS 派生源（用户 2026-11-06 授权，req 439）。

只调既有 rebuild_search_src + file_fts rebuild；零 LLM、零 file_notes 改动、不删业务数据。
单事务：任何异常 rollback；前后五表计数与 file_notes max 时间戳逐项打印，失败即退出非零。
"""
from __future__ import annotations
import asyncio, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TRIDEA_DB_PATH", r"X:\Workspace\tridea-data\tridea.db")
from sqlalchemy import text, select
from app.database import async_session, engine, _ensure_file_fts
from app.services import file_scan as svc

TABLES = ("file_entries", "file_locations", "file_notes", "file_search_src", "file_fts")

async def snap(s):
    out = {}
    for t in TABLES:
        out[t] = (await s.execute(text(f"select count(*) from \"{t}\""))).scalar_one()
    out["caption_ok"] = (await s.execute(text("select count(*) from file_notes where vision_status='ok' and caption is not null"))).scalar_one()
    out["src_caption_mark"] = (await s.execute(text("select count(*) from file_search_src where content_text like '%[图注]%'"))).scalar_one()
    out["notes_max"] = (await s.execute(text("select max(caption_at) from file_notes"))).scalar_one()
    out["notes_created_max"] = (await s.execute(text("select max(created_at) from file_notes"))).scalar_one()
    return out

async def main() -> int:
    await _ensure_file_fts()
    async with async_session() as s:
        before = await snap(s)
        print("BEFORE", before, flush=True)
        try:
            stats = await svc.rebuild_search_src(s)
            print("REBUILD", stats, flush=True)
            await s.execute(text("INSERT INTO file_fts(file_fts) VALUES('rebuild')"))
            await s.commit()
        except Exception as exc:
            await s.rollback()
            print("ROLLBACK", repr(exc), flush=True)
            return 1
    async with async_session() as s:
        after = await snap(s)
    print("AFTER", after, flush=True)
    # 只允许派生源带图注数上升；业务表计数与时间戳必须全等
    frozen = {k: before[k] for k in TABLES if k not in ("file_search_src", "file_fts")}
    bad = [k for k, v in frozen.items() if after[k] != v]
    if after["notes_max"] != before["notes_max"] or after["notes_created_max"] != before["notes_created_max"]:
        bad.append("notes_timestamps")
    if after["caption_ok"] != before["caption_ok"]:
        bad.append("caption_ok")
    if after["file_search_src"] != before["file_search_src"] or after["file_fts"] != before["file_fts"]:
        bad.append("src_or_fts_count")
    if after["src_caption_mark"] <= before["src_caption_mark"]:
        bad.append("src_caption_mark_not_increased")
    if bad:
        print("GUARD_FAIL", bad, flush=True)
        return 2
    print("BACKFILL_OK", {"mark_before": before["src_caption_mark"], "mark_after": after["src_caption_mark"]}, flush=True)
    return 0

if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
