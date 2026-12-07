import uuid
from datetime import datetime, timezone

from sqlalchemy import String, Text, DateTime, Integer
from sqlalchemy.orm import Mapped, mapped_column

from app.constants import WORK_STATUS_DEFAULT
from app.database import Base
from app.models.types import JsonValue


# ⚠️ **标准口径**（老板 2026-10-01 裁决 R-20261001-14 ①，2026-10-02 落实）：
#   本表**收窄为「仅 CLI `work` 命令组内部使用」**（全史仅 2 行）。
#   ⚠️ **它与任务卡是两套对象**：`work claim` 领的是**工作项队列项**，**不是任务卡**；
#   把 `work claim` 当"领卡"用 ⇒ 卡的状态与归属一点没动、而且不报错（真实踩过）。
#   领卡请用 `task claim <卡id> --by …`。
#   为什么不删：删它要动 `work` 五端点 + CLI 命令组 + 测试；而这条坑**已在 CLI help 写清**。
#   事实记录见 docs/taskboard/DECISION-zero-traffic.md（A4 行）。
class WorkItem(Base):
    """整理工作队列项 work_items —— v4.0 P3（方案 §5.3.5 领取制队列）。

    入队由人/agent 驱动（本轮不做 L2 自动入队规则）；claim 带租约（5min），
    agent 崩了租约过期自动回 pending 可重领；连续失败 3 次进 dead_letter 等人看。

    新表；由 Base.metadata.create_all 建表，不进 run_migrations。
    """

    __tablename__ = "work_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    work_type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    target_type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    target_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default=WORK_STATUS_DEFAULT, index=True)

    # 领取制租约（§5.3.5）：claim 时写入 lease_by + lease_expires_at = now+300s
    lease_by: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # 连续失败计数（fail 自增，<3 回 pending，≥3 转 dead_letter）
    attempts: Mapped[int] = mapped_column(Integer, default=0)

    # 完成结果 / 错误信息（不暴露内部敏感字段，对齐 P1 jobs 风格）
    result: Mapped[str] = mapped_column(Text, default="")
    # 成本自报（§5.3.11）：agent 经 work complete 自报 tokens_used，Settings 按 writer 汇总
    tokens_used: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # 入队时的附加上下文（JSON，如 triage 的 note_id / overlap 的候选对）
    payload: Mapped[dict] = mapped_column(JsonValue, default=dict)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class WriterLease(Base):
    """写者全局单写者租约 writer_lease —— v4.0 P3（§5.3.4 外部 agent 互斥）。

    单行租约表（固定 id 常量，全局唯一锁）。epoch = holder + 获取时间戳（§5.3.11 简化定案）。

    新表；由 Base.metadata.create_all 建表，不进 run_migrations。
    """

    __tablename__ = "writer_lease"

    # 固定单行 id：全局唯一的写者锁
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    holder: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # 防僵尸写入的 fencing token：holder + 获取时间戳
    epoch: Mapped[str | None] = mapped_column(String(128), nullable=True)
    acquired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
