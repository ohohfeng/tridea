import uuid
from datetime import datetime
from sqlalchemy import String, Boolean, Integer, DateTime, Text, Float
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from app.models.types import JsonList


class ScheduleConfig(Base):
    __tablename__ = "schedule_config"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # v4 §0 决策 5：auto-combo / backfill 自动扇出默认关闭。
    # 与 enabled（定时任务开关）解耦：enabled 管"到点自动跑一轮"，
    # auto_fanout_enabled 管"存一条便签是否顺手派生后续工作"。
    # 两者默认都是 False —— 手动 combo / 手动 backfill 路径不受影响。
    auto_fanout_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    interval_value: Mapped[int] = mapped_column(Integer, default=24)
    interval_unit: Mapped[str] = mapped_column(String(10), default="hours")
    chat_base_url: Mapped[str] = mapped_column(Text, default="")
    chat_api_key: Mapped[str] = mapped_column(Text, default="")
    chat_model: Mapped[str] = mapped_column(String(200), default="")
    embed_base_url: Mapped[str] = mapped_column(Text, default="")
    embed_api_key: Mapped[str] = mapped_column(Text, default="")
    embed_model: Mapped[str] = mapped_column(String(200), default="")
    combo_threshold: Mapped[float] = mapped_column(Float, default=0.6)
    merge_threshold: Mapped[float] = mapped_column(Float, default=0.85)
    max_combos: Mapped[int] = mapped_column(Integer, default=10)
    auto_combo_top_k: Mapped[int] = mapped_column(Integer, default=5)
    auto_combo_value_threshold: Mapped[float] = mapped_column(Float, default=0.35)
    auto_combo_max_per_note: Mapped[int] = mapped_column(Integer, default=9999)
    last_run_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    # T-33：上游检查开关与频率（默认 6 小时）。
    # 刻意独立于 interval_value/unit —— 后者是 auto_combo 的 24h，语义与默认值都不同，
    # 复用会导致改一个影响另一个。
    upstream_check_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    upstream_check_interval_hours: Mapped[int] = mapped_column(Integer, default=6)
    upstream_last_run_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    # 批次 2（2026-11-14）：文件巡检定时。独立于 interval_value/unit（同 327 的理由）。
    # DDL 默认 0 = 升级后先关（授权动作另走设置页/显式开启），迁移 341 交付。
    file_scan_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    file_scan_interval_hours: Mapped[int] = mapped_column(Integer, default=24)
    file_scan_last_run_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    search_engines: Mapped[list[str]] = mapped_column(JsonList, default=lambda: ["github"])
