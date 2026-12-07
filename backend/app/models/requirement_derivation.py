"""需求台账派生视图模型（B-mini）—— 方案 A 结果的持久化落点。

背景：`X:\\Workspace\\tridea-data\\derived\\derived_view.sqlite3` 里的派生结果（573 条 → 314 组）
此前只存在于独立文件，存在「记录丢失 / 下次接手要重跑」的风险。本模块把同一份派生数据
**搬进 tridea 生产库**，作为需求真源（`requirement_entries`）的**只读旁路**：

- `requirement_derivation_runs`        每次归并运行（全量 / warm-start 增量）的审计
- `requirement_derivations`            派生组（claim / state / relation / flags / quote）
- `requirement_derivation_members`     组 ↔ 源条目 id 映射（详情永远回源 id）
- `requirement_derivation_project_state` 每项目当前生效的 run + 已归并到的最大 entry id

三条硬约束（与方案 A 报告一致）：
1. **只读旁路**：这些表只由回填脚本 / 派生同步写；不改 `requirement_entries` 一个字节。
2. **不是真源**：claim 是 ≤80 字摘要，详情回 `member_ids` → `requirement_entries.verbatim`；
   flags 是「请人看一眼」的队列，不是裁决结果。
3. **新表走 create_all**（本仓惯例，见 `models/project.py` 注释）：不往 `schema_migrations`
   塞版本号，避免污染既有精确版本列表断言；`init_db` 在服务启动时建表。

表结构刻意与派生库 `dv_*` 对齐（runs/groups/members/project_state），便于回填脚本逐行搬运。
"""
from datetime import datetime

from sqlalchemy import (
    Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class RequirementDerivationRun(Base):
    """一次派生归并运行（只增，便于审计「这份视图是哪次跑出来的」）。"""

    __tablename__ = "requirement_derivation_runs"

    run_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    started_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    finished_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    mode: Mapped[str] = mapped_column(String(20), nullable=False, default="live")
    model: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    source_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    source_digest: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    sends: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    usage_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="COMPLETE")
    imported_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, server_default=text("CURRENT_TIMESTAMP"))


class RequirementDerivation(Base):
    """派生组（当前有效要求 / 重复 / 修订 / 冲突 / 含糊 / 噪声）。"""

    __tablename__ = "requirement_derivations"
    __table_args__ = (
        UniqueConstraint("run_id", "group_key", name="uq_req_deriv_run_group"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("requirement_derivation_runs.run_id"), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id"), nullable=False, index=True)
    # 派生库里的组键（同 run 内唯一；跨 run 会随 run 重打，组身份以 ids 为准）
    group_key: Mapped[str] = mapped_column(String(120), nullable=False)
    claim: Mapped[str] = mapped_column(Text, nullable=False, default="")
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="current")
    relation: Mapped[str] = mapped_column(String(20), nullable=False, default="standalone")
    # JSON 数组字符串：["conflict","vague","noise"]
    flags: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    flag_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    quote: Mapped[str | None] = mapped_column(Text, nullable=True)
    quote_literal: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    confidence: Mapped[str] = mapped_column(String(20), nullable=False, default="certain")
    n_members: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class RequirementDerivationMember(Base):
    """组 ↔ 源条目映射。详情永远回 `requirement_entries`，claim 只是索引。"""

    __tablename__ = "requirement_derivation_members"

    derivation_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("requirement_derivations.id", ondelete="CASCADE"),
        primary_key=True)
    entry_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("requirement_entries.id"), primary_key=True, index=True)


class RequirementDerivationProjectState(Base):
    """每项目当前生效的派生状态（指针；派生组以 `last_run_id` 那批为准）。"""

    __tablename__ = "requirement_derivation_project_state"

    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id"), primary_key=True)
    project: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    last_max_entry_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_run_id: Mapped[str | None] = mapped_column(
        String(40), ForeignKey("requirement_derivation_runs.run_id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, server_default=text("CURRENT_TIMESTAMP"))