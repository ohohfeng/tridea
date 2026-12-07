import uuid
from datetime import datetime
from sqlalchemy import String, Text, DateTime, Float, Integer, Boolean, text
from sqlalchemy.orm import Mapped, mapped_column
from app.constants import PROJECT_STATUS_DEFAULT
from app.database import Base
from app.models.types import JsonValue


class Project(Base):
    """Project registry — P1 skeleton for the task-driven board (v4.0).

    New table; created by Base.metadata.create_all, NOT by run_migrations
    (schema_migrations tests assert an exact version list).
    """

    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    # 项目标识（CLI / agent 定位用）；由后端从 name 生成并保证唯一
    slug: Mapped[str] = mapped_column(String(200), nullable=False, unique=True, index=True)
    repo_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default=PROJECT_STATUS_DEFAULT, index=True)
    completion: Mapped[float] = mapped_column(Float, default=0.0)
    tech_stack: Mapped[list] = mapped_column(JsonValue, default=list)
    direction: Mapped[str | None] = mapped_column(Text, nullable=True)
    pain_points: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_review_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 稳定性（§2.1）：stability_days 由 last_incident_at 推算（稳定 = 距上次事故的天数）
    last_incident_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    stability_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tags: Mapped[list] = mapped_column(JsonValue, default=list)
    # ── 项目锁 + 上游跟踪（T-33，迁移 326）────────────────────────────
    # 锁 = 唯一的「是否接受建议」总闸，与来源（自有/开源）正交。
    # 加锁后：①卡片零提示；②后台连上游检查都不做（不进队、不搜索、不比对）。
    is_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    upstream_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 检查到的上游最新版本（事实）
    upstream_latest_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 用户已知悉的版本（事实）——“有新版本”= latest 有值 且 != known，读取时派生
    upstream_known_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    upstream_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # ── 敏感隔离（阶段 1，迁移 344 / 总卡 267e64a4）────────────────────────
    # 项目级敏感标记：普通身份（无特权令牌）读不到、改不了，也不能把它置 True；
    # 只有持有 TRIDEA_SENSITIVE_TOKEN 的特权身份才能创建/读取/修改敏感项目。
    #
    # 为什么 `server_default=text("0")`（本仓其它 Boolean 列都没有）：`create_all` 只建新表、
    # **不改老表**，所以「新库」靠这里的 server default 拿到跟「迁移 344 给老库补的
    # NOT NULL DEFAULT 0」**逐字相同**的 DDL；否则老库默认 0、新库无默认，任何漏写该列的
    # 裸 SQL INSERT 老库成功新库失败（测试里就有这种 INSERT，见 test_req_derivation.py）。
    # 默认 False = 存量行升级后全部「普通」，阶段 1 行为逐字不变。
    sensitive: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    @property
    def upstream_has_update(self) -> bool:
        """派生属性：是否有新版本。

        刻意不物化成列 —— 「是否有更新」是 latest != known 的计算结果，
        存成第三份状态会在比对逻辑变更时产生不一致。只存事实，判断现算。
        """
        return bool(
            self.upstream_url
            and self.upstream_latest_version
            and self.upstream_latest_version != self.upstream_known_version
        )
