from datetime import datetime
from typing import Optional
import re

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from app.constants import (
    INSIGHT_KINDS,
    INSIGHT_STATE_DEFAULT,
    INSIGHT_STATES,
    RISK_LEVEL_DEFAULT,
    RISK_LEVELS,
)

# T-49 §0.3（老板拍板）：actor「谁用就谁记」——由调用方传入，后端不硬编码。
# 白名单 human | agent:<name>；HTTP 入口 → 422，CLI 本地校验 → 退出码 2，共用同一判据。
#
# Actor names use [A-Za-z0-9._:-], length 1–64; quotes, spaces and control characters are rejected.
# The name length differs from the total by-field length; callers share the same validator.
_ACTOR_NAME_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
# `_ACTOR_OR_ENV_RE` 见下方 actor_or_env_name_error（领取通道的宽值域）
_ACTOR_RE = re.compile(r"^(human|agent:.+)$")


def actor_name_error(value: str | None) -> str | None:
    """Return the shared actor validation error, or None. Valid forms are human and agent:<name>; the name must use the documented character set and length."""
    v = (value or "").strip()
    if not v:
        return "不能为空"
    if v == "human":
        return None
    if not v.startswith("agent:"):
        return "必须是 'human' 或 'agent:<name>'"
    name = v[len("agent:"):]
    if not name:
        return "agent: 后必须有 <name>"
    if not _ACTOR_NAME_RE.match(name):
        return (
            "agent: 后的 <name> 只允许 [A-Za-z0-9._:-] 且长度 1~64，"
            f"got {name!r}（例：agent:demo-owner / agent:demo-reviewer）"
        )
    return None


# ── 领取通道的**更宽**值域：human | agent:<name> | env:<machine> ──────────────
#
# 为什么单列一条：`owner_hint` 的值空间登记了 `env:<machine>`（机器/环境型响应方，
# 见 constants 的 owner_hint 注释与 CLI `--owner` 帮助），而**领取动作**既写 `owner_hint`
# 也写 `by`（同源）⇒ `by` 在**领取路径**上必须接受 `env:`。
#
# E86 第四轮复核后我把字符集校验加到 `TaskUpdate.by` 时**踩到了这个差异**：
# 初版直接用 `_check_actor`（只认 human/agent:）⇒ 既有的 `by=env:vm2` 领取用例立刻判红
# （`test_owner_hint_on_claim.py` 两条）。这不是"用例过时"，是**我把两个值域混成了一个**。
# ⇒ 判据本体留在这里（**单一来源**），`api/tasks.py` 的 `_validate_claim_actor` 引用同一份正则。
_ACTOR_OR_ENV_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


def actor_or_env_name_error(value: str | None) -> str | None:
    """`human | agent:<name> | env:<machine>` 形态判据（**领取通道专用**，比 is_valid_actor 宽）。

    与 `actor_name_error` 共用同一套字符集（`[A-Za-z0-9._:-]{1,64}`），只是多放行一个前缀。
    """
    v = (value or "").strip()
    if not v:
        return "不能为空"
    if v == "human":
        return None
    for prefix in ("agent:", "env:"):
        if v.startswith(prefix):
            name = v[len(prefix):]
            if not name:
                return f"{prefix} 后必须有名称"
            if not _ACTOR_OR_ENV_RE.match(name):
                return (
                    f"{prefix} 后的名称只允许 [A-Za-z0-9._:-] 且长度 1~64，got {name!r}"
                )
            return None
    return f"必须是 'human' / 'agent:<name>' / 'env:<machine>'，got {v!r}"


def is_valid_actor(value: str | None) -> bool:
    """actor 白名单校验（schemas / CLI / 各写端点共用同一判据）。"""
    return actor_name_error(value) is None


def _check_actor(value: str, *, field: str = "by") -> str:
    """actor 形态校验（**唯一实现**，各写入体共用）。

    E86 第三轮复核提的小瑕疵：`InsightCreate.writer` 复用它时报错文案写的是
    "by must be ..."，而那个端点的字段叫 `writer`（`loc` 是对的，人读文案误导）。
    故加 `field` 形参，让**每个通道报自己的字段名**；默认值保证既有调用点逐字不变。
    """
    v = (value or "").strip()
    err = actor_name_error(v)
    if err:
        raise ValueError(f"{field} 不合规：{err}")
    return v


