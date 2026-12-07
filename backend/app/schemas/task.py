import re
from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel, ConfigDict, field_serializer, field_validator, model_validator

from app.constants import (
    PRIORITY_DEFAULT,
    PRIORITY_MAX,
    PRIORITY_MIN,
    RISK_LEVEL_DEFAULT,
    RISK_LEVELS,
    TASK_STATUS_DEFAULT,
    TASK_STATUS_TERMINAL,
    TASK_STATUSES,
)
from app.schemas.insight import actor_name_error

#: 建卡端点**显式拒绝**的「完成凭据」字段（P0 卡 52f87783 / F-01）。
#: 为什么拒绝而不是落库：这三个字段的语义**依附于一次完成事件**（谁完成、何时、凭什么备注）。
#: 旧实现里 `TaskCreate` 收了它们、schema 也校验了，但 `Task(...)` 构造**没传** ⇒
#: 校验过的值被静默丢弃（实测：带 `completed_note` 建卡 = 201 且库里是空串）。
#: 「完成」的唯一入口是 `POST /api/tasks/{id}/done`（写备注 + 归因 + 复核凭据 + 谱系节点）；
#: 让建卡也能塞这些字段 = 把那三件套绕过。故此处**显式 422**（不是静默丢、也不是落库半套）。
TASK_CREATE_REJECTED_FIELDS = ("completed_note", "done_by", "completed_at")

# ── issue 台账的 source 前缀形态（M1，候选 G 修订项）──────────────────────
# 建 issue 跟踪卡时 `source` 写成 `issue:<ISS-id>`；`EVIDENCE_PREFIXES` 已含 `issue`
# （三端单一真源），但**前缀表的成员资格不等于 source 值的合法性** —— 修前
# `issue:<任意垃圾字符串>` 也能建卡（source 校验器只查 `agent:` 一种形态），
# 于是"issue 身份"这个全链最关键的键落在零校验的纯字符串上。
# 这也让 `GET /api/tasks?source_prefix=issue:` 的读面（M2）有可信的键可枚举：
# 键不可信，前缀读面只是把垃圾扫得更快。
#
# 合法形态：`issue:ISS-YYYYMMDD-slug`
#   · ISS- 前缀 + 8 位日期 + 至少一段 slug（小写字母/数字/连字符，可多段）
#   · 合法：`issue:ISS-20261020-qoder-global-eof` / `issue:ISS-20261020-foo`
#   · 拒绝：`issue:garbage`（非 ISS 形态）/ `issue:`（空 id）/ `issue:ISS-2026102-foo`（日期非 8 位）
# 故意**不校验日期是否真实存在**：那是运行时事实，schema 层只判形态。
ISSUE_SOURCE_PREFIX = "issue"

#: MAW task-1（ready 消费面）：waiting_on 值域。NULL = 无等待（建卡不传 / PATCH 传 null）；
#: human = 等人拍板、condition = 等外部条件。ready 视图只收 waiting_on IS NULL 的卡。
WAITING_ON_VALUES = ("human", "condition")


def _waiting_on_domain(v):
    """waiting_on 值域校验（TaskCreate / TaskUpdate 共用同一份实现，防双源漂移）。

    ⚠️ 空串/纯空白**显式拒绝**而不是当作 None：「空白=无等待」是歧义通道 ——
    清空请传 null（CLI 用 --wait none）。合法值两侧空白按 strip 归一（与 title 同风格）。
    """
    if v is None:
        return None
    v = v.strip()
    if not v:
        raise ValueError(
            "waiting_on 不接受空串/纯空白（清空请传 null；CLI 用 --wait none）"
        )
    if v not in WAITING_ON_VALUES:
        raise ValueError(
            f"waiting_on must be one of {WAITING_ON_VALUES} (或 null = 无等待)"
        )
    return v

