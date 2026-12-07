import uuid
import json
from datetime import datetime
from sqlalchemy import String, Text, DateTime, Integer, Float, TypeDecorator
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class JsonList(TypeDecorator):
    impl = Text
    cache_ok = True
    def process_bind_param(self, value, dialect):
        return json.dumps(value) if value is not None else None
    def process_result_value(self, value, dialect):
        return json.loads(value) if value is not None else None


class Note(Base):
    __tablename__ = "notes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    content: Mapped[str] = mapped_column(Text, nullable=False)
    author: Mapped[str] = mapped_column(String(100), default="anonymous")
    embedding: Mapped[list[float]] = mapped_column(JsonList, nullable=True)
    embedding_status: Mapped[str] = mapped_column(String(20), default="missing")
    embedding_content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    embedding_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[list[str]] = mapped_column(JsonList, default=list)
    is_active: Mapped[bool] = mapped_column(default=True)
    # ── WS-T1（候选 G 修订 · 老板 2026-10-21 拍板「issues 由 tridea 自己管」）────────
    # 把 issue 的**身份**与**状态**从「正文约定」搬进列：
    #   kind   = note | issue（issue 从"猜正文/撞 tag"变成等值筛选）
    #   status = open | working | fixed | wontfix（普通 note 恒 NULL —— 它没有生命周期）
    # ⚠️ `default=` 只对**新 INSERT** 生效、不进 schema ⇒ DDL 里必须显式写 DEFAULT
    #    （见 migrations/add_note_kind_status.py 的纪律 1）。两处必须一致，
    #    否则存量全 NULL、列静默空转。
    # ⚠️ status 非空 ⇒ kind 必须是 issue（schemas/note.py 422 + 守卫查询双保险）。
    kind: Mapped[str] = mapped_column(String(16), default="note")
    status: Mapped[str | None] = mapped_column(String(16), nullable=True, default=None)
    # T-44 消费闭环：纸条所有行动路径（task done/dropped、insight dismissed）全部终态后置位。
    # NULL = 未消费。⚠️ 不要复用 is_active —— 那是删除语义（级联作废 combo + 从墙上消失）。
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    consumed_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # ── T-52 纸条归属（agent 在既有轮次里判断后写回；不建判定服务）──────
    # 全可空：NULL = 未判断/未归属。priority 编码与 tasks 一致（0=P0 最高 … 3=P3 最低）。
    # **不加 index**：本表 70 行量级，且 create_all 不改老表 ⇒ 加索引会导致
    # 「新库有索引、老库没有」的隐性不一致（迁移只能加列）。
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    priority: Mapped[int | None] = mapped_column(Integer, nullable=True)
    judge_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    judged_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    judged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
