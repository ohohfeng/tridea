from pydantic import BaseModel
from typing import Optional
from datetime import datetime


class ScheduleConfigResponse(BaseModel):
    id: str | None
    enabled: bool
    # v4 §0 决策 5：存便签后是否自动派生 backfill / auto-combo（默认关）
    auto_fanout_enabled: bool = False
    interval_value: int
    interval_unit: str
    chat_base_url: str
    # v4 P1: 凭据安全 —— 响应不再回传 key 原文（恒为 ""），改由 hint + has_ 布尔表达
    chat_api_key: str = ""
    chat_api_key_hint: str = ""
    has_chat_api_key: bool = False
    chat_model: str
    embed_base_url: str
    embed_api_key: str = ""
    embed_api_key_hint: str = ""
    has_embed_api_key: bool = False
    embed_model: str
    combo_threshold: float
    merge_threshold: float
    max_combos: int
    auto_combo_top_k: int
    auto_combo_value_threshold: float
    auto_combo_max_per_note: int
    last_run_at: Optional[datetime] = None
    file_scan_enabled: bool = False
    file_scan_interval_hours: int = 24
    file_scan_last_run_at: Optional[datetime] = None
    created_at: datetime | None
    updated_at: datetime | None
    search_engines: list[str] = ["github"]

    class Config:
        from_attributes = True


class ScheduleConfigUpdate(BaseModel):
    enabled: bool
    auto_fanout_enabled: bool = False
    interval_value: int = 24
    interval_unit: str = "hours"
    chat_base_url: str = ""
    chat_api_key: str = ""
    chat_model: str = ""
    embed_base_url: str = ""
    embed_api_key: str = ""
    embed_model: str = ""
    combo_threshold: float = 0.6
    merge_threshold: float = 0.85
    max_combos: int = 10
    auto_combo_top_k: int = 5
    auto_combo_value_threshold: float = 0.35
    auto_combo_max_per_note: int = 9999
    file_scan_enabled: bool = False
    file_scan_interval_hours: int = 24
    search_engines: Optional[list[str]] = None