class InsightCreate(BaseModel):
    """外部 agent 写入建议卡（§5.3.9 约束 5：writer+evidence+confidence+model 四缺一拒绝）。"""

    # 强制四件套（§5.3.9 约束 5）：writer + evidence + confidence + model 缺一不可 → 422
    kind: str = "optimize"
    target_project_id: Optional[str] = None
    related_project_ids: list = []
    title: str
    rationale: str = ""
    evidence: list  # 强制：引用 note/combo/spec/task id，不可无依据生成
    risk: str = ""
    risk_level: str = RISK_LEVEL_DEFAULT
    effort: str = ""
    state: str = INSIGHT_STATE_DEFAULT

    writer: str  # human | agent:<name>
    model: str
    confidence: float

    @field_validator("writer")
    @classmethod
    def _writer_is_actor(cls, v: str) -> str:
        """The writer is an audit actor and uses the same validator as the decision bodies."""
        return _check_actor(v, field="writer")

    @field_validator("kind")
    @classmethod
    def _kind_whitelist(cls, v: str) -> str:
        if v not in INSIGHT_KINDS:
            raise ValueError(f"kind must be one of {INSIGHT_KINDS}")
        return v

    @field_validator("state")
    @classmethod
    def _state_whitelist(cls, v: str) -> str:
        if v not in INSIGHT_STATES:
            raise ValueError(f"state must be one of {INSIGHT_STATES}")
        return v

    @field_validator("risk_level")
    @classmethod
    def _risk_level_whitelist(cls, v: str) -> str:
        if v not in RISK_LEVELS:
            raise ValueError(f"risk_level must be one of {RISK_LEVELS}")
        return v

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("insight title must not be blank")
        return v

    @field_validator("confidence")
    @classmethod
    def _confidence_range(cls, v: float) -> float:
        if v < 0 or v > 1:
            raise ValueError("confidence must be between 0 and 1")
        return v

    @field_validator("evidence", "related_project_ids")
    @classmethod
    def _list_default(cls, v):
        return v or []

    @model_validator(mode="after")
    def _redirect_requires_risk(self):
        """T-48（P4-2）契约收紧：redirect（价值迁移）建议必须给出风险。

        价值迁移意味着改变现有方向，不给风险 = 无法评估代价的建议，拒绝落库。
        其余 kind 允许 risk 为空（回归不变）。
        """
        if self.kind == "redirect" and not (self.risk or "").strip():
            raise ValueError("redirect（价值迁移）建议必须给出风险（risk 不能为空）")
        return self


class InsightAdoptBody(BaseModel):
    """adopt 请求体（可选，向后兼容）。

    - note：人的采纳理由，**可空白、不做长度/分类限制**（老板 2026-09-12 拍板）；
    - by：调用方身份（human | agent:<name>），默认 human —— 「谁用就谁记」。
    """

    note: str = ""
    by: str = "human"

    @field_validator("by")
    @classmethod
    def _by_whitelist(cls, v: str) -> str:
        return _check_actor(v)


class InsightDismissBody(BaseModel):
    """dismiss 请求体：state 默认 dismissed，可指定 snoozed；note/by 同 adopt。"""

    state: str = "dismissed"
    note: str = ""
    by: str = "human"

    @field_validator("state")
    @classmethod
    def _state_whitelist(cls, v: str) -> str:
        if v not in ("snoozed", "dismissed"):
            raise ValueError("dismiss state must be one of snoozed|dismissed")
        return v

    @field_validator("by")
    @classmethod
    def _by_whitelist(cls, v: str) -> str:
        return _check_actor(v)


class InsightReviseBody(BaseModel):
    """原地迭代请求体（T-53）：改同一条建议，不新建。

    - note（修订理由）**必填**：改方向不留理由 = 决策账断链，入口 422；
    - title/rationale/risk/evidence/confidence/model 可选，**只有显式给出的**
      （非 None）才覆盖正表；evidence 给了空列表 → 422（§5.3.9：建议必须有依据）；
    - resurface=true 且 by=human 才允许 snoozed → new（误报比漏报严重）；
      agent 传 resurface → 422（不得自动复活打扰）；
    - by：调用方身份（human | agent:<name>），与纸条侧 NoteJudgeItem 同判据。
    """

    note: str
    title: Optional[str] = None
    rationale: Optional[str] = None
    risk: Optional[str] = None
    evidence: Optional[list] = None
    confidence: Optional[float] = None
    model: Optional[str] = None
    resurface: bool = False
    by: str = "human"

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("insight title must not be blank")
        return v

    @field_validator("confidence")
    @classmethod
    def _confidence_range(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and (v < 0 or v > 1):
            raise ValueError("confidence must be between 0 and 1")
        return v

    @field_validator("by")
    @classmethod
    def _by_whitelist(cls, v: str) -> str:
        return _check_actor(v)


class InsightRevisionResponse(BaseModel):
    """某一版的全文存档（含当时那一版的依据与本次修订理由）。"""

    id: str
    insight_id: str
    revision: int
    title: str
    rationale: str
    risk: str
    evidence: list = []
    confidence: Optional[float] = None
    model: str
    writer: str
    note: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class InsightRevisionList(BaseModel):
    items: list[InsightRevisionResponse]
    total: int


class InsightResponse(BaseModel):
    id: str
    kind: str
    target_project_id: Optional[str] = None
    related_project_ids: list = []
    title: str
    rationale: str
    evidence: list = []
    risk: str
    risk_level: str
    effort: str
    state: str
    writer: str
    model: str
    confidence: Optional[float] = None
    # T-49：决策理由同事务快照（谱系才是单一事实源，只读回显）
    decision_note: Optional[str] = None
    decided_by: Optional[str] = None
    decided_at: Optional[datetime] = None
    # T-53：当前版本号 + 最近修订者/时间（历史版本走 GET /{id}/revisions）
    revision: Optional[int] = None
    revised_by: Optional[str] = None
    revised_at: Optional[datetime] = None
    computed_at: Optional[datetime] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class InsightList(BaseModel):
    items: list[InsightResponse]
    total: int


class InsightReviseResult(BaseModel):
    """revise 响应：changed=False = 请求内容与当前版完全相同（未落版本、未写谱系）。"""

    changed: bool
    insight: InsightResponse
