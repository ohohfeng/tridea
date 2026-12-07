import uuid
from datetime import datetime
from sqlalchemy import String, Text, DateTime, Float, Integer, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column
from app.constants import (
    PRIORITY_DEFAULT,
    RISK_LEVEL_DEFAULT,
    TASK_STATUS_DEFAULT,
)
from app.database import Base
from app.models.types import JsonValue


class Task(Base):
    """Task card — P1 skeleton for the task-driven board (v4.0).

    New table; created by Base.metadata.create_all, NOT by run_migrations.
    project_id nullable = 未归类 task.
    """

    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    detail: Mapped[str] = mapped_column(Text, default="")
    project_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    status: Mapped[str] = mapped_column(String(20), default=TASK_STATUS_DEFAULT, index=True)
    # int 直接映射 P0-P3（0=P0 最高，3=P3 最低）；默认 3 = 最低优先级（§11 #2）
    priority: Mapped[int] = mapped_column(Integer, default=PRIORITY_DEFAULT)
    estimate_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    planned_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    depends_on: Mapped[list] = mapped_column(JsonValue, default=list)
    source: Mapped[str] = mapped_column(String(100), default="manual")
    evidence: Mapped[list] = mapped_column(JsonValue, default=list)
    risk: Mapped[str] = mapped_column(Text, default="")
    risk_level: Mapped[str] = mapped_column(String(20), default=RISK_LEVEL_DEFAULT)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # T-35：完成备注（原型铁律：完成必带 note；done_by 记完成者 human/agent:xxx）
    completed_note: Mapped[str] = mapped_column(Text, default="")
    done_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # 3090cc04：卡级归属软限制（不阻断，必留痕）。语义 human | agent:<name> | env:<machine>；
    # null = 未指定（行为完全不变 —— 向后兼容验收⑤）。
    owner_hint: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # 3090cc04 配套：写作用域（路径/仓库标识列表，advisory 非锁 —— 卡面实证软约束够用）。
    # null/空 = 无作用域约束。
    write_scopes: Mapped[list | None] = mapped_column(JsonValue, nullable=True)
    # MAW task-1（ready 消费面）：本卡当前被什么挡住 —— human=等人拍板、condition=等外部条件。
    # 可空、无 DDL 默认（NULL = 无等待，存量不回填）；值域 human|condition 由 schema 层校验
    # （迁移层不查值域，见 database.py 迁移 343 注释）。ready 视图只收 waiting_on IS NULL 的卡。
    waiting_on: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # T-54：完成凭据（二次检测）—— 谁复核、用什么方法、何时。全可空、无索引。
    # NULL = 没记录（老卡 / 未做复核），不是「复核没过」；只允许经 done 端点写入。
    checked_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    check_method: Mapped[str | None] = mapped_column(String(20), nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
