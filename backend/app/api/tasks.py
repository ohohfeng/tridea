import difflib
import logging
import re
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, Response
from sqlalchemy import and_, exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.constants import (
    PAGE_SIZE_MAX,
    UNATTRIBUTED_ACTOR,
    PROJECT_OWNER_HINTS,
    TASK_REOPEN_REASON_FIELDS,
    TASK_STATUSES,
    TASK_STATUS_TERMINAL,
    TASK_TRANSITIONS,
)
from app.models.activity import ActivityLog
from app.models.insight import Insight
from app.models.note import Note
from app.models.project import Project
from app.models.task import Task
from app.api.query_guard import reject_unknown_query
from app.services.lease_gate import require_lease_for
from app.api.tasks_ext import _is_real_identity, _missing_actor_value
from app.schemas.insight import actor_or_env_name_error
from app.schemas.task import (
    NeverDoingStats,
    TaskCreate,
    TaskList,
    TaskResponse,
    TaskStatsResponse,
    TaskUpdate,
    UncheckedDoneStats,
    StaleOpenStats,
    BaselineStaleStats,
)
from app.services.activity import record_activity
# 敏感隔离阶段 2：只读端点按身份过滤。阶段 2 的过滤条件全部是
# 「隐藏集」形态 —— 库里没有敏感项目时恒真 ⇒ 默认部署响应逐字不变。
from app.sensitivity import (
    WRITE_FORBIDDEN_DETAIL,
    hidden_from_request,
    is_privileged_request,
    require_write_visible,
    visible_child_clause,
    visible_insight_clause,
    visible_note_ids,
    visible_projects_clause,
)
from app.services.note_lifecycle import (
    extract_note_refs,
    extract_task_note_refs,
    settle_note_consumption,
)
from app.api.tasks_ext import (
    _actor_or_fallback,
    _attach_scope_conflicts,
    _client_is_ui,
    _warn_identity_missing,
    _resolve_creation_source,
    _attach_step_summaries,
    _attach_review_state,
    register_task_extensions,
    require_write_token,
)

logger = logging.getLogger("tridea.tasks")
router = APIRouter(prefix="/api/tasks", tags=["tasks"])


# ---------------------------------------------------------------------------
# 聚合计数的**口径**（唯一权威在本文件；前端 `isUncheckedDone`
# 是同一判据的镜像，定义在 `frontend/src/services/review.ts` 的 `isUncheckedDone`
# —— `TasksPage.tsx` 只是 import 它，别去那儿找定义）
#
# 引用实现位置时使用函数或常量名，避免代码移动后行号失效。
#
#   · by_status      —— 按 tasks.status 分组计数（**全库**，不受 PAGE_SIZE_MAX 截断）
#   · open_total     —— TASK_STATUSES − TASK_STATUS_TERMINAL 的合计（今天 = inbox+planned+doing）
#   · unchecked_done —— status='done' 且 (checked_by 或 check_method 为空/纯空白)；
#                       recent = 完成时间（completed_at，空则回落 updated_at）在最近 recent_days 天内
#
# 计数一律走 SQL COUNT / GROUP BY（**一次查询**）：不把有分页上限的列表条数当总数，
# 也不 N+1（每个状态一次 = 3 个请求）。
# ---------------------------------------------------------------------------
_OPEN_STATUSES = tuple(s for s in TASK_STATUSES if s not in TASK_STATUS_TERMINAL)

# 计数口径的**唯一实现源**：响应 `criterion` 逐字取这里，policy 的 `counters` 只给**指针**、不重述。
#
# 聚合判据只在本表定义；policy 的 counters 提供指针。测试阻止判据正文回流 policy。
_CRITERION = {
    "by_status": "按 tasks.status 分组计数，全库（非本页、不受 size 上限截断）",
    "open_total": "TASK_STATUSES − TASK_STATUS_TERMINAL（当前 = %s）" % ",".join(_OPEN_STATUSES),
    "unchecked_done": "status='done' 且 checked_by 或 check_method 为空/纯空白（与前端 isUncheckedDone 同判据）",
    "unchecked_done_recent": "完成时间取 completed_at，为空回落 updated_at；用**滚动窗口** now − recent_days 天"
                             "（跨自然日，与本地日/当天无关）",
    "unchecked_done_policy": "完成凭据三列由 T-54 迁移 338 引入；policy_since = 该迁移的 applied_at"
                             "（读 schema_migrations，数据驱动）。完成时间 < policy_since ⇒ pre_policy"
                             "（政策前必然无凭据，不是缺口）；否则 post_policy（**真缺口**）。"
                             "pre_policy + post_policy == total；policy_since 取不到（迁移未跑）⇒ 全计入 post_policy",
}


# 完成凭据三列所在迁移的版本号（唯一权威：本文件）。
# 生效时刻读迁移表而不写死为常量，避免迁移重放或改期后分界漂移。
_COMPLETION_CHECK_MIGRATION = 338


async def _completion_check_since(db: AsyncSession):
    """完成凭据政策的生效时刻 = 迁移 `_COMPLETION_CHECK_MIGRATION` 的 `applied_at`。

    取不到（迁移未跑 / 表不存在 / applied_at 为 NULL）⇒ 返回 None，调用方把全部未复核
    计入 `post_policy`（安全侧：拿不到分界时不替用户"豁免"历史）。
    """
    try:
        row = (
            await db.execute(
                text("SELECT applied_at FROM schema_migrations WHERE version = :v"),
                {"v": _COMPLETION_CHECK_MIGRATION},
            )
        ).first()
    except Exception:
        return None  # 表不存在等：视为拿不到分界
    if not row or row[0] is None:
        return None
    raw = row[0]
    if isinstance(raw, datetime):
        return raw
    # SQLite 里 DATETIME 可能以字符串回来（无时区）⇒ 尽力解析
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(str(raw)[:19], fmt)
        except ValueError:
            continue
    return None


def _task_order_by():
    """列表排序的单一来源：created_at DESC, id DESC。

    同时间戳时用唯一 id 决定顺序，避免分页依赖数据库未承诺的取行顺序。
    """
    return (Task.created_at.desc(), Task.id.desc())


