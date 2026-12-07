import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


# ⚠️ **标准口径**（老板 2026-10-01 裁决 R-20261001-14 ①，2026-10-02 落实）：
#   本表与"步骤 UI"**保留取数、永不上 UI**（前端 `STEPS_UI_ENABLED=false`）。
#   为什么不删：删它要牵动 steps 三端点 / CLI 三条子命令 / `TaskResponse.step_summary`
#   与一整份测试；而它是有意义的"结构化进度"能力，缺的是**使用习惯**，不是"该砍"。
#   全库 0 行的**事实**记录在 docs/taskboard/DECISION-zero-traffic.md（A2 行）。
#   ⇒ 看到"步骤恒为空"时：这是**已裁决的现状**，不是 bug，也不是漏接线。
class TaskStep(Base):
    """任务步骤 —— AI-first 结构化进度模型（T-51）。

    独立 task_steps 表，与 tasks 表通过 FK task_id 关联；
    步骤完全独立于 work_queue 租约体系（步骤完成不重置租约，仅 POST /done 释放）。

    新表；由 Base.metadata.create_all 建表，不进 run_migrations
    （但 database.py migrations 版本 333 记录版本号，并 CREATE INDEX 确保索引存在）。
    """

    __tablename__ = "task_steps"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    seq: Mapped[int] = mapped_column(nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    # pending | in_progress | done | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    assignee: Mapped[str | None] = mapped_column(String(100), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (
        UniqueConstraint("task_id", "seq", name="uq_task_steps_task_id_seq"),
    )