#: `ISS-YYYYMMDD-slug[-slug...]`：日期段 8 位数字；slug 段小写字母数字连字符、至少一段。
_ISSUE_ID_RE = re.compile(r"ISS-\d{8}(?:-[a-z0-9][a-z0-9-]*)+")


def _issue_source_form(v: str) -> str:
    """`source=issue:<id>` 的形态校验（fail-loud：不合法 ⇒ 422 并给出合法样例）。

    只判**形态**不判真伪 —— `ISS-…` 是否真对应一条已记录的 issue，只有 issue 账本能判；
    schema 层若去查账就又造了一个跨模块依赖（schemas 不许 import services/api）。
    """
    body = v[len(ISSUE_SOURCE_PREFIX) + 1:]
    if not _ISSUE_ID_RE.fullmatch(body):
        raise ValueError(
            f"source 的 issue:<id> 不合规：{body!r}；"
            "合法形态 issue:ISS-YYYYMMDD-slug（如 issue:ISS-20261020-qoder-global-eof；"
            "日期 8 位数字，slug 段小写字母/数字/连字符、至少一段）"
        )
    return v


class TaskCreate(BaseModel):
    # E42/task-82：禁未知字段（与 task-76 的 3 个 step body 同口径）。
    # 为什么：裸 HTTP 往建卡 body 塞 `by` 以前会被**静默丢弃**（201 + human）—— 丢弃是隐形的，
    # 调用方会以为自己设置了身份。禁掉之后是**显式 422**；建卡的身份通道是 `source`。
    model_config = {"extra": "forbid"}

    title: str
    detail: str = ""
    project_id: Optional[str] = None
    status: str = TASK_STATUS_DEFAULT
    priority: int = PRIORITY_DEFAULT
    estimate_hours: Optional[float] = None
    due_at: Optional[datetime] = None
    planned_at: Optional[datetime] = None
    depends_on: list = []
    source: str = "manual"
    evidence: list = []
    risk: str = ""
    risk_level: str = RISK_LEVEL_DEFAULT
    completed_at: Optional[datetime] = None
    completed_note: str = ""
    done_by: Optional[str] = None
    # 3090cc04：卡级归属（可空）+ 写作用域（advisory 列表）
    owner_hint: Optional[str] = None
    write_scopes: Optional[list] = None
    # MAW task-1：本卡当前被什么挡住（human|condition|null = 无等待）
    waiting_on: Optional[str] = None

    @field_validator("waiting_on")
    @classmethod
    def _waiting_on_domain_create(cls, v):
        return _waiting_on_domain(v)

    @field_validator("source")
    @classmethod
    def _source_actor_charset(cls, v: str) -> str:
        """`source` 是**建卡端点的身份通道**，所以它必须过与 `by` 同一套字符集判据。

        E86 实测（`agent:x';DROP--` 被接受并**原样落进 `source` 与 `activity.actor`**）暴露了这个洞：
        卡 9663d508 收紧的是 `by` / `checked_by` / 领取者，而建卡走的是 `source` ——
        收紧一处而漏掉"同一概念的另一个入口"，正是本仓反复消灭的形态。

        ⚠️ `agent:` 之外的来源标记（`manual` / `note:<id>` / `issue:<id>` 等）原样放行 ——
        它们是"来源类型"不是 actor，字符集判据不适用。
        但 `issue:<id>` 有自己的形态契约（见模块顶部 `_issue_source_form`）：
        前缀入 `EVIDENCE_PREFIXES` ≠ source 值合法。
        """
        v = (v or "").strip()
        if v.startswith("agent:"):
            err = actor_name_error(v)
            if err:
                raise ValueError(f"source 的 agent:<name> 不合规：{err}")
        elif v.startswith(f"{ISSUE_SOURCE_PREFIX}:"):
            _issue_source_form(v)
        return v

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("task title must not be blank")
        return v

    @field_validator("status")
    @classmethod
    def _status_whitelist(cls, v: str) -> str:
        if v not in TASK_STATUSES:
            raise ValueError(f"status must be one of {TASK_STATUSES}")
        return v

    @field_validator("priority")
    @classmethod
    def _priority_range(cls, v: int) -> int:
        if v < PRIORITY_MIN or v > PRIORITY_MAX:
            raise ValueError(f"priority must be an int {PRIORITY_MIN}-{PRIORITY_MAX} (P0-P3)")
        return v

    @field_validator("risk_level")
    @classmethod
    def _risk_level_whitelist(cls, v: str) -> str:
        if v not in RISK_LEVELS:
            raise ValueError(f"risk_level must be one of {RISK_LEVELS}")
        return v

    # ── 建卡只允许**入口态**；完成凭据字段一律拒绝（P0 卡 52f87783 / F-01）────────────
    # 旧行为（实测）：`POST /api/tasks {"status":"done","completed_note":"x"}` ⇒ **201**，
    # 而 card 的 completed_note 是空串、done_by=null、checked_by=null、**谱系节点 0** ——
    # 「done 唯一入口」的三件套（完成备注 / 完成者归因 / 复核凭据 / 谱系节点）**全被绕过**，
    # 且 task_stats 只会把它算成「未复核」，看不出「它是绕过来的」。
    #
    # 判据（与 PATCH 侧的 `_done_via_dedicated_endpoint` 同口径，堵住最后一个入口）：
    #   ① status ∈ 终态（done/dropped）⇒ 422，并写明「完成只能走 POST /tasks/{id}/done」；
    #   ② 传了完成凭据字段（completed_note / done_by / completed_at）⇒ 422
    #      —— 「要么落库、要么显式 422」，绝不静默丢（旧实现正是静默丢）。
    # 校验放在 schema 层：CLI / 前端 / 未来任何调用方同规则，不是 UI 层软约束。
    @model_validator(mode="after")
    def _entry_state_only(self):
        if self.status in TASK_STATUS_TERMINAL:
            raise ValueError(
                "建卡只能是入口态（inbox/planned/doing），不能直落终态 "
                + repr(self.status)
                + "：完成必须走 POST /api/tasks/{id}/done（note 必填 + 写归因 + 写谱系节点）；"
                "废弃请在建卡后走 PATCH status=dropped（或 CLI task drop）"
            )
        sent = [f for f in TASK_CREATE_REJECTED_FIELDS if f in self.model_fields_set]
        if sent:
            raise ValueError(
                "建卡不接受完成凭据字段 "
                + repr(sent)
                + "（completed_note / done_by / completed_at 只属于完成路径，"
                "唯一入口是 POST /api/tasks/{id}/done）—— 旧实现会**静默丢弃**这些值"
            )
        return self


