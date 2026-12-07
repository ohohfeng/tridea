"""Re-score Combo records with the v2 calibrated rubric.

Usage:
    cd backend
    python -m scripts.rescore_combos --dry-run --limit 20
    python -m scripts.rescore_combos --batch-size 5
"""
import argparse
import asyncio
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai.llm import LLMClient, close_http_client
from app.database import DB_PATH, async_session
from app.models.combo import Combo
from app.models.activity import ActivityLog  # noqa: F401  (确保 activity_log 表已注册)
from app.models.settings import ScheduleConfig
from app.services.activity import record_activity


def create_sqlite_backup(target: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = target.with_name(f"{target.name}.backup-before-rescore-{stamp}")
    source = sqlite3.connect(target)
    backup = sqlite3.connect(backup_path)
    try:
        source.backup(backup)
    finally:
        backup.close()
        source.close()
    with sqlite3.connect(backup_path) as check:
        if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError(f"数据库备份校验失败: {backup_path}")
    return backup_path


def restore_sqlite_backup(backup: Path, target: Path) -> None:
    if not backup.exists():
        raise FileNotFoundError(f"备份不存在: {backup}")
    with sqlite3.connect(backup) as source:
        if source.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError(f"备份完整性校验失败: {backup}")
        with sqlite3.connect(target) as current:
            source.backup(current)
    with sqlite3.connect(target) as check:
        if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError(f"恢复后数据库完整性校验失败: {target}")


class Breakdown(BaseModel):
    novelty: float = Field(ge=0.0, le=0.25)
    fusion_depth: float = Field(ge=0.0, le=0.25)
    specificity: float = Field(ge=0.0, le=0.25)
    extensibility: float = Field(ge=0.0, le=0.25)


class ScoreResult(BaseModel):
    value_score: float = Field(default=0.0, ge=0.0, le=1.0)
    practicality_score: float = Field(default=0.0, ge=0.0, le=1.0)
    score_breakdown: Breakdown

    @model_validator(mode="after")
    def compute_value_score(self):
        # Different OpenAI-compatible models sometimes return the dimension average.
        # The contract defines value_score as the sum, so compute it deterministically.
        self.value_score = round(sum(self.score_breakdown.model_dump().values()), 3)
        return self


RUBRIC = """你是创意评分校准器。只根据待评分 Combo 内容评分，不修改内容。
请先判断每个维度的等级，再映射到 0.00-0.25：
- 0.00-0.07：弱/常见/缺失
- 0.08-0.14：普通但有效
- 0.15-0.19：明显优秀
- 0.20-0.25：极少数突破性表现
不要默认四个维度相同；必须根据内容分别判断。

四个维度：
- novelty：是否产生出乎意料的新连接
- fusion_depth：是否形成机制、数据或工作流层面的融合，而非简单并列
- specificity：是否有明确对象、动作、约束和实现路径
- extensibility：是否能自然扩展到多个场景或形成平台能力

输出 JSON。value_score 可以省略，由程序对四维求和：
{{"score_breakdown":{{"novelty":0.0,"fusion_depth":0.0,"specificity":0.0,"extensibility":0.0}},"practicality_score":0.0}}

待评分 Combo：
{content}
"""


async def load_llm(session, model_override: str | None = None) -> LLMClient:
    config = (await session.execute(select(ScheduleConfig).limit(1))).scalar_one_or_none()
    if not config or not config.chat_api_key:
        raise RuntimeError("未配置 LLM API Key，请先在设置页填写")
    return LLMClient(
        chat_base_url=config.chat_base_url,
        chat_api_key=config.chat_api_key,
        chat_model=model_override or config.chat_model,
    )


async def score_combo(llm: LLMClient, combo: Combo) -> ScoreResult:
    last_error = None
    for attempt in range(3):
        try:
            raw = await llm.ask_json(
                system="你是严格、稳定的创意评分校准器。只输出 JSON。",
                user=RUBRIC.format(content=combo.content[:1000]),
                model=llm.chat_model,
                temperature=0.1,
                max_tokens=3000,
            )
            raw.pop("_usage", None)
            raw.pop("_invalid_json", None)
            return ScoreResult.model_validate(raw)
        except Exception as exc:
            if "429" in str(exc) or "rate limit" in str(exc).lower():
                raise RuntimeError("LLM rate limit reached; stop and resume from checkpoint") from exc
            last_error = exc
            if attempt < 2:
                await asyncio.sleep(1 + attempt)
    raise last_error


async def run(
    dry_run: bool,
    limit: int,
    batch_size: int,
    min_success_rate: float = 0.9,
    max_dominant_score_ratio: float = 0.6,
    model_override: str | None = None,
    checkpoint: Path | None = None,
    archive_below: float | None = 0.25,
    actor: str = "",
) -> None:
    async with async_session() as session:
        llm = await load_llm(session, model_override)
        query = select(Combo).where(Combo.is_active == True)
        if not dry_run:
            query = query.where(Combo.rescore_status != "success")
        query = query.order_by(Combo.created_at.asc())
        if limit > 0:
            query = query.limit(limit)
        all_combos = (await session.execute(query)).scalars().all()
        print(f"待处理: {len(all_combos)} 条; dry_run={dry_run}")
        cached: dict[str, dict] = {}
        if checkpoint and checkpoint.exists():
            cached = json.loads(checkpoint.read_text(encoding="utf-8"))
        combos = [combo for combo in all_combos if combo.id not in cached]
        if cached:
            print(f"checkpoint 已有 {len(cached)} 条，剩余 {len(combos)} 条")

        success = 0
        failed = 0
        proposed_scores: list[float] = []
        scored_results: list[tuple[Combo, ScoreResult]] = []
        failed_items: list[tuple[Combo, Exception]] = []

        combo_by_id = {combo.id: combo for combo in all_combos}
        for combo_id, raw_result in cached.items():
            combo = combo_by_id.get(combo_id)
            if combo:
                cached_result = ScoreResult.model_validate(raw_result)
                scored_results.append((combo, cached_result))
                proposed_scores.append(cached_result.value_score)
                success += 1

        # 先完成全部模型调用，不修改 ORM、不提交数据库；质量门禁通过后才应用。
        for start in range(0, len(combos), batch_size):
            batch = combos[start:start + batch_size]
            results = await asyncio.gather(
                *(score_combo(llm, combo) for combo in batch),
                return_exceptions=True,
            )
            for combo, result in zip(batch, results):
                if isinstance(result, Exception):
                    if "rate limit" in str(result).lower() or "429" in str(result):
                        raise result
                    failed += 1
                    failed_items.append((combo, result))
                    print(f"[failed] {combo.id}: {result}")
                    continue
                success += 1
                proposed_scores.append(result.value_score)
                scored_results.append((combo, result))
                if checkpoint:
                    cached[combo.id] = result.model_dump()
                    checkpoint.parent.mkdir(parents=True, exist_ok=True)
                    checkpoint.write_text(json.dumps(cached, ensure_ascii=False, indent=2), encoding="utf-8")
                print(
                    f"[ok] {combo.id[:8]} old={combo.value_score:.3f} "
                    f"new={result.value_score:.3f} breakdown={result.score_breakdown.model_dump()}"
                )
            if start + batch_size < len(combos):
                await asyncio.sleep(1)

        total = success + failed
        success_rate = success / total if total else 0.0
        score_buckets = [round(score, 2) for score in proposed_scores]
        dominant_ratio = (
            max(score_buckets.count(score) for score in set(score_buckets)) / len(score_buckets)
            if score_buckets else 0.0
        )
        print(
            f"完成: success={success}, failed={failed}, "
            f"success_rate={success_rate:.1%}, dominant_score_ratio={dominant_ratio:.1%}"
        )
        if (
            success_rate < min_success_rate
            or dominant_ratio > max_dominant_score_ratio
        ):
            raise RuntimeError(
                "质量门禁未通过："
                f"success_rate={success_rate:.1%}(要求≥{min_success_rate:.1%}), "
                f"dominant_score_ratio={dominant_ratio:.1%}(要求≤{max_dominant_score_ratio:.1%})。"
                "未写入数据库，请更换模型或调整评分提示后重试。"
            )

        backup_path = None
        if not dry_run:
            backup_path = create_sqlite_backup(DB_PATH)
            print(f"数据库备份: {backup_path}")
            for combo, result in scored_results:
                combo.value_score = result.value_score
                # 只校准 value_score；保留历史 practicality_score。
                combo.score_breakdown = result.score_breakdown.model_dump()
                combo.score_version = 2
                combo.rescore_status = "success"
                combo.rescored_at = datetime.now(timezone.utc).replace(tzinfo=None)
                # 低分仅软归档，不删除记录，避免破坏 parent_ids 引用关系。
                if archive_below is not None and result.value_score < archive_below:
                    combo.is_active = False
            for combo, _ in failed_items:
                combo.rescore_status = "failed"
            # 卡 a00df542：**留痕与业务写入同事务**（record_activity 自己不 commit）。
            # 一条汇总 activity 而不是每条 combo 一条：rescore 是**批量校准**，
            # 逐条留痕会把 activity 流冲爆（实测一次可几百条），而"谁在何时把哪一批改成了什么"
            # 用一个批次摘要就够审计了。action 机读可筛：GET /api/activity?action=rescore_combos。
            await record_activity(
                session,
                actor=actor,
                action="rescore_combos",
                note=f"script:rescore_combos 成功 {len(scored_results)} / 失败 {len(failed_items)}",
                detail={
                    "endpoint": "scripts/rescore_combos.py",
                    "ok_count": len(scored_results),
                    "failed_count": len(failed_items),
                    "score_version": 2,
                    "archive_below": archive_below,
                    "combo_ids": [c.id for c, _ in scored_results][:50],
                    "backup_path": str(backup_path) if backup_path else None,
                },
            )
            await session.commit()

        if backup_path:
            print(f"回滚备份: {backup_path}")

    await close_http_client()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--restore", type=Path, help="从指定 SQLite 备份恢复；执行前必须停止应用")
    parser.add_argument("--dry-run", action="store_true")
    # 卡 a00df542：**写操作必须自报身份**（与 CLI/端点同口径）。dry-run 不写库 ⇒ 不要求。
    parser.add_argument("--by", default=None,
                        help="写操作的身份（human | agent:<name>）；非 --dry-run 时必填")
    # 卡 a00df542：`--restore` 是**整库覆盖**（source.backup(current) 会把当前库整个换掉）。
    # 修前它**不自动备份**、也不要求确认 ⇒ 一条命令就能把当前库覆盖成任意旧文件，
    # 且**覆盖前的那份数据就此消失**。现在：先自动备份当前库，再要求显式 --yes。
    parser.add_argument("--yes", action="store_true",
                        help="确认执行 --restore（整库覆盖，不可撤销）")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--batch-size", type=int, default=5)
    parser.add_argument("--min-success-rate", type=float, default=0.9)
    parser.add_argument("--max-dominant-score-ratio", type=float, default=0.6)
    parser.add_argument("--model", help="临时覆盖评分模型，不修改 Tridea 设置")
    parser.add_argument("--checkpoint", type=Path, help="本地评分结果 checkpoint，支持限流后续跑")
    parser.add_argument("--archive-below", type=float, default=0.25, help="低于此分数软归档；传负数可关闭")
    args = parser.parse_args()
    if args.restore:
        if not args.yes:
            print(f"拒绝执行：--restore 是**整库覆盖**（{DB_PATH} 会被 {args.restore} 整个替换，不可撤销）。\n"
                  f"  确认无误请加 --yes；脚本会**先自动备份当前库**再覆盖。", file=sys.stderr)
            raise SystemExit(2)
        if not DB_PATH.exists():
            print(f"错误：目标库不存在 {DB_PATH}", file=sys.stderr)
            raise SystemExit(2)
        safety = create_sqlite_backup(DB_PATH)
        print(f"覆盖前安全备份: {safety}")
        restore_sqlite_backup(args.restore, DB_PATH)
        print(f"数据库已恢复: {args.restore} -> {DB_PATH}")
        return
    if not args.dry_run:
        if not args.by or not args.by.strip():
            print("错误：非 --dry-run 的写操作必须带 --by（human | agent:<name>）——"
                  "直连库脚本绕过了 API，身份与留痕只能自己带。", file=sys.stderr)
            raise SystemExit(2)
        from app.schemas.insight import is_valid_actor
        if not is_valid_actor(args.by.strip()):
            print(f"错误：--by {args.by!r} 不合规（human | agent:<name>）", file=sys.stderr)
            raise SystemExit(2)
    print(f"目标库: {DB_PATH}")
    if not DB_PATH.exists():
        print(f"错误：库文件不存在 {DB_PATH} —— 先确认 TRIDEA_DB_PATH / 数据目录", file=sys.stderr)
        raise SystemExit(2)
    archive_below = None if args.archive_below < 0 else args.archive_below
    asyncio.run(run(
        args.dry_run,
        args.limit,
        args.batch_size,
        args.min_success_rate,
        args.max_dominant_score_ratio,
        args.model,
        args.checkpoint,
        archive_below,
        actor=args.by.strip() if args.by else "",
    ))


if __name__ == "__main__":
    main()
