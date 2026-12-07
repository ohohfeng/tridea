"""需求真源台账（req-ledger）模型 —— 卡 40175b4c / 规格 `docs/req-ledger-module-design.md`。

逐字铁律 schema 化：`verbatim / r_id / source / project_id` 的任何 UPDATE、以及一切 DELETE
由**数据库触发器**拒绝（迁移 340，见 `app/database.py`）—— 即使 API 有洞、有人直连库，
历史也改不动、删不掉。API 层只提供 INSERT 与 status 变更两个通道。

表由 create_all 建（本仓惯例：**新表不经 run_migrations**，见 models/project.py 同款注释；
schema_migrations 测试断言精确版本列表）；触发器与 FTS5 虚表由迁移 340 建
（create_all 做不了这两个）。status 是唯一可变列，每次变更落 `req_status_log`
（append-only 审计，无任何改/删通道）。
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.constants import REQ_STATUS_DEFAULT
from app.database import Base


class RequirementEntry(Base):
    """一条用户原话（逐字）。append-only：verbatim 不可改、行不可删（触发器兜底）。

    ⚠️ 规格草案写 `project_id INTEGER`，随仓库惯例适配为 `String(36)` ——
    本仓 `projects.id` 是 UUID 字符串（models/project.py），偏离已在交付报告列明。
    """

    __tablename__ = "requirement_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id"), nullable=False, index=True
    )
    # R-YYYYMMDD-NN 兼容键（导入期使用）。可空；同项目内**不**唯一
    # （导入的 md 台账可能含多条同名 r_id；supersedes 解析取最新一条）
    r_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    # 用户原话逐字 —— 禁止任何改写（触发器保护；API 层也从不提供改通道）
    verbatim: Mapped[str] = mapped_column(Text, nullable=False)
    # 一句话上下文。不在逐字铁律保护列内（是 AI 概括字段），但 API 同样不提供改通道
    context: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 来源，白名单 = constants.REQ_SOURCES（规格 §2 的三值）
    source: Mapped[str] = mapped_column(String(40), nullable=False)
    # 本条取代谁（指向被取代的旧条目）。规格 §2 "superseded 状态写入时必须带 supersedes_id"
    supersedes_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("requirement_entries.id"), nullable=True
    )
    # 唯一可变列（active | superseded | sunk，词表 = constants.REQ_STATUSES）。
    # server_default 与规格草案 §2 的 `DEFAULT 'active'` 一致：裸 SQL / 导入脚本
    # 不带 status 也能落库（Python 侧 default 只护 ORM 路径）。
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=REQ_STATUS_DEFAULT,
        server_default=REQ_STATUS_DEFAULT, index=True,
    )
    status_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 用户说话时间（ISO 原样字符串，导入期回填）。TEXT 而非 DateTime：保持逐字往返，
    # 导入侧不必猜时区（规格 §2 原案即 TEXT）
    occurred_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    # server_default 与规格草案 §2 的 `DEFAULT (datetime('now'))` 一致：裸 SQL / 导入脚本
    # 不带 created_at 也能落库（CURRENT_TIMESTAMP 即 SQLite 的 UTC now，与 utcnow 同源）。
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, server_default=text("CURRENT_TIMESTAMP")
    )
    # 仅 status 变更时由 API 层维护（不用 onupdate：避免任何 ORM 写路径顺带刷新）
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ReqStatusLog(Base):
    """status 变更留痕（append-only 审计）。只增，无任何改/删 API 或 ORM 通道。

    规格 §2：PATCH status 每次变更恰好落一行；old_status 为 NULL = 初始即该状态
    （本批 INSERT 不落初始行 —— 留痕语义是「变更」，规格 A4 按变更计数）。
    """

    __tablename__ = "req_status_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entry_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("requirement_entries.id"), nullable=False, index=True
    )
    old_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    new_status: Mapped[str] = mapped_column(String(20), nullable=False)
    actor: Mapped[str] = mapped_column(String(100), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # server_default 与规格草案 §2 的 `DEFAULT (datetime('now'))` 一致：裸 SQL / 导入脚本
    # 不带 created_at 也能落库（CURRENT_TIMESTAMP 即 SQLite 的 UTC now，与 utcnow 同源）。
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, server_default=text("CURRENT_TIMESTAMP")
    )
