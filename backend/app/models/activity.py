import uuid
from datetime import datetime

from sqlalchemy import String, Text, DateTime, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.types import JsonValue


class ActivityLog(Base):
    """activity_log — 双向状态同步的地基（v4.0 方案 §5.3.6 ①）。

    任务所有状态变更（人为 UI / agent CLI / 规则引擎）统一记一行：
    task_id / actor（human | agent:<name> | rule:<id>）/ action / from → to /
    at / note / detail（可选 JSON 轨迹，§11 #9）。

    - 新表；由 Base.metadata.create_all 建表，不进 run_migrations
      （schema_migrations 测试断言精确版本列表，与 P1 Task/Project 同例）。
    - 只增不减（审计地基，§5.3.6 表格），不设行数清理；
      膨胀防护收敛在 detail 字段内容上（单条截断 + 脱敏，见 services/activity.py）。
    - detail 双重职责：状态变更说明 + agent 调用轨迹采集（命令原文+参数+结果+耗时），
      为未来「内置工具化」留原料（§11 #9）；凭据绝不入痕。
    """

    __tablename__ = "activity_log"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # nullable：允许项目级/全局事件（如 agent acquire/release）不挂具体任务
    task_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    actor: Mapped[str] = mapped_column(String(100), nullable=False)  # human | agent:<name> | rule:<id>
    action: Mapped[str] = mapped_column(String(50), nullable=False)  # create | update | done | note | duplicate_complete | ...
    # from/to 仅在状态流转时有意义；from 是 Python 关键字，故用 from_status/to_status
    from_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    detail: Mapped[dict | None] = mapped_column(JsonValue, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_activity_task_created", "task_id", "created_at"),
    )
