import uuid
from datetime import datetime
from sqlalchemy import String, Text, DateTime, Float, Integer, Boolean
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from app.models.types import JsonList


class AppSpec(Base):
    __tablename__ = "app_specs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    combo_id: Mapped[str] = mapped_column(String(2000), nullable=True)  # v3.0: 100→2000,支持多 combo uuid
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    spec_markdown: Mapped[str] = mapped_column(Text, nullable=False)
    doc_path: Mapped[str] = mapped_column(String(500), nullable=True)
    feasibility_score: Mapped[float] = mapped_column(Float, default=0.0)
    verified_sources: Mapped[list[str]] = mapped_column(JsonList, default=list)
    status: Mapped[str] = mapped_column(String(50), default="draft")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    # v2.4: 迭代优化新增字段
    attempt_count: Mapped[int] = mapped_column(Integer, default=1)
    attempt_history: Mapped[list] = mapped_column(JsonList, default=list)
    search_engine_used: Mapped[str] = mapped_column(String(20), default="github")
    improvement_notes: Mapped[str] = mapped_column(Text, default="")

    # v2.5: 用户输入持久化 + 会话续写
    user_prompt: Mapped[str] = mapped_column(Text, default="")           # 用户这一轮输入的描述
    thread_id: Mapped[str] = mapped_column(String(36), default="")        # 会话 id,同一会话的所有方案共享
    parent_spec_id: Mapped[str] = mapped_column(String(36), nullable=True)  # 上一版方案的 id(regenerate 生成);首轮为 null
    source_job_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    # T-48（P4-1）：归属项目（可空 = 无归属的记录型方案）。不加外键，与
    # parent_spec_id/source_job_id 同风格；加锁项目不得被归属（双层 409）。
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)

    # v2.6: 生成角色（architect / skill-creator / creative / tech-writer）
    role: Mapped[str] = mapped_column(String(50), default="architect")

    # v3.0: 开放融合与真实 token 用量
    open_fusion_used: Mapped[bool] = mapped_column(Boolean, default=False)
    external_concepts: Mapped[list] = mapped_column(JsonList, default=list)
    total_input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    estimated_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    truncated: Mapped[bool] = mapped_column(Boolean, default=False)
