from pydantic import BaseModel, field_validator, model_validator
from typing import Optional
from datetime import datetime

from app.schemas.insight import _check_actor
from app.constants import PRIORITY_MAX, PRIORITY_MIN

# ── WS-T1：issue 是 notes 的一等公民（候选 G 修订 · 老板 2026-10-21）───────────
# 契约（前后端冻结，见 team task-9）：
#   · kind   ∈ {note, issue}
#   · status ∈ {open, working, fixed, wontfix}，**只有 issue 有生命周期**
#   · kind=issue ⇒ project_id 必填（否则「按项目回看累计」不成立）
#   · status 非空 ⇒ kind 必须是 issue
# 为什么在 schema 层而不是靠触发器/CHECK：`INSERT OR IGNORE` 会把 RAISE(ABORT)
# 变成**静默丢数据**（Lead 点名的坑）⇒ 约束走应用层 + 守卫查询。
NOTE_KINDS = ("note", "issue")
NOTE_STATUSES = ("open", "working", "fixed", "wontfix")


class NoteCreate(BaseModel):
    content: str
    author: str = "anonymous"
    tags: list[str] = []
    # WS-T1：issue 归属与状态（普通 note 两者都可省略）
    project_id: Optional[str] = None
    kind: str = "note"
    status: Optional[str] = None
    chat_base_url: Optional[str] = None
    chat_api_key: Optional[str] = None
    chat_model: Optional[str] = None
    embed_base_url: Optional[str] = None
    embed_api_key: Optional[str] = None
    embed_model: Optional[str] = None
    auto_combo_similarity_threshold: Optional[float] = None
    auto_combo_dedup_threshold: Optional[float] = None
    auto_combo_top_k: Optional[int] = None
    auto_combo_value_threshold: Optional[float] = None
    auto_combo_max_per_note: Optional[int] = None

    # ── WS-T1：kind/status 白名单 + 两条跨字段契约 ──────────────────────
    # 三条全部是 **422 而不是静默修正**：把"给普通 note 传 status"静默丢掉，
    # 会让调用方以为状态落库了（正是本仓反复消灭的「静默退化 → 假绿」族）。
    @field_validator("kind")
    @classmethod
    def _kind_whitelist(cls, v: str) -> str:
        if v not in NOTE_KINDS:
            raise ValueError(f"kind must be one of {list(NOTE_KINDS)}")
        return v

    @field_validator("status")
    @classmethod
    def _status_whitelist(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        if v not in NOTE_STATUSES:
            raise ValueError(f"status must be one of {list(NOTE_STATUSES)}")
        return v

    @model_validator(mode="after")
    def _issue_contract(self):
        # ① status 非空 ⇒ kind 必须是 issue（普通 note 没有生命周期）
        if self.status is not None and self.kind != "issue":
            raise ValueError(
                "status 只对 kind='issue' 有意义（普通纸条没有生命周期）；"
                "要记 issue 请同时传 kind='issue'")
        # ② kind=issue ⇒ project_id 必填（否则「按项目回看累计」永远不成立）
        if self.kind == "issue" and not (self.project_id or "").strip():
            raise ValueError(
                "kind='issue' 必须带 project_id：issue 要能按项目累计回看（老板 2026-10-21 拍板）。"
                "普通纸条请用 kind='note'")
        return self


class NoteUpdate(BaseModel):
    content: Optional[str] = None
    author: Optional[str] = None
    tags: Optional[list[str]] = None
    chat_base_url: Optional[str] = None
    chat_api_key: Optional[str] = None
    chat_model: Optional[str] = None
    embed_base_url: Optional[str] = None
    embed_api_key: Optional[str] = None
    embed_model: Optional[str] = None
    auto_combo_similarity_threshold: Optional[float] = None
    auto_combo_dedup_threshold: Optional[float] = None
    auto_combo_top_k: Optional[int] = None
    auto_combo_value_threshold: Optional[float] = None
    auto_combo_max_per_note: Optional[int] = None
    # ── T-52 纸条归属（agent 在既有轮次里判断后写回）─────────────────
    project_id: Optional[str] = None
    priority: Optional[int] = None
    judge_confidence: Optional[float] = None
    judged_by: Optional[str] = None
    judged_at: Optional[datetime] = None
    # ── 2026-10-21：issue 生命周期（老板拍板「issues 归 tridea 自管」）──
    # 跨字段判据（status 只在 kind=issue 下有意义、kind=issue 必须有 project）
    # **放在端点层**做，因为要读库里既有的 kind/project_id —— schema 层看不到 DB。
    kind: Optional[str] = None
    status: Optional[str] = None
    # 仅 PATCH 用：已有归属改写需 force=true 且 judged_by=human。
    # 刻意不进 Note 模型 —— 它是请求参数，不是纸条状态。
    force: bool = False

    # ── T-52：范围/白名单校验 ───────────────────────────────────────
    # 与 judge 端点同口径：越界属「请求非法」（422），不是可跳过的数据噪音。
    @field_validator("priority")
    @classmethod
    def _priority_range(cls, v):
        if v is not None and not PRIORITY_MIN <= v <= PRIORITY_MAX:
            raise ValueError(f"priority must be between {PRIORITY_MIN} and {PRIORITY_MAX}")
        return v

    @field_validator("judge_confidence")
    @classmethod
    def _judge_confidence_range(cls, v):
        if v is not None and not 0 <= v <= 1:
            raise ValueError("judge_confidence must be between 0 and 1")
        return v

    @field_validator("judged_by")
    @classmethod
    def _judged_by_whitelist(cls, v):
        if v is not None:
            return _check_actor(v)
        return v


class NoteResponse(BaseModel):
    id: str
    content: str
    author: str
    tags: list[str]
    embedding: Optional[list[float]] = None
    embedding_status: str = "missing"
    embedding_content_hash: Optional[str] = None
    embedding_error: Optional[str] = None
    is_active: bool
    # T-44 消费闭环：消费时间与触发原因（NULL = 未消费）
    consumed_at: Optional[datetime] = None
    consumed_reason: Optional[str] = None
    # T-52 纸条归属：NULL = 未判断/未归属；priority 0=P0 最高 … 3=P3 最低
    project_id: Optional[str] = None
    priority: Optional[int] = None
    judge_confidence: Optional[float] = None
    judged_by: Optional[str] = None
    judged_at: Optional[datetime] = None
    # WS-T1：issue 身份与生命周期（普通纸条 kind='note' / status=None）
    kind: str = "note"
    status: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class NoteList(BaseModel):
    items: list[NoteResponse]
    total: int


class NoteJudgeItem(BaseModel):
    """单条归属判定：agent 在自己轮次里判断后传回，本层只负责落库。"""

    note_id: str
    project_id: Optional[str] = None
    priority: Optional[int] = None
    confidence: Optional[float] = None

    @field_validator("priority")
    @classmethod
    def _priority_range(cls, v):
        if v is not None and not PRIORITY_MIN <= v <= PRIORITY_MAX:
            raise ValueError(f"priority must be between {PRIORITY_MIN} and {PRIORITY_MAX}")
        return v

    @field_validator("confidence")
    @classmethod
    def _confidence_range(cls, v):
        if v is not None and not 0 <= v <= 1:
            raise ValueError("confidence must be between 0 and 1")
        return v


class NoteJudgeBody(BaseModel):
    """批量归属请求体。

    by：human | agent:<name>，复用 insights 的 actor 白名单判据（谁用就谁记）；
    only_unassigned：默认 True，已归属的纸条不覆盖（改写要走 PATCH + force）。
    """

    items: list[NoteJudgeItem]
    by: str
    only_unassigned: bool = True

    @field_validator("by")
    @classmethod
    def _by_whitelist(cls, v: str) -> str:
        return _check_actor(v)


class NoteJudgeSkipped(BaseModel):
    note_id: str
    reason: str


class NoteJudgeResult(BaseModel):
    updated: list[str]
    skipped: list[NoteJudgeSkipped]
    total: int
