import uuid
from datetime import datetime
from sqlalchemy import String, Text, DateTime, Float, Integer
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from app.models.types import JsonList


class Combo(Base):
    __tablename__ = "combos"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_en: Mapped[str] = mapped_column(Text, default="")  # v3.0: 英文版本( combiner 生成,此前未写入 DB )
    parent_ids: Mapped[list[str]] = mapped_column(JsonList, default=list)
    combo_level: Mapped[int] = mapped_column(Integer, default=1)
    value_score: Mapped[float] = mapped_column(Float, default=0.0)
    combo_type: Mapped[str] = mapped_column(String(50), default="auto")
    source: Mapped[str] = mapped_column(String(20), default="hybrid")
    is_active: Mapped[bool] = mapped_column(default=True)
    stale_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # 触发创建该 Combo 的派生 Job 标识（重放幂等）。一个 Job 可创建多个 Combo，故不可 unique。
    source_job_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    category: Mapped[str] = mapped_column(String(20), default="practical")
    practicality_score: Mapped[float] = mapped_column(Float, default=0.5)
    tags: Mapped[list[str]] = mapped_column(JsonList, default=list)
    score_breakdown: Mapped[dict] = mapped_column(JsonList, default=dict)
    score_version: Mapped[int] = mapped_column(Integer, default=1)
    rescore_status: Mapped[str] = mapped_column(String(20), default="pending")
    rescored_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    def parent_uuid_list(self) -> list[uuid.UUID]:
        return [uuid.UUID(p) for p in self.parent_ids]
