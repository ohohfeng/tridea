#!/usr/bin/env python3
"""
批量重分类旧 combo 数据。
用法：cd backend && python -m scripts.reclassify_combos [--dry-run] [--batch-size 5]
"""
import asyncio
import json
import sys
import os
import argparse
from pathlib import Path

# 确保 backend 在路径中
sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

from app.database import DB_PATH, DB_URL
from app.models.activity import ActivityLog  # noqa: F401  (确保 activity_log 表已注册)
from app.models.combo import Combo
from app.models.settings import ScheduleConfig
from app.config import settings
from app.services.activity import record_activity

# ⚠️ **库路径必须与 app 同源**（卡 a00df542 / 9e50670d，2026-10-01 老板授权收口）。
#
# 修前这里是：`DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///tridea.db")`
# —— 一个**相对路径**，且与 `app.database` 的解析（`TRIDEA_DB_PATH` 或 default_data_dir()）
# **完全无关**。实测后果（会长 2026-10-01 在容器里复现）：
#   · 容器 cwd 是 `/app/backend` ⇒ 它去开 `/app/backend/tridea.db`（**不存在**，SQLite 会新建）；
#   · 于是脚本**静默写到一个没人看的空库**，跑完还打印"完成：N 条已更新"。
#   这比"写错库"更隐蔽 —— 写错库至少会被下游发现，写空库什么都不报。
# 现在改为 import `app.database.DB_URL`：与 CLI / 端点**同一个解析结果**，
# 并把解析出的绝对路径打出来（判据：一眼能看到自己在写哪个文件）。
DATABASE_URL = DB_URL


async def get_llm_config(session):
    """从数据库读取 LLM 配置（schedule_config 表）"""
    result = await session.execute(select(ScheduleConfig).limit(1))
    config = result.scalar_one_or_none()
    if config and config.chat_api_key:
        return {
            "base_url": config.chat_base_url or settings.OPENAI_BASE_URL,
            "api_key": config.chat_api_key,
            "model": config.chat_model or settings.OPENAI_MODEL,
        }
    return None


async def classify_combo(llm_client, combo_content: str) -> dict:
    """用 LLM 对单个 combo 进行分类"""
    prompt = f"""请对以下融合创意进行分类和实用性评估。

内容：
{combo_content[:500]}

请输出 JSON（不要输出其他内容）：
{{
  "category": "practical" | "creative" | "literary" | "technical",
  "practicality_score": 0.0-1.0,
  "tags": ["tag1", "tag2"]
}}

分类标准：
- practical: 可实现的软件/工具/产品创意
- technical: 技术方案/架构/算法思路
- creative: 跨界创新/商业创意/产品灵感
- literary: 文学/哲学/艺术/情感表达

实用性评分标准：
- 0.8-1.0: 可以直接开始实现
- 0.5-0.7: 需要一些技术验证
- 0.2-0.4: 概念阶段，实现难度大
- 0.0-0.1: 纯粹的艺术/哲学/文学表达"""

    try:
        response = await llm_client.ask_json(
            system="你是一个创意分类专家。请严格按 JSON 格式输出。",
            user=prompt,
            temperature=0.3,
        )
        if isinstance(response, str):
            return json.loads(response)
        return response
    except Exception as e:
        print(f"分类失败: {e}")
        return None


