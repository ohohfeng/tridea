"""Read-only comparison of configured Tridea chat models for Combo scoring.

Examples:
    python -m scripts.compare_rescore_models --limit 20 --batch-size 3
    python -m scripts.compare_rescore_models --models agnes-1.5-flash agnes-2.0-flash

The script never updates Combo or ScheduleConfig. It writes only a local report JSON.
"""
import argparse
import asyncio
import json
import math
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai.llm import LLMClient, close_http_client
from app.database import DB_PATH, async_session
from app.models.combo import Combo
from app.models.settings import ScheduleConfig


class Breakdown(BaseModel):
    novelty: float = Field(ge=0.0, le=0.25)
    fusion_depth: float = Field(ge=0.0, le=0.25)
    specificity: float = Field(ge=0.0, le=0.25)
    extensibility: float = Field(ge=0.0, le=0.25)


class ScoreResult(BaseModel):
    score_breakdown: Breakdown
    practicality_score: float = Field(default=0.0, ge=0.0, le=1.0)
    value_score: float = 0.0

    @model_validator(mode="after")
    def compute_value_score(self):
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


def stdev(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((value - mean) ** 2 for value in values) / len(values))


def summarize(model: str, records: list[dict]) -> dict:
    ok = [record for record in records if record["ok"]]
    scores = [record["value_score"] for record in ok]
    buckets = Counter(round(score, 2) for score in scores)
    dimensions = {
        key: [record["breakdown"][key] for record in ok]
        for key in ("novelty", "fusion_depth", "specificity", "extensibility")
    }
    return {
        "model": model,
        "total": len(records),
        "success": len(ok),
        "failed": len(records) - len(ok),
        "success_rate": round(len(ok) / len(records), 4) if records else 0.0,
        "unique_scores": len(set(scores)),
        "score_min": min(scores) if scores else None,
        "score_max": max(scores) if scores else None,
        "score_mean": round(sum(scores) / len(scores), 4) if scores else None,
        "score_stdev": round(stdev(scores), 4),
        "dominant_bucket": buckets.most_common(1)[0][0] if buckets else None,
        "dominant_bucket_ratio": round(buckets.most_common(1)[0][1] / len(scores), 4) if scores else 0.0,
        "score_buckets": dict(sorted(buckets.items())),
        "dimension_stdev": {key: round(stdev(values), 4) for key, values in dimensions.items()},
        "missing_practicality": sum(1 for record in ok if record["missing_practicality"]),
    }


async def score_one(llm: LLMClient, model: str, combo: Combo) -> dict:
    started = datetime.now().isoformat(timespec="seconds")
    try:
        raw = await llm.ask_json(
            system="你是严格、稳定的创意评分校准器。只输出 JSON。",
            user=RUBRIC.format(content=combo.content[:1000]),
            model=model,
            temperature=0.1,
            max_tokens=3000,
        )
        usage = raw.pop("_usage", {}) if isinstance(raw, dict) else {}
        invalid_json = bool(raw.pop("_invalid_json", False)) if isinstance(raw, dict) else False
        truncated = bool(raw.pop("_truncated", False)) if isinstance(raw, dict) else False
        missing_practicality = "practicality_score" not in raw
        result = ScoreResult.model_validate(raw)
        return {
            "combo_id": combo.id,
            "ok": True,
            "value_score": result.value_score,
            "breakdown": result.score_breakdown.model_dump(),
            "missing_practicality": missing_practicality,
            "invalid_json": invalid_json,
            "truncated": truncated,
            "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "started_at": started,
        }
    except Exception as exc:
        return {
            "combo_id": combo.id,
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc)[:300],
            "started_at": started,
        }


async def run(models: list[str], limit: int, batch_size: int, output: Path) -> None:
    async with async_session() as session:
        config = (await session.execute(select(ScheduleConfig).limit(1))).scalar_one_or_none()
        if not config or not config.chat_api_key:
            raise RuntimeError("Tridea schedule_config 未配置 Chat API Key")
        query = select(Combo).where(Combo.is_active == True).order_by(Combo.created_at.asc()).limit(limit)
        combos = (await session.execute(query)).scalars().all()
        if not combos:
            raise RuntimeError("没有可用 Combo 样本")
        print(f"样本: {len(combos)} 条; 模型: {', '.join(models)}")

        all_results: dict[str, list[dict]] = {}
        summaries = []

        def save_checkpoint() -> None:
            report = {
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "database": str(DB_PATH),
                "base_url": config.chat_base_url,
                "sample_size": len(combos),
                "requested_models": models,
                "completed_models": [item["model"] for item in summaries],
                "summaries": summaries,
                "records": all_results,
            }
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        for model in models:
            print(f"开始测试: {model}")
            llm = LLMClient(
                chat_base_url=config.chat_base_url,
                chat_api_key=config.chat_api_key,
                chat_model=model,
            )
            records = []
            for start in range(0, len(combos), batch_size):
                batch = combos[start:start + batch_size]
                records.extend(await asyncio.gather(*(score_one(llm, model, combo) for combo in batch)))
                print(f"  {model}: {min(start + batch_size, len(combos))}/{len(combos)}")
                if start + batch_size < len(combos):
                    await asyncio.sleep(1)
            all_results[model] = records
            summary = summarize(model, records)
            summaries.append(summary)
            print(json.dumps(summary, ensure_ascii=False))
            save_checkpoint()

    print(f"报告: {output}")
    await close_http_client()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--models", nargs="+", default=["agnes-1.5-flash", "agnes-2.0-flash"])
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--batch-size", type=int, default=3)
    parser.add_argument("--output", type=Path, default=Path("model-comparison-report.json"))
    args = parser.parse_args()
    asyncio.run(run(args.models, args.limit, args.batch_size, args.output))


if __name__ == "__main__":
    main()
