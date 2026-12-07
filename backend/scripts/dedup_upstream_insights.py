"""Keep one active upstream-update insight per project using upstream_jobs' shared predicate and close operation. Choose --dry-run or --apply explicitly; for example --apply --by agent:demo-maintainer. Preserve adopted/dismissed history, unrelated cards, and fields outside ALLOWED_CHANGED_COLUMNS. Dry-run verifies no write; repeated apply must be idempotent. Failed cards are reported without blanking their evidence."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from pathlib import Path

# 支持两种跑法：`python -m scripts.dedup_upstream_insights`（容器内）与
# `python scripts/dedup_upstream_insights.py`（直跑，必要时用 backend/ 补 sys.path）。
if __package__ in (None, ""):  # pragma: no cover - 直跑引导
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select, text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402

from app.database import DB_PATH  # noqa: E402
from app.models.insight import Insight  # noqa: E402
from app.models.project import Project  # noqa: E402
from app.schemas.insight import is_valid_actor  # noqa: E402
from app.services import upstream_jobs as upstream  # noqa: E402

# 留痕动作名：**与 job 路径同一个**（机读可筛：`GET /api/activity?action=insight_supersede`）；
# 具体是谁干的看 detail["via"]（`job:upstream_check` vs `script:dedup_upstream_insights`）。
ACTION = upstream.SUPERSEDE_ACTION
VIA = "script:dedup_upstream_insights"
DEFAULT_ACTOR = upstream.UPSTREAM_INSIGHT_WRITER

# apply 允许改动的列（**白名单**，列纪律复核的判据）。`revision` **不在**里面：
# 它属于 T-53 的"原地迭代"语义（`POST /api/insights/{id}/revise` 的唯一写域），
# 本脚本只是关一张卡，动它就会让版本历史看起来像被改过内容。
ALLOWED_CHANGED_COLUMNS = ("state", "decision_note", "decided_by", "decided_at")

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2

# 逐卡决定（表格用）
DEC_KEEP_ACTIVE = "留·活卡"
DEC_CLOSE = "关"
DEC_KEEP_ADOPTED = "留·adopted"
DEC_KEEP_HISTORY = "留·历史"


# ---------------------------------------------------------------------------
# 只读工具
# ---------------------------------------------------------------------------

async def _count(db: AsyncSession, table: str) -> int:
    conn = await db.connection()
    try:
        return (await conn.execute(text(f'SELECT COUNT(*) FROM "{table}"'))).scalar() or 0
    except Exception:  # noqa: BLE001 —— 老库可能没有这张表，不是本脚本的判据失败
        return -1


async def _insight_columns(db: AsyncSession) -> list[str]:
    conn = await db.connection()
    rows = (await conn.execute(text("PRAGMA table_info(insights)"))).fetchall()
    return [r[1] for r in rows]


async def snapshot_all_columns(db: AsyncSession) -> tuple[dict[str, list], list[str]]:
    """`insights` 全列快照（只读）：返回 `({id: [列值…]}, 列名列表)` —— 列纪律复核的原始材料。

    用**全列**而不是挑几列：需求要的是"其它列逐列不变"，只有全量对比才证得了这句话。
    """
    cols = await _insight_columns(db)
    conn = await db.connection()
    rows = (await conn.execute(
        text(f'SELECT {", ".join(cols)} FROM insights ORDER BY id')
    )).fetchall()
    return {r[0]: list(r) for r in rows}, cols


async def fingerprint(db: AsyncSession) -> dict:
    """写域指纹（**只读**）：`{"crit": 判据, "info": 参考}`（口径同 E15 回填脚本）。"""
    conn = await db.connection()
    rows = (
        await conn.execute(
            text(
                "SELECT id, evidence, state, decision_note, decided_by, decided_at, revision, title "
                "FROM insights ORDER BY id"
            )
        )
    ).fetchall()
    payload = json.dumps([list(r) for r in rows], ensure_ascii=False, sort_keys=True, default=str)
    crit = {
        "insights_rows": len(rows),
        "insights_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "insight_revisions_rows": await _count(db, "insight_revisions"),
        "lineage_nodes_rows": await _count(db, "lineage_nodes"),
        "script_activity_rows": (
            await conn.execute(
                text("SELECT COUNT(*) FROM activity_log WHERE action = :a"), {"a": ACTION}
            )
        ).scalar()
        or 0,
    }
    names = [
        row[0]
        for row in (
            await conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
            )
        ).fetchall()
    ]
    info = {"all_table_counts": {n: await _count(db, n) for n in names}}
    return {"crit": crit, "info": info}


async def _assert_schema(db: AsyncSession) -> None:
    """fail-closed：**不建表、不迁移**，只确认库已由应用初始化过。"""
    conn = await db.connection()
    rows = (
        await conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='insights'")
        )
    ).fetchall()
    if not rows:
        raise RuntimeError("库未初始化（缺 insights 表）—— 请先由应用启动完成 init_db，本脚本不建表")
    cols = set(await _insight_columns(db))
    missing = {"evidence", "state", "decision_note", "decided_by", "decided_at", "revision"} - cols
    if missing:
        raise RuntimeError(f"insights 表缺列 {sorted(missing)} —— 库版本过旧，请先由应用完成迁移")


# ---------------------------------------------------------------------------
# 计划（只读）：逐项目选 keeper + 待关清单
# ---------------------------------------------------------------------------

async def build_plan(db: AsyncSession, *, project_slug: str | None = None) -> list[dict]:
    """算出逐项目计划（**只读、纯派生**）：`[{project, keeper, to_close, rows}]`。

    `rows` = 该项目**每一张**上游卡的逐卡结论（表格与 JSON 都用它，含"留·历史 / 留·adopted"
    这类**不动作**的行）——需求要的是"逐卡：哪张留、哪张关、指向谁"，所以必须把不关的也列出来。
    """
    projects = {p.id: p for p in (await db.scalars(select(Project))).all()}
    cards = list((await db.scalars(select(Insight))).all())
    grouped: dict[str | None, list[Insight]] = {}
    for card in cards:
        if upstream._upstream_version(card) is None:
            continue  # 非上游卡：本脚本的域之外
        if project_slug and (projects.get(card.target_project_id) is None
                             or projects[card.target_project_id].slug != project_slug):
            continue
        grouped.setdefault(card.target_project_id, []).append(card)

    plan: list[dict] = []
    for pid, group in grouped.items():
        proj = projects.get(pid)
        latest = getattr(proj, "upstream_latest_version", None) if proj else None
        keeper, to_close = upstream.plan_upstream_dedup(group, latest_version=latest)
        close_ids = {c.id for c in to_close}
        rows = []
        for card in sorted(group, key=lambda c: (str(c.created_at or ""), c.id or "")):
            version = upstream._upstream_version(card)
            if card.state == "adopted":
                decision, note = DEC_KEEP_ADOPTED, "adopted 不动（已采纳 → 已建待办卡）"
            elif card.state == "dismissed":
                decision, note = DEC_KEEP_HISTORY, "dismissed 已是终态（历史留档，不删）"
            elif keeper is not None and card.id == keeper.id:
                why = ("版本 == 项目最新" if latest and (version or "") == latest
                       else "该项目活卡里最新的一张")
                decision, note = DEC_KEEP_ACTIVE, f"保留（{why}）"
            elif card.id in close_ids:
                reason = "同版本重复" if version == upstream._upstream_version(keeper) else f"被 {version}→{upstream._upstream_version(keeper)} 取代"
                decision, note = DEC_CLOSE, f"{reason}；指向保留卡 {keeper.id[:8]}"
            else:  # pragma: no cover - 活卡不是 keeper 也不在 to_close 里不该发生
                decision, note = DEC_KEEP_ACTIVE, "活卡（未列入待关 —— 请核查判据）"
            rows.append({
                "id": card.id, "id8": card.id[:8], "state": card.state,
                "version": version, "created_at": str(card.created_at),
                "decision": decision, "note": note,
            })
        if keeper is None and not rows:
            continue
        plan.append({
            "project_id": pid,
            "project": (proj.name if proj else "(项目缺失)"),
            "slug": (proj.slug if proj else "?"),
            "project_latest_version": latest,
            "keeper_id": (keeper.id if keeper else None),
            "keeper_version": (upstream._upstream_version(keeper) if keeper else None),
            "to_close": [c.id for c in to_close],
            "rows": rows,
        })
    plan.sort(key=lambda p: p["slug"])
    return plan


TABLE_HEADER = (
    f"{'项目':<24} {'卡 id':<9} {'state':<10} {'版本':<24} {'决定':<11} 说明"
)


def _short(text_: str, limit: int = 40) -> str:
    text_ = (text_ or "").replace("\n", " ").strip()
    return text_ if len(text_) <= limit else text_[: limit - 1] + "…"


def render_table(plan: list[dict]) -> str:
    lines = [TABLE_HEADER, "-" * len(TABLE_HEADER)]
    for entry in plan:
        for row in entry["rows"]:
            lines.append(
                f"{_short(entry['slug'], 24):<24} {row['id8']:<9} {_short(row['state'], 10):<10} "
                f"{_short(str(row['version']), 24):<24} {row['decision']:<11} {_short(row['note'], 70)}"
            )
    if len(lines) == 2:
        lines.append("（没有任何上游卡 —— 无事可做）")
    return "\n".join(lines)


def _plan_summary(plan: list[dict]) -> dict:
    to_close = [cid for entry in plan for cid in entry["to_close"]]
    return {
        "projects_with_upstream_cards": len(plan),
        "upstream_cards": sum(len(e["rows"]) for e in plan),
        "active_cards": sum(1 for e in plan for r in e["rows"] if r["decision"] == DEC_KEEP_ACTIVE),
        "to_close": len(to_close),
        "to_close_ids": to_close,
        "kept_adopted": sum(1 for e in plan for r in e["rows"] if r["decision"] == DEC_KEEP_ADOPTED),
        "kept_history": sum(1 for e in plan for r in e["rows"] if r["decision"] == DEC_KEEP_HISTORY),
    }


# ---------------------------------------------------------------------------
# 列纪律复核（apply 后自证）
# ---------------------------------------------------------------------------

def check_column_discipline(
    before: dict[str, list], after: dict[str, list], cols: list[str], closed_ids: set[str],
) -> tuple[bool, list[str]]:
    """核验"只改了允许列、只改了目标行"。返回 `(ok, problems)`。

    三条判据（缺一不可）：
    1. **行集合不变**（本脚本不增不删 insights 行）；
    2. 非目标行**逐列全等**（哪怕只被顺带写了 updated_at 也算越界）；
    3. 目标行只有 `ALLOWED_CHANGED_COLUMNS` 里的列发生了变化。
    """
    problems: list[str] = []
    if set(before) != set(after):
        problems.append(
            f"insights 行集合变了：新增 {sorted(set(after) - set(before))[:3]} "
            f"少了 {sorted(set(before) - set(after))[:3]}"
        )
    index = {name: i for i, name in enumerate(cols)}
    allowed = {index[c] for c in ALLOWED_CHANGED_COLUMNS if c in index}
    for iid, row_before in before.items():
        row_after = after.get(iid)
        if row_after is None:
            continue
        if iid not in closed_ids:
            if row_before != row_after:
                changed = [cols[i] for i in range(len(cols)) if row_before[i] != row_after[i]]
                problems.append(f"非目标卡 {iid[:8]} 被改了列：{changed}")
            continue
        changed = [cols[i] for i in range(len(cols)) if row_before[i] != row_after[i]]
        illegal = [c for c in changed if index.get(c) not in allowed]
        if illegal:
            problems.append(f"目标卡 {iid[:8]} 改了允许列之外的列：{illegal}")
    return (not problems), problems


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def _make_sessions(db_path: str):
    url = f"sqlite+aiosqlite:///{Path(db_path).as_posix()}"
    engine = create_async_engine(url)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def run(args: argparse.Namespace) -> int:
    """执行一轮（返回退出码，不 sys.exit —— 便于单测直调）。"""
    actor = (args.by or "").strip()
    if not is_valid_actor(actor):
        print(f"[dedup] --by 非法（应为 human | agent:<name>）：{actor!r}", file=sys.stderr)
        return EXIT_USAGE
    if bool(args.dry_run) == bool(args.apply):
        print("[dedup] 必须显式指定 --dry-run 或 --apply（二者其一）", file=sys.stderr)
        return EXIT_USAGE

    mode = "dry-run" if args.dry_run else "apply"
    db_path = str(args.db or DB_PATH)
    print(f"[dedup] mode={mode} db={db_path} by={actor} via={VIA}")
    engine, sessions = _make_sessions(db_path)
    failed: list[str] = []
    try:
        async with sessions() as db:
            try:
                await _assert_schema(db)
            except RuntimeError as exc:
                print(f"[dedup] {exc}", file=sys.stderr)
                return EXIT_USAGE

            plan = await build_plan(db, project_slug=args.project)
            summary = _plan_summary(plan)
            print("\n" + render_table(plan) + "\n")
            print(
                f"[dedup] 计划：上游卡 {summary['upstream_cards']} 张 / 活卡 {summary['active_cards']} 张 "
                f"→ 待关 {summary['to_close']} 张；留 adopted {summary['kept_adopted']} / "
                f"留历史 {summary['kept_history']}"
            )
            if args.json:
                print(json.dumps(
                    {"mode": mode, "summary": summary, "plan": plan},
                    ensure_ascii=False, indent=2, default=str,
                ))

            crit_before = await fingerprint(db)
            before_rows, cols = await snapshot_all_columns(db)

            applied, skipped = 0, 0
            if mode == "dry-run":
                after_plan_summary = None
            else:
                for entry in plan:
                    if not entry["to_close"]:
                        continue
                    keeper_id, keeper_version = entry["keeper_id"], entry["keeper_version"]
                    for cid in entry["to_close"]:
                        card = await db.get(Insight, cid)
                        if card is None:  # pragma: no cover - 计划与库不一致的竞态
                            failed.append(f"{cid[:8]}: 计划里存在但库里读不到")
                            continue
                        try:
                            changed = await upstream.close_superseded_insight(
                                db, card,
                                old_version=upstream._upstream_version(card) or "",
                                keep_version=keeper_version or "",
                                new_insight_id=keeper_id,
                                actor=actor, via=VIA,
                            )
                        except Exception as exc:  # noqa: BLE001 —— 单卡失败不中断全批
                            failed.append(f"{cid[:8]}: {exc!r}")
                            continue
                        if changed:
                            applied += 1
                        else:
                            skipped += 1
                await db.commit()
                # 幂等自证：apply 之后再算一遍计划，剩余待关必须是 0
                after_plan = await build_plan(db, project_slug=args.project)
                after_plan_summary = _plan_summary(after_plan)
                print(
                    f"[dedup] applied={applied} skipped={skipped}；"
                    f"apply 后剩余待关 {after_plan_summary['to_close']} 张"
                )

            crit_after = await fingerprint(db)
            after_rows, _ = await snapshot_all_columns(db)

            print(
                f"[dedup] 指纹 {crit_before['crit']['insights_sha256'][:12]}… → "
                f"{crit_after['crit']['insights_sha256'][:12]}…（insights 行数 "
                f"{crit_before['crit']['insights_rows']} → {crit_after['crit']['insights_rows']}，"
                f"activity({ACTION}) {crit_before['crit']['script_activity_rows']} → "
                f"{crit_after['crit']['script_activity_rows']}）"
            )
            if mode == "dry-run":
                same = crit_before["crit"] == crit_after["crit"]
                print(f"[dedup] 零写入复核：{'PASS' if same else 'FAIL'}")
                if not same:
                    print(f"  before={crit_before['crit']}\n  after={crit_after['crit']}", file=sys.stderr)
                    return EXIT_USAGE
            else:
                closed_ids = {
                    cid for entry in plan for cid in entry["to_close"]
                }
                ok, problems = check_column_discipline(before_rows, after_rows, cols, closed_ids)
                print(f"[dedup] 列纪律复核：{'PASS' if ok else 'FAIL'}"
                      f"（只允许改 {list(ALLOWED_CHANGED_COLUMNS)}）")
                for problem in problems:
                    print(f"  - {problem}", file=sys.stderr)
                if not ok:
                    return EXIT_USAGE
                if after_plan_summary and after_plan_summary["to_close"] != 0:
                    print(
                        f"  幂等复核 FAIL：apply 后仍有 {after_plan_summary['to_close']} 张待关",
                        file=sys.stderr,
                    )
                    return EXIT_USAGE
                print("[dedup] 幂等复核：PASS（apply 后待关 0 张）")
    finally:
        await engine.dispose()

    if failed:
        print(f"[dedup] 失败 {len(failed)} 张：", file=sys.stderr)
        for item in failed:
            print(f"  - {item}", file=sys.stderr)
        return EXIT_FAIL
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dedup_upstream_insights",
        description="治本口径存量清理：同项目上游卡只留一张活卡（其余自动关闭并指向保留卡）",
    )
    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument("--dry-run", action="store_true", help="只打印计划并自证零写入")
    group.add_argument("--apply", action="store_true", help="真正关闭待关的卡（生产数据写，需授权）")
    parser.add_argument("--by", default=DEFAULT_ACTOR,
                        help=f"actor（human | agent:<name>），默认 {DEFAULT_ACTOR}")
    parser.add_argument("--db", default=None,
                        help="sqlite 文件路径（默认取 TRIDEA_DB_PATH / app.database.DB_PATH）")
    parser.add_argument("--project", default=None, help="只处理某个项目 slug（默认全部）")
    parser.add_argument("--json", action="store_true", help="额外打印机读计划")
    return parser


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run(build_parser().parse_args(argv)))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
