from pydantic import BaseModel
from typing import Optional
from datetime import datetime


class ComboResponse(BaseModel):
    id: str
    content: str
    content_en: str = ""
    parent_ids: list[str]
    combo_level: int
    value_score: float
    combo_type: str
    source: str
    is_active: bool
    stale_reason: Optional[str] = None
    source_job_id: Optional[str] = None
    created_at: datetime
    category: str = "practical"
    practicality_score: float = 0.5
    tags: list[str] = []
    score_breakdown: dict = {}
    score_version: int = 1
    rescore_status: str = "pending"
    rescored_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class ComboUpdateRequest(BaseModel):
    content_en: Optional[str] = None
    category: Optional[str] = None
    practicality_score: Optional[float] = None
    tags: Optional[list[str]] = None
    score_breakdown: Optional[dict] = None


class ComboList(BaseModel):
    items: list[ComboResponse]
    total: int
    category_counts: dict[str, int] = {}
    combo_type_counts: dict[str, int] = {}


class AutoTriggerResponse(BaseModel):
    message: str
    queued: int
    job_ids: list[str]


class GenerateRequest(BaseModel):
    parent_ids: list[str]
    manual_prompt: Optional[str] = None
    fusion_mode: Optional[str] = None
    chat_base_url: Optional[str] = None
    chat_api_key: Optional[str] = None
    chat_model: Optional[str] = None