def _utcnow_naive() -> datetime:
    """返回 naive UTC，与数据库中无时区的 UTC 时间戳保持同一比较口径。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_source_prefix(raw: str) -> str:
    """`source_prefix`（前缀匹配）→ LIKE 用的**转义后**前缀串。

    为什么转义：SQL `LIKE` 的 `%` / `_` 是通配符。调用方给 `source_prefix=a%b`
    若不转义，会命中 `aXb…` 这种本来不属于该前缀的卡 —— "多返回"比"少返回"更危险
    （少返回会让人去查，多返回让人以为筛对了）。转义后它们是**字面量**。
    同时给 `escape` 参数，三个位置（实现 + 转义 + escape）必须一致，否则等于没转。
    """
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_status_in(raw: str) -> list[str]:
    """`status_in`（CSV）→ 去重后的状态列表。

    ⚠️ **入参校验，不静默忽略**：空串 / 有空项 / 未登记状态 ⇒ 422（并列出合法值）。
    去重保序（SQL IN 本就是集合语义，不算"静默丢弃信息"）。
    """
    parts = [p.strip() for p in raw.split(",")]
    if not any(parts):
        raise HTTPException(
            status_code=422,
            detail="status_in 不能为空；传逗号分隔的状态值，如 status_in=inbox,planned,doing",
        )
    if any(not p for p in parts):
        raise HTTPException(
            status_code=422,
            detail=f"status_in 含空白项（{raw!r}）；不要写多余逗号",
        )
    unknown = [p for p in parts if p not in TASK_STATUSES]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"status_in 含未知状态 {unknown}；合法值：{TASK_STATUSES}",
        )
    return list(dict.fromkeys(parts))




async def _resolve_task(db: AsyncSession, task_id: str) -> Task:
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


async def _ensure_project(db: AsyncSession, project_id: str | None, *,
                           warn_archived: bool = False, request: Request = None) -> str | None:
    """project_id 非空时必须存在对应 Project（project_id 可空 = 未归类）。

    返回：**归档警告文本**（没触发就是 None）—— 供调用方落进 activity，供响应带回。

    ## 敏感隔离阶段 3：写入归属的写闸（与读过滤**同一套**判据）

    `project_id` 指向**隐藏（sensitive=1）项目** ⇒ **403**（detail 是
    `WRITE_FORBIDDEN_DETAIL` 定值，不泄露"项目是否存在/是否敏感"）。
    本函数是任务域"归属项目"的唯一校验点：建卡与 PATCH 都走这里 ⇒ 两处不会漂移
    （建卡带隐藏 project_id、PATCH 把可见卡改绑到隐藏项目，都被同一条拦住）。
    特权身份放行；未配 `TRIDEA_SENSITIVE_TOKEN` 时 fail-closed（没人能写隐藏项目）。

    warn_archived 表示归档项目仍接受新卡，并返回警告供响应与活动记录使用。
    归档不等于冻结；既有任务仍可修改、领取和结算。警告需要可回读，不能只写日志。
    """
    if project_id is None:
        return None
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=400, detail="Project not found")
    # 敏感隔离阶段 3：归属隐藏项目 ⇒ 403（与读端点的 404 不对称是阶段 1 的既定选择）。
    if await hidden_from_request(db, project_id, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    if warn_archived and (project.status or "") == "archived":
        return (
            f"项目 {project.slug}（{project.name}）已归档，仍接受新卡（只警告不拦）"
            f"—— 若这不是有意为之，可先取消归档：PATCH /api/projects/{project.id} status=active"
        )
    return None


# ---------------------------------------------------------------------------
# 归属写入口径：领取动作写 owner_hint（「谁领谁的」）
# ---------------------------------------------------------------------------
# 合法 actor 形态（与 constants.py 的 owner_hint 语义注释、cli `--owner` 帮助一致）：
#   human | agent:<name> | env:<machine>
# 比 schemas.insight.is_valid_actor（human|agent:<name>，供 by/checked_by 用）多放行 env:<machine>：
# owner_hint 的值空间本就登记了 env:<machine>（机器/环境型响应方），领取者形态必须同集合。
# 领取判据复用共享校验实现，保留 constants.py 与 schemas.insight 的既有契约。
# `agent:` 之后那段与 `env:` 之后那段都收紧为字符集白名单 —— 原来
# `agent:.+` / `env:.+` 收任何东西（`agent:x';DROP--` 实测被接受并落进 owner_hint）。
# 与 `schemas.insight.is_valid_actor` 的 <name> 字符集**同一套**（本模块只是多放行 `env:`）。
#
# 值域判据由 `schemas/insight.py` 的 `actor_or_env_name_error` 提供（单一来源）。
# 更窄的 `_check_actor` 只认 human/agent:，会拒绝既有的 `by=env:vm2` 领取用例。
# **同一个 `by` 字段在"领取路径"与"建卡路径"上值域不同**，两处各写一份正则容易漂移。
# 两边共用同一实现，本模块只保留薄封装。
_NAME_CHARSET = r"[A-Za-z0-9._:-]{1,64}"
_CLAIM_ACTOR_RE = re.compile(rf"^(human|agent:{_NAME_CHARSET}|env:{_NAME_CHARSET})$")


def _validate_patch_by(by: str | None) -> str | None:
    """校验 `PATCH /api/tasks/{id}` 的 `by`，包括非领取路径。

    实测（隔离实例）：`by="hermes"` / `"agent:x;DROP--"` / `"agent:o'brien"` **全 200**，
    原样落进 `activity_log.actor`（action=update）；同批对照 note/done/建卡 source/steps
    **都是 422**。根因：`by` 只在"领取路径"（非 doing → doing）经 `_validate_claim_actor`，
    非领取路径直接 `by if by else …` 写进 activity。

    ⚠️ **判据刻意落在端点层**（不是 `TaskUpdate` 的 field_validator）：schema 层报错会把 detail
    从字符串变成 pydantic 的数组形态，那是**对外错误形态的破坏性变更**（既有调用方按字符串断言）。
    这里保持 "422 + detail 是字符串" 的既有形状。

    ⚠️ **值域用领取通道那一套（含 `env:<machine>`）**：本字段在领取时既写 `owner_hint` 也写 `by`，
    而 `owner_hint` 的值空间登记了 `env:<machine>`。用更窄的 `_check_actor` 会误伤
    `by=env:vm2` 这类既有领取用例。

    `None` / 空白 = 未声明身份（既有语义：回落 token actor），**放行**。
    """
    if by is None or not str(by).strip():
        return None
    v = str(by).strip()
    err = actor_or_env_name_error(v)
    if err or len(v) > 100 or any(c in v for c in "\r\n\x00"):
        # 文案里**必须带上合法形态全集**：既有调用方/用例按 "agent:<name>" 这类字样断言，
        # 只说"不合法"会让下游拿不到"该怎么改"（本仓 fail-loud 的一贯要求）。
        raise HTTPException(
            status_code=422,
            detail=(
                f"by 不合规：{err or '长度超 100 或含控制字符'}"
                "（合法形态：human | agent:<name> | env:<machine>）"
            ),
        )
    return v


def _authored_actor(actor) -> str:
    """PATCH 的 actor 解析：**缺身份 ⇒ unattributed**，不冒充 human。

    - token 侧真带身份（`agent:<name>`）⇒ 用它（将来 token 携带身份时自动跟上）；
    - 否则按 `MISSING_ACTOR_POLICY`：默认记 `unattributed`；切成 "reject" 则 422。
    """
    if _is_real_identity(actor):
        return str(actor).strip()
    return _missing_actor_value("PATCH /api/tasks/{id}")


def _enforce_transition(task, update_data: dict, reopen_reason: str | None,
                        override_reason: str | None = None) -> dict | None:
    """状态迁移**强校验** + 离开终态必须带理由。

    状态迁移必须显式校验，离开终态必须带理由并留下可回读的重开依据。

    规则（白名单单一来源 = `constants.TASK_TRANSITIONS`，policy 同源出网）：
      1. 同值自转（x→x）**放行** —— claim 已在 doing 的卡会记一条 `update doing→doing`（既有留痕行为，不动）；
      2. 不在 `TASK_TRANSITIONS[from]` 里 ⇒ **422 并列出该状态的合法去向**；
      3. **离开终态（done/dropped → 非终态）= 重开**：白名单**允许**（UI「恢复为未完成」是合法用法），
         但必须带理由（`reopen_reason` 或 `override_reason`，非空），否则 422；
         返回值即留痕 dict（from/to/reason/reason_field），由调用方并入 activity detail。

    返回 `None` = 本次不是"离开终态"（无需重开留痕）。
    """
    to_status = update_data.get("status")
    from_status = task.status
    if to_status is None or to_status == from_status:
        return None
    if from_status not in TASK_TRANSITIONS:
        raise HTTPException(
            status_code=422,
            detail=f"当前状态 {from_status!r} 不在迁移表里（TASK_STATUSES={TASK_STATUSES}）⇒ 拒绝迁移",
        )
    allowed = TASK_TRANSITIONS[from_status]
    if to_status not in allowed:
        raise HTTPException(
            status_code=422,
            detail=(
                f"非法状态迁移 {from_status} → {to_status}；{from_status} 的合法去向：{allowed}"
                "（→ done 只能走 POST /api/tasks/{id}/done）"
            ),
        )
    if from_status not in TASK_STATUS_TERMINAL:
        return None
    # 理由通道（按 TASK_REOPEN_REASON_FIELDS 的顺序）：reopen_reason 是首选，
    # override_reason 是**既有通用理由通道**（CLI 已有 --override-reason ⇒ 今天就能重开，不必改 CLI）。
    # ⚠️ 两个字段都在上面被 pop 出 update_data 了，所以必须**显式**传进来取，不能只在 dict 里找。
    provided = {"reopen_reason": reopen_reason, "override_reason": override_reason}
    reason, reason_field = "", ""
    for field in TASK_REOPEN_REASON_FIELDS:
        cand = (provided.get(field) or "").strip() or (update_data.get(field) or "").strip()
        if cand:
            reason, reason_field = cand, field
            break
    if not reason:
        raise HTTPException(
            status_code=422,
            detail=(
                f"离开终态（{from_status} → {to_status}）必须带理由：body 传 "
                + " 或 ".join(TASK_REOPEN_REASON_FIELDS)
                + "（非空）。重开会写进 activity detail，done 计数才可解释、不再凭空增减"
            ),
        )
    return {"from": from_status, "to": to_status, "reason": reason, "reason_field": reason_field}


def _validate_claim_actor(by: str | None) -> str:
    """领取者身份归一化 + 校验（fail-loud）。

    - 未传 / 纯空白 → 回落 "human"（与既有 `claimer = by or "human"` 语义一致）；
    - 形态非法（非 human / agent:<name> / env:<machine>）→ 422，**不写库、不落 activity**。
    """
    v = (by or "").strip() or "human"
    # 形态判据 = schemas.insight 的同一份实现（单一来源；本模块只是调用它）
    _env_err = actor_or_env_name_error(v)
    if len(v) > 100 or any(c in v for c in "\r\n\x00") or _env_err is not None:
        raise HTTPException(
            status_code=422,
            detail="Claim actor must be 'human' | 'agent:<name>' | 'env:<machine>'",
        )
    return v


#: similar_open 的判定参数（唯一实现源在 `_similar_open_cards`）。
_SIMILAR_RATIO_THRESHOLD = 0.6
_SIMILAR_TOP_K = 3

#: ledger_hints 的判定参数（唯一实现源在 `_ledger_hints_cards`）。
#: 清单卡的标题前缀（约定，不是门：命中只是提示并入，不拦建卡）。
LEDGER_TITLE_PREFIX = "挂账清单："
_LEDGER_HINTS_TOP_K = 3


async def _similar_open_cards(db: AsyncSession, task: Task) -> list[dict]:
    """建卡响应的 `similar_open` —— 同项目（含未归类 NULL 组）open 卡里标题相似 top3。

    判据：`difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio() ≥ 0.6`
    （ratio 降序；同分按 id 稳定序，防并列时顺序漂移）。候选 = 同 project_id
    （task.project_id 为 NULL 时只比 NULL 组，项目组之间不串门）且
    `status ∈ {inbox, planned}`、排除自己；一次查询取回后内存算
    （open 卡量级 ≤200，无需优化）。**提示不拦截**：带它仍 201。
    """
    rows = (
        await db.execute(
            select(Task)
            .where(
                Task.id != task.id,
                Task.status.in_(("inbox", "planned")),
                (
                    Task.project_id.is_(None)
                    if task.project_id is None
                    else Task.project_id == task.project_id
                ),
            )
            .order_by(Task.created_at.asc(), Task.id.asc())
        )
    ).scalars().all()
    scored: list[tuple[float, Task]] = []
    for other in rows:
        ratio = difflib.SequenceMatcher(None, task.title.lower(), other.title.lower()).ratio()
        if ratio >= _SIMILAR_RATIO_THRESHOLD:
            scored.append((ratio, other))
    scored.sort(key=lambda pair: (-pair[0], pair[1].id))
    return [
        {"id": other.id, "title": other.title, "ratio": round(ratio, 2)}
        for ratio, other in scored[:_SIMILAR_TOP_K]
    ]


async def _ledger_hints_cards(db: AsyncSession, task: Task) -> list[dict]:
    """建卡响应的 `ledger_hints` —— 同项目（含未归类 NULL 组）「挂账清单：」前缀 open 卡 ≤3。

    判据：`title` 以 `LEDGER_TITLE_PREFIX` 开头 且 `status ∈ {inbox, planned}`（只查 open：
    清单卡自身 done/dropped 后不再提示）；排除自己（清单卡的建卡响应不提示自己 ——
    「已有」指先立的账）；created_at 老在前（同批并列走 id 升序，与 similar_open 同风格）。
    与 `_similar_open_cards` 相互独立（两者可同时非空、互不挤占）；一次查询取回（LIKE 前缀
    + LIMIT 在 SQL 侧完成）。**提示不拦截**：带它仍 201。
    """
    rows = (
        await db.execute(
            select(Task)
            .where(
                Task.id != task.id,
                Task.status.in_(("inbox", "planned")),
                Task.title.startswith(LEDGER_TITLE_PREFIX),
                (
                    Task.project_id.is_(None)
                    if task.project_id is None
                    else Task.project_id == task.project_id
                ),
            )
            .order_by(Task.created_at.asc(), Task.id.asc())
            .limit(_LEDGER_HINTS_TOP_K)
        )
    ).scalars().all()
    return [{"id": row.id, "title": row.title} for row in rows]


@router.post("", response_model=TaskResponse, status_code=201)
async def create_task(
    data: TaskCreate,
    response: Response,
    db: AsyncSession = Depends(get_db),
    actor: str = Depends(require_write_token),
    client_is_ui: bool = Depends(_client_is_ui),
    request: Request = None,
):
    # E72：`by` 未显式到达 + 非 UI ⇒ 可见信号（不阻断）。判据见文件头注释。
    # 创建端点的身份通道是 `source`（`actor=data.source if data.source.startswith("agent:")`，
    # 见下方 record_activity）—— `source=agent:x` 也算"身份到达"，否则是漏了身份。
    _identity_declared = "by" in data.model_fields_set or data.source.startswith("agent:")
    _warn_identity_missing(_identity_declared, client_is_ui, "POST /api/tasks", log=logger)
    # 创建类写操作与其它写入口使用同一缺身份口径。
    # 缺省（调用方没给 source）时：UI ⇒ "manual"（卡面既有取值，逐像素不变）；
    # 非 UI（CLI / 裸 HTTP / 脚本）⇒ unattributed（或按策略 422），**绝不冒充 human**。
    data.source = _resolve_creation_source(data, client_is_ui)
    _archived_warning = await _ensure_project(db, data.project_id, warn_archived=True,
                                              request=request)
    _archived_slug = ""
    if _archived_warning and data.project_id:
        _ap = await db.get(Project, data.project_id)
        _archived_slug = (_ap.slug if _ap else "") or ""
    # T-44 消费闭环硬闸：拒绝把已消费（已沉淀）的纸条再次提升为任务。
    # 前端拦得住人拦不住 CLI/外部 agent，所以必须后端 422。
    # 创建时按 project slug 推断默认 owner_hint（显式传入优先，推断不覆盖）
    inferred_owner = data.owner_hint
    if inferred_owner is None and data.project_id:
        _proj = await db.get(Project, data.project_id)
        if _proj is not None:
            inferred_owner = PROJECT_OWNER_HINTS.get(_proj.slug)
    note_refs = extract_note_refs(data.source, data.evidence)
    # 敏感隔离阶段 3：引用隐藏项目的纸条 ⇒ 403，且**必须在 consumed 检查之前** ——
    # 那一步的 422 文案会回显"纸条已被消费（by …）"，对隐藏纸条就是一个可探测信号
    # （读式回显出口，卡面 B 组同一族）。
    await require_write_visible(db, request, note_ids=note_refs)
    for nid in note_refs:
        note = await db.get(Note, nid)
        if note is None:
            raise HTTPException(
                status_code=422, detail=f"evidence/source references missing note {nid}"
            )
        if note.consumed_at is not None:
            raise HTTPException(
                status_code=422,
                detail=f"note already consumed (by {note.consumed_reason or 'unknown'})",
            )
    task = Task(
        title=data.title,
        detail=data.detail,
        project_id=data.project_id,
        status=data.status,
        priority=data.priority,
        estimate_hours=data.estimate_hours,
        due_at=data.due_at,
        planned_at=data.planned_at,
        depends_on=data.depends_on or [],
        source=data.source,
        evidence=data.evidence or [],
        risk=data.risk,
        risk_level=data.risk_level,
        completed_at=data.completed_at,
        owner_hint=inferred_owner,
        write_scopes=data.write_scopes or [],
        # 等待标记（human|condition|null）。schema 层已校验值域 ——
        # 这里不传就是"校验过的值被静默丢弃"那一族事故（TaskCreate 收了、构造没传）。
        waiting_on=data.waiting_on,
    )
    db.add(task)
    # flush 先落地主键（uuid default 在 flush 时生成），activity 才能绑到正确 task_id
    await db.flush()
    await record_activity(
        db,
        task_id=task.id,
        # 三条来源，逐条都是**事实**，不猜：
        #   ① source=agent:<name> ⇒ 它就是身份，照记；
        #   ② source=unattributed ⇒ 身份**没到达**（非 UI 且调用方没给 source）⇒ 照记
        #      unattributed —— 修前这一步会回落成 human，正是本卡要消灭的冒充；
        #   ③ 其余（manual / note:<id> / spec:<id> / insight:<id> / ui…）⇒ 它们是**来源类型**，
        #      不是身份，沿用既有回落（写鉴权 actor，今天恒 human）—— 与改动前逐字一致，
        #      UI 建卡与"从纸条提升"两条常用路径**一字不变**。
        actor=(
            data.source
            if data.source.startswith("agent:") or data.source == UNATTRIBUTED_ACTOR
            else _actor_or_fallback(actor)
        ),
        action="create",
        to_status=task.status,
        note=task.title,
        detail={
            "endpoint": "POST /api/tasks",
            "title": task.title,
            # 归档项目建卡只警告不拦截，同时保留可回读的警告。
            # 这条进 activity.detail，日后 `GET /api/activity?action=create` 一捞就能看见
            # "谁往归档项目里加了卡"。只打日志是不够的（日志会滚掉、grep 不到）。
            **({"archived_project_warning": _archived_warning} if _archived_warning else {}),
        },
    )
    await db.commit()
    await db.refresh(task)
    # T-51 复核 R1：写端点响应带真实 step_summary（前端直接采信响应渲染进度条）
    await _attach_step_summaries([task], db)
    await _attach_review_state([task], db)
    # 敏感隔离阶段 2 / A2：把请求身份传进去（`scope_conflicts` 的候选集要同源收窄）
    await _attach_scope_conflicts([task], db, request)
    if _archived_warning:
        # 响应头带回（**不动 schema** —— TaskResponse 加字段会牵动前端类型与 parity 测试；
        # 而"归档项目里多了一张卡"是**警告**不是数据）。CLI 侧读它打人读提示。
        # ⚠️ **HTTP 头只能是 latin-1**：第一版把中文警告原样塞进去 ⇒ `UnicodeEncodeError`
        #    ⇒ **500**（实测）。头里只放 ASCII 事实（slug + 机器可判的前缀），
        #    中文说明留在 activity.detail 与 CLI 人读输出里。
        response.headers["X-Tridea-Warning"] = (
            f"archived-project:{_archived_slug}:new-card-accepted"
        )
    # 建卡同源提示（similar_open）—— attach 完成后再构造响应，
    # 让 step_summary / review_state / scope_conflicts 一并进 TaskResponse。
    # 提示不拦截：create 仍 201；写命令 --json 键集与 task show 全等（parity 依赖
    # 「所有端点同走 TaskResponse」，字段级特例会破坏 tests/test_cli_json_output.py 那族断言）。
    similar = await _similar_open_cards(db, task)
    # 挂账清单并入提示 —— 在 similar_open 之后独立查一次，
    # 两字段可同时非空（元素形状 {id,title}，无 ratio）。
    ledger = await _ledger_hints_cards(db, task)
    resp = TaskResponse.model_validate(task)
    resp.similar_open = similar
    resp.ledger_hints = ledger
    return resp


#: 本端点接受的 query 参数名（**与函数签名逐字一致**；守卫见 query_guard）。
def _blank_col(col):
    """SQL 侧「列值为空 / 纯空白」—— **唯一实现**。

    `/stats.unchecked_done` 与列表 `?unchecked=`（待复核列）共用它。
    为什么要抽出来：此前它只是 stats 端点里的**嵌套函数**，列表侧要用就只能再写一份
    `or_(col.is_(None), func.trim(col) == "")` —— 那正是本仓反复出事的"双源漂移"。
    """
    return or_(col.is_(None), func.trim(col) == "")


_TASKS_LIST_PARAMS = frozenset(
    {"page", "size", "project_id", "status", "source", "source_prefix", "due_before", "status_in", "unchecked", "ready"}
)


@router.get("", response_model=TaskList)
async def list_tasks(
    request: Request,
    page: int = 1,
    size: int = 50,
    project_id: str | None = None,
    status: str = "",
    source: str = "",
    source_prefix: str = "",
    due_before: datetime | None = None,
    db: AsyncSession = Depends(get_db),
    status_in: str | None = None,
    unchecked: bool | None = None,
    ready: bool | None = None,
):
    """任务列表（分页 + 筛选）。

    `status`：单值等值筛选（**行为逐字不变**，既有调用方靠它）。
    `status_in`：CSV 多值筛选，如 `status_in=inbox,planned,doing` —— 让看板
    从 N 个请求回到 **1 个**。与 `status` **同时给出时为 AND**（两个筛选各自收窄）；
    空串 / 空项 / 未登记状态 ⇒ **422**（不静默忽略）。未传（`None`）才是"不筛"。

    `source`：建卡来源**等值**匹配（既有语义不变）。
    `source_prefix`（M2）：来源**前缀**匹配，如 `source_prefix=issue:` 枚举全部 issue 跟踪卡。
    两者可同给 ⇒ **AND**（先按前缀收窄，再精确比对，两个筛选各自收窄）。
    空前缀 / 纯空白 ⇒ 不筛（与 `source` 的"空串=不筛"同口径，避免"给了参数反而返回全量"的意外）。
    前缀里的 `%` / `_` / `\\` 一律按**字面量**处理（见 `_parse_source_prefix`）。

    `unchecked`：**待复核**列的取数口径。`true` ⇒ 只回"已完成但未复核"的卡
    （判据与 `/stats.unchecked_done` 同源：`checked_by` 或 `check_method` 为空/纯空白）；
    `false` ⇒ 只回已复核的；不传 ⇒ 不筛。与 `status` 同给时为 AND（通常只给 `unchecked=true`，
    因为它自身已隐含 `status='done'`）。

    `ready`：**「现在能开工」消费面** —— 一条视图算清"接下来做什么"：
    `status ∈ {inbox, planned}` ∧ `waiting_on IS NULL`（没有等待标记）
    ∧ **依赖全满足**（每个 `depends_on` id 的 status ∈ {done, dropped}；dropped = 阻塞解除；
    引用了不存在的 id = 未满足，**fail-closed**）。排序 `priority ASC → created_at ASC → id ASC`
    （**独立排序子句**，不动普通列表的 `_task_order_by`）；`total` = 过滤后条数，按 page/size 切片。
    与 `status`（非空）/ `status_in`（非 None）同给 ⇒ **422**（互斥，与 status_in 的 AND 旧语义不混用）；
    其余筛选（project_id / source / source_prefix / due_before / unchecked）沿用（AND）。
    `ready=false` / 不传 ⇒ 行为与改动前逐字相同（零回归面）。

    **本端点**未声明的 query 参数一律 422（**不是全局**——见 query_guard 的边界段）。
    修前 `?size=5&offset=100` /
    `?size=5&limit=5` / `?size=5&repo_path=/x` 都返回**与不带该参数完全相同**的一页，
    而 `offset` 被静默丢弃 ⇒「翻页」看起来成功、实际每次都是第一页（"全量审计经 HTTP
    做不到"的根因）。本端点**没有** offset 语义（翻页参数是 `page`）。
    """
    reject_unknown_query(request, _TASKS_LIST_PARAMS, endpoint="GET /api/tasks")
    if ready:
        # ready 是「现在能开工」消费面，status 已被锁定为 inbox/planned ——
        # 与按状态筛选的两个参数互斥（不混用 status_in 的 AND 旧语义，422 写明各自用途）。
        if status:
            raise HTTPException(
                status_code=422,
                detail=(
                    "ready 与 status 互斥：ready 是「现在能开工」消费面（status 已固定为"
                    " inbox/planned），按状态筛请走 GET /api/tasks?status=…（不带 ready）"
                ),
            )
        if status_in is not None:
            raise HTTPException(
                status_code=422,
                detail=(
                    "ready 与 status_in 互斥：ready 是「现在能开工」消费面（status 已固定为"
                    " inbox/planned，不再是与 status_in 做 AND 的旧语义），"
                    "多状态筛请走 GET /api/tasks?status_in=…（不带 ready）"
                ),
            )
    conditions = []
    # 敏感隔离阶段 2：普通身份看不到敏感项目的卡（未归属卡仍可见）。条件放在
    # `ready` 分支**之后**的公共 conditions 里 ⇒ 普通列表与 ready 两条执行路径共用
    # 同一收窄（防"只滤了一条路"）。
    if not is_privileged_request(request):
        conditions.append(visible_child_clause(Task))
    if project_id is not None:
        conditions.append(Task.project_id == (project_id or None))
    if status:
        conditions.append(Task.status == status)
    if status_in is not None:
        conditions.append(Task.status.in_(_parse_status_in(status_in)))
    if source:
        conditions.append(Task.source == source)
    if source_prefix and source_prefix.strip():
        conditions.append(Task.source.like(_parse_source_prefix(source_prefix) + "%", escape="\\"))
    if due_before is not None:
        conditions.append(Task.due_at.is_not(None))
        conditions.append(Task.due_at <= due_before)
    if unchecked is not None:
        # 「待复核」列的取数口径。
        # 判据与 `/stats.unchecked_done` **同源**（`_blank(checked_by) or _blank(check_method)`），
        # 不在这里另写第二份「什么叫未复核」—— 两处分开写迟早漂移（本仓已两次栽在双源上）。
        # `unchecked=true` ⇒ 只要未复核的完成卡；`false` ⇒ 只要**已复核的完成卡**
        # （status=done 且两项凭据都非空；不能把非 done 收进来）。
        _blank_check = or_(_blank_col(Task.checked_by), _blank_col(Task.check_method))
        _unchecked_cond = and_(Task.status == "done", _blank_check)
        # false 仍必须限定 status=done，不能直接取未复核条件的补集。
        _checked_cond = and_(Task.status == "done", ~_blank_check)
        conditions.append(_unchecked_cond if unchecked else _checked_cond)
    if ready:
        # ready 消费面基线 —— status 锁定为入口态中「可开工」的两态；
        # waiting_on 非空 = 「被挡住」（human/condition），不进 ready 面。
        # project_id 等其余筛选沿用（AND）；status/status_in 已在入口 422 拦下。
        conditions.append(Task.status.in_(("inbox", "planned")))
        conditions.append(Task.waiting_on.is_(None))

    if ready:
        # ── ready 消费面执行路径（独立于普通列表）────────────────────────────
        # 排序 priority ASC → created_at ASC → id ASC 是 ready 专属语义（"最该先做的在最前"），
        # 刻意不共用 _task_order_by（它管普通列表 created DESC 的分页确定性）。
        # 依赖满足要 Python 侧批量复核（引用不存在 id = 未满足，SQL 单查询表达不了）：
        # 先 SQL 收候选（含 waiting_on IS NULL），再一次 SELECT id,status 过滤。
        query = (
            select(Task)
            .where(*conditions)
            .order_by(Task.priority.asc(), Task.created_at.asc(), Task.id.asc())
        )
        candidates = (await db.execute(query)).scalars().all()
        dep_ids = {d for t in candidates for d in (t.depends_on or []) if d}
        dep_status: dict[str, str] = {}
        if dep_ids:
            dep_rows = await db.execute(select(Task.id, Task.status).where(Task.id.in_(dep_ids)))
            dep_status = {rid: st for rid, st in dep_rows.all()}
        # dropped = 阻塞解除（终态收进"满足"）；拿不到状态的依赖（含不存在的 id）= 未满足。
        filtered = [
            t for t in candidates
            if all(dep_status.get(d) in ("done", "dropped") for d in (t.depends_on or []))
        ]
        total = len(filtered)
        eff_size = min(size, PAGE_SIZE_MAX)
        start = (page - 1) * eff_size
        items = filtered[start:start + eff_size]
        await _attach_step_summaries(items, db)
        await _attach_review_state(items, db)
        await _attach_scope_conflicts(items, db, request)
        return TaskList(items=items, total=total)

    total_q = select(func.count()).select_from(Task)
    for cond in conditions:
        total_q = total_q.where(cond)
    total = await db.scalar(total_q)

    eff_size = min(size, PAGE_SIZE_MAX)
    query = select(Task)
    for cond in conditions:
        query = query.where(cond)
    # 同时间戳时使用 id 兜底，保证列表分页排序确定。
    query = (
        query.order_by(*_task_order_by())
        .offset((page - 1) * eff_size)
        .limit(eff_size)
    )
    result = await db.execute(query)
    items = result.scalars().all()
    await _attach_step_summaries(items, db)
    await _attach_review_state(items, db)
    await _attach_scope_conflicts(items, db, request)
    return TaskList(items=items, total=total or 0)


#: 本端点接受的 query 参数名（守卫见 query_guard）。
#: P1f：`stale_open.oldest` 最多带几张（够人看，不把整页灌满）。
_STALE_OLDEST_LIMIT = 10

_TASKS_STATS_PARAMS = frozenset({"project_id", "recent_days", "stale_days"})


@router.get("/stats", response_model=TaskStatsResponse)
async def task_stats(
    request: Request,
    project_id: str | None = None,
    recent_days: int = Query(default=7, ge=0, le=365),
    #: P1f：未结卡超过多少天算「旧」（默认 7 —— 与 recent_days 同量级，但**语义不同**：
    #: recent_days 量的是「完成卡多久没复核」，本项量的是「未结卡挂了多久没人看」）。
    stale_days: int = Query(default=7, ge=1, le=3650),
    db: AsyncSession = Depends(get_db),
):
    """聚合计数（**只读**）：看板一次拿齐 = 未复核完成卡全量计数 + 各状态计数。

    ⚠️ 路由必须声明在 `/{task_id}` **之前**，否则 `/api/tasks/stats` 会被当成 task_id="stats"。

    计数口径见本文件顶部 `_CRITERION`（响应里也带一份自述）；一律 SQL COUNT/GROUP BY，
    **不拉行数**（带 `size` 上限的列表条数不能代表全库计数）。
    """
    reject_unknown_query(request, _TASKS_STATS_PARAMS, endpoint="GET /api/tasks/stats")
    # 敏感隔离阶段 2：统计口径必须与列表同源 —— 否则「列表 3 张、统计 5 张」让普通
    # 身份用减法就能推断出敏感项目里有几张卡（数量本身也是信息）。
    privileged = is_privileged_request(request)
    conds = []
    if not privileged:
        conds.append(visible_child_clause(Task))
    if project_id is not None:
        conds.append(Task.project_id == (project_id or None))

    rows = (
        await db.execute(
            select(Task.status, func.count()).select_from(Task).where(*conds).group_by(Task.status)
        )
    ).all()
    by_status: dict[str, int] = {st: 0 for st in TASK_STATUSES}
    for st, cnt in rows:
        by_status[st] = int(cnt or 0)  # 未知状态（数据漂移）也如实带出，不隐藏
    open_total = sum(by_status.get(st, 0) for st in _OPEN_STATUSES)

    def _blank(col):  # 保留别名：本函数内多处调用，语义见模块级 `_blank_col`
        return _blank_col(col)

    unchecked = and_(Task.status == "done", or_(_blank(Task.checked_by), _blank(Task.check_method)))
    unchecked_total = int(
        await db.scalar(select(func.count()).select_from(Task).where(*conds, unchecked)) or 0
    )
    done_at = func.coalesce(Task.completed_at, Task.updated_at)  # 完成时间（空则回落 updated_at）
    cutoff = _utcnow_naive() - timedelta(days=recent_days)
    unchecked_recent = int(
        await db.scalar(
            select(func.count()).select_from(Task).where(*conds, unchecked, done_at >= cutoff)
        )
        or 0
    )

    # 按**政策分界**再拆两桶。分界来自 schema_migrations 里 338 的 applied_at
    # （数据驱动 —— 不写死日期，将来重放/改期不会漂）。取不到 ⇒ 全计入 post_policy
    # （拿不到分界时，把「无法判定」归到需要人看的桶里，才是安全侧）。
    policy_since = await _completion_check_since(db)
    pre_policy = 0
    if policy_since is not None:
        pre_policy = int(
            await db.scalar(
                select(func.count()).select_from(Task).where(*conds, unchecked, done_at < policy_since)
            )
            or 0
        )
    post_policy = unchecked_total - pre_policy

    # **从未经过 doing 的 done 卡**计数，让未记录开工阶段的完成路径可见。
    # 判据与 done_task 的 warning **逐字同源**：activity_log 里没有该卡 to_status='doing' 的行。
    doing_seen = exists(
        select(ActivityLog.id).where(
            ActivityLog.task_id == Task.id, ActivityLog.to_status == "doing"
        )
    )
    never_doing_done = int(
        await db.scalar(
            select(func.count()).select_from(Task).where(*conds, Task.status == "done", ~doing_seen)
        )
        or 0
    )

    # 只度量超过阈值仍未结算的任务，提示人工核对当前代码；不自动关卡或改状态。
    stale_cutoff = _utcnow_naive() - timedelta(days=stale_days)
    stale_conds = [*conds, Task.status.in_(tuple(_OPEN_STATUSES)), Task.created_at < stale_cutoff]
    stale_total = int(
        await db.scalar(select(func.count()).select_from(Task).where(*stale_conds)) or 0
    )
    # 最老的 N 张（让「该看哪张」直接可见，而不是只给一个数字）
    stale_rows = (
        await db.execute(
            select(Task.id, Task.title, Task.status, Task.created_at)
            .where(*stale_conds)
            .order_by(Task.created_at.asc())
            .limit(_STALE_OLDEST_LIMIT)
        )
    ).all()
    oldest = [
        {
            "id": str(tid)[:8],
            "title": (title or "")[:60],
            "status": st,
            "age_days": max(0, (_utcnow_naive() - created).days) if created else None,
        }
        for tid, title, st, created in stale_rows
    ]

    # Compare the current local tag with the human-selected baseline; only measure, never rewrite it.
    #
    # 人工基线以 projects.upstream_known_version 为准，不能读取落卡时冻结的 known_version。
    # local_tag 来自巡检刷新的证据；仅测量差异，不自动改写人工基线。
    local_tags: dict[str, str] = {}
    # 敏感隔离阶段 2：只读可见建议（本表的 evidence 带 project_slug，普通身份不能借
    # 统计端点的旁路看到敏感项目的 slug/tag）。
    _ins_conds = [Insight.kind == "optimize", Insight.evidence.isnot(None)]
    if not privileged:
        _ins_conds.append(visible_insight_clause())
    for (ev,) in (await db.execute(
        select(Insight.evidence).where(*_ins_conds)
    )).all():
        for item in (ev or []):
            if not (isinstance(item, dict) and item.get("type") == "upstream"):
                continue
            slug = str(item.get("project_slug") or "")
            tag = (item.get("local_tag") or "").strip()
            if slug and tag:
                local_tags[slug] = tag
    # 活值：项目档案里的当前基线
    # 敏感隔离阶段 2：只统计可见项目（`baseline_stale.items` 会带 project slug）。
    _proj_conds = [Project.slug.isnot(None)]
    if not privileged:
        _proj_conds.append(visible_projects_clause())
    project_rows = (await db.execute(
        select(Project.slug, Project.upstream_known_version).where(*_proj_conds)
    )).all()
    baseline_items = []
    for slug, known in project_rows:
        known = (known or "").strip()
        tag = local_tags.get(str(slug), "")
        if known and tag and known != tag:
            baseline_items.append({"project": str(slug), "known_version": known, "local_tag": tag})
    baseline_items.sort(key=lambda x: x["project"])

    return TaskStatsResponse(
        by_status=by_status,
        open_total=open_total,
        unchecked_done=UncheckedDoneStats(
            total=unchecked_total,
            recent=unchecked_recent,
            old=unchecked_total - unchecked_recent,
            recent_days=recent_days,
            pre_policy=pre_policy,
            post_policy=post_policy,
            policy_since=policy_since.isoformat(sep=" ") if policy_since else None,
        ),
        never_doing_done=NeverDoingStats(
            done_total=by_status.get("done", 0),
            never_doing=never_doing_done,
            # 比例给成 **0-100 的整数百分比**（None = 分母为 0，别拿 0/0 造一个假 0）
            pct=round(never_doing_done * 100 / by_status["done"]) if by_status.get("done") else None,
            criterion=(
                "从未经过 doing 的完成卡 = status='done' 且 activity_log 里没有该卡 to_status='doing' 的行"
                "（与 POST /api/tasks/{id}/done 的 never_doing 警告同判据）"
            ),
        ),
        stale_open=StaleOpenStats(
            stale_days=stale_days,
            total=stale_total,
            pct=round(stale_total * 100 / open_total) if open_total else None,
            oldest=oldest,
            criterion=(
                f"未结卡（status ∈ {sorted(_OPEN_STATUSES)}）里 created_at 早于 now − {stale_days} 天的张数。"
                "**只度量、不判定** —— 不自动关卡（关卡判据是「对当前代码机械核对」+ 附证据，见 P1f）。"
            ),
        ),
        baseline_stale=BaselineStaleStats(
            total=len(baseline_items),
            items=baseline_items,
            criterion=(
                "人工基线（projects.upstream_known_version）与**本机当前 tag**（evidence.local_tag）"
                "不一致的项目数。**只度量、不改数据** —— 基线是人的决定（T-60h），软件不自动改写。"
            ),
        ),
        criterion=dict(_CRITERION),
    )


@router.get("/{task_id}", response_model=TaskResponse)
async def get_task(task_id: str, db: AsyncSession = Depends(get_db), request: Request = None):
    task = await _resolve_task(db, task_id)
    # 敏感隔离阶段 2：普通身份读敏感项目的卡 ⇒ **404**，与"卡不存在"逐字相同
    # （连"这个 id 属于敏感项目"这一位信息都不给；特权身份照常 200）。
    if await hidden_from_request(db, task.project_id, request):
        raise HTTPException(status_code=404, detail="Task not found")
    await _attach_step_summaries([task], db)
    await _attach_review_state([task], db)
    await _attach_scope_conflicts([task], db, request)
    return task


@router.patch("/{task_id}", response_model=TaskResponse)
async def update_task(
    task_id: str,
    data: TaskUpdate,
    db: AsyncSession = Depends(get_db),
    actor: str = Depends(require_write_token),
    client_is_ui: bool = Depends(_client_is_ui),
    request: Request = None,
):
    task = await _resolve_task(db, task_id)
    # 敏感隔离阶段 3 写闸：隐藏项目的卡 ⇒ 403（读侧是 404；写侧 403 是既定不对称）。
    # 必须在任何字段改写 / flush 之前 —— 403 时一个字节都不许落库。
    if await hidden_from_request(db, task.project_id, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    update_data = data.model_dump(exclude_unset=True)

    # by=操作者身份、override_reason=越权理由 —— 请求参数，不是 ORM 列，先摘出
    by = _validate_patch_by(update_data.pop("by", None))  # E86 修正4-补：非领取路径也要过判据
    # E72：`by` 未显式到达（`by=None` 还可能是显式传了 null —— 那种也算"没给身份"）+ 非 UI
    # ⇒ 每进程一次的可见信号（**不阻断**，下方语义一字未改）。
    _warn_identity_missing("by" in data.model_fields_set and bool(by), client_is_ui,
                           "PATCH /api/tasks/{id}", log=logger)
    override_reason = (update_data.pop("override_reason", None) or "").strip() or None
    # 重开理由（不是 ORM 列，先摘出，否则会被 setattr 循环当成字段）
    reopen_reason = (update_data.pop("reopen_reason", None) or "").strip() or None

    # 领取者身份**先于任何字段改写**校验（非法形态 422 → 状态不动、归属不写、
    # activity 不落）。只在「非 doing → doing」这条领取路径上判定，其余 PATCH 语义零变化。
    will_claim = update_data.get("status") == "doing" and task.status != "doing"
    claim_actor = _validate_claim_actor(by) if will_claim else None
    # 显式传 owner_hint 的请求：显式值优先于「领取自动写入」（谁精确指定谁赢）
    explicit_owner = "owner_hint" in update_data

    if "project_id" in update_data:
        # 敏感隔离阶段 3：把可见卡改绑到隐藏项目同样 403（与建卡同一条判据）。
        await _ensure_project(db, update_data["project_id"], request=request)

    # 敏感隔离阶段 3：改 evidence/source 或转 dropped 会触发纸条消费结算
    # （`settle_note_consumption` 是对 `note:` 引用行的**真实写入**）⇒ 引用隐藏纸条
    # 同样 403。只在真可能触发结算的路径上查，普通 PATCH 零额外查询（默认部署逐字不变）。
    if ("evidence" in update_data or "source" in update_data
            or update_data.get("status") == "dropped"):
        await require_write_visible(
            db, request,
            note_ids=extract_note_refs(
                update_data.get("source", task.source),
                update_data.get("evidence", task.evidence),
            ),
        )

    # 允许显式置空的字段；其余字段为空值视为未提供
    nullable_fields = {
        "project_id", "detail", "estimate_hours", "due_at", "planned_at",
        "depends_on", "evidence", "risk", "completed_at", "done_by",
        "owner_hint", "write_scopes",
        # 等待标记显式置空（null = 清等待，卡回 ready 面；空串在 schema 层 422）
        "waiting_on",
    }
    # completed_note 是非空列（default ''）：前端「恢复为未完成」会传 null 清空备注，
    # 这里统一折算成空串，避免撞 NOT NULL 约束
    if update_data.get("completed_note") is None and "completed_note" in update_data:
        update_data["completed_note"] = ""
    from_status = task.status
    # ── 状态迁移**强校验** + 离开终态必须带理由 ──
    # 必须在 setattr 循环**之前**判：非法迁移要 422 且**一个字段都不写**（状态与归属都不动）。
    reopen_trace = _enforce_transition(task, update_data, reopen_reason, override_reason)
    # 离开终态属于重开，只在存在 reopen_trace 时检查租约；无活跃租约按现有规则放行。
    if reopen_trace:
        await require_lease_for(db, actor=by, action="reopen")
    # E72（任务卡 claim）：**归属必须在字段循环之前快照**。
    # 原来守卫读的是 `task.owner_hint`，而循环已经把请求里的 `owner_hint` 写进去了 ⇒
    # `PATCH {status:"doing", owner_hint:"agent:other"}` 这种"自己把自己写成归属者"的请求
    # **能整条绕过越权 422**（claimer == 刚写进去的 owner_hint）—— 与 CLI 帮助里
    # 「非归属领取 doing 必填 override_reason」的承诺不符。
    # 只影响"显式带 owner_hint 的领取"这一条路径；不领取的归属改名（UI 归属下拉只发
    # owner_hint、不带 status）与不传 by 的调用**逐字不变**。
    owner_before = task.owner_hint
    changed_keys = []
    for key, value in update_data.items():
        if value is None and key not in nullable_fields:
            continue
        setattr(task, key, value)
        changed_keys.append(key)

    # 领取（→doing）时的归属软限制 + 写作用域冲突感知。
    # human = 老板身份，天然越权（不需要理由）；只对 agent:<name> 领取者做归属校验。
    claim_warnings: list[str] = []
    is_claim = "status" in changed_keys and task.status == "doing" and from_status != "doing"
    claimer = claim_actor or by or "human"
    claim_override = False
    owner_hint_written = False
    if is_claim and owner_before and claimer != "human" and claimer != owner_before:
        if override_reason is None:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"此卡归属 {owner_before}，非归属领取必须带 override_reason"
                    "（软限制：不阻断，但理由必填）"
                ),
            )
        claim_override = True
        claim_warnings.append(
            # 用 `owner_before`（循环前的原归属），不是 `task.owner_hint`：后者在
            # "请求显式带 owner_hint" 时已被覆盖，会把警告写成"领取自己的卡"。
            f"claim_override: {claimer} 领取归属 {owner_before} 的卡"
        )
    # 归属写入：领取成功 = 「谁领谁的」。四条口径：
    # ① 越权领取（claim_override）**不改写**归属 —— 否则越权者一领就变成归属者，
    #    done 的 `owner_mismatch` 判据与 `_validate_second_check` 的「实现者」判据（均在 `tasks_ext.py`）
    #    会双双失效（越权事实被自己抹掉 = 审计自杀）。越权只留痕，产权不动。
    # ② 归属者本人领取（值无变化）→ **不写**：避免无意义的列更新 + changed_keys/activity 噪声。
    # ③ human 领取同样写（human 是合法 actor，口径统一）；未传 by = human。
    # ④ 请求显式带 owner_hint → 显式值优先，本块不覆盖（同上 explicit_owner）。
    # 释放/回退（→inbox/planned）不经本块：归属不回退，清空要走显式 PATCH owner_hint=null。
    if is_claim and not claim_override and not explicit_owner and owner_before != claimer:
        task.owner_hint = claimer
        if "owner_hint" not in changed_keys:
            changed_keys.append("owner_hint")
        owner_hint_written = True
    if is_claim and task.write_scopes:
        mine = set(task.write_scopes or [])
        other_doing = (
            await db.execute(select(Task).where(Task.status == "doing"))
        ).scalars().all()
        for other in other_doing:
            if other.id == task.id or not other.write_scopes:
                continue
            shared = sorted(mine & set(other.write_scopes))
            if shared:
                claim_warnings.append(
                    f"scope_conflict: 与 {other.id[:8]}「{other.title[:24]}」并行 doing，共用 scope {shared}"
                )

    # 状态流转经 update 也必须留痕（双向同步铁律：人为 UI 改状态 agent 要看得见）
    update_detail: dict = {
        "endpoint": "PATCH /api/tasks/{id}",
        "changed_keys": changed_keys,
        "status_changed": "status" in changed_keys,
        "done_by": update_data.get("done_by") if "done_by" in changed_keys else None,
    }
    if claim_override:
        # 验收②：越权领取留痕 —— action=claim_override + 理由入 detail
        update_detail["override_reason"] = override_reason
        update_detail["owner_hint"] = task.owner_hint
    if is_claim:
        # 领取写入可机读回读 —— owner_hint_written=false 有四种成因
        # （归属者本人领取 / 越权领取保留原归属 / 请求显式指定归属 / 未变化），
        # 需要区分时看 claim_actor 与 owner_hint_after。
        update_detail["claim_actor"] = claimer
        update_detail["owner_hint_written"] = owner_hint_written
        update_detail["owner_hint_after"] = task.owner_hint
    if reopen_trace:
        # 重开留痕：from/to/reason/reason_field（actor 是 activity 行的 actor 列，天然可见）
        update_detail["reopen"] = reopen_trace
    if claim_warnings:
        update_detail["warnings"] = claim_warnings
    await record_activity(
        db,
        task_id=task.id,
        # by 显式传入 = agent/人自报身份；否则回落 token actor（开放模式 human）
        # 领取路径用归一化后的 claimer（已过形态白名单），
        # activity.actor 与 owner_hint 写入值同源 —— 纯空白 by 不再被记成空白 actor。
        # by 未到达 ⇒ 记 unattributed（绝不冒充 human）；token 真带身份时以它为准
        actor=claimer if is_claim else (by if by else _authored_actor(actor)),
        action="claim_override" if claim_override else "update",
        from_status=from_status,
        to_status=task.status if "status" in changed_keys else None,
        note=update_data.get("completed_note") or None,
        detail=update_detail,
    )
    # T-44 消费闭环：任务转 dropped（终态）→ 尝试结算其引用的纸条。
    # done 的结算在 POST /{id}/done（tasks_ext.py），此处只管 dropped。
    # 与 done 结算点对称 —— 用 `extract_task_note_refs`（在 note: 引用之上回溯
    # source=insight:<id> 建议的 evidence/rationale 纸条引用，经存在性校验）。修前只认 note:
    # 前缀 ⇒「dismiss 先行 + 任务 drop 收尾」的纸条永远等不到结算。回溯出的是**间接写**引用，
    # 与 done 同口径过 `visible_note_ids` 剔除隐藏纸条（不 403；特权身份不筛）。
    # 「无其他 open 路径才置位」的语义在 settle_note_consumption 内原样保持。
    if "status" in changed_keys and task.status == "dropped" and from_status != "dropped":
        note_refs = await extract_task_note_refs(db, task.source, task.evidence)
        note_refs, hidden_settle_skipped = await visible_note_ids(
            db, note_refs, privileged=is_privileged_request(request)
        )
        if hidden_settle_skipped:
            logger.info(
                "SENSITIVE_SKIP path=task_drop_settlement reason=hidden_note "
                "count=%d task_id=%s", hidden_settle_skipped, task.id,
            )
        await settle_note_consumption(
            db,
            note_refs,
            reason=f"task:{task.id} dropped",
        )
    await db.commit()
    await db.refresh(task)
    # T-51 复核 R1：写端点响应带真实 step_summary（前端直接采信响应渲染进度条）
    await _attach_step_summaries([task], db)
    await _attach_review_state([task], db)
    await _attach_scope_conflicts([task], db, request)
    return task


register_task_extensions(router)
