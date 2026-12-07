from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class AppSpecResponse(BaseModel):
    id: str
    combo_id: Optional[str]
    name: str
    spec_markdown: str
    doc_path: Optional[str]
    feasibility_score: float
    verified_sources: list[str]
    status: str
    created_at: datetime
    attempt_count: int = 1
    attempt_history: list = Field(default_factory=list)
    search_engine_used: str = "github"
    improvement_notes: str = ""
    user_prompt: str = ""
    thread_id: str = ""
    parent_spec_id: Optional[str] = None
    source_job_id: Optional[str] = None
    project_id: Optional[str] = None  # T-48（P4-1）：归属项目 id（None = 无归属）
    truncated: bool = False  # v2.6: LLM 输出被 max_tokens 截断标记,前端据此提示用户
    role: str = "architect"  # v2.6: 生成角色
    open_fusion_used: bool = False
    external_concepts: list = Field(default_factory=list)
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    estimated_cost_usd: Optional[float] = None

    model_config = ConfigDict(from_attributes=True)


class RecommendRequest(BaseModel):
    prompt: Optional[str] = None
    max_combos: int = 10
    min_score: float = 0.3
    min_practicality: float = 0.4
    category_filter: Optional[list[str]] = None
    role: str = "architect"
    # T-48（P4-1）：归属项目 id；给定则落库 app_specs.project_id 并把项目档案注入 prompt。
    # 加锁项目在 API 入口 + 落库前双层 409 拦截。
    project_id: Optional[str] = None
    chat_base_url: Optional[str] = None
    chat_api_key: Optional[str] = None
    chat_model: Optional[str] = None


class JobAcceptedResponse(BaseModel):
    job_id: str
    status: str


class RecommendResponse(JobAcceptedResponse):
    pass


class RegenerateRequest(BaseModel):
    prompt: Optional[str] = None
    max_combos: int = 10
    min_score: float = 0.3
    min_practicality: float = 0.4
    category_filter: Optional[list[str]] = None
    chat_base_url: Optional[str] = None
    chat_api_key: Optional[str] = None
    chat_model: Optional[str] = None
    role: Optional[str] = None


class RegenerateResponse(JobAcceptedResponse):
    pass


class AppSpecUpdateRequest(BaseModel):
    """用户编辑某个方案的用户输入描述"""
    user_prompt: Optional[str] = None


class AppSpecThreadItem(BaseModel):
    """会话历史版本链中的单条摘要"""
    id: str
    name: str
    feasibility_score: float
    status: str
    created_at: datetime
    user_prompt: str
    parent_spec_id: Optional[str] = None
    is_current: bool = False


class AppSpecListItem(BaseModel):
    """列表页摘要项（八项清单 S7 残留修复）：不含 spec_markdown 全文，
    只含后端确定性产出的 summary 纯文本摘要（前端列表卡只做映射）。"""

    id: str
    combo_id: Optional[str]
    name: str
    summary: str = ""
    doc_path: Optional[str]
    feasibility_score: float
    status: str
    created_at: datetime
    attempt_count: int = 1
    user_prompt: str = ""
    thread_id: str = ""
    parent_spec_id: Optional[str] = None
    project_id: Optional[str] = None  # T-48（P4-1）：归属项目 id（None = 无归属）
    role: str = "architect"  # v2.6: 生成角色
    truncated: bool = False

    model_config = ConfigDict(from_attributes=True)


class AppSpecList(BaseModel):
    items: list[AppSpecListItem]
    total: int
