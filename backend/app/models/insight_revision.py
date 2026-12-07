"""建议版本历史 insight_revisions —— T-53（原地迭代 + 谱系追踪）。

每一行 = **某一版的全文存档（含当时那一版的依据）**：title / rationale / risk /
evidence / confidence / model / writer 都是**改动前**那一版的原文，note 记录
「为什么改」（修订理由，必填）。正表 insights 只保留**当前版**与
revision / revised_by / revised_at 三个指针列，历史一律读本表 ——
于是「改了什么都可回溯、为什么改可解释」。

写入时机：`POST /api/insights/{id}/revise` 同事务写一行，
revision = **更新前**的 `insights.revision`（即被本次修订取代的那一版）。
只改单条建议的原地迭代走本表；跨建议的分叉/合并走 lineage_nodes。

新表；由 Base.metadata.create_all 建表，不进 run_migrations
（database.py 迁移 337 仅记录版本号 + 防御性建索引，与 task_steps(333) 同例）。
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.types import JsonValue


class InsightRevision(Base):
    """一条建议的某一版全文（含当时的依据与本次修订理由）。"""

    __tablename__ = "insight_revisions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    insight_id: Mapped[str] = mapped_column(String(36), index=True)  # 无外键（与 app_specs.project_id 同风格）
    # 该版版本号：等于写入时 insights.revision（1 = 初版）
    revision: Mapped[int] = mapped_column(Integer)

    title: Mapped[str] = mapped_column(String(200), default="")
    rationale: Mapped[str] = mapped_column(Text, default="")
    risk: Mapped[str] = mapped_column(Text, default="")
    # 沿用 JsonValue（SQLite TEXT 存 JSON），与 insights.evidence 同型
    evidence: Mapped[list] = mapped_column(JsonValue, default=list)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    model: Mapped[str] = mapped_column(String(100), default="")
    writer: Mapped[str] = mapped_column(String(100), default="")

    # 修订理由（灵魂字段，必填）：本版被取代的原因，与谱系 note 同一条文本
    note: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
