from datetime import datetime
from typing import Optional

from pydantic import BaseModel, field_validator

from app.constants import WORK_STATUSES, WORK_STATUS_DEFAULT
from app.schemas.insight import _check_actor

# ---------------------------------------------------------------------------
# work queue
# ---------------------------------------------------------------------------


class WorkEnqueueBody(BaseModel):
    target_type: str
    target_id: str
    work_type: str
    payload: dict = {}

    @field_validator("target_type", "target_id", "work_type")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("target_type / target_id / work_type must not be blank")
        return v

    @field_validator("payload")
    @classmethod
    def _payload_default(cls, v):
        return v or {}


# ── E86 第三轮复核发现（同族第四个漏口）：`by` 是**身份通道**，必须过同一套判据 ──────
#
# 复核实测（隔离实例）：这两个体的 `by` 完全没有校验器 ⇒ 裸名 `hermes`、`agent:x;DROP--`、
# `agent:o'brien` 全部 **200 并原样落进 `work_items.lease_by`**。
# 形态与 `InsightCreate.writer` **完全同形**：同一文件里 `WorkEnqueueBody` 挂了校验器、
# 这两个身份体没挂（"同概念少挂一处"）。
# `by` 在这里不只是标记：`claim` 把它写进 `lease_by`，`complete` 用它与 `lease_by` **做 CAS 匹配**
# —— 脏值会让"谁领的"这条审计线索从此不可信。
# 生产影响（复核者查过，不夸大）：`work_items` 只有 2 行、都 `done`、`lease_by` 全合规 ⇒
# 目前无脏数据，但口子是开的。
class WorkClaimBody(BaseModel):
    by: str  # agent:<name> | human
    work_type: Optional[str] = None

    @field_validator("by")
    @classmethod
    def _by_is_actor(cls, v: str) -> str:
        return _check_actor(v, field="by")


class WorkCompleteBody(BaseModel):
    by: str  # 须与 claim 时的 lease_by 匹配（CAS，§5.3.6③）
    result: str = ""
    tokens_used: Optional[int] = None

    @field_validator("by")
    @classmethod
    def _by_is_actor(cls, v: str) -> str:
        return _check_actor(v, field="by")


class WorkFailBody(BaseModel):
    error: str = ""


class WorkResponse(BaseModel):
    id: str
    work_type: str
    target_type: str
    target_id: str
    status: str
    attempts: int
    result: str
    tokens_used: Optional[int] = None
    payload: dict = {}
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class WorkStats(BaseModel):
    """全库按状态聚合，包含合法状态的零值；与 WorkList 的有界 total 分开。"""

    by_status: dict[str, int]
    total: int


class WorkList(BaseModel):
    items: list[WorkResponse]
    total: int


# ---------------------------------------------------------------------------
# writer lease
# ---------------------------------------------------------------------------


class AgentAcquireBody(BaseModel):
    # E86 第三轮复核：`name` 的注释本来就写的是 "agent:<name> | human" ⇒ 它是**身份**不是自由标识
    # （复核者特意说"若本意是自由标识请明示" —— 这里按注释与实际用法定性为身份通道）。
    # `writer_lease.acquire` 会把它存成 `holder`，并在 epoch 里回读，故同样要过判据。
    name: str  # agent:<name> | human
    ttl: int = 300
    # 卡 9e5905e5 / F-L2：**接管**未过期租约必须给理由（否则 acquired=False 退避）。
    # 有了它，「当值者崩溃且 TTL 未到」从**全员停摆**变成「可接管且可审计」（理由落 activity）。
    takeover_reason: Optional[str] = None
    # F-L8：续租时带上当前 epoch ⇒ 校验「你还是那个持有者」（防僵尸写入）。
    epoch: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _name_is_actor(cls, v: str) -> str:
        return _check_actor(v, field="name")


class AgentReleaseBody(BaseModel):
    # 卡 9e5905e5 / F-L7：release 的 name 此前**没有判据**（acquire 有 _check_actor，release 没有）
    # ⇒ 脏/空 name 都 200 false。现在两条路径同一判据。
    name: str

    @field_validator("name")
    @classmethod
    def _name_is_actor(cls, v: str) -> str:
        return _check_actor(v, field="name")


class AgentStatusResponse(BaseModel):
    holder: Optional[str] = None
    # ★ **方案 B' 第 2 件（卡 d0a2513d）：`epoch` 字段已移除**。
    #    它曾是响应契约的一部分且**无凭据可读**（本端点整组无鉴权）=> 等于公开内部凭据。
    #    epoch 的合法交付点是 **`POST /api/agent/acquire` 的成功响应**（调用方自己拿）。
    #    ⚠️ 若要恢复，**必须同时**给本端点加鉴权 —— 否则是把凭据重新贴回墙上。    acquired_at: Optional[str] = None
    expires_at: Optional[str] = None
    remaining_seconds: int = 0
    # 卡 9e5905e5 / F-L5：只有 `?raw=true` 时才填 —— 让巡检/看板能区分
    # 「无租约 / 正常持有 / **僵死持有**」三态（默认视图已把过期过滤掉）。
    is_expired: Optional[bool] = None
    stale_seconds: Optional[int] = None
