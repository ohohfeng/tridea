import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.types import JsonList


class LineageNode(Base):
    """决策谱系基础表 lineage_nodes —— v4.0 P2（方案 §2.4 写入时机 + §7.1）。

    四种关键动作（想法提升 promote / 任务完成 complete / 采纳 adopt / 否决 reject）
    落一个带理由的节点；note 为决策理由，必填（§2.3/§7.3 同款账本纪律）。

    - P2 为基础形态（写 + 查）；
    - P4（T-34）：补齐方案 §2.1 的树结构字段（root_id/parent_id/depth/is_mainline/
      status/branch_label/merged_from），支撑分叉/复活/合并回主线。
      老字段全部保留：node_type/source_ref/note/actor 是既有数据的命脉；
      note 仍是决策理由的灵魂字段。老数据回填：全部视为主线（is_mainline=1,
      depth=0, status 按 node_type 映射）。
    - 新列同时由 run_migrations(328) 对既有库补齐（create_all 不改老表）。
    """

    __tablename__ = "lineage_nodes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    node_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    # 来源对象 id（task / note / insight…）；可空 = 尚未关联具体对象
    source_ref: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    note: Mapped[str] = mapped_column(Text, nullable=False)  # 决策理由（灵魂字段，必填）
    actor: Mapped[str] = mapped_column(String(100), nullable=False)  # human | agent:<name>
    # ── P4 树结构（方案 §2.1）───────────────────────────────
    # 根节点 id：一次查询即可拉整棵树；根节点自身 root_id == id
    root_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    # 父节点 id：根节点为 NULL；复活/合并时指向被复活/被合并的节点或主线锚点
    parent_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    branch_label: Mapped[str] = mapped_column(String(20), default="", nullable=False)  # 分支名 A/B/D…
    depth: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_mainline: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # active/adopted/rejected/parked/suggested/merged（老数据按 node_type 映射回填）
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False, index=True)
    # 合并回主线时的来源节点 id 列表（json 数组）
    merged_from: Mapped[list] = mapped_column(JsonList, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


# 树查询复合索引：按根拉整棵树 + 按父找孩子
Index("ix_lineage_root_depth", LineageNode.root_id, LineageNode.depth)
