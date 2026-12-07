"""req-ledger API 契约（卡 40175b4c / 规格 §3）。

- `extra="forbid"`：未知字段 422（E42/E45 同款防拼错键建出残缺记录）。
- `by` 必传且形态合法（复用 `app.schemas.insight._check_actor` 唯一判据）——
  缺失/空白在 pydantic 层就 422，规格 A4 的判据。
- `verbatim` 只做非空校验，**不 strip、不规整** —— 逐字铁律从入口开始。
"""

from typing import Optional

from pydantic import BaseModel, ConfigDict, field_validator

from app.constants import REQ_SOURCES, REQ_STATUSES
from app.schemas.insight import _check_actor


class RequirementCreate(BaseModel):
    """POST /api/projects/{pid}/requirements 的请求体（INSERT-only 追加）。"""

    model_config = ConfigDict(extra="forbid")

    verbatim: str
    source: str
    context: Optional[str] = None
    r_id: Optional[str] = None
    # 取代目标按 r_id 引用（CLI --supersedes 同口径）；解析不到 ⇒ 422
    supersedes_r_id: Optional[str] = None
    # 用户说话时间（ISO 原样字符串；导入期回填用，服务端不解析不规整）
    occurred_at: Optional[str] = None
    by: str

    @field_validator("verbatim")
    @classmethod
    def _verbatim_nonempty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("verbatim 不能为空（用户原话逐字必填）")
        return v

    @field_validator("source")
    @classmethod
    def _source_whitelist(cls, v: str) -> str:
        if v not in REQ_SOURCES:
            raise ValueError(f"source 必须是 {' | '.join(REQ_SOURCES)} 之一，got {v!r}")
        return v

    @field_validator("by")
    @classmethod
    def _by_valid(cls, v: str) -> str:
        return _check_actor(v)


class RequirementStatusUpdate(BaseModel):
    """PATCH /api/requirements/{id}/status 的请求体 —— 台账**唯一**可变端点。

    只允许改 status + status_note（+ 进入 superseded 时的 supersedes_id）；
    verbatim/r_id/source/project_id 连请求体里都没有 —— 想改都无从发起，
    数据库触发器再兜一层（规格 §5.1/§5.2 双闸）。

    - **status_note 语义**：未传 = 保留原值；显式传 null = 清空
      （model_fields_set 区分两者；修复轮 ② 复核缺陷：缺省盲写成 NULL 已修）。
    - **supersedes_id**：只在 status=superseded 时接受（其他 status 带 ⇒ 422）。
      语义与 POST supersedes_r_id 对齐：**取代者持有 supersedes_id → 被取代条目**，
      取代者已指向其他条目 ⇒ 422；被取代条目的变更留痕 note 带 "superseded by entry:N"。
    """

    model_config = ConfigDict(extra="forbid")

    status: str
    status_note: Optional[str] = None
    # status=superseded 时必填（取代者条目 id，指向现存条目且不能是自己）
    supersedes_id: Optional[int] = None
    by: str

    @field_validator("status")
    @classmethod
    def _status_whitelist(cls, v: str) -> str:
        if v not in REQ_STATUSES:
            raise ValueError(f"status 必须是 {' | '.join(REQ_STATUSES)} 之一，got {v!r}")
        return v

    @field_validator("by")
    @classmethod
    def _by_valid(cls, v: str) -> str:
        return _check_actor(v)