async def main():
    parser = argparse.ArgumentParser(description="批量重分类旧 combo")
    parser.add_argument("--dry-run", action="store_true", help="只显示分类结果，不写入数据库")
    parser.add_argument("--batch-size", type=int, default=5, help="每批处理数量")
    parser.add_argument("--limit", type=int, default=0, help="最多处理 N 条（0=全部）")
    parser.add_argument("--force", action="store_true", help="强制重分类所有 combo（包括已分类的）")
    # 卡 a00df542：**写操作必须自报身份**（与 CLI/端点的 `--by` 同口径）。
    # 直连库的脚本绕过了 API，所以身份/留痕只能自己带 —— 不带就没人知道是谁改的。
    # dry-run 不写库 ⇒ 不要求（否则"只想看看"也要编个名字）。
    parser.add_argument("--by", default=None,
                        help="写操作的身份（human | agent:<name>）；非 --dry-run 时必填")
    args = parser.parse_args()

    if not args.dry_run:
        if not args.by or not args.by.strip():
            print("错误：非 --dry-run 的写操作必须带 --by（human | agent:<name>）——"
                  "直连库脚本绕过了 API，身份与留痕只能自己带。", file=sys.stderr)
            raise SystemExit(2)
        from app.schemas.insight import is_valid_actor
        if not is_valid_actor(args.by.strip()):
            print(f"错误：--by {args.by!r} 不合规（human | agent:<name>，<name> 限 [A-Za-z0-9._:-]{{1,64}}）",
                  file=sys.stderr)
            raise SystemExit(2)

    print(f"目标库: {DB_PATH}")
    if not DB_PATH.exists():
        # 修前这里会静默新建一个空库；现在**响亮失败**（路径不对就是不对，不猜）
        print(f"错误：库文件不存在 {DB_PATH} —— 先确认 TRIDEA_DB_PATH / 数据目录", file=sys.stderr)
        raise SystemExit(2)

    engine = create_async_engine(DATABASE_URL, echo=False)
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with async_session() as session:
        # 从数据库读取 LLM 配置
        llm_config = await get_llm_config(session)
        if not llm_config:
            print("错误：未配置 LLM API Key")
            print("请在 Tridea 设置页面配置 Chat API Key 后重试")
            return

        print(f"使用 LLM: {llm_config['model']} @ {llm_config['base_url']}")

        # 初始化 LLM 客户端
        from app.ai.llm import LLMClient
        llm = LLMClient(
            chat_base_url=llm_config["base_url"],
            chat_api_key=llm_config["api_key"],
            chat_model=llm_config["model"],
        )
        # 查询需要重分类的 combo
        query = select(Combo).where(Combo.is_active == True)
        if not args.force:
            query = query.where(
                Combo.category == "practical",
                Combo.practicality_score == 0.5
            )
        if args.limit > 0:
            query = query.limit(args.limit)

        result = await session.execute(query)
        combos = result.scalars().all()

        print(f"找到 {len(combos)} 条需要重分类的 combo")
        if not combos:
            print("没有需要重分类的数据")
            return

        # 分批处理
        updated = 0
        failed = 0
        for i in range(0, len(combos), args.batch_size):
            batch = combos[i:i + args.batch_size]
            print(f"\n处理批次 {i // args.batch_size + 1}（{len(batch)} 条）...")

            tasks = [classify_combo(llm, c.content) for c in batch]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            for combo, result in zip(batch, results):
                if isinstance(result, Exception) or result is None:
                    print(f"  失败: {combo.id[:8]}... - {result}")
                    failed += 1
                    continue

                print(f"  {combo.id[:8]}... {combo.content[:30]}...")
                print(f"    分类: {result.get('category', '?')}, 实用性: {result.get('practicality_score', '?')}, 标签: {result.get('tags', [])}")

                if not args.dry_run:
                    old_category = combo.category
                    old_score = combo.practicality_score
                    combo.category = result.get("category", "practical")
                    combo.practicality_score = result.get("practicality_score", 0.5)
                    combo.tags = result.get("tags", [])
                    # 卡 a00df542：**留痕与业务写入同事务**（record_activity 自己不 commit，
                    # 由这里的 session.commit() 统一提交）⇒ 不存在"combo 改了、账没记上"。
                    # action 用 `reclassify_combo`（机读可筛：GET /api/activity?action=reclassify_combo）。
                    await record_activity(
                        session,
                        actor=args.by.strip(),
                        action="reclassify_combo",
                        note=f"script:reclassify_combos combo={combo.id[:8]}",
                        detail={
                            "endpoint": "scripts/reclassify_combos.py",
                            "combo_id": combo.id,
                            "old": {"category": old_category, "practicality_score": old_score},
                            "new": {"category": combo.category,
                                    "practicality_score": combo.practicality_score},
                        },
                    )
                    updated += 1

            if not args.dry_run:
                await session.commit()
                print(f"  已提交 {len(batch)} 条（含 activity 留痕 actor={args.by.strip()}）")

            # 避免速率限制
            if i + args.batch_size < len(combos):
                await asyncio.sleep(1)

        print(f"\n完成：{updated} 条已更新，{failed} 条失败")
        if args.dry_run:
            print("(dry-run 模式，未写入数据库)")

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