class TaskUpdate(BaseModel):
    title: Optional[str] = None
    detail: Optional[str] = None
    project_id: Optional[str] = None
    status: Optional[str] = None
    priority: Optional[int] = None
    estimate_hours: Optional[float] = None
    due_at: Optional[datetime] = None
    planned_at: Optional[datetime] = None
    depends_on: Optional[list] = None
    source: Optional[str] = None
    evidence: Optional[list] = None
    risk: Optional[str] = None
    risk_level: Optional[str] = None
    completed_at: Optional[datetime] = None
    completed_note: Optional[str] = None
    done_by: Optional[str] = None
    # 3090cc04：归属/写作用域可显式置空；by=操作者身份（agent 领取通道）；override_reason=越权理由
    owner_hint: Optional[str] = None
    write_scopes: Optional[list] = None
    # MAW task-1：等待标记（human|condition|null = 清空）；值域与空串歧义同 TaskCreate 口径
    waiting_on: Optional[str] = None
    by: Optional[str] = None
    override_reason: Optional[str] = None
    # P0 卡 4eed2265 / F-02：**离开终态（重开）必须带理由** —— 本字段是首选通道。
    # 判据在端点层（api/tasks.py::_enforce_transition），理由落 activity detail。
    # 兼容：既有的 override_reason 也算（CLI 今天就能用 `--override-reason` 重开，不必改 CLI）。
    reopen_reason: Optional[str] = None

    # ⚠️ `by` 的校验**刻意不放在这里**（E86 修正4-补 的实测教训）：
    # 放到 schema 层会把错误从 `detail: str` 变成 `detail: [ {...} ]`（pydantic 形态），
    # 而既有调用方（与既有用例）是按**字符串** detail 断言的 —— 那属于**对外错误形态的破坏性变更**，
    # 不是本卡要的东西。故判据落在端点层（`api/tasks.py` 的 `_validate_patch_by`），
    # 保持 "422 + detail 是字符串" 的既有形状，同时把唯一漏掉的入口补上。

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("task title must not be blank")
        return v

    @field_validator("status")
    @classmethod
    def _status_whitelist(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in TASK_STATUSES:
            raise ValueError(f"status must be one of {TASK_STATUSES}")
        return v

    @field_validator("waiting_on")
    @classmethod
    def _waiting_on_domain_update(cls, v):
        return _waiting_on_domain(v)

    # T-35：完成语义只能走 POST /api/tasks/{id}/done（note 必填 + 写 activity + 写谱系节点）。
    # PATCH 直改 status=done 会绕过备注与谱系写入 —— 从 schema 层堵死，保证单一入口。
    @model_validator(mode="after")
    def _done_via_dedicated_endpoint(self):
        if self.status == "done":
            raise ValueError(
                "完成任务请走 POST /api/tasks/{id}/done（完成必须带 note，并写入谱系节点）"
            )
        return self

    @field_validator("priority")
    @classmethod
    def _priority_range(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and (v < PRIORITY_MIN or v > PRIORITY_MAX):
            raise ValueError(f"priority must be an int {PRIORITY_MIN}-{PRIORITY_MAX} (P0-P3)")
        return v

    @field_validator("risk_level")
    @classmethod
    def _risk_level_whitelist(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in RISK_LEVELS:
            raise ValueError(f"risk_level must be one of {RISK_LEVELS}")
        return v

    # T-54：完成凭据三键只能经 POST /api/tasks/{id}/done 落库。
    # 本模型对未知字段是 ignore（既有行为不动，completed_note/done_by 继续放行），
    # 所以新三键**必须显式拒绝** —— 否则 PATCH checked_by 会被静默丢弃/直写，
    # 「谁复核过」就能绕过 done 闸门与软规则留痕。mode="before" 才看得到原始 body。
    @model_validator(mode="before")
    @classmethod
    def _reject_completion_check_fields(cls, data):
        if isinstance(data, dict):
            forbidden = [k for k in ("checked_by", "check_method", "checked_at") if k in data]
            if forbidden:
                raise ValueError(
                    f"{forbidden} 只能经 POST /api/tasks/{{id}}/done 落库"
                    "（复核凭据不接受 PATCH —— 防绕过 done 闸门）"
                )
        return data


# ---------------------------------------------------------------------------
# T-51：task_steps 结构化进度
# ---------------------------------------------------------------------------

class StepSummary(BaseModel):
    """任务步骤摘要 —— 按 status 分组计数。"""
    done: int = 0
    in_progress: int = 0
    pending: int = 0
    failed: int = 0
    total: int = 0


class StepResponse(BaseModel):
    id: str
    task_id: str
    seq: int
    title: str
    status: str
    assignee: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class StepCreateItem(BaseModel):
    title: str

    # E76/task-76：与 done/note body 同口径 —— 未知字段**响亮 422**，不静默丢弃。
    # 实测过：`{"steps":[{"title":"s2","by":"agent:x"}]}` 过去 200 且 assignee 落 `human`
    # （逐条 by 被静默吞掉）；拼错键（`ttile`）同样静默忽略 ⇒ 属"我传了却没生效"那一族。
    model_config = ConfigDict(extra="forbid")

    @field_validator("title")
    @classmethod
    def _title_valid(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("title must not be blank")
        if len(v) > 200:
            raise ValueError("title must not exceed 200 characters")
        return v


class StepCreateBody(BaseModel):
    """批量创建步骤 —— 接受 {steps} 或 {title} 两种形式。"""
    steps: list[StepCreateItem] | None = None
    title: str | None = None
    # T-51 复核 R3④：创建时的操作者 → 落 assignee（谁拆步谁署名）
    by: str = "human"

    # E76/task-76：同上（未知字段 422）；`by` 是**整批**的身份，逐条 `by` 不再被接受（会 422）
    model_config = ConfigDict(extra="forbid")

    @field_validator("title")
    @classmethod
    def _title_valid(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("title must not be blank")
        if len(v) > 200:
            raise ValueError("title must not exceed 200 characters")
        return v

    @model_validator(mode="after")
    def _at_least_one(self):
        if not self.steps and not self.title:
            raise ValueError("provide either 'steps' (array) or 'title' (single step)")
        return self


class StepCreateResponse(BaseModel):
    items: list[StepResponse]
    total: int
    created: int
    reused: int


class StepStatusUpdate(BaseModel):
    """状态更新 body。"""
    status: str
    by: str = "human"

    # E76/task-76：与 done/note body 同口径（未知字段 422，不静默忽略）
    model_config = ConfigDict(extra="forbid")


STEP_VALID_STATUSES = {"pending", "in_progress", "done", "failed"}

# 状态机白名单 (from_status → set(to_status))
STEP_STATE_MACHINE: dict[str, set[str]] = {
    "pending": {"in_progress", "done", "failed"},
    "in_progress": {"done", "failed"},
    "failed": {"pending"},
    # done → 任何：禁止（终态）
}
STEP_FINAL_STATUSES = {"done"}


class TaskResponse(BaseModel):
    id: str
    title: str
    detail: str
    project_id: Optional[str] = None
    status: str
    priority: int
    estimate_hours: Optional[float] = None
    due_at: Optional[datetime] = None
    planned_at: Optional[datetime] = None
    depends_on: list = []
    source: str
    evidence: list = []
    risk: str
    risk_level: str
    completed_at: Optional[datetime] = None
    completed_note: str = ""
    done_by: Optional[str] = None
    # T-54：完成凭据（复核者/方法/时间）—— 只经 done 落库，读取层原样回显
    checked_by: Optional[str] = None
    check_method: Optional[str] = None
    checked_at: Optional[datetime] = None
    # 3090cc04：归属 + 写作用域（响应回显；scope_conflicts 为注入派生，见 _attach_scope_conflicts）
    owner_hint: Optional[str] = None
    write_scopes: list = []
    scope_conflicts: list = []
    # MAW task-1：等待标记回显（human|condition|null = 无等待）；迁移 343 / models.Task.waiting_on
    waiting_on: Optional[str] = None
    #: MAW task-1：建卡响应的同源提示（同项目 open 卡标题相似 top3，元素 {id,title,ratio}）。
    #: **只在 create 响应里填充**（_similar_open_cards 注入），其余端点恒 []——
    #: 提示不拦截：带它仍 201。放在 TaskResponse 上（而非单独模型）是刻意的：
    #: add --json 键集与 task show 全等的机械断言（tests/test_cli_json_output.py）靠
    #: 「所有端点同走 TaskResponse」保持 parity，字段级特例会破坏那一族断言。
    similar_open: list = []
    #: MAW task-8（卡 7522796d）：建卡响应的挂账清单并入提示 —— 同项目（含未归类 NULL 组）
    #: open 卡（inbox/planned）里 title 以「挂账清单：」开头的 ≤3 张（元素 {id,title}，
    #: created_at 老在前）。与 similar_open 同款契约：**只在 create 响应里填充**
    #: （_ledger_hints_cards 注入），其余端点恒 []；提示不拦截：带它仍 201。
    #: 放在 TaskResponse 上是刻意的：add --json 键集与 task show 全等的机械断言
    #: （tests/test_cli_json_output.py）靠「所有端点同走 TaskResponse」保持 parity，
    #: 字段级特例会破坏那一族断言。
    ledger_hints: list = []
    #: 卡 e0753745 / R-20261001-14 ②：**完成态复核的三态**（`checked` / `partial` / `same_source` /
    #: `unchecked` / `none`）—— 由 `_attach_review_state` 注入，**不是库里的列**。
    #:
    #: 为什么必须放到卡面上（老板裁决：先把「同源」标记做到卡面可见，再谈开闸）：
    #:   修前 `same_source_check` 只存在于 `activity.detail`，而卡面徽标只看
    #:   `checked_by`+`check_method` 是否齐 ⇒ **自己给自己复核的卡，卡面照样显示"已复核"**，
    #:   与真·独立复核**长得一模一样**。这条把"同源"变成卡面可见的事实。
    review_state: str = "none"
    review_state_label: str = ""
    # P-02 第 3 轮复核 D-4：账本锚点查不到时置 True ⇒ 「判不了」在卡面可见（不是静默按旧口径）。
    partial_evidence: bool = False
    #: 卡 00993176 / M2：该卡是否**从未经过 doing**（结算时后端算好回显，判据见 tasks_ext 同名函数）。
    #: **软提示**：不阻断结算、不改状态；CLI/前端据此显示醒目警告。
    never_doing: bool = False
    created_at: datetime
    updated_at: datetime
    # T-51：步骤摘要（默认全 0，create/done/note/update 各端点安全）
    step_summary: StepSummary = StepSummary()

    model_config = ConfigDict(from_attributes=True)

    # 3090cc04：write_scopes 存量行可能为 NULL（可空列）—— 读取层兜底为 []，
    # 响应契约恒为 list，调用方不需要判 None（SQLite NULL 一类缺陷整类兜）。
    @field_validator("write_scopes", mode="before")
    @classmethod
    def _scopes_null_to_empty(cls, v):
        return [] if v is None else v

    @field_serializer("completed_at", "created_at", "updated_at", "due_at", "planned_at", "checked_at")
    def _annotate_utc(self, v: datetime | None) -> datetime | None:
        # 遗留 #1 时区修复：DB 存 naive UTC，输出层补 tzinfo=UTC，便于前端按本地时区解析
        if v is not None and v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        return v


class TaskList(BaseModel):
    items: list[TaskResponse]
    total: int


class UncheckedDoneStats(BaseModel):
    """E78/task-78：未复核完成卡的**全库**计数（不受 `PAGE_SIZE_MAX` 截断、不是本页行数）。

    fb429386：再按**政策分界**拆两桶 —— 完成凭据三列由 T-54 迁移 **338** 引入
    （`policy_since` = 该迁移的 `applied_at`，数据驱动、不写死日期）。
    `pre_policy` 是政策上线前的历史完成卡（没有凭据是**必然**，不是有人漏了复核）；
    **`post_policy` 才是真缺口** —— 界面要盯的是它，不是那个永远清不掉的 total。
    """
    total: int
    recent: int
    old: int
    recent_days: int
    # fb429386：政策分界两桶（pre + post == total）
    pre_policy: int = 0
    post_policy: int = 0
    # 分界时刻（ISO naive，来自 schema_migrations 里 338 的 applied_at）；取不到 = None ⇒ 全计入 post_policy
    policy_since: str | None = None


class NeverDoingStats(BaseModel):
    """卡 00993176 / M3：**从未经过 doing** 的完成卡计数（老板 2026-10-01 指出「怎么都没有挂进行中」）。

    计数口径（与 done 端点的 `never_doing` 警告**同一判据**，只有一份实现）：
    卡 `status='done'` 且 `activity_log` 里**没有**该卡 `to_status='doing'` 的行。
    **只读、只度量** —— 历史不回填（倒填 doing 行 = 编造审计，明令禁止）。
    """

    done_total: int
    never_doing: int
    #: 0-100 的整数百分比；`None` = 分母为 0（**不拿 0/0 造一个假 0**）。
    pct: Optional[int] = None
    criterion: str


class StaleOpenStats(BaseModel):
    """卡 ca1e750a 后的 P1f 落地：**旧未结卡**计数（老板 2026-10-05 指令）。

    ## 为什么它是一个"软件能力"而不是"会长每次手动扫"

    `docs/agent/MANAGEMENT.md` 的架构规则逐字写着：
    「**任何「AI 每周/每轮都要重复做同一件机械事」的现象，都是软件该长出来的能力**」。
    老板 2026-10-05 实测：29 张未结卡里 **7 张**描述的问题**当前代码已解决**（卡是几天前挂的，
    之后的工作修好了但没人回来关）⇒ 这是**机械可算**的，应当由软件持续度量，不是靠会长记得。

    ## 本计数量化的是什么

    未结卡（`status ∈ inbox/planned/doing`）里，**创建已超过 `stale_days` 天**的张数。
    它**不判断**"这张卡该不该关"（那是人的判断，见 P1f）—— 它只把"**该有人看一眼了**"这件事
    变成一个**长期可见的数字**，而不是等下一次人工整理才发现。

    ⚠️ **刻意不做的事**：不自动关卡、不改状态。关卡的判据是"对当前代码机械核对"，
    需要人（或会长）做，且必须附证据（P1f 第 2 条）。软件只负责**提醒**。
    """

    stale_days: int
    total: int
    #: 0-100 的整数百分比（占全部未结卡）；`None` = 分母为 0（**不拿 0/0 造一个假 0**）。
    pct: Optional[int] = None
    #: 最老的 N 张（`id` 前缀 8 位 + 标题 + 年龄天数），按年龄降序 —— 让"该看哪张"直接可见。
    oldest: list[dict] = []
    criterion: str


class BaselineStaleStats(BaseModel):
    """Count projects whose human-selected upstream baseline differs from the current local tag. This is a measurement and never changes the baseline automatically."""

    total: int
    #: 不一致的项目（slug + 两个值），让人一眼看到「哪个该复核」。
    items: list[dict] = []
    criterion: str


class TaskStatsResponse(BaseModel):
    """E78/task-78：聚合计数。

    - `by_status`：按状态分组计数（**全库**；每个登记状态都有键，缺的补 0，未知状态也如实带出）
    - `open_total`：`TASK_STATUSES − TASK_STATUS_TERMINAL` 的合计（今天 = inbox+planned+doing）
    - `unchecked_done`：`status='done'` 且 `checked_by`/`check_method` 未齐（与前端 `isUncheckedDone` 同一判据）
    - `criterion`：本端点的**机读口径自述**（数字是什么、从哪来、哪个时间字段）
    """
    by_status: dict[str, int]
    open_total: int
    unchecked_done: UncheckedDoneStats
    #: Completed tasks without a doing transition; report the measured proportion.
    never_doing_done: Optional[NeverDoingStats] = None
    #: P1f（老板 2026-10-05）：**旧未结卡** —— 让「该有人看一眼了」长期可见（软件能力，不是会长手动扫）。
    stale_open: Optional[StaleOpenStats] = None
    #: 卡 138a2dd7 批 3：**基线过期**（人工基线 ≠ 本机 tag）—— 让「该复核基线了」长期可见。
    baseline_stale: Optional[BaselineStaleStats] = None
    criterion: dict[str, str]
